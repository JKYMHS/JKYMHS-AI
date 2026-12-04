"""LLM 단가와 비용 계산 (`config/llm_prices.json`)."""

import logging
from decimal import Decimal

import pytest

from app.batch.prices import Usage, load_prices, total_cost

MODEL = "claude-sonnet-5-5"
MILLION = 1_000_000


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (Usage(MODEL, input_tokens=MILLION), "2"),
        (Usage(MODEL, output_tokens=MILLION), "10"),
        (Usage(MODEL, cache_write_tokens=MILLION), "2.5"),
        (Usage(MODEL, cache_read_tokens=MILLION), "0.1"),
    ],
)
def test_sonnet_price_per_million_tokens(usage: Usage, expected: str) -> None:
    assert total_cost([usage], load_prices()) == Decimal(expected)


def test_batch_discount_applies_only_to_batch_rows() -> None:
    usages = [
        Usage(MODEL, input_tokens=MILLION, output_tokens=MILLION),
        Usage(MODEL, is_batch=True, input_tokens=MILLION, output_tokens=MILLION),
    ]
    assert total_cost(usages, load_prices()) == Decimal("18")  # 12 + 12 × 50%


def test_unknown_model_costs_zero_and_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    usages = [
        Usage("claude-unknown", input_tokens=MILLION),
        Usage("claude-unknown", output_tokens=MILLION),
        Usage(MODEL, input_tokens=MILLION),
    ]
    with caplog.at_level(logging.WARNING):
        assert total_cost(usages, load_prices()) == Decimal("2")
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert vars(warnings[0])["model"] == "claude-unknown"
