"""`jkymhs` 콘텐츠 테이블 읽기 (평가용). SELECT만 하고, 연결은 하나만 쓴다 (DB.md 1, 6)."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.config import Settings
from app.db.engine import make_db_url
from app.eval.builder import Place, Region, as_time

_PLACES = text(
    "SELECT c.id, c.content_type, c.name, c.latitude, c.longitude, c.sido_region_id, "
    "c.region_id, tc.name AS category, c.io_type, c.event_start_date, c.event_end_date, "
    "c.event_start_time, c.event_end_time, c.open_time, c.close_time, c.last_entry_time, "
    "c.rest_days, c.popularity_score "
    "FROM contents c LEFT JOIN tour_classifications tc ON tc.code = c.lcls3 "
    "WHERE c.is_deleted = 0 AND c.content_type IN ('ATTRACTION', 'FESTIVAL')"
)
_REGIONS = text("SELECT id, parent_id, name FROM regions")


async def load(settings: Settings) -> tuple[list[Place], list[Region]]:
    url = make_db_url(settings).set(database=settings.jkymhs_db_name)
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SET SESSION TRANSACTION READ ONLY"))
            places = [
                Place(
                    content_id=row.id,
                    content_type=row.content_type,
                    name=row.name,
                    lat=float(row.latitude),
                    lng=float(row.longitude),
                    sido_id=row.sido_region_id,
                    region_id=row.region_id,
                    category=row.category,
                    io=row.io_type,
                    event_start_date=row.event_start_date,
                    event_end_date=row.event_end_date,
                    event_start_time=as_time(row.event_start_time),
                    event_end_time=as_time(row.event_end_time),
                    open_time=as_time(row.open_time),
                    close_time=as_time(row.close_time),
                    last_entry_time=as_time(row.last_entry_time),
                    rest_days=row.rest_days,
                    popularity=row.popularity_score,
                )
                for row in await connection.execute(_PLACES)
            ]
            regions = [
                Region(row.id, row.parent_id, row.name)
                for row in await connection.execute(_REGIONS)
            ]
    finally:
        await engine.dispose()
    return places, regions
