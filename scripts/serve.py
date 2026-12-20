#!/usr/bin/env python3
"""Serve the dashboard (dashboard/) over HTTP, password-protected when it's on the network.

  python3 scripts/serve.py                         # http://127.0.0.1:8000, this computer only
  python3 scripts/serve.py --host 0.0.0.0 --port 8765    # the whole network: needs a password

The dashboard holds your travel history, so serving it beyond this computer requires a
password. Set DASHBOARD_PASSWORD (and optionally DASHBOARD_USER, default "gocard") in .env
or the environment, and the browser asks for them (HTTP Basic auth). Without one, it refuses
to listen on anything but localhost, unless you pass --no-auth.

Basic auth over plain HTTP is fine on your own home network or Tailscale. Don't expose this
port to the internet (port forwarding, Tailscale Funnel).

The dashboard's "Sync now" button asks this server to run scripts/update.py (the same as
`make update`), one run at a time and at most once a minute. It's off with --no-sync, and
also when serving on the network with --no-auth, where anyone could press it.
"""
import argparse
import base64
import datetime as dt
import functools
import hmac
import http.server
import ipaddress
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from fetch_history import read_env  # noqa: E402
from update import dashboard_status  # noqa: E402

SYNC_PATH = "/api/sync"
SYNC_COOLDOWN_S = 60  # between the end of one button-started run and the next: go easy on go card online


def is_loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


class Sync:
    """Runs the update command for the Sync button: one run at a time, its latest output line kept."""

    def __init__(self, cmd, state, cooldown=SYNC_COOLDOWN_S):
        self.cmd, self.state, self.cooldown = [str(c) for c in cmd], pathlib.Path(state), cooldown
        self.lock = threading.Lock()
        self.proc = self.started = self.finished_at = self.exit = None
        self.progress = ""

    def running(self):
        return self.proc is not None and self.exit is None

    def start(self):
        """Returns (HTTP status, error message or None)."""
        with self.lock:
            if self.running():
                return 409, "An update is already running."
            if self.finished_at and time.monotonic() - self.finished_at < self.cooldown:
                return 429, "Just synced. Try again in a minute."
            started = dt.datetime.now().isoformat(timespec="seconds")
            proc = subprocess.Popen(self.cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, text=True, errors="replace",
                                    env=dict(os.environ, PYTHONUNBUFFERED="1"))
            self.proc, self.started, self.progress, self.exit = proc, started, "Starting…", None
            threading.Thread(target=self._follow, args=(proc,), daemon=True).start()
            return 202, None

    def _follow(self, proc):
        with proc.stdout:
            for line in proc.stdout:
                if line.strip():
                    self.progress = line.strip()[:200]
        code = proc.wait()
        with self.lock:
            self.exit, self.finished_at = code, time.monotonic()

    def status(self):
        try:
            last = dashboard_status(json.loads((self.state / "last-update.json").read_text()))
        except (OSError, ValueError):
            last = None
        return {"running": self.running(), "started": self.started, "progress": self.progress,
                "exit": self.exit, "last": last}


class Handler(http.server.SimpleHTTPRequestHandler):
    auth = None         # expected "Basic ..." header value, or None for no auth
    local_only = False  # no password on localhost: refuse other Host names (DNS rebinding)
    sync = None         # a Sync, or None when the button is off

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")          # always the latest data.js
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def authorised(self):
        if self.local_only:
            host = self.headers.get("Host")
            name = urllib.parse.urlsplit(f"//{host}").hostname if host else "localhost"
            if not name or not is_loopback(name):
                self.send_error(403)
                return False
        if self.auth is None:
            return True
        if hmac.compare_digest(self.headers.get("Authorization", ""), self.auth):
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="go card dashboard", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def send_json(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def is_sync(self):
        return urllib.parse.urlsplit(self.path).path == SYNC_PATH

    def do_GET(self):
        if not self.authorised():
            return
        if self.is_sync() and self.sync:
            self.send_json(200, self.sync.status())
        else:
            super().do_GET()

    def do_HEAD(self):
        if self.authorised():
            super().do_HEAD()

    def do_POST(self):
        if not self.authorised():
            return
        if not (self.is_sync() and self.sync):
            self.send_error(404)
            return
        # Only the dashboard itself may start a run. A JSON content type can't be sent cross-site
        # without a CORS preflight, which this server never approves; Origin, when sent, must match.
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).netloc != self.headers.get("Host"):
            self.send_json(403, {"error": "Cross-site request refused."})
            return
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            self.send_json(415, {"error": "Expected application/json."})
            return
        self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1024))
        code, error = self.sync.start()
        self.send_json(code, dict(self.sync.status(), **({"error": error} if error else {})))

    def list_directory(self, path):  # never list files, just serve the dashboard's own
        self.send_error(404)
        return None


def make_server(host, port, directory, user=None, password=None, sync=None):
    auth = None
    if password:
        auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
    bound = type("BoundHandler", (Handler,), {"auth": auth, "sync": sync,
                                              "local_only": auth is None and is_loopback(host)})
    return http.server.ThreadingHTTPServer((host, port), functools.partial(bound, directory=str(directory)))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1", help="address to listen on (default 127.0.0.1; 0.0.0.0 = all)")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--dir", type=pathlib.Path, default=ROOT / "dashboard")
    ap.add_argument("--env", type=pathlib.Path, default=ROOT / ".env")
    ap.add_argument("--no-auth", action="store_true", help="allow serving on the network without a password")
    ap.add_argument("--no-sync", action="store_true", help="hide the dashboard's Sync now button")
    args = ap.parse_args(argv)

    env = read_env(args.env)
    password = os.environ.get("DASHBOARD_PASSWORD") or env.get("DASHBOARD_PASSWORD")
    user = os.environ.get("DASHBOARD_USER") or env.get("DASHBOARD_USER") or "gocard"
    if not password and not is_loopback(args.host) and not args.no_auth:
        sys.exit(f"Refusing to serve your travel data on {args.host} without a password. "
                 f"Set DASHBOARD_PASSWORD in {args.env}, or use --host 127.0.0.1.")
    if not (args.dir / "data.js").exists():
        print(f"Note: no {args.dir / 'data.js'} yet - run scripts/build.py (or make update).", file=sys.stderr)

    sync = None
    if not args.no_sync and (password or is_loopback(args.host)):
        sync = Sync([sys.executable, ROOT / "scripts" / "update.py", "--no-desktop", "--env", args.env], ROOT / "data")
    server = make_server(args.host, args.port, args.dir, user, password, sync)
    shown = "localhost" if args.host in ("127.0.0.1", "::1") else args.host
    print(f"Serving {args.dir} at http://{shown}:{args.port}/"
          + (f" (user {user!r}, password from DASHBOARD_PASSWORD)" if password else " (no password)")
          + ("" if sync else ", Sync button off"), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
