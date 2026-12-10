"""Streamlit dashboard for the web uptime & performance monitor.

Self-contained on purpose (no imports from the `monitor` package) so it can be deployed on its own,
e.g. on Streamlit Community Cloud, with only DATABASE_URL set.
"""
from __future__ import annotations

import hmac
import inspect
import os
from datetime import UTC, datetime, timedelta

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
from sqlalchemy import bindparam, create_engine, text

st.set_page_config(page_title="Uptime Monitor", page_icon="📈", layout="wide")

RANGES = {
    "Last 1 hour": 3600,
    "Last 6 hours": 6 * 3600,
    "Last 24 hours": 24 * 3600,
    "Last 7 days": 7 * 86400,
    "Last 30 days": 30 * 86400,
}
MAX_POINTS = 400  # per target; longer ranges are aggregated into time buckets


# ---------------------------------------------------------------------------------------------
# configuration helpers
# ---------------------------------------------------------------------------------------------
def get_setting(name: str) -> str | None:
    value = os.getenv(name)
    if value:
        return value
    try:
        return str(st.secrets[name])
    except Exception:  # noqa: BLE001 - no secrets file / key missing
        return None


def normalize_database_url(url: str) -> str:
    url = url.strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg2://" + url[len("postgresql://"):]
    return url


def stretch(fn) -> dict:
    """Keyword for full-width rendering that works across Streamlit versions."""
    if "width" in inspect.signature(fn).parameters:
        return {"width": "stretch"}
    return {"use_container_width": True}


def require_password() -> None:
    password = get_setting("DASHBOARD_PASSWORD")
    if not password or st.session_state.get("authenticated"):
        return
    st.title("📈 Uptime Monitor")
    entered = st.text_input("Password", type="password")
    if entered:
        if hmac.compare_digest(entered.encode(), password.encode()):
            st.session_state["authenticated"] = True
            st.rerun()
        else:
            st.error("Wrong password")
    st.stop()


@st.cache_resource
def get_engine(url: str):
    return create_engine(url, pool_pre_ping=True, pool_size=3, max_overflow=2, pool_recycle=900)


def query(sql: str, params: dict | None = None, expanding: tuple[str, ...] = ()) -> pd.DataFrame:
    statement = text(sql)
    if expanding:
        statement = statement.bindparams(*[bindparam(name, expanding=True) for name in expanding])
    with get_engine(DB_URL).connect() as conn:
        return pd.read_sql(statement, conn, params=params or {})


# ---------------------------------------------------------------------------------------------
# data access (cached briefly so auto-refresh stays cheap)
# ---------------------------------------------------------------------------------------------
@st.cache_data(ttl=10, show_spinner=False)
def load_target_names() -> list[str]:
    return query("SELECT name FROM targets WHERE enabled ORDER BY name")["name"].tolist()


@st.cache_data(ttl=10, show_spinner=False)
def load_summary(names: tuple[str, ...], since: datetime) -> pd.DataFrame:
    return query(
        """
        SELECT t.name AS target, t.url,
               count(c.id) AS checks,
               100.0 * avg(CASE WHEN c.is_up THEN 1.0 ELSE 0.0 END) AS uptime_pct,
               avg(c.response_ms) FILTER (WHERE c.is_up) AS avg_ms,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY c.response_ms)
                   FILTER (WHERE c.is_up) AS p95_ms,
               max(c.response_ms) FILTER (WHERE c.is_up) AS max_ms
        FROM targets t
        LEFT JOIN checks c ON c.target_id = t.id AND c.checked_at >= :since
        WHERE t.enabled AND t.name IN :names
        GROUP BY t.id, t.name, t.url
        ORDER BY t.name
        """,
        {"since": since, "names": list(names)},
        expanding=("names",),
    )


@st.cache_data(ttl=10, show_spinner=False)
def load_latest(names: tuple[str, ...]) -> pd.DataFrame:
    return query(
        """
        SELECT DISTINCT ON (c.target_id)
               t.name AS target, t.interval_seconds, c.checked_at, c.is_up, c.status_code,
               c.response_ms, c.ttfb_ms, c.ssl_days_left, c.error
        FROM checks c JOIN targets t ON t.id = c.target_id
        WHERE t.enabled AND t.name IN :names
        ORDER BY c.target_id, c.checked_at DESC
        """,
        {"names": list(names)},
        expanding=("names",),
    )


@st.cache_data(ttl=10, show_spinner=False)
def load_series(names: tuple[str, ...], since: datetime, bucket_seconds: int) -> pd.DataFrame:
    return query(
        """
        SELECT t.name AS target,
               to_timestamp(floor(extract(epoch FROM c.checked_at) / :b) * :b) AS ts,
               avg(c.response_ms) FILTER (WHERE c.is_up) AS avg_ms,
               avg(c.ttfb_ms) FILTER (WHERE c.is_up) AS ttfb_ms,
               count(*) AS checks,
               sum(CASE WHEN c.is_up THEN 0 ELSE 1 END) AS failures
        FROM checks c JOIN targets t ON t.id = c.target_id
        WHERE c.checked_at >= :since AND t.name IN :names
        GROUP BY t.name, ts
        ORDER BY ts
        """,
        {"since": since, "names": list(names), "b": bucket_seconds},
        expanding=("names",),
    )


@st.cache_data(ttl=10, show_spinner=False)
def load_incidents(names: tuple[str, ...], since: datetime) -> pd.DataFrame:
    return query(
        """
        SELECT t.name AS target, i.started_at, i.ended_at, i.error,
               extract(epoch FROM (coalesce(i.ended_at, now()) - i.started_at)) AS duration_s
        FROM incidents i JOIN targets t ON t.id = i.target_id
        WHERE t.name IN :names AND (i.ended_at IS NULL OR i.ended_at >= :since)
        ORDER BY i.started_at DESC
        LIMIT 100
        """,
        {"since": since, "names": list(names)},
        expanding=("names",),
    )


# ---------------------------------------------------------------------------------------------
# formatting helpers
# ---------------------------------------------------------------------------------------------
def fmt_duration(seconds: float | None) -> str:
    if seconds is None or pd.isna(seconds):
        return "-"
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = [f"{v}{u}" for v, u in ((days, "d"), (hours, "h"), (minutes, "m")) if v]
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


def status_label(row: pd.Series, now: datetime) -> str:
    if pd.isna(row.get("checked_at")):
        return "⚪ No data"
    checked_at = pd.Timestamp(row["checked_at"]).to_pydatetime()
    if checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=UTC)
    stale_after = max(180, 3 * int(row["interval_seconds"]))
    if (now - checked_at).total_seconds() > stale_after:
        return "⚪ Stale"
    return "🟢 Up" if bool(row["is_up"]) else "🔴 Down"


def to_numeric(df: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    """SQL NULLs arrive as None (object dtype) when a column has no values; make them NaN floats."""
    for column in columns:
        if column in df.columns:
            df[column] = pd.to_numeric(df[column], errors="coerce")
    return df


def fmt_ts(values: pd.Series) -> pd.Series:
    return pd.to_datetime(values, utc=True).dt.strftime("%Y-%m-%d %H:%M:%S")


def bucket_for(range_seconds: int) -> int:
    return max(60, int(range_seconds / MAX_POINTS // 60 * 60))


# ---------------------------------------------------------------------------------------------
# page
# ---------------------------------------------------------------------------------------------
DB_URL_RAW = get_setting("DATABASE_URL")
if not DB_URL_RAW:
    st.error("DATABASE_URL is not configured. Set it as an environment variable or Streamlit secret.")
    st.stop()
DB_URL = normalize_database_url(DB_URL_RAW)

require_password()

st.title("📈 Uptime & Performance Monitor")

try:
    all_names = load_target_names()
except Exception as exc:  # noqa: BLE001
    st.error(f"Cannot read from the database ({type(exc).__name__}). Is the monitor running and DATABASE_URL correct?")
    st.stop()

if not all_names:
    st.info("No targets yet. Start the monitor service so it can register the targets from targets.yaml.")
    st.stop()

with st.sidebar:
    st.header("Filters")
    range_label = st.selectbox("Time range", list(RANGES), index=2)
    selected = st.multiselect("Targets", all_names, default=all_names)
    auto_refresh = st.toggle("Auto-refresh", value=True)
    refresh_seconds = st.slider("Refresh every (s)", 15, 300, 30, step=5, disabled=not auto_refresh)
    st.caption("Times are shown in UTC.")

if not selected:
    st.warning("Select at least one target in the sidebar.")
    st.stop()

range_seconds = RANGES[range_label]
names = tuple(selected)


@st.fragment(run_every=f"{refresh_seconds}s" if auto_refresh else None)
def dashboard() -> None:
    now = datetime.now(UTC)
    since = now - timedelta(seconds=range_seconds)

    summary = to_numeric(
        load_summary(names, since).copy(), ["checks", "uptime_pct", "avg_ms", "p95_ms", "max_ms"]
    )
    latest = to_numeric(
        load_latest(names).copy(), ["status_code", "response_ms", "ttfb_ms", "ssl_days_left", "interval_seconds"]
    )
    series = to_numeric(
        load_series(names, since, bucket_for(range_seconds)).copy(), ["avg_ms", "ttfb_ms", "checks", "failures"]
    )
    incidents = load_incidents(names, since)

    table = summary.merge(latest, on="target", how="left")
    table["status"] = table.apply(lambda r: status_label(r, now), axis=1)

    # ---- KPIs ----
    total_checks = int(summary["checks"].sum())
    weighted_uptime = (
        (summary["uptime_pct"].fillna(0) * summary["checks"]).sum() / total_checks if total_checks else None
    )
    ok_rows = summary.dropna(subset=["avg_ms"])
    weighted_avg = (
        (ok_rows["avg_ms"] * ok_rows["checks"]).sum() / ok_rows["checks"].sum() if len(ok_rows) else None
    )
    open_incidents = int(incidents["ended_at"].isna().sum()) if len(incidents) else 0
    up_now = int((table["status"] == "🟢 Up").sum())

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Targets up", f"{up_now} / {len(table)}")
    c2.metric("Uptime", f"{weighted_uptime:.3f} %" if weighted_uptime is not None else "-")
    c3.metric("Avg response", f"{weighted_avg:.0f} ms" if weighted_avg is not None else "-")
    c4.metric("Open incidents", open_incidents)

    # ---- status table ----
    st.subheader("Status")
    view = pd.DataFrame(
        {
            "Status": table["status"],
            "Target": table["target"],
            "URL": table["url"],
            "Uptime %": table["uptime_pct"].round(3),
            "Avg ms": table["avg_ms"].round(0),
            "p95 ms": table["p95_ms"].round(0),
            "Max ms": table["max_ms"].round(0),
            "HTTP": table["status_code"],
            "SSL days left": table["ssl_days_left"],
            "Last check (UTC)": fmt_ts(table["checked_at"]),
            "Last error": table["error"],
        }
    )
    st.dataframe(view, hide_index=True, **stretch(st.dataframe))

    # ---- charts ----
    st.subheader("Performance")
    if series.empty:
        st.info("No checks in this time range yet.")
    else:
        series["ts"] = pd.to_datetime(series["ts"], utc=True)
        tab_total, tab_ttfb = st.tabs(["Response time", "Time to first byte"])
        for tab, column, title in (
            (tab_total, "avg_ms", "Response time (ms)"),
            (tab_ttfb, "ttfb_ms", "Time to first byte (ms)"),
        ):
            with tab:
                fig = px.line(series, x="ts", y=column, color="target", labels={"ts": "", column: title})
                failed = series[series["failures"] > 0]
                if not failed.empty:
                    fig.add_trace(
                        go.Scatter(
                            x=failed["ts"],
                            y=failed[column].fillna(0),
                            mode="markers",
                            name="failed checks",
                            marker={"symbol": "x", "color": "red", "size": 9},
                            hovertext=failed["target"] + ": " + failed["failures"].astype(int).astype(str) + " failed",
                        )
                    )
                fig.update_layout(margin={"t": 10, "b": 10}, legend_title_text="", hovermode="x unified")
                st.plotly_chart(fig, **stretch(st.plotly_chart))

        left, right = st.columns(2)
        with left:
            st.caption("Uptime % per target")
            bar = px.bar(
                summary.fillna({"uptime_pct": 0}), x="uptime_pct", y="target", orientation="h",
                text=summary["uptime_pct"].map(lambda v: "-" if pd.isna(v) else f"{v:.2f}%"),
                labels={"uptime_pct": "Uptime %", "target": ""},
            )
            lowest = summary["uptime_pct"].min()
            bar.update_xaxes(range=[0 if pd.isna(lowest) else max(0, min(95, float(lowest) - 1)), 100])
            bar.update_layout(margin={"t": 10, "b": 10})
            st.plotly_chart(bar, **stretch(st.plotly_chart))
        with right:
            st.caption("Average vs p95 latency (ms)")
            lat = summary.melt(id_vars="target", value_vars=["avg_ms", "p95_ms"], var_name="metric", value_name="ms")
            lat["metric"] = lat["metric"].map({"avg_ms": "average", "p95_ms": "p95"})
            grouped = px.bar(
                lat, x="target", y="ms", color="metric", barmode="group", labels={"target": "", "ms": "ms"}
            )
            grouped.update_layout(margin={"t": 10, "b": 10}, legend_title_text="")
            st.plotly_chart(grouped, **stretch(st.plotly_chart))

    # ---- incidents ----
    st.subheader("Incidents")
    if incidents.empty:
        st.success("No incidents in this time range 🎉")
    else:
        inc = pd.DataFrame(
            {
                "Target": incidents["target"],
                "Started (UTC)": fmt_ts(incidents["started_at"]),
                "Resolved (UTC)": fmt_ts(incidents["ended_at"]).fillna("ongoing"),
                "Duration": incidents["duration_s"].map(fmt_duration),
                "Reason": incidents["error"],
            }
        )
        st.dataframe(inc, hide_index=True, **stretch(st.dataframe))

    st.caption(f"Updated {now:%Y-%m-%d %H:%M:%S} UTC")


dashboard()
