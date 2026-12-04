"""코스 구성 결과 요약 기록 (`ai.course_outputs`, DB.md 3.3).

장소 ID·일차·체류 시간과 위반만 남긴다. 추천 이유, 사용자 정보, 출발지는 넣지 않는다.
응답을 보낸 뒤에 쓰며, 실패해도 로그만 남긴다.
"""

import asyncio
import logging
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.compose.pipeline import ComposeResult
from app.contract import AiCourseRequest
from app.db.models import CourseOutput
from app.llm.call_log import now_kst

logger = logging.getLogger(__name__)

_TIMEOUT_SEC = 5.0


async def record_output(
    sessions: async_sessionmaker[AsyncSession], request: AiCourseRequest, result: ComposeResult
) -> None:
    row = CourseOutput(
        request_id=request.request_id,
        attempt=2 if request.violations else 1,
        courses_json=[
            [
                [day.day_number, item.content_id, item.stay_minutes]
                for day in course.days
                for item in day.items
            ]
            for course in result.response.courses
        ],
        self_violations=result.violations,
        remaining_violations=result.remaining,
        overlap_max=Decimal(str(round(result.overlap_max, 3))),
        candidate_count=len(request.candidates),
        latency_ms=result.latency_ms,
        created_at=now_kst(),
    )
    try:
        async with asyncio.timeout(_TIMEOUT_SEC), sessions() as session, session.begin():
            session.add(row)
    except Exception:
        logger.warning("course_outputs 기록 실패", exc_info=True)
