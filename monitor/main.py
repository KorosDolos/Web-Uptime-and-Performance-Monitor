"""Entry point: schedules one job per target, exports Prometheus metrics."""
from __future__ import annotations

import argparse
import logging
import random
import signal
import sys
import threading
import time
from datetime import timedelta

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from prometheus_client import start_http_server
from sqlalchemy import text

from . import __version__, metrics
from .alerts import TelegramNotifier
from .config import ConfigError, Settings, Target, load_targets
from .db import Database, utcnow
from .service import MonitorService

log = logging.getLogger("monitor")
RELOAD_INTERVAL_SECONDS = 60


class Monitor:
    def __init__(self, settings: Settings, db: Database, notifier: TelegramNotifier) -> None:
        self.settings = settings
        self.db = db
        self.service = MonitorService(
            db, notifier, settings.failure_threshold, settings.ssl_warn_days
        )
        self.scheduler = BackgroundScheduler(
            executors={"default": ThreadPoolExecutor(settings.max_workers)},
            job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 30},
            timezone="UTC",
        )
        self._targets: dict[str, Target] = {}
        self._targets_mtime: float | None = None

    # ---- target management ---------------------------------------------------------------
    def apply_targets(self, targets: list[Target]) -> None:
        ids = self.db.sync_targets(targets)
        wanted = {t.name: t for t in targets}

        for name in [n for n in self._targets if n not in wanted]:
            log.info("Target removed: %s", name)
            self._remove_job(name)
            self.service.unregister(name)
            metrics.forget(name)
            del self._targets[name]

        for name, target in wanted.items():
            if self._targets.get(name) == target:
                continue
            is_new = name not in self._targets
            if is_new:
                self.service.register(name, ids[name])
            self.scheduler.add_job(
                self.service.run_check,
                "interval",
                seconds=target.interval_seconds,
                args=[target],
                id=f"target:{name}",
                name=name,
                replace_existing=True,
                next_run_time=utcnow() + timedelta(seconds=random.uniform(0, min(target.interval_seconds, 10))),
            )
            self._targets[name] = target
            log.info("%s target: %s (%s every %ss)", "Added" if is_new else "Updated",
                     name, target.url, target.interval_seconds)

    def _remove_job(self, name: str) -> None:
        try:
            self.scheduler.remove_job(f"target:{name}")
        except Exception:  # noqa: BLE001 - job may already be gone
            pass

    def reload_if_changed(self) -> None:
        path = self.settings.targets_file
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return
        if mtime == self._targets_mtime:
            return
        try:
            targets = load_targets(path)
        except ConfigError as exc:
            log.error("Ignoring invalid %s (keeping previous targets): %s", path, exc)
            self._targets_mtime = mtime
            return
        log.info("Reloading %s", path)
        self._targets_mtime = mtime
        self.apply_targets(targets)

    def purge(self) -> None:
        try:
            deleted = self.db.purge_old_checks(self.settings.retention_days)
            log.info("Retention: deleted %d checks older than %d days",
                     deleted, self.settings.retention_days)
        except Exception:  # noqa: BLE001
            log.exception("Retention cleanup failed")

    def start(self) -> None:
        self.reload_if_changed()
        if not self._targets:
            raise ConfigError(f"No valid targets loaded from {self.settings.targets_file}")
        self.scheduler.add_job(self.reload_if_changed, "interval",
                               seconds=RELOAD_INTERVAL_SECONDS, id="reload", name="reload")
        self.scheduler.add_job(self.purge, "cron", hour=3, minute=30, id="purge", name="purge")
        self.scheduler.add_job(self.purge, "date",
                               run_date=utcnow() + timedelta(seconds=30), id="purge-boot", name="purge")
        self.scheduler.start()

    def stop(self) -> None:
        self.scheduler.shutdown(wait=True)


def wait_for_database(db: Database, timeout: int = 90) -> None:
    deadline = time.monotonic() + timeout
    attempt = 0
    while True:
        attempt += 1
        try:
            with db.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return
        except Exception as exc:  # noqa: BLE001
            if time.monotonic() > deadline:
                raise
            log.warning("Database not ready (attempt %d): %s", attempt, type(exc).__name__)
            time.sleep(min(2 * attempt, 10))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="monitor", description="Web uptime & performance monitor")
    parser.add_argument("--check-config", action="store_true", help="validate targets.yaml and exit")
    parser.add_argument("--test-telegram", action="store_true", help="send a test message and exit")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)

    try:
        settings = Settings.from_env() if not args.check_config else None
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO) if settings else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)

    if args.check_config:
        import os
        from pathlib import Path
        try:
            targets = load_targets(Path(os.getenv("TARGETS_FILE", "config/targets.yaml")))
        except ConfigError as exc:
            print(f"INVALID: {exc}", file=sys.stderr)
            return 2
        print(f"OK: {len(targets)} targets")
        return 0

    assert settings is not None
    notifier = TelegramNotifier(settings.telegram_bot_token, settings.telegram_chat_id)

    if args.test_telegram:
        if not notifier.enabled:
            print("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first.", file=sys.stderr)
            return 2
        ok = notifier.send("✅ <b>Web uptime monitor</b>: test message")
        print("Sent." if ok else "FAILED: check the token / chat id and that you pressed Start in the bot chat.")
        return 0 if ok else 1

    db = Database(settings.database_url)
    try:
        wait_for_database(db)
    except Exception as exc:  # noqa: BLE001
        log.error("Cannot connect to the database: %s", type(exc).__name__)
        return 1
    db.init_schema()

    monitor = Monitor(settings, db, notifier)
    try:
        monitor.start()
    except ConfigError as exc:
        log.error("%s", exc)
        return 2

    start_http_server(settings.metrics_port)
    log.info("Monitor v%s running: %d targets, metrics on :%d, Telegram %s",
             __version__, len(monitor._targets), settings.metrics_port,
             "enabled" if notifier.enabled else "disabled")

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    stop.wait()

    log.info("Shutting down...")
    monitor.stop()
    db.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(main())
