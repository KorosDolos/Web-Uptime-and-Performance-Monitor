from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from monitor.checker import CheckResult
from monitor.config import Target
from monitor.db import Database, checks_table, incidents_table
from monitor.service import MonitorService

T0 = datetime(2026, 1, 1, tzinfo=UTC)


class FakeNotifier:
    def __init__(self):
        self.events = []

    def notify_down(self, name, url, error, failures):
        self.events.append(("down", name, failures))

    def notify_recovered(self, name, url, downtime):
        self.events.append(("recovered", name, int(downtime)))

    def notify_ssl(self, name, url, days):
        self.events.append(("ssl", name, days))


def result(up, minute=0, ssl=None):
    return CheckResult(
        is_up=up, status_code=200 if up else 500, response_ms=120.0 if up else 30.0, ttfb_ms=80.0,
        ssl_days_left=ssl, error=None if up else "Unexpected status code 500",
        checked_at=T0 + timedelta(minutes=minute),
    )


@pytest.fixture()
def env():
    db = Database("sqlite://")
    db.init_schema()
    target = Target(name="site", url="https://site.test")
    ids = db.sync_file_targets([target])
    notifier = FakeNotifier()
    svc = MonitorService(db, notifier, failure_threshold=2, ssl_warn_days=14)
    svc.register("site", ids["site"])
    return db, target, notifier, svc, ids["site"]


def count(db, table):
    with db.engine.connect() as c:
        return c.execute(select(func.count()).select_from(table)).scalar_one()


def test_alert_only_after_threshold_then_recovery(env):
    db, target, notifier, svc, tid = env
    svc.process(target, result(True, 0))
    svc.process(target, result(False, 1))
    assert notifier.events == []  # one failure is not an outage yet
    svc.process(target, result(False, 2))
    assert notifier.events == [("down", "site", 2)]
    svc.process(target, result(False, 3))
    assert len(notifier.events) == 1  # no alert spam while still down
    assert db.get_open_incident(tid) is not None

    svc.process(target, result(True, 5))
    # incident started at the first failure (minute 1), recovered at minute 5 -> 4 min downtime
    assert notifier.events[-1] == ("recovered", "site", 240)
    assert db.get_open_incident(tid) is None
    assert count(db, checks_table) == 5
    assert count(db, incidents_table) == 1


def test_single_blip_never_alerts(env):
    _, target, notifier, svc, _ = env
    for minute, up in enumerate([True, False, True, False, True]):
        svc.process(target, result(up, minute))
    assert notifier.events == []


def test_open_incident_survives_restart(env):
    db, target, notifier, svc, tid = env
    svc.process(target, result(False, 0))
    svc.process(target, result(False, 1))
    assert len(notifier.events) == 1

    notifier2 = FakeNotifier()
    svc2 = MonitorService(db, notifier2, failure_threshold=2)
    svc2.register("site", tid)
    svc2.process(target, result(False, 2))
    assert notifier2.events == []  # already alerted before the restart
    svc2.process(target, result(True, 3))
    assert notifier2.events and notifier2.events[0][0] == "recovered"


def test_ssl_warning_and_cooldown(env):
    _, target, notifier, svc, _ = env
    svc.process(target, result(True, 0, ssl=30))
    assert notifier.events == []
    svc.process(target, result(True, 1, ssl=10))
    svc.process(target, result(True, 2, ssl=10))
    assert notifier.events == [("ssl", "site", 10)]


def test_sync_file_targets_disables_removed():
    db = Database("sqlite://")
    db.init_schema()
    a, b = Target(name="a", url="https://a.test"), Target(name="b", url="https://b.test")
    db.sync_file_targets([a, b])
    ids = db.sync_file_targets([a])
    assert set(ids) == {"a"}
    with db.engine.connect() as c:
        from monitor.db import targets_table

        rows = {r.name: r.enabled for r in c.execute(select(targets_table))}
    assert rows == {"a": True, "b": False}


def test_purge_old_checks(env):
    db, _, _, _, tid = env
    old = CheckResult(True, 200, 10.0, 5.0, None, None, datetime.now(UTC) - timedelta(days=60))
    db.insert_check(tid, old)
    fresh = CheckResult(True, 200, 10.0, 5.0, None, None, datetime.now(UTC))
    db.insert_check(tid, fresh)
    assert db.purge_old_checks(30) == 1
    assert count(db, checks_table) == 1
