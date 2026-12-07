"""보강 정보 조회를 실제 MySQL에서 확인한다 (`RUN_MYSQL_TESTS=1`)."""

from datetime import datetime

from app.compose.place_info import PlaceInfo, load_place_info
from app.config import Settings
from app.db.engine import create_engine, create_session_factory
from app.db.models import Base, PlaceCategory, PlaceProfile
from tests.mysql import mysql_settings as mysql_settings
from tests.mysql import requires_mysql

NOW = datetime(2026, 12, 4)


@requires_mysql
async def test_load_place_info(mysql_settings: Settings) -> None:
    engine = create_engine(mysql_settings, null_pool=True)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = create_session_factory(engine)
    async with sessions() as session, session.begin():
        session.add_all(
            PlaceCategory(content_id=i, lcls2="VE07", updated_at=NOW) for i in (1, 2, 3)
        )
        session.add(
            PlaceProfile(
                content_id=1,
                description="설명",
                tags_json={},
                min_stay_min=30,
                typical_stay_min=60,
                has_overview=True,
                source_hash="0" * 64,
                source_changed_at=NOW,
                model="m",
                prompt_version="1",
                updated_at=NOW,
            )
        )
    assert await load_place_info(sessions, [1, 2, 9]) == {
        1: PlaceInfo("VE07", "설명", (30, 60)),
        2: PlaceInfo("VE07"),
    }
    await engine.dispose()
