"""Check pipeline: run a check, store it, export metrics, manage incidents and alerts."""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import metrics
from .alerts import TelegramNotifier
from .checker import CheckResult, check_target
from .config import Target
from .db import Database, OpenIncident, utcnow

log = logging.getLogger(__name__)
SSL_ALERT_COOLDOWN = timedelta(hours=24)


@dataclass
class _State:
    failures: int = 0
    first_failure_at: datetime | None = None
    incident: OpenIncident | None = None
    last_ssl_alert: datetime | None = None


class MonitorService:
    def __init__(
        self,
        db: Database,
        notifier: TelegramNotifier,
        failure_threshold: int = 2,
        ssl_warn_days: int = 14,
    ) -> None:
        self.db = db
        self.notifier = notifier
        self.failure_threshold = failure_threshold
        self.ssl_warn_days = ssl_warn_days
        self._ids: dict[str, int] = {}
        self._state: dict[str, _State] = {}
        self._lock = threading.Lock()

    # ---- registration --------------------------------------------------------------------
    def register(self, name: str, target_id: int) -> None:
        state = _State()
        try:
            state.incident = self.db.get_open_incident(target_id)
        except Exception:  # noqa: BLE001
            log.exception("Could not restore open incident for %s", name)
        if state.incident:
            state.failures = self.failure_threshold
            state.first_failure_at = state.incident.started_at
        with self._lock:
            self._ids[name] = target_id
            self._state[name] = state

    def unregister(self, name: str) -> None:
        with self._lock:
            self._ids.pop(name, None)
            self._state.pop(name, None)

    # ---- execution -----------------------------------------------------------------------
    def run_check(self, target: Target) -> None:
        """Scheduler entry point. Must never raise."""
        try:
            result = check_target(target)
            self.process(target, result)
        except Exception:  # noqa: BLE001
            log.exception("Unhandled error while checking %s", target.name)

    def process(self, target: Target, result: CheckResult) -> None:
        with self._lock:
            target_id = self._ids.get(target.name)
            state = self._state.get(target.name)
        if target_id is None or state is None:
            return  # target was removed while the check was running

        try:
            self.db.insert_check(target_id, result)
        except Exception:  # noqa: BLE001 - keep alerting even if the DB is briefly unavailable
            log.exception("Could not store check for %s", target.name)

        metrics.record(target.name, result)
        level = logging.INFO if result.is_up else logging.WARNING
        log.log(
            level, "%s %s status=%s time=%sms%s",
            "UP  " if result.is_up else "DOWN", target.name, result.status_code,
            result.response_ms, f" error={result.error}" if result.error else "",
        )

        if result.is_up:
            self._handle_up(target, target_id, state, result)
        else:
            self._handle_down(target, target_id, state, result)
        self._handle_ssl(target, state, result)

    # ---- state machine -------------------------------------------------------------------
    def _handle_down(
        self, target: Target, target_id: int, state: _State, result: CheckResult
    ) -> None:
        if state.failures == 0:
            state.first_failure_at = result.checked_at
        state.failures += 1
        if state.failures >= self.failure_threshold and state.incident is None:
            started = state.first_failure_at or result.checked_at
            try:
                incident_id = self.db.open_incident(target_id, started, result.error)
                state.incident = OpenIncident(incident_id, started)
            except Exception:  # noqa: BLE001
                log.exception("Could not open incident for %s", target.name)
                state.incident = OpenIncident(-1, started)  # still alert exactly once
            self.notifier.notify_down(target.name, target.url, result.error, state.failures)

    def _handle_up(
        self, target: Target, target_id: int, state: _State, result: CheckResult
    ) -> None:
        incident = state.incident
        state.failures = 0
        state.first_failure_at = None
        state.incident = None
        if incident is None:
            return
        if incident.id >= 0:
            try:
                self.db.close_incident(incident.id, result.checked_at)
            except Exception:  # noqa: BLE001
                log.exception("Could not close incident for %s", target.name)
        downtime = (result.checked_at - incident.started_at).total_seconds()
        self.notifier.notify_recovered(target.name, target.url, downtime)

    def _handle_ssl(self, target: Target, state: _State, result: CheckResult) -> None:
        days = result.ssl_days_left
        if days is None or days > self.ssl_warn_days:
            return
        now = utcnow()
        if state.last_ssl_alert and now - state.last_ssl_alert < SSL_ALERT_COOLDOWN:
            return
        state.last_ssl_alert = now
        self.notifier.notify_ssl(target.name, target.url, days)
