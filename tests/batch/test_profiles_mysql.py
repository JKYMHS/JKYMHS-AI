"""장소 보강 배치 통합 테스트: 임시 MySQL에서 실제 SQL을 실행하고 LLM만 가짜로 바꾼다.

`jkymhs` 테이블은 Spring `develop`의 엔티티(`Content`, `ContentDetail`, `TourClassification`,
`Region`)와 같은 열 이름·형식으로 만들고(배치가 읽지 않는 열도 일부 둔다), 배치는 DB.md 6의
권한(`ai` 전체, 콘텐츠 테이블 4개 SELECT)만 가진 계정으로 실행한다.

    RUN_MYSQL_TESTS=1 uv run pytest tests/batch/test_profiles_mysql.py
"""

import argparse
import asyncio
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.batch.profiles import (
    AlreadyRunningError,
    RunSummary,
    _main,
    dry_run,
    run_categories,
    run_profiles,
)
from app.config import Settings
from app.db.engine import create_engine, create_session_factory
from app.db.models import (
    AiCallLog,
    BatchRun,
    BatchRunStatus,
    CallOutcome,
    CallPurpose,
    PlaceCategory,
    PlaceProfile,
)
from tests.batch.fakes import FakeBatches, errored, profile_json, succeeded
from tests.mysql import alembic, mysql_settings, requires_mysql

__all__ = ["mysql_settings"]  # 가져온 픽스처

pytestmark = requires_mysql

JKYMHS_DDL = [
    "DROP DATABASE IF EXISTS jkymhs",
    "CREATE DATABASE jkymhs CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci",
    """CREATE TABLE jkymhs.contents (
        id BIGINT NOT NULL PRIMARY KEY,
        content_type VARCHAR(20) NOT NULL,
        tour_content_type_id INT NOT NULL,
        name VARCHAR(200) NOT NULL,
        address VARCHAR(255),
        latitude DECIMAL(10,7) NOT NULL,
        longitude DECIMAL(10,7) NOT NULL,
        sido_region_id BIGINT,
        region_id BIGINT,
        lcls1 VARCHAR(5),
        lcls2 VARCHAR(6),
        lcls3 VARCHAR(10),
        io_type VARCHAR(10),
        pet_allowed TINYINT(1),
        intro_fetched_at DATETIME(6),
        popularity_score INT NOT NULL DEFAULT 0,
        wish_count INT NOT NULL DEFAULT 0,
        tour_modified_at DATETIME(6),
        is_deleted TINYINT(1) NOT NULL,
        created_at DATETIME(6),
        updated_at DATETIME(6)
    )""",
    """CREATE TABLE jkymhs.content_details (
        content_id BIGINT NOT NULL PRIMARY KEY,
        overview TEXT,
        homepage VARCHAR(500),
        fee VARCHAR(500),
        contact VARCHAR(100),
        host VARCHAR(255),
        age_limit VARCHAR(100),
        event_program TEXT,
        fetched_at DATETIME(6)
    )""",
    """CREATE TABLE jkymhs.tour_classifications (
        code VARCHAR(10) NOT NULL PRIMARY KEY,
        depth TINYINT NOT NULL,
        parent_code VARCHAR(10),
        name VARCHAR(50) NOT NULL,
        io_type VARCHAR(10)
    )""",
    """CREATE TABLE jkymhs.regions (
        id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        parent_id BIGINT,
        ldong_regn_cd VARCHAR(5) NOT NULL,
        ldong_signgu_cd VARCHAR(3) NOT NULL,
        name VARCHAR(50) NOT NULL,
        short_name VARCHAR(20) NOT NULL,
        depth TINYINT NOT NULL,
        sort_order INT NOT NULL
    )""",
    """INSERT INTO jkymhs.regions VALUES
        (1, NULL, '11', '', '서울특별시', '서울', 1, 1),
        (2, 1, '11', '110', '종로구', '종로구', 2, 1),
        (3, 1, '11', '140', '중구', '중구', 2, 2)""",
    """INSERT INTO jkymhs.tour_classifications VALUES
        ('HS', 1, NULL, '역사관광', NULL),
        ('HS01', 2, 'HS', '역사유적지', NULL),
        ('HS010100', 3, 'HS01', '고궁', 'OUTDOOR')""",
    "DROP USER IF EXISTS 'ai_server'@'%'",
    "CREATE USER 'ai_server'@'%' IDENTIFIED BY 'test-only'",
    "GRANT ALL PRIVILEGES ON ai.* TO 'ai_server'@'%'",
    "GRANT SELECT ON jkymhs.contents TO 'ai_server'@'%'",
    "GRANT SELECT ON jkymhs.content_details TO 'ai_server'@'%'",
    "GRANT SELECT ON jkymhs.tour_classifications TO 'ai_server'@'%'",
    "GRANT SELECT ON jkymhs.regions TO 'ai_server'@'%'",
    "ALTER USER 'ai_server'@'%' WITH MAX_USER_CONNECTIONS 10",
]


async def _add_place(
    admin: AsyncEngine,
    content_id: int,
    *,
    content_type: str = "ATTRACTION",
    region_id: int = 2,
    deleted: bool = False,
    overview: str | None = "소개글",
    detail: bool = True,
) -> None:
    async with admin.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO jkymhs.contents (id, content_type, tour_content_type_id, name, "
                "latitude, longitude, sido_region_id, region_id, lcls1, lcls2, lcls3, io_type, "
                "pet_allowed, intro_fetched_at, tour_modified_at, is_deleted) VALUES (:id, :type, "
                "12, :name, 37.5, 127.0, 1, :region, 'HS', 'HS01', 'HS010100', 'OUTDOOR', 0, "
                "'2026-11-20 03:00:00', '2026-11-01 00:00:00', :deleted)"
            ),
            {
                "id": content_id,
                "type": content_type,
                "name": f"장소{content_id}",
                "region": region_id,
                "deleted": deleted,
            },
        )
        if detail:
            await conn.execute(
                text(
                    "INSERT INTO jkymhs.content_details (content_id, overview, fetched_at) "
                    "VALUES (:id, :overview, '2026-11-25 12:00:00.123456')"
                ),
                {"id": content_id, "overview": overview},
            )


async def _execute(engine: AsyncEngine, sql: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(sql))


async def _rows(engine: AsyncEngine, model: type[Any]) -> list[Any]:
    async with create_session_factory(engine)() as session:
        key = model.__mapper__.primary_key[0]
        return list(await session.scalars(select(model).order_by(key)))


@pytest.fixture
async def dbs(mysql_settings: Settings) -> AsyncIterator[tuple[AsyncEngine, AsyncEngine, Settings]]:
    """(관리자 엔진, 배치 계정 엔진, 배치 설정). 테스트마다 두 스키마를 새로 만든다."""
    alembic(mysql_settings, "upgrade", "head")
    admin = create_engine(mysql_settings, null_pool=True)
    settings = mysql_settings.model_copy(update={"ai_db_user": "ai_server"})
    engine = create_engine(settings, null_pool=True)
    try:
        for statement in JKYMHS_DDL:
            await _execute(admin, statement)
        for table in ("place_profiles", "place_categories", "ai_call_logs", "batch_runs"):
            await _execute(admin, f"TRUNCATE TABLE {table}")
        yield admin, engine, settings
    finally:
        await engine.dispose()
        await admin.dispose()


async def _seed(admin: AsyncEngine) -> None:
    await _add_place(admin, 101)
    await _add_place(admin, 102, content_type="FESTIVAL")
    await _add_place(admin, 103)
    await _add_place(admin, 104, overview=None)
    await _add_place(admin, 105, overview="   ")
    await _add_place(admin, 106, detail=False)
    await _add_place(admin, 107, deleted=True)
    await _add_place(admin, 108, content_type="RESTAURANT")
    await _add_place(admin, 109, region_id=3)


async def _run(
    engine: AsyncEngine, settings: Settings, fake: FakeBatches, **kwargs: Any
) -> RunSummary:
    async with fake.client() as client:
        return await run_profiles(engine, client, settings, poll_sec=0, **kwargs)


async def test_dry_run_reports_without_writing(
    dbs: tuple[AsyncEngine, AsyncEngine, Settings],
) -> None:
    admin, engine, settings = dbs
    await _seed(admin)

    report = await dry_run(engine, settings, region="종로구", limit=2)

    assert "대상(관광지·축제, 삭제 제외): 6곳" in report
    assert "개요 있음: 3곳 (50.0%)" in report
    assert "새로 만들거나 다시 만들 곳: 3곳" in report
    assert "이번 실행에서 처리할 곳: 2곳" in report
    assert "예상 비용: 약 $0.01" in report
    for model in (PlaceProfile, PlaceCategory, AiCallLog, BatchRun):
        assert await _rows(admin, model) == []


async def test_categories_only(dbs: tuple[AsyncEngine, AsyncEngine, Settings]) -> None:
    admin, engine, settings = dbs
    await _seed(admin)

    assert await run_categories(engine, settings) == 8

    rows = await _rows(admin, PlaceCategory)
    # 개요가 없거나 삭제 표시된 장소도 담고, 음식점은 담지 않는다.
    assert [r.content_id for r in rows] == [101, 102, 103, 104, 105, 106, 107, 109]
    assert {r.lcls2 for r in rows} == {"HS01"}

    await _execute(admin, "UPDATE jkymhs.contents SET lcls2 = NULL WHERE id = 101")
    await run_categories(engine, settings)
    rows = await _rows(admin, PlaceCategory)
    assert len(rows) == 8
    assert rows[0].lcls2 is None


async def test_run_then_only_changed(dbs: tuple[AsyncEngine, AsyncEngine, Settings]) -> None:
    admin, engine, settings = dbs
    await _seed(admin)
    fake = FakeBatches()

    summary = await _run(engine, settings, fake, region="종로구", batch_size=2)

    assert summary == RunSummary(BatchRunStatus.SUCCESS, processed=3, failed=0, api_calls=3)
    assert [len(batch) for batch in fake.batches] == [2, 1]
    assert sorted(fake.custom_ids) == ["101", "102", "103"]
    source = fake.batches[0][0]["params"]["messages"][0]["content"]
    assert "지역: 종로구" in source
    assert "분류: 역사관광 > 역사유적지 > 고궁" in source
    assert "반려동물 동반: 불가" in source

    profiles = await _rows(admin, PlaceProfile)
    assert [p.content_id for p in profiles] == [101, 102, 103]
    first = profiles[0]
    assert first.description == "조선 시대 궁궐 건물과 연못이 있는 곳."
    assert first.tags_json == {
        "mood": ["고즈넉함"],
        "activity": ["고궁 산책"],
        "companion": {"kids": True, "parents": True, "couple": None},
        "accessible": None,
    }
    assert (first.min_stay_min, first.typical_stay_min, first.has_overview) == (40, 90, True)
    assert first.source_changed_at == datetime(2026, 11, 25, 12, 0, 0, 123456)
    assert (first.model, first.prompt_version) == ("claude-sonnet-5-5", "1")
    assert len(first.source_hash) == 64
    assert [r.content_id for r in await _rows(admin, PlaceCategory)] == list(range(101, 108))

    logs = await _rows(admin, AiCallLog)
    assert len(logs) == 3
    assert all(log.is_batch and log.purpose is CallPurpose.PROFILE for log in logs)
    assert all(log.outcome is CallOutcome.OK and log.request_id is None for log in logs)
    assert (logs[0].prompt_tokens, logs[0].output_tokens, logs[0].effort) == (700, 300, "medium")
    (run,) = await _rows(admin, BatchRun)
    assert (run.job, run.status) == ("profile", BatchRunStatus.SUCCESS)
    assert (run.processed_count, run.failed_count, run.api_call_count) == (3, 0, 3)
    assert run.finished_at is not None
    assert run.error_message is None

    # 두 번째 실행: 바뀐 것이 없으면 부르지 않는다. 시각만 바뀐 것은 다시 만들지 않는다.
    await _execute(admin, "UPDATE jkymhs.contents SET intro_fetched_at = NOW()")
    again = FakeBatches()
    summary = await _run(engine, settings, again, region="종로구")
    assert summary == RunSummary(BatchRunStatus.SUCCESS)
    assert again.batches == []

    # 원문이 바뀐 장소와 개요가 새로 생긴 장소만 처리한다.
    await _execute(admin, "UPDATE jkymhs.content_details SET overview='새 글' WHERE content_id=102")
    await _execute(admin, "UPDATE jkymhs.content_details SET overview='생김' WHERE content_id=104")
    changed = FakeBatches(lambda cid, params: succeeded(profile_json(description=f"갱신 {cid}")))
    summary = await _run(engine, settings, changed, region="종로구")
    assert sorted(changed.custom_ids) == ["102", "104"]
    assert summary.processed == 2
    updated = {p.content_id: p for p in await _rows(admin, PlaceProfile)}
    assert [updated[i].description for i in (102, 104)] == ["갱신 102", "갱신 104"]
    assert updated[101].description == first.description


async def test_partial_failure_is_retried_next_run(
    dbs: tuple[AsyncEngine, AsyncEngine, Settings],
) -> None:
    admin, engine, settings = dbs
    await _seed(admin)
    responses = {
        "101": succeeded(),
        "102": errored(),
        "103": succeeded('{"description": "x"}'),
        "109": succeeded("", stop_reason="refusal"),
    }
    fake = FakeBatches(lambda cid, params: responses[cid])

    summary = await _run(engine, settings, fake)  # 전국

    assert summary == RunSummary(BatchRunStatus.PARTIAL, processed=1, failed=3, api_calls=4)
    assert [p.content_id for p in await _rows(admin, PlaceProfile)] == [101]
    logs = await _rows(admin, AiCallLog)
    # 응답을 받은 호출만 기록한다 (errored는 과금되지 않는다).
    assert sorted((log.outcome.value, log.stop_reason) for log in logs) == [
        ("INVALID", "end_turn"),
        ("INVALID", "refusal"),
        ("OK", "end_turn"),
    ]
    (run,) = await _rows(admin, BatchRun)
    assert run.status is BatchRunStatus.PARTIAL
    assert (run.processed_count, run.failed_count, run.api_call_count) == (1, 3, 4)
    assert run.error_message is not None
    assert "errored: api_error: 1" in run.error_message
    assert "refusal" in run.error_message

    retry = FakeBatches()
    summary = await _run(engine, settings, retry)
    assert sorted(retry.custom_ids) == ["102", "103", "109"]
    assert summary.status is BatchRunStatus.SUCCESS


async def test_all_failed(dbs: tuple[AsyncEngine, AsyncEngine, Settings]) -> None:
    admin, engine, settings = dbs
    await _seed(admin)

    summary = await _run(engine, settings, FakeBatches(lambda cid, params: errored()), limit=2)

    assert summary == RunSummary(BatchRunStatus.FAILED, processed=0, failed=2, api_calls=2)


async def test_failed_batch_is_isolated(
    dbs: tuple[AsyncEngine, AsyncEngine, Settings],
) -> None:
    admin, engine, settings = dbs
    await _seed(admin)
    fake = FakeBatches()
    fake.fail_create = {1}

    summary = await _run(engine, settings, fake, region="종로구", batch_size=1)

    # 둘째 묶음(102)만 잃고 셋째 묶음(103)은 처리한다.
    assert summary == RunSummary(BatchRunStatus.PARTIAL, processed=2, failed=1, api_calls=2)
    assert [p.content_id for p in await _rows(admin, PlaceProfile)] == [101, 103]
    (run,) = await _rows(admin, BatchRun)
    assert run.status is BatchRunStatus.PARTIAL
    assert (run.processed_count, run.failed_count, run.api_call_count) == (2, 1, 2)
    assert run.error_message == "BadRequestError: 1"


async def test_two_consecutive_batch_failures_stop_the_run(
    dbs: tuple[AsyncEngine, AsyncEngine, Settings],
) -> None:
    admin, engine, settings = dbs
    await _seed(admin)
    fake = FakeBatches()
    fake.fail_create = {0, 1}

    summary = await _run(engine, settings, fake, region="종로구", batch_size=1)

    assert summary == RunSummary(BatchRunStatus.FAILED, processed=0, failed=2, api_calls=0)
    assert fake.create_calls == 2  # 셋째 묶음은 보내지 않는다
    assert await _rows(admin, PlaceProfile) == []
    (run,) = await _rows(admin, BatchRun)
    assert run.status is BatchRunStatus.FAILED
    assert run.error_message == "BadRequestError: 2"


async def test_non_consecutive_failures_do_not_stop(
    dbs: tuple[AsyncEngine, AsyncEngine, Settings],
) -> None:
    admin, engine, settings = dbs
    await _seed(admin)
    fake = FakeBatches()
    fake.fail_create = {0, 2}

    summary = await _run(engine, settings, fake, region="종로구", batch_size=1)

    assert (summary.processed, summary.failed, summary.status) == (
        1,
        2,
        BatchRunStatus.PARTIAL,
    )
    assert fake.create_calls == 3


@pytest.mark.parametrize("record_fails", [False, True])
async def test_cancellation_stops_immediately_and_cancels_batch(
    dbs: tuple[AsyncEngine, AsyncEngine, Settings],
    monkeypatch: pytest.MonkeyPatch,
    record_fails: bool,
) -> None:
    admin, engine, settings = dbs
    await _seed(admin)
    fake = FakeBatches(polls=10**9)

    async def go() -> RunSummary:
        async with fake.client() as client:
            return await run_profiles(engine, client, settings, region="종로구", poll_sec=0.01)

    task = asyncio.create_task(go())
    while not fake.retrieved:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    if record_fails:
        real_execute = AsyncSession.execute

        async def execute(self: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
            table = getattr(statement, "table", None)
            if (
                getattr(statement, "is_update", False)
                and getattr(table, "name", "") == "batch_runs"
            ):
                raise RuntimeError("db down")
            return await real_execute(self, statement, *args, **kwargs)

        monkeypatch.setattr(AsyncSession, "execute", execute)
    task.cancel()

    # 기록을 못 남겨도 원래 예외(취소)가 그대로 올라온다.
    with pytest.raises(asyncio.CancelledError):
        await task

    assert fake.canceled == ["b0"]  # 묶음 하나뿐이고 격리되지 않는다
    monkeypatch.undo()
    (run,) = await _rows(admin, BatchRun)
    if record_fails:
        assert run.status is BatchRunStatus.RUNNING
    else:
        assert run.status is BatchRunStatus.FAILED
        assert run.error_message == "CancelledError: 1"
        assert run.finished_at is not None


async def test_stale_profiles_are_deleted_within_region(
    dbs: tuple[AsyncEngine, AsyncEngine, Settings],
) -> None:
    admin, engine, settings = dbs
    await _seed(admin)
    assert (await _run(engine, settings, FakeBatches())).processed == 4  # 101 102 103 109

    await _execute(admin, "UPDATE jkymhs.contents SET is_deleted = 1 WHERE id IN (101, 109)")
    await _execute(admin, "UPDATE jkymhs.content_details SET overview = NULL WHERE content_id=102")

    report = await dry_run(engine, settings, region="종로구")
    assert "지울 설명(삭제됨·개요 없음): 2곳" in report
    assert len(await _rows(admin, PlaceProfile)) == 4  # dry-run은 지우지 않는다

    summary = await _run(engine, settings, FakeBatches(), region="종로구")

    assert (summary.deleted, summary.processed) == (2, 0)
    # 109(중구)는 지역 밖이라 남는다.
    assert [p.content_id for p in await _rows(admin, PlaceProfile)] == [103, 109]
    assert "지울 설명(삭제됨·개요 없음): 1곳" in await dry_run(engine, settings)

    summary = await _run(engine, settings, FakeBatches())  # 전국
    assert summary.deleted == 1
    assert [p.content_id for p in await _rows(admin, PlaceProfile)] == [103]


async def _add_run(admin: AsyncEngine, job: str, status: str, hours_ago: int) -> None:
    await _execute(
        admin,
        "INSERT INTO batch_runs (job, status, started_at) VALUES "
        f"('{job}', '{status}', NOW(6) - INTERVAL {hours_ago} HOUR)",
    )


async def test_overlapping_run_is_refused(
    dbs: tuple[AsyncEngine, AsyncEngine, Settings],
) -> None:
    admin, engine, settings = dbs
    await _seed(admin)
    await _add_run(admin, "profile", "RUNNING", 1)
    fake = FakeBatches()

    with pytest.raises(AlreadyRunningError):
        await _run(engine, settings, fake)

    assert fake.create_calls == 0
    assert await _rows(admin, PlaceProfile) == []
    assert await _rows(admin, PlaceCategory) == []
    assert len(await _rows(admin, BatchRun)) == 1  # 새 기록을 만들지 않는다

    args = argparse.Namespace(region=None, limit=None, dry_run=False, categories_only=False)
    keyed = settings.model_copy(update={"anthropic_api_key": SecretStr("test-key")})
    assert await _main(args, keyed) == 1


async def test_old_or_finished_runs_do_not_block(
    dbs: tuple[AsyncEngine, AsyncEngine, Settings],
) -> None:
    admin, engine, settings = dbs
    await _seed(admin)
    await _add_run(admin, "profile", "RUNNING", 25)  # 죽은 실행
    await _add_run(admin, "profile", "SUCCESS", 1)
    await _add_run(admin, "other", "RUNNING", 1)

    summary = await _run(engine, settings, FakeBatches(), limit=1)

    assert summary.status is BatchRunStatus.SUCCESS
