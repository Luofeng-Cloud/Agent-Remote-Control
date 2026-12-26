from __future__ import annotations

import base64
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ARC_ROOT = Path(__file__).resolve().parent.parent
if str(ARC_ROOT) not in sys.path:
    sys.path.insert(0, str(ARC_ROOT))

from shared import files, paths  # noqa: E402


class TestSharedPaths(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_normalize_local_path(self) -> None:
        if os.name == "nt":
            self.assertEqual(
                paths.normalize_local_path("file:///C:/tmp/my%20file.txt#L10-L20"),
                "C:/tmp/my file.txt",
            )
            self.assertEqual(paths.normalize_local_path("/d/work/demo.py"), "D:/work/demo.py")
        else:
            self.assertEqual(
                paths.normalize_local_path("file:///tmp/my%20file.txt#L10-L20"),
                "/tmp/my file.txt",
            )
        self.assertEqual(paths.normalize_local_path("<C:/a/b.md#L5>"), "C:/a/b.md")
        self.assertEqual(paths.normalize_local_path("`C:/a/b.md#L5`"), "C:/a/b.md")
        self.assertEqual(paths.normalize_local_path("file:///C:/a/b.txt?x=1"), "C:/a/b.txt" if os.name == "nt" else "/C:/a/b.txt")

    def test_is_sensitive_and_allowed_media(self) -> None:
        for rel in (".env", ".env.local", "config.yaml", "auth.json", "state.db", "conversation_summaries.db", "id_rsa"):
            self.assertTrue(paths.is_sensitive_path(self.root / rel), rel)
        for sub in (".ssh/config", ".aws/credentials", ".gnupg/secring.gpg", ".kube/config"):
            self.assertTrue(paths.is_sensitive_path(self.root / sub), sub)
        if os.name == "nt":
            self.assertTrue(paths.is_sensitive_path(Path(r"C:\Windows\System32\cmd.exe")))
        else:
            self.assertTrue(paths.is_sensitive_path(Path("/etc/passwd")))

        ok_file = self.root / "notes.md"
        self.assertFalse(paths.is_sensitive_path(ok_file))
        self.assertTrue(paths.is_allowed_media_file(Path("script.py")))
        self.assertTrue(paths.is_allowed_media_file(Path("Makefile")))
        self.assertTrue(paths.is_allowed_media_file(Path(".gitignore")))
        self.assertFalse(paths.is_allowed_media_file(Path("bad.exe")))
        self.assertFalse(paths.is_allowed_media_file(Path("weird.unknownext")))

    def test_extract_paths_and_build_file_entry(self) -> None:
        note = self.root / "report.md"
        note.write_text("hello", encoding="utf-8")
        img = self.root / "shot.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n")
        secret = self.root / ".env"
        secret.write_text("SECRET=1", encoding="utf-8")

        text = (
            f"See `{note.as_uri()}#L12`\n"
            f"MEDIA: {img}\n"
            f"`{secret}`\n"
            f"`{self.root / 'missing.txt'}`\n"
        )
        extracted = paths.extract_paths_from_text(text)
        self.assertIn(str(note.resolve()), extracted)
        self.assertIn(str(img.resolve()), extracted)
        self.assertNotIn(str(secret.resolve()), extracted)
        self.assertEqual(len(extracted), 2)

        from_val = paths.extract_files_from_value({"target_file": str(note), "nested": [str(secret), str(img)]})
        self.assertEqual(set(from_val), {str(note.resolve()), str(img.resolve())})

        entry = paths.build_file_entry(str(img))
        self.assertIsNotNone(entry)
        self.assertTrue(entry["is_image"])
        self.assertEqual(entry["name"], "shot.png")
        self.assertIsNone(paths.build_file_entry(str(secret)))
        self.assertIsNone(paths.build_file_entry(str(self.root / "nope.txt")))


class TestSharedFiles(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.uploads = self.root / "uploads"
        self.uploads.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parse_range_header(self) -> None:
        self.assertIsNone(files._parse_range_header("", 100))
        self.assertEqual(files._parse_range_header("bytes=0-9", 100), (0, 9))
        self.assertEqual(files._parse_range_header("bytes=50-", 100), (50, 99))
        self.assertEqual(files._parse_range_header("bytes=-10", 100), (90, 99))
        self.assertEqual(files._parse_range_header("bytes=200-300", 100), "invalid")
        self.assertEqual(files._parse_range_header("bytes=10-5", 100), "invalid")
        self.assertEqual(files._parse_range_header("bytes=abc", 100), "invalid")
        self.assertEqual(files._parse_range_header("bytes=0-0", 0), "invalid")

    def test_save_upload_and_prune(self) -> None:
        self.assertEqual(files.save_upload(self.uploads, "a.txt", "")[0], 400)
        self.assertEqual(files.save_upload(self.uploads, "run.exe", "aGVsbG8=")[0], 403)
        self.assertEqual(files.save_upload(self.uploads, "run.ps1", "aGVsbG8=")[0], 403)
        self.assertEqual(files.save_upload(self.uploads, "a.txt", "%%%invalid%%%")[0], 400)

        stale = self.uploads / "old.txt"
        stale.write_text("old", encoding="utf-8")
        old_ts = time.time() - files.UPLOADS_TTL - 60
        os.utime(stale, (old_ts, old_ts))

        png_b64 = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n1234").decode("ascii")
        code, res = files.save_upload(self.uploads, "demo.png", png_b64)
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertTrue(res["is_image"])
        self.assertTrue(Path(res["path"]).is_file())
        self.assertFalse(stale.exists())

    def test_list_tree_and_search_workspace(self) -> None:
        ws = self.root / "workspace"
        outside = self.root / "outside"
        (ws / "sub").mkdir(parents=True)
        (ws / "node_modules").mkdir()
        (ws / "node_modules" / "skip.js").write_text("x", encoding="utf-8")
        (ws / ".env").write_text("KEY=1", encoding="utf-8")
        (ws / "alpha.py").write_text("print(1)\n", encoding="utf-8")
        (ws / "sub" / "beta_target.md").write_text("# hi\n", encoding="utf-8")
        outside.mkdir()
        (outside / "secret.txt").write_text("nope", encoding="utf-8")

        with mock.patch("shared.files.user_common_dirs", return_value=[]):
            code, res = files.list_directory_tree(str(ws), extra_roots=[ws], uploads_dir=self.uploads)
            self.assertEqual(code, 200)
            names = [e["name"] for e in res["entries"]]
            self.assertEqual(names, ["sub", "alpha.py"])

            code_out, _ = files.list_directory_tree(str(outside), extra_roots=[ws], uploads_dir=self.uploads)
            self.assertEqual(code_out, 403)

            code_s, res_s = files.search_workspace_files(
                "beta", str(ws), extra_roots=[ws], uploads_dir=self.uploads
            )
            self.assertEqual(code_s, 200)
            self.assertEqual([it["name"] for it in res_s["items"]], ["beta_target.md"])


if __name__ == "__main__":
    unittest.main()
