import os
from pathlib import Path

from sqlalchemy import delete, insert, select, text, update

from monitor.alerts import TelegramNotifier
from monitor.config import Settings
from monitor.db import Database, targets_table, utcnow
from monitor.main import Monitor


def make_monitor(tmp_path: Path) -> tuple[Monitor, Path]:
    targets_file = tmp_path / "targets.yaml"
    targets_file.write_text("targets:\n  - {name: A, url: 'https://a.test', interval_seconds: 30}\n")
    settings = Settings(
        database_url="sqlite://", targets_file=targets_file, telegram_bot_token=None,
        telegram_chat_id=None, failure_threshold=2, ssl_warn_days=14, retention_days=30,
        metrics_port=0, max_workers=2, log_level="INFO",
    )
    db = Database("sqlite://")
    db.init_schema()
    monitor = Monitor(settings, db, TelegramNotifier(None, None))
    monitor.scheduler.start(paused=True)  # jobs are registered but never executed
    return monitor, targets_file


def job_names(monitor: Monitor) -> set[str]:
    return {j.id for j in monitor.scheduler.get_jobs() if j.id.startswith("target:")}


def bump_mtime(path: Path) -> None:
    st = path.stat()
    os.utime(path, (st.st_atime, st.st_mtime + 5))


def test_hot_reload_add_update_remove(tmp_path):
    monitor, tf = make_monitor(tmp_path)
    monitor.reload()
    assert job_names(monitor) == {"target:A"}

    tf.write_text(
        "targets:\n  - {name: A, url: 'https://a.test', interval_seconds: 45}\n"
        "  - {name: B, url: 'https://b.test'}\n"
    )
    bump_mtime(tf)
    monitor.reload()
    assert job_names(monitor) == {"target:A", "target:B"}
    assert monitor._targets["A"].interval_seconds == 45

    tf.write_text("targets:\n  - {name: B, url: 'https://b.test'}\n")
    bump_mtime(tf)
    monitor.reload()
    assert job_names(monitor) == {"target:B"}
    monitor.scheduler.shutdown(wait=False)


def test_invalid_reload_keeps_previous_targets(tmp_path):
    monitor, tf = make_monitor(tmp_path)
    monitor.reload()
    tf.write_text("targets: [this is: not valid\n")
    bump_mtime(tf)
    monitor.reload()
    assert job_names(monitor) == {"target:A"}
    monitor.scheduler.shutdown(wait=False)


def add_ui_target(db, name, url="https://ui.test", interval=30, enabled=True):
    with db.engine.begin() as conn:
        return conn.execute(
            insert(targets_table).values(
                name=name, url=url, interval_seconds=interval, enabled=enabled,
                created_at=utcnow(), source="ui", keyword="ok", expected_status="200,204",
            )
        ).inserted_primary_key[0]


def test_dashboard_targets_added_paused_and_deleted(tmp_path):
    monitor, _ = make_monitor(tmp_path)
    monitor.reload()
    tid = add_ui_target(monitor.db, "UI Site")
    monitor.reload()
    assert job_names(monitor) == {"target:A", "target:UI Site"}
    t = monitor._targets["UI Site"]
    assert t.keyword == "ok" and t.expected_status == (200, 204) and t.interval_seconds == 30

    with monitor.db.engine.begin() as conn:  # pause
        conn.execute(update(targets_table).where(targets_table.c.id == tid).values(enabled=False))
    monitor.reload()
    assert job_names(monitor) == {"target:A"}

    with monitor.db.engine.begin() as conn:  # resume
        conn.execute(update(targets_table).where(targets_table.c.id == tid).values(enabled=True))
    monitor.reload()
    assert "target:UI Site" in job_names(monitor)

    with monitor.db.engine.begin() as conn:  # delete + re-add under the same name => new id is used
        conn.execute(delete(targets_table).where(targets_table.c.id == tid))
    new_id = add_ui_target(monitor.db, "UI Site")
    monitor.reload()
    assert monitor._target_ids["UI Site"] == new_id
    monitor.scheduler.shutdown(wait=False)


def test_file_target_wins_over_dashboard_target_with_same_name(tmp_path):
    monitor, _ = make_monitor(tmp_path)
    add_ui_target(monitor.db, "A", url="https://other.test")
    monitor.reload()
    assert monitor._targets["A"].url == "https://a.test"
    monitor.scheduler.shutdown(wait=False)


def test_missing_targets_file_is_fine(tmp_path):
    monitor, tf = make_monitor(tmp_path)
    tf.unlink()
    monitor.reload()
    assert job_names(monitor) == set()
    add_ui_target(monitor.db, "Only UI")
    monitor.reload()
    assert job_names(monitor) == {"target:Only UI"}
    monitor.scheduler.shutdown(wait=False)


def test_file_removal_does_not_disable_dashboard_targets(tmp_path):
    monitor, tf = make_monitor(tmp_path)
    add_ui_target(monitor.db, "UI Site")
    monitor.reload()
    tf.write_text("targets: []\n")
    bump_mtime(tf)
    monitor.reload()
    assert job_names(monitor) == {"target:UI Site"}
    with monitor.db.engine.connect() as conn:
        rows = {r.name: r.enabled for r in conn.execute(select(targets_table))}
    assert rows == {"A": False, "UI Site": True}
    monitor.scheduler.shutdown(wait=False)


def test_old_schema_is_migrated(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'old.sqlite'}")
    with db.engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE targets (id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL UNIQUE, url TEXT NOT NULL,"
            " interval_seconds INTEGER NOT NULL, enabled BOOLEAN NOT NULL, created_at DATETIME NOT NULL)"
        ))
        conn.execute(text("INSERT INTO targets VALUES (1, 'Old', 'https://old.test', 60, 1, '2026-01-01 00:00:00')"))
    db.init_schema()
    db.init_schema()  # idempotent
    with db.engine.connect() as conn:
        row = conn.execute(select(targets_table)).one()
    assert (row.name, row.source, row.method, row.timeout_seconds, row.verify_ssl) == ("Old", "file", "GET", 10.0, True)


def test_forget_removes_all_metric_series():
    from datetime import UTC, datetime

    from prometheus_client import generate_latest

    from monitor import metrics
    from monitor.checker import CheckResult

    result = CheckResult(True, 200, 120.0, 80.0, 30, None, datetime.now(UTC))
    metrics.record("Gone Site", result)
    assert b'target="Gone Site"' in generate_latest()
    metrics.forget("Gone Site")
    assert b'target="Gone Site"' not in generate_latest()
