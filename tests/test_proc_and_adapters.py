from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from unittest import mock

ARC_ROOT = Path(__file__).resolve().parent.parent
if str(ARC_ROOT) not in sys.path:
    sys.path.insert(0, str(ARC_ROOT))

from adapters import antigravity, base, deepseek, kimi  # noqa: E402
from shared import proc, rewind  # noqa: E402


class TestSharedProcAndBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_env_parse_and_upsert(self) -> None:
        env_p = self.root / ".env"
        env_p.write_bytes(
            "\ufeff# header comment\nFOO=bar\nQUOTED=\"hello world\"\n\n".encode("utf-8")
        )
        parsed = proc.parse_env_file(env_p)
        self.assertEqual(parsed, {"FOO": "bar", "QUOTED": "hello world"})

        proc.upsert_env_kv(env_p, {"FOO": "baz\r\n", "NEW_KEY": "val"})
        text = env_p.read_text(encoding="utf-8")
        self.assertIn("# header comment", text)
        self.assertEqual(proc.parse_env_file(env_p)["FOO"], "baz")
        self.assertEqual(proc.parse_env_file(env_p)["NEW_KEY"], "val")

    def test_validate_model_id_and_parse_ts(self) -> None:
        for ok_m in ("", "gemini-4-neon-high", "xiaomi/mimo-v2.6-pro", "provider::model"):
            self.assertEqual(proc.validate_model_id(ok_m), ok_m)
        for bad_m in ("-flag", "a b", "m;rm", "m&x", "m|x", "x" * 201, "a\nb"):
            with self.assertRaises(ValueError):
                proc.validate_model_id(bad_m)

        self.assertEqual(proc.parse_ts(1700000000), 1700000000.0)
        self.assertEqual(proc.parse_ts(1700000000000), 1700000000.0)
        self.assertEqual(proc.parse_ts("1700000000"), 1700000000.0)
        self.assertGreater(proc.parse_ts("2026-01-01T00:00:00Z"), 1700000000.0)
        self.assertEqual(proc.parse_ts(True), 0.0)
        self.assertEqual(proc.parse_ts("not-a-ts"), 0.0)

    def test_prune_and_sqlite_uri(self) -> None:
        cache = {"a": 1, "b": 2, "c": 3}
        proc.prune_dict_fifo(cache, max_size=2)
        self.assertEqual(list(cache.keys()), ["b", "c"])

        jobs = {
            "old_done": {"status": "done", "ended_at": 1.0},
            "run1": {"status": "running", "started_at": 1.0},
            "recent_done": {"status": "done", "ended_at": proc.now_ts()},
        }
        proc.prune_jobs_dict(jobs, max_age=60.0, max_size=10)
        self.assertNotIn("old_done", jobs)
        self.assertIn("run1", jobs)
        self.assertIn("recent_done", jobs)

        db_p = self.root / "dir with #hash" / "test.db"
        uri = proc.sqlite_ro_uri(db_p)
        self.assertTrue(uri.startswith("file:///"))
        self.assertIn("%23hash", uri)
        self.assertTrue(uri.endswith("?mode=ro"))

    def test_base_adapter_helpers(self) -> None:
        f = self.root / "probe.txt"
        f.write_text("abc", encoding="utf-8")
        s1 = base.stat_sig(f)
        self.assertIsNotNone(s1)
        self.assertIsNone(base.stat_sig(self.root / "missing.txt"))
        self.assertEqual(base.sqlite_sig(f), (s1, None, None))

        msgs = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "final answer here", "reasoning": "step 1 thought"},
        ]
        self.assertTrue(base.is_live_already_persisted(msgs, "final answer", "step 1"))
        self.assertFalse(base.is_live_already_persisted(msgs, "different", "step 1"))
        self.assertFalse(base.is_live_already_persisted(msgs, "", ""))


class TestAntigravityAndKimiParsers(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_antigravity_helpers_and_transcript_parser(self) -> None:
        raw_req = "<USER_REQUEST>\nFix bug\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\ntime: x\n</ADDITIONAL_METADATA>"
        self.assertEqual(antigravity._clean_user_request(raw_req), "Fix bug")

        ws_dir = self.root / "proj_dir"
        ws_dir.mkdir()
        uri = ws_dir.resolve().as_uri()
        self.assertEqual(
            Path(antigravity._decode_workspace_uris(json.dumps([uri]))).resolve(),
            ws_dir.resolve(),
        )
        self.assertEqual(
            Path(antigravity._decode_workspace_uris(uri)).resolve(),
            ws_dir.resolve(),
        )

        self.assertFalse(antigravity._model_supports_effort("gemini-4-neon-high"))
        self.assertFalse(antigravity._model_supports_effort("gemini-pro-orchestrator-neon"))
        self.assertTrue(antigravity._model_supports_effort("gemini-custom"))

        tf = self.root / "transcript.jsonl"
        lines = [
            {"type": "USER_INPUT", "content": "<USER_REQUEST>hello agy</USER_REQUEST>", "created_at": "2026-01-01T00:00:00Z"},
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-high",
                "content": "done",
                "thinking": "checked",
                "tool_calls": [{"id": "t1", "name": "read_file", "arguments": {"path": "x"}}],
                "created_at": "2026-01-01T00:00:02Z",
            },
            {"type": "GENERIC", "tool_name": "run_command", "content": "err output", "exit_code": 1},
            {"type": "ERROR_MESSAGE", "error": "boom"},
        ]
        tf.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
        msgs, det_model = antigravity._parse_transcript_jsonl(tf)
        self.assertEqual(det_model, "gemini-4-neon-high")
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(msgs[0]["content"], "hello agy")
        self.assertEqual(msgs[1]["reasoning"], "checked")
        self.assertTrue(msgs[2]["is_error"])
        self.assertTrue(msgs[3]["is_error"])

    def test_kimi_helpers_and_session_parser(self) -> None:
        self.assertEqual(
            kimi._strip_system_reminders("<system-reminder>hidden</system-reminder>\nactual text"),
            "actual text",
        )
        found_paths: list[str] = []
        tcs: list[dict] = []
        t_outs: list[dict] = []
        texts, thinks = kimi._extract_parts_text_and_think(
            [
                {"type": "think", "thinking": "pondering"},
                {"type": "text", "text": "answer"},
                {"type": "tool_use", "id": "c1", "name": "bash", "input": {"cmd": "ls"}},
                {"type": "tool_result", "content": "ok", "is_error": False},
            ],
            found_paths,
            tcs=tcs,
            t_outs=t_outs,
        )
        self.assertEqual(texts, ["answer"])
        self.assertEqual(thinks, ["pondering"])
        self.assertEqual(tcs[0]["name"], "bash")
        self.assertEqual(t_outs[0]["content"], "ok")

        sdir = self.root / "hash123" / "sess-kimi-1"
        sdir.mkdir(parents=True)
        (sdir / "state.json").write_text(
            json.dumps({"cwd": str(self.root), "model": "kimi-k3.1-pro", "title": "Kimi Demo"}),
            encoding="utf-8",
        )
        wire_lines = [
            {"timestamp": 1700000000, "message": {"type": "TurnBegin", "payload": {"user_input": "hello kimi"}}},
            {"timestamp": 1700000001, "message": {"type": "ContentPart", "payload": {"type": "think", "think": "hmm"}}},
            {"timestamp": 1700000002, "message": {"type": "ContentPart", "payload": {"type": "text", "text": "world"}}},
            {"timestamp": 1700000003, "message": {"type": "TurnEnd", "payload": {}}},
        ]
        (sdir / "wire.jsonl").write_text("\n".join(json.dumps(x) for x in wire_lines) + "\n", encoding="utf-8")

        meta, msgs = kimi._parse_session_dir(sdir, {})
        self.assertEqual(meta["title"], "Kimi Demo")
        self.assertEqual(meta["model"], "kimi-k3.1-pro")
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])
        self.assertEqual(msgs[0]["content"], "hello kimi")
        self.assertEqual(msgs[1]["content"], "world")
        self.assertEqual(msgs[1]["reasoning"], "hmm")

    def test_base_meta_normalizes_checkpoint_capabilities(self) -> None:
        class MinimalAdapter(base.BaseAdapter):
            id = "minimal"
            label = "Minimal"

            def capabilities(self) -> dict:
                return {"models": False, "rewind": False}

        m = MinimalAdapter().meta(status={"ok": True})
        self.assertTrue(m["capabilities"]["file_checkpoint"])
        self.assertTrue(m["capabilities"]["fork_rewind"])
        self.assertFalse(m["capabilities"]["rewind"])

    def test_deepseek_rewind_and_turn_offset(self) -> None:
        ds_home = self.root / "ds_home"
        sess_dir = ds_home / "sessions" / "proj" / "ds-s1"
        sess_dir.mkdir(parents=True)
        fp = sess_dir / "session.jsonl"
        events = [
            {"type": "session", "id": "ds-s1", "cwd": str(self.root), "createdAt": "2026-01-01T00:00:00Z"},
            {"type": "user/message", "time": "2026-01-01T00:00:01Z", "data": {"content": [{"type": "text", "text": "first question"}]}},
            {"type": "assistant/message", "time": "2026-01-01T00:00:02Z", "data": {"message": {"content": [{"type": "text", "text": "first answer"}]}}},
            {"type": "user/message", "time": "2026-01-01T00:00:03Z", "data": {"content": [{"type": "text", "text": "second question"}]}},
            {"type": "assistant/message", "time": "2026-01-01T00:00:04Z", "data": {"message": {"content": [{"type": "text", "text": "second answer"}]}}},
        ]
        fp.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

        backup_dir = self.root / "ds_backups"
        meta_file = self.root / "ds_meta.json"
        ad = deepseek.DeepSeekAdapter()
        with (
            mock.patch.object(deepseek, "_dsh_home", return_value=ds_home),
            mock.patch.object(deepseek, "_SCAN_CACHE", {"t": 0.0, "map": {}}),
            mock.patch.object(deepseek, "_SESSION_CACHE", {}),
            mock.patch.object(deepseek, "META_FILE", meta_file),
            mock.patch.object(rewind, "BACKUP_DIR", backup_dir),
        ):
            self.assertEqual(ad.count_user_turns("ds-s1"), 2)
            code, res = ad.get_session("ds-s1")
            self.assertEqual(code, 200)
            self.assertEqual(res["session"]["user_turn_offset"], 0)
            msgs = res["messages"]
            self.assertEqual(msgs[0]["rewind_token"], "line:1")
            self.assertEqual(msgs[2]["rewind_token"], "line:3")

            # Compressed .zstd session must NOT expose rewind_token
            zfp = sess_dir / "session.jsonl.zstd"
            zfp.write_bytes(b"placeholder")
            # Active session blocks rewind with 409
            with mock.patch.object(ad, "active_session_ids", return_value={"ds-s1"}):
                c409, _ = ad.rewind_session("ds-s1", {"rewind_token": "line:3"})
                self.assertEqual(c409, 409)
            zfp.unlink()

            # Valid rewind cuts back to before line:3
            c200, rw = ad.rewind_session("ds-s1", {"rewind_token": "line:3"})
            self.assertEqual(c200, 200)
            self.assertEqual(rw["text"], "second question")
            self.assertEqual(rw["removed_lines"], 2)
            self.assertEqual(ad.count_user_turns("ds-s1"), 1)
            self.assertTrue(any(backup_dir.iterdir()))

            # Check compressed branch rejection
            zfp.write_bytes(b"zstd")
            fp.unlink()
            deepseek._SCAN_CACHE["t"] = 0.0
            c400, _ = ad.rewind_session("ds-s1", {"rewind_token": "line:1"})
            self.assertEqual(c400, 400)


if __name__ == "__main__":
    unittest.main()
