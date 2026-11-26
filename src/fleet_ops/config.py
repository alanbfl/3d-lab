"""Strict .env loading and validation for the 3d fleet operations layer."""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Mapping
from urllib.parse import urlparse

MASK = "***"
FORBIDDEN_ENV_NAME = ".env.global"
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_NOTIFY_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
_ENTITY_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
_TRUE = ("1", "true", "yes", "on")
_FALSE = ("", "0", "false", "no", "off")


class ConfigError(Exception):
    """Missing, malformed, or invalid configuration.

    Messages name the file, line, or key only, never a value.
    """


@dataclass(frozen=True)
class Lab3dConfig:
    n4p_moonraker_url: str | None
    n4p_ssh_host: str
    n4p_ssh_user: str
    n4p_ssh_key: str
    cc_sdcp_host: str
    cc_sdcp_port: int
    request_timeout: float
    data_dir: str
    db_path: str
    haos_url: str | None
    haos_token: str = field(repr=False)
    haos_request_timeout: float = 0.0
    haos_notify_service: str = ""
    haos_n4p_plug_entity: str = ""
    haos_cc_plug_entity: str = ""
    haos_smoke_sensor_entity: str = ""
    run_live_tests: bool = False

    def redacted_dict(self) -> dict:
        data = asdict(self)
        data["haos_token"] = MASK if self.haos_token else ""
        return data


def default_env_path() -> Path:
    return Path(__file__).resolve().parents[2] / ".env"


def _reject_forbidden(path: Path) -> None:
    if path.name.lower() == FORBIDDEN_ENV_NAME:
        raise ConfigError(f"{path.name}:1:1: [ERROR] this file must never be read")


def _unquote(value: str, name: str, lineno: int) -> str:
    if value[:1] in ("'", '"'):
        quote = value[0]
        if len(value) < 2 or value[-1] != quote:
            raise ConfigError(f"{name}:{lineno}:1: [ERROR] unterminated quote")
        return value[1:-1]
    return value.split(" #", 1)[0].strip()


def load_env_file(path: str | os.PathLike | None = None) -> dict[str, str]:
    """Parse a strict KEY=VALUE .env file; .env.global is always rejected."""
    env_path = Path(path) if path is not None else default_env_path()
    _reject_forbidden(env_path)
    try:
        text = env_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(
            f"{env_path.name}:1:1: [ERROR] cannot read env file ({type(exc).__name__})"
        ) from None
    values: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep:
            raise ConfigError(f"{env_path.name}:{lineno}:1: [ERROR] malformed line, expected KEY=VALUE")
        if not _KEY_RE.match(key):
            raise ConfigError(f"{env_path.name}:{lineno}:1: [ERROR] invalid variable name")
        values[key] = _unquote(value.strip(), env_path.name, lineno)
    return values


def _text(env: Mapping[str, str], name: str) -> str:
    return str(env.get(name, "")).strip()


def _required(env: Mapping[str, str], name: str) -> str:
    value = _text(env, name)
    if not value:
        raise ConfigError(f"config:1:1: [ERROR] {name} is required and must be non-empty")
    return value


def _positive_number(env: Mapping[str, str], name: str) -> float:
    raw = _required(env, name)
    try:
        number = float(raw)
    except ValueError:
        raise ConfigError(f"config:1:1: [ERROR] {name} must be a positive number") from None
    if not number > 0 or number == float("inf"):
        raise ConfigError(f"config:1:1: [ERROR] {name} must be a positive number")
    return number


def _port(env: Mapping[str, str], name: str) -> int:
    raw = _required(env, name)
    try:
        number = int(raw)
    except ValueError:
        raise ConfigError(f"config:1:1: [ERROR] {name} must be an integer port") from None
    if not 0 < number < 65536:
        raise ConfigError(f"config:1:1: [ERROR] {name} must be in 1..65535")
    return number


def _optional_url(env: Mapping[str, str], name: str) -> str | None:
    raw = _text(env, name)
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
        host = parsed.hostname
    except ValueError:
        parsed, host = None, None
    if parsed is None or parsed.scheme not in ("http", "https") or not host:
        raise ConfigError(f"config:1:1: [ERROR] {name} must be an http or https URL with a host")
    return raw.rstrip("/")


def _optional_pattern(env: Mapping[str, str], name: str, pattern: re.Pattern, label: str) -> str:
    raw = _text(env, name)
    if raw and not pattern.match(raw):
        raise ConfigError(f"config:1:1: [ERROR] {name} must use {label} format")
    return raw


def _flag(env: Mapping[str, str], name: str) -> bool:
    raw = _text(env, name).lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ConfigError(f"config:1:1: [ERROR] {name} must be 0 or 1")


def _db_inside_data_dir(data_dir: str, db_path: str) -> None:
    root = os.path.normcase(os.path.abspath(data_dir))
    target = os.path.normcase(os.path.abspath(db_path))
    if os.path.commonpath([root, target]) != root or root == target:
        raise ConfigError("config:1:1: [ERROR] LAB3D_DB_PATH must be inside LAB3D_DATA_DIR")


def config_from_mapping(env: Mapping[str, str]) -> Lab3dConfig:
    """Validate a flat key mapping into a Lab3dConfig."""
    data_dir = _required(env, "LAB3D_DATA_DIR")
    db_path = _required(env, "LAB3D_DB_PATH")
    _db_inside_data_dir(data_dir, db_path)
    return Lab3dConfig(
        n4p_moonraker_url=_optional_url(env, "N4P_MOONRAKER_URL"),
        n4p_ssh_host=_text(env, "N4P_SSH_HOST"),
        n4p_ssh_user=_text(env, "N4P_SSH_USER"),
        n4p_ssh_key=_text(env, "N4P_SSH_KEY"),
        cc_sdcp_host=_text(env, "CC_SDCP_HOST"),
        cc_sdcp_port=_port(env, "CC_SDCP_PORT"),
        request_timeout=_positive_number(env, "LAB3D_REQUEST_TIMEOUT"),
        data_dir=data_dir,
        db_path=db_path,
        haos_url=_optional_url(env, "HAOS_URL"),
        haos_token=_text(env, "HAOS_TOKEN"),
        haos_request_timeout=_positive_number(env, "HAOS_REQUEST_TIMEOUT"),
        haos_notify_service=_optional_pattern(env, "HAOS_NOTIFY_SERVICE", _NOTIFY_RE, "domain.service"),
        haos_n4p_plug_entity=_optional_pattern(env, "HAOS_N4P_PLUG_ENTITY", _ENTITY_RE, "domain.object_id"),
        haos_cc_plug_entity=_optional_pattern(env, "HAOS_CC_PLUG_ENTITY", _ENTITY_RE, "domain.object_id"),
        haos_smoke_sensor_entity=_optional_pattern(
            env, "HAOS_SMOKE_SENSOR_ENTITY", _ENTITY_RE, "domain.object_id"
        ),
        run_live_tests=_flag(env, "LAB3D_RUN_LIVE_TESTS"),
    )


def load_config(
    env_path: str | os.PathLike | None = None,
    environ: Mapping[str, str] | None = None,
) -> Lab3dConfig:
    """Build a Lab3dConfig.

    environ alone is the only source (isolated tests). With env_path, the file
    is overlaid by environ when given, else by os.environ. With neither, the
    project .env (when present) is overlaid by os.environ.
    """
    if env_path is not None:
        _reject_forbidden(Path(env_path))
    if environ is not None and env_path is None:
        return config_from_mapping(environ)
    merged: dict[str, str] = {}
    if env_path is not None or default_env_path().exists():
        merged.update(load_env_file(env_path))
    merged.update(environ if environ is not None else os.environ)
    return config_from_mapping(merged)


def require_n4p_moonraker_url(config: Lab3dConfig) -> str:
    if not config.n4p_moonraker_url:
        raise ConfigError("config:1:1: [ERROR] N4P_MOONRAKER_URL is required for this command")
    return config.n4p_moonraker_url


def require_haos_credentials(config: Lab3dConfig) -> tuple[str, str]:
    if not config.haos_url:
        raise ConfigError("config:1:1: [ERROR] HAOS_URL is required for this command")
    if not config.haos_token:
        raise ConfigError("config:1:1: [ERROR] HAOS_TOKEN is required for this command")
    return config.haos_url, config.haos_token
