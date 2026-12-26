"""HTTP, SSE, CSRF, and CLI tests for Antigravity Live Telemetry server."""

from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from collector import AntigravityMonitor
from server import SSEHub, TelemetryHTTPServer, make_handler, render_cli_report, run_doctor
from tests.test_collector import make_env, seed_db, write_transcript


class TestServer(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.paths = make_env(self.root)
        self.cid = "12345678-aaaa-bbbb-cccc-000000000001"
        write_transcript(self.paths, self.cid, [
            {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-25T18:00:00Z", "content": "<USER_REQUEST>Run check</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-25T18:00:05Z", "model": "gemini-helium-high", "input_tokens": 12000, "cache_read_tokens": 38000, "output_tokens": 250, "content": "Done."},
        ])
        seed_db(self.paths["db_path"], [(self.cid, "Server Test Conv", 2, "2026-12-25T18:00:05Z", "", 0, "IDLE", 0, "")])
        self.paths["ls_log"].write_text(
            "ERROR: logging before google.Init: I1225 18:00:00.000000 1 server.go:4014] Starting language server process with pid 777\n",
            encoding="utf-8",
        )
        self.monitor = AntigravityMonitor(self.paths, weights_path=self.root / "cost_weights.json")
        self.monitor.refresh()
        self.hub = SSEHub()
        self.server = TelemetryHTTPServer(("127.0.0.1", 0), make_handler(self.monitor, self.hub))
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.hub.close()
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2.0)
        self._td.cleanup()

    def _req(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def test_static_assets_and_api_get_endpoints(self) -> None:
        for asset, ctype in [
            ("/", "text/html"),
            ("/styles.css", "text/css"),
            ("/app.js", "application/javascript"),
            ("/favicon.svg", "image/svg+xml"),
        ]:
            st, hdrs, data = self._req("GET", asset)
            self.assertEqual(st, 200, asset)
            self.assertIn(ctype, hdrs.get("Content-Type", ""))
            self.assertGreater(len(data), 20)

        st, _, data = self._req("GET", "/api/health")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(data)["ok"])

        st, _, data = self._req("GET", "/api/metrics?window=all")
        self.assertEqual(st, 200)
        snap = json.loads(data)
        self.assertEqual(snap["summary"]["conversations_total"], 1)
        self.assertEqual(snap["active_cid"], self.cid)

        st, _, data = self._req("GET", f"/api/conversation/{self.cid[:8]}")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(data)["title"], "Server Test Conv")

        st, _, data = self._req("GET", f"/api/conversation/{self.cid[:8]}/handoff")
        self.assertEqual(st, 200)
        self.assertIn("Run check", json.loads(data)["prompt"])

        st, hdrs, data = self._req("GET", f"/api/conversation/{self.cid[:8]}/export.csv")
        self.assertEqual(st, 200)
        self.assertIn("antigravity-12345678-steps.csv", hdrs.get("Content-Disposition", ""))
        self.assertIn(b"cmd_total", data)

        st, _, data = self._req("GET", "/api/logs?source=ls")
        self.assertEqual(st, 200)
        self.assertEqual(len(json.loads(data)["logs"]), 1)

        st, _, _ = self._req("GET", "/api/conversation/nonexistent")
        self.assertEqual(st, 404)

    def test_post_endpoints_csrf_and_validation(self) -> None:
        # Cross-origin rejected
        st, _, _ = self._req(
            "POST",
            "/api/weights",
            body=b'{"preset":"flat"}',
            headers={"Origin": "https://evil.example", "Content-Type": "application/json"},
        )
        self.assertEqual(st, 403)

        # Different loopback port rejected
        st, _, _ = self._req(
            "POST",
            "/api/weights",
            body=b'{"preset":"flat"}',
            headers={"Origin": "http://localhost:3000", "Content-Type": "application/json"},
        )
        self.assertEqual(st, 403)

        # Same-origin succeeds
        origin = f"http://127.0.0.1:{self.port}"
        st, _, data = self._req(
            "POST",
            "/api/weights",
            body=b'{"preset":"flat"}',
            headers={"Origin": origin, "Content-Type": "application/json"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(data)["weights"]["preset"], "flat")

        # Invalid JSON -> 400
        st, _, _ = self._req("POST", "/api/weights", body=b"{bad", headers={"Origin": origin})
        self.assertEqual(st, 400)

        # Reset & refresh via POST
        st, _, data = self._req("POST", "/api/weights/reset", headers={"Origin": origin})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(data)["weights"]["preset"], "google_api_usd")

        st, _, data = self._req("POST", "/api/refresh", headers={"Origin": origin})
        self.assertEqual(st, 200)
        self.assertIn("version", json.loads(data))

    def test_sse_stream_and_clean_close(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        conn.request("GET", "/api/events")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        # Initial tick
        line1 = resp.readline()
        line2 = resp.readline()
        resp.readline()
        self.assertEqual(line1.strip(), b"event: tick")
        self.assertIn(b'"init": true', line2)

        # Published update arrives immediately
        self.hub.publish({"version": 99, "changed": True})
        ev_line = resp.readline()
        data_line = resp.readline()
        resp.readline()
        self.assertEqual(ev_line.strip(), b"event: tick")
        self.assertIn(b'"version":99', data_line)

        # Closing hub terminates SSE stream promptly instead of hanging
        self.hub.close()
        eof = resp.read()
        self.assertEqual(eof, b"")
        conn.close()

    def test_cli_report_and_doctor(self) -> None:
        report = render_cli_report(self.monitor, window="all", conv_id="latest")
        self.assertIn("Antigravity Live Telemetry", report)
        self.assertIn("Server Test Conv", report)

        old_g = os.environ.get("ANTIGRAVITY_DIR")
        old_l = os.environ.get("ANTIGRAVITY_LOGS_DIR")
        try:
            os.environ["ANTIGRAVITY_DIR"] = str(self.paths["gemini_dir"])
            os.environ["ANTIGRAVITY_LOGS_DIR"] = str(self.paths["logs_dir"])
            rc = run_doctor("127.0.0.1", self.port)
            self.assertEqual(rc, 0)
        finally:
            if old_g is None:
                os.environ.pop("ANTIGRAVITY_DIR", None)
            else:
                os.environ["ANTIGRAVITY_DIR"] = old_g
            if old_l is None:
                os.environ.pop("ANTIGRAVITY_LOGS_DIR", None)
            else:
                os.environ["ANTIGRAVITY_LOGS_DIR"] = old_l


if __name__ == "__main__":
    unittest.main()
