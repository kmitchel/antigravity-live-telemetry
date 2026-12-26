# Antigravity Live Telemetry

A zero-dependency, read-only local dashboard and CLI monitor for **Google Antigravity** logs and transcripts. Tracks per-turn prompt cache hit rates, empirical TTL decay, context growth, Orchestrator planner/executor performance, runtime health, and API-equivalent Gemini 4 cost estimates in real time over Server-Sent Events (SSE).

Built with **Python 3.10+ stdlib** and vanilla HTML/CSS/SVG/JS — no `pip install`, no `npm`, no external network calls.

![Antigravity Live Telemetry — Live Session](docs/screenshots/live-session.png)

> *Screenshots use a synthetic demo dataset (`ANTIGRAVITY_DIR` / `ANTIGRAVITY_LOGS_DIR`) — no real conversations or logs.*

## Screenshots

| Overview & API-Equivalent Cost | Daily `$` Trend & Dynamic Findings |
|---|---|
| ![Overview & Cache](docs/screenshots/overview-cache.png) | ![Daily Trend & Findings](docs/screenshots/daily-trend.png) |

| Reasoning Effort & Planner → Executor Pairings |
|---|
| ![Models & Orchestrator Pairings](docs/screenshots/models-pairings.png) |

---

## Features

| Tab / Surface | What You Get |
|---|---|
| **Live Session** | DeepSeek-style per-turn cache meter (`input_tokens`, `cache_read_tokens`, `output_tokens`, hit %, `Est. $`), empirical TTL warmth ticker derived from your own logs, context growth & hit-% SVG chart, `ΔCtx` jump highlights, Top Context Jumps, Parent/Subagent jump links, one-click **Handoff Prompt** modal, and **CSV export**. |
| **Overview & Cache** | KPI cards, **API-equivalent Cost & Rolling 5h / 7d Window** strip, **Where Uncached Input Goes** (`Tokens` vs. `Est. Units`), **Empirical Cache TTL Curve** (same model, ctx ≥ 30k), 21-day trend (`Tokens` vs. `Est. $` + hit-% overlay), **Planner vs. Executor Time Split**, and dynamic findings. |
| **Models & Orchestrator** | Sortable per-model performance table (hit %, `Est. $`, same/switch hit, latency med/p90, `exit_plan_mode` latency, error rate, non-zero command rate), **Estimated Cost Share by Model**, **Reasoning Effort Comparison** (`Medium` / `High` / `XHigh`), **Planner → Executor Pairings**, executor 1st vs. 2nd+ handoff cold prefills, and `[plan review]` hand-backs. |
| **Conversations** | Searchable & filterable list (`Orchestrator`, `Solo`, `Subagent`, `Stale & >150k`) with media upload counts, `Est. $`, handoff advisor badges, and one-click **Handoff** extractor. |
| **Logs & Health** | Language server version/PID/port, crash log count, alert tab badge, quota/429 alerts, `SEND_USER_CASCADE_MESSAGE_LATENCY` breakdown, deduplicated warnings, API endpoint counts, and live secret-redacted log stream. |

---

## Quick Start

### Requirements
- **Python 3.10+** (standard library only)
- Local Google Antigravity data (auto-discovered on Windows, macOS, and Linux/XDG)

### Clone & Launch
```bash
git clone https://github.com/kmitchel/antigravity-live-telemetry.git
cd antigravity-live-telemetry

# Start web dashboard (default: http://127.0.0.1:8765)
python server.py --open
```

On Windows, you can also double-click **`launch.bat`**, run `.\launch.ps1` (reuses an already-running server on port `8765`), or create a Desktop shortcut with `.\create-shortcut.ps1`.

### CLI Modes
```bash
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

Override auto-detected locations with `ANTIGRAVITY_DIR` and `ANTIGRAVITY_LOGS_DIR`.

---

## Architecture

```mermaid
flowchart LR
    A["Antigravity Logs & DB<br/>(read-only)"] --> B["log_tailer.py<br/>transcript_parser.py<br/>pricing.py"]
    B --> C["collector.py<br/>incremental aggregator"]
    C --> D["server.py<br/>HTTP + SSE + CLI"]
    D --> E["static/<br/>index.html · styles.css · app.js"]
    C --> F["cost_weights.json<br/>(local overrides)"]
```

- **Incremental & cached**: transcripts re-parse only when `(size, mtime_ns)` changes, SQLite summary metadata opens read-only (`?mode=ro`), aggregated metrics cache per version, and `log_tailer.py` tracks binary byte offsets across log restarts and >512 KB backlogs without losing startup metadata.
- **Data sources**:
  - `<ANTIGRAVITY_DIR>/brain/<id>/.system_generated/logs/transcript.jsonl` and `.user_uploaded/`
  - `<ANTIGRAVITY_DIR>/conversation_summaries.db` and `crashes/`
  - `<ANTIGRAVITY_LOGS_DIR>/language_server.log` and `main.log`
    - Windows: `%APPDATA%\Antigravity\logs`
    - macOS: `~/Library/Application Support/Antigravity/logs`
    - Linux: `${XDG_CONFIG_HOME:-~/.config}/Antigravity/logs`

---

## API-Equivalent Cost & Quota Presets

> **Note:** Antigravity consumer plans use a shared 5-hour/weekly quota pool, not per-token billing. Dollar amounts shown here are **API-equivalent estimates** computed from Google's published Gemini Paid-Tier Global API rates — **not your Antigravity subscription bill**. Hourly explicit cache-storage fees (`$0.50`/1M tok-hr through Dec 31, 2026) are excluded.

Default preset: **`google_api_usd`** (Dec 2026 Global, USD per 1M tokens):

| Model Family | Input | Cache Read (95% off) | Output / Thinking |
|---|---:|---:|---:|
| **Carbon** (`gemini-4-carbon`) | `$4.00` | `$0.20` | `$20.00` |
| **Neon** (`gemini-4-neon`) | `$3.00` | `$0.15` | `$15.00` |
| **Hydrogen** (`gemini-4-hydrogen`) | `$1.50` | `$0.075` | `$7.50` |
| **Helium** (`gemini-helium`) | `$1.50` | `$0.075` | `$7.50` |
| **Flash** *(proxy: Gemini 3.8 Flash promo thru Dec 31, 2026)* | `$0.75` | `$0.075` | `$3.75` |
| **Unknown / legacy untagged** *(proxy: Hydrogen)* | `$1.50` | `$0.075` | `$7.50` |

Built-in presets (editable in the **Weights** modal, shortcut `w`, saved to gitignored `cost_weights.json`):
- **Google API USD (2027 List)** — Flash at `$1.50`/`$7.50` + `1.25×` Gemini 4 cache-write approximation
- **Google Batch API USD (50% off)**
- **Relative QU (Hydrogen = 1×)** — unitless quota weights
- **Token-Equal (1× all)** — neutral comparison across model families

---

## HTTP API Endpoints

| Endpoint | Description |
|---|---|
| `GET /api/metrics?window=all\|30d\|7d\|24h&exclude_sub=0\|1` | Aggregated telemetry snapshot |
| `GET /api/conversation/<id\|prefix\|latest>` | Per-step metrics, empirical warmth bands, jumps, parent/child links |
| `GET /api/conversation/<id\|prefix\|latest>/handoff?max_chars=14000` | Compact markdown handoff prompt + savings estimate |
| `GET /api/conversation/<id\|prefix\|latest>/export.csv` | Download per-step telemetry CSV |
| `GET /api/export.json?window=all\|30d\|7d\|24h&exclude_sub=0\|1` | Download full metrics snapshot JSON |
| `GET /api/logs?source=all\|ls\|main&level=all\|warn\|error&q=&limit=150` | Secret-redacted live log lines |
| `GET /api/weights` · `POST /api/weights` · `POST /api/weights/reset` | Read, update (32 KB cap, validated), or reset rate weights |
| `POST /api/refresh` | Trigger immediate incremental refresh |
| `GET /api/events` | Server-Sent Events stream for live updates |
| `GET /api/health` | Server health check |

## Keyboard Shortcuts
- `1`–`5` — Switch dashboard tabs
- `w` — Open Rates & Quota Weights modal
- `r` — Force refresh
- `p` — Pause / Resume live updates
- `Esc` — Close open modal

---

## Privacy & Security
- **Local-only**: binds to `127.0.0.1` by default; `POST` endpoints enforce same-origin loopback CSRF checks.
- **Strictly read-only** toward Antigravity files, logs, and SQLite databases (`?mode=ro`).
- **Secret redaction**: strips URL tokens (`#t=...`, `token=...`) and `Bearer` headers before serving log lines.
- **Git hygiene**: `cost_weights.json`, CSV/JSON exports, and `.lnk` shortcuts are excluded in `.gitignore`.

## Development & Tests
```bash
python -m unittest discover -s tests -v
```

## License
[MIT](LICENSE)
