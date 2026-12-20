"""serve.py: password protection, refusing to expose data without one, no listings or escapes,
and the Sync button's endpoint."""
import base64
import json
import pathlib
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request

import fakes  # noqa: F401  (puts scripts/ on the path)
import serve


class ServerCase(unittest.TestCase):
    def start(self, **kw):
        self.root = pathlib.Path(tempfile.mkdtemp())
        site = self.root / "dashboard"
        site.mkdir()
        (site / "index.html").write_text("<h1>dash</h1>")
        (site / "data.js").write_text("window.TRAVEL = {};")
        (self.root / ".env").write_text("PASSWORD=go-card-secret\n")  # outside the served folder
        self.server = serve.make_server("127.0.0.1", 0, site, **kw)
        quiet = unittest.mock.patch.object(serve.Handler, "log_message", lambda *a: None)
        quiet.start()
        self.addCleanup(quiet.stop)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def get(self, path, user=None, password=None, method="GET", headers=None, body=None):
        req = urllib.request.Request(self.base + path, method=method, data=body, headers=headers or {})
        if user is not None:
            req.add_header("Authorization", "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode())
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), dict(e.headers)


class Server(ServerCase):
    def test_password_required(self):
        self.start(user="gocard", password="pw")
        status, _, headers = self.get("/data.js")
        self.assertEqual(status, 401)
        self.assertIn("Basic", headers["WWW-Authenticate"])
        self.assertEqual(self.get("/data.js", "gocard", "wrong")[0], 401)
        self.assertEqual(self.get("/data.js", "someone", "pw")[0], 401)
        status, body, headers = self.get("/data.js", "gocard", "pw")
        self.assertEqual((status, body), (200, "window.TRAVEL = {};"))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("noindex", headers["X-Robots-Tag"])

    def test_no_password_on_localhost(self):
        self.start()
        self.assertEqual(self.get("/")[0], 200)

    def test_no_listing_and_no_escape(self):
        self.start(user="gocard", password="pw")
        (self.root / "dashboard" / "sub").mkdir()
        self.assertEqual(self.get("/sub/", "gocard", "pw")[0], 404)          # no directory listings
        for path in ("/../.env", "/%2e%2e/.env", "/..%2f.env"):
            status, body, _ = self.get(path, "gocard", "pw")
            self.assertNotIn("go-card-secret", body, path)               # nothing outside dashboard/

    def test_localhost_without_password_refuses_other_host_names(self):
        self.start()  # DNS rebinding: a web page whose name resolves to 127.0.0.1 can't read or sync
        self.assertEqual(self.get("/data.js", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.get("/data.js", headers={"Host": "localhost:8000"})[0], 200)
        self.assertEqual(self.get("/data.js", headers={"Host": "[::1]:8000"})[0], 200)


# Stands in for update.py: prints progress, then writes data/last-update.json like a real run.
FAKE_UPDATE = """
import datetime, json, pathlib, sys, time
print("Downloading...", flush=True)
time.sleep(float(sys.argv[2]))
result = {"started": datetime.datetime.now().isoformat(timespec="seconds"), "ok": True, "step": "done",
          "message": "Dashboard rebuilt, 3 new rows", "new_rows": 3, "secret": "not for the browser",
          "cards": [{"card": 1, "label": "Card 1", "ok": True, "kind": None, "new_rows": 3}]}
pathlib.Path(sys.argv[1], "last-update.json").write_text(json.dumps(result))
print("Dashboard rebuilt, 3 new rows.")
"""


class SyncButton(ServerCase):
    def start_sync(self, delay=0.0, cooldown=60, **kw):
        state = pathlib.Path(tempfile.mkdtemp())
        self.sync = serve.Sync([sys.executable, "-c", FAKE_UPDATE, state, delay], state, cooldown=cooldown)
        self.start(sync=self.sync, **kw)

    def post(self, headers=None, **kw):
        status, body, _ = self.get(serve.SYNC_PATH, method="POST", body=b"{}",
                                   headers={"Content-Type": "application/json", **(headers or {})}, **kw)
        return status, json.loads(body) if body.startswith("{") else body

    def status(self, **kw):
        status, body, _ = self.get(serve.SYNC_PATH, **kw)
        return status, json.loads(body) if status == 200 else body

    def wait(self, **kw):
        for _ in range(100):
            s = self.status(**kw)[1]
            if not s["running"]:
                return s
            time.sleep(0.05)
        self.fail("sync never finished")

    def test_runs_update_and_reports_it(self):
        self.start_sync()
        status, s = self.status()
        self.assertEqual(status, 200)
        self.assertEqual((s["running"], s["last"]), (False, None))  # no run yet
        status, s = self.post()
        self.assertEqual(status, 202)
        self.assertTrue(s["running"])
        s = self.wait()
        self.assertEqual(s["exit"], 0)
        self.assertEqual(s["progress"], "Dashboard rebuilt, 3 new rows.")
        self.assertEqual(s["last"]["message"], "Dashboard rebuilt, 3 new rows")
        self.assertGreaterEqual(s["last"]["started"], s["started"])  # how the page knows the result is new
        self.assertNotIn("secret", s["last"])                        # same filter as dashboard/status.js
        self.assertNotIn("new_rows", s["last"]["cards"][0])

    def test_one_run_at_a_time_then_a_cooldown(self):
        self.start_sync(delay=0.5)
        self.assertEqual(self.post()[0], 202)
        status, s = self.post()
        self.assertEqual(status, 409)
        self.assertIn("already running", s["error"])
        self.wait()
        status, s = self.post()
        self.assertEqual(status, 429)
        self.assertIn("Just synced", s["error"])

    def test_after_the_cooldown_it_runs_again(self):
        self.start_sync(cooldown=0)
        self.assertEqual(self.post()[0], 202)
        self.wait()
        self.assertEqual(self.post()[0], 202)
        self.wait()

    def test_only_the_dashboard_itself_can_start_it(self):
        self.start_sync()
        # a cross-site form post: wrong content type (a JSON one would need a preflight it never gets)
        status, _, _ = self.get(serve.SYNC_PATH, method="POST", body=b"x=1",
                                headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 415)
        self.assertEqual(self.post(headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.post(headers={"Origin": "http://localhost:1", "Host": "localhost:2"})[0], 403)
        self.assertFalse(self.status()[1]["running"])
        self.assertIsNone(self.sync.proc)  # nothing was started
        host = self.base.removeprefix("http://")
        self.assertEqual(self.post(headers={"Origin": self.base, "Host": host})[0], 202)
        self.wait()

    def test_needs_the_password(self):
        self.start_sync(user="gocard", password="pw")
        self.assertEqual(self.status()[0], 401)
        self.assertEqual(self.post()[0], 401)
        self.assertIsNone(self.sync.proc)
        self.assertEqual(self.post(user="gocard", password="pw")[0], 202)
        self.wait(user="gocard", password="pw")

    def test_off_means_not_found(self):
        self.start()
        self.assertEqual(self.status()[0], 404)  # the page then never shows the button
        self.assertEqual(self.post()[0], 404)


class Startup(unittest.TestCase):
    def test_refuses_network_without_password(self):
        env = pathlib.Path(tempfile.mkdtemp()) / ".env"
        env.write_text("USERNAME=1111222233334444\n")
        with self.assertRaises(SystemExit) as e:
            serve.main(["--host", "0.0.0.0", "--port", "0", "--env", str(env)])
        self.assertIn("without a password", str(e.exception))

    def test_loopback_detection(self):
        for host, local in [("127.0.0.1", True), ("::1", True), ("localhost", True),
                            ("0.0.0.0", False), ("192.168.1.20", False), ("100.64.0.1", False)]:
            self.assertEqual(serve.is_loopback(host), local, host)


if __name__ == "__main__":
    unittest.main()
