"""알림 조건과 웹훅 (TRD 10)."""

import json
import logging
import threading
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

from app.batch.alerts import evaluate, notify

DAY = date(2026, 12, 3)
SECRET_PATH = "/hooks/SECRET-TOKEN"


def _evaluate(**overrides: Any) -> list[str]:
    values: dict[str, Any] = {
        "calls": 100,
        "errors": 0,
        "compose_latencies": [1000] * 100,
        "month_cost": Decimal("0"),
        "budget_usd": 100.0,
        "unknown_models": [],
    }
    values.update(overrides)
    return evaluate(**values)


def test_quiet_day_has_no_alert() -> None:
    assert _evaluate() == []


def test_error_rate_above_five_percent() -> None:
    assert _evaluate(errors=5) == []  # 5%는 초과가 아니다
    [message] = _evaluate(errors=6)
    assert "오류율" in message
    assert "6.0%" in message
    assert "6/100" in message


def test_error_rate_exactly_five_percent_at_twenty_calls() -> None:
    assert _evaluate(calls=20, errors=1) == []  # 5.0%
    assert len(_evaluate(calls=20, errors=2)) == 1  # 10.0%


@pytest.mark.parametrize(("calls", "alerts"), [(19, 0), (20, 1)])
def test_error_alert_needs_twenty_calls(calls: int, alerts: int) -> None:
    assert len(_evaluate(calls=calls, errors=calls, compose_latencies=[])) == alerts


def test_unknown_models_are_reported_even_on_quiet_days() -> None:
    [message] = _evaluate(calls=0, compose_latencies=[], unknown_models=["claude-z", "claude-a"])
    assert message == "단가 없는 모델: claude-z, claude-a (비용 0으로 계산)"


def test_p95_above_twelve_seconds() -> None:
    assert _evaluate(compose_latencies=[12000] * 20) == []
    [message] = _evaluate(compose_latencies=[1000] * 18 + [12001] * 2)
    assert "p95" in message
    assert "12.0초" in message


def test_below_twenty_calls_no_error_or_latency_alert() -> None:
    assert _evaluate(calls=19, errors=19, compose_latencies=[18000] * 19) == []
    assert len(_evaluate(calls=20, errors=20, compose_latencies=[18000] * 20)) == 2


def test_budget_at_eighty_percent() -> None:
    assert _evaluate(month_cost=Decimal("79.9999")) == []
    [message] = _evaluate(month_cost=Decimal("80"))
    assert "$80.00" in message
    assert "$100.00" in message
    # 호출이 적은 날에도 비용 알림은 보낸다
    assert len(_evaluate(calls=0, compose_latencies=[], month_cost=Decimal("90"))) == 1


@pytest.mark.parametrize("budget", [None, 0.0])
def test_no_budget_no_cost_alert(budget: float | None) -> None:
    assert _evaluate(month_cost=Decimal("1000"), budget_usd=budget) == []


class _Hook(BaseHTTPRequestHandler):
    status = 200
    received: list[tuple[str, str | None, Any]] = []

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).received.append((self.path, self.headers["Content-Type"], json.loads(body)))
        self.send_response(type(self).status)
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def hook() -> Iterator[str]:
    _Hook.status = 200
    _Hook.received = []
    server = HTTPServer(("127.0.0.1", 0), _Hook)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}{SECRET_PATH}"
    finally:
        server.shutdown()
        server.server_close()


async def test_webhook_posts_text(hook: str) -> None:
    assert await notify(DAY, ["첫째", "둘째"], hook) is True

    [(path, content_type, body)] = _Hook.received
    assert path == SECRET_PATH
    assert content_type == "application/json"
    assert set(body) == {"text"}
    assert "2026-12-03" in body["text"]
    assert "첫째" in body["text"]
    assert "둘째" in body["text"]


async def test_nothing_to_send(hook: str) -> None:
    assert await notify(DAY, [], hook) is True
    assert _Hook.received == []


async def test_without_webhook_only_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        assert await notify(DAY, ["첫째"], "") is True  # 주소를 안 정한 것은 실패가 아니다
    [record] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "첫째" in str(vars(record)["alerts"])


def _all_logged(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(f"{r.getMessage()} {vars(r)}" for r in caplog.records)


@pytest.mark.parametrize("status", [200, 500])
async def test_webhook_url_never_logged(
    hook: str, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    _Hook.status = status
    with caplog.at_level(logging.DEBUG):
        assert await notify(DAY, ["첫째"], hook) is (status == 200)
    assert "SECRET-TOKEN" not in _all_logged(caplog)
    if status == 500:
        assert any(vars(r).get("status") == 500 for r in caplog.records)


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:1/SECRET-TOKEN", "not a url SECRET-TOKEN", "http://[bad/SECRET-TOKEN"],
)
async def test_unreachable_webhook_does_not_raise(
    url: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        assert await notify(DAY, ["첫째"], url) is False
    assert "SECRET-TOKEN" not in _all_logged(caplog)
    assert any("첫째" in str(vars(r).get("alerts")) for r in caplog.records)
