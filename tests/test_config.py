import pytest
from pydantic import SecretStr

from app.config import Settings

# TRD 11장의 키 전부
TRD_KEYS = {
    "AI_API_KEY",
    "ANTHROPIC_API_KEY",
    "LLM_COMPOSE_MODEL",
    "LLM_BATCH_MODEL",
    "COMPOSE_EFFORT",
    "BATCH_EFFORT",
    "COMPOSE_THINKING",
    "LLM_REFUSAL_FALLBACK",
    "COMPOSE_DEADLINE_SEC",
    "COMPOSE_CALL_TIMEOUT_SEC",
    "COMPOSE_MAX_OUTPUT_TOKENS",
    "LLM_CONCURRENCY",
    "COURSE_OVERLAP_MAX",
    "REASON_MAX_CHARS",
    "PROMPT_COMPOSE_VERSION",
    "UVICORN_WORKERS",
    "LLM_MONTHLY_BUDGET_USD",
    "ALERT_WEBHOOK_URL",
}

# Gemini에서 Claude로 바꾸며 지운 키
REMOVED_KEYS = {
    "GEMINI_API_KEY",
    "GEMINI_COMPOSE_MODEL",
    "GEMINI_BATCH_MODEL",
    "GEMINI_EMBED_MODEL",
    "COMPOSE_THINKING_BUDGET",
    "GEMINI_MONTHLY_BUDGET_USD",
}


def test_all_trd_keys_defined() -> None:
    fields = {name.upper() for name in Settings.model_fields}
    assert fields >= TRD_KEYS


def test_removed_keys_are_gone() -> None:
    fields = {name.upper() for name in Settings.model_fields}
    assert not fields & REMOVED_KEYS


def test_env_example_lists_keys() -> None:
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    keys = {line.split("=", 1)[0] for line in text.splitlines() if "=" in line and line[0] != "#"}
    assert keys >= TRD_KEYS
    assert not keys & REMOVED_KEYS


def test_defaults_match_trd(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in TRD_KEYS:
        monkeypatch.delenv(key, raising=False)
    s = Settings(_env_file=None)

    assert s.llm_compose_model == "claude-sonnet-5-5"
    assert s.llm_batch_model == "claude-sonnet-5-5"
    assert s.compose_effort == "medium"
    assert s.batch_effort == "medium"
    assert s.compose_thinking == "between_tools"
    assert s.llm_refusal_fallback is True
    assert s.compose_deadline_sec == 18
    assert s.compose_call_timeout_sec == 12
    # Claude는 thinking 토큰도 max_tokens 안에 센다
    assert s.compose_max_output_tokens == 8000
    # 프로세스당 값. 서버 전체 24(TRD 5.3) = 워커 2 × 12
    assert s.llm_concurrency == 12
    assert s.uvicorn_workers * s.llm_concurrency == 24
    assert s.course_overlap_max == 0.5
    assert s.reason_max_chars == 40
    assert s.uvicorn_workers == 2
    assert s.ai_db_name == "ai"
    assert s.jkymhs_db_name == "jkymhs"
    assert s.ai_api_key.get_secret_value() == ""
    assert s.anthropic_api_key.get_secret_value() == ""
    assert s.llm_monthly_budget_usd is None
    assert s.alert_webhook_url.get_secret_value() == ""


def test_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_API_KEY", "test-key")
    monkeypatch.setenv("COMPOSE_DEADLINE_SEC", "15")
    monkeypatch.setenv("LLM_COMPOSE_MODEL", "claude-x")
    monkeypatch.setenv("COMPOSE_THINKING", "between_tools")
    monkeypatch.setenv("LLM_REFUSAL_FALLBACK", "false")
    monkeypatch.setenv("AI_DB_PORT", "3307")

    s = Settings(_env_file=None)

    assert s.ai_api_key.get_secret_value() == "test-key"
    assert s.compose_deadline_sec == 15
    assert s.llm_compose_model == "claude-x"
    assert s.compose_thinking == "between_tools"
    assert s.llm_refusal_fallback is False
    assert s.ai_db_port == 3307


def test_secrets_hidden_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_API_KEY", "top-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-secret")
    monkeypatch.setenv("AI_DB_PASSWORD", "db-secret")
    monkeypatch.setenv("ALERT_WEBHOOK_URL", "https://hooks.example/webhook-secret")

    s = Settings(_env_file=None)

    assert isinstance(s.ai_db_password, SecretStr)
    text = repr(s) + str(s.model_dump())
    for secret in ("top-secret", "anthropic-secret", "db-secret", "webhook-secret"):
        assert secret not in text


def test_rejects_invalid_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COURSE_OVERLAP_MAX", "1.5")
    with pytest.raises(ValueError, match="course_overlap_max"):
        Settings(_env_file=None)


def test_rejects_unknown_log_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "VERBOSE")
    with pytest.raises(ValueError, match="log_level"):
        Settings(_env_file=None)


@pytest.mark.parametrize("timeout", ["18", "20"])
def test_call_timeout_must_be_below_deadline(monkeypatch: pytest.MonkeyPatch, timeout: str) -> None:
    monkeypatch.setenv("COMPOSE_DEADLINE_SEC", "18")
    monkeypatch.setenv("COMPOSE_CALL_TIMEOUT_SEC", timeout)
    with pytest.raises(ValueError, match="compose_call_timeout_sec"):
        Settings(_env_file=None)


def test_repair_min_stay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REPAIR_MIN_STAY_MIN", raising=False)
    assert Settings(_env_file=None).repair_min_stay_min == 30

    # Spring이 30분 미만을 90분으로 바꾸므로 30 아래는 받지 않는다
    monkeypatch.setenv("REPAIR_MIN_STAY_MIN", "20")
    with pytest.raises(ValueError, match="repair_min_stay_min"):
        Settings(_env_file=None)


def test_repair_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REPAIR_BUDGET_MS", raising=False)
    assert Settings(_env_file=None).repair_budget_ms == 150

    monkeypatch.setenv("REPAIR_BUDGET_MS", "0")
    with pytest.raises(ValueError, match="repair_budget_ms"):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    ("key", "value"), [("COMPOSE_EFFORT", "extreme"), ("COMPOSE_THINKING", "off")]
)
def test_rejects_unknown_effort_or_thinking(
    monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match=key.lower()):
        Settings(_env_file=None)


@pytest.mark.parametrize("effort", ["xhigh", "max"])
def test_between_tools_needs_effort_high_or_below(
    monkeypatch: pytest.MonkeyPatch, effort: str
) -> None:
    monkeypatch.setenv("COMPOSE_THINKING", "between_tools")
    monkeypatch.setenv("COMPOSE_EFFORT", effort)
    with pytest.raises(ValueError, match="between_tools"):
        Settings(_env_file=None)
    # adaptive면 받는다
    monkeypatch.setenv("COMPOSE_THINKING", "adaptive")
    assert Settings(_env_file=None).compose_effort == effort


def test_env_example_loads_as_is(monkeypatch: pytest.MonkeyPatch) -> None:
    """`.env.example`을 그대로 복사해도 앱이 뜬다. 비워 둔 값은 기본값이 된다."""
    from pathlib import Path

    for key in TRD_KEYS:
        monkeypatch.delenv(key, raising=False)
    s = Settings(_env_file=Path(__file__).resolve().parents[1] / ".env.example")
    assert s.llm_monthly_budget_usd is None
    assert s.prompt_compose_version == "1"
