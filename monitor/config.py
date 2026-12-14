"""Configuration: environment settings and the YAML target list."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import yaml

MIN_INTERVAL_SECONDS = 10


class ConfigError(ValueError):
    """Raised when targets.yaml or the environment is invalid."""


def normalize_database_url(url: str) -> str:
    """Make provider URLs (postgres://, postgresql://) work with SQLAlchemy + psycopg2."""
    url = url.strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg2://" + url[len("postgresql://"):]
    return url


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name} must be an integer, got {raw!r}") from exc


@dataclass(frozen=True)
class Settings:
    database_url: str
    targets_file: Path
    telegram_bot_token: str | None
    telegram_chat_id: str | None
    failure_threshold: int
    ssl_warn_days: int
    retention_days: int
    metrics_port: int
    max_workers: int
    log_level: str

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @classmethod
    def from_env(cls) -> Settings:
        database_url = os.getenv("DATABASE_URL", "").strip()
        if not database_url:
            raise ConfigError(
                "DATABASE_URL is not set. Example: "
                "postgresql://user:password@localhost:5432/uptime"
            )
        return cls(
            database_url=normalize_database_url(database_url),
            targets_file=Path(os.getenv("TARGETS_FILE", "config/targets.yaml")),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN") or None,
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID") or None,
            failure_threshold=max(1, _env_int("FAILURE_THRESHOLD", 2)),
            ssl_warn_days=max(1, _env_int("SSL_WARN_DAYS", 14)),
            retention_days=max(1, _env_int("RETENTION_DAYS", 30)),
            metrics_port=_env_int("METRICS_PORT", int(os.getenv("PORT", "8000"))),
            max_workers=max(1, _env_int("MAX_WORKERS", 20)),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        )


@dataclass(frozen=True)
class Target:
    name: str
    url: str
    method: str = "GET"
    interval_seconds: int = 60
    timeout_seconds: float = 10.0
    expected_status: tuple[int, ...] = ()
    keyword: str | None = None
    verify_ssl: bool = True
    check_ssl_expiry: bool = True
    headers: dict[str, str] = field(default_factory=dict)

    def status_ok(self, code: int) -> bool:
        if self.expected_status:
            return code in self.expected_status
        return 200 <= code < 400


def parse_target(raw: object, index: int) -> Target:
    if not isinstance(raw, dict):
        raise ConfigError(f"targets[{index}] must be a mapping")
    name = str(raw.get("name", "")).strip()
    url = str(raw.get("url", "")).strip()
    if not name:
        raise ConfigError(f"targets[{index}]: 'name' is required")
    if not url:
        raise ConfigError(f"target {name!r}: 'url' is required")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ConfigError(f"target {name!r}: url must start with http:// or https://")

    try:
        interval = int(raw.get("interval_seconds", 60))
        timeout = float(raw.get("timeout_seconds", 10))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"target {name!r}: interval/timeout must be numbers") from exc
    if interval < MIN_INTERVAL_SECONDS:
        raise ConfigError(f"target {name!r}: interval_seconds must be >= {MIN_INTERVAL_SECONDS}")
    if timeout <= 0:
        raise ConfigError(f"target {name!r}: timeout_seconds must be > 0")

    expected = raw.get("expected_status") or ()
    if isinstance(expected, int):
        expected = (expected,)
    try:
        expected_t = tuple(int(code) for code in expected)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"target {name!r}: expected_status must be an int or list") from exc

    headers = raw.get("headers") or {}
    if not isinstance(headers, dict):
        raise ConfigError(f"target {name!r}: headers must be a mapping")

    keyword = raw.get("keyword")
    return Target(
        name=name,
        url=url,
        method=str(raw.get("method", "GET")).upper(),
        interval_seconds=interval,
        timeout_seconds=timeout,
        expected_status=expected_t,
        keyword=str(keyword) if keyword else None,
        verify_ssl=bool(raw.get("verify_ssl", True)),
        check_ssl_expiry=bool(raw.get("check_ssl_expiry", True)),
        headers={str(k): str(v) for k, v in headers.items()},
    )


def load_targets(path: Path, allow_empty: bool = False) -> list[Target]:
    """Read and validate targets.yaml. Raises ConfigError on any problem.

    With allow_empty=True a missing file or an empty list is fine (targets can also be added from
    the dashboard).
    """
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        if allow_empty:
            return []
        raise ConfigError(f"Targets file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc

    items = (data or {}).get("targets") if isinstance(data, dict) else None
    if not items and allow_empty:
        return []
    if not isinstance(items, list) or not items:
        raise ConfigError(f"{path} must contain a non-empty 'targets:' list")

    targets = [parse_target(item, i) for i, item in enumerate(items)]
    names = [t.name for t in targets]
    duplicates = {n for n in names if names.count(n) > 1}
    if duplicates:
        raise ConfigError(f"Duplicate target names: {', '.join(sorted(duplicates))}")
    return targets
