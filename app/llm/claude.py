"""Claude 호출 (TRD 5.3, 10).

공식 `anthropic` SDK(1.x)의 비동기 클라이언트(`AsyncAnthropic`)로 Messages API를 부른다.

- 구조화 출력: Pydantic 모델에서 만든 JSON 스키마를 `output_config.format`으로 보내고,
  응답 텍스트를 같은 모델로 다시 검증한다. `messages.parse()`는 검증 실패를 예외로 올려
  `stop_reason`·토큰 수를 잃으므로 쓰지 않는다.
- effort는 `output_config.effort`, thinking은 `{"type": "adaptive"}` 또는
  `{"type": "between_tools"}`(생각 끄기, effort `high` 이하만). 샘플링 인자(`temperature` 등),
  assistant prefill, 강제 `tool_choice`는 보내지 않는다(Claude Sonnet 5.5에서 400).
- 시스템 프롬프트(고정 부분)에 캐시 지점(`cache_control`)을 둔다. 사용자 입력은 그 뒤에 온다.
- 안전 분류기 거절(`stop_reason: refusal`)은 설정 `LLM_REFUSAL_FALLBACK`이 켜져 있으면 서버가
  다른 모델로 다시 시도한다(`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`).
  그래도 거절이면 INVALID.
- 타임아웃은 호출마다 `asyncio.timeout`. 동시 호출은 `LLM_CONCURRENCY` 세마포어로 막는다.
  세마포어는 프로세스(uvicorn 워커)마다 하나다: 서버 전체 상한은 워커 수 × `LLM_CONCURRENCY`.
  타임아웃은 세마포어 대기까지 포함한다(호출하는 쪽의 시간 예산이 기준이므로).
- 재시도하지 않는다. SDK 재시도도 끈다(`max_retries=0`). 재시도 여부는 호출하는 쪽이 정한다.
- 오류 분류: `asyncio` 타임아웃·`APITimeoutError` → TIMEOUT, `RateLimitError`(429)·
  `OverloadedError`(529) → RATE_LIMITED, 그 밖의 `APIStatusError`·`APIConnectionError`·기타 → ERROR.
- 결과는 예외 대신 `LlmResult`로 돌려준다. `asyncio.CancelledError`만 그대로 올린다.
- 호출마다 `ai_call_logs`에 메타데이터 한 행을 남긴다. 기록 실패는 결과에 영향을 주지 않는다.
- 프롬프트·응답 원문은 로그에도 DB에도 남기지 않는다 (TRD 8, DB.md 3.4).
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from functools import cache
from typing import Any

import anthropic
from anthropic.types import Message
from anthropic.types.beta import BetaMessage
from pydantic import BaseModel, ValidationError

from app.config import EFFORTS_REQUIRING_THINKING, Effort, Settings, ThinkingMode
from app.db.models import CallOutcome, CallPurpose
from app.llm.base import CallMeta, LlmResult
from app.llm.call_log import CallLogEntry, CallRecorder

logger = logging.getLogger(__name__)

# 거절 시 서버 쪽 대체 모델 (`fallbacks: "default"`는 이 beta 버전이 필요하다)
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# 정상 종료로 보는 stop_reason. 그 밖(max_tokens, refusal 등)은 INVALID.
_OK_STOP = "end_turn"
# `ai_call_logs.stop_reason`은 VARCHAR(30) (DB.md 3.4).
_STOP_REASON_MAX = 30
# 기록이 요청 처리를 붙잡지 않게 하는 상한.
DEFAULT_RECORD_TIMEOUT_SEC = 2.0

# `client.beta.messages.create`와 같은 모양(키워드 인자만). 테스트에서 가짜로 바꾼다.
CreateMessage = Callable[..., Awaitable[BetaMessage]]


class ClaudeClient:
    """프로세스에 하나 만들어 함께 쓴다 (세마포어가 이 프로세스의 동시 호출을 제한한다).

    `create`와 `http_client`는 테스트용이다. `create`는 SDK 호출 자체를 바꾸고,
    `http_client`는 SDK에 넘길 HTTP 클라이언트(전송 계층을 가짜로 바꾼 것)다.
    """

    def __init__(
        self,
        settings: Settings,
        recorder: CallRecorder,
        *,
        create: CreateMessage | None = None,
        http_client: anthropic.DefaultAsyncHttpxClient | None = None,
        record_timeout_sec: float = DEFAULT_RECORD_TIMEOUT_SEC,
    ) -> None:
        self._settings = settings
        self._recorder = recorder
        self._record_timeout_sec = record_timeout_sec
        self._semaphore = asyncio.Semaphore(settings.llm_concurrency)
        self._warned_missing_key = False
        self._client: anthropic.AsyncAnthropic | None = None
        api_key = settings.anthropic_api_key.get_secret_value()
        if create is None and api_key:
            self._client = anthropic.AsyncAnthropic(
                api_key=api_key, max_retries=0, http_client=http_client
            )
            create = self._client.beta.messages.create
        self._create = create

    def model_for(self, purpose: CallPurpose) -> str:
        """용도별 모델 ID. 설정값에서만 정한다 (TRD 11)."""
        if purpose is CallPurpose.COMPOSE:
            return self._settings.llm_compose_model
        if purpose is CallPurpose.PROFILE:
            return self._settings.llm_batch_model
        raise ValueError(f"generate_json은 {purpose.value} 용도를 지원하지 않습니다.")

    def _defaults(self, purpose: CallPurpose) -> tuple[Effort, ThinkingMode]:
        if purpose is CallPurpose.PROFILE:
            return self._settings.batch_effort, "adaptive"
        return self._settings.compose_effort, self._settings.compose_thinking

    async def generate_json[T: BaseModel](
        self,
        *,
        purpose: CallPurpose,
        prompt_version: str,
        system: str,
        user: str,
        schema: type[T],
        request_id: int | None,
        course_theme: str | None = None,
        timeout_sec: float,
        max_output_tokens: int,
        effort: Effort | None = None,
        thinking: ThinkingMode | None = None,
    ) -> LlmResult[T]:
        """구조화 출력 호출 한 번. 실패해도 예외 대신 결과 객체를 돌려준다."""
        model = self.model_for(purpose)
        default_effort, default_thinking = self._defaults(purpose)
        effort = effort or default_effort
        thinking = thinking or default_thinking
        if thinking == "between_tools" and effort in EFFORTS_REQUIRING_THINKING:
            raise ValueError(f"thinking=between_tools는 effort {effort}와 함께 쓸 수 없습니다.")

        started = time.perf_counter()
        call_started: float | None = None
        outcome = CallOutcome.ERROR
        value: T | None = None
        error: str | None = None
        response: BetaMessage | None = None

        if self._create is None or not self._settings.anthropic_api_key.get_secret_value():
            if not self._warned_missing_key:
                self._warned_missing_key = True
                logger.warning(
                    "ANTHROPIC_API_KEY가 비어 있어 LLM을 호출하지 않고 ERROR로 돌려줍니다"
                )
            error = "ANTHROPIC_API_KEY not set"
        else:
            params = self._request(
                model=model,
                system=system,
                user=user,
                schema=schema,
                effort=effort,
                thinking=thinking,
                max_output_tokens=max_output_tokens,
                timeout_sec=timeout_sec,
            )
            try:
                async with asyncio.timeout(timeout_sec), self._semaphore:
                    call_started = time.perf_counter()
                    response = await self._create(**params)
                outcome, value, error = parse_response(response, schema)
            except TimeoutError:
                outcome, error = CallOutcome.TIMEOUT, f"timeout after {timeout_sec}s"
            except anthropic.APITimeoutError as exc:
                outcome, error = CallOutcome.TIMEOUT, type(exc).__name__
            except (anthropic.RateLimitError, anthropic.OverloadedError) as exc:
                outcome, error = CallOutcome.RATE_LIMITED, _status_error(exc)
            except anthropic.APIStatusError as exc:
                outcome, error = CallOutcome.ERROR, _status_error(exc)
            except anthropic.APIConnectionError as exc:
                outcome, error = CallOutcome.ERROR, type(exc).__name__
            except Exception as exc:
                outcome, error = CallOutcome.ERROR, type(exc).__name__

        ended = time.perf_counter()
        # 지연은 세마포어를 얻은 뒤부터 잰다. 대기 중에 시간이 다 되면 대기 시간이다.
        latency_ms = round((ended - (call_started or started)) * 1000)
        queue_ms = round(((call_started or ended) - started) * 1000)
        meta = _meta(response, model, prompt_version, effort, thinking, latency_ms)

        logger.log(
            logging.INFO if outcome is CallOutcome.OK else logging.WARNING,
            "llm call",
            extra={
                "purpose": purpose.value,
                "course_theme": course_theme,
                "model": meta.model,
                "requested_model": model,
                "prompt_version": prompt_version,
                "effort": effort,
                "thinking": thinking,
                "outcome": outcome.value,
                "error": error,
                "stop_reason": meta.stop_reason,
                "refusal_category": meta.refusal_category,
                "fallback_used": meta.fallback_used,
                "latency_ms": latency_ms,
                "queue_ms": queue_ms,
                "prompt_tokens": meta.prompt_tokens,
                "output_tokens": meta.output_tokens,
                "cache_read_tokens": meta.cache_read_tokens,
                "cache_creation_tokens": meta.cache_creation_tokens,
                "anthropic_request_id": _request_id(response),
            },
        )
        await self._record(
            CallLogEntry(
                request_id=request_id,
                purpose=purpose,
                course_theme=course_theme,
                model=meta.model,
                prompt_version=prompt_version,
                effort=effort,
                prompt_tokens=meta.prompt_tokens,
                output_tokens=meta.output_tokens,
                cache_read_tokens=meta.cache_read_tokens,
                cache_creation_tokens=meta.cache_creation_tokens,
                stop_reason=meta.stop_reason,
                latency_ms=latency_ms,
                outcome=outcome,
            )
        )
        return LlmResult(outcome=outcome, meta=meta, value=value, error=error)

    def _request(
        self,
        *,
        model: str,
        system: str,
        user: str,
        schema: type[BaseModel],
        effort: Effort,
        thinking: ThinkingMode,
        max_output_tokens: int,
        timeout_sec: float,
    ) -> dict[str, Any]:
        """`client.beta.messages.create`에 넘길 인자."""
        params: dict[str, Any] = {
            "model": model,
            "max_tokens": max_output_tokens,
            # 고정 부분(역할·규칙·출력 형식)에 캐시 지점을 둔다. 요청마다 바뀌는 내용은 user에.
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": user}],
            "output_config": {
                "effort": effort,
                "format": {"type": "json_schema", "schema": json_schema(schema)},
            },
            "thinking": {"type": thinking},
            # SDK의 HTTP 타임아웃도 같은 값으로 둔다 (asyncio 타임아웃이 먼저 끊는 것이 보통).
            "timeout": timeout_sec,
        }
        if self._settings.llm_refusal_fallback:
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"
        return params

    async def _record(self, entry: CallLogEntry) -> None:
        try:
            async with asyncio.timeout(self._record_timeout_sec):
                await self._recorder.record(entry)
        except Exception:
            logger.warning(
                "ai_call_logs 기록 실패 (LLM 결과는 그대로 돌려줌)",
                exc_info=True,
                extra={"outcome": entry.outcome.value, "purpose": entry.purpose.value},
            )

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()


@cache
def json_schema(schema: type[BaseModel]) -> dict[str, Any]:
    """구조화 출력이 받는 형태로 바꾼 JSON 스키마 (모델마다 한 번만 만든다)."""
    return anthropic.transform_schema(schema)


def parse_response[T: BaseModel](
    response: Message | BetaMessage, schema: type[T]
) -> tuple[CallOutcome, T | None, str | None]:
    """응답을 판정하고 `schema`로 검증한다. 사유에는 원문을 담지 않는다."""
    stop = response.stop_reason
    if stop == "refusal":
        return CallOutcome.INVALID, None, f"refusal: {_refusal_category(response) or 'unknown'}"
    if stop != _OK_STOP:
        return CallOutcome.INVALID, None, f"stop_reason: {stop}"
    text = "".join(block.text for block in response.content if block.type == "text")
    if not text.strip():
        return CallOutcome.INVALID, None, "empty response"
    try:
        return CallOutcome.OK, schema.model_validate_json(text), None
    except ValidationError as exc:
        return CallOutcome.INVALID, None, f"schema: {exc.error_count()} errors"


def _status_error(exc: anthropic.APIStatusError) -> str:
    # 서버 메시지는 남기지 않는다. 상태 코드와 오류 종류만.
    return f"{exc.status_code} {exc.type or 'unknown'}"


def _refusal_category(response: Message | BetaMessage) -> str | None:
    if response.stop_reason != "refusal" or response.stop_details is None:
        return None
    return response.stop_details.category


def _fallback_used(response: BetaMessage) -> bool:
    iterations = response.usage.iterations or []
    return any(item.type == "fallback_message" for item in iterations)


def _request_id(response: BetaMessage | None) -> str | None:
    if response is None:
        return None
    request_id: str | None = getattr(response, "_request_id", None)
    return request_id


def _meta(
    response: BetaMessage | None,
    model: str,
    prompt_version: str,
    effort: Effort,
    thinking: ThinkingMode,
    latency_ms: int,
) -> CallMeta:
    if response is None:
        return CallMeta(
            model=model,
            prompt_version=prompt_version,
            effort=effort,
            thinking=thinking,
            latency_ms=latency_ms,
        )
    usage = response.usage
    stop = response.stop_reason
    return CallMeta(
        model=str(response.model or model),
        prompt_version=prompt_version,
        effort=effort,
        thinking=thinking,
        latency_ms=latency_ms,
        prompt_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cache_read_input_tokens,
        cache_creation_tokens=usage.cache_creation_input_tokens,
        stop_reason=None if stop is None else stop[:_STOP_REASON_MAX],
        refusal_category=_refusal_category(response),
        fallback_used=_fallback_used(response),
    )
