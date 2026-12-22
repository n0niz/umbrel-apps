"""Only this gateway is exposed to Umbrel. Each account runs its own indexer
process so even the SMB library's global connection pool is account-specific.
"""
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

APP = Path(__file__).resolve().parent
DATA = Path(os.environ.get("DATA_DIR", "/data")).resolve()
AUTH = DATA / "accounts.json"
ROOT = "/doc-sorter/"
COOKIE = "ds_session"
USERS = ("owner", "work")
SESSIONS = {}
LOCK = threading.Lock()
FAILURES = []
SETUP = None


def derive(password, salt):
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt),
                          n=2**15, r=8, p=3, maxmem=64*1024*1024).hex()


def record(password):
    salt = secrets.token_hex(16)
    return [salt, derive(password, salt)]


def authenticate(body):
    global SETUP
    now = time.monotonic()
    with LOCK:
        FAILURES[:] = [t for t in FAILURES if now-t < 60]
        if len(FAILURES) >= 10:
            return 429, "Too many attempts. Try again in a minute."
        FAILURES.append(now)
        user = body.get("user")
        password = body.get("password", "")
        if SETUP:
            if not hmac.compare_digest(body.get("code", "").strip().encode(), SETUP.encode()):
                return 403, "Check the latest setup code in the app logs."
            work = body.get("work", "")
            if min(len(password), len(work)) < 12 or password == work:
                return 400, "Use different passwords of at least 12 characters each."
            accounts = {"owner": record(password), "work": record(work)}
            tmp = AUTH.with_suffix(".tmp")
            tmp.write_text(json.dumps(accounts))
            tmp.replace(AUTH)
            SETUP = None
            user = "owner"
        else:
            if user not in USERS:
                return 403, "Sign-in failed."
            salt, expected = json.loads(AUTH.read_text())[user]
            if not hmac.compare_digest(derive(password, salt), expected):
                return 403, "Sign-in failed."
        FAILURES.pop()
        token = secrets.token_urlsafe(32)
        for key, (_, expiry) in list(SESSIONS.items()):
            if expiry <= now:
                del SESSIONS[key]
        SESSIONS[token] = (user, now + 8*3600)
        return 200, token


class Gateway(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, data=b"", mime="text/plain; charset=utf-8", cookie=None,
              location=None, disposition=None):
        if isinstance(data, str):
            data = data.encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if cookie is not None:
            flags = "; HttpOnly; SameSite=Strict; Path=" + ROOT
            if self.headers.get("X-Forwarded-Proto") == "https":
                flags += "; Secure"
            if not cookie:
                flags += "; Max-Age=0"
            self.send_header("Set-Cookie", COOKIE + "=" + cookie + flags)
        if location:
            self.send_header("Location", location)
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def handle_request(self):
        path = urlsplit(self.path).path
        if path in ("/", "/index.html", "/library", "/library/"):
            return self.reply(302, location=ROOT)
        if not path.startswith(ROOT):
            return self.reply(404)
        jar = SimpleCookie()
        jar.load(self.headers.get("Cookie", ""))
        token = jar[COOKIE].value if COOKIE in jar else ""
        with LOCK:
            user, expires = SESSIONS.get(token, (None, 0))
            if expires <= time.monotonic():
                user = None
        route = path[len(ROOT):]
        if not route and self.command in ("HEAD", "GET"):
            if user:
                return self.reply(302, location=ROOT + user + "/")
            page = (APP / "login.html").read_text(encoding="utf-8")
            return self.reply(200, page.replace("__MODE__", "setup" if SETUP else "login"),
                              "text/html; charset=utf-8")
        raw = None
        if self.command in ("PATCH", "POST"):
            # Custom header requires a same-origin request. No CORS is enabled.
            if self.headers.get("X-Doc-Sorter") != "1":
                return self.reply(403)
            length = self.headers.get("Content-Length", "")
            if not length.isascii() or not length.isdigit() or len(length)>7 or int(length)>1048576:
                return self.reply(413)
            raw = self.rfile.read(int(length))
            try:
                body = json.loads(raw)
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self.reply(400)
            if route == "login" and self.command == "POST":
                if len(raw)>8192 or not all(isinstance(v, str) and v.isprintable() for v in body.values()):
                    return self.reply(400, "Invalid input.")
                status, result = authenticate(body)
                if status != 200:
                    return self.reply(status, result)
                with LOCK:
                    SESSIONS.pop(token, None)
                return self.reply(200, cookie=result)
            if route == "logout":
                with LOCK:
                    SESSIONS.pop(token, None)
                return self.reply(200, cookie="")
            if "local" in body:
                return self.reply(403)
        if not user or not route.startswith(user + "/"):
            return self.reply(401, "Please sign in again.")
        # Never pass client headers or arbitrary destinations to the workers.
        target = self.path[len(ROOT + user):]
        if not target.startswith("/") or target.startswith("//"):
            return self.reply(400)
        conn = http.client.HTTPConnection("127.0.0.1", self.server.ports[user], timeout=120)
        try:
            conn.request(self.command, target, body=raw)
            r = conn.getresponse()
            data = r.read()
            mime = r.getheader("Content-Type", "application/octet-stream")
            if mime.startswith("text/html") and r.status == 200:
                data = data.replace(b"__ACCOUNT__", user.encode())
            return self.reply(r.status, data, mime, disposition=r.getheader("Content-Disposition"))
        except (OSError, http.client.HTTPException):
            return self.reply(503, "Workspace unavailable. Please retry.")
        finally:
            conn.close()

    do_GET = do_HEAD = do_POST = do_PATCH = handle_request


def main():
    global SETUP
    os.umask(0o077)
    DATA.mkdir(parents=True, exist_ok=True)
    work = DATA / "work"
    work.mkdir(exist_ok=True)
    if not (work / "config.json").exists():
        (work / "config.json").write_text('{"ai_off":true}')
    if not AUTH.exists():
        SETUP = secrets.token_urlsafe(18)
        print("Doc Sorter one-time setup code:", SETUP, flush=True)
    else:
        accounts = json.loads(AUTH.read_text())
        if set(accounts) != set(USERS):
            raise RuntimeError("Invalid accounts file")
    server = ThreadingHTTPServer(("0.0.0.0", int(os.getenv("PORT", "8080"))), Gateway)
    server.ports = {"owner": 18081, "work": 18082}
    children = []
    try:
        for name, port in server.ports.items():
            env = dict(os.environ, DATA_DIR=str(DATA if name == "owner" else work), PORT=str(port))
            children.append(subprocess.Popen([sys.executable, "-u", str(APP / "server.py")], env=env))
        server.timeout = 1
        while all(child.poll() is None for child in children):
            server.handle_request()
        raise RuntimeError("Doc Sorter worker stopped")
    finally:
        for child in children:
            child.terminate()


if __name__ == "__main__":
    main()
