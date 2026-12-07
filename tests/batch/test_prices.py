"""LLM 단가와 비용 계산 (`config/llm_prices.json`)."""

import logging
from decimal import Decimal

import pytest

from app.batch.prices import Usage, load_prices, total_cost, unknown_models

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


@pytest.mark.parametrize(
    ("model", "input_price", "output_price"),
    [("claude-sonnet-5", 2, 10), ("claude-opus-5-5", 4, 20)],
)
def test_fallback_model_prices(model: str, input_price: int, output_price: int) -> None:
    """거절 때 서버가 넘기는 대체 모델도 단가가 있다 (캐시 쓰기 1.25배, 읽기 0.1배, 배치 50%)."""
    prices = load_prices()

    def cost(usage: Usage) -> Decimal:
        return total_cost([usage], prices)

    assert cost(Usage(model, input_tokens=MILLION)) == input_price
    assert cost(Usage(model, output_tokens=MILLION)) == output_price
    assert cost(Usage(model, cache_write_tokens=MILLION)) == Decimal(input_price) * Decimal("1.25")
    assert cost(Usage(model, cache_read_tokens=MILLION)) == Decimal(input_price) / 10
    batch = total_cost([Usage(model, is_batch=True, input_tokens=MILLION)], prices)
    assert batch == Decimal(input_price) / 2


def test_unknown_models_lists_only_models_without_price() -> None:
    models = ["claude-sonnet-5-5", "claude-z", "claude-a", "claude-z", "claude-opus-5-5"]
    assert unknown_models(models, load_prices()) == ["claude-a", "claude-z"]
