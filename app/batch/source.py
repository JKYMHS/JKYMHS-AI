"""`jkymhs` 콘텐츠 읽기 (DB.md 2.1). SELECT만 한다.

view(`ai_content_source`, DB.md 5.1)가 생기기 전까지 콘텐츠 테이블 4개를 직접 읽는다.
열 이름과 형식은 Spring `develop`의 엔티티(`Content`, `ContentDetail`, `TourClassification`,
`Region`)를 따른다. 여기 적은 열만 읽는다.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    MetaData,
    String,
    Table,
    Text,
    select,
)
from sqlalchemy.ext.asyncio import AsyncConnection

TARGET_TYPES = ("ATTRACTION", "FESTIVAL")
# 원문 변경 시각이 하나도 없을 때 (DB.md 5.1의 view와 같은 값)
_EPOCH = datetime(1970, 1, 1)


@dataclass(frozen=True, slots=True)
class PlaceSource:
    """장소 하나의 원문 (TRD 7.2)."""

    content_id: int
    name: str
    region_name: str | None
    lcls1_name: str | None
    lcls2: str | None
    lcls2_name: str | None
    lcls3_name: str | None
    io_type: str | None
    pet_allowed: bool | None
    overview: str | None
    fee: str | None
    age_limit: str | None
    event_program: str | None
    changed_at: datetime
    is_deleted: bool

    @property
    def has_overview(self) -> bool:
        return bool(self.overview and self.overview.strip())


def content_tables(schema: str) -> MetaData:
    """읽는 열만 적은 `jkymhs` 테이블. `ai` 모델(`Base`)과 섞지 않아 마이그레이션 대상이 아니다."""
    metadata = MetaData(schema=schema)
    Table(
        "contents",
        metadata,
        Column("id", BigInteger, primary_key=True),
        Column("content_type", String(20)),
        Column("name", String(200)),
        Column("region_id", BigInteger),
        Column("lcls1", String(5)),
        Column("lcls2", String(6)),
        Column("lcls3", String(10)),
        Column("io_type", String(10)),
        Column("pet_allowed", Boolean),
        Column("tour_modified_at", DateTime),
        Column("intro_fetched_at", DateTime),
        Column("is_deleted", Boolean),
    )
    Table(
        "content_details",
        metadata,
        Column("content_id", BigInteger, primary_key=True),
        Column("overview", Text),
        Column("fee", String(500)),
        Column("age_limit", String(100)),
        Column("event_program", Text),
        Column("fetched_at", DateTime),
    )
    Table(
        "tour_classifications",
        metadata,
        Column("code", String(10), primary_key=True),
        Column("name", String(50)),
    )
    Table(
        "regions", metadata, Column("id", BigInteger, primary_key=True), Column("name", String(50))
    )
    return metadata


async def load_places(
    conn: AsyncConnection, schema: str, region: str | None = None
) -> list[PlaceSource]:
    """관광지·축제를 `id` 순으로 읽는다. 삭제 표시된 것과 개요가 없는 것도 포함한다.

    대상 고르기(삭제 제외, 개요 있음)는 호출하는 쪽이 한다. `place_categories`는 전체가 필요하다.
    `region`은 `regions.name`(시·군·구 이름)이며 같은 이름의 지역이 여럿이면 모두 읽는다.
    """
    tables = content_tables(schema).tables
    c = tables[f"{schema}.contents"]
    d = tables[f"{schema}.content_details"]
    r = tables[f"{schema}.regions"]
    classes = tables[f"{schema}.tour_classifications"]
    l1, l2, l3 = classes.alias("l1"), classes.alias("l2"), classes.alias("l3")

    query = (
        select(
            c.c.id,
            c.c.name,
            r.c.name.label("region_name"),
            l1.c.name.label("lcls1_name"),
            c.c.lcls2,
            l2.c.name.label("lcls2_name"),
            l3.c.name.label("lcls3_name"),
            c.c.io_type,
            c.c.pet_allowed,
            d.c.overview,
            d.c.fee,
            d.c.age_limit,
            d.c.event_program,
            c.c.tour_modified_at,
            c.c.intro_fetched_at,
            d.c.fetched_at,
            c.c.is_deleted,
        )
        .select_from(
            c.outerjoin(d, d.c.content_id == c.c.id)
            .outerjoin(r, r.c.id == c.c.region_id)
            .outerjoin(l1, l1.c.code == c.c.lcls1)
            .outerjoin(l2, l2.c.code == c.c.lcls2)
            .outerjoin(l3, l3.c.code == c.c.lcls3)
        )
        .where(c.c.content_type.in_(TARGET_TYPES))
        .order_by(c.c.id)
    )
    if region is not None:
        query = query.where(r.c.name == region)

    result = []
    for row in await conn.execute(query):
        times = (row.tour_modified_at, row.intro_fetched_at, row.fetched_at)
        place = PlaceSource(
            content_id=row.id,
            name=row.name,
            region_name=row.region_name,
            lcls1_name=row.lcls1_name,
            lcls2=row.lcls2,
            lcls2_name=row.lcls2_name,
            lcls3_name=row.lcls3_name,
            io_type=row.io_type,
            pet_allowed=row.pet_allowed,
            overview=row.overview,
            fee=row.fee,
            age_limit=row.age_limit,
            event_program=row.event_program,
            changed_at=max((t for t in times if t is not None), default=_EPOCH),
            is_deleted=bool(row.is_deleted),
        )
        result.append(place)
    return result
