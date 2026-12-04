"""운영 알림 (TRD 10): 오류율, 코스 구성 p95, 월 예산.

웹훅 주소는 비밀값이다. 로그에 남기지 않는다. HTTP 클라이언트의 요청 로그와 예외 메시지에는
주소가 들어가므로, 클라이언트 로그는 WARNING 이상만 두고 예외는 종류만 남긴다.
"""

import logging
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

import httpx2

from app.batch.stats import percentile

logger = logging.getLogger(__name__)

for _name in ("httpx2", "httpcore2"):
    logging.getLogger(_name).setLevel(logging.WARNING)

ERROR_RATE_PERCENT = 5
P95_LIMIT_MS = 12_000
BUDGET_RATIO = Decimal("0.8")
MIN_CALLS = 20
"""이보다 적은 날은 몇 건의 실패로 비율이 크게 흔들리므로 오류율·p95 알림을 보내지 않는다."""
_TIMEOUT_SEC = 10.0


def evaluate(
    *,
    calls: int,
    errors: int,
    compose_latencies: Sequence[int],
    month_cost: Decimal,
    budget_usd: float | None,
) -> list[str]:
    """넘은 기준마다 문장 하나. `calls`·`errors`·지연은 전날 값, 비용은 이번 달 값이다."""
    messages = []
    if calls >= MIN_CALLS and errors * 100 > calls * ERROR_RATE_PERCENT:
        messages.append(
            f"LLM 호출 오류율 {errors / calls:.1%} ({errors}/{calls}건), 기준 {ERROR_RATE_PERCENT}%"
        )
    if len(compose_latencies) >= MIN_CALLS:
        p95 = percentile(compose_latencies, 95)
        if p95 > P95_LIMIT_MS:
            messages.append(
                f"코스 구성 p95 {p95 / 1000:.1f}초 ({len(compose_latencies)}건), "
                f"기준 {P95_LIMIT_MS // 1000}초"
            )
    if budget_usd:
        budget = Decimal(str(budget_usd))
        if month_cost >= budget * BUDGET_RATIO:
            used = f"{month_cost / budget:.0%}"
            messages.append(f"이번 달 LLM 비용 ${month_cost:.2f} (예산 ${budget:.2f}의 {used})")
    return messages


async def notify(day: date, messages: Sequence[str], webhook_url: str) -> None:
    """알림을 웹훅(`{"text": ...}`)으로 보낸다. 주소가 없거나 실패하면 WARNING 로그로 남긴다."""
    if not messages:
        return
    alerts = list(messages)
    if not webhook_url:
        logger.warning("운영 알림", extra={"stat_date": day, "alerts": alerts})
        return
    text = "\n".join([f"[어디갈래 AI] {day} 기준 알림", *(f"- {m}" for m in alerts)])
    try:
        async with httpx2.AsyncClient(timeout=_TIMEOUT_SEC) as client:
            response = await client.post(webhook_url, json={"text": text})
    except Exception as exc:
        failure: dict[str, object] = {"error": type(exc).__name__}
    else:
        if response.is_success:
            logger.info("운영 알림 전송", extra={"stat_date": day, "count": len(alerts)})
            return
        failure = {"status": response.status_code}
    logger.warning("알림 웹훅 전송 실패", extra={"stat_date": day, "alerts": alerts, **failure})
