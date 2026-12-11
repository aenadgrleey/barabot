"""Process-wide configuration loaded from layered private env files."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlsplit

from dotenv import load_dotenv

from barabot.core.telegram import TelegramBackend, TelegramTransport, telegram_env_path

# barabot/core/config.py → barabot/core → barabot → <project>
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

DATA_DIR = PROJECT_ROOT / "data"

_VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


class DeployEnvironment(Enum):
    develop = "develop"
    prod = "prod"


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is missing. Copy .env.example to .env and fill it in.")
    return value


def _float(name: str, default: float | None) -> float | None:
    raw = os.getenv(name, "").strip()
    return float(raw) if raw else default


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    return int(raw) if raw else default


@dataclass(frozen=True)
class WebConfig:
    """The HTTP server behind PUBLIC_URL, from config/web.env. It serves the MCP connector and the Mini App."""

    public_url: str  # PUBLIC_URL: HTTPS origin that clients and Telegram see, no trailing slash
    port: int  # WEB_PORT: local port behind the HTTPS proxy, bound to 127.0.0.1

    @property
    def mcp_url(self) -> str:
        """What a user pastes into their MCP client: the public URL with /mcp."""
        return self.public_url + "/mcp"


@dataclass(frozen=True)
class McpConfig:
    """Log In With Telegram for the MCP connector, from config/mcp.env. Required."""

    login_client_id: str  # from @BotFather > Login Widget
    login_client_secret: str


@dataclass(frozen=True)
class DeciderConfig:
    """The decision model that matches subscriptions, from config/processor.env."""

    name: str  # DECIDER: "jev" (TypeSafe Jev, the default), "subq" (SubQ Snap) or "mock" (develop only)
    api_key: str  # TYPESAFE_API_KEY for jev, SUBQ_API_KEY for subq, empty for mock
    model: str | None = None  # DECIDER_MODEL, such as subq-snap-latest; None: the decider's pinned model


# The key each decider needs; mock needs none.
DECIDER_KEYS = {"jev": "TYPESAFE_API_KEY", "subq": "SUBQ_API_KEY", "mock": None}


def _decider(environment: DeployEnvironment) -> DeciderConfig:
    name = os.getenv("DECIDER", "").strip() or "jev"
    if name not in DECIDER_KEYS:
        raise RuntimeError(f"DECIDER must be one of {', '.join(DECIDER_KEYS)}, got {name!r}")
    if name == "mock" and environment is not DeployEnvironment.develop:
        raise RuntimeError("DECIDER=mock is for develop installations such as stage; prod needs a real decider")
    model = os.getenv("DECIDER_MODEL", "").strip() or None
    key = DECIDER_KEYS[name]
    return DeciderConfig(name=name, api_key=_required(key) if key else "", model=model)


@dataclass(frozen=True)
class DrafterConfig:
    """The model that turns a /addsub request into subscription texts, from config/drafter.env. Required."""

    name: str  # DRAFTER: the provider, "openrouter" (the default)
    model: str | None  # DRAFTER_MODEL: the model on that provider; None is the provider's default
    reasoning: str | None  # DRAFTER_REASONING: the reasoning effort; None is the provider's default
    max_tokens: int | None  # DRAFTER_MAX_TOKENS: output tokens, reasoning included; None is the provider's default
    api_key: str  # OPENROUTER_API_KEY for openrouter


@dataclass(frozen=True)
class AgentConfig:
    """The bot's agent, which answers plain messages, from config/drafter.env. It uses the drafter's provider and
    key; empty values are the provider's defaults, as for the drafter."""

    model: str | None  # AGENT_MODEL
    reasoning: str | None  # AGENT_REASONING
    max_tokens: int | None  # AGENT_MAX_TOKENS: output tokens per model request, reasoning included


DRAFTER_KEYS = {"openrouter": "OPENROUTER_API_KEY"}
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high")


def _file_value(name: str, file: str, readme: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is missing. Write it to config/{file}, see README: {readme}.")
    return value


def _web() -> WebConfig:
    old = [name for name in ("MCP_PUBLIC_URL", "MCP_PORT") if os.getenv(name)]
    if old and not (os.getenv("PUBLIC_URL") and os.getenv("WEB_PORT")):
        raise RuntimeError(
            f"{' and '.join(old)} moved: write PUBLIC_URL and WEB_PORT to config/web.env "
            "and remove the old names from config/mcp.env."
        )
    public_url = _file_value("PUBLIC_URL", "web.env", "Web server").rstrip("/")
    if not public_url.startswith("https://"):
        raise RuntimeError("PUBLIC_URL must be an https:// URL")
    # Claude connects from Anthropic's servers and refuses a URL that names a port.
    if re.search(r":\d*$", urlsplit(public_url).netloc):
        raise RuntimeError(
            f"PUBLIC_URL must not name a port, got {public_url!r}. "
            "Claude only connects to the standard HTTPS port 443; publish the server there."
        )
    raw_port = _file_value("WEB_PORT", "web.env", "Web server")
    if not raw_port.isdigit() or not 0 < int(raw_port) < 65536:
        raise RuntimeError(f"WEB_PORT must be a TCP port number, got {raw_port!r}")
    return WebConfig(public_url=public_url, port=int(raw_port))


def _mirror(environment: DeployEnvironment) -> Path | None:
    """MIRROR_FROM: the root of another installation whose listings this one reads instead of Telegram."""
    raw = os.getenv("MIRROR_FROM", "").strip()
    if not raw:
        return None
    if environment is not DeployEnvironment.develop:
        raise RuntimeError("MIRROR_FROM is for develop installations such as stage; prod reads Telegram")
    root = Path(raw)
    if not root.is_absolute():
        raise RuntimeError(f"MIRROR_FROM must be an absolute path, got {raw!r}")
    if not (root / "data" / "barabot.sqlite").is_file():
        raise RuntimeError(f"MIRROR_FROM has no barabot database: {root / 'data' / 'barabot.sqlite'}")
    if root.resolve() == PROJECT_ROOT.resolve():
        raise RuntimeError("MIRROR_FROM must name another installation, not this one")
    return root


def _mcp() -> McpConfig:
    return McpConfig(
        login_client_id=_file_value("TELEGRAM_LOGIN_CLIENT_ID", "mcp.env", "MCP connector"),
        login_client_secret=_file_value("TELEGRAM_LOGIN_CLIENT_SECRET", "mcp.env", "MCP connector"),
    )


def _reasoning(name: str) -> str | None:
    reasoning = os.getenv(name, "").strip().lower() or None
    if reasoning is not None and reasoning not in REASONING_EFFORTS:
        raise RuntimeError(f"{name} must be one of {', '.join(REASONING_EFFORTS)}, got {reasoning!r}")
    return reasoning


def _max_tokens(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    if raw and not (raw.isdigit() and int(raw) > 0):
        raise RuntimeError(f"{name} must be a positive number, got {raw!r}")
    return int(raw) if raw else None


def _drafter() -> DrafterConfig:
    name = os.getenv("DRAFTER", "").strip() or "openrouter"
    if name not in DRAFTER_KEYS:
        raise RuntimeError(f"DRAFTER must be one of {', '.join(DRAFTER_KEYS)}, got {name!r}")
    return DrafterConfig(
        name=name,
        model=os.getenv("DRAFTER_MODEL", "").strip() or None,
        reasoning=_reasoning("DRAFTER_REASONING"),
        max_tokens=_max_tokens("DRAFTER_MAX_TOKENS"),
        api_key=_file_value(DRAFTER_KEYS[name], "drafter.env", "Adding subscriptions in the bot"),
    )


def _agent() -> AgentConfig:
    return AgentConfig(
        model=os.getenv("AGENT_MODEL", "").strip() or None,
        reasoning=_reasoning("AGENT_REASONING"),
        max_tokens=_max_tokens("AGENT_MAX_TOKENS"),
    )


@dataclass(frozen=True)
class Config:
    bot_token_path: ClassVar[Path] = PROJECT_ROOT / "config" / "bot.token"

    telegram: TelegramTransport
    environment: DeployEnvironment
    api_id: int  # with api_hash: the Telegram application of the bot and a local scraper session
    api_hash: str
    log_level: str
    backfill_hours: int
    decider: DeciderConfig
    budget_usd: float | None  # DECIDER_BUDGET_USD: hard limit on the active decider's spend; None = unlimited
    stats_interval_minutes: int  # digest period; 0 turns the digest off
    web: WebConfig
    mcp: McpConfig
    drafter: DrafterConfig
    agent: AgentConfig
    # MIRROR_FROM: root of the installation whose database the mirror scraper reads; None reads Telegram
    mirror_from: Path | None = None

    scraper_session_path: Path = field(default_factory=lambda: PROJECT_ROOT / "config" / "scraper.session")
    bot_session_path: Path = field(default_factory=lambda: PROJECT_ROOT / "config" / "bot.session")
    db_path: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / "barabot.sqlite")
    dbos_path: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / "dbos.sqlite")
    media_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / "media")
    lock_path: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / "barabot.lock")
    pid_path: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / "barabot.pid")


def _validate_api_hash(value: str) -> None:
    if not re.fullmatch(r"[0-9a-fA-F]{32}", value):
        raise RuntimeError("API_HASH must be 32 hex characters (get it from https://my.telegram.org)")


def _budget_usd() -> float | None:
    if os.getenv("JEV_BUDGET_USD") is not None or os.getenv("JEV_PRICE_PER_M_INPUT") is not None:
        raise RuntimeError(
            "JEV_BUDGET_USD is now DECIDER_BUDGET_USD and limits the active decider; "
            "JEV_PRICE_PER_M_INPUT is gone, each decider carries its price in code. "
            "Rename the first and remove the second in config/.env."
        )
    return _non_negative(_float("DECIDER_BUDGET_USD", None), "DECIDER_BUDGET_USD")


def _non_negative(value, name: str):
    if value is not None and value < 0:
        raise RuntimeError(f"{name} must be >= 0")
    return value


def load() -> Config:
    transport = TelegramBackend.configured(PROJECT_ROOT).resolve()
    # API_ID and API_HASH: the bot's Telethon client always needs them, a
    # local scraper session too.
    load_dotenv(telegram_env_path(PROJECT_ROOT / "config"), override=False)
    load_dotenv(PROJECT_ROOT / "config" / "processor.env", override=False)
    load_dotenv(PROJECT_ROOT / "config" / "web.env", override=False)
    load_dotenv(PROJECT_ROOT / "config" / "mcp.env", override=False)
    load_dotenv(PROJECT_ROOT / "config" / "drafter.env", override=False)
    load_dotenv(PROJECT_ROOT / "config" / ".env", override=False)

    raw_environment = os.getenv("BARABOT_ENV", "").strip()
    accepted_environments = "develop, prod"
    if not raw_environment:
        raise RuntimeError(f"BARABOT_ENV is missing; accepted values: {accepted_environments}")
    try:
        environment = DeployEnvironment(raw_environment)
    except ValueError as exc:
        raise RuntimeError(
            f"BARABOT_ENV has invalid value {raw_environment!r}; accepted values: {accepted_environments}"
        ) from exc

    api_id = int(_required("API_ID"))
    api_hash = _required("API_HASH")
    _validate_api_hash(api_hash)
    log_level = os.getenv("LOG_LEVEL", "INFO").upper()
    if log_level not in _VALID_LOG_LEVELS:
        raise RuntimeError(f"LOG_LEVEL must be one of {sorted(_VALID_LOG_LEVELS)}, got {log_level!r}")
    backfill_hours = _int("BACKFILL_HOURS", 24)
    if backfill_hours < 0:
        raise RuntimeError("BACKFILL_HOURS must be >= 0")

    return Config(
        telegram=transport,
        environment=environment,
        api_id=api_id,
        api_hash=api_hash,
        log_level=log_level,
        backfill_hours=backfill_hours,
        decider=_decider(environment),
        budget_usd=_budget_usd(),
        stats_interval_minutes=_non_negative(_int("STATS_INTERVAL_MINUTES", 60), "STATS_INTERVAL_MINUTES"),
        web=_web(),
        mcp=_mcp(),
        drafter=_drafter(),
        agent=_agent(),
        mirror_from=_mirror(environment),
    )
