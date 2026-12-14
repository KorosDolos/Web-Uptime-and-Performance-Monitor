"""Prometheus metrics exposed on /metrics."""
from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

from .checker import CheckResult

UP = Gauge("uptime_target_up", "1 if the last check succeeded, 0 otherwise", ["target"])
RESPONSE = Gauge(
    "uptime_response_time_seconds", "Total response time of the last check", ["target"]
)
TTFB = Gauge("uptime_ttfb_seconds", "Time to first byte of the last check", ["target"])
STATUS = Gauge("uptime_http_status_code", "HTTP status code of the last check (0 = none)", ["target"])
SSL_DAYS = Gauge("uptime_ssl_days_remaining", "Days until the TLS certificate expires", ["target"])
LAST_CHECK = Gauge("uptime_last_check_timestamp_seconds", "Unix time of the last check", ["target"])
CHECKS = Counter("uptime_checks_total", "Number of checks performed", ["target", "result"])
DURATION = Histogram(
    "uptime_check_duration_seconds",
    "Distribution of total response times",
    ["target"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)


def record(name: str, result: CheckResult) -> None:
    UP.labels(name).set(1 if result.is_up else 0)
    STATUS.labels(name).set(result.status_code or 0)
    LAST_CHECK.labels(name).set(result.checked_at.timestamp())
    CHECKS.labels(name, "success" if result.is_up else "failure").inc()
    if result.response_ms is not None:
        RESPONSE.labels(name).set(result.response_ms / 1000)
        if result.is_up:
            DURATION.labels(name).observe(result.response_ms / 1000)
    if result.ttfb_ms is not None:
        TTFB.labels(name).set(result.ttfb_ms / 1000)
    if result.ssl_days_left is not None:
        SSL_DAYS.labels(name).set(result.ssl_days_left)


def forget(name: str) -> None:
    """Drop all series for a target that was removed from targets.yaml."""
    removals = [(m, (name,)) for m in (UP, RESPONSE, TTFB, STATUS, SSL_DAYS, LAST_CHECK, DURATION)]
    removals += [(CHECKS, (name, "success")), (CHECKS, (name, "failure"))]
    for metric, labels in removals:
        try:
            metric.remove(*labels)
        except KeyError:
            pass
