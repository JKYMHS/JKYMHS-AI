"""실행 시각과 반복 실행. DB 없이."""

import logging
from datetime import date, datetime, timedelta

import pytest

import app.batch.daily as daily
from app.batch.daily import main, next_run, run_loop
from app.config import get_settings


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 12, 4, 0, 0), datetime(2026, 12, 4, 4, 0)),
        (datetime(2026, 12, 4, 3, 59, 59, 999999), datetime(2026, 12, 4, 4, 0)),
        (datetime(2026, 12, 4, 4, 0), datetime(2026, 12, 5, 4, 0)),
        (datetime(2026, 12, 4, 15, 30), datetime(2026, 12, 5, 4, 0)),
        (datetime(2026, 12, 31, 23, 0), datetime(2027, 1, 1, 4, 0)),
    ],
)
def test_next_run(now: datetime, expected: datetime) -> None:
    assert next_run(now) == expected


class _StopError(BaseException):
    """반복을 끝내는 신호. `run_loop`가 삼키지 않도록 `Exception`이 아니다."""


class _Clock:
    """`sleep`하면 시간이 가는 가짜 시계. `early`만큼 덜 자고 깬다."""

    def __init__(self, start: datetime, early: timedelta = timedelta(0)) -> None:
        self.time = start
        self.early = early

    def now(self) -> datetime:
        return self.time

    async def sleep(self, seconds: float) -> None:
        assert 0 < seconds <= 60  # 시계가 바뀌거나 절전해도 곧 다시 확인한다
        step = timedelta(seconds=seconds)
        self.time += step - self.early if step > self.early else step


async def _run(clock: _Clock, count: int, *, fail: bool = False) -> list[datetime]:
    ran: list[datetime] = []

    async def job() -> bool:
        ran.append(clock.time)
        if len(ran) == count:
            raise _StopError
        if fail:
            raise RuntimeError("db down")
        return True

    with pytest.raises(_StopError):
        await run_loop(job, now=clock.now, sleep=clock.sleep)
    return ran


async def test_loop_runs_daily_at_four() -> None:
    ran = await _run(_Clock(datetime(2026, 12, 4, 12, 0)), 3)
    assert ran == [datetime(2026, 12, day, 4, 0) for day in (5, 6, 7)]


async def test_loop_keeps_going_after_failure(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR):
        ran = await _run(_Clock(datetime(2026, 12, 4, 12, 0)), 3, fail=True)
    assert len(ran) == 3
    assert any(r.levelno == logging.ERROR for r in caplog.records)


async def test_loop_never_runs_before_four() -> None:
    clock = _Clock(datetime(2026, 12, 4, 3, 0), early=timedelta(milliseconds=5))
    ran = await _run(clock, 2)
    assert ran[0] >= datetime(2026, 12, 4, 4, 0)
    assert ran[1].date() == datetime(2026, 12, 5).date()


@pytest.mark.parametrize(
    "env",
    [
        {"AI_DB_USER": ""},
        {"AI_DB_USER": "ai_server", "AI_DB_NAME": "jkymhs"},  # ai 스키마가 아니면 지우지 않는다
    ],
)
def test_one_shot_refuses_bad_db_settings(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir("/")  # 저장소의 `.env`를 읽지 않는다
    monkeypatch.delenv("AI_DB_NAME", raising=False)
    monkeypatch.setenv("AI_DB_PASSWORD", "db-secret")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    try:
        assert main([]) == 1
    finally:
        get_settings.cache_clear()
    assert "db-secret" not in capsys.readouterr().out


def test_date_cannot_be_combined_with_loop(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--loop", "--date", "2026-12-03"])
    assert excinfo.value.code == 2
    assert "--loop" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["2026-13-01", "12/03/2026", "yesterday"])
def test_date_must_be_iso(value: str) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--date", value])
    assert excinfo.value.code == 2


@pytest.mark.parametrize(("ok", "code"), [(True, 0), (False, 1)])
def test_date_runs_only_the_aggregation(
    ok: bool, code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[date] = []

    async def aggregate_only(settings: object, day: date) -> bool:
        calls.append(day)
        return ok

    async def must_not_run(*args: object, **kwargs: object) -> bool:
        raise AssertionError("run_once는 --date에서 쓰지 않는다")

    monkeypatch.setattr(daily, "run_aggregate", aggregate_only)
    monkeypatch.setattr(daily, "run_once", must_not_run)
    assert main(["--date", "2026-12-03"]) == code
    assert calls == [date(2026, 12, 3)]
