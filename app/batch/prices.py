"""LLM 비용 계산. 단가는 `config/llm_prices.json`에 둔다.

단가는 100만 토큰당 USD다. 코스 구성은 거절되면 서버가 다른 모델로 넘기므로(`fallbacks`)
`ai_call_logs.model`에는 그 대체 모델도 올 수 있다. 캐시 쓰기는 입력의 1.25배, 읽기는 0.1배다.
 `batch_discount`는 Message Batches 호출에서 깎는 비율(0.5 = 50%)이다.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

logger = logging.getLogger(__name__)

PRICES_PATH = Path(__file__).resolve().parents[2] / "config" / "llm_prices.json"
_MILLION = Decimal(1_000_000)


class ModelPrice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    input: Decimal = Field(ge=0)
    output: Decimal = Field(ge=0)
    cache_write: Decimal = Field(ge=0)
    cache_read: Decimal = Field(ge=0)
    batch_discount: Decimal = Field(ge=0, le=1)


@dataclass(frozen=True, slots=True)
class Usage:
    """모델 하나의 토큰 수. `input_tokens`는 캐시되지 않은 입력이다."""

    model: str
    is_batch: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0


def load_prices(path: Path = PRICES_PATH) -> dict[str, ModelPrice]:
    return TypeAdapter(dict[str, ModelPrice]).validate_json(path.read_bytes())


def unknown_models(models: Iterable[str], prices: dict[str, ModelPrice]) -> list[str]:
    """단가가 없는 모델 이름 (중복 없이 정렬)."""
    return sorted({model for model in models if model not in prices})


def total_cost(usages: Iterable[Usage], prices: dict[str, ModelPrice]) -> Decimal:
    """비용 합계(USD). 단가가 없는 모델은 0으로 두고 모델마다 한 번 경고한다."""
    total = Decimal(0)
    unknown: set[str] = set()
    for usage in usages:
        price = prices.get(usage.model)
        if price is None:
            unknown.add(usage.model)
            continue
        cost = (
            usage.input_tokens * price.input
            + usage.output_tokens * price.output
            + usage.cache_write_tokens * price.cache_write
            + usage.cache_read_tokens * price.cache_read
        ) / _MILLION
        if usage.is_batch:
            cost *= 1 - price.batch_discount
        total += cost
    for model in sorted(unknown):
        logger.warning("단가가 없는 모델: 비용을 0으로 계산합니다", extra={"model": model})
    return total
