"""코스 하나를 만들 때 LLM에 보내는 사용자 메시지 (TRD 5.3).

고정된 규칙은 시스템 프롬프트(`prompts/compose.v*.txt`)에 있고, 여기서는 요청마다 바뀌는
조건·후보·위반만 쓴다. LLM이 날짜나 거리를 계산하지 않게 미리 계산해서 넣는다.

- 방문가능일: 쉬는 요일과 축제 기간을 반영한 일차. 꼭 포함 장소는 이 검사에서 빠지므로(TRD 3.4)
  여는 날이 없으면 모든 날로 둔다. 꼭 포함이 아니고 여는 날도 없는 후보는 보내지 않는다.
- 취향: 사용자가 좋아하는 분류(`profile.topCategories`)의 장소. 체류·설명: 장소 보강 정보.
- 출발지순위·묶음: 좌표 대신 넣는 거리 정보. 출발지 좌표와 사용자 정보는 넣지 않는다 (TRD 8).
"""

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import timedelta
from types import MappingProxyType

from app.compose.nearest import is_open_on
from app.compose.place_info import PlaceInfo
from app.compose.themes import CourseTheme
from app.contract import AiCourseRequest, Candidate
from app.rules import day_starts

_COMPANIONS = {
    "alone": "혼자",
    "couple": "연인과",
    "friends": "친구와",
    "kids": "아이와",
    "parents": "부모님과",
}
_CHILD_AGES = {"INFANT": "영유아", "ELEMENTARY": "초등학생", "TEEN": "청소년"}
_PACES = {"relaxed": "여유롭게", "packed": "알차게"}
_IO = {"INDOOR": "실내", "OUTDOOR": "실외", "MIXED": "실내외"}
_WEEKDAYS = "월화수목금토일"

NEAR_KM = 2.0
"""묶음 기호의 숫자까지 같은 장소 사이의 최대 거리 (프롬프트에도 적혀 있다)."""
_KM_PER_DEGREE = 111.2

_HEADER = "id|이름|분류|실내외|영업|방문가능일|필수|출발지순위|묶음|취향|체류|설명"
_COURSE_PREFIX = re.compile(r"^코스 (\d+): ")


def build_user_prompt(
    request: AiCourseRequest,
    theme: CourseTheme,
    course_number: int,
    info: Mapping[int, PlaceInfo] = MappingProxyType({}),
) -> str:
    """`course_number`번째(1부터) 코스를 만드는 사용자 메시지. `info`는 장소 보강 정보."""
    parts = [
        f"<trip>\n{_trip(request)}\n</trip>",
        f"<candidates>\n{_candidates(request, info)}\n</candidates>",
        f"<course_style>\n{theme.description}. {theme.guide}\n</course_style>",
    ]
    problems = _problems(request.violations, course_number)
    if problems:
        parts.append("<previous_problems>\n" + "\n".join(problems) + "\n</previous_problems>")
    return "\n\n".join(parts)


def _trip(request: AiCourseRequest) -> str:
    c = request.conditions
    rules = request.rules
    companion = _COMPANIONS[c.companion]
    if c.child_age_group is not None:
        companion += f" ({_CHILD_AGES[c.child_age_group]})"
    lines = [
        f"동행: {companion}",
        f"페이스: {_PACES[c.pace]}",
        f"실내 위주: {'예' if c.indoor else '아니오'}",
        f"하루 장소 수: {rules.places_per_day.min}–{rules.places_per_day.max}곳",
        f"점심 시간대: {rules.lunch}, 저녁 시간대: {rules.dinner}",
    ]
    if rules.no_place_after is not None:
        lines.append(f"모든 일정은 {rules.no_place_after} 전에 끝나야 합니다.")
    for i, start in enumerate(day_starts(request)):
        day = c.start_date + timedelta(days=i)
        lines.append(f"{i + 1}일차: {_WEEKDAYS[day.weekday()]}요일, {start:%H:%M} 시작")
    return "\n".join(lines)


def _candidates(request: AiCourseRequest, info: Mapping[int, PlaceInfo]) -> str:
    c = request.conditions
    dates = [c.start_date + timedelta(days=i) for i in range(c.days())]
    rows: list[tuple[Candidate, list[int]]] = []
    seen: set[int] = set()
    for candidate in request.candidates:
        if candidate.content_id in seen:
            continue
        seen.add(candidate.content_id)
        days = [i + 1 for i, day in enumerate(dates) if is_open_on(candidate, day)]
        if not days and candidate.required:
            days = list(range(1, len(dates) + 1))
        if days:
            rows.append((candidate, days))

    places = [candidate for candidate, _ in rows]
    ranks = _origin_ranks(request, places)
    groups = group_labels(places, max(2 * len(dates), 4))
    liked = {c.lcls2 for c in request.profile.top_categories if c.score > 0}
    lines = [_HEADER]
    for (p, days), rank, group in zip(rows, ranks, groups, strict=True):
        known = info.get(p.content_id, PlaceInfo())
        fields = [
            str(p.content_id),
            _clean(p.name),
            _clean(p.category or "-"),
            "-" if p.io is None else _IO[p.io],
            _hours(p),
            ",".join(map(str, days)),
            "Y" if p.required else "N",
            rank,
            group,
            "Y" if known.lcls2 in liked else "-",
            "-" if known.stay is None else f"{known.stay[0]}-{known.stay[1]}",
            _clean(known.description or "-"),
        ]
        lines.append("|".join(fields))
    return "\n".join(lines)


def _clean(text: str) -> str:
    """한 줄 형식이 깨지지 않게 구분자·줄바꿈·태그 괄호를 없앤다."""
    return " ".join(re.sub(r"[|<>]", " ", text).split()) or "-"


def _hours(p: Candidate) -> str:
    if p.open_time is None and p.close_time is None:
        return "-"
    start = "" if p.open_time is None else f"{p.open_time:%H:%M}"
    end = "" if p.close_time is None else f"{p.close_time:%H:%M}"
    entry = "" if p.last_entry_time is None else f"(입장 {p.last_entry_time:%H:%M}까지)"
    return f"{start}-{end}{entry}"


def _origin_ranks(request: AiCourseRequest, places: Sequence[Candidate]) -> list[str]:
    origin = request.conditions.origin
    if origin is None:
        return ["-"] * len(places)
    order = sorted(
        range(len(places)),
        key=lambda i: _distance(origin.lat, origin.lng, places[i].lat, places[i].lng),
    )
    ranks = [""] * len(places)
    for rank, i in enumerate(order, start=1):
        ranks[i] = str(rank)
    return ranks


def group_labels(places: Sequence[Candidate], count: int) -> list[str]:
    """지역 기호와 가까운 곳 번호(A1, A2, B1, …).

    글자는 장소를 최대 `count`개 지역으로 나눈 것이라 지역의 크기가 여행지마다 다르다.
    숫자까지 같으면 서로 `NEAR_KM` 안이다.
    """
    labels = [""] * len(places)
    areas = _cluster(places, range(len(places)), max_groups=count)
    for letter, area in enumerate(areas):
        for number, near in enumerate(_cluster(places, area, max_km=NEAR_KM), start=1):
            for i in near:
                labels[i] = f"{chr(ord('A') + letter)}{number}"
    return labels


def _cluster(
    places: Sequence[Candidate],
    members: Iterable[int],
    *,
    max_groups: int = 1,
    max_km: float = math.inf,
) -> list[list[int]]:
    """가까운 묶음끼리 합친다(complete linkage). 묶음 안의 가장 먼 거리가 기준이다.

    묶음이 `max_groups`개가 되거나, 합치면 `max_km`를 넘을 때 멈춘다.
    """
    groups = [[i] for i in members]
    far = [[_distance_km(places[a[0]], places[b[0]]) for b in groups] for a in groups]
    while len(groups) > max_groups:
        km, x, y = min((far[x][y], x, y) for y in range(len(groups)) for x in range(y))
        if km > max_km:
            break
        groups[x] += groups.pop(y)
        merged = far.pop(y)
        far[x] = [max(a, b) for a, b in zip(far[x], merged, strict=True)]
        for row in far:
            del row[y]
        for k, row in enumerate(far):
            row[x] = far[x][k]
    return sorted(groups, key=min)


def _distance_km(a: Candidate, b: Candidate) -> float:
    return _KM_PER_DEGREE * _distance(a.lat, a.lng, b.lat, b.lng)


def _distance(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """비교용 거리 (위도 1도 단위)."""
    return math.hypot(lat1 - lat2, (lng1 - lng2) * math.cos(math.radians((lat1 + lat2) / 2)))


def _problems(violations: Sequence[str], course_number: int) -> list[str]:
    """이 코스의 위반만. `코스 N: `이 없는 위반은 모든 코스에 넣는다."""
    result = []
    for text in violations:
        match = _COURSE_PREFIX.match(text)
        if match is None:
            result.append(f"- {text}")
        elif int(match[1]) == course_number:
            result.append(f"- {text[match.end() :]}")
    return result
