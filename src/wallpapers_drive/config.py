"""Application configuration with TOML file, environment variable and CLI overrides."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Mapping

from .errors import ConfigError
from .naming import NamingScheme

APP_NAME = "wallpapers-drive"
ENV_PREFIX = "WALLPAPERS_DRIVE_"
DEFAULT_DRIVE_FOLDER_NAME = "wallpapers"
DEFAULT_FILENAME_TEMPLATE = "{index:02d}-Wallpaper{suffix}"
DEFAULT_IGNORED_SUFFIXES = (".part", ".crdownload", ".tmp", ".swp", ".temp")
DEFAULT_SCOPES = ("https://www.googleapis.com/auth/drive",)

_PATH_FIELDS = {"local_dir", "credentials_file", "token_file", "state_file", "database_file"}
_INT_FIELDS = {"stable_checks", "max_retries", "connectivity_port", "max_operation_attempts"}
_FLOAT_FIELDS = {
    "stable_interval",
    "stable_timeout",
    "retry_backoff",
    "connectivity_timeout",
    "connectivity_interval",
    "drive_monitor_interval",
}
_LIST_FIELDS = {"ignored_suffixes", "scopes"}


def config_dir() -> Path:
    """Return the user configuration directory (respects XDG_CONFIG_HOME)."""
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / APP_NAME


def state_dir() -> Path:
    """Return the user state directory (respects XDG_STATE_HOME)."""
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / APP_NAME


def default_config_file() -> Path:
    """Return the default configuration file path."""
    return config_dir() / "config.toml"


@dataclass(frozen=True)
class Config:
    """Resolved application configuration."""

    local_dir: Path = field(default_factory=lambda: Path.home() / "Pictures" / "Wallpapers")
    drive_folder_name: str = DEFAULT_DRIVE_FOLDER_NAME
    filename_template: str = DEFAULT_FILENAME_TEMPLATE
    credentials_file: Path = field(default_factory=lambda: config_dir() / "credentials.json")
    token_file: Path = field(default_factory=lambda: config_dir() / "token.json")
    state_file: Path = field(default_factory=lambda: state_dir() / "state.json")
    database_file: Path = field(default_factory=lambda: state_dir() / "sync.db")
    ignored_suffixes: tuple[str, ...] = DEFAULT_IGNORED_SUFFIXES
    stable_checks: int = 2
    stable_interval: float = 1.0
    stable_timeout: float = 120.0
    max_retries: int = 3
    retry_backoff: float = 2.0
    scopes: tuple[str, ...] = DEFAULT_SCOPES
    connectivity_host: str = "drive.googleapis.com"
    connectivity_port: int = 443
    connectivity_timeout: float = 1.0
    connectivity_interval: float = 1.5
    max_operation_attempts: int = 5
    drive_monitor_interval: float = 30.0


def _coerce(name: str, value: Any) -> Any:
    if name in _PATH_FIELDS:
        return Path(str(value)).expanduser()
    if name in _INT_FIELDS:
        return int(value)
    if name in _FLOAT_FIELDS:
        return float(value)
    if name in _LIST_FIELDS:
        if isinstance(value, str):
            value = [part.strip() for part in value.split(",") if part.strip()]
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"expected a list of strings, got {type(value).__name__}")
        return tuple(str(part) for part in value)
    return str(value)


def _validate(config: Config) -> None:
    if not str(config.drive_folder_name).strip():
        raise ConfigError("drive_folder_name must not be empty")
    try:
        NamingScheme(config.filename_template)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    if config.stable_checks < 1:
        raise ConfigError("stable_checks must be at least 1")
    if config.stable_interval <= 0:
        raise ConfigError("stable_interval must be positive")
    if config.stable_timeout <= 0:
        raise ConfigError("stable_timeout must be positive")
    if config.max_retries < 1:
        raise ConfigError("max_retries must be at least 1")
    if config.retry_backoff < 1:
        raise ConfigError("retry_backoff must be at least 1")
    if not config.scopes:
        raise ConfigError("scopes must not be empty")
    if config.connectivity_timeout <= 0:
        raise ConfigError("connectivity_timeout must be positive")
    if config.connectivity_interval <= 0:
        raise ConfigError("connectivity_interval must be positive")
    if not (1 <= config.connectivity_port <= 65535):
        raise ConfigError("connectivity_port must be between 1 and 65535")
    if config.max_operation_attempts < 1:
        raise ConfigError("max_operation_attempts must be at least 1")
    if config.drive_monitor_interval <= 0:
        raise ConfigError("drive_monitor_interval must be positive")


def load_config(
    config_file: Path | None = None,
    overrides: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> Config:
    """Build a ``Config`` from defaults, an optional TOML file, environment and overrides.

    Precedence (lowest to highest): defaults, TOML file, environment variables
    prefixed with ``WALLPAPERS_DRIVE_``, explicit ``overrides``.
    """
    values: dict[str, Any] = {}

    resolved_file: Path | None = config_file
    if resolved_file is None:
        candidate = default_config_file()
        resolved_file = candidate if candidate.is_file() else None
    elif not resolved_file.is_file():
        raise ConfigError(f"Configuration file not found: {resolved_file}")

    if resolved_file is not None:
        try:
            with resolved_file.open("rb") as handle:
                loaded = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"Could not read configuration file {resolved_file}: {exc}") from exc
        values.update(loaded)

    environment = os.environ if env is None else env
    known_fields = {field.name for field in fields(Config)}
    for name in known_fields:
        env_name = ENV_PREFIX + name.upper()
        if env_name in environment:
            values[name] = environment[env_name]

    if overrides:
        values.update({key: value for key, value in overrides.items() if value is not None})

    unknown = set(values) - known_fields
    if unknown:
        raise ConfigError(f"Unknown configuration option(s): {', '.join(sorted(unknown))}")

    try:
        coerced = {name: _coerce(name, value) for name, value in values.items()}
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Invalid configuration value: {exc}") from exc

    config = replace(Config(), **coerced)
    _validate(config)
    return config
