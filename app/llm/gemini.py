"""Gemini 호출 (TRD 5.3, 10).

공식 `google-genai` SDK의 비동기 클라이언트(`client.aio.models.generate_content`)를 쓴다.

- 구조화 출력: `response_mime_type="application/json"`, `response_schema`는 Pydantic 모델.
  응답 텍스트를 같은 모델로 다시 검증해 돌려준다.
- 타임아웃은 호출마다 `asyncio.timeout`. 동시 호출은 `LLM_CONCURRENCY` 세마포어로 막는다.
  세마포어는 프로세스(uvicorn 워커)마다 하나다: 서버 전체 상한은 워커 수 × `LLM_CONCURRENCY`.
  타임아웃은 세마포어 대기까지 포함한다(호출하는 쪽의 시간 예산이 기준이므로).
- HTTP는 SDK 기본 백엔드인 `httpx2`로 나간다(`httpx`는 운영 의존성이 아니다).
  오류 분류: `asyncio` 타임아웃·`httpx2.TimeoutException` → TIMEOUT,
  `APIError` 429(`RESOURCE_EXHAUSTED`) → RATE_LIMITED, 그 밖의 `APIError`·연결 오류 → ERROR.
- 재시도하지 않는다. SDK 재시도도 끈다(`HttpRetryOptions(attempts=1)`), 자동 이어 받기
  (`automatic_continuation`)도 끈다. 재시도 여부는 호출하는 쪽이 정한다.
- 결과는 예외 대신 `LlmResult`로 돌려준다. 분류는 `CallOutcome`
  (OK / INVALID / TIMEOUT / RATE_LIMITED / ERROR). `asyncio.CancelledError`만 그대로 올린다.
- 호출마다 `ai_call_logs`에 메타데이터 한 행을 남긴다. 기록 실패는 결과에 영향을 주지 않는다.
- 프롬프트·응답 원문은 로그에도 DB에도 남기지 않는다 (TRD 8, DB.md 3.4).
"""

import asyncio
import logging
import time
from collections.abc import Awaitable
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

import httpx2
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, ValidationError

from app.config import Settings
from app.db.models import CallOutcome, CallPurpose
from app.llm.call_log import CallLogEntry, CallRecorder

logger = logging.getLogger(__name__)

# 정상 종료로 보는 finish_reason. 그 밖(MAX_TOKENS, SAFETY 등)은 INVALID.
_OK_FINISH = "STOP"
# `ai_call_logs.finish_reason`은 VARCHAR(30) (DB.md 3.4).
_FINISH_REASON_MAX = 30
# 기록이 요청 처리를 붙잡지 않게 하는 상한.
DEFAULT_RECORD_TIMEOUT_SEC = 2.0


class GenerateContent(Protocol):
    """`client.aio.models.generate_content`와 같은 모양. 테스트에서 가짜로 바꾼다."""

    def __call__(
        self, *, model: str, contents: str, config: types.GenerateContentConfig
    ) -> Awaitable[types.GenerateContentResponse]: ...


@dataclass(frozen=True, slots=True)
class CallMeta:
    """호출 메타데이터. `ai_call_logs`의 열과 같다."""

    model: str
    prompt_version: str
    thinking_budget: int | None
    latency_ms: int
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    thoughts_tokens: int | None = None
    cached_tokens: int | None = None
    finish_reason: str | None = None


@dataclass(frozen=True, slots=True)
class LlmResult[T: BaseModel]:
    outcome: CallOutcome
    meta: CallMeta
    value: T | None = None
    # 실패 사유 요약 (예: "429 RESOURCE_EXHAUSTED", "schema: 2 errors"). 원문은 담지 않는다.
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.outcome is CallOutcome.OK and self.value is not None


class GeminiClient:
    """프로세스에 하나 만들어 함께 쓴다 (세마포어가 이 프로세스의 동시 호출을 제한한다).

    `http_transport`는 테스트용이다. SDK가 만드는 `httpx2` 클라이언트에 전송 계층만 바꿔 끼운다.
    """

    def __init__(
        self,
        settings: Settings,
        recorder: CallRecorder,
        *,
        generate: GenerateContent | None = None,
        http_transport: httpx2.AsyncBaseTransport | None = None,
        record_timeout_sec: float = DEFAULT_RECORD_TIMEOUT_SEC,
    ) -> None:
        self._settings = settings
        self._recorder = recorder
        self._record_timeout_sec = record_timeout_sec
        self._semaphore = asyncio.Semaphore(settings.llm_concurrency)
        self._warned_missing_key = False
        self._client: genai.Client | None = None
        api_key = settings.gemini_api_key.get_secret_value()
        if generate is None and api_key:
            self._client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(
                    retry_options=types.HttpRetryOptions(attempts=1),
                    async_client_args=(
                        None if http_transport is None else {"transport": http_transport}
                    ),
                ),
            )
            generate = self._client.aio.models.generate_content
        self._generate = generate

    def model_for(self, purpose: CallPurpose) -> str:
        """용도별 모델 ID. 설정값에서만 정한다 (TRD 11)."""
        if purpose is CallPurpose.COMPOSE:
            return self._settings.gemini_compose_model
        if purpose is CallPurpose.PROFILE:
            return self._settings.gemini_batch_model
        raise ValueError(f"generate_json은 {purpose.value} 용도를 지원하지 않습니다.")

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
        thinking_budget: int | None,
        max_output_tokens: int,
    ) -> LlmResult[T]:
        """구조화 출력 호출 한 번. 실패해도 예외 대신 결과 객체를 돌려준다."""
        model = self.model_for(purpose)
        started = time.perf_counter()
        call_started: float | None = None
        outcome = CallOutcome.ERROR
        value: T | None = None
        error: str | None = None
        response: types.GenerateContentResponse | None = None

        if self._generate is None or not self._settings.gemini_api_key.get_secret_value():
            if not self._warned_missing_key:
                self._warned_missing_key = True
                logger.warning("GEMINI_API_KEY가 비어 있어 LLM을 호출하지 않고 ERROR로 돌려줍니다")
            error = "GEMINI_API_KEY not set"
        else:
            config = types.GenerateContentConfig(
                system_instruction=system,
                response_mime_type="application/json",
                response_schema=schema,
                max_output_tokens=max_output_tokens,
                thinking_config=(
                    None
                    if thinking_budget is None
                    else types.ThinkingConfig(thinking_budget=thinking_budget)
                ),
                candidate_count=1,
                automatic_continuation=False,
            )
            try:
                async with asyncio.timeout(timeout_sec), self._semaphore:
                    call_started = time.perf_counter()
                    response = await self._generate(model=model, contents=user, config=config)
                outcome, value, error = _parse(response, schema)
            except TimeoutError:
                outcome, error = CallOutcome.TIMEOUT, f"timeout after {timeout_sec}s"
            except httpx2.TimeoutException as exc:
                outcome, error = CallOutcome.TIMEOUT, type(exc).__name__
            except httpx2.TransportError as exc:
                outcome, error = CallOutcome.ERROR, type(exc).__name__
            except errors.APIError as exc:
                rate_limited = exc.code == 429 or exc.status == "RESOURCE_EXHAUSTED"
                outcome = CallOutcome.RATE_LIMITED if rate_limited else CallOutcome.ERROR
                error = f"{exc.code} {exc.status}"
            except Exception as exc:
                outcome, error = CallOutcome.ERROR, type(exc).__name__

        ended = time.perf_counter()
        # 지연은 세마포어를 얻은 뒤부터 잰다. 대기 중에 시간이 다 되면 대기 시간이다.
        latency_ms = round((ended - (call_started or started)) * 1000)
        queue_ms = round(((call_started or ended) - started) * 1000)
        meta = _meta(response, model, prompt_version, thinking_budget, latency_ms)

        logger.log(
            logging.INFO if outcome is CallOutcome.OK else logging.WARNING,
            "llm call",
            extra={
                "purpose": purpose.value,
                "course_theme": course_theme,
                "model": model,
                "prompt_version": prompt_version,
                "outcome": outcome.value,
                "error": error,
                "finish_reason": meta.finish_reason,
                "latency_ms": latency_ms,
                "queue_ms": queue_ms,
                "prompt_tokens": meta.prompt_tokens,
                "output_tokens": meta.output_tokens,
                "thoughts_tokens": meta.thoughts_tokens,
                "cached_tokens": meta.cached_tokens,
            },
        )
        await self._record(
            CallLogEntry(
                request_id=request_id,
                purpose=purpose,
                course_theme=course_theme,
                model=model,
                prompt_version=prompt_version,
                thinking_budget=thinking_budget,
                prompt_tokens=meta.prompt_tokens,
                output_tokens=meta.output_tokens,
                thoughts_tokens=meta.thoughts_tokens,
                cached_tokens=meta.cached_tokens,
                finish_reason=meta.finish_reason,
                latency_ms=latency_ms,
                outcome=outcome,
            )
        )
        return LlmResult(outcome=outcome, meta=meta, value=value, error=error)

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
            await self._client.aio.aclose()


def _parse[T: BaseModel](
    response: types.GenerateContentResponse, schema: type[T]
) -> tuple[CallOutcome, T | None, str | None]:
    feedback = response.prompt_feedback
    if feedback is not None and feedback.block_reason is not None:
        return CallOutcome.INVALID, None, f"prompt blocked: {_name(feedback.block_reason)}"
    finish = _finish_reason(response)
    if finish != _OK_FINISH:
        return CallOutcome.INVALID, None, f"finish_reason: {finish}"
    try:
        text = response.text
    except ValueError:
        text = None
    if not text or not text.strip():
        return CallOutcome.INVALID, None, "empty response"
    try:
        return CallOutcome.OK, schema.model_validate_json(text), None
    except ValidationError as exc:
        return CallOutcome.INVALID, None, f"schema: {exc.error_count()} errors"


def _name(value: object) -> str:
    return value.name if isinstance(value, Enum) else str(value)


def _finish_reason(response: types.GenerateContentResponse | None) -> str | None:
    if response is None:
        return None
    feedback = response.prompt_feedback
    if feedback is not None and feedback.block_reason is not None:
        return f"BLOCKED_{_name(feedback.block_reason)}"[:_FINISH_REASON_MAX]
    if not response.candidates or response.candidates[0].finish_reason is None:
        return None
    return _name(response.candidates[0].finish_reason)[:_FINISH_REASON_MAX]


def _meta(
    response: types.GenerateContentResponse | None,
    model: str,
    prompt_version: str,
    thinking_budget: int | None,
    latency_ms: int,
) -> CallMeta:
    usage = response.usage_metadata if response is not None else None
    return CallMeta(
        model=model,
        prompt_version=prompt_version,
        thinking_budget=thinking_budget,
        latency_ms=latency_ms,
        prompt_tokens=usage.prompt_token_count if usage else None,
        output_tokens=usage.candidates_token_count if usage else None,
        thoughts_tokens=usage.thoughts_token_count if usage else None,
        cached_tokens=usage.cached_content_token_count if usage else None,
        finish_reason=_finish_reason(response),
    )
