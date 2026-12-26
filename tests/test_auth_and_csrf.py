from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import secrets
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ARC_ROOT = Path(__file__).resolve().parent.parent
if str(ARC_ROOT) not in sys.path:
    sys.path.insert(0, str(ARC_ROOT))

import gateway  # noqa: E402
from adapters.base import BaseAdapter  # noqa: E402
from shared import auth, checkpoints  # noqa: E402


class FakeAdapter(BaseAdapter):
    id = "fake"
    label = "Fake Agent"
    short_name = "Fake"
    badge = "Test"
    accent = "#123456"

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []
        self.active: set[str] = set()

    def active_session_ids(self) -> set[str]:
        return set(self.active)

    def list_sessions(self, query: str = "", filter_key: str = "") -> tuple[int, dict]:
        return 200, {
            "sessions": [
                {
                    "id": "s1",
                    "title": "Demo Session",
                    "source": "fake",
                    "cwd": str(ARC_ROOT),
                    "model": "fake-model",
                    "last_activity_at": 1700000000.0,
                    "message_count": 2,
                    "status": "idle",
                }
            ]
        }

    def get_session(self, sid: str) -> tuple[int, dict]:
        if sid != "s1":
            return 404, {"error": "not found"}
        return 200, {
            "session": {
                "id": "s1",
                "title": "Demo Session",
                "source": "fake",
                "cwd": str(ARC_ROOT),
                "model": "fake-model",
                "status": "idle",
            },
            "messages": [{"id": 1, "role": "user", "content": "hi"}],
        }

    def send_message(self, sid: str, body: dict) -> tuple[int, dict]:
        self.sent.append((sid, dict(body)))
        return 200, {"job_id": "job-1", "session_id": sid}


def _make_scrypt_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = 16384, 8, 1
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)
    return (
        f"scrypt${n}${r}${p}$"
        f"{base64.b64encode(salt).decode('ascii')}$"
        f"{base64.b64encode(dk).decode('ascii')}"
    )


class TestSharedAuth(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.env_file = Path(self._tmp.name) / ".env"
        self._orig_secret_cache = auth._SECRET_CACHE
        auth._SECRET_CACHE = None
        with auth._LOGIN_LOCK:
            auth._LOGIN_FAILS.clear()
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("ARC2_WEB_") and k != "ARC2_TRUST_TAILSCALE_USER"
        }
        self._env_patch = mock.patch.dict(os.environ, clean_env, clear=True)
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        auth._SECRET_CACHE = self._orig_secret_cache
        with auth._LOGIN_LOCK:
            auth._LOGIN_FAILS.clear()
        self._tmp.cleanup()

    def test_load_credentials_generates_secret_and_defaults(self) -> None:
        secret, creds = auth.load_credentials(self.env_file)
        self.assertGreaterEqual(len(secret), 64)
        self.assertTrue(self.env_file.is_file())
        self.assertEqual(len(creds), 1)
        self.assertEqual(creds[0]["username"], auth.DEFAULT_WEB_USER)
        self.assertEqual(creds[0]["password"], auth.DEFAULT_WEB_PASSWORD)

    def test_verify_login_plaintext_scrypt_and_extra_account(self) -> None:
        pw_hash = _make_scrypt_hash("S3cret!Pass")
        extra = json.dumps([{"username": "guest", "password_hash": pw_hash}])
        self.env_file.write_text(
            f"ARC2_WEB_USER=owner\nARC2_WEB_PASSWORD=plain-pw\nARC2_EXTRA_ACCOUNTS_JSON={extra}\n",
            encoding="utf-8",
        )
        self.assertEqual(auth.verify_login(self.env_file, "owner", "plain-pw"), (True, "owner"))
        self.assertEqual(auth.verify_login(self.env_file, "guest", "S3cret!Pass"), (True, "guest"))
        self.assertEqual(auth.verify_login(self.env_file, "", "S3cret!Pass"), (True, "guest"))
        self.assertEqual(auth.verify_login(self.env_file, "owner", "wrong"), (False, ""))
        self.assertEqual(auth.verify_login(self.env_file, "owner", ""), (False, ""))

    def test_cookie_roundtrip_tamper_and_expiry(self) -> None:
        secret = "a" * 64
        cookie = auth.make_cookie(secret, "alice")
        self.assertEqual(auth.check_cookie(secret, cookie), "alice")
        self.assertIsNone(auth.check_cookie(secret, cookie + "tamper"))
        self.assertIsNone(auth.check_cookie("b" * 64, cookie))
        self.assertIsNone(auth.check_cookie(secret, ""))
        with mock.patch("shared.auth.time.time", return_value=10**12):
            self.assertIsNone(auth.check_cookie(secret, cookie))

    def test_parse_request_auth_cookie_and_tailscale(self) -> None:
        self.env_file.write_text(
            "ARC2_WEB_USER=admin\nARC2_WEB_PASSWORD=pw123\nARC2_TRUST_TAILSCALE_USER=User@Example.com,*\n",
            encoding="utf-8",
        )
        secret, _ = auth.load_credentials(self.env_file)
        cookie_val = auth.make_cookie(secret, "admin")
        self.assertEqual(
            auth.parse_request_auth({"Cookie": f"{auth.COOKIE_NAME}={cookie_val}"}, self.env_file, "10.0.0.2"),
            ("admin", "cookie"),
        )
        ts_headers = {
            "X-Forwarded-Proto": "https",
            "Sec-Fetch-Site": "same-origin",
            "Tailscale-User-Login": "user@example.com",
        }
        self.assertEqual(
            auth.parse_request_auth(ts_headers, self.env_file, "127.0.0.1"),
            ("user@example.com", "tailscale"),
        )
        # Reject non-loopback client_ip, non-https, cross-site, unlisted user, and wildcard '*'
        self.assertEqual(auth.parse_request_auth(ts_headers, self.env_file, "192.168.1.5"), (None, ""))
        self.assertEqual(
            auth.parse_request_auth({**ts_headers, "X-Forwarded-Proto": "http"}, self.env_file, "127.0.0.1"),
            (None, ""),
        )
        self.assertEqual(
            auth.parse_request_auth({**ts_headers, "Sec-Fetch-Site": "cross-site"}, self.env_file, "127.0.0.1"),
            (None, ""),
        )
        self.assertEqual(
            auth.parse_request_auth({**ts_headers, "Tailscale-User-Login": "other@example.com"}, self.env_file, "127.0.0.1"),
            (None, ""),
        )

    def test_rate_limiting(self) -> None:
        ip = "198.51.100.42"
        for _ in range(9):
            auth.record_login_fail(ip)
            self.assertFalse(auth.is_rate_limited(ip))
        auth.record_login_fail(ip)
        self.assertTrue(auth.is_rate_limited(ip))
        auth.clear_login_fail(ip)
        self.assertFalse(auth.is_rate_limited(ip))


class TestGatewayAuthAndCsrf(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self.env_file = tmp_path / ".env"
        self.env_file.write_text(
            "ARC2_WEB_USER=tester\nARC2_WEB_PASSWORD=pass-word\n",
            encoding="utf-8",
        )
        self.uploads_dir = tmp_path / "uploads"
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.fake = FakeAdapter()

        self._orig_secret_cache = auth._SECRET_CACHE
        auth._SECRET_CACHE = None
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("ARC2_WEB_") and k != "ARC2_TRUST_TAILSCALE_USER"
        }
        self._env_patch = mock.patch.dict(os.environ, clean_env, clear=True)
        self._env_patch.start()

        self._orig_env_file = gateway.ENV_FILE
        self._orig_uploads_dir = gateway.UPLOADS_DIR
        self._orig_adapters = gateway.ADAPTERS
        self._orig_runtime_cfg = dict(gateway.RUNTIME_CFG)
        self._orig_sorted_cache = gateway._SORTED_ADAPTERS_CACHE

        gateway.ENV_FILE = self.env_file
        gateway.UPLOADS_DIR = self.uploads_dir
        gateway.ADAPTERS = {"fake": self.fake}
        gateway.RUNTIME_CFG.update({"mode": "multi", "single_agent": ""})
        gateway._SORTED_ADAPTERS_CACHE = (0.0, [])

        self.server = gateway.ThreadingHTTPServer(("127.0.0.1", 0), gateway.GatewayHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3.0)
        gateway.ENV_FILE = self._orig_env_file
        gateway.UPLOADS_DIR = self._orig_uploads_dir
        gateway.ADAPTERS = self._orig_adapters
        gateway.RUNTIME_CFG.clear()
        gateway.RUNTIME_CFG.update(self._orig_runtime_cfg)
        gateway._SORTED_ADAPTERS_CACHE = self._orig_sorted_cache
        self._env_patch.stop()
        auth._SECRET_CACHE = self._orig_secret_cache
        self._tmp.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        body: bytes | dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, http.client.HTTPResponse, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            hdrs = dict(headers or {})
            raw_body: bytes | None
            if isinstance(body, dict):
                raw_body = json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            else:
                raw_body = body
            conn.request(method, path, body=raw_body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, resp, data
        finally:
            conn.close()

    def test_sid_and_norm_host_helpers(self) -> None:
        self.assertTrue(gateway._is_safe_sid("abc-123_def"))
        for bad in ("", ".", "..", "a/b", "a\\b", "a..b", "a*b", "bad\x00id"):
            self.assertFalse(gateway._is_safe_sid(bad), f"expected unsafe: {bad!r}")
        self.assertEqual(gateway.GatewayHandler._norm_host("example.com:443", "https"), "example.com")
        self.assertEqual(gateway.GatewayHandler._norm_host("example.com:80", "http"), "example.com")
        self.assertEqual(gateway.GatewayHandler._norm_host("example.com:9300", "http"), "example.com:9300")

    def test_http_auth_csrf_and_api_routes(self) -> None:
        code, _, data = self._req("GET", "/api/health?quick=1")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(data)["ok"])

        code, _, data = self._req("GET", "/api/me")
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(data)["authenticated"])

        code, _, _ = self._req("GET", "/api/agents")
        self.assertEqual(code, 401)

        # CSRF checks on POST
        code, _, _ = self._req(
            "POST",
            "/api/login",
            body=b"{}",
            headers={"Content-Type": "text/plain"},
        )
        self.assertEqual(code, 403)

        code, _, _ = self._req(
            "POST",
            "/api/login",
            body={"username": "tester", "password": "pass-word"},
            headers={"Origin": "https://evil.example", "Host": f"127.0.0.1:{self.port}"},
        )
        self.assertEqual(code, 403)

        code, _, _ = self._req(
            "POST",
            "/api/login",
            body={"username": "tester", "password": "pass-word"},
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(code, 403)

        # Wrong password -> 401
        code, _, _ = self._req(
            "POST",
            "/api/login",
            body={"username": "tester", "password": "bad"},
        )
        self.assertEqual(code, 401)

        # Valid login -> 200 + Set-Cookie
        code, resp, data = self._req(
            "POST",
            "/api/login",
            body={"username": "tester", "password": "pass-word"},
        )
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(data)["ok"])
        set_cookie = resp.getheader("Set-Cookie") or ""
        self.assertIn(f"{auth.COOKIE_NAME}=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        cookie_pair = set_cookie.split(";", 1)[0]

        # Authenticated routes
        code, _, data = self._req("GET", "/api/agents", headers={"Cookie": cookie_pair})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(data)["agents"][0]["id"], "fake")

        code, _, data = self._req("GET", "/api/a/fake/sessions", headers={"Cookie": cookie_pair})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(data)["sessions"][0]["id"], "s1")

        code, _, data = self._req(
            "POST",
            "/api/a/fake/sessions/s1/queue",
            body={"text": "queued hello"},
            headers={"Cookie": cookie_pair},
        )
        self.assertEqual(code, 200)
        self.assertEqual(len(json.loads(data)["queue"]["items"]), 1)

        code, _, data = self._req("GET", "/api/a/fake/sessions/s1/queue", headers={"Cookie": cookie_pair})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(data)["items"][0]["text"], "queued hello")

        # Clean up queued item from global QUEUE_MANAGER
        code, _, _ = self._req(
            "POST",
            "/api/a/fake/sessions/s1/queue/clear",
            body={},
            headers={"Cookie": cookie_pair},
        )
        self.assertEqual(code, 200)

        code, _, data = self._req(
            "POST",
            "/api/a/fake/sessions/s1/send",
            body={"text": "direct hello"},
            headers={"Cookie": cookie_pair},
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(data)["job_id"], "job-1")
        self.assertEqual(self.fake.sent[-1][0], "s1")
        self.assertEqual(self.fake.sent[-1][1]["text"], "direct hello")

        # Logout clears cookie
        code, resp, _ = self._req("POST", "/api/logout", body={}, headers={"Cookie": cookie_pair})
        self.assertEqual(code, 200)
        self.assertIn("Max-Age=0", resp.getheader("Set-Cookie") or "")

    def test_checkpoint_endpoints_for_non_native_rewind_agent(self) -> None:
        cp_dir = Path(self._tmp.name) / "cp_store"
        proj = Path(self._tmp.name) / "cp_ws"
        proj.mkdir()
        target = proj / "demo.txt"
        target.write_text("v1", encoding="utf-8")

        with (
            mock.patch.object(checkpoints, "CHECKPOINTS_DIR", cp_dir),
            mock.patch.object(checkpoints, "INDEX_FILE", cp_dir / "index.json"),
        ):
            temp_mgr = checkpoints.CheckpointManager()
            snap = temp_mgr.capture_snapshot(str(proj))
            temp_mgr.bind_turn("fake", "s1", 0, snap, "initial prompt")
            target.write_text("v2", encoding="utf-8")

            with mock.patch.object(gateway, "CHECKPOINT_MANAGER", temp_mgr):
                # 401 unauthenticated
                code, _, _ = self._req("GET", "/api/a/fake/sessions/s1/checkpoints")
                self.assertEqual(code, 401)
                code, _, _ = self._req(
                    "POST",
                    "/api/a/fake/sessions/s1/checkpoints/restore",
                    body={"turn_index": 0},
                )
                self.assertEqual(code, 401)

                # Login
                code, resp, _ = self._req(
                    "POST",
                    "/api/login",
                    body={"username": "tester", "password": "pass-word"},
                )
                self.assertEqual(code, 200)
                cookie_pair = (resp.getheader("Set-Cookie") or "").split(";", 1)[0]

                # FakeAdapter has rewind=False, file_checkpoint=True -> checkpoints + preview + restore allowed
                code, _, data = self._req(
                    "GET",
                    "/api/a/fake/sessions/s1/checkpoints",
                    headers={"Cookie": cookie_pair},
                )
                self.assertEqual(code, 200)
                cps = json.loads(data)["checkpoints"]
                self.assertEqual(len(cps), 1)
                self.assertEqual(cps[0]["turn_index"], 0)

                code, _, data = self._req(
                    "GET",
                    "/api/a/fake/sessions/s1/rewind-preview?turn_index=0",
                    headers={"Cookie": cookie_pair},
                )
                self.assertEqual(code, 200)
                prev = json.loads(data)
                self.assertTrue(prev["has_checkpoint"])
                self.assertEqual(prev["files"][0]["path"], "demo.txt")

                # 409 while active
                self.fake.active.add("s1")
                code, _, _ = self._req(
                    "POST",
                    "/api/a/fake/sessions/s1/checkpoints/restore",
                    body={"turn_index": 0},
                    headers={"Cookie": cookie_pair},
                )
                self.assertEqual(code, 409)
                self.fake.active.clear()

                # 200 restore when idle (and keep checkpoint)
                code, _, data = self._req(
                    "POST",
                    "/api/a/fake/sessions/s1/checkpoints/restore",
                    body={"turn_index": 0, "prune_after": False},
                    headers={"Cookie": cookie_pair},
                )
                self.assertEqual(code, 200)
                self.assertTrue(json.loads(data)["ok"])
                self.assertEqual(target.read_text(encoding="utf-8"), "v1")
                self.assertEqual(len(temp_mgr.list_checkpoints("fake", "s1")), 1)


if __name__ == "__main__":
    unittest.main()
