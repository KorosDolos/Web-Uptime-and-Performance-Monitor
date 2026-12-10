"""HTTP check execution: status, TTFB, total time, keyword match, SSL expiry."""
from __future__ import annotations

import socket
import ssl
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlparse

import httpx

from . import __version__
from .config import Target

MAX_BODY_BYTES = 1_048_576  # read at most 1 MiB of the body
SSL_CACHE_SECONDS = 3600
USER_AGENT = f"web-uptime-monitor/{__version__}"


@dataclass(frozen=True)
class CheckResult:
    is_up: bool
    status_code: int | None
    response_ms: float | None
    ttfb_ms: float | None
    ssl_days_left: int | None
    error: str | None
    checked_at: datetime


_ssl_cache: dict[tuple[str, int], tuple[float, int | None]] = {}
_ssl_lock = threading.Lock()


def get_ssl_days_left(host: str, port: int = 443, timeout: float = 5.0) -> int | None:
    """Days until the server certificate expires (None if it cannot be determined). Cached 1 h."""
    key = (host, port)
    now = time.monotonic()
    with _ssl_lock:
        cached = _ssl_cache.get(key)
        if cached and now - cached[0] < SSL_CACHE_SECONDS:
            return cached[1]
    days: int | None = None
    try:
        context = ssl.create_default_context()
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with context.wrap_socket(sock, server_hostname=host) as tls:
                cert = tls.getpeercert()
        if cert and "notAfter" in cert:
            expires = ssl.cert_time_to_seconds(cert["notAfter"])
            days = int((expires - time.time()) // 86400)
    except (OSError, ssl.SSLError, ValueError):
        days = None
    with _ssl_lock:
        _ssl_cache[key] = (now, days)
    return days


def _short_error(exc: Exception) -> str:
    if isinstance(exc, httpx.ConnectTimeout):
        return "Connection timed out"
    if isinstance(exc, httpx.ReadTimeout):
        return "Read timed out"
    if isinstance(exc, httpx.TimeoutException):
        return f"Timed out ({type(exc).__name__})"
    if isinstance(exc, httpx.TooManyRedirects):
        return "Too many redirects"
    text = str(exc).strip() or type(exc).__name__
    return f"{type(exc).__name__}: {text}"[:300]


def check_target(target: Target, transport: httpx.BaseTransport | None = None) -> CheckResult:
    """Run one HTTP check. Never raises: failures are returned as is_up=False."""
    checked_at = datetime.now(UTC)
    headers = {"User-Agent": USER_AGENT, **target.headers}
    status_code: int | None = None
    ttfb_ms: float | None = None
    response_ms: float | None = None
    error: str | None = None
    is_up = False
    needs_body = bool(target.keyword)

    start = time.perf_counter()
    try:
        with httpx.Client(
            timeout=httpx.Timeout(target.timeout_seconds),
            follow_redirects=True,
            max_redirects=5,
            verify=target.verify_ssl,
            transport=transport,
        ) as client:
            with client.stream(target.method, target.url, headers=headers) as response:
                ttfb_ms = (time.perf_counter() - start) * 1000
                status_code = response.status_code
                body = bytearray()
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if needs_body:
                        body.extend(chunk)
                    if total >= MAX_BODY_BYTES:
                        break
                    if time.perf_counter() - start > target.timeout_seconds:
                        raise httpx.ReadTimeout("Total time limit exceeded")
        response_ms = (time.perf_counter() - start) * 1000

        if not target.status_ok(status_code):
            error = f"Unexpected status code {status_code}"
        elif needs_body and target.keyword not in body.decode("utf-8", errors="ignore"):
            error = f"Keyword {target.keyword!r} not found in response"
        else:
            is_up = True
    except httpx.HTTPError as exc:
        error = _short_error(exc)
        response_ms = (time.perf_counter() - start) * 1000
    except Exception as exc:  # noqa: BLE001 - a check must never crash the scheduler
        error = _short_error(exc)
        response_ms = (time.perf_counter() - start) * 1000

    ssl_days_left: int | None = None
    parsed = urlparse(target.url)
    if parsed.scheme == "https" and target.check_ssl_expiry and parsed.hostname and transport is None:
        ssl_days_left = get_ssl_days_left(parsed.hostname, parsed.port or 443)

    return CheckResult(
        is_up=is_up,
        status_code=status_code,
        response_ms=round(response_ms, 2) if response_ms is not None else None,
        ttfb_ms=round(ttfb_ms, 2) if ttfb_ms is not None else None,
        ssl_days_left=ssl_days_left,
        error=error,
        checked_at=checked_at,
    )
