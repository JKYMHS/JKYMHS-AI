"""가짜 Message Batches API: 실제 `anthropic` SDK를 쓰고 HTTP 전송 계층만 바꾼다."""

import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2

from tests.llm.fakes import message_body

RESULTS_URL = "https://api.anthropic.com/v1/messages/batches/{id}/results"

# custom_id → 결과 객체(`result` 필드). None이면 결과 파일에서 그 줄을 뺀다.
Responder = Callable[[str, dict[str, Any]], dict[str, Any] | None]


def profile_json(**overrides: Any) -> str:
    body: dict[str, Any] = {
        "description": "조선 시대 궁궐 건물과 연못이 있는 곳.",
        "mood": ["고즈넉함"],
        "activity": ["고궁 산책"],
        "companion": {"kids": True, "parents": True, "couple": None},
        "accessible": None,
        "min_stay_min": 40,
        "typical_stay_min": 90,
    }
    return json.dumps(body | overrides, ensure_ascii=False)


def succeeded(text: str | None = None, stop_reason: str = "end_turn") -> dict[str, Any]:
    body = message_body(model="claude-sonnet-5-5", stop_reason=stop_reason)
    body["content"] = [{"type": "text", "text": profile_json() if text is None else text}]
    body["usage"] = {
        "input_tokens": 700,
        "output_tokens": 300,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    return {"type": "succeeded", "message": body}


def errored() -> dict[str, Any]:
    error = {"type": "api_error", "message": "boom"}
    return {"type": "errored", "error": {"type": "error", "error": error}}


class FakeBatches:
    """묶음을 받아 `polls`번 조회 뒤 끝내고, 결과는 요청의 역순으로 돌려준다."""

    def __init__(self, responder: Responder | None = None, *, polls: int = 1) -> None:
        self.responder = responder or (lambda custom_id, params: succeeded())
        self.polls = polls
        self.batches: list[list[dict[str, Any]]] = []
        self.retrieved: dict[str, int] = {}
        # 이 번째(0부터) 묶음을 만들 때 400을 돌려준다.
        self.fail_create_at: int | None = None

    @property
    def custom_ids(self) -> list[str]:
        return [request["custom_id"] for batch in self.batches for request in batch]

    def client(self) -> anthropic.AsyncAnthropic:
        http = anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(self._handle))
        return anthropic.AsyncAnthropic(api_key="test-key", max_retries=0, http_client=http)

    def _batch(self, batch_id: str, *, ended: bool) -> dict[str, Any]:
        return {
            "id": batch_id,
            "type": "message_batch",
            "processing_status": "ended" if ended else "in_progress",
            "request_counts": {
                "processing": 0,
                "succeeded": 0,
                "errored": 0,
                "canceled": 0,
                "expired": 0,
            },
            "created_at": "2026-12-04T00:00:00Z",
            "expires_at": "2026-12-05T00:00:00Z",
            "ended_at": None,
            "archived_at": None,
            "cancel_initiated_at": None,
            "results_url": RESULTS_URL.format(id=batch_id) if ended else None,
        }

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if request.method == "POST" and path == "/v1/messages/batches":
            if self.fail_create_at == len(self.batches):
                error = {"type": "invalid_request_error", "message": "bad"}
                return httpx2.Response(400, json={"type": "error", "error": error})
            self.batches.append(json.loads(request.content)["requests"])
            return httpx2.Response(200, json=self._batch(f"b{len(self.batches) - 1}", ended=False))
        batch_id = path.split("/")[4]
        if path.endswith("/results"):
            lines = []
            for item in reversed(self.batches[int(batch_id[1:])]):
                result = self.responder(item["custom_id"], item["params"])
                if result is not None:
                    lines.append(json.dumps({"custom_id": item["custom_id"], "result": result}))
            return httpx2.Response(
                200,
                content="\n".join(lines).encode(),
                headers={"content-type": "application/x-jsonl"},
            )
        count = self.retrieved[batch_id] = self.retrieved.get(batch_id, 0) + 1
        return httpx2.Response(200, json=self._batch(batch_id, ended=count >= self.polls))
