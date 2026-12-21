import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "skills" / "discord-read" / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))
import discord_read  # noqa: E402


class _MockDiscordState:
    def __init__(self, fail_guilds_429=0, fail_messages_429=0, guilds_delay=0.0):
        self.lock = threading.Lock()
        self.counts = {}
        self.fail_guilds_429 = fail_guilds_429
        self.fail_messages_429 = fail_messages_429
        self.guilds_delay = guilds_delay
        self.channels = [
            {"id": "1001", "name": "general", "type": 0, "guild_id": "100"},
            {"id": "1002", "name": "alerts", "type": 0, "guild_id": "100"},
        ]

    def hit(self, path):
        with self.lock:
            self.counts[path] = self.counts.get(path, 0) + 1
            return self.counts[path]


def _start_mock_server(state):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send(self, code, body, headers=None):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            if headers:
                for k, v in headers.items():
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            n = state.hit(path)
            if path == "/users/@me/guilds":
                if state.guilds_delay:
                    time.sleep(state.guilds_delay)
                if n <= state.fail_guilds_429:
                    self._send(429, {"retry_after": 0.05})
                    return
                self._send(200, [{"id": "100", "name": "TestGuild"}])
                return
            if path == "/guilds/100/channels":
                self._send(200, list(state.channels))
                return
            if path == "/guilds/100/threads/active":
                self._send(200, {"threads": []})
                return
            if path.startswith("/channels/") and path.endswith("/messages"):
                if n <= state.fail_messages_429:
                    if n % 2 == 1:
                        self._send(429, {"retry_after": 0.02})
                    else:
                        self._send(429, b"<html>429 Too Many Requests</html>",
                                   headers={"Retry-After": "0.02"})
                    return
                if "before=" in self.path:
                    self._send(200, [])
                    return
                cid = path.split("/")[2]
                self._send(200, [{
                    "id": "9001",
                    "timestamp": "2026-12-21T00:00:00+00:00",
                    "author": {"username": "alice"},
                    "content": f"hello from {cid}",
                }])
                return
            self._send(404, {"message": "not found"})

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _run_cli_subprocess(base_url, cli_args, cache_dir, token="test-bot-token-1", ttl=None):
    code = (
        "import sys; "
        f"sys.path.insert(0, {str(SCRIPT_DIR)!r}); "
        "import discord_read; "
        f"discord_read.API = {base_url!r}; "
        f"sys.argv = ['discord_read.py'] + {cli_args!r}; "
        "discord_read.main()"
    )
    env = os.environ.copy()
    env["DISCORD_BOT_TOKEN"] = token
    env["XDG_CACHE_HOME"] = str(cache_dir)
    if ttl is not None:
        env["DISCORD_READ_CACHE_TTL"] = str(ttl)
    else:
        env.pop("DISCORD_READ_CACHE_TTL", None)
    return subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )


class DiscordReadCacheAndRetryTests(unittest.TestCase):
    def setUp(self):
        discord_read._guilds = None
        discord_read._channels = None
        discord_read._channels_from_cache = False
        discord_read.TOKEN = "unit-test-token"

    def test_8_parallel_name_lookups_share_disk_cache_and_do_not_hammer_guilds(self):
        state = _MockDiscordState(guilds_delay=0.15)
        srv, base_url = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory() as td:
                procs = [
                    _run_cli_subprocess(base_url, ["read", "#general", "--limit", "1"], td)
                    for _ in range(8)
                ]
                results = [p.communicate(timeout=20) + (p.returncode,) for p in procs]
                for out, err, rc in results:
                    self.assertEqual(rc, 0, msg=f"stderr={err!r}")
                    self.assertIn("hello from 1001", out)
                self.assertEqual(state.counts.get("/users/@me/guilds", 0), 1)
                self.assertEqual(state.counts.get("/guilds/100/channels", 0), 1)
                self.assertEqual(state.counts.get("/channels/1001/messages", 0), 8)
                # Cache files exist and must never contain the raw token.
                cache_files = list((Path(td) / "discord-read").glob("*.json"))
                self.assertTrue(cache_files)
                for cf in cache_files:
                    self.assertNotIn("test-bot-token-1", cf.name)
                    self.assertNotIn("test-bot-token-1", cf.read_text(encoding="utf-8"))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_8_parallel_lookups_survive_429_with_jittered_backoff(self):
        # Force 429s on both /users/@me/guilds and /channels/1001/messages.
        state = _MockDiscordState(fail_guilds_429=2, fail_messages_429=6)
        srv, base_url = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory() as td:
                procs = [
                    _run_cli_subprocess(base_url, ["read", "general", "--limit", "5"], td)
                    for _ in range(8)
                ]
                results = [p.communicate(timeout=30) + (p.returncode,) for p in procs]
                for out, err, rc in results:
                    self.assertEqual(rc, 0, msg=f"stderr={err!r}")
                    self.assertIn("hello from 1001", out)
                # 2 retries + 1 success = 3 total hits across all 8 parallel processes.
                self.assertEqual(state.counts.get("/users/@me/guilds", 0), 3)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_resolve_refreshes_cache_on_new_channel_miss(self):
        state = _MockDiscordState()
        srv, base_url = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory() as td:
                p1 = _run_cli_subprocess(base_url, ["read", "#general", "--limit", "1"], td)
                out1, err1 = p1.communicate(timeout=15)
                self.assertEqual(p1.returncode, 0, msg=err1)
                self.assertEqual(state.counts.get("/users/@me/guilds", 0), 1)

                # Add a brand new channel after cache was populated.
                state.channels.append({"id": "1003", "name": "new-room", "type": 0, "guild_id": "100"})
                p2 = _run_cli_subprocess(base_url, ["read", "#new-room", "--limit", "1"], td)
                out2, err2 = p2.communicate(timeout=15)
                self.assertEqual(p2.returncode, 0, msg=err2)
                self.assertIn("hello from 1003", out2)
                self.assertEqual(state.counts.get("/users/@me/guilds", 0), 2)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_retry_delay_handles_json_header_and_fallback_with_jitter(self):
        class FakeErr:
            def __init__(self, body, headers=None):
                self._body = body
                self.headers = headers or {}

            def read(self):
                return self._body

        with mock.patch.object(discord_read.random, "uniform", side_effect=[0.2, 0.4, 0.3, 0.2, 0.2, 0.2]):
            d1 = discord_read._retry_delay(FakeErr(b'{"retry_after": 1.5}'), 0)
            d2 = discord_read._retry_delay(FakeErr(b"not-json", {"Retry-After": "2.0"}), 1)
            d3 = discord_read._retry_delay(FakeErr(b""), 2)
            d4 = discord_read._retry_delay(FakeErr(b'{"retry_after": "NaN"}'), 0)
            d5 = discord_read._retry_delay(FakeErr(b"", {"Retry-After": "inf"}), 1)
            d6 = discord_read._retry_delay(FakeErr(b'{"retry_after": 86400}'), 0)
        self.assertAlmostEqual(d1, 1.7)
        self.assertAlmostEqual(d2, 2.4)
        self.assertAlmostEqual(d3, 2.3)  # 0.5 * 2**2 + 0.3
        self.assertAlmostEqual(d4, 0.7)  # fallback 0.5 * 2**0 + 0.2
        self.assertAlmostEqual(d5, 1.2)  # fallback 0.5 * 2**1 + 0.2
        self.assertAlmostEqual(d6, discord_read.MAX_RETRY_WAIT_SEC + 0.2)

    def test_unremovable_stale_lock_and_file_cache_dir_do_not_hang(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. Held-open stale lock file must honor LOCK_WAIT_SEC and fall back.
            k = discord_read._cache_key("unit-test-token")
            d = Path(td) / "discord-read"
            d.mkdir()
            lp = d / f"guilds-{k}.lock"
            lp.write_bytes(b"")
            os.utime(lp, (time.time() - 120, time.time() - 120))
            with open(lp, "rb"), \
                    mock.patch.dict(os.environ, {"XDG_CACHE_HOME": td}), \
                    mock.patch.object(discord_read, "LOCK_WAIT_SEC", 0.2):
                t0 = time.monotonic()
                data, from_cache = discord_read._cached_fetch("guilds", lambda: [{"id": "1"}])
                elapsed = time.monotonic() - t0
            self.assertEqual(data, [{"id": "1"}])
            self.assertFalse(from_cache)
            self.assertLess(elapsed, 2.0)

            # 2. XDG_CACHE_HOME pointing to an existing regular file must not hang.
            blocker = Path(td) / "not-a-dir"
            blocker.write_text("x", encoding="utf-8")
            with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(blocker)}), \
                    mock.patch.object(discord_read, "LOCK_WAIT_SEC", 0.2):
                t0 = time.monotonic()
                data, from_cache = discord_read._cached_fetch("guilds", lambda: [{"id": "2"}])
                elapsed = time.monotonic() - t0
            self.assertEqual(data, [{"id": "2"}])
            self.assertFalse(from_cache)
            self.assertLess(elapsed, 1.0)

    def test_cache_ttl_zero_disables_disk_cache(self):
        state = _MockDiscordState()
        srv, base_url = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory() as td:
                for _ in range(2):
                    p = _run_cli_subprocess(base_url, ["read", "#general", "--limit", "1"], td, ttl="0")
                    out, err = p.communicate(timeout=15)
                    self.assertEqual(p.returncode, 0, msg=err)
                    self.assertIn("hello from 1001", out)
                self.assertEqual(state.counts.get("/users/@me/guilds", 0), 2)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
