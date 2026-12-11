from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import dotenv
import pytest

_ENV_VARS = (
    "BARABOT_ENV",
    "API_ID",
    "API_HASH",
    "LOG_LEVEL",
    "TYPESAFE_API_KEY",
    "DECIDER",
    "SUBQ_API_KEY",
    "DECIDER_MODEL",
    "DECIDER_BUDGET_USD",
    "JEV_BUDGET_USD",
    "JEV_PRICE_PER_M_INPUT",
    "PUBLIC_URL",
    "WEB_PORT",
    "MCP_PUBLIC_URL",
    "MCP_PORT",
    "TELEGRAM_LOGIN_CLIENT_ID",
    "TELEGRAM_LOGIN_CLIENT_SECRET",
    "OPENROUTER_API_KEY",
    "MIRROR_FROM",
)


def _import_config(monkeypatch: pytest.MonkeyPatch):
    dotenv_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_load_dotenv(*args: object, **kwargs: object) -> bool:
        dotenv_calls.append((args, kwargs))
        return False

    monkeypatch.setattr(dotenv, "load_dotenv", fake_load_dotenv)
    sys.modules.pop("barabot.core.config", None)
    module = importlib.import_module("barabot.core.config")
    return module, dotenv_calls


def _set_valid_environment(monkeypatch: pytest.MonkeyPatch, environment: str) -> None:
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BARABOT_ENV", environment)
    monkeypatch.setenv("API_ID", "12345")
    monkeypatch.setenv("API_HASH", "a" * 32)
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-typesafe-key")
    monkeypatch.setenv("PUBLIC_URL", "https://barabot.example/")
    monkeypatch.setenv("WEB_PORT", "8765")
    monkeypatch.setenv("TELEGRAM_LOGIN_CLIENT_ID", "1")
    monkeypatch.setenv("TELEGRAM_LOGIN_CLIENT_SECRET", "s")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")


def test_load_merges_domain_files_before_process_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, _ = _import_config(monkeypatch)
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    project_root = Path(__file__).resolve().parents[2]
    file_values = {
        project_root / "config" / "telegram.env": {
            "API_ID": "12345",
            "API_HASH": "a" * 32,
        },
        project_root / "config" / "processor.env": {
            "TYPESAFE_API_KEY": "processor-key",
        },
        project_root / "config" / "web.env": {
            "PUBLIC_URL": "https://barabot.example",
            "WEB_PORT": "8765",
        },
        project_root / "config" / "mcp.env": {
            "TELEGRAM_LOGIN_CLIENT_ID": "1",
            "TELEGRAM_LOGIN_CLIENT_SECRET": "s",
        },
        project_root / "config" / "drafter.env": {
            "OPENROUTER_API_KEY": "or-key",
        },
        project_root / "config" / ".env": {
            "BARABOT_ENV": "develop",
            "API_ID": "99999",
            "TYPESAFE_API_KEY": "legacy-key",
            "LOG_LEVEL": "DEBUG",
        },
    }

    def fake_load(path: Path, *, override: bool) -> bool:
        assert override is False
        for name, value in file_values[path].items():
            if name not in os.environ:
                monkeypatch.setenv(name, value)
        return True

    monkeypatch.setattr(config, "load_dotenv", fake_load)

    loaded = config.load()

    assert loaded.api_id == 12345
    assert loaded.decider == config.DeciderConfig("jev", "processor-key")
    assert loaded.log_level == "WARNING"


def test_subq_decider_needs_its_own_key_and_not_typesafes(monkeypatch: pytest.MonkeyPatch) -> None:
    config, _ = _import_config(monkeypatch)
    _set_valid_environment(monkeypatch, "develop")
    monkeypatch.delenv("TYPESAFE_API_KEY")
    monkeypatch.setenv("DECIDER", "subq")
    with pytest.raises(RuntimeError, match="SUBQ_API_KEY is missing"):
        config.load()
    monkeypatch.setenv("SUBQ_API_KEY", "subq-key")
    assert config.load().decider == config.DeciderConfig("subq", "subq-key")
    monkeypatch.setenv("DECIDER_MODEL", "subq-snap-latest")
    assert config.load().decider == config.DeciderConfig("subq", "subq-key", "subq-snap-latest")


@pytest.mark.parametrize("old", ["JEV_BUDGET_USD", "JEV_PRICE_PER_M_INPUT"])
def test_the_old_jev_budget_names_fail_the_check(monkeypatch: pytest.MonkeyPatch, old: str) -> None:
    config, _ = _import_config(monkeypatch)
    _set_valid_environment(monkeypatch, "develop")
    monkeypatch.setenv(old, "5")
    with pytest.raises(RuntimeError, match="JEV_BUDGET_USD is now DECIDER_BUDGET_USD"):
        config.load()


def test_decider_budget_is_the_spend_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    config, _ = _import_config(monkeypatch)
    _set_valid_environment(monkeypatch, "develop")
    assert config.load().budget_usd is None
    monkeypatch.setenv("DECIDER_BUDGET_USD", "5")
    assert config.load().budget_usd == 5.0


def test_unknown_decider_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    config, _ = _import_config(monkeypatch)
    _set_valid_environment(monkeypatch, "develop")
    monkeypatch.setenv("DECIDER", "gpt")
    with pytest.raises(RuntimeError, match="DECIDER must be one of jev, subq, mock"):
        config.load()


@pytest.mark.parametrize("raw", ["develop", "prod"])
def test_load_parses_deploy_environment(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    config, _ = _import_config(monkeypatch)
    _set_valid_environment(monkeypatch, raw)

    loaded = config.load()

    assert loaded.environment is config.DeployEnvironment(raw)


def test_missing_barabot_env_fails_with_accepted_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, _ = _import_config(monkeypatch)
    _set_valid_environment(monkeypatch, "develop")
    monkeypatch.delenv("BARABOT_ENV")

    with pytest.raises(RuntimeError, match=r"BARABOT_ENV.*develop.*prod"):
        config.load()


def test_invalid_barabot_env_fails_with_value_and_accepted_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, _ = _import_config(monkeypatch)
    _set_valid_environment(monkeypatch, "staging")

    with pytest.raises(RuntimeError, match=r"BARABOT_ENV.*staging.*develop.*prod"):
        config.load()


def test_telegram_backend_file_and_override(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from barabot.core.telegram import TelegramBackend, TelegramConfigError

    monkeypatch.delenv("TELEGRAM_BACKEND")
    monkeypatch.setitem(sys.modules, "tgmux", SimpleNamespace(SharedClient=object))
    path = tmp_path / "config" / ".env"
    path.parent.mkdir()
    assert TelegramBackend.configured(tmp_path).resolve().client_type is object
    path.write_text("TELEGRAM_BACKEND=telethon\n")
    assert TelegramBackend.configured(tmp_path).resolve().uses_local_session
    monkeypatch.setenv("TELEGRAM_BACKEND", "tgmux")
    assert TelegramBackend.configured(tmp_path).resolve().client_type is object
    monkeypatch.setenv("TELEGRAM_BACKEND", "typo")
    with pytest.raises(TelegramConfigError, match="TELEGRAM_BACKEND"):
        TelegramBackend.configured(tmp_path)


def test_web_and_mcp_config_are_required(monkeypatch: pytest.MonkeyPatch) -> None:
    config, _ = _import_config(monkeypatch)
    _set_valid_environment(monkeypatch, "prod")
    loaded = config.load()
    assert loaded.web.public_url == "https://barabot.example"
    assert loaded.web.mcp_url == "https://barabot.example/mcp"
    monkeypatch.setenv("WEB_PORT", "http")
    with pytest.raises(RuntimeError, match="WEB_PORT must be a TCP port"):
        config.load()
    monkeypatch.delenv("WEB_PORT")
    with pytest.raises(RuntimeError, match="WEB_PORT is missing.*config/web.env"):
        config.load()
    monkeypatch.setenv("WEB_PORT", "8765")
    monkeypatch.delenv("TELEGRAM_LOGIN_CLIENT_ID")
    with pytest.raises(RuntimeError, match="TELEGRAM_LOGIN_CLIENT_ID is missing.*config/mcp.env"):
        config.load()


def test_drafter_defaults_to_openrouter_and_its_key_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    config, _ = _import_config(monkeypatch)
    _set_valid_environment(monkeypatch, "prod")
    assert config.load().drafter == config.DrafterConfig(
        name="openrouter", model=None, reasoning=None, max_tokens=None, api_key="or-key"
    )
    monkeypatch.delenv("OPENROUTER_API_KEY")
    with pytest.raises(RuntimeError, match="OPENROUTER_API_KEY is missing.*config/drafter.env"):
        config.load()


def test_drafter_provider_and_model_come_from_config(monkeypatch: pytest.MonkeyPatch) -> None:
    config, _ = _import_config(monkeypatch)
    _set_valid_environment(monkeypatch, "prod")
    monkeypatch.setenv("DRAFTER", "openrouter")
    monkeypatch.setenv("DRAFTER_MODEL", " google/gemini-3-flash ")
    assert config.load().drafter.model == "google/gemini-3-flash"
    monkeypatch.setenv("DRAFTER_REASONING", " Low ")
    assert config.load().drafter.reasoning == "low"
    monkeypatch.setenv("DRAFTER_REASONING", "max")
    with pytest.raises(RuntimeError, match="DRAFTER_REASONING must be one of none, minimal, low, medium, high"):
        config.load()
    monkeypatch.delenv("DRAFTER_REASONING")
    monkeypatch.setenv("DRAFTER_MAX_TOKENS", " 4000 ")
    assert config.load().drafter.max_tokens == 4000
    monkeypatch.setenv("DRAFTER_MAX_TOKENS", "0")
    with pytest.raises(RuntimeError, match="DRAFTER_MAX_TOKENS must be a positive number, got '0'"):
        config.load()
    monkeypatch.delenv("DRAFTER_MAX_TOKENS")
    monkeypatch.setenv("DRAFTER", "nope")
    with pytest.raises(RuntimeError, match="DRAFTER must be one of openrouter, got 'nope'"):
        config.load()


def test_agent_model_comes_from_drafter_env_and_defaults_to_the_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    config, _ = _import_config(monkeypatch)
    _set_valid_environment(monkeypatch, "prod")
    assert config.load().agent == config.AgentConfig(model=None, reasoning=None, max_tokens=None)
    monkeypatch.setenv("AGENT_MODEL", " google/gemini-3-flash ")
    monkeypatch.setenv("AGENT_REASONING", "Low")
    monkeypatch.setenv("AGENT_MAX_TOKENS", "4000")
    assert config.load().agent == config.AgentConfig(model="google/gemini-3-flash", reasoning="low", max_tokens=4000)
    monkeypatch.setenv("AGENT_MAX_TOKENS", "-1")
    with pytest.raises(RuntimeError, match="AGENT_MAX_TOKENS must be a positive number"):
        config.load()


@pytest.mark.parametrize("url", ["https://barabot.example:8443", "https://barabot.example:443/"])
def test_public_url_must_not_name_a_port(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    config, _ = _import_config(monkeypatch)
    _set_valid_environment(monkeypatch, "prod")
    monkeypatch.setenv("PUBLIC_URL", url)
    with pytest.raises(RuntimeError, match="PUBLIC_URL must not name a port.*443"):
        config.load()


def test_the_old_mcp_names_ask_for_web_env(monkeypatch: pytest.MonkeyPatch) -> None:
    config, _ = _import_config(monkeypatch)
    _set_valid_environment(monkeypatch, "prod")
    monkeypatch.delenv("PUBLIC_URL")
    monkeypatch.delenv("WEB_PORT")
    monkeypatch.setenv("MCP_PUBLIC_URL", "https://barabot.example")
    monkeypatch.setenv("MCP_PORT", "8765")
    with pytest.raises(RuntimeError, match="MCP_PUBLIC_URL and MCP_PORT moved.*config/web.env"):
        config.load()


def test_mirror_from_reads_another_installation_in_develop_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config, _ = _import_config(monkeypatch)
    _set_valid_environment(monkeypatch, "develop")
    assert config.load().mirror_from is None
    monkeypatch.setenv("MIRROR_FROM", str(tmp_path))
    with pytest.raises(RuntimeError, match="MIRROR_FROM has no barabot database"):
        config.load()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "barabot.sqlite").touch()
    assert config.load().mirror_from == tmp_path
    monkeypatch.setenv("MIRROR_FROM", "relative/path")
    with pytest.raises(RuntimeError, match="absolute path"):
        config.load()
    monkeypatch.setenv("MIRROR_FROM", str(tmp_path))
    monkeypatch.setenv("BARABOT_ENV", "prod")
    with pytest.raises(RuntimeError, match="MIRROR_FROM is for develop"):
        config.load()


def test_mock_decider_needs_no_key_and_only_runs_on_develop(monkeypatch: pytest.MonkeyPatch) -> None:
    config, _ = _import_config(monkeypatch)
    _set_valid_environment(monkeypatch, "develop")
    monkeypatch.delenv("TYPESAFE_API_KEY")
    monkeypatch.setenv("DECIDER", "mock")
    assert config.load().decider == config.DeciderConfig("mock", "")
    monkeypatch.setenv("BARABOT_ENV", "prod")
    with pytest.raises(RuntimeError, match="DECIDER=mock is for develop"):
        config.load()
