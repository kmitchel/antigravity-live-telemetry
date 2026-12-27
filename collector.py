"""Incremental read-only collector and analyzer for Antigravity logs & transcripts."""

from __future__ import annotations

import copy
import csv
import io
import json
import os
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from log_tailer import LogTailer, redact
from pricing import (
    DEFAULT_PRESET_KEY,
    DEFAULT_WEIGHT_PRESETS,
    PRICING_NOTE,
    copy_default_weights,
    model_family,
    model_rates,
    pretty_model,
    reasoning_effort,
    sanitize_weights,
    step_cost,
)
from transcript_parser import (
    TTL_BUCKETS,
    extract_handoff_turns,
    median,
    parse_conversation_steps,
    percentile,
    scan_media,
)

__all__ = [
    "AntigravityMonitor",
    "DEFAULT_PRESET_KEY",
    "DEFAULT_WEIGHT_PRESETS",
    "LogTailer",
    "default_paths",
    "model_family",
    "pretty_model",
    "reasoning_effort",
    "redact",
]

WINDOW_SECONDS = {
    "24h": 86400,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
    "all": None,
}

ATTRIBUTION_LABELS = {
    "model_switch_<=5m": "Model switch (≤5m)",
    "same_model_<=5m_normal_growth": "Warm growth (same model, ≤5m)",
    "same_model_idle>5m": "Idle gap >5m (same model)",
    "model_switch_and_idle>5m": "Model switch + idle >5m",
    "same_model_<=5m_partial_evict": "Prefix-only / partial miss (≤5m)",
    "same_model_<=5m_full_evict": "Full cache eviction (≤5m, 0 hit)",
    "first_step_of_conv": "New conversation 1st turn",
}

# Conservative fallback bands used only when an empirical TTL bucket has <3 samples
_DEFAULT_WARMTH_BANDS: List[Dict[str, Any]] = [
    {"max_s": 60, "label": "Hot", "pct": 95, "zone": "good", "empirical": False},
    {"max_s": 300, "label": "Warm", "pct": 85, "zone": "good", "empirical": False},
    {"max_s": 1200, "label": "Cooling", "pct": 70, "zone": "warn", "empirical": False},
    {"max_s": 1800, "label": "At Risk", "pct": 50, "zone": "warn", "empirical": False},
    {"max_s": 3600, "label": "Likely Cold", "pct": 15, "zone": "bad", "empirical": False},
    {"max_s": None, "label": "Expired", "pct": 5, "zone": "bad", "empirical": False},
]

METRICS_CACHE_TTL_S = 5.0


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
    elif hasattr(os, "uname") and os.uname().sysname == "Darwin":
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


def _zone_for_hit(pct: float, max_s: Optional[int]) -> str:
    if pct >= 80:
        return "good"
    if pct >= 50 or (max_s is not None and max_s <= 1200 and pct >= 40):
        return "warn"
    return "bad"


def _warmth_for_idle(idle_s: float, bands: List[Dict[str, Any]]) -> Dict[str, Any]:
    for b in bands:
        if b["max_s"] is None or idle_s <= b["max_s"]:
            return {
                "label": b["label"],
                "pct": b["pct"],
                "zone": b["zone"],
                "empirical": b["empirical"],
            }
    last = bands[-1]
    return {"label": last["label"], "pct": last["pct"], "zone": last["zone"], "empirical": last["empirical"]}


class AntigravityMonitor:
    """Thread-safe incremental telemetry monitor for Antigravity."""

    def __init__(self, paths: Optional[Dict[str, Path]] = None, weights_path: Optional[Path] = None):
        self.paths = paths or default_paths()
        self.weights_path = weights_path or (Path(__file__).resolve().parent / "cost_weights.json")
        self.lock = threading.RLock()
        self.weights: Dict[str, Any] = self._load_weights()
        self.conversations: Dict[str, Dict[str, Any]] = {}
        self._file_sigs: Dict[str, Tuple[int, int]] = {}
        self.db_meta: Dict[str, Dict[str, Any]] = {}
        self._db_sig: Tuple[int, int] = (0, 0)
        self.ls_tailer = LogTailer(self.paths["ls_log"], "ls", max_lines=500)
        self.main_tailer = LogTailer(self.paths["main_log"], "main", max_lines=300)
        self.version = 0
        self.last_refresh_ts = 0.0
        self.last_refresh_ms = 0.0
        self._metrics_cache: Dict[Tuple[int, str, bool], Tuple[float, Dict[str, Any]]] = {}
        self._warmth_bands_cache: Tuple[int, List[Dict[str, Any]]] = (-1, _DEFAULT_WARMTH_BANDS)

    def _load_weights(self) -> Dict[str, Any]:
        if self.weights_path.exists():
            try:
                raw = json.loads(self.weights_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return sanitize_weights(raw)
            except (OSError, json.JSONDecodeError):
                pass
        return copy_default_weights(DEFAULT_PRESET_KEY)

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
                "weights": copy.deepcopy(self.weights),
                "presets": {
                    k: {
                        "label": v["label"],
                        "description": v["description"],
                        "unit_label": v["unit_label"],
                        "families": v["families"],
                    }
                    for k, v in DEFAULT_WEIGHT_PRESETS.items()
                },
                "is_estimate": True,
                "note": PRICING_NOTE,
            }

    def update_weights(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            preset = payload.get("preset")
            if preset in DEFAULT_WEIGHT_PRESETS and "families" not in payload:
                next_cfg = copy_default_weights(preset)
                if "budgets" in payload:
                    next_cfg["budgets"] = payload["budgets"]
                if "unit_label" in payload:
                    next_cfg["unit_label"] = payload["unit_label"]
                self.weights = sanitize_weights(next_cfg)
            else:
                merged = copy.deepcopy(self.weights)
                for k in ("preset", "unit_label", "families", "budgets"):
                    if k in payload:
                        merged[k] = payload[k]
                if "preset" not in payload:
                    merged["preset"] = "custom"
                elif preset in DEFAULT_WEIGHT_PRESETS and "families" in payload:
                    # Mark as custom if submitted family rates differ from the named preset
                    if sanitize_weights(merged)["families"] != DEFAULT_WEIGHT_PRESETS[preset]["families"]:
                        merged["preset"] = "custom"
                self.weights = sanitize_weights(merged)
            self._save_weights()
            self.version += 1
            self._metrics_cache.clear()
            return self.get_weights()

    def reset_weights(self) -> Dict[str, Any]:
        with self.lock:
            self.weights = copy_default_weights(DEFAULT_PRESET_KEY)
            if self.weights_path.exists():
                try:
                    self.weights_path.unlink()
                except OSError:
                    pass
            self.version += 1
            self._metrics_cache.clear()
            return self.get_weights()

    def _find_conversation(self, cid: str) -> Optional[Dict[str, Any]]:
        if cid == "latest" or not cid:
            return max(self.conversations.values(), key=lambda c: c["mtime"]) if self.conversations else None
        if cid in self.conversations:
            return self.conversations[cid]
        matches = [c for k, c in self.conversations.items() if k.startswith(cid)]
        return max(matches, key=lambda c: c["mtime"]) if matches else None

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

        self.db_meta = {
            r[0]: {
                "title": r[1] or "",
                "db_step_count": r[2] or 0,
                "last_modified_time": r[3] or "",
                "parent_id": r[4] or "",
                "nesting_depth": int(r[5] or 0),
                "status": r[6] or "",
                "killed": bool(r[7]),
                "workspace_uris": r[8] or "",
            }
            for r in rows
        }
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

            media_count, media_bytes = scan_media(entry)
            self.conversations[cid] = parse_conversation_steps(
                cid, raw_steps, st.st_mtime, st.st_size, media_count, media_bytes
            )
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
                self._metrics_cache.clear()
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
                    st = e.stat()
                    if st.st_size > 0:
                        nonzero += 1
                    files.append({"name": e.name, "size": st.st_size, "mtime": st.st_mtime})
        except OSError:
            pass
        files.sort(key=lambda x: x["mtime"], reverse=True)
        return {"total": len(files), "nonzero": nonzero, "files": files[:10]}

    def _compute_warmth_bands(self) -> List[Dict[str, Any]]:
        """Derive cache warmth bands from observed same-model TTL hits (ctx >= 30k)."""
        if self._warmth_bands_cache[0] == self.version:
            return self._warmth_bands_cache[1]

        band_defs = [
            (0, 60, 60, "Hot"),
            (60, 300, 300, "Warm"),
            (300, 1200, 1200, "Cooling"),
            (1200, 1800, 1800, "At Risk"),
            (1800, 3600, 3600, "Likely Cold"),
            (3600, float("inf"), None, "Expired"),
        ]
        acc = [{"in": 0, "cac": 0, "n": 0} for _ in band_defs]
        for c in self.conversations.values():
            for s in c["steps"]:
                m = s["model"]
                if m and s["prev_model"] == m and s["ctx"] >= 30000 and s["gap_s"] is not None:
                    gap = s["gap_s"]
                    for idx, (lo, hi, _, _) in enumerate(band_defs):
                        if lo <= gap < hi:
                            acc[idx]["n"] += 1
                            acc[idx]["in"] += s["in"]
                            acc[idx]["cac"] += s["cac"]
                            break

        bands: List[Dict[str, Any]] = []
        for idx, (_, _, max_s, label) in enumerate(band_defs):
            fb = _DEFAULT_WARMTH_BANDS[idx]
            tot = acc[idx]["in"] + acc[idx]["cac"]
            if acc[idx]["n"] >= 3 and tot > 0:
                pct = round(acc[idx]["cac"] / tot * 100.0)
                bands.append({
                    "max_s": max_s,
                    "label": label,
                    "pct": pct,
                    "zone": _zone_for_hit(pct, max_s),
                    "empirical": True,
                })
            else:
                bands.append(dict(fb))

        self._warmth_bands_cache = (self.version, bands)
        return bands

    def _handoff_advice(self, last_ctx: int, idle_s: float) -> Tuple[str, str]:
        if last_ctx >= 150000 and idle_s > 1800:
            return "stale-bloated", "Handoff to fresh chat (cold & >150k)"
        if idle_s > 1800:
            return "cold", "Cache likely expired (>30m idle)"
        if last_ctx >= 150000 and idle_s > 1200:
            return "cooling-bloated", "Consider /compact or handoff"
        if last_ctx >= 200000:
            return "bloated", "Heavy ctx (>200k): solo or handoff"
        if idle_s <= 300:
            return "warm", "Cache warm (<5m idle)"
        if idle_s <= 1200:
            return "cooling", "Cache cooling (5–20m idle)"
        return "at-risk", "Cache at risk (20–30m idle)"

    def get_metrics(self, window: str = "all", exclude_subagents: bool = False) -> Dict[str, Any]:
        """Compute full aggregated diagnostic & performance snapshot (cached per version)."""
        now = time.time()
        with self.lock:
            cache_key = (self.version, window, exclude_subagents)
            cached = self._metrics_cache.get(cache_key)
            if cached and (now - cached[0]) < METRICS_CACHE_TTL_S:
                return cached[1]
            snap = self._compute_metrics(now, window, exclude_subagents)
            self._metrics_cache[cache_key] = (now, snap)
            return snap

    def _compute_metrics(self, now: float, window: str, exclude_subagents: bool) -> Dict[str, Any]:
        win_s = WINDOW_SECONDS.get(window, None)
        cutoff = (now - win_s) if win_s else None
        cutoff_5h = now - 5 * 3600
        cutoff_7d = now - 7 * 86400

        total_in = total_cac = total_out = 0
        total_cost_in = total_cost_cac = total_cost_out = total_cost_saved = 0.0
        rolling_5h_cost = rolling_7d_cost = 0.0
        rolling_5h_steps = rolling_7d_steps = 0
        total_model_steps = 0
        orch_convs = solo_convs = subagent_convs = 0
        total_handoffs = short_handoffs = total_plan_reviews = 0
        plan_gen_s = plan_ep_gen_s = exec_gen_s = 0.0

        causes = defaultdict(lambda: {"in": 0, "n": 0, "cost_in": 0.0})
        ttl_buckets = [{"label": lbl, "lo": lo, "hi": hi, "n": 0, "in": 0, "cac": 0} for lbl, lo, hi in TTL_BUCKETS]
        pair_stats = defaultdict(lambda: {
            "convs": set(), "handoffs": 0, "short": 0, "reviews": 0,
            "exec_steps": [], "plan_lats": [], "step1_lats": [],
            "step1_in": 0, "step1_cac": 0, "step1_n": 0,
        })
        model_stats = defaultdict(lambda: {
            "steps": 0, "convs": set(), "role_counts": Counter(),
            "in": 0, "cac": 0, "out": 0,
            "cost_in": 0.0, "cost_cac": 0.0, "cost_out": 0.0, "cost_saved": 0.0,
            "lats": [], "ep_lats": [], "outs": [], "tps": [],
            "sw_in": 0, "sw_cac": 0, "sw_n": 0,
            "sm_in": 0, "sm_cac": 0, "sm_n": 0,
            "handoffs": 0, "tool_res": 0, "step_err": 0, "cmd_total": 0, "cmd_fail": 0, "edit_err": 0,
            "first_h_n": 0, "first_h_zero": 0, "first_h_in": 0, "first_h_cac": 0,
            "later_h_n": 0, "later_h_zero": 0, "later_h_in": 0, "later_h_cac": 0,
        })
        daily_tokens = defaultdict(lambda: {"in": 0, "cac": 0, "out": 0, "steps": 0, "cost": 0.0})
        conv_rows: List[Dict[str, Any]] = []
        recent_reviews: List[Dict[str, Any]] = []

        for cid, c in self.conversations.items():
            meta = self.db_meta.get(cid, {})
            depth = meta.get("nesting_depth", 0)
            is_sub = depth > 0 or bool(meta.get("parent_id"))
            if exclude_subagents and is_sub:
                continue

            for s in c["steps"]:
                ts_e = s["ts_epoch"]
                if ts_e is not None and ts_e >= cutoff_7d:
                    ci, cc, co, _ = step_cost(self.weights, s["model"], s["in"], s["cac"], s["out"])
                    sc = ci + cc + co
                    rolling_7d_cost += sc
                    rolling_7d_steps += 1
                    if ts_e >= cutoff_5h:
                        rolling_5h_cost += sc
                        rolling_5h_steps += 1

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

            c_in = c_cac = c_out = 0
            c_cost_total = c_cost_saved = 0.0
            c_first_ctx = c_peak_ctx = c_last_ctx = 0
            c_step_err = c_cmd_fail = 0
            c_last_model = ""
            c_models: Counter[str] = Counter()
            total_model_steps += len(steps)

            for s in steps:
                m = s["model"]
                ci, cc, co, csaved = step_cost(self.weights, m, s["in"], s["cac"], s["out"])
                c_in += s["in"]
                c_cac += s["cac"]
                c_out += s["out"]
                c_cost_total += ci + cc + co
                c_cost_saved += csaved
                c_step_err += s["tool_err"]
                c_cmd_fail += s["cmd_fail"]
                if s["ctx"] > 0 and c_first_ctx == 0:
                    c_first_ctx = s["ctx"]
                if s["ctx"] > c_peak_ctx:
                    c_peak_ctx = s["ctx"]
                c_last_ctx = s["ctx"]
                if m:
                    c_last_model = m
                    c_models[m] += 1

                total_cost_in += ci
                total_cost_cac += cc
                total_cost_out += co
                total_cost_saved += csaved

                cause = s["cause"]
                if cause != "legacy_untagged":
                    causes[cause]["in"] += s["in"]
                    causes[cause]["n"] += 1
                    causes[cause]["cost_in"] += ci

                if s["ts"]:
                    day = s["ts"][:10]
                    daily_tokens[day]["in"] += s["in"]
                    daily_tokens[day]["cac"] += s["cac"]
                    daily_tokens[day]["out"] += s["out"]
                    daily_tokens[day]["steps"] += 1
                    daily_tokens[day]["cost"] += ci + cc + co

                if m and s["prev_model"] == m and s["ctx"] >= 30000 and s["gap_s"] is not None:
                    gap = s["gap_s"]
                    for b in ttl_buckets:
                        if b["lo"] <= gap < b["hi"]:
                            b["n"] += 1
                            b["in"] += s["in"]
                            b["cac"] += s["cac"]
                            break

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
                    ms["cmd_total"] += s["cmd_total"]
                    ms["cmd_fail"] += s["cmd_fail"]
                    ms["edit_err"] += s["edit_err"]

            total_in += c_in
            total_cac += c_cac
            total_out += c_out

            win_handoffs = [h for h in c["handoffs"] if cutoff is None or (h["ts_epoch"] and h["ts_epoch"] >= cutoff)]
            for h in win_handoffs:
                total_handoffs += 1
                if h["exec_steps"] <= 2:
                    short_handoffs += 1
                em, pm = h["exec_model"], h["plan_model"]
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
                if em and h["first_step_gap"] is not None and h["first_step_gap"] <= 120.0:
                    ms = model_stats[em]
                    prefix = "first_h" if h["is_first_in_conv"] else "later_h"
                    ms[f"{prefix}_n"] += 1
                    ms[f"{prefix}_in"] += h["first_step_in"]
                    ms[f"{prefix}_cac"] += h["first_step_cac"]
                    if h["first_step_cac"] == 0:
                        ms[f"{prefix}_zero"] += 1

            win_reviews = [pr for pr in c["plan_reviews"] if cutoff is None or (pr["ts_epoch"] and pr["ts_epoch"] >= cutoff)]
            for pr in win_reviews:
                total_plan_reviews += 1
                recent_reviews.append({**pr, "title": meta.get("title") or cid[:8]})

            win_user_turns = (
                c["user_turns"]
                if cutoff is None
                else sum(1 for uts in c["user_ts"] if uts is not None and uts >= cutoff)
            )
            c_prompt = c_in + c_cac
            c_hit = (c_cac / c_prompt * 100.0) if c_prompt > 0 else None
            last_ts = (steps[-1]["ts_epoch"] if steps and steps[-1]["ts_epoch"] else None) or c["last_model_ts"] or c["mtime"]
            idle_s = max(0.0, now - last_ts)
            advice_key, advice_label = self._handoff_advice(c_last_ctx, idle_s)

            conv_rows.append({
                "cid": cid,
                "short_id": cid[:8],
                "title": meta.get("title") or "(untitled)",
                "status": meta.get("status") or "",
                "mode": "orch" if c["is_orch"] else ("subagent" if is_sub else "solo"),
                "depth": depth,
                "parent_id": (meta.get("parent_id") or "")[:8],
                "mtime": c["mtime"],
                "last_ts": steps[-1]["ts"] if steps else "",
                "idle_s": round(idle_s, 1),
                "model_steps": len(steps),
                "user_turns": win_user_turns,
                "handoffs": len(win_handoffs),
                "plan_reviews": len(win_reviews),
                "first_ctx": c_first_ctx,
                "last_ctx": c_last_ctx,
                "peak_ctx": c_peak_ctx,
                "total_in": c_in,
                "total_cac": c_cac,
                "total_out": c_out,
                "est_cost": round(c_cost_total, 2),
                "est_cost_saved": round(c_cost_saved, 2),
                "hit_pct": round(c_hit, 1) if c_hit is not None else None,
                "last_model": pretty_model(c_last_model),
                "last_model_raw": c_last_model,
                "models": [pretty_model(m) for m, _ in c_models.most_common(4)],
                "step_err": c_step_err,
                "cmd_fail": c_cmd_fail,
                "media_count": c["media_count"],
                "media_mb": round(c["media_bytes"] / (1024 * 1024), 2),
                "advice_key": advice_key,
                "advice_label": advice_label,
                "file_kb": round(c["file_size"] / 1024.0, 1),
            })

        conv_rows.sort(key=lambda r: r["mtime"], reverse=True)
        recent_reviews.sort(key=lambda r: r["ts"], reverse=True)
        active_cid = conv_rows[0]["cid"] if conv_rows else ""

        total_attr_in = sum(v["in"] for v in causes.values())
        total_attr_cost = sum(v["cost_in"] for v in causes.values())
        attribution = [
            {
                "key": key,
                "label": ATTRIBUTION_LABELS.get(key, key),
                "tokens": vals["in"],
                "count": vals["n"],
                "avg": round(vals["in"] / vals["n"]) if vals["n"] else 0,
                "share_pct": round(vals["in"] / total_attr_in * 100.0, 1) if total_attr_in else 0.0,
                "est_cost": round(vals["cost_in"], 2),
                "cost_share_pct": round(vals["cost_in"] / total_attr_cost * 100.0, 1) if total_attr_cost else 0.0,
            }
            for key, vals in sorted(causes.items(), key=lambda x: -x[1]["in"])
        ]

        ttl_curve = [
            {
                "label": b["label"],
                "n": b["n"],
                "hit_pct": round(b["cac"] / (b["in"] + b["cac"]) * 100.0, 1) if (b["in"] + b["cac"]) > 0 else None,
            }
            for b in ttl_buckets
        ]

        total_cost_all = total_cost_in + total_cost_cac + total_cost_out
        models_out = self._format_models(model_stats, total_cost_all)
        pairings_out = self._format_pairings(pair_stats)
        reasoning_summary = self._format_reasoning(models_out)

        total_prompt = total_in + total_cac
        overall_hit = (total_cac / total_prompt * 100.0) if total_prompt > 0 else None
        total_gen_s = plan_gen_s + exec_gen_s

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

        crashes = self._crashes_summary()
        insights = self._build_insights(
            overall_hit=overall_hit,
            total_in=total_in,
            attribution=attribution,
            short_handoffs=short_handoffs,
            total_handoffs=total_handoffs,
            plan_ep_gen_s=plan_ep_gen_s,
            total_gen_s=total_gen_s,
            models_out=models_out,
            crashes=crashes,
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
            "top_ls_warnings": [{"msg": k, "count": v} for k, v in self.ls_tailer.warning_groups.most_common(10)],
            "top_main_warnings": [{"msg": k, "count": v} for k, v in self.main_tailer.warning_groups.most_common(10)],
            "latency_breakdowns": list(reversed(list(self.ls_tailer.latency_breakdowns)))[:40],
            "quota_events": list(reversed(list(self.ls_tailer.quota_events)))[:20],
            "crashes": crashes,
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
                "orch_convs": orch_convs,
                "solo_convs": solo_convs,
                "subagent_convs": subagent_convs,
                "model_steps": total_model_steps,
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
                "cache_savings_pct": round(total_cost_saved / (total_cost_all + total_cost_saved) * 100.0, 1)
                if (total_cost_all + total_cost_saved) > 0
                else 0.0,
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
                    "budget": self.weights["budgets"].get("h5"),
                    "budget_pct": round(rolling_5h_cost / self.weights["budgets"]["h5"] * 100.0, 1)
                    if self.weights["budgets"].get("h5")
                    else None,
                },
                "rolling_7d": {
                    "est_cost": round(rolling_7d_cost, 2),
                    "steps": rolling_7d_steps,
                    "budget": self.weights["budgets"].get("d7"),
                    "budget_pct": round(rolling_7d_cost / self.weights["budgets"]["d7"] * 100.0, 1)
                    if self.weights["budgets"].get("d7")
                    else None,
                },
            },
            "health": health,
        }

    def _format_models(self, model_stats: Dict[str, Dict[str, Any]], total_cost_all: float) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for m, ms in sorted(model_stats.items(), key=lambda x: -x[1]["steps"]):
            tot = ms["in"] + ms["cac"]
            sw_tot = ms["sw_in"] + ms["sw_cac"]
            sm_tot = ms["sm_in"] + ms["sm_cac"]
            fh_tot = ms["first_h_in"] + ms["first_h_cac"]
            lh_tot = ms["later_h_in"] + ms["later_h_cac"]
            dominant_role = ms["role_counts"].most_common(1)[0][0] if ms["role_counts"] else "solo"
            m_cost = ms["cost_in"] + ms["cost_cac"] + ms["cost_out"]
            out.append({
                "model": m,
                "label": pretty_model(m),
                "family": model_family(m),
                "effort": reasoning_effort(m),
                "role": dominant_role,
                "rates": model_rates(self.weights, m),
                "convs": len(ms["convs"]),
                "steps": ms["steps"],
                "handoffs": ms["handoffs"],
                "in": ms["in"],
                "cac": ms["cac"],
                "out": ms["out"],
                "est_cost": round(m_cost, 2),
                "est_cost_saved": round(ms["cost_saved"], 2),
                "cost_share_pct": round(m_cost / total_cost_all * 100.0, 1) if total_cost_all > 0 else 0.0,
                "cost_per_step": round(m_cost / ms["steps"], 3) if ms["steps"] else 0.0,
                "hit_pct": round(ms["cac"] / tot * 100.0, 1) if tot > 0 else None,
                "sw_n": ms["sw_n"],
                "sw_hit_pct": round(ms["sw_cac"] / sw_tot * 100.0, 1) if sw_tot > 0 else None,
                "sm_n": ms["sm_n"],
                "sm_hit_pct": round(ms["sm_cac"] / sm_tot * 100.0, 1) if sm_tot > 0 else None,
                "first_h_n": ms["first_h_n"],
                "first_h_zero": ms["first_h_zero"],
                "first_h_hit_pct": round(ms["first_h_cac"] / fh_tot * 100.0, 1) if fh_tot > 0 else None,
                "later_h_n": ms["later_h_n"],
                "later_h_zero": ms["later_h_zero"],
                "later_h_hit_pct": round(ms["later_h_cac"] / lh_tot * 100.0, 1) if lh_tot > 0 else None,
                "lat_med": round(median(ms["lats"]), 1),
                "lat_p90": round(percentile(ms["lats"], 0.90), 1),
                "lat_n": len(ms["lats"]),
                "ep_lat_med": round(median(ms["ep_lats"]), 1),
                "out_avg": round(sum(ms["outs"]) / len(ms["outs"])) if ms["outs"] else 0,
                "tps_med": round(median(ms["tps"]), 1),
                "tool_res": ms["tool_res"],
                "step_err": ms["step_err"],
                "step_err_pct": round(ms["step_err"] / ms["tool_res"] * 100.0, 2) if ms["tool_res"] else 0.0,
                "cmd_total": ms["cmd_total"],
                "cmd_fail": ms["cmd_fail"],
                "cmd_fail_pct": round(ms["cmd_fail"] / ms["cmd_total"] * 100.0, 1) if ms["cmd_total"] else None,
                "edit_err": ms["edit_err"],
            })
        return out

    def _format_pairings(self, pair_stats: Dict[Tuple[str, str], Dict[str, Any]]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for (pm, em), ps in sorted(pair_stats.items(), key=lambda x: -x[1]["handoffs"]):
            s1_tot = ps["step1_in"] + ps["step1_cac"]
            out.append({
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
            })
        return out

    def _format_reasoning(self, models_out: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        effort_order = {"low": 0, "medium": 1, "high": 2, "xhigh": 3, "other": 4}
        rows: List[Dict[str, Any]] = []
        for fam in ("neon", "hydrogen", "helium", "carbon"):
            fam_models = [x for x in models_out if x["family"] == fam and x["effort"] != "other" and x["steps"] > 0]
            fam_models.sort(key=lambda x: effort_order.get(x["effort"], 9))
            for xm in fam_models:
                rows.append({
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
                    "cmd_total": xm["cmd_total"],
                    "cost_per_step": xm["cost_per_step"],
                    "hit_pct": xm["hit_pct"],
                })
        return rows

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
                "title": f"{short_handoffs}/{total_handoffs} ({short_handoffs / total_handoffs * 100:.1f}%) handoffs ran ≤2 executor steps",
                "detail": "Short handoffs pay full cold-prefill and plan-writing overhead for minimal execution work.",
            })

        if total_gen_s > 60 and (plan_ep_gen_s / total_gen_s) >= 0.10:
            out.append({
                "level": "info",
                "title": f"exit_plan_mode consumes {plan_ep_gen_s / total_gen_s * 100:.1f}% of model generation time",
                "detail": f"{plan_ep_gen_s / 60:.1f} min spent writing handoff plans; keep iterative plans concise.",
            })

        stale_bloated = [c for c in conv_rows if c["advice_key"] == "stale-bloated"]
        if stale_bloated:
            top = stale_bloated[0]
            out.append({
                "level": "info",
                "title": f"{len(stale_bloated)} stale >150k thread(s) — hand off instead of resuming",
                "detail": f"Example: {top['short_id']} ({top['title'][:36]}) is {top['last_ctx']:,} tok & idle.",
            })

        execs = [m for m in models_out if m["role"] == "exec" and m["lat_n"] >= 10]
        if execs:
            fastest = min(execs, key=lambda x: x["lat_med"])
            cmd_str = f"{fastest['cmd_fail_pct']}% non-zero cmd" if fastest["cmd_fail_pct"] is not None else "no cmds"
            out.append({
                "level": "good",
                "title": f"Fastest executor: {fastest['label']} ({fastest['lat_med']}s med, {cmd_str})",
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
            target = self._find_conversation(cid)
            if not target:
                return None

            meta = self.db_meta.get(target["cid"], {})
            last_ts = target["last_model_ts"] or target["last_ts"] or target["mtime"]
            idle_s = max(0.0, now - last_ts)
            advice_key, advice_label = self._handoff_advice(target["last_ctx"], idle_s)
            warmth_bands = self._compute_warmth_bands()
            warmth = _warmth_for_idle(idle_s, warmth_bands)

            parent_id = meta.get("parent_id") or ""
            parent_info = None
            if parent_id:
                pm = self.db_meta.get(parent_id, {})
                parent_info = {
                    "cid": parent_id,
                    "short_id": parent_id[:8],
                    "title": pm.get("title") or parent_id[:8],
                }
            children = [
                {
                    "cid": other_cid,
                    "short_id": other_cid[:8],
                    "title": om.get("title") or "(subagent)",
                    "steps": self.conversations[other_cid]["model_steps"],
                    "last_ctx": self.conversations[other_cid]["last_ctx"],
                }
                for other_cid, om in self.db_meta.items()
                if om.get("parent_id") == target["cid"] and other_cid in self.conversations
            ]
            children.sort(key=lambda x: x["steps"], reverse=True)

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

            steps_out = []
            c_cost_in = c_cost_cac = c_cost_out = c_cost_saved = 0.0
            for s in target["steps"]:
                ci, cc, co, csaved = step_cost(self.weights, s["model"], s["in"], s["cac"], s["out"])
                c_cost_in += ci
                c_cost_cac += cc
                c_cost_out += co
                c_cost_saved += csaved
                steps_out.append({
                    **s,
                    "model_label": pretty_model(s["model"]),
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
                "warmth_bands": warmth_bands,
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
                    "cmd_total": target["cmd_total"],
                    "cmd_fail": target["cmd_nonzero"],
                    "edit_err": target["edit_errors"],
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
            target = self._find_conversation(cid)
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
            last_model_raw = target["last_model"]
            last_model = pretty_model(last_model_raw)
            last_ts = target["steps"][-1]["ts"] if target["steps"] else ""

        turns = extract_handoff_turns(tpath)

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
        with self.lock:
            resume_in_u, _, _, _ = step_cost(self.weights, last_model_raw, baseline, 0, 0)
            handoff_in_u, _, _, _ = step_cost(self.weights, last_model_raw, est_tok, 0, 0)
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
        conv = self.get_conversation(cid)
        if not conv:
            return None
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "step", "timestamp", "phase", "model", "ctx", "delta_ctx",
            "input_tokens", "cache_read_tokens", "output_tokens", "est_cost_units", "hit_pct",
            "gap_s", "lat_s", "cause", "badge", "is_exit_plan", "tools",
            "tool_err", "cmd_total", "cmd_fail", "edit_err",
        ])
        for s in conv["steps"]:
            writer.writerow([
                s["step"], s["ts"], s["phase"], s["model"], s["ctx"], s["delta_ctx"],
                s["in"], s["cac"], s["out"], s["est_cost"], s["hit"] if s["hit"] is not None else "",
                s["gap_s"] if s["gap_s"] is not None else "",
                s["lat_s"] if s["lat_s"] is not None else "",
                s["cause"], s["badge"], int(s["is_ep"]), "|".join(s["tools"]),
                s["tool_err"], s["cmd_total"], s["cmd_fail"], s["edit_err"],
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

            if source == "all":
                items.sort(key=lambda e: (e["ts_sort"], e["seq"]), reverse=True)
            else:
                items = list(reversed(items))

            return [
                {
                    "source": e["source"],
                    "ts": e["ts"],
                    "level": e["level"],
                    "component": e["component"],
                    "msg": e["msg"],
                }
                for e in items[: max(1, min(500, limit))]
            ]
