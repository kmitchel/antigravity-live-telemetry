"""Incremental, restart-safe, secret-redacted log tailer for Antigravity logs."""

from __future__ import annotations

import datetime as dt
import re
from collections import Counter, deque
from pathlib import Path
from typing import Any, Dict, Optional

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
HTTP_TRACE_RE = re.compile(r"URL:\s+(\S+)")
QUOTA_RE = re.compile(r"\b(429|resource_exhausted|quota\s+exceeded|rate\s*limit)\b", re.I)

INITIAL_TAIL_BYTES = 512 * 1024
HEADER_SCAN_BYTES = 16 * 1024


def redact(text: str) -> str:
    """Redact URL/auth tokens from log lines."""
    if not text:
        return text
    return TOKEN_REDACT_RE.sub(
        lambda m: (m.group(1) or m.group(2) or m.group(3)) + "REDACTED", text
    )


def _glog_epoch(mm: int, dd: int, hms: str, ref_mtime: Optional[float]) -> float:
    ref = dt.datetime.fromtimestamp(ref_mtime) if ref_mtime else dt.datetime.now()
    year = ref.year
    if ref.month == 1 and mm == 12:
        year -= 1
    elif ref.month == 12 and mm == 1:
        year += 1
    try:
        return dt.datetime.strptime(f"{year}-{mm:02d}-{dd:02d} {hms[:15]}", "%Y-%m-%d %H:%M:%S.%f").timestamp()
    except ValueError:
        return ref_mtime or 0.0


def _main_epoch(full_ts: str, fallback: float) -> float:
    try:
        return dt.datetime.strptime(full_ts, "%Y-%m-%d %H:%M:%S.%f").timestamp()
    except ValueError:
        return fallback


class LogTailer:
    """Incremental binary-offset line tailer that handles truncation/restart cleanly."""

    def __init__(self, path: Path, source: str, max_lines: int = 400):
        self.path = path
        self.source = source
        self.max_lines = max_lines
        self.offset = 0
        self._byte_buffer = b""
        self.events: deque[Dict[str, Any]] = deque(maxlen=max_lines)
        self.reset_count = 0
        self.last_size = 0
        self.last_mtime: Optional[float] = None
        self.meta: Dict[str, Any] = {}
        self.latency_breakdowns: deque[Dict[str, Any]] = deque(maxlen=80)
        self.endpoint_counts: Counter[str] = Counter()
        self.level_counts: Counter[str] = Counter()
        self.warning_groups: Counter[str] = Counter()
        self.quota_events: deque[Dict[str, Any]] = deque(maxlen=30)
        self._last_ts_sort = 0.0
        self._seq = 0

    def _clear_session_stats(self) -> None:
        self.events.clear()
        self.latency_breakdowns.clear()
        self.endpoint_counts.clear()
        self.level_counts.clear()
        self.warning_groups.clear()
        self.quota_events.clear()
        self.meta.clear()
        self._last_ts_sort = 0.0

    def _extract_meta(self, msg: str, ts: str) -> None:
        if self.source == "ls":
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
        else:
            if "Update for version" in msg:
                vm = re.search(r"version\s+([0-9]+\.[0-9]+\.[0-9]+)", msg)
                if vm:
                    self.meta["app_version"] = vm.group(1)
            if "Loading Hub window URL:" in msg:
                pm = re.search(r":(\d+)/", msg)
                if pm:
                    self.meta["hub_port"] = int(pm.group(1))

    def _scan_header_meta(self, header_bytes: bytes) -> None:
        """Preserve startup pid/version/port when skipping past an initial >512 KB backlog."""
        for raw in header_bytes.decode("utf-8", errors="replace").splitlines():
            line = redact(raw)
            if self.source == "ls":
                m = GLOG_RE.match(line)
                if m:
                    _, mm, dd, hms, _, _, body = m.groups()
                    self._extract_meta(body, f"{mm}-{dd} {hms[:8]}")
            else:
                m = MAIN_LOG_RE.match(line)
                if m:
                    full_ts, _, body = m.groups()
                    self._extract_meta(body, full_ts[5:19])

    def _parse_line(self, raw: str) -> Dict[str, Any]:
        line = redact(raw.rstrip("\r\n"))
        level = "info"
        ts = ""
        ts_sort = self._last_ts_sort
        component = ""
        msg = line

        if self.source == "ls":
            m = GLOG_RE.match(line)
            if m:
                sev, mm, dd, hms, _, loc, body = m.groups()
                level = {"I": "info", "W": "warn", "E": "error", "F": "fatal"}.get(sev, "info")
                ts = f"{mm}-{dd} {hms[:8]}"
                ts_sort = _glog_epoch(int(mm), int(dd), hms, self.last_mtime)
                self._last_ts_sort = ts_sort
                component = loc
                msg = body
                self.level_counts[level] += 1
                self._extract_meta(msg, ts)

                lm = LATENCY_MAP_RE.search(msg)
                if lm:
                    kv = dict(KV_RE.findall(lm.group(1)))
                    self.latency_breakdowns.append({
                        "ts": ts,
                        "cascade_id": kv.get("cascade_id", "")[:8],
                        "total_ms": int(kv["total_latency_ms"]) if kv.get("total_latency_ms", "").isdigit() else 0,
                        "hooks_ms": int(kv["user_prompt_submit_hooks_latency_ms"]) if kv.get("user_prompt_submit_hooks_latency_ms", "").isdigit() else 0,
                        "load_ms": int(kv["load_trajectory_latency_ms"]) if kv.get("load_trajectory_latency_ms", "").isdigit() else 0,
                        "send_ms": int(kv["cascade_send_latency_ms"]) if kv.get("cascade_send_latency_ms", "").isdigit() else 0,
                        "media_count": int(kv["media_count"]) if kv.get("media_count", "").isdigit() else 0,
                        "status": kv.get("status", ""),
                    })

                hm = HTTP_TRACE_RE.search(msg)
                if hm:
                    url = hm.group(1)
                    ep = url.split("v1internal:", 1)[-1].split("?")[0] if "v1internal:" in url else url
                    self.endpoint_counts[ep] += 1

                if level in ("warn", "error", "fatal"):
                    self.warning_groups[f"{loc}: {msg[:100]}"] += 1
            elif line.strip():
                self.level_counts["info"] += 1
        else:
            m = MAIN_LOG_RE.match(line)
            if m:
                full_ts, lvl, body = m.groups()
                ts = full_ts[5:19]
                ts_sort = _main_epoch(full_ts, self._last_ts_sort)
                self._last_ts_sort = ts_sort
                level = "warn" if lvl.lower() == "warning" else lvl.lower()
                msg = body
                self.level_counts[level] += 1
                self._extract_meta(msg, ts)

                if level in ("warn", "error", "fatal"):
                    self.warning_groups[re.sub(r"\s+", " ", msg)[:90]] += 1
            elif line.strip():
                level = "trace"

        if (
            QUOTA_RE.search(msg)
            and "Checking for update" not in msg
            and "streamGenerateContent" not in msg
            and "Up to date" not in msg
        ):
            self.quota_events.append({"ts": ts, "source": self.source, "level": level, "msg": msg[:200]})

        self._seq += 1
        return {
            "source": self.source,
            "ts": ts,
            "ts_sort": ts_sort,
            "seq": self._seq,
            "level": level,
            "component": component,
            "msg": msg[:400],
        }

    def poll(self) -> int:
        """Read newly appended bytes safely in binary mode. Returns number of lines parsed."""
        if not self.path.exists():
            return 0
        try:
            st = self.path.stat()
        except OSError:
            return 0

        if st.st_size < self.offset:
            self.offset = 0
            self._byte_buffer = b""
            self.reset_count += 1
            self._clear_session_stats()

        self.last_mtime = st.st_mtime
        self.last_size = st.st_size
        if st.st_size == self.offset:
            return 0

        try:
            with self.path.open("rb") as f:
                if self.offset == 0 and st.st_size > INITIAL_TAIL_BYTES:
                    self._scan_header_meta(f.read(HEADER_SCAN_BYTES))
                    f.seek(st.st_size - INITIAL_TAIL_BYTES)
                    f.readline()  # Discard partial line at arbitrary byte boundary
                else:
                    f.seek(self.offset)
                chunk = f.read()
                self.offset = f.tell()
        except OSError:
            return 0

        if not chunk:
            return 0

        data = self._byte_buffer + chunk
        raw_lines = data.splitlines(keepends=True)
        if raw_lines and not (raw_lines[-1].endswith(b"\n") or raw_lines[-1].endswith(b"\r")):
            self._byte_buffer = raw_lines.pop()
        else:
            self._byte_buffer = b""

        added = 0
        for raw_b in raw_lines:
            if not raw_b.strip():
                continue
            ev = self._parse_line(raw_b.decode("utf-8", errors="replace"))
            if ev["level"] != "trace":
                self.events.append(ev)
            added += 1
        return added
