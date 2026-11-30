"""겹침 줄이기(`diversify`) 측정 (T3-5).

임시 구성(`app.compose.nearest`)으로 무작위 요청 수천 건의 코스를 짜고, 겹침 줄이기 전·후의
코스 쌍별 최대 겹침 분포, 한도 초과 비율, Spring 검증 위반 수를 비교한다.

요청은 운영 DB 없이 만든 합성 요청이다(평가셋 T3-1이 생기면 그것으로 바꾼다).
- 서울 시내 무작위 중심에서 반경 약 8km 안의 후보 8–41곳, 꼭 포함 0–2곳
- 기간 1–4일, 페이스(여유롭게·알차게), 동행(아이 동반이면 하루 장소 수 하나 적게)
- 쉬는 요일(없음·월·모름), 축제 일부, 영업시간 일부

    uv run python scripts/measure_diversify.py --count 3000 --seed 7
"""

import argparse
import random
import statistics
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.compose.diversify import diversify  # noqa: E402
from app.compose.nearest import load_texts, plan  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.contract import AiCourseRequest, AiCourseResponse  # noqa: E402
from app.rules import validate  # noqa: E402

_COMPANIONS = ["alone", "couple", "friends", "kids", "parents"]
_CATEGORIES = ["궁", "박물관", "미술관", "공원", "시장", "전시관", "사찰", "전망대"]
_HOURS: list[tuple[str | None, str | None, str | None]] = [
    (None, None, None),
    ("09:00", "18:00", "17:00"),
    ("10:00", "20:00", None),
    ("09:00", "22:00", None),
]


def _candidate(
    rng: random.Random,
    content_id: int,
    center: tuple[float, float],
    start: date,
    days: int,
    required: bool,
) -> dict[str, Any]:
    lat = center[0] + rng.uniform(-0.07, 0.07)
    lng = center[1] + rng.uniform(-0.09, 0.09)
    open_time, close_time, last_entry = rng.choice(_HOURS)
    candidate: dict[str, Any] = {
        "contentId": content_id,
        "name": f"장소{content_id}",
        "lat": lat,
        "lng": lng,
        "category": rng.choice(_CATEGORIES),
        "io": rng.choice(["INDOOR", "OUTDOOR", "MIXED"]),
        "openTime": open_time,
        "closeTime": close_time,
        "lastEntryTime": last_entry,
        "restDays": rng.choice([[], [], ["MON"], None]),
        "eventStartDate": None,
        "eventEndDate": None,
        "required": required,
    }
    if rng.random() < 0.08:  # 축제: 기간이 여행과 겹치거나 일부만 겹친다
        first = start + timedelta(days=rng.randint(-3, days - 1))
        candidate.update(
            category="축제",
            openTime=None,
            closeTime=None,
            lastEntryTime=None,
            restDays=None,
            eventStartDate=first.isoformat(),
            eventEndDate=(first + timedelta(days=rng.randint(0, 4))).isoformat(),
        )
    return candidate


def make_request(rng: random.Random, request_id: int) -> AiCourseRequest:
    days = rng.randint(1, 4)
    start = date(2026, 12, 1) + timedelta(days=rng.randint(0, 30))
    companion = rng.choice(_COMPANIONS)
    pace = rng.choice(["relaxed", "packed"])
    low, high = (2, 3) if pace == "relaxed" else (4, 5)
    if companion == "kids":
        low, high = low - 1, high - 1
    center = (37.55 + rng.uniform(-0.05, 0.05), 126.98 + rng.uniform(-0.08, 0.08))
    count = rng.randint(8, 41)
    n_required = rng.choice([0, 0, 1, 2])
    candidates = [
        _candidate(rng, 1000 + n, center, start, days, required=n < n_required)
        for n in range(count)
    ]
    rng.shuffle(candidates)
    return AiCourseRequest.model_validate(
        {
            "requestId": request_id,
            "conditions": {
                "startDate": start.isoformat(),
                "endDate": (start + timedelta(days=days - 1)).isoformat(),
                "startTime": rng.choice(["09:00", "10:00", "13:00"]),
                "companion": companion,
                "childAgeGroup": "ELEMENTARY" if companion == "kids" else None,
                "pace": pace,
                "indoor": rng.random() < 0.3,
                "timeOfDay": rng.choice(["early", "morning", "afternoon"]),
                "origin": {"lat": center[0], "lng": center[1]},
            },
            "profile": {"topCategories": []},
            "candidates": candidates,
            "rules": {
                "courses": 3,
                "placesPerDay": {"min": low, "max": high},
                "lunch": "11:30-13:30",
                "dinner": "17:30-19:30",
                "noPlaceAfter": "20:00" if companion == "kids" else None,
            },
            "violations": [],
        }
    )


def _percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def _describe(values: list[float]) -> str:
    return (
        f"평균 {statistics.fmean(values):.3f} · 중앙값 {statistics.median(values):.3f} · "
        f"p90 {_percentile(values, 0.9):.3f} · 최대 {max(values):.3f}"
    )


def _histogram(values: list[float]) -> list[str]:
    bins = [(0.0, 0.0), (0.0, 0.25), (0.25, 0.5), (0.5, 0.75), (0.75, 1.0)]
    labels = ["= 0", "(0, 0.25]", "(0.25, 0.5]", "(0.5, 0.75]", "(0.75, 1]"]
    rows = []
    for (low, high), label in zip(bins, labels, strict=True):
        if high == 0.0:
            n = sum(1 for v in values if v == 0)
        else:
            n = sum(1 for v in values if low < v <= high)
        rows.append(f"{label:>12}: {n:5d} ({n / len(values):6.1%})")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--count", type=int, default=3000)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()

    settings = get_settings()
    limit = settings.course_overlap_max
    texts = load_texts()
    rng = random.Random(args.seed)

    before: list[float] = []
    after: list[float] = []
    violations_before = violations_after = 0
    swaps = reverted = 0
    worse = 0
    # 남은 한도 초과를 후보 공급으로 나눈다. 코스마다 꼭 포함이 아닌 장소가 m곳이면,
    # 세 코스가 쌍마다 겹침 0.5 이하가 되려면 꼭 포함이 아닌 후보가 대략 1.5m곳 이상 있어야 한다.
    over_after_enough = over_after_short = enough_total = 0
    elapsed: list[float] = []
    for n in range(args.count):
        request = make_request(rng, n)
        response = plan(request, texts)
        started = time.perf_counter()
        result = diversify(
            request,
            response.courses,
            overlap_max=limit,
            reason_max_chars=settings.reason_max_chars,
        )
        elapsed.append((time.perf_counter() - started) * 1000)
        before.append(result.max_before)
        after.append(result.max_after)
        swaps += len(result.swaps)
        reverted += len(result.reverted)
        vb = len(validate(request, response))
        va = len(validate(request, AiCourseResponse(courses=result.courses)))
        violations_before += vb
        violations_after += va
        worse += va > vb
        per_day = request.rules.places_per_day.max
        n_required = sum(1 for c in request.candidates if c.required)
        needed = request.conditions.days() * per_day - n_required
        supply = len(request.candidates) - n_required
        enough = supply >= 1.5 * needed
        enough_total += enough
        if result.max_after > limit:
            if enough:
                over_after_enough += 1
            else:
                over_after_short += 1

    over_before = sum(1 for v in before if v > limit)
    over_after = sum(1 for v in after if v > limit)
    total = args.count
    print(f"요청 {total}건 (seed {args.seed}), 한도 COURSE_OVERLAP_MAX = {limit}")
    print()
    print("코스 쌍별 최대 겹침 (요청마다 세 쌍 중 최댓값)")
    print(f"  전: {_describe(before)}")
    print(f"  후: {_describe(after)}")
    print()
    print("분포 (전)")
    print("\n".join("  " + row for row in _histogram(before)))
    print("분포 (후)")
    print("\n".join("  " + row for row in _histogram(after)))
    print()
    print(
        f"한도 초과 요청: 전 {over_before} ({over_before / total:.1%}) → "
        f"후 {over_after} ({over_after / total:.1%})"
    )
    short_total = total - enough_total
    print(
        f"  후보 충분(꼭 포함 아닌 후보 ≥ 1.5 × 코스당 필요 수) {enough_total}건 중 "
        f"{over_after_enough}건 ({over_after_enough / max(enough_total, 1):.1%})"
    )
    print(
        f"  후보 부족 {short_total}건 중 {over_after_short}건 "
        f"({over_after_short / max(short_total, 1):.1%})"
    )
    print(f"교체 {swaps}건, 위반이 늘어 되돌린 교체 {reverted}건")
    print(
        f"Spring 검증 위반 합계: 전 {violations_before} → 후 {violations_after} "
        f"(위반이 늘어난 요청 {worse}건)"
    )
    print(
        f"diversify 처리 시간(ms): 중앙값 {statistics.median(elapsed):.1f} · "
        f"p95 {_percentile(elapsed, 0.95):.1f} · 최대 {max(elapsed):.1f}"
    )


if __name__ == "__main__":
    main()
