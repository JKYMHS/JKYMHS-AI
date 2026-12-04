"""후보 장소의 보강 정보와 분류 (TRD 5.2).

장소 보강 배치가 채운 `ai.place_profiles`·`ai.place_categories`를 `contentId`로 읽는다.
`jkymhs`는 읽지 않는다. 읽지 못하면 로그만 남기고 빈 값으로 코스를 짠다.
"""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import PlaceCategory, PlaceProfile

logger = logging.getLogger(__name__)

_TIMEOUT_SEC = 0.5
"""보강 조회의 상한 (TRD 5.7)."""


@dataclass(frozen=True, slots=True)
class PlaceInfo:
    lcls2: str | None = None
    """중분류 코드. `profile.topCategories`와 맞춘다."""
    description: str | None = None
    """원문 사실만 담은 설명. 소개글이 없는 장소는 `None`."""
    stay: tuple[int, int] | None = None
    """(짧게, 보통) 머무는 시간(분)."""


async def load_place_info(
    sessions: async_sessionmaker[AsyncSession], content_ids: Sequence[int]
) -> dict[int, PlaceInfo]:
    query = (
        select(
            PlaceCategory.content_id,
            PlaceCategory.lcls2,
            PlaceProfile.description,
            PlaceProfile.min_stay_min,
            PlaceProfile.typical_stay_min,
        )
        .outerjoin(PlaceProfile, PlaceProfile.content_id == PlaceCategory.content_id)
        .where(PlaceCategory.content_id.in_(content_ids))
    )
    try:
        async with asyncio.timeout(_TIMEOUT_SEC), sessions() as session:
            rows = (await session.execute(query)).all()
    except Exception as exc:
        logger.warning("place info unavailable", extra={"error": type(exc).__name__})
        return {}
    return {
        row.content_id: PlaceInfo(
            lcls2=row.lcls2,
            description=row.description,
            stay=None if row.description is None else (row.min_stay_min, row.typical_stay_min),
        )
        for row in rows
    }
