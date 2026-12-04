"""실제 Claude로 코스를 만들어 품질과 속도를 잰다 (비용이 든다).

    uv run python scripts/live_compose.py quality [지역 ...]   # 지역마다 일정 2종
    uv run python scripts/live_compose.py load [동시 요청 수] [횟수]   # 서버에 동시 요청

`.env`의 `ANTHROPIC_API_KEY`를 쓴다. 요청 하나에 Claude를 3번 부르고,
`quality`는 추천 이유 채점에 1번 더 부른다.
장소 자료는 `scripts/live_places.txt`다.
"""

import asyncio
import math
import os
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[1]
LOAD_PORT = 18200
sys.path.insert(0, str(ROOT))

from app.compose.pipeline import ComposeError, ComposeResult, LlmComposer  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.contract import AiCourseRequest, AiCourseResponse, Candidate  # noqa: E402
from app.db.models import CallPurpose  # noqa: E402
from app.llm import (  # noqa: E402
    ClaudeClient,
    LlmClient,
    MemoryCallRecorder,
    get_prompt_loader,
)

# 동행, 페이스, 일수, 하루 장소 수 (Spring `RecommendationWorker`와 같은 값)
CASES: list[tuple[str, str, int, tuple[int, int]]] = [
    ("couple", "relaxed", 1, (2, 3)),
    ("friends", "packed", 3, (4, 5)),
    ("kids", "relaxed", 2, (1, 2)),
    ("parents", "relaxed", 4, (2, 3)),
    ("alone", "packed", 2, (4, 5)),
    ("kids", "packed", 1, (3, 4)),
]


@dataclass
class Region:
    name: str
    origin: tuple[float, float]
    places: list[dict[str, Any]]


def load_regions() -> dict[str, Region]:
    regions: dict[str, Region] = {}
    region: Region | None = None
    for line in (ROOT / "scripts/live_places.txt").read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            name, lat, lng = line.strip("[]").split("|")
            region = regions[name] = Region(name, (float(lat), float(lng)), [])
            continue
        assert region is not None
        name, category, io, lat, lng, hours, rest, *event = line.split("|")
        opens, _, closes = hours.partition("-")
        start, _, end = (event[0] if event else "").partition("~")
        region.places.append(
            {
                "contentId": 126000 + len(regions) * 100 + len(region.places),
                "name": name,
                "lat": float(lat),
                "lng": float(lng),
                "category": category,
                "io": io,
                "openTime": opens or None,
                "closeTime": closes or None,
                "restDays": [d for d in rest.split(",") if d],
                "eventStartDate": start or None,
                "eventEndDate": end or None,
                "required": False,
            }
        )
    return regions


def make_request(region: Region, case: int, number: int) -> AiCourseRequest:
    companion, pace, days, (low, high) = CASES[case % len(CASES)]
    kids = companion == "kids"
    candidates = [
        {**place, "required": i == case % len(region.places)}
        for i, place in enumerate(region.places)
    ]
    return AiCourseRequest.model_validate(
        {
            "requestId": 900000 + number,
            "conditions": {
                "startDate": "2026-12-19",  # 토요일
                "endDate": f"2026-12-{18 + days}",
                "startTime": "10:00",
                "companion": companion,
                "childAgeGroup": "ELEMENTARY" if kids else None,
                "pace": pace,
                "indoor": kids,
                "timeOfDay": "morning",
                "origin": {"lat": region.origin[0], "lng": region.origin[1]},
            },
            "profile": {"topCategories": []},
            "candidates": candidates,
            "rules": {
                "courses": 3,
                "placesPerDay": {"min": low, "max": high},
                "lunch": "11:30-13:30",
                "dinner": "17:30-19:30",
                "noPlaceAfter": "20:00" if kids else None,
            },
        }
    )


# --- 추천 이유 채점 -------------------------------------------------------------


class Finding(BaseModel):
    number: int
    problem: str


class Judgement(BaseModel):
    unsupported: list[Finding]


JUDGE_PROMPT = """여행 앱의 추천 이유가 주어진 자료만으로 쓸 수 있는 문장인지 검사합니다.

각 줄은 "번호. 장소 이름 | 분류 | 실내외 | 앞 장소와의 직선 거리 | 추천 이유"입니다.

근거가 있는 내용: 이름이나 분류에서 누구나 알 수 있는 것(박물관이면 전시 관람, 해수욕장이면 바다, \
궁이면 궁궐 산책), 실내외, 앞 장소와의 거리, 여행 조건(동행, 일정).
근거가 없는 내용: 그 장소를 따로 알아야 쓸 수 있는 특징(건축 양식, 특정 전시물, 풍경, 역사, \
먹거리, 분위기), 거리나 실내외와 맞지 않는 설명. 5km가 넘는데 가깝다고 하면 맞지 않는 설명입니다.

근거가 없는 줄만 unsupported에 번호와 문제를 짧게 적습니다. 없으면 빈 목록입니다."""


def _km(a: Candidate, b: Candidate) -> float:
    dy = (a.lat - b.lat) * 111.2
    dx = (a.lng - b.lng) * 111.2 * math.cos(math.radians(a.lat))
    return math.hypot(dx, dy)


def _gap(request: AiCourseRequest, previous: Candidate | None, place: Candidate) -> str:
    if previous is not None:
        return f"{_km(previous, place):.1f}km"
    origin = request.conditions.origin
    assert origin is not None
    start = place.model_copy(update={"lat": origin.lat, "lng": origin.lng})
    return f"출발지에서 {_km(start, place):.1f}km"


async def judge(
    client: LlmClient, request: AiCourseRequest, response: AiCourseResponse
) -> tuple[list[str], int] | None:
    """(근거 없는 추천 이유, 전체 추천 이유 수). 채점에 실패하면 `None`."""
    by_id = {c.content_id: c for c in request.candidates}
    lines: list[str] = []
    for course in response.courses:
        for day in course.days:
            previous: Candidate | None = None
            for item in day.items:
                place = by_id[item.content_id]
                gap = _gap(request, previous, place)
                lines.append(
                    f"{len(lines) + 1}. {place.name} | {place.category} | {place.io} | {gap}"
                    f" | {item.reason}"
                )
                previous = place
    result = await client.generate_json(
        purpose=CallPurpose.PROFILE,
        prompt_version="judge",
        system=JUDGE_PROMPT,
        user=f"동행: {request.conditions.companion}\n" + "\n".join(lines),
        schema=Judgement,
        request_id=None,
        timeout_sec=120,
        max_output_tokens=16000,
    )
    if result.value is None:
        print(f"  채점 실패: {result.error}")
        return None
    numbers = {f.number: f.problem for f in result.value.unsupported}
    bad = [f"{lines[n - 1]}  ← {p}" for n, p in numbers.items() if 1 <= n <= len(lines)]
    return bad, len(lines)


# --- 품질 ----------------------------------------------------------------------


def show(request: AiCourseRequest, result: ComposeResult) -> None:
    names = {c.content_id: c.name for c in request.candidates}
    for course in result.response.courses:
        print(f"  ■ {course.title}: {course.summary}")
        for day in course.days:
            places = " → ".join(f"{names[i.content_id]}({i.stay_minutes}분)" for i in day.items)
            print(f"    {day.day_number}일차 {places}")


async def quality(names: list[str]) -> None:
    settings = get_settings()
    recorder = MemoryCallRecorder()
    client = ClaudeClient(settings, recorder)
    prompt = get_prompt_loader().load_configured("compose", settings)
    composer = LlmComposer(settings, client, prompt)
    regions = load_regions()
    times: list[float] = []
    total = failed = before = remaining = reasons = unsupported = 0
    for r, name in enumerate(names or regions):
        for k in range(2):
            request = make_request(regions[name], 2 * r + k, total)
            total += 1
            started = time.perf_counter()
            c = request.conditions
            label = f"[{name}] {c.companion} {c.pace} {c.days()}일"
            try:
                result = await composer.compose(request)
            except ComposeError as exc:
                failed += 1
                print(f"\n{label} 실패 {exc.code} {time.perf_counter() - started:.1f}초")
                continue
            times.append(time.perf_counter() - started)
            before += len(result.violations)
            remaining += len(result.remaining)
            print(
                f"\n{label} {times[-1]:.1f}초, 위반 {len(result.violations)}→"
                f"{len(result.remaining)}, 겹침 {result.overlap_max:.2f}"
            )
            show(request, result)
            for violation in result.remaining:
                print(f"  남은 위반: {violation}")
            judged = await judge(client, request, result.response)
            if judged is not None:
                unsupported += len(judged[0])
                reasons += judged[1]
                for line in judged[0]:
                    print(f"  근거 없음 {line}")
    await client.aclose()
    print(
        f"\n합계: 성공 {len(times)}/{total}, 중앙값 {statistics.median(times or [0]):.1f}초,"
        f" 최대 {max(times, default=0):.1f}초, 위반 {before}→{remaining},"
        f" 근거 없는 추천 이유 {unsupported}/{reasons}"
    )
    tokens = [
        sum(getattr(e, key) or 0 for e in recorder.entries)
        for key in ("prompt_tokens", "cache_read_tokens", "cache_creation_tokens", "output_tokens")
    ]
    print(f"토큰(채점 포함): 입력 {tokens[0]}, 캐시 {tokens[1]}/{tokens[2]}, 출력 {tokens[3]}")


# --- 동시 요청 ------------------------------------------------------------------


def load(concurrency: int, rounds: int) -> None:
    log_path = ROOT / ".live-load.log"
    env = {**os.environ, "AI_API_KEY": "load-test", "AI_DB_USER": ""}
    command = [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(LOAD_PORT)]
    command += ["--workers", "2", "--http", "h11"]
    with log_path.open("w") as log:
        server = subprocess.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=log)
    try:
        asyncio.run(_send(concurrency, rounds))
    finally:
        server.terminate()
        server.wait()
    text = log_path.read_text()
    log_path.unlink()
    print({k: text.count(f'"outcome": "{k}"') for k in ("OK", "TIMEOUT", "RATE_LIMITED", "ERROR")})


async def _send(concurrency: int, rounds: int) -> None:
    regions = list(load_regions().values())
    headers = {"Authorization": "Bearer load-test"}
    url = f"http://127.0.0.1:{LOAD_PORT}"
    async with httpx.AsyncClient(base_url=url, headers=headers, timeout=30) as http:
        for _ in range(40):
            try:
                await http.get("/health")
                break
            except httpx.TransportError:
                await asyncio.sleep(0.5)

        async def one(n: int) -> tuple[int, float]:
            request = make_request(regions[n % len(regions)], n, n)
            started = time.perf_counter()
            response = await http.post(
                "/v1/courses", json=request.model_dump(mode="json", by_alias=True)
            )
            return response.status_code, time.perf_counter() - started

        for r in range(rounds):
            results = await asyncio.gather(*(one(r * concurrency + i) for i in range(concurrency)))
            took = sorted(t for _, t in results)
            ok = sum(status == 200 for status, _ in results)
            print(
                f"{r + 1}회차: 동시 {concurrency}건, 성공 {ok},"
                f" 중앙값 {statistics.median(took):.1f}초, 최대 {took[-1]:.1f}초"
            )


if __name__ == "__main__":
    if not get_settings().anthropic_api_key.get_secret_value():
        sys.exit("ANTHROPIC_API_KEY가 없습니다 (.env).")
    mode, *args = sys.argv[1:] or ["quality"]
    if mode == "load":
        sizes = [int(a) for a in args]
        load(*(sizes + [8, 2][len(sizes) :]))
    else:
        asyncio.run(quality(args))
