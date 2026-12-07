"""LLM 코스 구성 (TRD 5.1).

코스 3개를 동시에 만들고, 실패한 코스만 시간이 남으면 한 번 더 만든 뒤,
자체 점검·보정 → 겹침 줄이기 → 추천 이유 검사를 거친다.
하나라도 못 만들면 `ComposeError`이고, Spring이 기본 추천 코스를 쓴다 (TRD 6).
"""

import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.compose.diversify import diversify
from app.compose.place_info import PlaceInfo, load_place_info
from app.compose.prompt_input import build_user_prompt
from app.compose.reasons import sanitize_reasons
from app.compose.repair import repair
from app.compose.themes import load_themes
from app.config import Settings
from app.contract import AiCourseRequest, AiCourseResponse, Course
from app.db.models import CallPurpose
from app.llm import LlmClient, Prompt
from app.rules import check_course

logger = logging.getLogger(__name__)

_FINISH_SEC = 1.0
"""LLM 호출 뒤 점검·보정과 응답에 남겨 두는 시간 (TRD 5.7)."""
_MIN_RETRY_SEC = 4.0
"""남은 시간이 이보다 짧으면 실패한 코스를 다시 만들지 않는다."""


class ComposeError(Exception):
    """코스를 다 만들지 못했다. `code`는 오류 응답의 코드다 (TRD 6)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ComposeResult:
    response: AiCourseResponse
    violations: list[str]
    """LLM이 만든 코스의 위반 (보정 전)."""
    remaining: list[str]
    """돌려주는 코스에 남은 위반."""
    overlap_max: float
    reasons_replaced: int
    latency_ms: int


class LlmComposer:
    def __init__(
        self,
        settings: Settings,
        client: LlmClient,
        prompt: Prompt,
        sessions: async_sessionmaker[AsyncSession] | None = None,
    ) -> None:
        """`sessions`가 없으면 장소 보강 정보 없이 짠다."""
        self._settings = settings
        self._client = client
        self._prompt = prompt
        self._sessions = sessions

    async def compose(self, request: AiCourseRequest) -> ComposeResult:
        started = time.monotonic()
        try:
            async with asyncio.timeout(self._settings.compose_deadline_sec):
                drafts = await self._drafts(request, started)
        except TimeoutError:
            raise ComposeError("DEADLINE") from None

        repaired = [repair(request, draft, i) for i, draft in enumerate(drafts)]
        diversified = diversify(request, [r.course for r in repaired], settings=self._settings)
        reasons = sanitize_reasons(
            diversified.courses,
            request.candidates,
            companion=request.conditions.companion,
            settings=self._settings,
        )
        return ComposeResult(
            response=AiCourseResponse(courses=reasons.courses),
            violations=[v.message for r in repaired for v in r.violations_before],
            remaining=[
                v.message
                for i, course in enumerate(reasons.courses)
                for v in check_course(request, course, i + 1)
            ],
            overlap_max=diversified.max_after,
            reasons_replaced=reasons.replaced,
            latency_ms=round((time.monotonic() - started) * 1000),
        )

    async def _drafts(self, request: AiCourseRequest, started: float) -> list[Course]:
        info: Mapping[int, PlaceInfo] = {}
        if self._sessions is not None:
            ids = [c.content_id for c in request.candidates]
            info = await load_place_info(self._sessions, ids)
        drafts: list[Course | None] = [None] * request.rules.courses
        for attempt in range(2):
            elapsed = time.monotonic() - started
            remaining = self._settings.compose_deadline_sec - _FINISH_SEC - elapsed
            if attempt > 0 and remaining < _MIN_RETRY_SEC:
                break
            timeout = min(self._settings.compose_call_timeout_sec, remaining)
            missing = [i for i, draft in enumerate(drafts) if draft is None]
            results = await asyncio.gather(
                *(self._draft(request, i, timeout, info) for i in missing)
            )
            for i, course in zip(missing, results, strict=True):
                drafts[i] = course
            if None not in drafts:
                break
        done = [draft for draft in drafts if draft is not None]
        if len(done) < len(drafts):
            logger.warning("courses missing", extra={"made": len(done), "wanted": len(drafts)})
            raise ComposeError("LLM_UNAVAILABLE")
        return done

    async def _draft(
        self,
        request: AiCourseRequest,
        index: int,
        timeout_sec: float,
        info: Mapping[int, PlaceInfo],
    ) -> Course | None:
        theme = load_themes().for_course(index)
        result = await self._client.generate_json(
            purpose=CallPurpose.COMPOSE,
            prompt_version=self._prompt.version,
            system=self._prompt.text,
            user=build_user_prompt(request, theme, index + 1, info),
            schema=Course,
            request_id=request.request_id,
            course_theme=theme.key,
            timeout_sec=timeout_sec,
            max_output_tokens=self._settings.compose_max_output_tokens,
        )
        return result.value if result.ok else None
