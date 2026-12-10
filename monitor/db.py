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
    select,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

from .checker import CheckResult
from .config import Target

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

    def dispose(self) -> None:
        self.engine.dispose()

    # ---- targets -------------------------------------------------------------------------
    def sync_targets(self, targets: Iterable[Target]) -> dict[str, int]:
        """Upsert the configured targets, disable any that were removed. Returns name -> id."""
        targets = list(targets)
        wanted = {t.name for t in targets}
        with self.engine.begin() as conn:
            existing = {
                row.name: row.id for row in conn.execute(select(targets_table.c.name, targets_table.c.id))
            }
            for t in targets:
                if t.name in existing:
                    conn.execute(
                        update(targets_table)
                        .where(targets_table.c.id == existing[t.name])
                        .values(url=t.url, interval_seconds=t.interval_seconds, enabled=True)
                    )
                else:
                    result = conn.execute(
                        insert(targets_table).values(
                            name=t.name,
                            url=t.url,
                            interval_seconds=t.interval_seconds,
                            enabled=True,
                            created_at=utcnow(),
                        )
                    )
                    existing[t.name] = result.inserted_primary_key[0]
            removed = [tid for name, tid in existing.items() if name not in wanted]
            if removed:
                conn.execute(
                    update(targets_table).where(targets_table.c.id.in_(removed)).values(enabled=False)
                )
        return {name: tid for name, tid in existing.items() if name in wanted}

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
