"""Unit tests for Antigravity live telemetry collector."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from collector import AntigravityMonitor, LogTailer, redact


class TestCollector(unittest.TestCase):
    def _make_env(self, tmp: Path) -> dict[str, Path]:
        gemini = tmp / "gemini"
        brain = gemini / "brain"
        crashes = gemini / "crashes"
        daemon = gemini / "daemon"
        logs = tmp / "logs"
        for d in (brain, crashes, daemon, logs):
            d.mkdir(parents=True, exist_ok=True)
        return {
            "gemini_dir": gemini,
            "brain_dir": brain,
            "db_path": gemini / "conversation_summaries.db",
            "crashes_dir": crashes,
            "daemon_dir": daemon,
            "logs_dir": logs,
            "ls_log": logs / "language_server.log",
            "main_log": logs / "main.log",
        }

    def test_redact_tokens(self) -> None:
        raw = "Loading Hub window URL: http://127.0.0.1:58894/#t=secret123&x=1"
        out = redact(raw)
        self.assertNotIn("secret123", out)
        self.assertIn("#t=REDACTED", out)

        raw2 = "Authorization: Bearer abc.def.ghi"
        out2 = redact(raw2)
        self.assertNotIn("abc.def.ghi", out2)
        self.assertIn("Bearer REDACTED", out2)

    def test_log_tailer_glog_and_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "language_server.log"
            log_path.write_text(
                "ERROR: logging before google.Init: I1225 17:50:13.671750 1 server.go:4014] Starting language server process with pid 1234\n"
                "ERROR: logging before google.Init: I1225 17:50:13.682241 1 server.go:4090] Language server version: 2.43.1\n"
                "ERROR: logging before google.Init: W1225 17:50:14.000000 1 foo.go:12] minor warning\n"
                "ERROR: logging before google.Init: I1225 17:50:15.100000 2 latency_breakdown.go:168] SEND_USER_CASCADE_MESSAGE_LATENCY latency breakdown: map[cascade_id:abcd1234-0000 load_trajectory_latency_ms:2 media_count:1 status:OK total_latency_ms:45 user_prompt_submit_hooks_latency_ms:40 cascade_send_latency_ms:3]\n"
                "ERROR: logging before google.Init: I1225 17:50:16.000000 3 http_helpers.go:850] URL: https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse Trace: 0xabc ResponseID: r1\n",
                encoding="utf-8",
            )
            tailer = LogTailer(log_path, "ls")
            self.assertEqual(tailer.poll(), 5)
            self.assertEqual(tailer.meta["pid"], 1234)
            self.assertEqual(tailer.meta["version"], "2.43.1")
            # Crucial: glog "ERROR: logging before google.Init: I..." must count as INFO, not ERROR
            self.assertEqual(tailer.level_counts["error"], 0)
            self.assertEqual(tailer.level_counts["warn"], 1)
            self.assertEqual(tailer.level_counts["info"], 4)
            self.assertEqual(len(tailer.latency_breakdowns), 1)
            self.assertEqual(tailer.latency_breakdowns[0]["total_ms"], 45)
            self.assertEqual(tailer.endpoint_counts["streamGenerateContent"], 1)

            # Simulate restart truncation
            log_path.write_text(
                "ERROR: logging before google.Init: I1225 18:00:00.000000 1 server.go:4014] Starting language server process with pid 9999\n",
                encoding="utf-8",
            )
            self.assertEqual(tailer.poll(), 1)
            self.assertEqual(tailer.reset_count, 1)
            self.assertEqual(tailer.meta["pid"], 9999)
            self.assertEqual(tailer.level_counts["warn"], 0)

    def test_transcript_handoff_cache_and_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            paths = self._make_env(Path(td))
            cid = "11111111-2222-3333-4444-555555555555"
            log_dir = paths["brain_dir"] / cid / ".system_generated" / "logs"
            log_dir.mkdir(parents=True)
            media_dir = paths["brain_dir"] / cid / ".user_uploaded"
            media_dir.mkdir(parents=True)
            (media_dir / "img.png").write_bytes(b"x" * 2048)

            steps = [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-25T18:00:00Z", "content": "do task"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-25T18:00:01Z", "model": "gemini-4-neon-high", "input_tokens": 20000, "cache_read_tokens": 0, "output_tokens": 500, "tool_calls": [{"name": "exit_plan_mode", "args": {"plan": "step 1"}}]},
                {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": "2026-12-25T18:00:15Z", "content": "plan exited"},
                {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-25T18:00:16Z", "model": "gemini-helium-high", "input_tokens": 40000, "cache_read_tokens": 0, "output_tokens": 300, "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo ok"}}]},
                {"step_index": 4, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": "2026-12-25T18:00:20Z", "exit_code": 0, "content": "Command exited with code 0."},
                {"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-25T18:00:21Z", "model": "gemini-helium-high", "input_tokens": 2000, "cache_read_tokens": 40000, "output_tokens": 200, "tool_calls": []},
                {"step_index": 6, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE", "created_at": "2026-12-25T18:00:25Z", "content": "[plan review] Plan mode is on: report below\n<report>\nHit OOM\n</report>"},
                {"step_index": 7, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-25T18:00:26Z", "model": "gemini-4-neon-high", "input_tokens": 1000, "cache_read_tokens": 42000, "output_tokens": 150, "tool_calls": []},
            ]
            (log_dir / "transcript.jsonl").write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")

            # Seed summary DB
            con = sqlite3.connect(str(paths["db_path"]))
            con.execute(
                "CREATE TABLE conversation_summaries (conversation_id text, title text, step_count int, "
                "last_modified_time text, parent_conversation_id text, nesting_depth int, status text, "
                "killed int, workspace_uris text)"
            )
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cid, "Test Orch Conv", 8, "2026-12-25T18:00:26Z", "", 0, "IDLE", 0, ""),
            )
            con.commit()
            con.close()

            mon = AntigravityMonitor(paths)
            r1 = mon.refresh()
            self.assertTrue(r1["changed"])
            self.assertEqual(r1["transcripts_updated"], 1)

            # Second poll with no changes should be a no-op
            r2 = mon.refresh()
            self.assertFalse(r2["changed"])
            self.assertEqual(r2["transcripts_updated"], 0)

            snap = mon.get_metrics("all")
            self.assertEqual(snap["summary"]["orch_convs"], 1)
            self.assertEqual(snap["summary"]["total_handoffs"], 1)
            self.assertEqual(snap["summary"]["short_handoffs"], 1)  # 2 exec steps
            self.assertEqual(snap["summary"]["total_plan_reviews"], 1)
            self.assertEqual(snap["plan_reviews"][0]["outcome"], "replied")
            self.assertIn("Hit OOM", snap["plan_reviews"][0]["excerpt"])

            # Check attribution includes model_switch_<=5m (40k + 1k = 41k)
            attr = {a["key"]: a["tokens"] for a in snap["attribution"]}
            self.assertEqual(attr["first_step_of_conv"], 20000)
            self.assertEqual(attr["model_switch_<=5m"], 41000)
            self.assertEqual(attr["same_model_<=5m_normal_growth"], 2000)

            # Check TTL bucket <1m got the same-model ctx=42k step
            ttl = {b["label"]: b for b in snap["ttl_curve"]}
            self.assertEqual(ttl["<1m"]["n"], 1)

            # Check executor 1st handoff tracked as zero-cache
            hel = next(m for m in snap["models"] if m["model"] == "gemini-helium-high")
            self.assertEqual(hel["first_h_n"], 1)
            self.assertEqual(hel["first_h_zero"], 1)

            conv = mon.get_conversation(cid[:8])
            self.assertIsNotNone(conv)
            self.assertEqual(conv["summary"]["media_count"], 1)
            self.assertEqual(conv["title"], "Test Orch Conv")

            # Check pairings
            self.assertEqual(len(snap["pairings"]), 1)
            self.assertEqual(snap["pairings"][0]["plan_model"], "gemini-4-neon-high")
            self.assertEqual(snap["pairings"][0]["exec_model"], "gemini-helium-high")
            self.assertEqual(snap["pairings"][0]["reviews"], 1)

            # Check CSV export
            csv_out = mon.export_conversation_csv(cid)
            self.assertIsNotNone(csv_out)
            self.assertIn("delta_ctx", csv_out)
            self.assertIn("gemini-helium-high", csv_out)

    def test_evict_split_subagent_filter_and_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            paths = self._make_env(Path(td))
            parent_cid = "aaaaaaaa-0000-0000-0000-000000000001"
            child_cid = "bbbbbbbb-0000-0000-0000-000000000002"
            for cid, steps in [
                (parent_cid, [
                    {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-25T18:00:00Z", "content": "<USER_REQUEST>\nBuild monitor\n</USER_REQUEST>\n<ADDITIONAL_METADATA>ignored</ADDITIONAL_METADATA>"},
                    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-25T18:00:05Z", "model": "gemini-helium-high", "input_tokens": 100000, "cache_read_tokens": 0, "output_tokens": 200},
                    # Partial / prefix-only miss (14k cached out of 100k prev_ctx)
                    {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-25T18:00:25Z", "model": "gemini-helium-high", "input_tokens": 90000, "cache_read_tokens": 14000, "output_tokens": 200},
                    # Full zero-cache eviction (0 cached out of 104k prev_ctx)
                    {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-25T18:00:45Z", "model": "gemini-helium-high", "input_tokens": 110000, "cache_read_tokens": 0, "output_tokens": 200, "content": "All done!"},
                ]),
                (child_cid, [
                    {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-25T18:01:00Z", "content": "subtask"},
                    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-25T18:01:02Z", "model": "gemini-helium-high", "input_tokens": 10000, "cache_read_tokens": 0, "output_tokens": 50},
                ]),
            ]:
                ld = paths["brain_dir"] / cid / ".system_generated" / "logs"
                ld.mkdir(parents=True)
                (ld / "transcript.jsonl").write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")

            con = sqlite3.connect(str(paths["db_path"]))
            con.execute(
                "CREATE TABLE conversation_summaries (conversation_id text, title text, step_count int, "
                "last_modified_time text, parent_conversation_id text, nesting_depth int, status text, "
                "killed int, workspace_uris text)"
            )
            con.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (parent_cid, "Parent", 4, "2026-12-25T18:00:45Z", "", 0, "IDLE", 0, ""))
            con.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (child_cid, "Child", 2, "2026-12-25T18:01:02Z", parent_cid, 1, "IDLE", 0, ""))
            con.commit()
            con.close()

            mon = AntigravityMonitor(paths)
            mon.refresh()

            snap_all = mon.get_metrics("all", exclude_subagents=False)
            self.assertEqual(snap_all["summary"]["conversations_total"], 2)
            attr = {a["key"]: a["tokens"] for a in snap_all["attribution"]}
            self.assertEqual(attr["same_model_<=5m_partial_evict"], 90000)
            self.assertEqual(attr["same_model_<=5m_full_evict"], 110000)

            snap_nosub = mon.get_metrics("all", exclude_subagents=True)
            self.assertEqual(snap_nosub["summary"]["conversations_total"], 1)

            parent_detail = mon.get_conversation(parent_cid)
            self.assertEqual(len(parent_detail["children"]), 1)
            self.assertEqual(parent_detail["children"][0]["cid"], child_cid)

            child_detail = mon.get_conversation(child_cid)
            self.assertEqual(child_detail["parent"]["cid"], parent_cid)

            ho = mon.build_handoff_prompt(parent_cid)
            self.assertIsNotNone(ho)
            self.assertIn("Build monitor", ho["prompt"])
            self.assertIn("All done!", ho["prompt"])
            self.assertNotIn("ADDITIONAL_METADATA", ho["prompt"])
            self.assertGreater(ho["reduction_vs_ctx_pct"], 90.0)

    def test_cost_weights_presets_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = self._make_env(root)
            wp = root / "cost_weights.json"
            cid = "cccccccc-0000-0000-0000-000000000003"
            ld = paths["brain_dir"] / cid / ".system_generated" / "logs"
            ld.mkdir(parents=True)
            steps = [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-25T18:00:00Z", "content": "hi"},
                # Default Google API USD (Dec 2026 Global): neon = $3.00 in, $0.15 cache (95% off), $15.00 out
                # 1M uncached in ($3.00) + 1M cache read ($0.15) + 0.5M out ($7.50) = $10.65
                # Saved vs uncached cache read: 1M * ($3.00 - $0.15) = $2.85
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-25T18:00:05Z", "model": "gemini-4-neon-high", "input_tokens": 1_000_000, "cache_read_tokens": 1_000_000, "output_tokens": 500_000},
            ]
            (ld / "transcript.jsonl").write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")

            mon = AntigravityMonitor(paths, weights_path=wp)
            mon.refresh()
            s = mon.get_metrics("all")["summary"]
            self.assertEqual(s["unit_label"], "$")
            self.assertAlmostEqual(s["est_cost_total"], 10.65, places=2)
            self.assertAlmostEqual(s["est_cost_saved"], 2.85, places=2)

            # Switch preset to Google Batch API USD (50% off -> $5.325)
            mon.update_weights({"preset": "google_api_usd_batch"})
            sb = mon.get_metrics("all")["summary"]
            self.assertAlmostEqual(sb["est_cost_total"], 5.33, places=2)

            # Switch preset to flat (1.0 in, 0.1 cac, 4.0 out) -> 1.0 + 0.1 + 2.0 = 3.1 QU
            mon.update_weights({"preset": "flat", "budgets": {"h5": 100}})
            self.assertTrue(wp.exists())
            s2 = mon.get_metrics("all")["summary"]
            self.assertAlmostEqual(s2["est_cost_total"], 3.1, places=2)

            # Sanitize bad values & verify persistence on reload
            mon.update_weights({"families": {"neon": {"in": -5, "cac": float("nan"), "out": 20}}, "unit_label": "pts"})
            mon2 = AntigravityMonitor(paths, weights_path=wp)
            mon2.refresh()
            w2 = mon2.get_weights()["weights"]
            self.assertEqual(w2["unit_label"], "pts")
            self.assertEqual(w2["families"]["neon"]["in"], 0.0)
            self.assertEqual(w2["families"]["neon"]["out"], 20.0)
            self.assertEqual(w2["budgets"]["h5"], 100.0)

            # Reset restores defaults ($10.65) and removes override file
            mon2.reset_weights()
            self.assertFalse(wp.exists())
            self.assertAlmostEqual(mon2.get_metrics("all")["summary"]["est_cost_total"], 10.65, places=2)

    def test_env_paths_reasoning_and_post_origin_guard(self) -> None:
        import os
        from collector import default_paths, reasoning_effort
        from server import is_allowed_post_origin

        old_g = os.environ.get("ANTIGRAVITY_DIR")
        old_l = os.environ.get("ANTIGRAVITY_LOGS_DIR")
        try:
            os.environ["ANTIGRAVITY_DIR"] = "/tmp/custom-ag"
            os.environ["ANTIGRAVITY_LOGS_DIR"] = "/tmp/custom-logs"
            p = default_paths()
            self.assertEqual(p["gemini_dir"], Path("/tmp/custom-ag"))
            self.assertEqual(p["logs_dir"], Path("/tmp/custom-logs"))
        finally:
            if old_g is None:
                os.environ.pop("ANTIGRAVITY_DIR", None)
            else:
                os.environ["ANTIGRAVITY_DIR"] = old_g
            if old_l is None:
                os.environ.pop("ANTIGRAVITY_LOGS_DIR", None)
            else:
                os.environ["ANTIGRAVITY_LOGS_DIR"] = old_l

        self.assertEqual(reasoning_effort("gemini-4-neon-medium"), "medium")
        self.assertEqual(reasoning_effort("gemini-helium-xhigh"), "xhigh")
        self.assertEqual(reasoning_effort("gemini-4-hydrogen-high"), "high")
        self.assertEqual(reasoning_effort("gemini-flash-worker-agy"), "other")

        # Loopback CSRF / origin guard
        self.assertTrue(is_allowed_post_origin(None, "127.0.0.1:8765"))
        self.assertTrue(is_allowed_post_origin("http://127.0.0.1:8765", "127.0.0.1:8765"))
        self.assertTrue(is_allowed_post_origin("http://localhost:8765", "localhost:8765"))
        self.assertFalse(is_allowed_post_origin("https://evil.example", "127.0.0.1:8765"))
        self.assertFalse(is_allowed_post_origin("http://127.0.0.1:8765", "evil.example:8765"))


if __name__ == "__main__":
    unittest.main()
