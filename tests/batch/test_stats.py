"""일별 집계 계산 (DB.md 3.5). DB 없이."""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from app.batch.prices import load_prices
from app.batch.stats import CallRow, first_pass_rate, percentile, summarize
from app.db.models import CallOutcome, CallPurpose

DAY = date(2026, 12, 3)
MODEL = "claude-sonnet-5-5"


def _row(**overrides: Any) -> CallRow:
    values: dict[str, Any] = {
        "purpose": CallPurpose.COMPOSE,
        "model": MODEL,
        "outcome": CallOutcome.OK,
        "latency_ms": 1000,
        "is_batch": False,
        "prompt_tokens": 100,
        "output_tokens": 10,
        "cache_read_tokens": 1000,
        "cache_creation_tokens": 0,
    }
    values.update(overrides)
    return CallRow(**values)


@pytest.mark.parametrize(
    ("values", "p50", "p95"),
    [
        ([7], 7, 7),
        ([2, 1], 1, 2),
        (list(range(100, 0, -1)), 50, 95),
        (list(range(1, 21)), 10, 19),
    ],
)
def test_percentile_nearest_rank(values: list[int], p50: int, p95: int) -> None:
    assert percentile(values, 50) == p50
    assert percentile(values, 95) == p95


def test_summarize_groups_by_purpose_and_model() -> None:
    rows = [
        _row(latency_ms=100),
        _row(latency_ms=300, outcome=CallOutcome.REPAIRED),
        _row(
            latency_ms=12000,
            outcome=CallOutcome.TIMEOUT,
            prompt_tokens=None,
            output_tokens=None,
            cache_read_tokens=None,
            cache_creation_tokens=None,
        ),
        _row(latency_ms=200, outcome=CallOutcome.INVALID, cache_creation_tokens=500),
        _row(purpose=CallPurpose.PROFILE, is_batch=True, latency_ms=5000),
    ]
    stats = {s["purpose"]: s for s in summarize(DAY, rows, Decimal("0.750"), load_prices())}

    compose = stats["COMPOSE"]
    assert compose == {
        "stat_date": DAY,
        "purpose": "COMPOSE",
        "model": MODEL,
        "calls": 4,
        "errors": 2,  # TIMEOUT, INVALID. REPAIRED는 오류가 아니다
        "prompt_tokens": 300,
        "output_tokens": 30,
        "cache_read_tokens": 3000,
        "cache_creation_tokens": 500,
        # (300×2 + 30×10 + 500×2.5 + 3000×0.1) / 1e6 = 0.00245
        "cost_usd": Decimal("0.0025"),
        "latency_p50_ms": 200,
        "latency_p95_ms": 12000,
        "first_pass_rate": Decimal("0.750"),
    }
    profile = stats["PROFILE"]
    assert profile["calls"] == 1
    assert profile["first_pass_rate"] is None  # COMPOSE만
    # (100×2 + 10×10 + 1000×0.1) / 1e6 × 50% = 0.0002
    assert profile["cost_usd"] == Decimal("0.0002")


def test_summarize_empty_day() -> None:
    assert summarize(DAY, [], None, load_prices()) == []


@pytest.mark.parametrize(
    ("first", "retried", "expected"),
    [
        (set(), set(), None),
        (set(), {1}, None),
        ({1, 2, 3, 4}, {2}, Decimal("0.750")),
        ({1, 2, 3}, {1, 9}, Decimal("0.667")),  # 9는 전날 처음 호출한 요청
    ],
)
def test_first_pass_rate(first: set[int], retried: set[int], expected: Decimal | None) -> None:
    assert first_pass_rate(first, retried) == expected
