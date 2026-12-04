"""실제 Claude로 코스를 만들어 시간·토큰·규칙 통과를 본다 (비용이 든다).

    uv run python scripts/live_compose.py [요청 수]

`.env`의 `ANTHROPIC_API_KEY`를 쓴다. 요청 하나에 Claude를 3번 부른다.
장소는 서울 도심의 실제 이름에 대략의 좌표·영업시간을 붙인 시험용 자료다.
"""

import asyncio
import statistics
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.compose.pipeline import ComposeError, LlmComposer  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.contract import AiCourseRequest  # noqa: E402
from app.llm import ClaudeClient, MemoryCallRecorder, get_prompt_loader  # noqa: E402

# 이름, 분류, 실내외, 위도, 경도, 영업, 쉬는 요일
PLACES = """
경복궁|궁|OUTDOOR|37.5796|126.9770|09:00-17:00|TUE
북촌한옥마을|전통마을|OUTDOOR|37.5826|126.9836||
창덕궁|궁|OUTDOOR|37.5794|126.9910|09:00-17:30|MON
인사동 문화의거리|거리|OUTDOOR|37.5740|126.9857||
국립민속박물관|박물관|INDOOR|37.5817|126.9790|09:00-18:00|
광화문광장|광장|OUTDOOR|37.5724|126.9769||
청계천|하천|OUTDOOR|37.5691|126.9787||
국립현대미술관 서울|미술관|INDOOR|37.5787|126.9802|10:00-18:00|
N서울타워|전망대|MIXED|37.5512|126.9882|10:00-22:00|
덕수궁|궁|OUTDOOR|37.5658|126.9752|09:00-20:00|MON
종묘|유적지|OUTDOOR|37.5746|126.9941|09:00-17:30|TUE
창경궁|궁|OUTDOOR|37.5788|126.9949|09:00-20:00|MON
서울역사박물관|박물관|INDOOR|37.5705|126.9706|09:00-18:00|MON
남산골한옥마을|전통마을|OUTDOOR|37.5593|126.9945|09:00-20:00|MON
동대문디자인플라자|전시관|MIXED|37.5665|127.0092|10:00-20:00|
낙산공원|공원|OUTDOOR|37.5806|127.0076||
광장시장|시장|INDOOR|37.5701|126.9996|09:00-22:00|
조계사|사찰|OUTDOOR|37.5739|126.9817||
탑골공원|공원|OUTDOOR|37.5713|126.9883|09:00-18:00|
국립고궁박물관|박물관|INDOOR|37.5766|126.9750|10:00-18:00|
통인시장|시장|INDOOR|37.5807|126.9699|10:00-18:00|
서대문형무소역사관|박물관|MIXED|37.5743|126.9562|09:30-17:00|MON
윤동주문학관|문학관|INDOOR|37.5925|126.9665|10:00-18:00|MON
환기미술관|미술관|INDOOR|37.5960|126.9630|10:00-18:00|MON
석파정 서울미술관|미술관|MIXED|37.5935|126.9610|10:00-18:00|MON,TUE
마로니에공원|공원|OUTDOOR|37.5804|127.0027||
혜화문|유적지|OUTDOOR|37.5880|127.0040||
이화벽화마을|마을|OUTDOOR|37.5790|127.0070||
숭례문|유적지|OUTDOOR|37.5600|126.9753|09:00-18:00|MON
남대문시장|시장|MIXED|37.5592|126.9777|09:00-18:00|SUN
"""

CASES: list[dict[str, Any]] = [
    {"companion": "couple", "pace": "relaxed", "days": 1, "places": (2, 3)},
    {"companion": "kids", "pace": "relaxed", "days": 2, "places": (1, 2)},
    {"companion": "friends", "pace": "packed", "days": 3, "places": (4, 5)},
    {"companion": "parents", "pace": "relaxed", "days": 4, "places": (2, 3)},
]


def make_request(number: int) -> AiCourseRequest:
    case = CASES[number % len(CASES)]
    kids = case["companion"] == "kids"
    candidates = []
    for i, line in enumerate(PLACES.strip().splitlines()):
        name, category, io, lat, lng, hours, rest = line.split("|")
        opens, _, closes = hours.partition("-")
        candidates.append(
            {
                "contentId": 126000 + i,
                "name": name,
                "lat": float(lat),
                "lng": float(lng),
                "category": category,
                "io": io,
                "openTime": opens or None,
                "closeTime": closes or None,
                "restDays": [d for d in rest.split(",") if d],
                "required": i == 4,
            }
        )
    return AiCourseRequest.model_validate(
        {
            "requestId": 900000 + number,
            "conditions": {
                "startDate": "2026-12-19",  # 토요일
                "endDate": f"2026-12-{18 + case['days']}",
                "startTime": "10:00",
                "companion": case["companion"],
                "childAgeGroup": "ELEMENTARY" if kids else None,
                "pace": case["pace"],
                "indoor": kids,
                "timeOfDay": "morning",
                "origin": {"lat": 37.5547, "lng": 126.9707},
            },
            "profile": {"topCategories": []},
            "candidates": candidates,
            "rules": {
                "courses": 3,
                "placesPerDay": {"min": case["places"][0], "max": case["places"][1]},
                "lunch": "11:30-13:30",
                "dinner": "17:30-19:30",
                "noPlaceAfter": "20:00" if kids else None,
            },
        }
    )


async def main(count: int) -> None:
    settings = get_settings()
    if not settings.anthropic_api_key.get_secret_value():
        sys.exit("ANTHROPIC_API_KEY가 없습니다 (.env).")
    recorder = MemoryCallRecorder()
    client = ClaudeClient(settings, recorder)
    composer = LlmComposer(
        settings, client, get_prompt_loader().load_configured("compose", settings)
    )
    times: list[float] = []
    failed = 0
    for n in range(count):
        request = make_request(n)
        names = {c.content_id: c.name for c in request.candidates}
        first_call = len(recorder.entries)
        started = time.perf_counter()
        try:
            result = await composer.compose(request)
        except ComposeError as exc:
            failed += 1
            print(f"\n[{n + 1}] 실패 {exc.code} ({time.perf_counter() - started:.1f}초)")
        else:
            times.append(time.perf_counter() - started)
            print(
                f"\n[{n + 1}] {request.conditions.companion} {request.conditions.days()}일"
                f" {times[-1]:.1f}초, 보정 전 위반 {len(result.violations)},"
                f" 남은 위반 {len(result.remaining)}, 겹침 {result.overlap_max:.2f},"
                f" 바꾼 문장 {result.reasons_replaced}"
            )
            for violation in result.violations:
                print(f"    - {violation}")
            for course in result.response.courses:
                print(f"  ■ {course.title}: {course.summary}")
                for day in course.days:
                    for item in day.items:
                        print(
                            f"    {day.day_number}일차 {names[item.content_id]}"
                            f" {item.stay_minutes}분 · {item.reason}"
                        )
        for e in recorder.entries[first_call:]:
            print(
                f"  호출 {e.course_theme} {e.outcome.value} {e.latency_ms}ms"
                f" 입력 {e.prompt_tokens}+캐시 {e.cache_read_tokens}/{e.cache_creation_tokens}"
                f" 출력 {e.output_tokens} {e.stop_reason}"
            )
    await client.aclose()
    if times:
        print(f"\n성공 {len(times)}/{count}, 중앙값 {statistics.median(times):.1f}초,", end=" ")
        print(f"최대 {max(times):.1f}초, 실패 {failed}")


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else len(CASES)))
