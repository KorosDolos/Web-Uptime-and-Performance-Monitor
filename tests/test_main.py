import os
from pathlib import Path

from monitor.alerts import TelegramNotifier
from monitor.config import Settings
from monitor.db import Database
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
    monitor.reload_if_changed()
    assert job_names(monitor) == {"target:A"}

    tf.write_text(
        "targets:\n  - {name: A, url: 'https://a.test', interval_seconds: 45}\n"
        "  - {name: B, url: 'https://b.test'}\n"
    )
    bump_mtime(tf)
    monitor.reload_if_changed()
    assert job_names(monitor) == {"target:A", "target:B"}
    assert monitor._targets["A"].interval_seconds == 45

    tf.write_text("targets:\n  - {name: B, url: 'https://b.test'}\n")
    bump_mtime(tf)
    monitor.reload_if_changed()
    assert job_names(monitor) == {"target:B"}
    monitor.scheduler.shutdown(wait=False)


def test_invalid_reload_keeps_previous_targets(tmp_path):
    monitor, tf = make_monitor(tmp_path)
    monitor.reload_if_changed()
    tf.write_text("targets: [this is: not valid\n")
    bump_mtime(tf)
    monitor.reload_if_changed()
    assert job_names(monitor) == {"target:A"}
    monitor.scheduler.shutdown(wait=False)
