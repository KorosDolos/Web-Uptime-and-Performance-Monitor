"""Streamlit dashboard for the web uptime & performance monitor.

Self-contained on purpose (no imports from the `monitor` package) so it can be deployed on its own,
e.g. on Streamlit Community Cloud, with only DATABASE_URL set.
"""
from __future__ import annotations

import hmac
import inspect
import os
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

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
# manage targets (add / edit / pause / delete sites from the browser)
# ---------------------------------------------------------------------------------------------
MAX_UI_TARGETS = 100
TARGET_COLUMNS = (
    "name, url, interval_seconds, timeout_seconds, method, expected_status, keyword, "
    "verify_ssl, check_ssl_expiry, source, enabled"
)


def editing_allowed() -> bool:
    flag = (get_setting("ALLOW_TARGET_EDITING") or "").strip().lower() in ("1", "true", "yes", "on")
    return bool(get_setting("DASHBOARD_PASSWORD")) or flag


def validate_target(name, url, interval, timeout, expected_raw, keyword):
    """Returns (clean_values, None) or (None, error_message)."""
    name, url = (name or "").strip(), (url or "").strip()
    if not name:
        return None, "Please enter a name."
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None, "The URL must start with http:// or https://"
    if not 10 <= int(interval) <= 86400:
        return None, "Check interval must be between 10 and 86400 seconds."
    if not 1 <= float(timeout) <= 60:
        return None, "Timeout must be between 1 and 60 seconds."
    codes = [c.strip() for c in (expected_raw or "").split(",") if c.strip()]
    if not all(c.isdigit() and 100 <= int(c) <= 599 for c in codes):
        return None, "Accepted status codes must be numbers like 200, 204."
    return {
        "name": name, "url": url, "interval": int(interval), "timeout": float(timeout),
        "expected": ",".join(codes) or None, "keyword": (keyword or "").strip()[:200] or None,
    }, None


def write(sql: str, params: dict) -> None:
    with get_engine(DB_URL).begin() as conn:
        conn.execute(text(sql), params)
    st.cache_data.clear()


def flash_and_rerun(message: str) -> None:
    st.session_state["flash"] = message
    st.rerun()


def manage_targets() -> None:
    if message := st.session_state.pop("flash", None):
        st.success(message)
    try:
        table = query(f"SELECT {TARGET_COLUMNS} FROM targets ORDER BY name")
    except Exception:  # noqa: BLE001
        st.error("The database has not been upgraded yet. Restart the monitor service once "
                 "(`docker compose up -d --build`) and reload this page.")
        return

    if not table.empty:
        st.dataframe(
            pd.DataFrame({
                "Name": table["name"], "URL": table["url"], "Every (s)": table["interval_seconds"],
                "Added in": table["source"].map({"file": "targets.yaml", "ui": "dashboard"}),
                "State": table["enabled"].map({True: "Active", False: "Paused"}),
            }),
            hide_index=True, **stretch(st.dataframe),
        )
        st.caption("Sites from targets.yaml can only be changed in that file. Sites added here can be edited below.")
    else:
        st.info("No sites yet. Add your first one below.")

    if not editing_allowed():
        st.warning("Adding sites from the browser is turned off. Set DASHBOARD_PASSWORD (recommended) or "
                   "ALLOW_TARGET_EDITING=true for the dashboard to enable it.")
        return
    if not get_setting("DASHBOARD_PASSWORD"):
        st.caption("⚠️ No dashboard password is set: anyone who can open this page can add sites. "
                   "Set DASHBOARD_PASSWORD before exposing it on the internet.")

    mine = table[table["source"] == "ui"]["name"].tolist() if not table.empty else []
    choice = st.selectbox("Add or edit", ["➕ Add a new site", *mine])
    row = None if choice.startswith("➕") else table[table["name"] == choice].iloc[0]
    k = choice  # widget keys include the selection so the form resets when it changes

    with st.form(f"target-form-{k}", clear_on_submit=row is None):
        name = st.text_input("Name", value="" if row is None else row["name"], key=f"n-{k}",
                             disabled=row is not None, max_chars=100, placeholder="My website")
        url = st.text_input("URL", value="" if row is None else row["url"], key=f"u-{k}",
                            placeholder="https://example.com")
        c1, c2 = st.columns(2)
        interval = c1.number_input("Check every (seconds)", 10, 86400, key=f"i-{k}", step=10,
                                   value=60 if row is None else int(row["interval_seconds"]))
        timeout = c2.number_input("Timeout (seconds)", 1, 60, key=f"t-{k}",
                                  value=10 if row is None else int(row["timeout_seconds"]))
        keyword = st.text_input("Page must contain this text (optional)", key=f"k-{k}",
                                value="" if row is None or pd.isna(row["keyword"]) else row["keyword"])
        with st.expander("Advanced"):
            method = st.selectbox("Method", ["GET", "HEAD"], key=f"m-{k}",
                                  index=0 if row is None or row["method"] != "HEAD" else 1)
            expected = st.text_input("Accepted status codes (empty = any 2xx/3xx)", key=f"e-{k}",
                                     placeholder="200, 204",
                                     value="" if row is None or pd.isna(row["expected_status"])
                                     else row["expected_status"])
            verify = st.checkbox("Verify the TLS certificate", key=f"v-{k}",
                                 value=True if row is None else bool(row["verify_ssl"]))
            ssl_check = st.checkbox("Warn when the certificate is about to expire", key=f"s-{k}",
                                    value=True if row is None else bool(row["check_ssl_expiry"]))
        submitted = st.form_submit_button("Save changes" if row is not None else "Add site", type="primary")

    if submitted:
        final_name = row["name"] if row is not None else name
        data, error = validate_target(final_name, url, interval, timeout, expected, keyword)
        if error:
            st.error(error)
        else:
            data.update(method=method, verify=bool(verify), ssl=bool(ssl_check))
            try:
                if row is None:
                    if len(mine) >= MAX_UI_TARGETS:
                        st.error(f"Limit reached: at most {MAX_UI_TARGETS} sites can be added here.")
                        return
                    if data["name"] in table["name"].tolist():
                        st.error("A site with this name already exists. Choose another name.")
                        return
                    write(
                        "INSERT INTO targets (name, url, interval_seconds, enabled, created_at, source, method, "
                        "timeout_seconds, expected_status, keyword, verify_ssl, check_ssl_expiry) "
                        "VALUES (:name, :url, :interval, true, now(), 'ui', :method, :timeout, :expected, "
                        ":keyword, :verify, :ssl)", data)
                    flash_and_rerun(f"Added “{data['name']}”. Its first check runs within about 30 seconds.")
                else:
                    write(
                        "UPDATE targets SET url=:url, interval_seconds=:interval, method=:method, "
                        "timeout_seconds=:timeout, expected_status=:expected, keyword=:keyword, "
                        "verify_ssl=:verify, check_ssl_expiry=:ssl WHERE name=:name AND source='ui'", data)
                    flash_and_rerun(f"Saved “{data['name']}”. The monitor applies it within about 15 seconds.")
            except Exception as exc:  # noqa: BLE001
                if type(exc).__name__ in ("RerunException", "StopException"):
                    raise
                st.error(f"Could not save ({type(exc).__name__}).")

    if row is not None:
        st.divider()
        paused = not bool(row["enabled"])
        b1, b2 = st.columns(2)
        if b1.button("▶ Resume monitoring" if paused else "⏸ Pause monitoring", key=f"p-{k}"):
            write("UPDATE targets SET enabled=:flag WHERE name=:name AND source='ui'",
                  {"flag": paused, "name": row["name"]})
            flash_and_rerun(f"{'Resumed' if paused else 'Paused'} “{row['name']}”.")
        confirm = b2.checkbox("Also delete its history", key=f"c-{k}")
        if b2.button("🗑 Delete site", key=f"d-{k}", disabled=not confirm):
            write("DELETE FROM targets WHERE name=:name AND source='ui'", {"name": row["name"]})
            flash_and_rerun(f"Deleted “{row['name']}”.")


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

# keep the target filter in sync: new sites are selected automatically, deleted ones disappear
known = st.session_state.get("known_names")
selection = st.session_state.get("selected_targets", list(all_names))
if known is not None:
    selection = selection + [n for n in all_names if n not in known]
st.session_state["selected_targets"] = [n for n in selection if n in all_names]
st.session_state["known_names"] = list(all_names)

with st.sidebar:
    st.header("Filters")
    range_label = st.selectbox("Time range", list(RANGES), index=2)
    selected = st.multiselect("Targets", all_names, key="selected_targets")
    auto_refresh = st.toggle("Auto-refresh", value=True)
    refresh_seconds = st.slider("Refresh every (s)", 15, 300, 30, step=5, disabled=not auto_refresh)
    st.caption("Times are shown in UTC.")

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



tab_dashboard, tab_manage = st.tabs(["📊 Dashboard", "⚙️ Manage sites"])
with tab_dashboard:
    if not all_names:
        st.info("No sites yet. Open the “Manage sites” tab to add your first one.")
    elif not selected:
        st.warning("Select at least one target in the sidebar.")
    else:
        dashboard()
with tab_manage:
    manage_targets()
