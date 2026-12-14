# Web Uptime & Performance Monitor

[![CI](https://github.com/YOUR_USERNAME/web-uptime-monitor/actions/workflows/ci.yml/badge.svg)](https://github.com/YOUR_USERNAME/web-uptime-monitor/actions/workflows/ci.yml)

Monitor any number of websites and APIs: availability, response time, time-to-first-byte, keyword checks and
TLS-certificate expiry. Get **Telegram alerts** when something goes down or recovers, explore history in a
**Streamlit** dashboard, and graph everything in **Grafana** via **Prometheus** metrics.

## Features

- HTTP/HTTPS checks with per-target interval, timeout, method, headers and accepted status codes
- Measures **time to first byte** and **total response time** (fresh connection every check, so DNS + TLS are included)
- **Keyword check**: a `200` that serves an error page still counts as down
- **TLS certificate expiry** tracking and warning
- **Incidents**: an outage is declared only after N consecutive failures (default 2), so one blip never pages you.
  One alert when it goes down, one when it recovers (with the downtime), no spam in between
- **Add sites from the browser**: the dashboard's *Manage sites* tab adds, edits, pauses and deletes monitored URLs; the
  monitor starts checking them within ~15 seconds. `config/targets.yaml` still works and hot-reloads too
- Streamlit dashboard (status table, uptime %, avg/p95 latency, charts, incident history, optional password)
- Prometheus metrics endpoint plus a pre-built, auto-provisioned Grafana dashboard
- Automatic data retention (default 30 days), graceful shutdown, DB reconnects, CI workflow

## Architecture

```
 config/targets.yaml
         |
         v
 +----------------+  HTTPX checks   +-----------------+
 |  monitor       | --------------> | your websites   |
 |  APScheduler   |                 +-----------------+
 |  (1 job/target)|---> Telegram Bot API   (DOWN / RECOVERED / SSL alerts)
 |                |---> PostgreSQL  <--------- Streamlit dashboard (Plotly)
 |  :8000/metrics |                  ^
 +-------+--------+                  +-------- Grafana (incidents table)
         |
         v
   Prometheus ---------------------> Grafana (time series)
```

| Component        | Technology                          |
| ---------------- | ----------------------------------- |
| Programming      | Python 3.11+                        |
| HTTP monitoring  | HTTPX                               |
| Scheduling       | APScheduler                         |
| Database         | PostgreSQL (SQLAlchemy)             |
| Dashboard        | Streamlit                           |
| Charts           | Plotly                              |
| Metrics          | Prometheus (`prometheus-client`)    |
| Visualization    | Grafana (provisioned dashboard)     |
| Notifications    | Telegram Bot                        |

---

## 1. Quick start (Docker Compose, everything included)

Requirements: Docker with the Compose plugin.

```bash
git clone https://github.com/YOUR_USERNAME/web-uptime-monitor.git
cd web-uptime-monitor

cp .env.example .env
# Edit .env: set POSTGRES_PASSWORD (letters/digits only), GRAFANA_ADMIN_PASSWORD, and optionally Telegram.
# Handy password generator:  openssl rand -hex 16

# Edit the sites you want to monitor
nano config/targets.yaml

docker compose up -d --build
```

| Service              | URL                      | Notes                                         |
| -------------------- | ------------------------ | --------------------------------------------- |
| Streamlit dashboard  | http://localhost:8501    | optional password via `DASHBOARD_PASSWORD`    |
| Grafana              | http://localhost:3000    | user `admin`, password = `GRAFANA_ADMIN_PASSWORD`; dashboard: *Uptime > Uptime & Performance* |
| Prometheus           | http://localhost:9090    | bound to localhost only                       |
| Raw metrics          | internal `monitor:8000`  | scraped by Prometheus                         |

Useful commands:

```bash
docker compose logs -f monitor          # watch checks and alerts live
docker compose ps                       # health status
docker compose restart monitor          # only needed after changing .env (targets.yaml hot-reloads)
docker compose down                     # stop (data is kept in Docker volumes)
docker compose down -v                  # stop AND delete all data
```

### Configure what to monitor

**Option 1: from the dashboard (no files).** Open http://localhost:8501, go to **Manage sites**, fill in the name and
URL (optionally interval, required text, accepted status codes) and click **Add site**. The monitor picks it up within
about 15 seconds and the site appears in the Dashboard tab after its first check. Select a site you added to edit it,
pause or resume it, or delete it (the *Also delete its history* box must be ticked). Sites defined in `targets.yaml`
are listed too but can only be changed in that file; if the same name exists in both places, the file wins.
Custom request headers (for tokens) are not available in the browser form, on purpose, so no secrets are stored
in the database; use `targets.yaml` for those.

> **Security:** anyone who can open the dashboard can make your monitor request URLs. That is fine on your own
> laptop. If the dashboard is reachable from the internet, set `DASHBOARD_PASSWORD` (editing is then enabled for
> people who know it) or set `ALLOW_TARGET_EDITING=false`.

**Option 2: edit `config/targets.yaml`:**

```yaml
targets:
  - name: My Website
    url: https://example.com
    interval_seconds: 60          # minimum 10
    timeout_seconds: 10
    keyword: "Example Domain"     # must appear in the page body
  - name: My API health
    url: https://api.example.com/health
    expected_status: [200, 204]   # default: any 2xx/3xx
    headers: {Authorization: "Bearer YOUR_TOKEN"}
  - name: Staging (self-signed cert)
    url: https://staging.example.com
    verify_ssl: false
```

All options: `method`, `interval_seconds`, `timeout_seconds`, `expected_status`, `keyword`, `verify_ssl`,
`check_ssl_expiry`, `headers`. Validate a file without starting anything:
`python -m monitor.main --check-config`.

> Keep secrets (API tokens in `headers`) out of a public repository. Use a private repo, or keep a local-only
> `config/targets.yaml` and add it to `.gitignore`.

### Set up Telegram alerts

1. In Telegram, talk to **@BotFather**, send `/newbot`, and copy the **token**.
2. Open your new bot and press **Start** (send it any message). For group alerts, add the bot to the group instead.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and copy `"chat":{"id": ...}`
   (group ids are negative).
4. Put both values in `.env` (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`), then:

```bash
docker compose up -d                                              # apply .env
docker compose run --rm monitor python -m monitor.main --test-telegram
```

You should receive a test message. Without Telegram configured, alerts are written to the log only.

---

## 2. Run without Docker (local development)

```bash
python -m venv .venv
source .venv/bin/activate            # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt

# You need a PostgreSQL database, e.g. a local install or a free hosted one (see section 3)
export DATABASE_URL="postgresql://uptime:password@localhost:5432/uptime"   # PowerShell: $env:DATABASE_URL="..."

python -m monitor.main                         # terminal 1: the monitor (metrics on :8000)
streamlit run dashboard/app.py                 # terminal 2: the dashboard on :8501
```

Tables are created (and older ones upgraded) automatically on first start. Run the tests and linter with `python -m pytest` and `ruff check .`.

---

## 3. Free hosting options

A monitor is a process that must run **24/7**, which rules out many free tiers. Facts below were checked in
December 2026; free tiers change often, so re-check before relying on them.

| Platform (free tier)            | Runs the monitor 24/7?                                    | Verdict                                       |
| ------------------------------- | --------------------------------------------------------- | --------------------------------------------- |
| **Oracle Cloud Always Free VM** | Yes, a real always-on VM                                  | **Best option: runs the whole stack**         |
| **Your own always-on machine** (Raspberry Pi, old laptop, home server) | Yes                              | Free and simple; same Docker Compose command  |
| **Streamlit Community Cloud**   | No: apps sleep after 12 h without visitors                | Good for the **dashboard only**               |
| **Neon / Supabase** (Postgres)  | Database only (see limits below)                          | Optional hosted database                      |
| Render free web service         | **No**: spins down after 15 min without inbound traffic   | Unsuitable for the monitor                    |
| Render free Postgres            | Expires 30 days after creation                            | Unsuitable as the database                    |
| Koyeb free instance             | **No**: scales to zero after 1 h without traffic          | Unsuitable for the monitor                    |

### Option A (recommended): Oracle Cloud Always Free VM, full stack with Docker Compose

Oracle's Always Free Arm allowance was reduced in 2026 to **2 OCPU / 12 GB RAM** in total (older accounts had
4 / 24), which is still plenty for this stack. Sign-up typically asks for a payment card for identity verification, and Arm capacity is
sometimes "out of capacity" in a region; retry later or try another availability domain. An Always Free AMD
`VM.Standard.E2.1.Micro` (1 GB) is too small for Grafana + Prometheus; there, run only
`docker compose up -d --build db monitor dashboard`.

1. Create an Oracle Cloud account, then **Compute > Instances > Create instance**: image *Ubuntu 24.04*, shape
   *VM.Standard.A1.Flex* (2 OCPU, 12 GB), add your SSH public key.
2. In the instance's subnet **Security List**, add ingress rules for the ports you want public:
   TCP `8501` (dashboard) and `3000` (Grafana). Do **not** open 5432 or 9090.
3. SSH in and install Docker:

   ```bash
   ssh ubuntu@<PUBLIC_IP>
   curl -fsSL https://get.docker.com | sudo sh
   sudo usermod -aG docker $USER && newgrp docker
   ```

4. Oracle's Ubuntu images also have a host firewall; open the same ports there (run
   `sudo iptables -L INPUT --line-numbers` first and insert above the `REJECT` rule; the number may differ from 6):

   ```bash
   sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 8501 -j ACCEPT
   sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 3000 -j ACCEPT
   sudo netfilter-persistent save
   ```

5. Deploy (Section 1):

   ```bash
   git clone https://github.com/YOUR_USERNAME/web-uptime-monitor.git && cd web-uptime-monitor
   cp .env.example .env && nano .env          # passwords + Telegram
   nano config/targets.yaml
   docker compose up -d --build
   ```

6. Open `http://<PUBLIC_IP>:8501` and `http://<PUBLIC_IP>:3000`.

**Security:** plain HTTP is fine for a quick start, but always set `DASHBOARD_PASSWORD` (it also controls who can add
sites) and a strong
`GRAFANA_ADMIN_PASSWORD`. Better: don't open 8501/3000 at all; change the compose port mappings to
`127.0.0.1:8501:8501` / `127.0.0.1:3000:3000` and reach them through an SSH tunnel
(`ssh -L 8501:localhost:8501 -L 3000:localhost:3000 ubuntu@<PUBLIC_IP>`), or put Caddy in front for automatic
HTTPS if you own a domain.

### Option B: Raspberry Pi / spare PC at home

Identical to Option A (all images in the compose file are multi-architecture, including `arm64`). Install Docker,
clone, `docker compose up -d --build`. Remember that if your internet or power goes out, so does your monitoring.

### Option C: monitor on a VM + dashboard on Streamlit Community Cloud (free, public URL with HTTPS)

Use this when you want the dashboard reachable at a nice `https://....streamlit.app` URL while the monitor runs
on a VM (Option A/B) or any always-on machine. The database must be reachable from the internet. Either:

- expose the VM's Postgres (not recommended without TLS and a firewall allow-list), or
- use a **hosted free Postgres** for the whole system (Neon or Supabase) and point both the monitor and the
  dashboard at it. Create the database, copy its connection string into `.env` as `DATABASE_URL=...`, and start
  only the monitor with the external-database compose file:

  ```bash
  docker compose -f docker-compose.external-db.yml up -d --build
  ```

**Free Postgres limits to know about (checked Dec 2026):**

- **Neon Free**: 1 GB storage per project and **100 compute-hours per month**; compute scales to zero after 5
  minutes idle and this cannot be disabled. A monitor writes every few seconds, so the database never sleeps and
  a compute at the smallest 0.25 CU size burns about 730 h x 0.25 = ~180 compute-hours a month, **more than the 100 included**, so
  expect compute to run out roughly 16 days into the month. Fine for a demo, not for continuous monitoring.
- **Supabase Free**: 500 MB per project, small shared compute, projects can be paused for inactivity. A
  constantly-written database is not idle, but check their current terms.
- Storage estimate: about 250 bytes per check, i.e. `targets x (86400 / interval_seconds) x 250 B` per day
  (10 targets every 60 s is ~36 MB/day). Lower `RETENTION_DAYS` to stay under a free quota.

#### Deploy the dashboard on Streamlit Community Cloud

1. Push this repository to GitHub (Section 5).
2. Go to https://share.streamlit.io, sign in with GitHub, click **Create app**.
3. Repository: `YOUR_USERNAME/web-uptime-monitor`, branch `main`, **Main file path: `dashboard/app.py`**.
4. **Advanced settings > Secrets**, paste:

   ```toml
   DATABASE_URL = "postgresql://USER:PASS@HOST:5432/DB?sslmode=require"
   DASHBOARD_PASSWORD = "choose-a-password"
   ```

   With a password set, the *Manage sites* tab is enabled; sites added there are stored in the shared database and
   picked up by the monitor wherever it runs.

5. Deploy. The app sleeps after 12 hours without visitors and wakes with one click; that only affects the
   dashboard, never the monitor.

---

## 4. Prometheus metrics

Exposed by the monitor on `:8000/metrics` (label `target` = target name):

| Metric                                  | Type      | Meaning                                  |
| --------------------------------------- | --------- | ---------------------------------------- |
| `uptime_target_up`                      | gauge     | 1 if the last check passed, else 0       |
| `uptime_response_time_seconds`          | gauge     | Total time of the last check             |
| `uptime_ttfb_seconds`                   | gauge     | Time to first byte of the last check     |
| `uptime_http_status_code`               | gauge     | Last HTTP status (0 = no response)       |
| `uptime_ssl_days_remaining`             | gauge     | Days until the TLS certificate expires   |
| `uptime_last_check_timestamp_seconds`   | gauge     | Unix time of the last check              |
| `uptime_checks_total{result}`           | counter   | Checks performed (`success`/`failure`)   |
| `uptime_check_duration_seconds`         | histogram | Response-time distribution (successes)   |

Example alert rule if you also want Prometheus-side alerting: `uptime_target_up == 0` for `2m`.

---

## 5. Upload to GitHub

Create an empty repository on https://github.com/new (name it `web-uptime-monitor`, **do not** add a README,
license or .gitignore), then from the project folder:

```bash
git init -b main
git add .
git commit -m "Initial commit: web uptime & performance monitor"
git remote add origin https://github.com/YOUR_USERNAME/web-uptime-monitor.git
git push -u origin main
```

Or with the GitHub CLI (creates the repo and pushes in one step):

```bash
git init -b main && git add . && git commit -m "Initial commit"
gh repo create web-uptime-monitor --public --source=. --remote=origin --push
```

`.env` and `.streamlit/secrets.toml` are in `.gitignore`; check `git status` to make sure no secrets are staged.
After the first push, the **CI** workflow (lint, tests, config validation, Docker build) runs automatically
on the *Actions* tab. Then replace `YOUR_USERNAME` in this README (the CI badge and clone URLs).

---

## 6. Configuration reference

| Variable                | Default                | Description                                                   |
| ----------------------- | ---------------------- | ------------------------------------------------------------- |
| `DATABASE_URL`          | (required)             | `postgresql://user:pass@host:5432/db` (`postgres://` also accepted) |
| `TARGETS_FILE`          | `config/targets.yaml`  | Path of the targets file                                      |
| `TELEGRAM_BOT_TOKEN`    | empty                  | Bot token from @BotFather                                     |
| `TELEGRAM_CHAT_ID`      | empty                  | Chat/user/group id that receives alerts                       |
| `FAILURE_THRESHOLD`     | `2`                    | Consecutive failures before an outage is declared             |
| `SSL_WARN_DAYS`         | `14`                   | Warn when a certificate expires within this many days (max 1 alert per 24 h per target) |
| `RETENTION_DAYS`        | `30`                   | Raw checks older than this are deleted daily                  |
| `METRICS_PORT`          | `8000` (or `PORT`)     | Port of the Prometheus endpoint                               |
| `MAX_WORKERS`           | `20`                   | Concurrent checks                                             |
| `LOG_LEVEL`             | `INFO`                 | `DEBUG`, `INFO`, `WARNING`, ...                               |
| `DASHBOARD_PASSWORD`    | empty                  | Optional Streamlit password (env var or Streamlit secret)     |
| `ALLOW_TARGET_EDITING`  | `true` in compose, otherwise off unless a password is set | Enables the *Manage sites* form |
| `TELEGRAM_API_URL`      | `https://api.telegram.org` | Override for proxies or testing                           |

## 7. Operations

```bash
# Update to a new version (the database is upgraded automatically, your data is kept)
git pull && docker compose up -d --build

# Backup / restore the database
docker compose exec -T db pg_dump -U uptime uptime > backup.sql
docker compose exec -T db psql -U uptime uptime < backup.sql

# Query the data directly
docker compose exec db psql -U uptime -d uptime -c "SELECT * FROM incidents ORDER BY started_at DESC LIMIT 5;"
```

## 8. Troubleshooting

| Symptom                                           | Fix                                                                                          |
| ------------------------------------------------- | -------------------------------------------------------------------------------------------- |
| `POSTGRES_PASSWORD` / `GRAFANA_ADMIN_PASSWORD` error on `docker compose` | Create `.env` from `.env.example` and set both.                    |
| Password with `@ : / #` breaks the DB URL         | Use letters and digits only (`openssl rand -hex 16`).                                        |
| `--test-telegram` fails                           | Press **Start** in your bot's chat first; re-check the token and that the chat id is correct.|
| Dashboard shows "Stale" status                    | The monitor is not running or cannot reach the DB: `docker compose logs monitor`.            |
| Everything shows DOWN with `CERTIFICATE_VERIFY_FAILED` | Set `verify_ssl: false` for that target (self-signed) or fix the certificate chain.      |
| Grafana panels empty                              | Prometheus needs ~1 minute of data; check *Status > Targets* at http://localhost:9090.       |
| Can't reach the Oracle VM ports                   | Both the Security List **and** the instance `iptables` rules must allow them (Option A).     |

## 9. Project layout

```
monitor/            checker.py (HTTP/TLS checks) | service.py (incident logic) | alerts.py (Telegram)
                    db.py (PostgreSQL) | metrics.py (Prometheus) | main.py (APScheduler, hot reload)
dashboard/app.py    Streamlit + Plotly dashboard (self-contained)
config/targets.yaml sites to monitor
grafana/            provisioned data sources + dashboard JSON
prometheus/         scrape configuration
docker-compose.yml               full stack (db, monitor, dashboard, Prometheus, Grafana)
docker-compose.external-db.yml   monitor only, for a hosted database
tests/              pytest suite
.github/workflows/  CI
```

## License

MIT
