# Antigravity Live Telemetry — Real-Time Log Viewer, Prompt Cache Monitor & Gemini API Cost Estimator

**Antigravity Live Telemetry** is a lightweight, zero-dependency, read-only local dashboard and CLI monitor for **Google Antigravity** logs and conversation transcripts. Watch live per-turn **prompt cache hit rates**, **context growth**, **Orchestrator planner/executor performance**, **system health**, and **API-equivalent Gemini 4 dollar estimates** in real time over Server-Sent Events (SSE).

Built with pure **Python 3.10+ stdlib** and vanilla HTML/CSS/SVG/JS — no `pip install`, no `npm`, no cloud uploads, no tracking.

![Antigravity Live Telemetry — Live Session](docs/screenshots/live-session.png)

> *All screenshots use a synthetic demo dataset (`ANTIGRAVITY_DIR` / `ANTIGRAVITY_LOGS_DIR`) — no real conversations or logs.*

## Screenshots

| Overview & API-Equivalent Cost | Daily `$` Trend & Dynamic Findings |
|---|---|
| ![Overview & Cache](docs/screenshots/overview-cache.png) | ![Daily Trend & Findings](docs/screenshots/daily-trend.png) |

| Reasoning Effort & Planner → Executor Pairings |
|---|
| ![Models & Orchestrator Pairings](docs/screenshots/models-pairings.png) |

---

## Why Use This?

Google Antigravity does not show live per-turn prompt caching metrics, cache TTL decay, model-switch cold prefills, or Orchestrator handoff overhead inside the UI. **Antigravity Live Telemetry** reads the local logs Antigravity already writes and turns them into real-time, actionable diagnostics:

- **Spot what breaks your prompt cache**: attribute uncached input tokens to model switches (`≤5m`), idle gaps (`>5m`), **full zero-cache evictions**, and **prefix-only partial misses** (e.g., `>400k` context dropping back to only the system prompt).
- **Know when to start a fresh thread**: live TTL warmth countdown and handoff advisor flag stale `>150k` threads and generate a **one-click compact handoff prompt** (often 95–99% smaller than resuming).
- **Benchmark Gemini 4 models & Orchestrator pairings**: compare `Neon`, `Hydrogen`, `Helium`, `Carbon`, and legacy models on step latency (med/p75/p90), `exit_plan_mode` duration, cache hit %, error rate, non-zero command rate, and `Planner → Executor` efficiency.
- **Estimate API-equivalent dollar costs**: ships with **published Google Gemini 4 Paid-Tier Global API rates (Dec 2026)**, a **2027 List** projection, **Batch API (50% off)**, and editable relative quota-unit (`QU`) presets.
- **Monitor runtime health live**: tail `language_server.log` and `main.log` (restart/truncation-safe, URL-token redacted), inspect `SEND_USER_CASCADE_MESSAGE_LATENCY` breakdowns, check crash logs, and catch `429`/quota warnings.

---

## Features

| Tab / Surface | What You Get |
|---|---|
| **Live Session** | DeepSeek-style per-turn cache meter (`input_tokens`, `cache_read_tokens`, `output_tokens`, hit %, `Est. $`), live idle/TTL warmth ticker, context growth & hit-% SVG chart, `ΔCtx` jump highlights, **Top Context Jumps**, clickable Parent/Subagent navigation pills, **Handoff Prompt** modal, and **CSV export**. |
| **Overview & Cache** | KPI cards, **API-equivalent Cost & Rolling 5h / 7d Window** strip, **Where Uncached Input Goes** (toggle `Tokens` vs. `Est. Units`), **Empirical Cache TTL Curve** (same model, ctx ≥ 30k), 21-day stacked token & hit-% trend, **Planner vs. Executor Time Split**, and dynamic insights. |
| **Models & Orchestrator** | Sortable per-model performance table, **Estimated Cost Share by Model**, **Planner → Executor Pairings Matrix**, executor 1st vs. 2nd+ handoff cold-prefill comparison, and recent `[plan review]` hand-back log. |
| **Conversations** | Searchable & filterable list (`Orchestrator`, `Solo`, `Subagent`, `Stale & >150k`) with media upload counts, `Est. $`, handoff advisor badges, and one-click **Handoff** extractor. |
| **Logs & Health** | Language server version/PID/port, crash log count, quota/429 alerts, `SEND_USER_CASCADE_MESSAGE_LATENCY` breakdown, deduplicated warning groups, API endpoint counts, and live secret-redacted log stream. |

---

## Quick Start

### Requirements
- **Python 3.10+** (standard library only — zero external packages)
- Local Google Antigravity data (`~/.gemini/antigravity/` and `%APPDATA%\Antigravity\logs\`)

### 1. Clone
```powershell
git clone https://github.com/kmitchel/antigravity-live-telemetry.git
cd antigravity-live-telemetry
```

### 2. Launch (Windows)
Double-click **`launch.bat`**, or run:
```powershell
.\launch.ps1
```
If the server is already running on `http://127.0.0.1:8765`, `launch.ps1` simply opens a browser tab instead of failing on a busy port.

### 3. Create a Desktop Shortcut (Windows)
```powershell
.\create-shortcut.ps1
```
Creates **Antigravity Live Telemetry.lnk** on your Desktop using the bundled pulse icon (`assets/app.ico`), starting the server minimized and opening the dashboard automatically.

### 4. CLI & Cross-Platform Usage
```bash
# Start web dashboard (default: http://127.0.0.1:8765)
python server.py --open

# Custom host/port/poll interval
python server.py --host 127.0.0.1 --port 9000 --interval 1.0

# One-shot terminal summary or JSON snapshot
python server.py --once
python server.py --once --window 7d --json

# Live refreshing terminal watcher
python server.py --watch

# Verify discovered Antigravity paths & port status
python server.py --doctor
```

Set `ANTIGRAVITY_DIR` or `ANTIGRAVITY_LOGS_DIR` if your Antigravity data lives in a non-default location (auto-detected on Windows, macOS, and Linux/XDG).

---

## Architecture

```mermaid
flowchart LR
    A["Antigravity Logs & DB<br/>(read-only)"] --> B["collector.py<br/>incremental tailer & parser"]
    B --> C["server.py<br/>ThreadingHTTPServer + SSE"]
    C --> D["static/index.html<br/>dark-mode SVG dashboard"]
    C --> E["CLI Modes<br/>(--once / --watch / --json)"]
    B --> F["cost_weights.json<br/>(local rate overrides)"]
```

- **Incremental & fast**: transcripts are cached by `(size, mtime_ns)`, SQLite summary metadata is opened read-only (`?mode=ro`), and log tailers track byte offsets while handling restart truncation cleanly.
- **Data sources**:
  - `~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl`
  - `~/.gemini/antigravity/brain/<id>/.user_uploaded/`
  - `~/.gemini/antigravity/conversation_summaries.db`
  - `~/.gemini/antigravity/crashes/` and `daemon/`
  - `%APPDATA%\Antigravity\logs\language_server.log` and `main.log`

---

## API-Equivalent Cost & Quota Presets

> **Important:** Antigravity consumer plans use a shared 5-hour/weekly quota pool, not per-token billing. Dollar amounts shown by this tool are **API-equivalent estimates** computed from Google's published Gemini Paid-Tier Global API rates — **not your Antigravity subscription bill**. Hourly explicit cache-storage fees (`$0.50`/1M tok-hr through Dec 31, 2026) are excluded.

Default preset: **`google_api_usd`** (Dec 2026 Global, USD per 1M tokens):

| Model Family | Input | Cache Read (95% off) | Output / Thinking |
|---|---:|---:|---:|
| **Carbon** (`gemini-4-carbon`) | `$4.00` | `$0.20` | `$20.00` |
| **Neon** (`gemini-4-neon`) | `$3.00` | `$0.15` | `$15.00` |
| **Hydrogen** (`gemini-4-hydrogen`) | `$1.50` | `$0.075` | `$7.50` |
| **Helium** (`gemini-helium`) | `$1.50` | `$0.075` | `$7.50` |
| **Flash** *(proxy: Gemini 3.8 Flash promo thru Dec 31, 2026)* | `$0.75` | `$0.075` | `$3.75` |
| **Unknown / legacy untagged** *(proxy: Hydrogen)* | `$1.50` | `$0.075` | `$7.50` |

Additional built-in presets (editable in the **Weights** modal, shortcut `w`, persisted locally to gitignored `cost_weights.json`):
- **Google API USD (2027 List)** — Flash at `$1.50`/`$7.50` + `1.25×` Gemini 4 cache-write approximation
- **Google Batch API USD (50% off)**
- **Relative QU (Hydrogen = 1×)** — unitless quota weights
- **Token-Equal (1× all)** — neutral comparison across model families

---

## HTTP API Endpoints

| Endpoint | Description |
|---|---|
| `GET /api/metrics?window=all\|30d\|7d\|24h&exclude_sub=0\|1` | Full aggregated telemetry snapshot |
| `GET /api/conversation/<id\|prefix\|latest>` | Detailed per-step metrics, top jumps, parent/child links |
| `GET /api/conversation/<id\|prefix\|latest>/handoff?max_chars=14000` | Compact markdown handoff prompt + savings estimate |
| `GET /api/conversation/<id\|prefix\|latest>/export.csv` | Download per-step telemetry CSV |
| `GET /api/export.json?window=all\|30d\|7d\|24h&exclude_sub=0\|1` | Download full metrics snapshot JSON |
| `GET /api/logs?source=all\|ls\|main&level=all\|warn\|error&q=&limit=150` | Secret-redacted live log lines |
| `GET /api/weights` · `POST /api/weights` · `POST /api/weights/reset` | Read, update (32 KB cap, validated), or reset rate weights |
| `GET /api/events` | Server-Sent Events stream for live dashboard updates |
| `GET /api/health` · `GET /api/refresh` | Server health check & manual refresh trigger |

## Keyboard Shortcuts
- `1`–`5` — Switch dashboard tabs
- `w` — Open Rates & Quota Weights modal
- `r` — Force refresh
- `p` — Pause / Resume live updates
- `Esc` — Close open modal

---

## Privacy & Security
- **100% local**: binds to `127.0.0.1` by default and never sends data over the network.
- **Strictly read-only** toward all Antigravity files, logs, and SQLite databases (`?mode=ro`).
- **Secret redaction**: strips URL tokens (`#t=...`, `token=...`) and `Bearer` headers before displaying or serving log lines.
- **Safe exports**: `cost_weights.json`, CSV/JSON exports, and `.lnk` shortcuts are excluded in `.gitignore`.

## Development & Tests
```bash
python -m unittest discover -s tests -v
```

## License
[MIT](LICENSE)
