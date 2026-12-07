"""장소 보강 배치: 설명문·태그·권장 체류 시간을 `ai.place_profiles`에 만든다 (TRD 7).

    python -m app.batch.profiles --region 종로구 --limit 20 --dry-run   # 대상과 예상 비용만
    python -m app.batch.profiles --region 종로구                        # 실행
    python -m app.batch.profiles --categories-only                      # place_categories만 갱신

- 대상: 관광지·축제 중 삭제되지 않았고 개요가 있는 장소. 개요가 없으면 지어낼 위험만 있어
  LLM을 부르지 않고 행도 만들지 않는다.
- 변경 감지: LLM에 보내는 원문과 프롬프트 버전의 해시(`source_hash`)가 같으면 다시 만들지 않는다.
- `place_categories`는 개요·삭제 여부와 관계없이 관광지·축제 전체를 복사한다.
- 묶음(`BATCH_SIZE`)마다 저장하므로 중간에 끊겨도 그때까지의 결과가 남는다. 실패한 장소는
  행이 바뀌지 않아 다음 실행에서 다시 처리한다.
- `jkymhs`는 읽기만 한다. 원문과 응답 원문은 로그에 남기지 않는다.
"""

import argparse
import asyncio
import hashlib
import logging
import re
import signal
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Any, Self

import anthropic
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from app.batch.source import PlaceSource, load_places
from app.config import Settings, get_settings
from app.db.engine import create_engine, create_session_factory
from app.db.models import (
    AiCallLog,
    BatchRun,
    BatchRunStatus,
    CallPurpose,
    PlaceCategory,
    PlaceProfile,
)
from app.llm.batch import BatchItem, run_batch
from app.llm.call_log import CallLogEntry, now_kst
from app.llm.prompts import Prompt, get_prompt_loader
from app.logging import configure_logging

# `python -m`으로 실행하면 `__name__`이 `__main__`이므로 이름을 고정한다.
logger = logging.getLogger("app.batch.profiles")

# 묶음 하나의 장소 수. 묶음마다 저장한다.
BATCH_SIZE = 500
POLL_SEC = 60.0
# thinking 토큰을 포함한 상한. 쓰지 않은 만큼은 과금되지 않는다.
MAX_OUTPUT_TOKENS = 8000
# 한 번에 쓰는 `place_categories` 행 수
_CATEGORY_CHUNK = 1000

# 예상 비용 (`--dry-run`). Claude Sonnet 5.5 정가 $2·$10에서 Batches 50% 할인, 100만 토큰당 USD.
_INPUT_USD_PER_MTOK = 1.0
_OUTPUT_USD_PER_MTOK = 5.0
# 어림값: 한국어는 글자당 1토큰으로 넉넉히 잡고, 출력(thinking 포함)은 장소당 800토큰.
_OUTPUT_TOKENS_PER_CALL = 800

_IO = {"INDOOR": "실내", "OUTDOOR": "실외", "MIXED": "실내외 혼합"}
_NONE = "정보 없음"


class Companion(BaseModel):
    kids: bool | None
    parents: bool | None
    couple: bool | None


class ProfileOutput(BaseModel):
    """장소 하나의 구조화 출력. 태그 형식은 DB.md 3.1."""

    model_config = ConfigDict(str_strip_whitespace=True)

    description: str = Field(min_length=1, max_length=400)
    mood: list[str] = Field(max_length=6)
    activity: list[str] = Field(max_length=6)
    companion: Companion
    accessible: bool | None
    min_stay_min: int = Field(ge=10, le=600)
    typical_stay_min: int = Field(ge=10, le=600)

    @model_validator(mode="after")
    def _check_stay(self) -> Self:
        if self.min_stay_min > self.typical_stay_min:
            raise ValueError("min_stay_min must not exceed typical_stay_min")
        return self

    def tags_json(self) -> dict[str, Any]:
        return {
            "mood": self.mood,
            "activity": self.activity,
            "companion": self.companion.model_dump(),
            "accessible": self.accessible,
        }


@dataclass(slots=True)
class RunSummary:
    status: BatchRunStatus = BatchRunStatus.RUNNING
    processed: int = 0
    failed: int = 0
    api_calls: int = 0
    # 삭제되었거나 개요가 없어져 지운 `place_profiles` 행
    deleted: int = 0


class AlreadyRunningError(RuntimeError):
    """같은 배치가 이미 실행 중이다."""


# 이보다 오래된 RUNNING 기록은 죽은 실행으로 보고 무시한다.
RUNNING_STALE = timedelta(hours=24)
# 묶음이 잇따라 이만큼 실패하면 중단한다.
MAX_CONSECUTIVE_FAILURES = 2


def user_prompt(place: PlaceSource) -> str:
    """원문을 데이터 영역에 담은 사용자 메시지 (TRD 7.2)."""
    classes = (place.lcls1_name, place.lcls2_name, place.lcls3_name)
    pet = None if place.pet_allowed is None else ("가능" if place.pet_allowed else "불가")
    fields = [
        ("이름", _clean(place.name)),
        ("지역", _clean(place.region_name)),
        ("분류", " > ".join(_clean(c) for c in classes if c)),
        ("실내외", _IO.get(place.io_type or "")),
        ("반려동물 동반", pet),
        ("소개글", _clean(place.overview)),
        ("요금", _clean(place.fee)),
        ("연령 제한", _clean(place.age_limit)),
        ("행사 프로그램", _clean(place.event_program)),
    ]
    lines = [f"{label}: {value or _NONE}" for label, value in fields]
    return "\n".join(["<source>", *lines, "</source>"])


def _clean(value: str | None) -> str:
    """원문이 데이터 영역을 벗어나지 못하게 꺾쇠를 바꾸고, 한 줄로 만든다."""
    if value is None:
        return ""
    text = re.sub(r"(?i)<br\s*/?>", " ", value)
    return " ".join(text.replace("<", "(").replace(">", ")").split())


def source_hash(place: PlaceSource, prompt_version: str) -> str:
    """LLM에 보내는 내용과 프롬프트 버전의 해시."""
    return hashlib.sha256(f"{prompt_version}\n{user_prompt(place)}".encode()).hexdigest()


def pending(
    places: Sequence[PlaceSource],
    hashes: Mapping[int, str],
    prompt_version: str,
    limit: int | None = None,
) -> list[PlaceSource]:
    """새로 만들거나 다시 만들 장소."""
    result = [
        p
        for p in places
        if not p.is_deleted
        and p.has_overview
        and hashes.get(p.content_id) != source_hash(p, prompt_version)
    ]
    return result[:limit]


def stale_profile_ids(places: Sequence[PlaceSource], hashes: Mapping[int, str]) -> list[int]:
    """삭제되었거나 개요가 없어진 장소의 보강 정보(`places` 범위 안에서만)."""
    return [
        p.content_id
        for p in places
        if (p.is_deleted or not p.has_overview) and p.content_id in hashes
    ]


def estimate_cost_usd(*, input_chars: int, calls: int) -> float:
    output_tokens = calls * _OUTPUT_TOKENS_PER_CALL
    return (input_chars * _INPUT_USD_PER_MTOK + output_tokens * _OUTPUT_USD_PER_MTOK) / 1_000_000


async def _read(
    engine: AsyncEngine, settings: Settings, region: str | None
) -> tuple[list[PlaceSource], dict[int, str]]:
    """원문과, 이미 만든 장소의 해시."""
    async with engine.connect() as conn:
        places = await load_places(conn, settings.jkymhs_db_name, region)
        rows = await conn.execute(select(PlaceProfile.content_id, PlaceProfile.source_hash))
        hashes = {row.content_id: row.source_hash for row in rows}
    return places, hashes


async def dry_run(
    engine: AsyncEngine,
    settings: Settings,
    *,
    region: str | None = None,
    limit: int | None = None,
) -> str:
    """아무것도 쓰지 않고 LLM도 부르지 않는다. 대상 수와 예상 비용만 알려 준다."""
    prompt = get_prompt_loader().load_configured("profile", settings)
    places, hashes = await _read(engine, settings, region)
    targets = [p for p in places if not p.is_deleted]
    with_overview = sum(p.has_overview for p in targets)
    todo = pending(places, hashes, prompt.version)
    now = todo[:limit]
    chars = sum(len(prompt.text) + len(user_prompt(p)) for p in now)
    ratio = with_overview / len(targets) if targets else 0
    return "\n".join(
        [
            f"지역: {region or '전국'}",
            f"대상(관광지·축제, 삭제 제외): {len(targets)}곳",
            f"개요 있음: {with_overview}곳 ({ratio:.1%})",
            f"새로 만들거나 다시 만들 곳: {len(todo)}곳",
            f"이번 실행에서 처리할 곳: {len(now)}곳",
            f"지울 설명(삭제됨·개요 없음): {len(stale_profile_ids(places, hashes))}곳",
            f"예상 비용: 약 ${estimate_cost_usd(input_chars=chars, calls=len(now)):.2f} (어림값)",
        ]
    )


async def update_categories(engine: AsyncEngine, places: Sequence[PlaceSource]) -> int:
    """`place_categories`에 `lcls2`를 복사한다."""
    now = now_kst()
    rows = [{"content_id": p.content_id, "lcls2": p.lcls2, "updated_at": now} for p in places]
    async with engine.begin() as conn:
        for start in range(0, len(rows), _CATEGORY_CHUNK):
            statement = insert(PlaceCategory).values(rows[start : start + _CATEGORY_CHUNK])
            await conn.execute(
                statement.on_duplicate_key_update(
                    lcls2=statement.inserted.lcls2, updated_at=statement.inserted.updated_at
                )
            )
    return len(rows)


async def run_categories(
    engine: AsyncEngine, settings: Settings, *, region: str | None = None
) -> int:
    async with engine.connect() as conn:
        places = await load_places(conn, settings.jkymhs_db_name, region)
    return await update_categories(engine, places)


async def run_profiles(
    engine: AsyncEngine,
    client: anthropic.AsyncAnthropic,
    settings: Settings,
    *,
    region: str | None = None,
    limit: int | None = None,
    batch_size: int = BATCH_SIZE,
    poll_sec: float = POLL_SEC,
) -> RunSummary:
    """`place_categories`를 갱신하고, 바뀐 장소의 보강 정보를 만든다."""
    prompt = get_prompt_loader().load_configured("profile", settings)
    sessions = create_session_factory(engine)
    async with sessions() as session, session.begin():
        running = await session.scalar(
            select(func.count())
            .select_from(BatchRun)
            .where(
                BatchRun.job == "profile",
                BatchRun.status == BatchRunStatus.RUNNING,
                BatchRun.started_at > now_kst() - RUNNING_STALE,
            )
        )
        if running:
            raise AlreadyRunningError("이미 실행 중인 profile 배치가 있습니다 (24시간 안에 시작)")
        run = BatchRun(job="profile", status=BatchRunStatus.RUNNING, started_at=now_kst())
        session.add(run)

    summary = RunSummary()
    errors: Counter[str] = Counter()

    async def record_run(status: BatchRunStatus | None = None) -> None:
        message = ", ".join(f"{name}: {count}" for name, count in sorted(errors.items()))
        values: dict[str, Any] = {
            "processed_count": summary.processed,
            "failed_count": summary.failed,
            "api_call_count": summary.api_calls,
            "error_message": message[:1000] or None,
        }
        if status is not None:
            summary.status = status
            values |= {"status": status, "finished_at": now_kst()}
        async with sessions() as session, session.begin():
            await session.execute(update(BatchRun).where(BatchRun.id == run.id).values(values))

    try:
        places, hashes = await _read(engine, settings, region)
        await update_categories(engine, places)
        summary.deleted = await _delete_stale(engine, stale_profile_ids(places, hashes))
        todo = pending(places, hashes, prompt.version, limit)
        logger.info("profile batch start", extra={"pending": len(todo), "deleted": summary.deleted})
        consecutive_failures = 0
        for start in range(0, len(todo), batch_size):
            chunk = {str(p.content_id): p for p in todo[start : start + batch_size]}
            try:
                result = await run_batch(
                    client,
                    {custom_id: user_prompt(p) for custom_id, p in chunk.items()},
                    system=prompt.text,
                    schema=ProfileOutput,
                    model=settings.llm_batch_model,
                    effort=settings.batch_effort,
                    max_tokens=MAX_OUTPUT_TOKENS,
                    poll_sec=poll_sec,
                )
            except Exception as exc:
                # 묶음 하나의 실패는 그 묶음만 잃는다. `CancelledError`·`KeyboardInterrupt`는
                # `Exception`이 아니므로 여기서 잡히지 않고 바로 중단한다.
                consecutive_failures += 1
                summary.failed += len(chunk)
                errors[type(exc).__name__] += 1
                logger.error(
                    "batch failed",
                    extra={"places": len(chunk), "error": type(exc).__name__},
                )
                await record_run()
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    logger.error("stopping after consecutive batch failures")
                    break
                continue
            consecutive_failures = 0
            saved = await _save(engine, settings, prompt, chunk, result.items, result.latency_ms)
            summary.api_calls += len(chunk)
            summary.processed += saved
            summary.failed += len(chunk) - saved
            errors.update(item.error for item in result.items.values() if item.error)
            await record_run()
    except BaseException as exc:
        # 예외 메시지에는 SQL 값(생성한 설명)이 들어갈 수 있어 종류만 남긴다.
        errors[type(exc).__name__] += 1
        try:
            await record_run(BatchRunStatus.PARTIAL if summary.processed else BatchRunStatus.FAILED)
        except Exception as record_exc:
            # 기록 실패가 원래 예외를 가리지 않게 한다.
            logger.warning("batch_runs 기록 실패", extra={"error": type(record_exc).__name__})
        raise
    if not summary.failed:
        await record_run(BatchRunStatus.SUCCESS)
    else:
        await record_run(BatchRunStatus.PARTIAL if summary.processed else BatchRunStatus.FAILED)
    return summary


async def _delete_stale(engine: AsyncEngine, content_ids: Sequence[int]) -> int:
    async with engine.begin() as conn:
        for start in range(0, len(content_ids), _CATEGORY_CHUNK):
            ids = content_ids[start : start + _CATEGORY_CHUNK]
            await conn.execute(delete(PlaceProfile).where(PlaceProfile.content_id.in_(ids)))
    return len(content_ids)


async def _save(
    engine: AsyncEngine,
    settings: Settings,
    prompt: Prompt,
    places: Mapping[str, PlaceSource],
    items: Mapping[str, BatchItem[ProfileOutput]],
    latency_ms: int,
) -> int:
    """묶음 하나의 결과와 호출 기록을 한 트랜잭션으로 저장한다. 저장한 장소 수를 돌려준다."""
    now = now_kst()
    profiles: list[dict[str, Any]] = []
    logs: list[AiCallLog] = []
    for custom_id, place in places.items():
        item = items[custom_id]
        if item.usage is not None:
            entry = CallLogEntry(
                request_id=None,
                purpose=CallPurpose.PROFILE,
                course_theme=None,
                model=item.model or settings.llm_batch_model,
                prompt_version=prompt.version,
                effort=settings.batch_effort,
                prompt_tokens=item.usage.input_tokens,
                output_tokens=item.usage.output_tokens,
                cache_read_tokens=item.usage.cache_read_input_tokens,
                cache_creation_tokens=item.usage.cache_creation_input_tokens,
                stop_reason=None if item.stop_reason is None else item.stop_reason[:30],
                latency_ms=latency_ms,
                outcome=item.outcome,
                is_batch=True,
            )
            logs.append(AiCallLog(**asdict(entry)))
        if item.value is None:
            logger.warning(
                "profile failed", extra={"content_id": place.content_id, "error": item.error}
            )
            continue
        profiles.append(
            {
                "content_id": place.content_id,
                "description": item.value.description,
                "tags_json": item.value.tags_json(),
                "min_stay_min": item.value.min_stay_min,
                "typical_stay_min": item.value.typical_stay_min,
                "has_overview": True,
                "source_hash": source_hash(place, prompt.version),
                "source_changed_at": place.changed_at,
                "model": item.model or settings.llm_batch_model,
                "prompt_version": prompt.version,
                "updated_at": now,
            }
        )
    async with create_session_factory(engine)() as session, session.begin():
        if profiles:
            statement = insert(PlaceProfile).values(profiles)
            await session.execute(
                statement.on_duplicate_key_update(
                    {name: statement.inserted[name] for name in profiles[0] if name != "content_id"}
                )
            )
        session.add_all(logs)
    return len(profiles)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m app.batch.profiles", description="장소 보강 배치 (TRD 7)"
    )
    parser.add_argument("--region", help="시·군·구 이름 (예: 종로구). 빼면 전국")
    parser.add_argument("--limit", type=int, help="이번에 만들 장소 수의 상한")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="대상 수와 예상 비용만 출력")
    mode.add_argument("--categories-only", action="store_true", help="place_categories만 갱신")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit은 1 이상이어야 합니다")
    return args


async def _main(args: argparse.Namespace, settings: Settings) -> int:
    # 배치는 연결을 하나씩만 쓰고 바로 닫는다. API 서버와 AI 계정의 연결 한도를 나눠 쓴다.
    engine = create_engine(settings, null_pool=True)
    try:
        if args.dry_run:
            print(await dry_run(engine, settings, region=args.region, limit=args.limit))
        elif args.categories_only:
            count = await run_categories(engine, settings, region=args.region)
            print(f"place_categories {count}곳 갱신")
        else:
            key = settings.anthropic_api_key.get_secret_value()
            if not key:
                print("ANTHROPIC_API_KEY가 비어 있습니다.", file=sys.stderr)
                return 2
            # 종료 신호(docker stop)도 취소로 받아, 기다리던 묶음을 취소하고 기록을 마친다.
            task = asyncio.current_task()
            assert task is not None
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
            try:
                async with anthropic.AsyncAnthropic(api_key=key) as client:
                    summary = await run_profiles(
                        engine, client, settings, region=args.region, limit=args.limit
                    )
            except AlreadyRunningError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            print(
                f"{summary.status.value}: 저장 {summary.processed}곳, 실패 {summary.failed}곳, "
                f"호출 {summary.api_calls}건, 지운 설명 {summary.deleted}곳"
            )
            return 1 if summary.status is BatchRunStatus.FAILED else 0
        return 0
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level)
    try:
        return asyncio.run(_main(args, settings))
    except Exception as exc:
        # traceback에는 SQL 값이 들어갈 수 있다. 종류만 남긴다.
        logger.error("profile batch failed", extra={"error": type(exc).__name__})
        return 1


if __name__ == "__main__":
    sys.exit(main())
