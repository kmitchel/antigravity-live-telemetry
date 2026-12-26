"""Incremental read-only collector and analyzer for Antigravity logs & transcripts."""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import sqlite3
import threading
import time
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_WEIGHT_PRESETS: Dict[str, Dict[str, Any]] = {
    "google_api_usd": {
        "label": "Google API USD (Dec 2026)",
        "unit_label": "$",
        "description": "Published Gemini 4 Paid-Tier Global API rates ($/1M tokens, 95% cache-read discount). API-equivalent estimate, not your Antigravity subscription bill. Flash worker mapped to Gemini 3.8 Flash promo ($0.75/$3.75 thru Dec 31, 2026); legacy untagged steps mapped to Hydrogen ($1.50/$7.50).",
        "families": {
            "carbon": {"in": 4.00, "cac": 0.20, "out": 20.00},
            "neon": {"in": 3.00, "cac": 0.15, "out": 15.00},
            "hydrogen": {"in": 1.50, "cac": 0.075, "out": 7.50},
            "helium": {"in": 1.50, "cac": 0.075, "out": 7.50},
            "flash": {"in": 0.75, "cac": 0.075, "out": 3.75},
            "unknown": {"in": 1.50, "cac": 0.075, "out": 7.50},
        },
        "overrides": {},
        "budgets": {"h5": None, "d7": None},
    },
    "google_api_usd_jan2027": {
        "label": "Google API USD (2027 List)",
        "unit_label": "$",
        "description": "Projected 2027 Global list rates ($/1M): Flash doubles to $1.50/$7.50 on Jan 1, 2027; Gemini 4 cache-write surcharge (1.25× input, effective Jan 12, 2027) is approximated on uncached input.",
        "families": {
            "carbon": {"in": 5.00, "cac": 0.20, "out": 20.00},
            "neon": {"in": 3.75, "cac": 0.15, "out": 15.00},
            "hydrogen": {"in": 1.875, "cac": 0.075, "out": 7.50},
            "helium": {"in": 1.875, "cac": 0.075, "out": 7.50},
            "flash": {"in": 1.50, "cac": 0.075, "out": 7.50},
            "unknown": {"in": 1.875, "cac": 0.075, "out": 7.50},
        },
        "overrides": {},
        "budgets": {"h5": None, "d7": None},
    },
    "google_api_usd_batch": {
        "label": "Google Batch API USD (50% off)",
        "unit_label": "$",
        "description": "50% Batch API discount off Dec 2026 published Global Gemini API rates ($/1M tokens).",
        "families": {
            "carbon": {"in": 2.00, "cac": 0.10, "out": 10.00},
            "neon": {"in": 1.50, "cac": 0.075, "out": 7.50},
            "hydrogen": {"in": 0.75, "cac": 0.0375, "out": 3.75},
            "helium": {"in": 0.75, "cac": 0.0375, "out": 3.75},
            "flash": {"in": 0.375, "cac": 0.0375, "out": 1.875},
            "unknown": {"in": 0.75, "cac": 0.0375, "out": 3.75},
        },
        "overrides": {},
        "budgets": {"h5": None, "d7": None},
    },
    "relative": {
        "label": "Relative QU (Hydrogen = 1×)",
        "unit_label": "QU",
        "description": "Relative quota-unit weights per 1M tokens (frontier ~3–4× baseline; cache read = 10% of input; output = 4× input).",
        "families": {
            "hydrogen": {"in": 1.0, "cac": 0.10, "out": 4.0},
            "helium": {"in": 1.0, "cac": 0.10, "out": 4.0},
            "flash": {"in": 0.5, "cac": 0.05, "out": 2.0},
            "neon": {"in": 3.0, "cac": 0.30, "out": 12.0},
            "carbon": {"in": 4.0, "cac": 0.40, "out": 16.0},
            "unknown": {"in": 1.0, "cac": 0.10, "out": 4.0},
        },
        "overrides": {},
        "budgets": {"h5": None, "d7": None},
    },
    "flat": {
        "label": "Token-Equal (1× all)",
        "unit_label": "QU",
        "description": "Neutral comparison weighting all model families identically (cache read = 10%, output = 4×).",
        "families": {
            "hydrogen": {"in": 1.0, "cac": 0.10, "out": 4.0},
            "helium": {"in": 1.0, "cac": 0.10, "out": 4.0},
            "flash": {"in": 1.0, "cac": 0.10, "out": 4.0},
            "neon": {"in": 1.0, "cac": 0.10, "out": 4.0},
            "carbon": {"in": 1.0, "cac": 0.10, "out": 4.0},
            "unknown": {"in": 1.0, "cac": 0.10, "out": 4.0},
        },
        "overrides": {},
        "budgets": {"h5": None, "d7": None},
    },
}

DEFAULT_PRESET_KEY = "google_api_usd"


def _copy_default_weights(preset: str = DEFAULT_PRESET_KEY) -> Dict[str, Any]:
    key = preset if preset in DEFAULT_WEIGHT_PRESETS else DEFAULT_PRESET_KEY
    base = DEFAULT_WEIGHT_PRESETS[key]
    return {
        "preset": key,
        "unit_label": base["unit_label"],
        "families": {k: dict(v) for k, v in base["families"].items()},
        "overrides": {},
        "budgets": dict(base["budgets"]),
    }


def _sanitize_rate_dict(d: Any, fallback: Dict[str, float]) -> Dict[str, float]:
    out = dict(fallback)
    if isinstance(d, dict):
        for k in ("in", "cac", "out"):
            val = d.get(k)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                out[k] = round(max(0.0, min(1000.0, float(val))), 4)
    return out


def _sanitize_weights(cfg: Dict[str, Any]) -> Dict[str, Any]:
    base = _copy_default_weights(str(cfg.get("preset") or "custom"))
    if cfg.get("preset") == "custom":
        base["preset"] = "custom"
    ul = str(cfg.get("unit_label") or base["unit_label"]).strip()[:8]
    base["unit_label"] = ul or "QU"

    fams = cfg.get("families")
    if isinstance(fams, dict):
        for k, fb in list(base["families"].items()):
            if k in fams:
                base["families"][k] = _sanitize_rate_dict(fams[k], fb)

    overrides = cfg.get("overrides")
    if isinstance(overrides, dict):
        clean_ov: Dict[str, Dict[str, float]] = {}
        for m, rates in list(overrides.items())[:40]:
            if isinstance(m, str) and m.strip():
                fb = base["families"].get(model_family(m), base["families"]["unknown"])
                clean_ov[m.strip()] = _sanitize_rate_dict(rates, fb)
        base["overrides"] = clean_ov

    budgets = cfg.get("budgets")
    if isinstance(budgets, dict):
        for bk in ("h5", "d7"):
            bv = budgets.get(bk)
            if bv is None or bv == "":
                base["budgets"][bk] = None
            elif isinstance(bv, (int, float)) and not isinstance(bv, bool) and math.isfinite(bv) and bv > 0:
                base["budgets"][bk] = round(float(bv), 2)
    return base

GLOG_RE = re.compile(
    r"^(?:ERROR:\s*logging before google\.Init:\s*)?([IWEF])(\d{2})(\d{2})\s+(\d{2}:\d{2}:\d{2}\.\d+)\s+(\d+)\s+([^\s\]]+)\]\s*(.*)$"
)
MAIN_LOG_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\]\s+\[([a-zA-Z]+)\]\s*(.*)$"
)
LATENCY_MAP_RE = re.compile(
    r"SEND_USER_CASCADE_MESSAGE_LATENCY latency breakdown:\s*map\[([^\]]*)\]"
)
KV_RE = re.compile(r"([a-zA-Z0-9_]+):([^\s\]]+)")
TOKEN_REDACT_RE = re.compile(r"(#t=)[^&\s\"']+|(token=)[^&\s\"']+|(Bearer\s+)[A-Za-z0-9._\-]+")
EXIT_CODE_RE = re.compile(r"Command exited with code\s+(-?\d+)")
HTTP_TRACE_RE = re.compile(r"URL:\s+(\S+)(?:\s+Trace:\s+(\S+))?(?:\s+ResponseID:\s+(\S+))?")
QUOTA_RE = re.compile(r"\b(429|resource_exhausted|quota\s+exceeded|rate\s*limit)\b", re.I)

TTL_BUCKETS = [
    ("<1m", 0, 60),
    ("1-3m", 60, 180),
    ("3-5m", 180, 300),
    ("5-10m", 300, 600),
    ("10-20m", 600, 1200),
    ("20-30m", 1200, 1800),
    ("30-60m", 1800, 3600),
    (">60m", 3600, float("inf")),
]

WINDOW_SECONDS = {
    "24h": 86400,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
    "all": None,
}


def redact(text: str) -> str:
    """Redact obvious URL/auth tokens from log lines."""
    if not text:
        return text
    return TOKEN_REDACT_RE.sub(
        lambda m: (m.group(1) or m.group(2) or m.group(3)) + "REDACTED", text
    )


def parse_iso(ts: Optional[str]) -> Optional[float]:
    if not ts:
        return None
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def median(values: List[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    mid = n // 2
    return float(s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2.0)


def percentile(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(len(s) * p)))
    return float(s[idx])


def model_family(model: str) -> str:
    if not model:
        return "unknown"
    m = model.lower()
    if "helium" in m:
        return "helium"
    if "neon" in m:
        return "neon"
    if "hydrogen" in m:
        return "hydrogen"
    if "carbon" in m:
        return "carbon"
    if "flash" in m:
        return "flash"
    return m.split("-")[0]


def pretty_model(model: str) -> str:
    if not model:
        return "unknown (legacy)"
    mapping = {
        "gemini-4-neon-medium": "Neon (Medium)",
        "gemini-4-neon-high": "Neon (High)",
        "gemini-4-neon-xhigh": "Neon (XHigh)",
        "gemini-4-neon-low": "Neon (Low)",
        "gemini-4-hydrogen-medium": "Hydrogen (Medium)",
        "gemini-4-hydrogen-high": "Hydrogen (High)",
        "gemini-4-hydrogen-xhigh": "Hydrogen (XHigh)",
        "gemini-4-hydrogen-tiered-high": "Hydrogen Tiered (High)",
        "gemini-helium-high": "Helium (High)",
        "gemini-helium-xhigh": "Helium (XHigh)",
        "gemini-helium-medium": "Helium (Medium)",
        "gemini-helium-low": "Helium (Low)",
        "gemini-4-carbon-high": "Carbon (High)",
        "gemini-pro-orchestrator-neon": "Orchestrator Neon (Legacy)",
        "gemini-flash-worker-agy": "Flash Worker (Legacy)",
    }
    return mapping.get(model, model)


def reasoning_effort(model: str) -> str:
    if not model:
        return "other"
    m = model.lower()
    if "xhigh" in m:
        return "xhigh"
    if "high" in m:
        return "high"
    if "medium" in m:
        return "medium"
    if "low" in m:
        return "low"
    return "other"


def default_paths() -> Dict[str, Path]:
    home = Path.home()
    env_gdir = os.environ.get("ANTIGRAVITY_DIR")
    gemini_dir = Path(env_gdir).expanduser() if env_gdir else (home / ".gemini" / "antigravity")

    env_ldir = os.environ.get("ANTIGRAVITY_LOGS_DIR")
    if env_ldir:
        logs_dir = Path(env_ldir).expanduser()
    elif os.name == "nt":
        appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        logs_dir = appdata / "Antigravity" / "logs"
    elif os.uname().sysname == "Darwin":
        logs_dir = home / "Library" / "Application Support" / "Antigravity" / "logs"
    else:
        xdg = Path(os.environ.get("XDG_CONFIG_HOME", str(home / ".config")))
        logs_dir = xdg / "Antigravity" / "logs"

    return {
        "gemini_dir": gemini_dir,
        "brain_dir": gemini_dir / "brain",
        "db_path": gemini_dir / "conversation_summaries.db",
        "crashes_dir": gemini_dir / "crashes",
        "daemon_dir": gemini_dir / "daemon",
        "logs_dir": logs_dir,
        "ls_log": logs_dir / "language_server.log",
        "main_log": logs_dir / "main.log",
    }


def _extract_plan_review_excerpt(content: str) -> str:
    body = content
    marker = "<report>"
    pos = body.find(marker)
    if pos != -1:
        body = body[pos + len(marker) :]
        end = body.find("</report>")
        if end != -1:
            body = body[:end]
    else:
        for m in ("report below", "Do not do the execution model's work yourself."):
            p = body.find(m)
            if p != -1:
                body = body[p + len(m) :]
    lines = [
        ln.strip()
        for ln in body.splitlines()
        if ln.strip()
        and not any(
            bp in ln
            for bp in (
                "The following is a <SYSTEM_MESSAGE>",
                "Plan mode is on:",
                "Review the execution so far",
                "Execution is on track",
                "Do not skip",
                "</SYSTEM_MESSAGE>",
            )
        )
    ]
    return " | ".join(lines)[:280]


def _extract_exit_code(obj: Dict[str, Any]) -> Optional[int]:
    ec = obj.get("exit_code")
    if isinstance(ec, int):
        return ec
    c = obj.get("content")
    if isinstance(c, str):
        m = EXIT_CODE_RE.search(c[:200])
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                return None
    return None


def _parse_conversation_steps(
    cid: str,
    raw_steps: List[Dict[str, Any]],
    mtime: float,
    file_size: int,
    media_count: int,
    media_bytes: int,
) -> Dict[str, Any]:
    """Parse raw transcript JSON objects into compact, analyzable records."""
    steps_detail: List[Dict[str, Any]] = []
    handoffs: List[Dict[str, Any]] = []
    plan_reviews: List[Dict[str, Any]] = []
    model_counts: Counter[str] = Counter()
    settings_changes: List[Dict[str, Any]] = []

    has_exit_plan = False
    user_turns = 0
    error_messages = 0
    checkpoints = 0
    tool_results = 0
    tool_step_errors = 0
    cmd_nonzero = 0
    edit_errors = 0
    plan_mode_refusals = 0

    phase = "plan"
    first_ts: Optional[float] = None
    last_ts: Optional[float] = None
    last_model_ts: Optional[float] = None
    last_model_name: Optional[str] = None
    last_model_phase: str = "plan"
    last_model_ctx = 0
    first_ctx = 0
    peak_ctx = 0
    seen_exec_models: set[str] = set()
    active_handoff: Optional[Dict[str, Any]] = None
    pending_plan_review: Optional[Dict[str, Any]] = None

    total_in = 0
    total_cac = 0
    total_out = 0

    n = len(raw_steps)
    for idx, s in enumerate(raw_steps):
        ts_str = s.get("created_at") or ""
        ts = parse_iso(ts_str)
        if ts is not None:
            if first_ts is None:
                first_ts = ts
            last_ts = ts

        stype = s.get("type") or ""
        status = s.get("status") or ""
        content = s.get("content") if isinstance(s.get("content"), str) else ""

        if stype == "USER_INPUT":
            user_turns += 1
            phase = "plan"
            if active_handoff is not None:
                handoffs.append(active_handoff)
                active_handoff = None
            if "<USER_SETTINGS_CHANGE>" in content:
                m = re.search(r"<USER_SETTINGS_CHANGE>\s*(.*?)\s*</USER_SETTINGS_CHANGE>", content, re.S)
                if m:
                    settings_changes.append({"step": s.get("step_index", idx), "ts": ts_str, "text": m.group(1)[:220]})
            continue

        if stype == "CHECKPOINT":
            checkpoints += 1
            continue

        if stype == "ERROR_MESSAGE":
            error_messages += 1
            continue

        if stype == "SYSTEM_MESSAGE":
            if "[plan review]" in content.lower():
                phase = "plan"
                if active_handoff is not None:
                    active_handoff["had_review"] = True
                    handoffs.append(active_handoff)
                    active_handoff = None
                pr = {
                    "cid": cid,
                    "step": s.get("step_index", idx),
                    "ts": ts_str,
                    "ts_epoch": ts,
                    "exec_model": last_model_name or "",
                    "excerpt": _extract_plan_review_excerpt(content),
                    "outcome": "end",
                }
                plan_reviews.append(pr)
                pending_plan_review = pr
            continue

        # Model step (PLANNER_RESPONSE or legacy step with tokens/model)
        inp = s.get("input_tokens")
        cac = s.get("cache_read_tokens")
        out = s.get("output_tokens")
        m_name = s.get("model") or ""

        if stype == "PLANNER_RESPONSE" or (inp is not None) or m_name:
            inp_i = int(inp or 0)
            cac_i = int(cac or 0)
            out_i = int(out or 0)
            ctx = inp_i + cac_i
            if ctx > 0 and first_ctx == 0:
                first_ctx = ctx
            if ctx > peak_ctx:
                peak_ctx = ctx

            total_in += inp_i
            total_cac += cac_i
            total_out += out_i

            tcs = s.get("tool_calls") or []
            tc_names = [tc.get("name", "") for tc in tcs if isinstance(tc, dict)]
            is_ep = "exit_plan_mode" in tc_names
            if is_ep:
                has_exit_plan = True

            if m_name:
                model_counts[m_name] += 1

            # Determine step latency to next non-USER_INPUT step
            lat_s: Optional[float] = None
            if idx + 1 < n and raw_steps[idx + 1].get("type") != "USER_INPUT" and ts is not None:
                t2 = parse_iso(raw_steps[idx + 1].get("created_at"))
                if t2 is not None:
                    dt_s = t2 - ts
                    if 0.0 <= dt_s <= 300.0:
                        lat_s = round(dt_s, 2)

            # Classify step cache behavior
            gap_s: Optional[float] = None
            if last_model_ts is not None and ts is not None:
                gap_s = max(0.0, ts - last_model_ts)

            is_switch = bool(last_model_name and m_name and m_name != last_model_name)
            hit_rate = (cac_i / ctx) if ctx > 0 else None

            if not m_name:
                cause = "legacy_untagged"
                badge = "LEGACY"
            elif last_model_name is None:
                cause = "first_step_of_conv"
                badge = "NEW"
            elif is_switch:
                if gap_s is not None and gap_s > 300:
                    cause = "model_switch_and_idle>5m"
                    badge = "SW+IDLE"
                else:
                    cause = "model_switch_<=5m"
                    badge = "SWITCH"
            else:
                if gap_s is not None and gap_s > 300:
                    cause = "same_model_idle>5m"
                    badge = "IDLE>5m"
                elif last_model_ctx >= 30000 and cac_i == 0:
                    cause = "same_model_<=5m_full_evict"
                    badge = "EVICT"
                elif last_model_ctx >= 30000 and cac_i < last_model_ctx * 0.5:
                    cause = "same_model_<=5m_partial_evict"
                    badge = "PREFIX"
                else:
                    cause = "same_model_<=5m_normal_growth"
                    badge = "WARM"

            if pending_plan_review is not None:
                if is_ep:
                    pending_plan_review["outcome"] = "re-handed-off"
                elif tc_names:
                    pending_plan_review["outcome"] = "checked/re-planned"
                else:
                    pending_plan_review["outcome"] = "replied"
                pending_plan_review = None

            step_phase = phase
            is_first_exec_for_model = False
            if active_handoff is not None and step_phase == "exec":
                active_handoff["exec_steps"] += 1
                if not active_handoff["exec_model"] and m_name:
                    active_handoff["exec_model"] = m_name
                    is_first_exec_for_model = m_name not in seen_exec_models
                    seen_exec_models.add(m_name)
                    active_handoff["is_first_in_conv"] = is_first_exec_for_model
                    active_handoff["first_step_in"] = inp_i
                    active_handoff["first_step_cac"] = cac_i
                    active_handoff["first_step_gap"] = gap_s
                    active_handoff["first_step_lat"] = lat_s

            if is_ep:
                phase = "exec"
                if active_handoff is not None:
                    handoffs.append(active_handoff)
                plan_chars = 0
                for tc in tcs:
                    if isinstance(tc, dict) and tc.get("name") == "exit_plan_mode":
                        plan_chars = len(json.dumps(tc.get("args", {})))
                active_handoff = {
                    "cid": cid,
                    "ts": ts_str,
                    "ts_epoch": ts,
                    "plan_model": m_name,
                    "exec_model": "",
                    "plan_out": out_i,
                    "plan_lat": lat_s,
                    "plan_chars": plan_chars,
                    "exec_steps": 0,
                    "had_review": False,
                    "is_first_in_conv": False,
                    "first_step_in": 0,
                    "first_step_cac": 0,
                    "first_step_gap": None,
                    "first_step_lat": None,
                }

            rec = {
                "step": s.get("step_index", idx),
                "ts": ts_str,
                "ts_epoch": ts,
                "model": m_name,
                "phase": step_phase,
                "in": inp_i,
                "cac": cac_i,
                "out": out_i,
                "ctx": ctx,
                "delta_ctx": (ctx - last_model_ctx) if last_model_ctx > 0 else ctx,
                "hit": round(hit_rate * 100.0, 1) if hit_rate is not None else None,
                "gap_s": round(gap_s, 1) if gap_s is not None else None,
                "lat_s": lat_s,
                "switch": is_switch,
                "cause": cause,
                "badge": badge,
                "is_ep": is_ep,
                "tools": tc_names,
                "status": status,
                "think_chars": len(s.get("thinking") or ""),
                "prev_model": last_model_name or "",
                "prev_ctx": last_model_ctx,
                "is_handoff_step1": (
                    active_handoff is not None
                    and step_phase == "exec"
                    and active_handoff["exec_steps"] == 1
                ),
                "is_first_handoff_in_conv": is_first_exec_for_model,
                "tool_err": 0,
                "cmd_fail": 0,
                "edit_err": 0,
            }
            steps_detail.append(rec)

            if m_name:
                last_model_name = m_name
            if ts is not None:
                last_model_ts = ts
            last_model_phase = step_phase
            last_model_ctx = ctx
            continue

        # Tool result / GENERIC step
        if stype in ("GENERIC", "RUN_COMMAND", "CODE_ACTION", "VIEW_FILE", "SEARCH_WEB", "LIST_DIRECTORY"):
            tool_results += 1
            is_err = status in ("ERROR", "INVALID")
            ec = _extract_exit_code(s)
            is_nonzero = (ec is not None and ec != 0)
            is_edit_err = is_err and (
                "edit_file" in content.lower()
                or "write_file" in content.lower()
                or "target" in content.lower()
                or "not found" in content.lower()
            )
            if "plan mode is on" in content.lower() and "denied by pre-tool hook" in content.lower():
                plan_mode_refusals += 1
            if is_err:
                tool_step_errors += 1
            if is_nonzero:
                cmd_nonzero += 1
            if is_edit_err:
                edit_errors += 1
            if steps_detail:
                if is_err:
                    steps_detail[-1]["tool_err"] += 1
                if is_nonzero:
                    steps_detail[-1]["cmd_fail"] += 1
                if is_edit_err:
                    steps_detail[-1]["edit_err"] += 1

    if active_handoff is not None:
        handoffs.append(active_handoff)

    is_orch = (
        has_exit_plan
        or "gemini-pro-orchestrator-neon" in model_counts
        or "gemini-flash-worker-agy" in model_counts
    )
    if not is_orch:
        for rec in steps_detail:
            rec["phase"] = "solo"

    last_step = steps_detail[-1] if steps_detail else None
    total_prompt = total_in + total_cac
    overall_hit = (total_cac / total_prompt * 100.0) if total_prompt > 0 else None

    return {
        "cid": cid,
        "mtime": mtime,
        "file_size": file_size,
        "total_raw_steps": n,
        "model_steps": len(steps_detail),
        "tagged_model_steps": sum(1 for r in steps_detail if r["model"]),
        "user_turns": user_turns,
        "is_orch": is_orch,
        "model_counts": dict(model_counts),
        "handoffs": handoffs,
        "plan_reviews": plan_reviews,
        "settings_changes": settings_changes,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "last_model_ts": last_model_ts,
        "first_ctx": first_ctx,
        "peak_ctx": peak_ctx,
        "last_ctx": last_step["ctx"] if last_step else 0,
        "last_model": last_step["model"] if last_step else "",
        "last_hit": last_step["hit"] if last_step else None,
        "total_in": total_in,
        "total_cac": total_cac,
        "total_out": total_out,
        "overall_hit": round(overall_hit, 1) if overall_hit is not None else None,
        "tool_results": tool_results,
        "tool_step_errors": tool_step_errors,
        "cmd_nonzero": cmd_nonzero,
        "edit_errors": edit_errors,
        "plan_mode_refusals": plan_mode_refusals,
        "error_messages": error_messages,
        "checkpoints": checkpoints,
        "media_count": media_count,
        "media_bytes": media_bytes,
        "steps": steps_detail,
    }


def _scan_media(conv_dir: Path) -> Tuple[int, int]:
    upload_dir = conv_dir / ".user_uploaded"
    if not upload_dir.is_dir():
        return 0, 0
    cnt = 0
    total = 0
    try:
        for entry in upload_dir.iterdir():
            if entry.is_file():
                cnt += 1
                total += entry.stat().st_size
    except OSError:
        pass
    return cnt, total


class LogTailer:
    """Incremental line tailer that handles truncation/restart cleanly."""

    def __init__(self, path: Path, source: str, max_lines: int = 400):
        self.path = path
        self.source = source
        self.max_lines = max_lines
        self.offset = 0
        self.buffer = ""
        self.events: deque[Dict[str, Any]] = deque(maxlen=max_lines)
        self.reset_count = 0
        self.last_size = 0
        self.last_mtime: Optional[float] = None
        self.meta: Dict[str, Any] = {}
        self.latency_breakdowns: deque[Dict[str, Any]] = deque(maxlen=80)
        self.recent_traces: deque[Dict[str, Any]] = deque(maxlen=80)
        self.endpoint_counts: Counter[str] = Counter()
        self.level_counts: Counter[str] = Counter()
        self.warning_groups: Counter[str] = Counter()
        self.quota_events: deque[Dict[str, Any]] = deque(maxlen=30)

    def _clear_session_stats(self) -> None:
        self.events.clear()
        self.latency_breakdowns.clear()
        self.recent_traces.clear()
        self.endpoint_counts.clear()
        self.level_counts.clear()
        self.warning_groups.clear()
        self.quota_events.clear()
        self.meta.clear()

    def _parse_line(self, raw: str) -> Dict[str, Any]:
        line = redact(raw.rstrip("\r\n"))
        level = "info"
        ts = ""
        component = ""
        msg = line

        if self.source == "ls":
            m = GLOG_RE.match(line)
            if m:
                sev, mm, dd, hms, tid, loc, body = m.groups()
                level = {"I": "info", "W": "warn", "E": "error", "F": "fatal"}.get(sev, "info")
                ts = f"{mm}-{dd} {hms[:8]}"
                component = loc
                msg = body
                self.level_counts[level] += 1

                # Parse server startup metadata
                if "Starting language server process with pid" in msg:
                    pm = re.search(r"pid\s+(\d+)", msg)
                    if pm:
                        self.meta["pid"] = int(pm.group(1))
                    self.meta["started_at"] = ts
                elif "Language server version:" in msg:
                    self.meta["version"] = msg.split("Language server version:", 1)[1].strip()
                elif "Setting GOMAXPROCS to" in msg:
                    self.meta["gomaxprocs"] = msg.split("Setting GOMAXPROCS to", 1)[1].strip()
                elif "listening on random port at" in msg:
                    pm = re.search(r"port at\s+(\d+)", msg)
                    if pm:
                        self.meta["port"] = int(pm.group(1))
                elif "initialized server successfully in" in msg:
                    self.meta["init_time"] = msg.split("successfully in", 1)[1].strip()

                # Parse latency breakdown
                lm = LATENCY_MAP_RE.search(msg)
                if lm:
                    kv = dict(KV_RE.findall(lm.group(1)))
                    rec = {
                        "ts": ts,
                        "cascade_id": kv.get("cascade_id", "")[:8],
                        "cascade_full": kv.get("cascade_id", ""),
                        "total_ms": int(kv["total_latency_ms"]) if kv.get("total_latency_ms", "").isdigit() else 0,
                        "hooks_ms": int(kv["user_prompt_submit_hooks_latency_ms"]) if kv.get("user_prompt_submit_hooks_latency_ms", "").isdigit() else 0,
                        "load_ms": int(kv["load_trajectory_latency_ms"]) if kv.get("load_trajectory_latency_ms", "").isdigit() else 0,
                        "send_ms": int(kv["cascade_send_latency_ms"]) if kv.get("cascade_send_latency_ms", "").isdigit() else 0,
                        "media_count": int(kv["media_count"]) if kv.get("media_count", "").isdigit() else 0,
                        "status": kv.get("status", ""),
                    }
                    self.latency_breakdowns.append(rec)

                # Parse HTTP SSE / API traces
                hm = HTTP_TRACE_RE.search(msg)
                if hm:
                    url, trace, resp_id = hm.groups()
                    ep = url.split("v1internal:", 1)[-1].split("?")[0] if "v1internal:" in url else url
                    self.endpoint_counts[ep] += 1
                    self.recent_traces.append({
                        "ts": ts,
                        "endpoint": ep,
                        "trace": trace or "",
                        "response_id": resp_id or "",
                    })

                if level in ("warn", "error", "fatal"):
                    key = f"{loc}: {msg[:100]}"
                    self.warning_groups[key] += 1
            else:
                if line.strip():
                    self.level_counts["info"] += 1
        else:
            m = MAIN_LOG_RE.match(line)
            if m:
                full_ts, lvl, body = m.groups()
                ts = full_ts[5:19]
                level = lvl.lower()
                if level == "warning":
                    level = "warn"
                msg = body
                self.level_counts[level] += 1

                if "Update for version" in msg:
                    vm = re.search(r"version\s+([0-9]+\.[0-9]+\.[0-9]+)", msg)
                    if vm:
                        self.meta["app_version"] = vm.group(1)
                if "Loading Hub window URL:" in msg:
                    pm = re.search(r":(\d+)/", msg)
                    if pm:
                        self.meta["hub_port"] = int(pm.group(1))
                if level in ("warn", "error", "fatal"):
                    norm = re.sub(r"\s+", " ", msg)[:90]
                    self.warning_groups[norm] += 1
            else:
                # Stack continuation lines in main.log
                if line.strip():
                    level = "trace"

        if QUOTA_RE.search(msg) and "Checking for update" not in msg and "streamGenerateContent" not in msg and "Up to date" not in msg:
            self.quota_events.append({"ts": ts, "source": self.source, "level": level, "msg": msg[:200]})

        return {
            "source": self.source,
            "ts": ts,
            "level": level,
            "component": component,
            "msg": msg[:400],
        }

    def poll(self) -> int:
        """Read any newly appended bytes. Returns number of new lines parsed."""
        if not self.path.exists():
            return 0
        try:
            st = self.path.stat()
        except OSError:
            return 0

        if st.st_size < self.offset:
            # File truncated / rotated (e.g. language_server restart)
            self.offset = 0
            self.buffer = ""
            self.reset_count += 1
            self._clear_session_stats()

        self.last_mtime = st.st_mtime
        self.last_size = st.st_size
        if st.st_size == self.offset:
            return 0

        # Cap initial huge read to last 512 KB so startup is instant
        if self.offset == 0 and st.st_size > 512 * 1024:
            self.offset = st.st_size - 512 * 1024

        try:
            with self.path.open("r", encoding="utf-8", errors="replace") as f:
                f.seek(self.offset)
                chunk = f.read()
                self.offset = f.tell()
        except OSError:
            return 0

        if not chunk:
            return 0

        data = self.buffer + chunk
        lines = data.splitlines(keepends=True)
        if lines and not (lines[-1].endswith("\n") or lines[-1].endswith("\r")):
            self.buffer = lines.pop()
        else:
            self.buffer = ""

        added = 0
        for raw in lines:
            if not raw.strip():
                continue
            ev = self._parse_line(raw)
            if ev["level"] != "trace":
                self.events.append(ev)
            added += 1
        return added


class AntigravityMonitor:
    """Thread-safe incremental telemetry monitor for Antigravity."""

    def __init__(self, paths: Optional[Dict[str, Path]] = None, weights_path: Optional[Path] = None):
        self.paths = paths or default_paths()
        self.weights_path = weights_path or (Path(__file__).resolve().parent / "cost_weights.json")
        self.lock = threading.RLock()
        self.weights: Dict[str, Any] = self._load_weights()
        self.conversations: Dict[str, Dict[str, Any]] = {}
        self._file_sigs: Dict[str, Tuple[int, int]] = {}  # cid -> (size, mtime_ns)
        self.db_meta: Dict[str, Dict[str, Any]] = {}
        self._db_sig: Tuple[int, int] = (0, 0)
        self.ls_tailer = LogTailer(self.paths["ls_log"], "ls", max_lines=500)
        self.main_tailer = LogTailer(self.paths["main_log"], "main", max_lines=300)
        self.version = 0
        self.last_refresh_ts = 0.0
        self.last_refresh_ms = 0.0

    def _load_weights(self) -> Dict[str, Any]:
        if self.weights_path.exists():
            try:
                raw = json.loads(self.weights_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return _sanitize_weights(raw)
            except (OSError, json.JSONDecodeError):
                pass
        return _copy_default_weights(DEFAULT_PRESET_KEY)

    def _save_weights(self) -> None:
        try:
            tmp = self.weights_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.weights, indent=2), encoding="utf-8")
            tmp.replace(self.weights_path)
        except OSError:
            pass

    def get_weights(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "weights": json.loads(json.dumps(self.weights)),
                "presets": {
                    k: {"label": v["label"], "description": v["description"], "unit_label": v["unit_label"], "families": v["families"]}
                    for k, v in DEFAULT_WEIGHT_PRESETS.items()
                },
                "is_estimate": True,
                "note": "API-equivalent estimates using published Google Gemini Paid-Tier Global API rates ($/1M tokens, Dec 2026) — not your Antigravity subscription bill. Excludes explicit cache-storage fees ($0.50/1M tok-hr thru Dec 31, 2026).",
            }

    def update_weights(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            preset = payload.get("preset")
            if preset in DEFAULT_WEIGHT_PRESETS and "families" not in payload:
                next_cfg = _copy_default_weights(preset)
                if "budgets" in payload:
                    next_cfg["budgets"] = payload["budgets"]
                if "unit_label" in payload:
                    next_cfg["unit_label"] = payload["unit_label"]
                self.weights = _sanitize_weights(next_cfg)
            else:
                merged = json.loads(json.dumps(self.weights))
                for k in ("preset", "unit_label", "families", "overrides", "budgets"):
                    if k in payload:
                        merged[k] = payload[k]
                if "preset" not in payload:
                    merged["preset"] = "custom"
                self.weights = _sanitize_weights(merged)
            self._save_weights()
            self.version += 1
            return self.get_weights()

    def reset_weights(self) -> Dict[str, Any]:
        with self.lock:
            self.weights = _copy_default_weights(DEFAULT_PRESET_KEY)
            if self.weights_path.exists():
                try:
                    self.weights_path.unlink()
                except OSError:
                    pass
            self.version += 1
            return self.get_weights()

    def _model_rates(self, model: str) -> Dict[str, float]:
        if model and model in self.weights.get("overrides", {}):
            return self.weights["overrides"][model]
        fam = model_family(model) if model else "unknown"
        fams = self.weights["families"]
        return fams.get(fam, fams.get("unknown", {"in": 1.0, "cac": 0.1, "out": 4.0}))

    def _step_cost(self, model: str, inp: int, cac: int, out: int) -> Tuple[float, float, float, float]:
        """Return (in_units, cac_units, out_units, saved_units_vs_uncached)."""
        r = self._model_rates(model)
        in_u = (inp / 1_000_000.0) * r["in"]
        cac_u = (cac / 1_000_000.0) * r["cac"]
        out_u = (out / 1_000_000.0) * r["out"]
        saved_u = max(0.0, (cac / 1_000_000.0) * (r["in"] - r["cac"]))
        return in_u, cac_u, out_u, saved_u

    def _refresh_db(self) -> bool:
        db_path = self.paths["db_path"]
        if not db_path.exists():
            return False
        try:
            st = db_path.stat()
            wal = Path(str(db_path) + "-wal")
            wal_m = wal.stat().st_mtime_ns if wal.exists() else 0
            sig = (st.st_size, st.st_mtime_ns ^ wal_m)
        except OSError:
            return False
        if sig == self._db_sig:
            return False

        try:
            uri = f"file:{db_path.as_posix()}?mode=ro"
            con = sqlite3.connect(uri, uri=True, timeout=1.5)
            rows = con.execute(
                "SELECT conversation_id, title, step_count, last_modified_time, "
                "parent_conversation_id, nesting_depth, status, killed, workspace_uris "
                "FROM conversation_summaries"
            ).fetchall()
            con.close()
        except sqlite3.Error:
            return False

        meta: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            meta[r[0]] = {
                "title": r[1] or "",
                "db_step_count": r[2] or 0,
                "last_modified_time": r[3] or "",
                "parent_id": r[4] or "",
                "nesting_depth": int(r[5] or 0),
                "status": r[6] or "",
                "killed": bool(r[7]),
                "workspace_uris": r[8] or "",
            }
        self.db_meta = meta
        self._db_sig = sig
        return True

    def _refresh_transcripts(self) -> int:
        brain_dir = self.paths["brain_dir"]
        if not brain_dir.is_dir():
            return 0
        updated = 0
        try:
            entries = list(brain_dir.iterdir())
        except OSError:
            return 0

        for entry in entries:
            if not entry.is_dir() or entry.name == "tempmediaStorage":
                continue
            cid = entry.name
            tpath = entry / ".system_generated" / "logs" / "transcript.jsonl"
            if not tpath.exists():
                continue
            try:
                st = tpath.stat()
            except OSError:
                continue
            sig = (st.st_size, st.st_mtime_ns)
            if self._file_sigs.get(cid) == sig:
                continue

            raw_steps: List[Dict[str, Any]] = []
            try:
                with tpath.open("r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            raw_steps.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
            except OSError:
                continue

            media_count, media_bytes = _scan_media(entry)
            parsed = _parse_conversation_steps(
                cid, raw_steps, st.st_mtime, st.st_size, media_count, media_bytes
            )
            self.conversations[cid] = parsed
            self._file_sigs[cid] = sig
            updated += 1

        return updated

    def refresh(self) -> Dict[str, Any]:
        """Run one incremental refresh cycle across DB, transcripts, and logs."""
        t0 = time.perf_counter()
        with self.lock:
            db_changed = self._refresh_db()
            tx_updated = self._refresh_transcripts()
            ls_added = self.ls_tailer.poll()
            main_added = self.main_tailer.poll()
            changed = db_changed or tx_updated > 0 or ls_added > 0 or main_added > 0
            if changed:
                self.version += 1
            self.last_refresh_ts = time.time()
            self.last_refresh_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {
                "version": self.version,
                "changed": changed,
                "db_changed": db_changed,
                "transcripts_updated": tx_updated,
                "ls_lines": ls_added,
                "main_lines": main_added,
                "refresh_ms": self.last_refresh_ms,
            }

    def _crashes_summary(self) -> Dict[str, Any]:
        cdir = self.paths["crashes_dir"]
        if not cdir.is_dir():
            return {"total": 0, "nonzero": 0, "files": []}
        files = []
        nonzero = 0
        try:
            for e in cdir.iterdir():
                if e.is_file():
                    sz = e.stat().st_size
                    if sz > 0:
                        nonzero += 1
                    files.append({"name": e.name, "size": sz, "mtime": e.stat().st_mtime})
        except OSError:
            pass
        files.sort(key=lambda x: x["mtime"], reverse=True)
        return {"total": len(files), "nonzero": nonzero, "files": files[:10]}

    def _daemon_summary(self) -> Dict[str, Any]:
        ddir = self.paths["daemon_dir"]
        if not ddir.is_dir():
            return {"latest": None, "count": 0}
        try:
            files = sorted(
                (e for e in ddir.iterdir() if e.is_file() and e.name.endswith(".json")),
                key=lambda x: x.stat().st_mtime,
                reverse=True,
            )
            latest = None
            if files:
                try:
                    data = json.loads(files[0].read_text(encoding="utf-8", errors="replace"))
                    latest = {
                        "file": files[0].name,
                        "mtime": files[0].stat().st_mtime,
                        "port": data.get("port") or data.get("httpPort"),
                        "pid": data.get("pid"),
                        "version": data.get("version"),
                    }
                except (OSError, json.JSONDecodeError):
                    latest = {"file": files[0].name, "mtime": files[0].stat().st_mtime}
            return {"latest": latest, "count": len(files)}
        except OSError:
            return {"latest": None, "count": 0}

    def _handoff_advice(self, conv: Dict[str, Any], now: float) -> Tuple[str, str]:
        """Classify a conversation's cache warmth and handoff recommendation."""
        last_ts = conv["last_model_ts"] or conv["last_ts"] or conv["mtime"]
        idle_s = max(0.0, now - last_ts)
        ctx = conv["last_ctx"]
        if ctx >= 150000 and idle_s > 1800:
            return "stale-bloated", "Handoff to fresh chat (cold & >150k)"
        if idle_s > 1800:
            return "cold", "Cache likely expired (>30m idle)"
        if ctx >= 150000 and idle_s > 1200:
            return "cooling-bloated", "Consider /compact or handoff"
        if ctx >= 200000:
            return "bloated", "Heavy ctx (>200k): solo or handoff"
        if idle_s <= 300:
            return "warm", "Cache warm (<5m idle)"
        if idle_s <= 1200:
            return "cooling", "Cache cooling (5–20m idle)"
        return "at-risk", "Cache at risk (20–30m idle)"

    def get_metrics(self, window: str = "all", exclude_subagents: bool = False) -> Dict[str, Any]:
        """Compute full aggregated diagnostic & performance snapshot."""
        now = time.time()
        win_s = WINDOW_SECONDS.get(window, None)
        cutoff = (now - win_s) if win_s else None

        with self.lock:
            total_in = 0
            total_cac = 0
            total_out = 0
            total_cost_in = 0.0
            total_cost_cac = 0.0
            total_cost_out = 0.0
            total_cost_saved = 0.0
            rolling_5h_cost = 0.0
            rolling_5h_steps = 0
            rolling_5h_in = 0
            rolling_5h_cac = 0
            rolling_7d_cost = 0.0
            rolling_7d_steps = 0
            cutoff_5h = now - 5 * 3600
            cutoff_7d = now - 7 * 86400
            total_model_steps = 0
            total_tagged_steps = 0
            orch_convs = 0
            solo_convs = 0
            subagent_convs = 0
            total_handoffs = 0
            short_handoffs = 0
            total_plan_reviews = 0
            plan_gen_s = 0.0
            plan_ep_gen_s = 0.0
            exec_gen_s = 0.0

            causes = defaultdict(lambda: {"in": 0, "n": 0, "cost_in": 0.0})
            ttl_buckets = [
                {"label": label, "lo": lo, "hi": hi, "n": 0, "in": 0, "cac": 0, "zero_cac": 0, "hit80": 0}
                for label, lo, hi in TTL_BUCKETS
            ]
            pair_stats = defaultdict(lambda: {
                "convs": set(), "handoffs": 0, "short": 0, "reviews": 0,
                "exec_steps": [], "plan_lats": [], "step1_lats": [],
                "step1_in": 0, "step1_cac": 0, "step1_n": 0, "step1_cost_in": 0.0,
            })

            model_stats = defaultdict(lambda: {
                "steps": 0, "convs": set(), "role_counts": Counter(),
                "in": 0, "cac": 0, "out": 0,
                "cost_in": 0.0, "cost_cac": 0.0, "cost_out": 0.0, "cost_saved": 0.0,
                "lats": [], "ep_lats": [], "outs": [], "ep_outs": [], "tps": [],
                "sw_in": 0, "sw_cac": 0, "sw_n": 0,
                "sm_in": 0, "sm_cac": 0, "sm_n": 0,
                "handoffs": 0, "tool_res": 0, "step_err": 0, "cmd_fail": 0, "edit_err": 0,
                "first_h_n": 0, "first_h_zero": 0, "first_h_in": 0, "first_h_cac": 0,
                "later_h_n": 0, "later_h_zero": 0, "later_h_in": 0, "later_h_cac": 0,
            })

            conv_rows: List[Dict[str, Any]] = []
            recent_reviews: List[Dict[str, Any]] = []
            active_cid = ""
            active_mtime = 0.0
            hourly_activity = Counter()
            daily_tokens = defaultdict(lambda: {"in": 0, "cac": 0, "out": 0, "steps": 0, "cost": 0.0})

            for cid, c in self.conversations.items():
                if c["mtime"] > active_mtime:
                    active_mtime = c["mtime"]
                    active_cid = cid

                meta = self.db_meta.get(cid, {})
                depth = meta.get("nesting_depth", 0)
                is_sub = depth > 0 or bool(meta.get("parent_id"))
                if exclude_subagents and is_sub:
                    continue

                # Rolling 5h / 7d quota burn (independent of selected display window)
                for s in c["steps"]:
                    ts_e = s["ts_epoch"]
                    if ts_e is not None and ts_e >= cutoff_7d:
                        ci, cc, co, _ = self._step_cost(s["model"], s["in"], s["cac"], s["out"])
                        sc = ci + cc + co
                        rolling_7d_cost += sc
                        rolling_7d_steps += 1
                        if ts_e >= cutoff_5h:
                            rolling_5h_cost += sc
                            rolling_5h_steps += 1
                            rolling_5h_in += s["in"]
                            rolling_5h_cac += s["cac"]

                # Window filter on step timestamps
                steps = [
                    s for s in c["steps"]
                    if cutoff is None or (s["ts_epoch"] is not None and s["ts_epoch"] >= cutoff)
                ]
                if cutoff is not None and not steps:
                    continue

                if c["is_orch"]:
                    orch_convs += 1
                elif is_sub:
                    subagent_convs += 1
                else:
                    solo_convs += 1

                c_in = sum(s["in"] for s in steps)
                c_cac = sum(s["cac"] for s in steps)
                c_out = sum(s["out"] for s in steps)
                c_cost_total = 0.0
                c_cost_saved = 0.0
                total_in += c_in
                total_cac += c_cac
                total_out += c_out
                total_model_steps += len(steps)

                for s in steps:
                    m = s["model"]
                    ci, cc, co, csaved = self._step_cost(m, s["in"], s["cac"], s["out"])
                    total_cost_in += ci
                    total_cost_cac += cc
                    total_cost_out += co
                    total_cost_saved += csaved
                    c_cost_total += ci + cc + co
                    c_cost_saved += csaved

                    if m:
                        total_tagged_steps += 1
                    cause = s["cause"]
                    if cause != "legacy_untagged":
                        causes[cause]["in"] += s["in"]
                        causes[cause]["n"] += 1
                        causes[cause]["cost_in"] += ci

                    # Daily bucket
                    if s["ts"]:
                        day = s["ts"][:10]
                        daily_tokens[day]["in"] += s["in"]
                        daily_tokens[day]["cac"] += s["cac"]
                        daily_tokens[day]["out"] += s["out"]
                        daily_tokens[day]["steps"] += 1
                        daily_tokens[day]["cost"] += ci + cc + co
                        if len(s["ts"]) >= 13:
                            hourly_activity[s["ts"][:13]] += 1

                    # Empirical TTL curve: same model, ctx >= 30k, known gap
                    if (
                        m
                        and s["prev_model"] == m
                        and s["ctx"] >= 30000
                        and s["gap_s"] is not None
                    ):
                        gap = s["gap_s"]
                        for b in ttl_buckets:
                            if b["lo"] <= gap < b["hi"]:
                                b["n"] += 1
                                b["in"] += s["in"]
                                b["cac"] += s["cac"]
                                if s["cac"] == 0:
                                    b["zero_cac"] += 1
                                if s["hit"] is not None and s["hit"] >= 80.0:
                                    b["hit80"] += 1
                                break

                    # Time split (in orchestrator convs)
                    if c["is_orch"] and s["lat_s"] is not None:
                        if s["phase"] == "plan":
                            plan_gen_s += s["lat_s"]
                            if s["is_ep"]:
                                plan_ep_gen_s += s["lat_s"]
                        else:
                            exec_gen_s += s["lat_s"]

                    if m:
                        ms = model_stats[m]
                        ms["steps"] += 1
                        ms["convs"].add(cid)
                        ms["role_counts"][s["phase"] if c["is_orch"] else "solo"] += 1
                        ms["in"] += s["in"]
                        ms["cac"] += s["cac"]
                        ms["out"] += s["out"]
                        ms["cost_in"] += ci
                        ms["cost_cac"] += cc
                        ms["cost_out"] += co
                        ms["cost_saved"] += csaved
                        ms["outs"].append(s["out"])
                        if s["lat_s"] is not None:
                            ms["lats"].append(s["lat_s"])
                            if s["lat_s"] > 0 and s["out"] > 0:
                                ms["tps"].append(s["out"] / s["lat_s"])
                        if s["is_ep"]:
                            ms["handoffs"] += 1
                            ms["ep_outs"].append(s["out"])
                            if s["lat_s"] is not None:
                                ms["ep_lats"].append(s["lat_s"])
                        if s["gap_s"] is not None and s["gap_s"] <= 120.0 and s["prev_model"]:
                            if s["switch"]:
                                ms["sw_n"] += 1
                                ms["sw_in"] += s["in"]
                                ms["sw_cac"] += s["cac"]
                            else:
                                ms["sm_n"] += 1
                                ms["sm_in"] += s["in"]
                                ms["sm_cac"] += s["cac"]
                        ms["tool_res"] += len(s["tools"])
                        ms["step_err"] += s["tool_err"]
                        ms["cmd_fail"] += s["cmd_fail"]
                        ms["edit_err"] += s["edit_err"]

                # Handoffs inside window
                for h in c["handoffs"]:
                    if cutoff is not None and (h["ts_epoch"] is None or h["ts_epoch"] < cutoff):
                        continue
                    total_handoffs += 1
                    if h["exec_steps"] <= 2:
                        short_handoffs += 1
                    em = h["exec_model"]
                    pm = h["plan_model"]
                    if pm and em:
                        ps = pair_stats[(pm, em)]
                        ps["convs"].add(cid)
                        ps["handoffs"] += 1
                        if h["exec_steps"] <= 2:
                            ps["short"] += 1
                        if h["had_review"]:
                            ps["reviews"] += 1
                        ps["exec_steps"].append(h["exec_steps"])
                        if h["plan_lat"] is not None:
                            ps["plan_lats"].append(h["plan_lat"])
                        if h["first_step_lat"] is not None:
                            ps["step1_lats"].append(h["first_step_lat"])
                        if h["first_step_gap"] is not None and h["first_step_gap"] <= 120.0:
                            ps["step1_n"] += 1
                            ps["step1_in"] += h["first_step_in"]
                            ps["step1_cac"] += h["first_step_cac"]
                            s1_ci, _, _, _ = self._step_cost(em, h["first_step_in"], 0, 0)
                            ps["step1_cost_in"] += s1_ci
                    if em and h["first_step_gap"] is not None and h["first_step_gap"] <= 120.0:
                        ms = model_stats[em]
                        if h["is_first_in_conv"]:
                            ms["first_h_n"] += 1
                            ms["first_h_in"] += h["first_step_in"]
                            ms["first_h_cac"] += h["first_step_cac"]
                            if h["first_step_cac"] == 0:
                                ms["first_h_zero"] += 1
                        else:
                            ms["later_h_n"] += 1
                            ms["later_h_in"] += h["first_step_in"]
                            ms["later_h_cac"] += h["first_step_cac"]
                            if h["first_step_cac"] == 0:
                                ms["later_h_zero"] += 1

                for pr in c["plan_reviews"]:
                    if cutoff is not None and (pr["ts_epoch"] is None or pr["ts_epoch"] < cutoff):
                        continue
                    total_plan_reviews += 1
                    recent_reviews.append({
                        **pr,
                        "title": meta.get("title") or cid[:8],
                    })

                c_prompt = c_in + c_cac
                c_hit = (c_cac / c_prompt * 100.0) if c_prompt > 0 else None
                last_ts = c["last_model_ts"] or c["last_ts"] or c["mtime"]
                idle_s = max(0.0, now - last_ts)
                advice_key, advice_label = self._handoff_advice(c, now)
                conv_rows.append({
                    "cid": cid,
                    "short_id": cid[:8],
                    "title": meta.get("title") or "(untitled)",
                    "status": meta.get("status") or "",
                    "mode": "orch" if c["is_orch"] else ("subagent" if is_sub else "solo"),
                    "depth": depth,
                    "parent_id": (meta.get("parent_id") or "")[:8],
                    "mtime": c["mtime"],
                    "last_ts": (steps[-1]["ts"] if steps else ""),
                    "idle_s": round(idle_s, 1),
                    "model_steps": len(steps),
                    "user_turns": c["user_turns"],
                    "handoffs": sum(1 for h in c["handoffs"] if cutoff is None or (h["ts_epoch"] and h["ts_epoch"] >= cutoff)),
                    "plan_reviews": sum(1 for pr in c["plan_reviews"] if cutoff is None or (pr["ts_epoch"] and pr["ts_epoch"] >= cutoff)),
                    "first_ctx": c["first_ctx"],
                    "last_ctx": c["last_ctx"],
                    "peak_ctx": c["peak_ctx"],
                    "total_in": c_in,
                    "total_cac": c_cac,
                    "total_out": c_out,
                    "est_cost": round(c_cost_total, 2),
                    "est_cost_saved": round(c_cost_saved, 2),
                    "hit_pct": round(c_hit, 1) if c_hit is not None else None,
                    "last_model": pretty_model(c["last_model"]),
                    "last_model_raw": c["last_model"],
                    "models": [pretty_model(m) for m, _ in sorted(c["model_counts"].items(), key=lambda x: -x[1])[:4]],
                    "step_err": c["tool_step_errors"],
                    "cmd_fail": c["cmd_nonzero"],
                    "media_count": c["media_count"],
                    "media_mb": round(c["media_bytes"] / (1024 * 1024), 2),
                    "advice_key": advice_key,
                    "advice_label": advice_label,
                    "file_kb": round(c["file_size"] / 1024.0, 1),
                })

            conv_rows.sort(key=lambda r: r["mtime"], reverse=True)
            recent_reviews.sort(key=lambda r: r["ts"], reverse=True)

            # Format attribution
            total_attr_in = sum(v["in"] for v in causes.values())
            total_attr_cost = sum(v["cost_in"] for v in causes.values())
            attribution = []
            labels = {
                "model_switch_<=5m": "Model switch (≤5m)",
                "same_model_<=5m_normal_growth": "Warm growth (same model, ≤5m)",
                "same_model_idle>5m": "Idle gap >5m (same model)",
                "model_switch_and_idle>5m": "Model switch + idle >5m",
                "same_model_<=5m_partial_evict": "Prefix-only / partial miss (≤5m)",
                "same_model_<=5m_full_evict": "Full cache eviction (≤5m, 0 hit)",
                "first_step_of_conv": "New conversation 1st turn",
            }
            for key, vals in sorted(causes.items(), key=lambda x: -x[1]["in"]):
                attribution.append({
                    "key": key,
                    "label": labels.get(key, key),
                    "tokens": vals["in"],
                    "count": vals["n"],
                    "avg": round(vals["in"] / vals["n"]) if vals["n"] else 0,
                    "share_pct": round(vals["in"] / total_attr_in * 100.0, 1) if total_attr_in else 0.0,
                    "est_cost": round(vals["cost_in"], 2),
                    "cost_share_pct": round(vals["cost_in"] / total_attr_cost * 100.0, 1) if total_attr_cost else 0.0,
                })

            # Format TTL curve
            ttl_curve = []
            for b in ttl_buckets:
                tot = b["in"] + b["cac"]
                ttl_curve.append({
                    "label": b["label"],
                    "n": b["n"],
                    "hit_pct": round(b["cac"] / tot * 100.0, 1) if tot > 0 else None,
                    "zero_cac_pct": round(b["zero_cac"] / b["n"] * 100.0, 1) if b["n"] else None,
                    "hit80_pct": round(b["hit80"] / b["n"] * 100.0, 1) if b["n"] else None,
                    "avg_uncached": round(b["in"] / b["n"]) if b["n"] else 0,
                })

            total_cost_all = total_cost_in + total_cost_cac + total_cost_out
            # Format per-model stats
            models_out = []
            for m, ms in sorted(model_stats.items(), key=lambda x: -x[1]["steps"]):
                tot = ms["in"] + ms["cac"]
                sw_tot = ms["sw_in"] + ms["sw_cac"]
                sm_tot = ms["sm_in"] + ms["sm_cac"]
                fh_tot = ms["first_h_in"] + ms["first_h_cac"]
                lh_tot = ms["later_h_in"] + ms["later_h_cac"]
                dominant_role = ms["role_counts"].most_common(1)[0][0] if ms["role_counts"] else "solo"
                m_cost = ms["cost_in"] + ms["cost_cac"] + ms["cost_out"]
                rates = self._model_rates(m)
                models_out.append({
                    "model": m,
                    "label": pretty_model(m),
                    "family": model_family(m),
                    "effort": reasoning_effort(m),
                    "role": dominant_role,
                    "rates": rates,
                    "convs": len(ms["convs"]),
                    "steps": ms["steps"],
                    "handoffs": ms["handoffs"],
                    "in": ms["in"],
                    "cac": ms["cac"],
                    "out": ms["out"],
                    "est_cost": round(m_cost, 2),
                    "est_cost_in": round(ms["cost_in"], 2),
                    "est_cost_cac": round(ms["cost_cac"], 2),
                    "est_cost_out": round(ms["cost_out"], 2),
                    "est_cost_saved": round(ms["cost_saved"], 2),
                    "cost_share_pct": round(m_cost / total_cost_all * 100.0, 1) if total_cost_all > 0 else 0.0,
                    "cost_per_step": round(m_cost / ms["steps"], 3) if ms["steps"] else 0.0,
                    "hit_pct": round(ms["cac"] / tot * 100.0, 1) if tot > 0 else None,
                    "sw_n": ms["sw_n"],
                    "sw_hit_pct": round(ms["sw_cac"] / sw_tot * 100.0, 1) if sw_tot > 0 else None,
                    "sw_avg_in": round(ms["sw_in"] / ms["sw_n"]) if ms["sw_n"] else 0,
                    "sm_n": ms["sm_n"],
                    "sm_hit_pct": round(ms["sm_cac"] / sm_tot * 100.0, 1) if sm_tot > 0 else None,
                    "sm_avg_in": round(ms["sm_in"] / ms["sm_n"]) if ms["sm_n"] else 0,
                    "first_h_n": ms["first_h_n"],
                    "first_h_zero": ms["first_h_zero"],
                    "first_h_hit_pct": round(ms["first_h_cac"] / fh_tot * 100.0, 1) if fh_tot > 0 else None,
                    "later_h_n": ms["later_h_n"],
                    "later_h_zero": ms["later_h_zero"],
                    "later_h_hit_pct": round(ms["later_h_cac"] / lh_tot * 100.0, 1) if lh_tot > 0 else None,
                    "lat_med": round(median(ms["lats"]), 1),
                    "lat_p75": round(percentile(ms["lats"], 0.75), 1),
                    "lat_p90": round(percentile(ms["lats"], 0.90), 1),
                    "lat_n": len(ms["lats"]),
                    "ep_lat_med": round(median(ms["ep_lats"]), 1),
                    "ep_lat_p90": round(percentile(ms["ep_lats"], 0.90), 1),
                    "ep_out_avg": round(sum(ms["ep_outs"]) / len(ms["ep_outs"])) if ms["ep_outs"] else 0,
                    "out_med": round(median(ms["outs"])),
                    "out_avg": round(sum(ms["outs"]) / len(ms["outs"])) if ms["outs"] else 0,
                    "out_p90": round(percentile(ms["outs"], 0.90)),
                    "tps_med": round(median(ms["tps"]), 1),
                    "tool_res": ms["tool_res"],
                    "step_err": ms["step_err"],
                    "step_err_pct": round(ms["step_err"] / ms["tool_res"] * 100.0, 2) if ms["tool_res"] else 0.0,
                    "cmd_fail": ms["cmd_fail"],
                    "cmd_fail_pct": round(ms["cmd_fail"] / ms["tool_res"] * 100.0, 1) if ms["tool_res"] else 0.0,
                    "edit_err": ms["edit_err"],
                })

            # Format planner -> executor pairings
            pairings_out = []
            for (pm, em), ps in sorted(pair_stats.items(), key=lambda x: -x[1]["handoffs"]):
                s1_tot = ps["step1_in"] + ps["step1_cac"]
                pairings_out.append({
                    "plan_model": pm,
                    "plan_label": pretty_model(pm),
                    "exec_model": em,
                    "exec_label": pretty_model(em),
                    "convs": len(ps["convs"]),
                    "handoffs": ps["handoffs"],
                    "short": ps["short"],
                    "short_pct": round(ps["short"] / ps["handoffs"] * 100.0, 1) if ps["handoffs"] else 0.0,
                    "reviews": ps["reviews"],
                    "review_pct": round(ps["reviews"] / ps["handoffs"] * 100.0, 1) if ps["handoffs"] else 0.0,
                    "exec_steps_med": round(median(ps["exec_steps"]), 1),
                    "exec_steps_avg": round(sum(ps["exec_steps"]) / len(ps["exec_steps"]), 1) if ps["exec_steps"] else 0.0,
                    "plan_lat_med": round(median(ps["plan_lats"]), 1),
                    "step1_lat_med": round(median(ps["step1_lats"]), 1),
                    "step1_hit_pct": round(ps["step1_cac"] / s1_tot * 100.0, 1) if s1_tot else None,
                    "step1_in_avg": round(ps["step1_in"] / ps["step1_n"]) if ps["step1_n"] else 0,
                    "step1_cost_avg": round(ps["step1_cost_in"] / ps["step1_n"], 3) if ps["step1_n"] else 0.0,
                })

            # Reasoning effort comparison (for families with >= 2 tiers or notable volume)
            effort_order = {"low": 0, "medium": 1, "high": 2, "xhigh": 3, "other": 4}
            reasoning_summary = []
            for fam in ("neon", "hydrogen", "helium", "carbon"):
                fam_models = [x for x in models_out if x["family"] == fam and x["effort"] != "other" and x["steps"] > 0]
                fam_models.sort(key=lambda x: effort_order.get(x["effort"], 9))
                for xm in fam_models:
                    reasoning_summary.append({
                        "family": fam,
                        "effort": xm["effort"],
                        "label": xm["label"],
                        "role": xm["role"],
                        "convs": xm["convs"],
                        "steps": xm["steps"],
                        "handoffs": xm["handoffs"],
                        "lat_med": xm["lat_med"],
                        "lat_p90": xm["lat_p90"],
                        "ep_lat_med": xm["ep_lat_med"],
                        "out_avg": xm["out_avg"],
                        "cmd_fail_pct": xm["cmd_fail_pct"],
                        "cost_per_step": xm["cost_per_step"],
                        "hit_pct": xm["hit_pct"],
                    })

            total_prompt = total_in + total_cac
            overall_hit = (total_cac / total_prompt * 100.0) if total_prompt > 0 else None
            total_gen_s = plan_gen_s + exec_gen_s

            # Daily trend sorted chronologically (last 21 days with activity)
            daily_trend = [
                {
                    "date": day,
                    "in": v["in"],
                    "cac": v["cac"],
                    "out": v["out"],
                    "steps": v["steps"],
                    "est_cost": round(v["cost"], 2),
                    "hit_pct": round(v["cac"] / (v["in"] + v["cac"]) * 100.0, 1) if (v["in"] + v["cac"]) else None,
                }
                for day, v in sorted(daily_tokens.items())[-21:]
            ]

            # Dynamic insights
            insights = self._build_insights(
                overall_hit=overall_hit,
                total_in=total_in,
                attribution=attribution,
                short_handoffs=short_handoffs,
                total_handoffs=total_handoffs,
                plan_ep_gen_s=plan_ep_gen_s,
                total_gen_s=total_gen_s,
                models_out=models_out,
                crashes=self._crashes_summary(),
                quota_count=len(self.ls_tailer.quota_events),
                conv_rows=conv_rows,
            )

            health = {
                "ls_meta": dict(self.ls_tailer.meta),
                "main_meta": dict(self.main_tailer.meta),
                "ls_size": self.ls_tailer.last_size,
                "ls_resets": self.ls_tailer.reset_count,
                "ls_levels": dict(self.ls_tailer.level_counts),
                "main_levels": dict(self.main_tailer.level_counts),
                "endpoints": dict(self.ls_tailer.endpoint_counts.most_common(10)),
                "top_ls_warnings": [
                    {"msg": k, "count": v}
                    for k, v in self.ls_tailer.warning_groups.most_common(10)
                ],
                "top_main_warnings": [
                    {"msg": k, "count": v}
                    for k, v in self.main_tailer.warning_groups.most_common(10)
                ],
                "latency_breakdowns": list(reversed(list(self.ls_tailer.latency_breakdowns)))[:40],
                "recent_traces": list(reversed(list(self.ls_tailer.recent_traces)))[:25],
                "quota_events": list(reversed(list(self.ls_tailer.quota_events)))[:20],
                "crashes": self._crashes_summary(),
                "daemon": self._daemon_summary(),
            }

            return {
                "version": self.version,
                "generated_at": now,
                "window": window,
                "exclude_subagents": exclude_subagents,
                "refresh_ms": self.last_refresh_ms,
                "active_cid": active_cid,
                "summary": {
                    "conversations_total": len(conv_rows),
                    "conversations_returned": min(len(conv_rows), 250),
                    "conversations_all": len(self.conversations),
                    "orch_convs": orch_convs,
                    "solo_convs": solo_convs,
                    "subagent_convs": subagent_convs,
                    "model_steps": total_model_steps,
                    "tagged_steps": total_tagged_steps,
                    "total_prompt_tokens": total_prompt,
                    "total_in_tokens": total_in,
                    "total_cache_read_tokens": total_cac,
                    "total_out_tokens": total_out,
                    "overall_hit_pct": round(overall_hit, 1) if overall_hit is not None else None,
                    "est_cost_total": round(total_cost_all, 2),
                    "est_cost_in": round(total_cost_in, 2),
                    "est_cost_cac": round(total_cost_cac, 2),
                    "est_cost_out": round(total_cost_out, 2),
                    "est_cost_saved": round(total_cost_saved, 2),
                    "est_cost_without_cache": round(total_cost_all + total_cost_saved, 2),
                    "cache_savings_pct": round(total_cost_saved / (total_cost_all + total_cost_saved) * 100.0, 1) if (total_cost_all + total_cost_saved) > 0 else 0.0,
                    "unit_label": self.weights["unit_label"],
                    "total_handoffs": total_handoffs,
                    "short_handoffs": short_handoffs,
                    "short_handoff_pct": round(short_handoffs / total_handoffs * 100.0, 1) if total_handoffs else 0.0,
                    "total_plan_reviews": total_plan_reviews,
                    "plan_gen_min": round(plan_gen_s / 60.0, 1),
                    "plan_ep_gen_min": round(plan_ep_gen_s / 60.0, 1),
                    "exec_gen_min": round(exec_gen_s / 60.0, 1),
                    "plan_share_pct": round(plan_gen_s / total_gen_s * 100.0, 1) if total_gen_s else 0.0,
                    "ep_share_of_total_pct": round(plan_ep_gen_s / total_gen_s * 100.0, 1) if total_gen_s else 0.0,
                },
                "attribution": attribution,
                "ttl_curve": ttl_curve,
                "daily_trend": daily_trend,
                "models": models_out,
                "reasoning_summary": reasoning_summary,
                "pairings": pairings_out,
                "plan_reviews": recent_reviews[:50],
                "conversations": conv_rows[:250],
                "insights": insights,
                "quota": {
                    "unit_label": self.weights["unit_label"],
                    "preset": self.weights["preset"],
                    "is_estimate": True,
                    "rolling_5h": {
                        "est_cost": round(rolling_5h_cost, 2),
                        "steps": rolling_5h_steps,
                        "in_tokens": rolling_5h_in,
                        "cac_tokens": rolling_5h_cac,
                        "budget": self.weights["budgets"].get("h5"),
                        "budget_pct": round(rolling_5h_cost / self.weights["budgets"]["h5"] * 100.0, 1) if self.weights["budgets"].get("h5") else None,
                    },
                    "rolling_7d": {
                        "est_cost": round(rolling_7d_cost, 2),
                        "steps": rolling_7d_steps,
                        "budget": self.weights["budgets"].get("d7"),
                        "budget_pct": round(rolling_7d_cost / self.weights["budgets"]["d7"] * 100.0, 1) if self.weights["budgets"].get("d7") else None,
                    },
                },
                "health": health,
            }

    def _build_insights(
        self,
        overall_hit: Optional[float],
        total_in: int,
        attribution: List[Dict[str, Any]],
        short_handoffs: int,
        total_handoffs: int,
        plan_ep_gen_s: float,
        total_gen_s: float,
        models_out: List[Dict[str, Any]],
        crashes: Dict[str, Any],
        quota_count: int,
        conv_rows: List[Dict[str, Any]],
    ) -> List[Dict[str, str]]:
        out: List[Dict[str, str]] = []
        if crashes.get("nonzero", 0) > 0:
            out.append({
                "level": "error",
                "title": f"{crashes['nonzero']} non-empty crash log(s) detected",
                "detail": "Check Logs & Health tab for recent crash file details.",
            })
        if quota_count > 0:
            out.append({
                "level": "warn",
                "title": f"{quota_count} quota / rate-limit event(s) in current LS log",
                "detail": "Check Logs & Health tab for 429 or RESOURCE_EXHAUSTED lines.",
            })

        sw = next((a for a in attribution if a["key"] == "model_switch_<=5m"), None)
        sw_idle = next((a for a in attribution if a["key"] == "model_switch_and_idle>5m"), None)
        sw_share = (sw["share_pct"] if sw else 0.0) + (sw_idle["share_pct"] if sw_idle else 0.0)
        if sw_share >= 20.0:
            out.append({
                "level": "warn",
                "title": f"Model switching drives {sw_share:.1f}% of uncached input tokens",
                "detail": "Cross-model handoffs trigger cold prefills. Prefer solo execution for long (>150k) threads or batch more steps per handoff.",
            })

        if total_handoffs >= 10 and (short_handoffs / total_handoffs) >= 0.10:
            out.append({
                "level": "info",
                "title": f"{short_handoffs}/{total_handoffs} ({short_handoffs/total_handoffs*100:.1f}%) handoffs ran ≤2 executor steps",
                "detail": "Short handoffs pay full cold-prefill and plan-writing overhead for minimal execution work.",
            })

        if total_gen_s > 60 and (plan_ep_gen_s / total_gen_s) >= 0.10:
            out.append({
                "level": "info",
                "title": f"exit_plan_mode consumes {plan_ep_gen_s/total_gen_s*100:.1f}% of model generation time",
                "detail": f"{plan_ep_gen_s/60:.1f} min spent writing handoff plans; keep iterative plans concise.",
            })

        stale_bloated = [c for c in conv_rows if c["advice_key"] == "stale-bloated"]
        if stale_bloated:
            top = stale_bloated[0]
            out.append({
                "level": "info",
                "title": f"{len(stale_bloated)} stale >150k thread(s) — hand off instead of resuming",
                "detail": f"Example: {top['short_id']} ({top['title'][:36]}) is {top['last_ctx']:,} tok & idle.",
            })

        # Fastest executor check
        execs = [m for m in models_out if m["role"] == "exec" and m["lat_n"] >= 10]
        if execs:
            fastest = min(execs, key=lambda x: x["lat_med"])
            out.append({
                "level": "good",
                "title": f"Fastest executor: {fastest['label']} ({fastest['lat_med']}s med, {fastest['cmd_fail_pct']}% non-zero cmd)",
                "detail": f"{fastest['steps']} steps across {fastest['convs']} conv(s); same-model cache hit {fastest['sm_hit_pct']}%.",
            })

        if overall_hit is not None and not out:
            out.append({
                "level": "good",
                "title": f"Healthy cache hit rate ({overall_hit:.1f}%)",
                "detail": f"{total_in:,} uncached tokens across {len(conv_rows)} conversations.",
            })
        return out

    def get_conversation(self, cid: str) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self.lock:
            target = None
            if cid == "latest" or not cid:
                if self.conversations:
                    target = max(self.conversations.values(), key=lambda c: c["mtime"])
            elif cid in self.conversations:
                target = self.conversations[cid]
            else:
                matches = [c for k, c in self.conversations.items() if k.startswith(cid)]
                if matches:
                    target = max(matches, key=lambda c: c["mtime"])

            if not target:
                return None

            meta = self.db_meta.get(target["cid"], {})
            last_ts = target["last_model_ts"] or target["last_ts"] or target["mtime"]
            idle_s = max(0.0, now - last_ts)
            advice_key, advice_label = self._handoff_advice(target, now)

            # Parent / child subagent links
            parent_id = meta.get("parent_id") or ""
            parent_info = None
            if parent_id:
                pm = self.db_meta.get(parent_id, {})
                parent_info = {
                    "cid": parent_id,
                    "short_id": parent_id[:8],
                    "title": pm.get("title") or parent_id[:8],
                }
            children = []
            for other_cid, om in self.db_meta.items():
                if om.get("parent_id") == target["cid"] and other_cid in self.conversations:
                    oc = self.conversations[other_cid]
                    children.append({
                        "cid": other_cid,
                        "short_id": other_cid[:8],
                        "title": om.get("title") or "(subagent)",
                        "steps": oc["model_steps"],
                        "last_ctx": oc["last_ctx"],
                    })
            children.sort(key=lambda x: x["steps"], reverse=True)

            # Top context jumps
            top_jumps = sorted(
                (
                    {
                        "step": s["step"],
                        "delta_ctx": s["delta_ctx"],
                        "ctx": s["ctx"],
                        "tools": s["tools"][:3],
                        "badge": s["badge"],
                    }
                    for s in target["steps"]
                    if s["delta_ctx"] >= 10000 and s["cause"] != "first_step_of_conv"
                ),
                key=lambda x: -x["delta_ctx"],
            )[:5]

            # Warmth estimation based on empirical TTL windows
            if idle_s <= 60:
                warmth = {"label": "Hot", "pct": 95, "zone": "good"}
            elif idle_s <= 300:
                warmth = {"label": "Warm", "pct": 89, "zone": "good"}
            elif idle_s <= 1200:
                warmth = {"label": "Cooling", "pct": 78, "zone": "warn"}
            elif idle_s <= 1800:
                warmth = {"label": "At Risk", "pct": 60, "zone": "warn"}
            elif idle_s <= 3600:
                warmth = {"label": "Likely Cold", "pct": 14, "zone": "bad"}
            else:
                warmth = {"label": "Expired", "pct": 3, "zone": "bad"}

            steps_out = []
            c_cost_in = 0.0
            c_cost_cac = 0.0
            c_cost_out = 0.0
            c_cost_saved = 0.0
            for s in target["steps"]:
                ci, cc, co, csaved = self._step_cost(s["model"], s["in"], s["cac"], s["out"])
                c_cost_in += ci
                c_cost_cac += cc
                c_cost_out += co
                c_cost_saved += csaved
                steps_out.append({
                    **s,
                    "model_label": pretty_model(s["model"]),
                    "prev_model_label": pretty_model(s["prev_model"]) if s["prev_model"] else "",
                    "est_cost": round(ci + cc + co, 4),
                    "est_cost_saved": round(csaved, 4),
                })

            return {
                "cid": target["cid"],
                "short_id": target["cid"][:8],
                "title": meta.get("title") or "(untitled)",
                "mode": "orch" if target["is_orch"] else ("subagent" if meta.get("nesting_depth", 0) > 0 else "solo"),
                "mtime": target["mtime"],
                "idle_s": round(idle_s, 1),
                "warmth": warmth,
                "advice_key": advice_key,
                "advice_label": advice_label,
                "summary": {
                    "model_steps": target["model_steps"],
                    "user_turns": target["user_turns"],
                    "handoffs": len(target["handoffs"]),
                    "plan_reviews": len(target["plan_reviews"]),
                    "total_in": target["total_in"],
                    "total_cac": target["total_cac"],
                    "total_out": target["total_out"],
                    "est_cost": round(c_cost_in + c_cost_cac + c_cost_out, 3),
                    "est_cost_in": round(c_cost_in, 3),
                    "est_cost_cac": round(c_cost_cac, 3),
                    "est_cost_out": round(c_cost_out, 3),
                    "est_cost_saved": round(c_cost_saved, 3),
                    "unit_label": self.weights["unit_label"],
                    "overall_hit": target["overall_hit"],
                    "first_ctx": target["first_ctx"],
                    "last_ctx": target["last_ctx"],
                    "peak_ctx": target["peak_ctx"],
                    "last_model": pretty_model(target["last_model"]),
                    "media_count": target["media_count"],
                    "media_mb": round(target["media_bytes"] / (1024 * 1024), 2),
                    "tool_results": target["tool_results"],
                    "step_err": target["tool_step_errors"],
                    "cmd_fail": target["cmd_nonzero"],
                    "edit_err": target["edit_errors"],
                    "plan_mode_refusals": target["plan_mode_refusals"],
                    "error_messages": target["error_messages"],
                    "checkpoints": target["checkpoints"],
                    "file_kb": round(target["file_size"] / 1024.0, 1),
                },
                "settings_changes": target["settings_changes"],
                "plan_reviews": target["plan_reviews"],
                "parent": parent_info,
                "children": children[:20],
                "top_jumps": top_jumps,
                "steps": steps_out,
            }

    def build_handoff_prompt(self, cid: str, max_chars: int = 14000) -> Optional[Dict[str, Any]]:
        """Extract a compact handoff prompt (user + final assistant replies only) from transcript.jsonl."""
        with self.lock:
            target = None
            if cid == "latest" or not cid:
                if self.conversations:
                    target = max(self.conversations.values(), key=lambda c: c["mtime"])
            elif cid in self.conversations:
                target = self.conversations[cid]
            else:
                matches = [c for k, c in self.conversations.items() if k.startswith(cid)]
                if matches:
                    target = max(matches, key=lambda c: c["mtime"])
            if not target:
                return None

            full_cid = target["cid"]
            meta = self.db_meta.get(full_cid, {})
            tpath = self.paths["brain_dir"] / full_cid / ".system_generated" / "logs" / "transcript.jsonl"
            file_bytes = target["file_size"]
            last_ctx = target["last_ctx"]
            media_count = target["media_count"]
            media_mb = round(target["media_bytes"] / (1024 * 1024), 2)
            title = meta.get("title") or "(untitled)"
            last_model = pretty_model(target["last_model"])
            last_ts = target["steps"][-1]["ts"] if target["steps"] else ""

        turns: List[Tuple[str, str]] = []
        if tpath.exists():
            try:
                with tpath.open("r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        stype = obj.get("type")
                        content = obj.get("content")
                        if not isinstance(content, str) or not content.strip():
                            continue
                        if stype == "USER_INPUT":
                            m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.S)
                            cleaned = m.group(1).strip() if m else re.sub(
                                r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</\1>", "", content, flags=re.S
                            ).strip()
                            if cleaned:
                                turns.append(("User", cleaned))
                        elif stype == "PLANNER_RESPONSE" and not obj.get("tool_calls"):
                            turns.append(("Assistant", content.strip()))
            except OSError:
                pass

        # Assemble markdown keeping first user request + most recent turns within max_chars
        header = (
            f"# Handoff from Conversation `{full_cid[:8]}`\n"
            f"- **Title**: {title}\n"
            f"- **Full ID**: `{full_cid}`\n"
            f"- **Last active**: {last_ts or 'unknown'} | **Last model**: {last_model}\n"
            f"- **Prior context**: {last_ctx:,} tokens ({len(turns)} text turns)"
        )
        if media_count:
            header += f"\n- **Note**: Original thread had **{media_count} uploaded file(s)** ({media_mb} MB) not included in text."
        header += (
            "\n\nPlease review this compact summary and continue from the latest state. "
            "If you need exact tool outputs from a specific earlier step, read "
            f"`~/.gemini/antigravity/brain/{full_cid}/.system_generated/logs/transcript.jsonl` selectively.\n"
        )

        budget = max(2000, max_chars - len(header) - 200)
        selected: List[Tuple[str, str]] = []
        used = 0
        # Always prioritize recent turns backwards
        for role, text in reversed(turns):
            snippet = text if len(text) <= 2200 else text[:2200] + "\n...[truncated]..."
            block_len = len(snippet) + 24
            if used + block_len > budget and selected:
                break
            selected.append((role, snippet))
            used += block_len
        selected.reverse()

        omitted = len(turns) - len(selected)
        body_parts = ["\n## Key Conversation Turns"]
        if omitted > 0:
            body_parts.append(f"*(Omitted {omitted} older turn(s) to stay compact.)*")
            if turns and turns[0][0] == "User" and selected and selected[0][1] != turns[0][1][:2200]:
                first_txt = turns[0][1][:800] + ("..." if len(turns[0][1]) > 800 else "")
                body_parts.append(f"\n### Original Request (User)\n{first_txt}")
        for role, text in selected:
            body_parts.append(f"\n### {role}\n{text}")

        prompt_text = header + "\n".join(body_parts)
        est_tok = max(1, len(prompt_text) // 4)
        raw_est_tok = max(1, file_bytes // 4)
        baseline = last_ctx if last_ctx > 0 else raw_est_tok
        reduction_pct = round((1.0 - est_tok / baseline) * 100.0, 1) if baseline > 0 else 0.0
        # Estimate cold-prefill quota units saved on the next turn if resuming with the last model
        with self.lock:
            resume_in_u, _, _, _ = self._step_cost(target["last_model"], baseline, 0, 0)
            handoff_in_u, _, _, _ = self._step_cost(target["last_model"], est_tok, 0, 0)
            unit_label = self.weights["unit_label"]

        return {
            "cid": full_cid,
            "short_id": full_cid[:8],
            "title": title,
            "prompt": prompt_text,
            "chars": len(prompt_text),
            "handoff_est_tokens": est_tok,
            "raw_tx_est_tokens": raw_est_tok,
            "last_ctx": last_ctx,
            "reduction_vs_ctx_pct": reduction_pct,
            "est_prefill_units_saved": round(max(0.0, resume_in_u - handoff_in_u), 3),
            "unit_label": unit_label,
            "turns_total": len(turns),
            "turns_included": len(selected),
            "turns_omitted": omitted,
            "media_count": media_count,
            "media_mb": media_mb,
        }

    def export_conversation_csv(self, cid: str) -> Optional[str]:
        import csv
        import io

        conv = self.get_conversation(cid)
        if not conv:
            return None
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "step", "timestamp", "phase", "model", "ctx", "delta_ctx",
            "input_tokens", "cache_read_tokens", "output_tokens", "est_cost_units", "hit_pct",
            "gap_s", "lat_s", "cause", "badge", "is_exit_plan", "tools",
            "tool_err", "cmd_fail", "edit_err",
        ])
        for s in conv["steps"]:
            writer.writerow([
                s["step"], s["ts"], s["phase"], s["model"], s["ctx"], s["delta_ctx"],
                s["in"], s["cac"], s["out"], s["est_cost"], s["hit"] if s["hit"] is not None else "",
                s["gap_s"] if s["gap_s"] is not None else "",
                s["lat_s"] if s["lat_s"] is not None else "",
                s["cause"], s["badge"], int(s["is_ep"]), "|".join(s["tools"]),
                s["tool_err"], s["cmd_fail"], s["edit_err"],
            ])
        return buf.getvalue()

    def get_logs(self, source: str = "all", level: str = "all", q: str = "", limit: int = 150) -> List[Dict[str, Any]]:
        with self.lock:
            items: List[Dict[str, Any]] = []
            if source in ("all", "ls"):
                items.extend(self.ls_tailer.events)
            if source in ("all", "main"):
                items.extend(self.main_tailer.events)

            if level == "warn":
                items = [e for e in items if e["level"] in ("warn", "error", "fatal")]
            elif level == "error":
                items = [e for e in items if e["level"] in ("error", "fatal")]

            if q:
                ql = q.lower()
                items = [e for e in items if ql in e["msg"].lower() or ql in e["component"].lower()]

            # Sort roughly newest first if mixing sources (keep append order per source)
            if source == "all":
                items.sort(key=lambda e: e["ts"], reverse=True)
            else:
                items = list(reversed(items))
            return items[:max(1, min(500, limit))]
