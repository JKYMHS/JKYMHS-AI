"""코스 성격 (PRD 3.4): `config/course_themes.json`을 읽는다.

코스 1·2·3은 차례로 인기·대표, 이동이 짧은, 덜 알려진 코스다. 겹침 줄이기(`diversify`)가
교체 후보를 고르는 기준과, 추천 이유 검사(`sanitize_reasons`)가 제목·요약을 바꿀 때 쓰는
기본 문장을 담는다. 코드에 하드코딩하지 않는다 (TRD 11).
"""

import json
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

THEMES_PATH = Path(__file__).resolve().parents[2] / "config" / "course_themes.json"


class _ConfigModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, frozen=True, extra="ignore")


class CourseTheme(_ConfigModel):
    key: str = Field(min_length=1)
    description: str
    guide: str = Field(min_length=1)
    """LLM에 주는 장소 고르는 방법 (`prompts/compose`의 `<course_style>`)."""
    title: str = Field(min_length=1)
    """기본 제목. `{n}`은 코스 번호(1부터)."""
    summary: str = Field(min_length=1)
    """기본 요약. `{n}`은 코스 번호(1부터)."""
    rank_weight: float
    """Spring 후보 순서(점수 높은 순)의 가중치. 음수면 뒤쪽(덜 알려진) 후보를 고른다."""
    proximity_weight: float = Field(ge=0)
    """같은 날 장소와 가까운 정도의 가중치."""


class CourseThemes(_ConfigModel):
    proximity_scale_km: float = Field(gt=0)
    """가까움 점수 = 1 / (1 + 우회 거리 km / 이 값)."""
    themes: list[CourseTheme] = Field(min_length=1)
    """코스 순서대로."""
    extra_theme: CourseTheme
    """코스가 `themes`보다 많을 때."""

    def for_course(self, index: int) -> CourseTheme:
        """`index`번째(0부터) 코스의 성격. 제목·요약의 `{n}`을 코스 번호로 바꿔 돌려준다."""
        theme = self.themes[index] if index < len(self.themes) else self.extra_theme
        n = index + 1
        return theme.model_copy(
            update={"title": theme.title.format(n=n), "summary": theme.summary.format(n=n)}
        )


@lru_cache
def load_themes(path: Path = THEMES_PATH) -> CourseThemes:
    return CourseThemes.model_validate(json.loads(path.read_text(encoding="utf-8")))
