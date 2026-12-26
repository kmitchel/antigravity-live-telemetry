"""Transcript JSONL parser, statistics helpers, and handoff turn extractor."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

EXIT_CODE_RE = re.compile(r"Command exited with code\s+(-?\d+)")

EDIT_TOOL_NAMES = frozenset({
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
})
EDIT_ERR_PHRASES = (
    "edit_file",
    "write_file",
    "target not found",
    "could not find target",
    "failed to edit",
    "target appears",
)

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
    mid = len(s) // 2
    return float(s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2.0)


def percentile(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(len(s) * p)))
    return float(s[idx])


def extract_plan_review_excerpt(content: str) -> str:
    body = content
    pos = body.find("<report>")
    if pos != -1:
        body = body[pos + len("<report>") :]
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


def extract_exit_code(obj: Dict[str, Any]) -> Optional[int]:
    ec = obj.get("exit_code")
    if isinstance(ec, int) and not isinstance(ec, bool):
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


def scan_media(conv_dir: Path) -> Tuple[int, int]:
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


def parse_conversation_steps(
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
    user_ts: List[Optional[float]] = []

    has_exit_plan = False
    checkpoints = 0
    tool_results = 0
    tool_step_errors = 0
    cmd_total = 0
    cmd_nonzero = 0
    edit_errors = 0

    phase = "plan"
    first_ts: Optional[float] = None
    last_ts: Optional[float] = None
    last_model_ts: Optional[float] = None
    last_model_name: Optional[str] = None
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
            user_ts.append(ts)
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
                    "excerpt": extract_plan_review_excerpt(content),
                    "outcome": "end",
                }
                plan_reviews.append(pr)
                pending_plan_review = pr
            continue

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

            lat_s: Optional[float] = None
            if idx + 1 < n and raw_steps[idx + 1].get("type") != "USER_INPUT" and ts is not None:
                t2 = parse_iso(raw_steps[idx + 1].get("created_at"))
                if t2 is not None:
                    dt_s = t2 - ts
                    if 0.0 <= dt_s <= 300.0:
                        lat_s = round(dt_s, 2)

            gap_s: Optional[float] = None
            if last_model_ts is not None and ts is not None:
                gap_s = max(0.0, ts - last_model_ts)

            is_switch = bool(last_model_name and m_name and m_name != last_model_name)
            hit_rate = (cac_i / ctx) if ctx > 0 else None

            if not m_name:
                cause, badge = "legacy_untagged", "LEGACY"
            elif last_model_name is None:
                cause, badge = "first_step_of_conv", "NEW"
            elif is_switch:
                if gap_s is not None and gap_s > 300:
                    cause, badge = "model_switch_and_idle>5m", "SW+IDLE"
                else:
                    cause, badge = "model_switch_<=5m", "SWITCH"
            else:
                if gap_s is not None and gap_s > 300:
                    cause, badge = "same_model_idle>5m", "IDLE>5m"
                elif last_model_ctx >= 30000 and cac_i == 0:
                    cause, badge = "same_model_<=5m_full_evict", "EVICT"
                elif last_model_ctx >= 30000 and cac_i < last_model_ctx * 0.5:
                    cause, badge = "same_model_<=5m_partial_evict", "PREFIX"
                else:
                    cause, badge = "same_model_<=5m_normal_growth", "WARM"

            if pending_plan_review is not None:
                if is_ep:
                    pending_plan_review["outcome"] = "re-handed-off"
                elif tc_names:
                    pending_plan_review["outcome"] = "checked/re-planned"
                else:
                    pending_plan_review["outcome"] = "replied"
                pending_plan_review = None

            step_phase = phase
            if active_handoff is not None and step_phase == "exec":
                active_handoff["exec_steps"] += 1
                if not active_handoff["exec_model"] and m_name:
                    active_handoff["exec_model"] = m_name
                    is_first_exec = m_name not in seen_exec_models
                    seen_exec_models.add(m_name)
                    active_handoff["is_first_in_conv"] = is_first_exec
                    active_handoff["first_step_in"] = inp_i
                    active_handoff["first_step_cac"] = cac_i
                    active_handoff["first_step_gap"] = gap_s
                    active_handoff["first_step_lat"] = lat_s

            if is_ep:
                phase = "exec"
                if active_handoff is not None:
                    handoffs.append(active_handoff)
                active_handoff = {
                    "cid": cid,
                    "ts": ts_str,
                    "ts_epoch": ts,
                    "plan_model": m_name,
                    "exec_model": "",
                    "plan_lat": lat_s,
                    "exec_steps": 0,
                    "had_review": False,
                    "is_first_in_conv": False,
                    "first_step_in": 0,
                    "first_step_cac": 0,
                    "first_step_gap": None,
                    "first_step_lat": None,
                }

            steps_detail.append({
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
                "prev_model": last_model_name or "",
                "prev_ctx": last_model_ctx,
                "tool_err": 0,
                "cmd_total": 0,
                "cmd_fail": 0,
                "edit_err": 0,
            })

            if m_name:
                last_model_name = m_name
            if ts is not None:
                last_model_ts = ts
            last_model_ctx = ctx
            continue

        if stype in ("GENERIC", "RUN_COMMAND", "CODE_ACTION", "VIEW_FILE", "SEARCH_WEB", "LIST_DIRECTORY"):
            tool_results += 1
            is_err = status in ("ERROR", "INVALID")
            ec = extract_exit_code(s)
            is_cmd = (ec is not None) or (stype == "RUN_COMMAND")
            is_nonzero = ec is not None and ec != 0

            low = content.lower()
            prev_tools = steps_detail[-1]["tools"] if steps_detail else []
            had_edit_tool = any(t in EDIT_TOOL_NAMES for t in prev_tools) or stype == "CODE_ACTION"
            is_edit_err = is_err and (
                any(phrase in low for phrase in EDIT_ERR_PHRASES)
                or (had_edit_tool and ("target" in low or "replacement" in low or "mismatch" in low))
            )

            if is_err:
                tool_step_errors += 1
            if is_cmd:
                cmd_total += 1
            if is_nonzero:
                cmd_nonzero += 1
            if is_edit_err:
                edit_errors += 1

            if steps_detail:
                if is_err:
                    steps_detail[-1]["tool_err"] += 1
                if is_cmd:
                    steps_detail[-1]["cmd_total"] += 1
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
        "model_steps": len(steps_detail),
        "user_turns": len(user_ts),
        "user_ts": user_ts,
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
        "total_in": total_in,
        "total_cac": total_cac,
        "total_out": total_out,
        "overall_hit": round(overall_hit, 1) if overall_hit is not None else None,
        "tool_results": tool_results,
        "tool_step_errors": tool_step_errors,
        "cmd_total": cmd_total,
        "cmd_nonzero": cmd_nonzero,
        "edit_errors": edit_errors,
        "checkpoints": checkpoints,
        "media_count": media_count,
        "media_bytes": media_bytes,
        "steps": steps_detail,
    }


def extract_handoff_turns(tpath: Path) -> List[Tuple[str, str]]:
    """Extract only user requests and final assistant replies from transcript.jsonl."""
    turns: List[Tuple[str, str]] = []
    if not tpath.exists():
        return turns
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
                    cleaned = (
                        m.group(1).strip()
                        if m
                        else re.sub(
                            r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</\1>", "", content, flags=re.S
                        ).strip()
                    )
                    if cleaned:
                        turns.append(("User", cleaned))
                elif stype == "PLANNER_RESPONSE" and not obj.get("tool_calls"):
                    turns.append(("Assistant", content.strip()))
    except OSError:
        pass
    return turns
