from pathlib import Path

import pytest

from app.llm.prompts import (
    PROMPTS_DIR,
    PromptError,
    PromptLoader,
    PromptNotFoundError,
    PromptVersionNotSetError,
    get_prompt_loader,
)
from tests.llm.fakes import settings


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "compose.v1.txt").write_text("역할: 여행 코스 작성\n", encoding="utf-8")
    (tmp_path / "compose.v2.txt").write_text("두 번째 버전\n", encoding="utf-8")
    return tmp_path


def test_loads_versioned_file(root: Path) -> None:
    prompt = PromptLoader(root).load("compose", "2")

    assert prompt.name == "compose"
    assert prompt.version == "2"
    assert prompt.text == "두 번째 버전\n"


def test_caches_within_process(root: Path) -> None:
    loader = PromptLoader(root)
    first = loader.load("compose", "1")
    (root / "compose.v1.txt").write_text("바뀐 내용", encoding="utf-8")

    assert loader.load("compose", "1") is first
    assert PromptLoader(root).load("compose", "1").text == "바뀐 내용"


def test_missing_version_names_path_and_available(root: Path) -> None:
    with pytest.raises(PromptNotFoundError) as excinfo:
        PromptLoader(root).load("compose", "9")

    message = str(excinfo.value)
    assert "compose.v9.txt" in message
    assert "compose.v1.txt" in message
    assert "compose.v2.txt" in message


def test_empty_file_is_error(root: Path) -> None:
    (root / "compose.v3.txt").write_text("  \n", encoding="utf-8")

    with pytest.raises(PromptError, match="비어"):
        PromptLoader(root).load("compose", "3")


@pytest.mark.parametrize(
    ("name", "version"),
    [
        ("../compose", "1"),
        ("compose", "../1"),
        ("compose", "1/../../x"),
        ("Compose", "1"),
        ("compose", ""),
        ("compose", "x" * 21),
    ],
)
def test_rejects_bad_name_or_version(root: Path, name: str, version: str) -> None:
    with pytest.raises(PromptError):
        PromptLoader(root).load(name, version)


def test_load_configured_uses_setting(root: Path) -> None:
    prompt = PromptLoader(root).load_configured("compose", settings(prompt_compose_version="2"))

    assert prompt.version == "2"
    assert prompt.text == "두 번째 버전\n"


def test_load_configured_requires_version(root: Path) -> None:
    with pytest.raises(PromptVersionNotSetError, match="PROMPT_COMPOSE_VERSION"):
        PromptLoader(root).load_configured("compose", settings(prompt_compose_version=None))


def test_load_configured_unknown_setting(root: Path) -> None:
    with pytest.raises(PromptError, match="PROMPT_NOPE_VERSION"):
        PromptLoader(root).load_configured("nope", settings())


def test_default_loader_points_at_repo_prompts() -> None:
    assert PROMPTS_DIR.name == "prompts"
    assert (PROMPTS_DIR / "README.md").is_file()
    assert get_prompt_loader() is get_prompt_loader()
