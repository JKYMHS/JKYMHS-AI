"""프롬프트 로더 (TRD 5.8).

`prompts/{name}.v{version}.txt`를 UTF-8로 읽는다. 쓰는 버전은 설정값
(`PROMPT_COMPOSE_VERSION` 등)으로 고르고, 읽은 내용은 프로세스 안에서 캐시한다.
파일 형식은 `prompts/README.md`에 있다.
"""

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from app.config import Settings

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"

# 경로 밖으로 나가지 않게 이름과 버전에 쓸 수 있는 글자를 제한한다.
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]*$")
# `ai_call_logs.prompt_version`이 VARCHAR(20)이다 (DB.md 3.4).
MAX_VERSION_LEN = 20


class PromptError(Exception):
    """프롬프트를 읽을 수 없다. 메시지에 이름·버전·경로를 담는다."""


class PromptVersionNotSetError(PromptError):
    """설정에 쓸 버전이 없다."""


class PromptNotFoundError(PromptError):
    """해당 버전의 파일이 없다."""


@dataclass(frozen=True, slots=True)
class Prompt:
    name: str
    version: str
    text: str


class PromptLoader:
    """한 폴더의 프롬프트를 읽고 캐시한다."""

    def __init__(self, root: Path = PROMPTS_DIR) -> None:
        self._root = root
        self._cache: dict[tuple[str, str], Prompt] = {}

    def path_for(self, name: str, version: str) -> Path:
        if not _NAME_RE.fullmatch(name):
            raise PromptError(f"프롬프트 이름 {name!r}이 올바르지 않습니다 (영어 소문자·숫자·_).")
        if not _VERSION_RE.fullmatch(version) or len(version) > MAX_VERSION_LEN:
            raise PromptError(
                f"프롬프트 버전 {version!r}이 올바르지 않습니다 "
                f"(영문·숫자·_·-, {MAX_VERSION_LEN}자 이내, 앞에 'v'를 붙이지 않음)."
            )
        return self._root / f"{name}.v{version}.txt"

    def load(self, name: str, version: str) -> Prompt:
        key = (name, version)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        path = self.path_for(name, version)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            available = sorted(p.name for p in self._root.glob(f"{name}.v*.txt"))
            raise PromptNotFoundError(
                f"프롬프트 파일이 없습니다: {path} (있는 버전: {', '.join(available) or '없음'})"
            ) from None
        if not text.strip():
            raise PromptError(f"프롬프트 파일이 비어 있습니다: {path}")
        prompt = Prompt(name=name, version=version, text=text)
        self._cache[key] = prompt
        return prompt

    def load_configured(self, name: str, settings: Settings) -> Prompt:
        """설정값 `PROMPT_{NAME}_VERSION`이 가리키는 버전을 읽는다."""
        field = f"prompt_{name}_version"
        if field not in Settings.model_fields:
            raise PromptError(f"{field.upper()} 설정이 없습니다.")
        version = getattr(settings, field)
        if not version:
            raise PromptVersionNotSetError(
                f"{field.upper()}가 비어 있습니다. 쓸 프롬프트 버전을 설정하세요."
            )
        return self.load(name, str(version))


@lru_cache
def get_prompt_loader() -> PromptLoader:
    """프로세스에서 함께 쓰는 로더 (`prompts/`)."""
    return PromptLoader()
