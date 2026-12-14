"""PostgreSQL storage layer (SQLAlchemy Core)."""
from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    delete,
    insert,
    inspect,
    select,
    text,
    true,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateColumn

from .checker import CheckResult
from .config import ConfigError, Target, parse_target

log = logging.getLogger(__name__)

metadata = MetaData()
_BigPK = BigInteger().with_variant(Integer, "sqlite")  # SQLite only autoincrements INTEGER PKs

targets_table = Table(
    "targets",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(200), nullable=False, unique=True),
    Column("url", Text, nullable=False),
    Column("interval_seconds", Integer, nullable=False),
    Column("enabled", Boolean, nullable=False, default=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    # Added in v1.1 (targets can be managed from the dashboard). `source` is 'file' for targets that
    # come from targets.yaml and 'ui' for targets added in the dashboard.
    Column("source", String(10), nullable=False, server_default=text("'file'")),
    Column("method", String(10), nullable=False, server_default=text("'GET'")),
    Column("timeout_seconds", Float, nullable=False, server_default=text("10")),
    Column("expected_status", String(100)),
    Column("keyword", Text),
    Column("verify_ssl", Boolean, nullable=False, server_default=true()),
    Column("check_ssl_expiry", Boolean, nullable=False, server_default=true()),
)

checks_table = Table(
    "checks",
    metadata,
    Column("id", _BigPK, primary_key=True),
    Column("target_id", Integer, ForeignKey("targets.id", ondelete="CASCADE"), nullable=False),
    Column("checked_at", DateTime(timezone=True), nullable=False),
    Column("is_up", Boolean, nullable=False),
    Column("status_code", Integer),
    Column("response_ms", Float),
    Column("ttfb_ms", Float),
    Column("ssl_days_left", Integer),
    Column("error", Text),
    Index("ix_checks_target_time", "target_id", "checked_at"),
    Index("ix_checks_time", "checked_at"),
)

incidents_table = Table(
    "incidents",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("target_id", Integer, ForeignKey("targets.id", ondelete="CASCADE"), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("ended_at", DateTime(timezone=True)),
    Column("error", Text),
    Index("ix_incidents_target_started", "target_id", "started_at"),
)


@dataclass(frozen=True)
class OpenIncident:
    id: int
    started_at: datetime


def utcnow() -> datetime:
    return datetime.now(UTC)


def ensure_aware(dt: datetime) -> datetime:
    """SQLite returns naive datetimes; Postgres returns aware ones. Normalise to UTC-aware."""
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class Database:
    def __init__(self, url: str) -> None:
        if url.startswith("sqlite"):
            self.engine: Engine = create_engine(
                url, connect_args={"check_same_thread": False}, poolclass=StaticPool
            )
        else:
            self.engine = create_engine(
                url, pool_pre_ping=True, pool_size=5, max_overflow=5, pool_recycle=1800
            )

    def init_schema(self) -> None:
        metadata.create_all(self.engine)
        self._migrate()

    def _migrate(self) -> None:
        """Add columns introduced after the first release to an existing `targets` table."""
        existing = {c["name"] for c in inspect(self.engine).get_columns(targets_table.name)}
        missing = [c for c in targets_table.columns if c.name not in existing]
        if not missing:
            return
        with self.engine.begin() as conn:
            for column in missing:
                ddl = CreateColumn(column).compile(dialect=self.engine.dialect)
                conn.execute(text(f"ALTER TABLE {targets_table.name} ADD COLUMN {ddl}"))
                log.info("Database upgraded: added targets.%s", column.name)

    def dispose(self) -> None:
        self.engine.dispose()

    # ---- targets -------------------------------------------------------------------------
    def sync_file_targets(self, targets: Iterable[Target]) -> dict[str, int]:
        """Upsert targets from targets.yaml (source='file') and disable file targets that were
        removed from the file. Targets added in the dashboard are never touched, except that a
        name defined in the file takes over a dashboard target with the same name.
        Returns name -> id for the given targets."""
        targets = list(targets)
        wanted = {t.name for t in targets}
        with self.engine.begin() as conn:
            existing = {
                row.name: (row.id, row.source)
                for row in conn.execute(
                    select(targets_table.c.name, targets_table.c.id, targets_table.c.source)
                )
            }
            for t in targets:
                values = dict(
                    url=t.url,
                    interval_seconds=t.interval_seconds,
                    enabled=True,
                    source="file",
                    method=t.method,
                    timeout_seconds=t.timeout_seconds,
                    expected_status=",".join(str(c) for c in t.expected_status) or None,
                    keyword=t.keyword,
                    verify_ssl=t.verify_ssl,
                    check_ssl_expiry=t.check_ssl_expiry,
                )
                if t.name in existing:
                    conn.execute(
                        update(targets_table).where(targets_table.c.id == existing[t.name][0]).values(**values)
                    )
                else:
                    result = conn.execute(
                        insert(targets_table).values(name=t.name, created_at=utcnow(), **values)
                    )
                    existing[t.name] = (result.inserted_primary_key[0], "file")
            removed = [tid for name, (tid, src) in existing.items() if name not in wanted and src == "file"]
            if removed:
                conn.execute(
                    update(targets_table).where(targets_table.c.id.in_(removed)).values(enabled=False)
                )
        return {name: existing[name][0] for name in wanted}

    def list_ui_targets(self) -> list[tuple[Target, int]]:
        """Enabled targets added from the dashboard. Invalid rows are skipped with an error log."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(targets_table)
                .where(targets_table.c.source == "ui")
                .where(targets_table.c.enabled.is_(True))
                .order_by(targets_table.c.id)
            ).all()
        result: list[tuple[Target, int]] = []
        for i, row in enumerate(rows):
            raw = {
                "name": row.name,
                "url": row.url,
                "method": row.method,
                "interval_seconds": row.interval_seconds,
                "timeout_seconds": row.timeout_seconds,
                "expected_status": [int(c) for c in (row.expected_status or "").split(",") if c.strip().isdigit()],
                "keyword": row.keyword,
                "verify_ssl": row.verify_ssl,
                "check_ssl_expiry": row.check_ssl_expiry,
            }
            try:
                result.append((parse_target(raw, i), row.id))
            except ConfigError as exc:
                log.error("Skipping invalid dashboard target %r: %s", row.name, exc)
        return result

    # ---- checks --------------------------------------------------------------------------
    def insert_check(self, target_id: int, result: CheckResult) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                insert(checks_table).values(
                    target_id=target_id,
                    checked_at=result.checked_at,
                    is_up=result.is_up,
                    status_code=result.status_code,
                    response_ms=result.response_ms,
                    ttfb_ms=result.ttfb_ms,
                    ssl_days_left=result.ssl_days_left,
                    error=result.error,
                )
            )

    def purge_old_checks(self, retention_days: int) -> int:
        cutoff = utcnow() - timedelta(days=retention_days)
        with self.engine.begin() as conn:
            result = conn.execute(delete(checks_table).where(checks_table.c.checked_at < cutoff))
            return result.rowcount or 0

    # ---- incidents -----------------------------------------------------------------------
    def get_open_incident(self, target_id: int) -> OpenIncident | None:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(incidents_table.c.id, incidents_table.c.started_at)
                .where(incidents_table.c.target_id == target_id)
                .where(incidents_table.c.ended_at.is_(None))
                .order_by(incidents_table.c.started_at.desc())
                .limit(1)
            ).first()
        return OpenIncident(row.id, ensure_aware(row.started_at)) if row else None

    def open_incident(self, target_id: int, started_at: datetime, error: str | None) -> int:
        with self.engine.begin() as conn:
            result = conn.execute(
                insert(incidents_table).values(
                    target_id=target_id, started_at=started_at, error=error
                )
            )
            return int(result.inserted_primary_key[0])

    def close_incident(self, incident_id: int, ended_at: datetime) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                update(incidents_table)
                .where(incidents_table.c.id == incident_id)
                .values(ended_at=ended_at)
            )
