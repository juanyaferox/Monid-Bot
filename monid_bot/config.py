"""Settings, loaded from the environment and config files.

Config lives in ~/.config/monid-bot/config.env (written by `monid-bot setup`). A
./.env in the current directory, if present, is loaded first and wins.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _xdg(var: str, fallback: str) -> Path:
    value = os.environ.get(var)
    return Path(value) if value else Path.home() / fallback


CONFIG_DIR = _xdg("XDG_CONFIG_HOME", ".config") / "monid-bot"
DATA_DIR = _xdg("XDG_DATA_HOME", ".local/share") / "monid-bot"
DEFAULT_ENV_FILE = CONFIG_DIR / "config.env"


def load_dotenv(path: str | os.PathLike, override: bool = False) -> dict[str, str]:
    """Load KEY=VALUE lines into os.environ (existing variables win unless override=True)."""
    p = Path(path)
    if not p.is_file():
        return {}
    loaded: dict[str, str] = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        pair = _parse_env_line(line)
        if pair is None:
            continue
        key, value = pair
        loaded[key] = value
        if override or key not in os.environ:
            os.environ[key] = value
    return loaded


def _parse_env_line(raw: str) -> tuple[str, str] | None:
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        return None
    key, _, value = line.removeprefix("export ").partition("=")
    return key.strip(), _unquote(value.strip())


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value.split(" #", 1)[0].rstrip()  # drop an inline comment


def load_config(env_file: str | os.PathLike | None = None) -> list[Path]:
    """Load the given env file, or ./.env then the user config file. Returns the files read."""
    candidates = [Path(env_file)] if env_file else [Path(".env"), DEFAULT_ENV_FILE]
    read = []
    for p in candidates:
        if load_dotenv(p):
            read.append(p.resolve())
    return read


def write_dotenv(path: str | os.PathLike, updates: dict[str, str]) -> None:
    """Merge `updates` into an env file, keeping other lines, with owner-only permissions."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = p.read_text(encoding="utf-8").splitlines() if p.is_file() else []
    remaining = dict(updates)
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip().removeprefix("export ").strip()
        if "=" in line and not line.lstrip().startswith("#") and key in remaining:
            out.append(f"{key}={_quote(remaining.pop(key))}")
        else:
            out.append(line)
    out.extend(f"{k}={_quote(v)}" for k, v in remaining.items())
    p.touch(mode=0o600, exist_ok=True)
    p.chmod(0o600)
    p.write_text("\n".join(out) + "\n", encoding="utf-8")


def _quote(value: str) -> str:
    return f'"{value}"' if any(c in value for c in " #'\"") else value


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _env_bool(name: str, default: bool) -> bool:
    value = _env(name)
    return default if value is None else value.strip().lower() in ("1", "true", "yes", "on", "y")


@dataclass
class Settings:
    # Monid
    monid_api_key: str | None = None
    monid_api_base: str = "https://api.monid.ai"
    max_cost_per_run: float = 0.10      # USD, sent to Monid as maxCost on every run
    session_budget: float = 1.00        # USD per bot session (one chat, or one `ask`)
    run_timeout: float = 300.0          # seconds to wait for an async run
    max_result_chars: int = 12000       # how much run output the model sees
    output_dir: Path = DATA_DIR / "runs"
    simple_schemas: bool = False        # pass run input as a JSON string

    # Which subscription app answers: claude[:model] or gemini[:model]
    llm: str = "claude"
    turn_timeout: float = 900.0         # seconds per question

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            monid_api_key=_env("MONID_API_KEY"),
            monid_api_base=_env("MONID_API_BASE", "https://api.monid.ai").rstrip("/"),
            max_cost_per_run=float(_env("MONID_MAX_COST_PER_RUN", "0.10")),
            session_budget=float(_env("MONID_SESSION_BUDGET", "1.00")),
            run_timeout=float(_env("MONID_RUN_TIMEOUT", "300")),
            max_result_chars=int(_env("MONID_MAX_RESULT_CHARS", "12000")),
            output_dir=Path(_env("MONID_OUTPUT_DIR", str(DATA_DIR / "runs"))).expanduser(),
            simple_schemas=_env_bool("MONID_SIMPLE_SCHEMAS", False),
            llm=_env("LLM", "claude"),
            turn_timeout=float(_env("LLM_TURN_TIMEOUT", "900")),
        )
