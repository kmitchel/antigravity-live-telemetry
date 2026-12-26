"""Real-time HTTP/SSE telemetry dashboard and CLI watcher for Antigravity logs."""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

from collector import AntigravityMonitor, default_paths

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


class TelemetryHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that exits cleanly even with open SSE connections."""

    daemon_threads = True
    allow_reuse_address = True


def _extract_host(host_header: str) -> str:
    h = host_header.strip().lower()
    if h.startswith("["):
        return h.split("]", 1)[0] + "]"
    return h.split(":", 1)[0]


def is_allowed_post_origin(origin: Optional[str], host_header: Optional[str]) -> bool:
    """Allow local non-browser clients (no Origin) and same-origin loopback requests only."""
    if host_header:
        if _extract_host(host_header) not in LOOPBACK_HOSTS:
            return False
    if not origin:
        return True
    try:
        parsed = urllib.parse.urlparse(origin)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if (parsed.hostname or "").lower() not in LOOPBACK_HOSTS:
        return False
    if host_header and parsed.netloc.lower() != host_header.strip().lower():
        return False
    return True


def _safe_filename_part(raw: str, fallback: str = "latest") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "", raw[:12])
    return cleaned or fallback


def run_doctor(host: str, port: int) -> int:
    import platform
    import socket

    paths = default_paths()
    print("Antigravity Live Telemetry — Environment Check")
    print(f"Python: {platform.python_version()} | OS: {platform.system()} {platform.release()}")
    print("-" * 64)
    all_ok = True
    for key in ("gemini_dir", "brain_dir", "db_path", "crashes_dir", "daemon_dir", "logs_dir", "ls_log", "main_log"):
        p = paths[key]
        exists = p.exists()
        detail = ""
        if exists and p.is_file():
            detail = f"({p.stat().st_size:,} bytes)"
        elif exists and key == "brain_dir":
            cnt = sum(1 for e in p.iterdir() if e.is_dir() and (e / ".system_generated" / "logs" / "transcript.jsonl").exists())
            detail = f"({cnt} conversations with transcript.jsonl)"
        status = "OK" if exists else "MISSING"
        if key in ("brain_dir", "logs_dir") and not exists:
            all_ok = False
        print(f"  [{status:7s}] {key:12s} {p} {detail}")

    s = socket.socket()
    try:
        s.bind((host, port))
        print(f"  [FREE   ] port         {host}:{port}")
    except OSError:
        print(f"  [IN USE ] port         {host}:{port} (already running or busy)")
    finally:
        s.close()

    weights_file = APP_DIR / "cost_weights.json"
    print(f"  [INFO   ] weights      {weights_file} ({'custom override' if weights_file.exists() else 'default Google API USD preset'})")
    print("-" * 64)
    print("Result:", "READY" if all_ok else "MISSING REQUIRED DIRECTORIES (set ANTIGRAVITY_DIR / ANTIGRAVITY_LOGS_DIR)")
    return 0 if all_ok else 1


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _fmt_dur(sec: float) -> str:
    s = int(sec)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60}s"
    h = s // 3600
    m = (s % 3600) // 60
    return f"{h}h {m}m"


def render_cli_report(monitor: AntigravityMonitor, window: str = "all", conv_id: str = "latest") -> str:
    snap = monitor.get_metrics(window=window)
    s = snap["summary"]
    h = snap["health"]
    ls = h["ls_meta"]
    conv = monitor.get_conversation(conv_id)

    lines: List[str] = []
    lines.append(f"Antigravity Live Telemetry  [window={window}]  refresh={snap['refresh_ms']}ms")
    lines.append(
        f"LS v{ls.get('version', '?')} pid={ls.get('pid', '?')} port={ls.get('port', '?')} | "
        f"Crashes: {h['crashes']['nonzero']}/{h['crashes']['total']} non-zero | "
        f"LS warns/errs: {h['ls_levels'].get('warn', 0)}/{h['ls_levels'].get('error', 0)} | "
        f"Quota events: {len(h['quota_events'])}"
    )
    lines.append("-" * 88)
    lines.append(
        f"Convs: {s['conversations_total']} (orch={s['orch_convs']}, solo={s['solo_convs']}, sub={s['subagent_convs']}) | "
        f"Steps: {s['model_steps']:,} | Handoffs: {s['total_handoffs']} (<=2 steps: {s['short_handoffs']}, {s['short_handoff_pct']}%) | "
        f"Reviews: {s['total_plan_reviews']}"
    )
    q = snap["quota"]
    ul = q["unit_label"]
    lines.append(
        f"Tokens: prompt={_fmt_tok(s['total_prompt_tokens'])} "
        f"(cache={_fmt_tok(s['total_cache_read_tokens'])}, uncached={_fmt_tok(s['total_in_tokens'])}, "
        f"out={_fmt_tok(s['total_out_tokens'])}) | Cache Hit: {s['overall_hit_pct']}%"
    )

    def _fu(v: float) -> str:
        return f"${v:,.2f}" if ul == "$" else f"{v:.2f} {ul}"

    lines.append(
        f"Est. API Cost ({q['preset']}, *equiv*): {_fu(s['est_cost_total'])} "
        f"(saved {_fu(s['est_cost_saved'])} / {s['cache_savings_pct']}% via cache) | "
        f"5h={_fu(q['rolling_5h']['est_cost'])} | 7d={_fu(q['rolling_7d']['est_cost'])}"
    )
    lines.append(
        f"Time Split (orch): plan={s['plan_gen_min']}m ({s['plan_share_pct']}%, exit_plan={s['plan_ep_gen_min']}m / {s['ep_share_of_total_pct']}%) | "
        f"exec={s['exec_gen_min']}m"
    )

    lines.append("\nUncached Token Causes:")
    for a in snap["attribution"][:6]:
        lines.append(f"  {a['label']:32s} {_fmt_tok(a['tokens']):>8s} ({a['share_pct']:5.1f}%)  n={a['count']:4d} avg={_fmt_tok(a['avg'])}")

    lines.append("\nEmpirical Cache TTL (same model, ctx>=30k):")
    ttl_parts = [f"{b['label']}:{b['hit_pct'] if b['hit_pct'] is not None else '-'}(n={b['n']})" for b in snap["ttl_curve"]]
    lines.append("  " + " | ".join(ttl_parts))

    if conv:
        cs = conv["summary"]
        lines.append(f"\nActive Conversation: {conv['short_id']} — {conv['title']} [{conv['mode']}]")
        lines.append(
            f"  Ctx: {cs['last_ctx']:,} (peak {cs['peak_ctx']:,}) | Hit: {cs['overall_hit']}% | "
            f"Idle: {_fmt_dur(conv['idle_s'])} ({conv['warmth']['label']}) | Media: {cs['media_count']} ({cs['media_mb']} MB)"
        )
        lines.append(f"  Advice: {conv['advice_label']}")
        lines.append("  Recent Steps (DeepSeek-style):")
        lines.append(f"  {'STEP':>4s} {'PHASE':5s} {'MODEL':22s} {'CTX':>7s} {'IN':>7s} {'CACHE':>7s} {'OUT':>6s} {'HIT':>6s} {'LAT':>6s} {'EVENT':7s}")
        for st in conv["steps"][-10:]:
            lat = f"{st['lat_s']:.1f}s" if st["lat_s"] is not None else "-"
            hit = f"{st['hit']:.1f}%" if st["hit"] is not None else "-"
            lines.append(
                f"  {st['step']:4d} {st['phase']:5s} {st['model_label'][:22]:22s} "
                f"{_fmt_tok(st['ctx']):>7s} {_fmt_tok(st['in']):>7s} {_fmt_tok(st['cac']):>7s} "
                f"{_fmt_tok(st['out']):>6s} {hit:>6s} {lat:>6s} {st['badge']:7s}"
            )

    if snap["insights"]:
        lines.append("\nInsights:")
        for ins in snap["insights"]:
            lines.append(f"  [{ins['level'].upper():5s}] {ins['title']}")
    return "\n".join(lines)


class SSEHub:
    """Broadcasts lightweight state notifications to connected SSE clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._seq = 0
        self._closed = False
        self._latest_payload: Dict[str, Any] = {}

    def publish(self, payload: Dict[str, Any]) -> None:
        with self._cond:
            if self._closed:
                return
            self._seq += 1
            self._latest_payload = payload
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def wait_next(self, last_seq: int, timeout: float = 15.0) -> tuple[int, Optional[Dict[str, Any]], bool]:
        """Return (seq, payload_or_None, is_closed)."""
        with self._cond:
            if not self._closed and self._seq == last_seq:
                self._cond.wait(timeout=timeout)
            if self._closed:
                return self._seq, None, True
            if self._seq == last_seq:
                return last_seq, None, False
            return self._seq, self._latest_payload, False

    @property
    def seq(self) -> int:
        with self._lock:
            return self._seq


def make_handler(monitor: AntigravityMonitor, hub: SSEHub):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, data: Any, status: int = 200) -> None:
            body = json.dumps(data, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path) -> None:
            if not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Not found")
                return
            data = path.read_bytes()
            ctype, _ = mimetypes.guess_type(str(path))
            if path.suffix == ".html":
                ctype = "text/html; charset=utf-8"
            elif path.suffix == ".js":
                ctype = "application/javascript; charset=utf-8"
            elif path.suffix == ".css":
                ctype = "text/css; charset=utf-8"
            elif path.suffix == ".svg":
                ctype = "image/svg+xml"
            self.send_response(200)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                self._send_file(STATIC_DIR / "index.html")
                return

            if path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return

            if path == "/api/health":
                self._send_json({
                    "ok": True,
                    "version": monitor.version,
                    "last_refresh_ts": monitor.last_refresh_ts,
                    "last_refresh_ms": monitor.last_refresh_ms,
                })
                return

            if path == "/api/weights":
                self._send_json(monitor.get_weights())
                return

            if path == "/api/metrics":
                window = (qs.get("window") or ["all"])[0]
                if window not in ("all", "30d", "7d", "24h"):
                    window = "all"
                excl = (qs.get("exclude_sub") or ["0"])[0] in ("1", "true", "yes")
                self._send_json(monitor.get_metrics(window=window, exclude_subagents=excl))
                return

            if path == "/api/export.json":
                window = (qs.get("window") or ["all"])[0]
                if window not in ("all", "30d", "7d", "24h"):
                    window = "all"
                excl = (qs.get("exclude_sub") or ["0"])[0] in ("1", "true", "yes")
                body = json.dumps(
                    monitor.get_metrics(window=window, exclude_subagents=excl),
                    indent=2,
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="antigravity-metrics-{window}.json"')
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return

            if path.startswith("/api/conversation/"):
                rest = urllib.parse.unquote(path[len("/api/conversation/"):]).strip("/")
                if rest.endswith("/handoff"):
                    cid = rest[:-len("/handoff")].strip("/")
                    try:
                        max_chars = int((qs.get("max_chars") or ["14000"])[0])
                    except ValueError:
                        max_chars = 14000
                    max_chars = max(3000, min(40000, max_chars))
                    ho = monitor.build_handoff_prompt(cid or "latest", max_chars=max_chars)
                    if ho is None:
                        self._send_json({"error": "Conversation not found"}, status=404)
                    else:
                        self._send_json(ho)
                    return

                if rest.endswith("/export.csv"):
                    cid = rest[:-len("/export.csv")].strip("/")
                    csv_text = monitor.export_conversation_csv(cid or "latest")
                    if csv_text is None:
                        self._send_json({"error": "Conversation not found"}, status=404)
                    else:
                        body = csv_text.encode("utf-8")
                        safe_id = _safe_filename_part(cid or "latest")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/csv; charset=utf-8")
                        self.send_header("Content-Disposition", f'attachment; filename="antigravity-{safe_id}-steps.csv"')
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(body)
                    return

                conv = monitor.get_conversation(rest or "latest")
                if conv is None:
                    self._send_json({"error": "Conversation not found"}, status=404)
                else:
                    self._send_json(conv)
                return

            if path == "/api/logs":
                source = (qs.get("source") or ["all"])[0]
                level = (qs.get("level") or ["all"])[0]
                q = (qs.get("q") or [""])[0]
                try:
                    limit = int((qs.get("limit") or ["150"])[0])
                except ValueError:
                    limit = 150
                self._send_json({
                    "logs": monitor.get_logs(source=source, level=level, q=q, limit=limit),
                    "ls_levels": dict(monitor.ls_tailer.level_counts),
                    "main_levels": dict(monitor.main_tailer.level_counts),
                })
                return

            if path == "/api/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                self.close_connection = True

                last_seq = hub.seq
                try:
                    init_msg = json.dumps({"version": monitor.version, "ts": time.time(), "init": True})
                    self.wfile.write(f"event: tick\ndata: {init_msg}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while not hub.closed:
                        new_seq, payload, is_closed = hub.wait_next(last_seq, timeout=15.0)
                        if is_closed:
                            break
                        if payload is None:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                        else:
                            last_seq = new_seq
                            data = json.dumps(payload, separators=(",", ":"))
                            self.wfile.write(f"event: tick\ndata: {data}\n\n".encode("utf-8"))
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return
                return

            candidate = (STATIC_DIR / path.lstrip("/")).resolve()
            if candidate.is_file() and STATIC_DIR.resolve() in candidate.parents:
                self._send_file(candidate)
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Not found")

        def do_POST(self) -> None:
            if not is_allowed_post_origin(self.headers.get("Origin"), self.headers.get("Host")):
                self._send_json({"error": "Cross-origin POST rejected"}, status=403)
                return

            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path == "/api/refresh":
                res = monitor.refresh()
                hub.publish({
                    "version": res["version"],
                    "changed": res["changed"],
                    "refresh_ms": res["refresh_ms"],
                    "ts": time.time(),
                })
                self._send_json(res)
                return

            if path == "/api/weights/reset":
                res = monitor.reset_weights()
                hub.publish({"version": monitor.version, "changed": True, "ts": time.time()})
                self._send_json(res)
                return

            if path == "/api/weights":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._send_json({"error": "Invalid Content-Length"}, status=400)
                    return
                if length <= 0 or length > 32768:
                    self._send_json({"error": "Body size out of range (1..32768 bytes)"}, status=400)
                    return
                try:
                    raw = self.rfile.read(length)
                    payload = json.loads(raw.decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("JSON object required")
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                    self._send_json({"error": f"Invalid JSON: {exc}"}, status=400)
                    return
                res = monitor.update_weights(payload)
                hub.publish({"version": monitor.version, "changed": True, "ts": time.time()})
                self._send_json(res)
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    return Handler


def start_watcher(
    monitor: AntigravityMonitor,
    hub: SSEHub,
    interval: float,
    stop_event: threading.Event,
) -> threading.Thread:
    def _loop() -> None:
        while not stop_event.wait(interval):
            try:
                res = monitor.refresh()
                if res["changed"]:
                    hub.publish({
                        "version": res["version"],
                        "changed": True,
                        "tx_updated": res["transcripts_updated"],
                        "ls_lines": res["ls_lines"],
                        "main_lines": res["main_lines"],
                        "refresh_ms": res["refresh_ms"],
                        "ts": time.time(),
                    })
            except Exception:
                # Never crash background polling on transient file locks
                pass

    t = threading.Thread(target=_loop, name="ag-log-watcher", daemon=True)
    t.start()
    return t


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Live diagnostic & performance monitor for Antigravity logs.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="HTTP port (default: 8765)")
    parser.add_argument("--interval", type=float, default=1.0, help="Poll interval in seconds (default: 1.0)")
    parser.add_argument("--open", action="store_true", help="Open dashboard in default browser")
    parser.add_argument("--once", action="store_true", help="Print one-shot CLI telemetry summary and exit")
    parser.add_argument("--watch", action="store_true", help="Live terminal dashboard mode")
    parser.add_argument("--doctor", action="store_true", help="Check discovered Antigravity log paths and port status")
    parser.add_argument("--json", action="store_true", help="With --once, emit JSON snapshot")
    parser.add_argument("--window", choices=["all", "30d", "7d", "24h"], default="all", help="Time window for CLI mode")
    parser.add_argument("--conv", default="latest", help="Conversation ID (or prefix / 'latest') for CLI mode")
    args = parser.parse_args(argv)

    if args.doctor:
        return run_doctor(args.host, args.port)

    monitor = AntigravityMonitor()
    monitor.refresh()

    if args.once:
        if args.json:
            print(json.dumps(monitor.get_metrics(window=args.window), indent=2))
        else:
            print(render_cli_report(monitor, window=args.window, conv_id=args.conv))
        return 0

    if args.watch:
        try:
            while True:
                os.system("cls" if os.name == "nt" else "clear")
                print(render_cli_report(monitor, window=args.window, conv_id=args.conv))
                print(f"\n[Watching every {args.interval}s — Ctrl+C to exit]")
                time.sleep(max(0.5, args.interval))
                monitor.refresh()
        except KeyboardInterrupt:
            return 0

    hub = SSEHub()
    stop_event = threading.Event()
    start_watcher(monitor, hub, max(0.5, args.interval), stop_event)

    server = TelemetryHTTPServer((args.host, args.port), make_handler(monitor, hub))
    url = f"http://{args.host}:{args.port}"
    print(f"Antigravity Monitor running at {url}  (polling every {args.interval:.1f}s)")
    print(f"Read-only mode: {monitor.paths['gemini_dir']} | {monitor.paths['logs_dir']}")
    print("Press Ctrl+C to stop.", flush=True)

    if args.open:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Antigravity Monitor...")
    finally:
        stop_event.set()
        hub.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
