from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ARC_ROOT = Path(__file__).resolve().parent.parent
if str(ARC_ROOT) not in sys.path:
    sys.path.insert(0, str(ARC_ROOT))

from shared import checkpoints, rewind  # noqa: E402


class TestRewindHelpers(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.backup_dir = self.root / "rewind_backups"
        self._patch = mock.patch.object(rewind, "BACKUP_DIR", self.backup_dir)
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    def test_backup_atomic_write_and_prune(self) -> None:
        src = self.root / "chat.jsonl"
        src.write_text('{"a":1}\n{"a":2}\n', encoding="utf-8")

        copied = rewind.backup_file("claude", "sess1", src, "_cut")
        self.assertIsNotNone(copied)
        self.assertTrue(copied.is_file())
        self.assertEqual(copied.read_text(encoding="utf-8"), src.read_text(encoding="utf-8"))

        jpath = rewind.backup_json("hermes", "sess1", [{"id": 1}])
        self.assertIsNotNone(jpath)
        self.assertIn('"id": 1', jpath.read_text(encoding="utf-8"))

        rewind.atomic_write_lines(src, ['{"a":1}'])
        self.assertEqual(src.read_bytes(), b'{"a":1}\n')
        leftover_tmps = [p for p in self.root.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftover_tmps, [])

        # Prune down to 2 newest files
        for idx in range(4):
            p = self.backup_dir / f"extra_{idx}.bak"
            p.write_text(str(idx), encoding="utf-8")
            os.utime(p, (time.time() + idx, time.time() + idx))
        rewind._prune_backups(max_files=2)
        remaining = [p for p in self.backup_dir.iterdir() if p.is_file()]
        self.assertEqual(len(remaining), 2)


class TestShadowCheckpoints(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cp_dir = self.root / "cp_store"
        self.idx_file = self.cp_dir / "index.json"
        self._p1 = mock.patch.object(checkpoints, "CHECKPOINTS_DIR", self.cp_dir)
        self._p2 = mock.patch.object(checkpoints, "INDEX_FILE", self.idx_file)
        self._p1.start()
        self._p2.start()
        self.mgr = checkpoints.CheckpointManager()

    def tearDown(self) -> None:
        self._p2.stop()
        self._p1.stop()
        self._tmp.cleanup()

    @unittest.skipUnless(shutil.which("git"), "git executable required for shadow checkpoint tests")
    def test_capture_preview_restore_and_stage_bind(self) -> None:
        proj = self.root / "sample_proj"
        (proj / "sub").mkdir(parents=True)
        app_py = proj / "app.py"
        keep_txt = proj / "sub" / "keep.txt"
        app_py.write_text("print('v1')\n", encoding="utf-8")
        keep_txt.write_text("keep-original", encoding="utf-8")

        snap = self.mgr.capture_snapshot(str(proj))
        self.assertTrue(snap["tree_sha"])
        self.assertTrue(snap["repo"])
        self.assertFalse((proj / ".git").exists(), "workspace must never gain a .git directory")

        self.mgr.bind_turn("claude", "s1", 0, snap, "first turn")

        # Mutate workspace: modify, delete, and add nested new file
        app_py.write_text("print('v2')\n", encoding="utf-8")
        keep_txt.unlink()
        extra_new = proj / "extra_new.txt"
        added_nested = proj / "newdir" / "added.txt"
        added_nested.parent.mkdir()
        extra_new.write_text("temp", encoding="utf-8")
        added_nested.write_text("nested", encoding="utf-8")

        preview = self.mgr.preview_restore("claude", "s1", 0)
        self.assertTrue(preview["has_checkpoint"])
        actions = {f["path"]: f["action"] for f in preview["files"]}
        self.assertEqual(actions["app.py"], "modify")
        self.assertEqual(actions["sub/keep.txt"], "restore")
        self.assertEqual(actions["extra_new.txt"], "delete")
        self.assertEqual(actions["newdir/added.txt"], "delete")

        res = self.mgr.restore_checkpoint("claude", "s1", 0)
        self.assertTrue(res["ok"], res)
        self.assertEqual(app_py.read_text(encoding="utf-8"), "print('v1')\n")
        self.assertEqual(keep_txt.read_text(encoding="utf-8"), "keep-original")
        self.assertFalse(extra_new.exists())
        self.assertFalse(added_nested.exists())
        self.assertFalse((proj / "newdir").exists())

        # Turn 0 should be pruned after restore, and safety backup recorded
        self.assertIsNone(self.mgr._find_record("claude", "s1", 0))
        idx_data = self.mgr._load_index()
        self.assertGreaterEqual(len(idx_data.get("safety_backups") or []), 1)

        # Stage job -> bind job session + prune_from_turn
        self.mgr.stage_job("codex", "job-99", snap, "staged")
        self.mgr.bind_job_session("codex", "job-99", "s-codex")
        self.assertIsNotNone(self.mgr._find_record("codex", "s-codex", 0))
        self.mgr.bind_turn("codex", "s-codex", 1, snap, "second")
        self.mgr.prune_from_turn("codex", "s-codex", 1)
        self.assertIsNotNone(self.mgr._find_record("codex", "s-codex", 0))
        self.assertIsNone(self.mgr._find_record("codex", "s-codex", 1))

    def test_capture_snapshot_skips_home_directory(self) -> None:
        snap = self.mgr.capture_snapshot(str(Path.home()))
        self.assertIsNone(snap["tree_sha"])
        self.assertTrue(snap["reason"])

    @unittest.skipUnless(shutil.which("git"), "git executable required for shadow checkpoint tests")
    def test_list_checkpoints_and_restore_without_pruning(self) -> None:
        proj = self.root / "proj_list"
        proj.mkdir()
        target = proj / "notes.txt"
        target.write_text("turn0", encoding="utf-8")
        snap0 = self.mgr.capture_snapshot(str(proj))
        self.mgr.bind_turn("antigravity", "s-list", 0, snap0, "turn zero")

        target.write_text("turn1", encoding="utf-8")
        snap1 = self.mgr.capture_snapshot(str(proj))
        self.mgr.bind_turn("antigravity", "s-list", 1, snap1, "turn one")

        items = self.mgr.list_checkpoints("antigravity", "s-list")
        self.assertEqual([x["turn_index"] for x in items], [1, 0])
        self.assertTrue(all("repo" not in x and "tree_sha" not in x for x in items))
        self.assertTrue(items[0]["has_tree"])

        target.write_text("turn2-broken", encoding="utf-8")
        fres = self.mgr.restore_checkpoint("antigravity", "s-list", 0, prune_after=False)
        self.assertTrue(fres["ok"], fres)
        self.assertEqual(target.read_text(encoding="utf-8"), "turn0")
        # Both turn checkpoints must remain intact when prune_after=False
        self.assertEqual([x["turn_index"] for x in self.mgr.list_checkpoints("antigravity", "s-list")], [1, 0])
        idx_data = self.mgr._load_index()
        self.assertGreaterEqual(len(idx_data.get("safety_backups") or []), 1)


if __name__ == "__main__":
    unittest.main()
