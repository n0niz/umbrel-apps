"""Doc Sorter – your Windows documents, sorted and searchable. No Paperless, no copies.

Serves the single-page app and a small JSON API. All indexing happens in indexer.py.
Reachable only through the Umbrel app proxy (behind the Umbrel login).
"""
import json
import mimetypes
import os
import re
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import indexer as I
import rules

APP = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", "8080"))
LIGHT = ("id", "path", "ext", "pages", "title", "cat", "tags", "sender", "date", "amount", "due", "summary",
         "note", "state", "ai", "err", "added", "mtime", "size", "ocr", "manual")


def version():
    try:
        return open(os.path.join(APP, "VERSION")).read().strip()
    except OSError:
        return ""


def light(r):
    d = {k: r[k] for k in LIGHT}
    for k in ("tags", "manual"):
        d[k] = json.loads(d[k] or "[]")
    for k in ("amount", "due"):
        d[k] = json.loads(d[k]) if d[k] else None
    return d


def status():
    c = I.share_cfg()
    counts = {r["state"]: r["n"] for r in I.q("SELECT state, COUNT(*) n FROM docs WHERE gone=0 GROUP BY state")}
    total = sum(counts.values())
    ai_todo = I.q1("SELECT COUNT(*) n FROM docs WHERE gone=0 AND (state='text' OR (state='sorted' AND ai=0))")["n"]
    ready = I.ai_ready()
    return {
        "version": version(), "configured": bool(c.get("unc") or c.get("local")),
        "unc": c.get("unc", ""), "user": c.get("user", ""), "has_pass": bool(c.get("pass")), "every": int(c.get("every") or 60),
        "online": I.RUN["online"], "error": I.RUN["error"], "phase": I.RUN["phase"], "current": I.RUN["current"],
        "installing": I.RUN["installing"], "last": I.RUN["last"], "listed": I.RUN["listed"],
        "total": total, "to_read": counts.get("new", 0), "failed": counts.get("error", 0),
        "ai_ready": ready, "ai_model": I.ai_model(), "ai_off": bool(I.load_cfg().get("ai_off")),
        "ai_todo": ai_todo if ready else 0, "ai_current": I.RUN["ai"], "ai_error": I.RUN["ai_error"],
        "models": I._AI["models"], "fts": I.FTS,
    }


def search(text):
    """Full-text search over title, sender, tags, recognised text and path -> [(id, snippet)]."""
    words = [w for w in re.findall(r"[\wäöüß€.,/-]+", text.lower()) if w.strip(".,/-")]
    if not words:
        return []
    if I.FTS:
        expr = " ".join('"' + w.replace('"', "") + '"*' for w in words)
        try:
            return [(r[0], r[1]) for r in I.q(
                "SELECT rowid, snippet(fts, 3, '[[', ']]', ' … ', 12) FROM fts WHERE fts MATCH ? ORDER BY bm25(fts, 8.0, 4.0, 4.0, 1.0, 2.0) LIMIT 500", expr)]
        except Exception:  # noqa: BLE001
            pass
    like = I.q("SELECT id, text FROM docs WHERE gone=0")
    out = []
    for r in like:
        t = (r["text"] or "").lower()
        if all(w in t for w in words):
            i = t.find(words[0])
            out.append((r["id"], (r["text"] or "")[max(0, i - 60): i + 80]))
    return out[:500]


def test_share(body):
    c = dict(I.share_cfg())
    if "unc" in body and str(body["unc"]).strip() != c.get("unc"):
        c.pop("pass", None)
    for k in ("unc", "user"):
        if k in body:
            c[k] = str(body[k] or "").strip()
    if body.get("pass"):
        c["pass"] = body["pass"]
    if "local" in body:
        return {}, {"error": "Local paths are disabled"}
    if "unc" in body:
        c.pop("local", None)
    try:
        if not c.get("local"):
            I.parse_unc(c.get("unc"))
        src = I.Local(c) if c.get("local") else I.Smb(c)
        listing = src.walk()
    except Exception as e:  # noqa: BLE001
        return c, {"error": I.nice_err(e)}
    docs = [k for k in listing if I.wanted(k)]
    return c, {"ok": True, "found": len(docs), "skipped": len(listing) - len(docs), "sample": sorted(docs)[:5]}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, code, obj, ctype="application/json", extra=None):
        body = obj if isinstance(obj, (bytes, bytearray)) else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith(("application/json", "text/")) else ""))
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}") if n else {}
        except ValueError:
            return {}

    def static(self, name, ctype, cache="no-cache"):
        p = os.path.join(APP, name)
        if not os.path.isfile(p):
            return self.send(404, {"error": "not found"})
        with open(p, "rb") as f:
            data = f.read()
        if name == "index.html":
            data = data.replace(b"__APP_VERSION__", version().encode())
        return self.send(200, data, ctype, {"Cache-Control": cache})

    def do_HEAD(self):
        m = re.fullmatch(r"/file/(\d+)", urllib.parse.urlparse(self.path).path)
        if not m:
            return self.do_GET()
        r = I.q1("SELECT path FROM docs WHERE id=?", int(m.group(1)))
        try:  # only ask the PC whether the file is there – don't transfer it
            ok = bool(r) and I.source().exists(r["path"])
        except Exception:  # noqa: BLE001
            I.reset_source()
            ok = None
        self.send_response(200 if ok else 404 if ok is False else 503)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        p, qs = u.path, urllib.parse.parse_qs(u.query)
        if p in ("/", "/index.html", "/library", "/library/"):
            return self.static("index.html", "text/html")
        if p == "/theme.css":
            return self.static("theme.css", "text/css")
        if p == "/fonts/InterVariable.woff2":
            return self.static("fonts/InterVariable.woff2", "font/woff2", "public, max-age=31536000, immutable")
        if p == "/api/status":
            return self.send(200, status())
        if p == "/api/docs":
            rows = I.q("SELECT * FROM docs WHERE gone=0 ORDER BY COALESCE(NULLIF(date,''), '0') DESC, mtime DESC")
            return self.send(200, {"docs": [light(r) for r in rows], "cats": [{"name": n, "icon": rules.CAT_ICON[n]} for n in rules.CAT_NAMES],
                                   "tags": rules.TAG_NAMES})
        if p == "/api/search":
            hits = search((qs.get("q") or [""])[0])
            return self.send(200, {"hits": [{"id": i, "snip": s} for i, s in hits]})
        m = re.fullmatch(r"/api/doc/(\d+)", p)
        if m:
            r = I.q1("SELECT * FROM docs WHERE id=?", int(m.group(1)))
            if not r:
                return self.send(404, {"error": "not found"})
            d = light(r)
            d["text"] = (r["text"] or "")[:30000]
            try:
                d["win_path"] = I.source().win_path(r["path"]) if I.share_cfg().get("unc") else r["path"]
            except Exception:  # noqa: BLE001
                d["win_path"] = r["path"]
            return self.send(200, d)
        m = re.fullmatch(r"/thumb/(\d+)", p)
        if m:
            f = os.path.join(I.THUMBS, f"{int(m.group(1))}.jpg")
            if not os.path.exists(f):
                return self.send(404, {"error": "no preview"})
            with open(f, "rb") as fh:
                return self.send(200, fh.read(), "image/jpeg", {"Cache-Control": "private, max-age=86400"})
        m = re.fullmatch(r"/file/(\d+)", p)
        if m:
            r = I.q1("SELECT path, ext FROM docs WHERE id=?", int(m.group(1)))
            if not r:
                return self.send(404, {"error": "not found"})
            try:
                data = I.source().read(r["path"])
            except Exception as e:  # noqa: BLE001
                I.reset_source()
                return self.send(503, {"error": I.nice_err(e)})
            name = r["path"].rsplit("/", 1)[-1]
            disp = ("attachment" if qs.get("dl") else "inline") + "; filename*=UTF-8''" + urllib.parse.quote(name)
            return self.send(200, data, I.EXTS.get(r["ext"], mimetypes.guess_type(name)[0] or "application/octet-stream"),
                             {"Content-Disposition": disp, "Cache-Control": "private, no-store"})
        return self.send(404, {"error": "not found"})

    def do_PATCH(self):
        m = re.fullmatch(r"/api/doc/(\d+)", urllib.parse.urlparse(self.path).path)
        if not m:
            return self.send(404, {"error": "not found"})
        did, b = int(m.group(1)), self.body()
        vals = {k: b[k] for k in I.EDITABLE if k in b}
        if "tags" in vals:
            vals["tags"] = [str(t).strip()[:30] for t in vals["tags"] if str(t).strip()][:12]
        if "cat" in vals and vals["cat"] not in rules.CAT_NAMES:
            return self.send(400, {"error": "unknown category"})
        I.set_fields(did, vals, by_user=True)
        r = I.q1("SELECT * FROM docs WHERE id=?", did)
        return self.send(200, light(r) if r else {})

    def do_POST(self):
        p, b = urllib.parse.urlparse(self.path).path, self.body()
        if p == "/api/test":
            _, res = test_share(b)
            return self.send(200 if res.get("ok") else 400, res)
        if p == "/api/settings":
            cfg = I.load_cfg()
            if any(k in b for k in ("unc", "user", "pass", "local")):
                c, res = test_share(b)
                if not res.get("ok"):
                    return self.send(400, res)
                c["every"] = max(30, int(b.get("every") or c.get("every") or 60))
                cfg["sync"] = c
            else:
                res = {"ok": True}
            if "ai_model" in b:
                cfg["ai_model"] = str(b["ai_model"] or "")
            if "ai_off" in b:
                cfg["ai_off"] = bool(b["ai_off"])
            I.save_cfg(cfg)
            I.reset_source()
            I._AI["t"] = 0
            threading.Thread(target=I.scan, daemon=True).start()
            I.AIWAKE.set()
            return self.send(200, res)
        if p == "/api/rescan":
            threading.Thread(target=I.scan, daemon=True).start()
            I.ex("UPDATE docs SET state='new' WHERE state='error'")
            I.WAKE.set()
            return self.send(200, {"ok": True})
        if p == "/api/resort":
            ids = [int(i) for i in b.get("ids") or []]
            if ids:
                I.ex(f"UPDATE docs SET ai=0 WHERE id IN ({','.join('?' * len(ids))})", *ids)
            else:
                I.ex("UPDATE docs SET ai=0 WHERE gone=0")
            I.AIWAKE.set()
            return self.send(200, {"ok": True})
        m = re.fullmatch(r"/api/doc/(\d+)/reset", p)
        if m:  # forget my edits of these fields and let the sorting decide again
            did = int(m.group(1))
            r = I.q1("SELECT manual FROM docs WHERE id=?", did)
            keep = [f for f in json.loads(r["manual"] or "[]") if f not in (b.get("fields") or I.EDITABLE)]
            I.ex("UPDATE docs SET manual=?, state='new', ai=0, sha='' WHERE id=?", json.dumps(keep), did)
            I.WAKE.set()
            return self.send(200, {"ok": True})
        return self.send(404, {"error": "not found"})


if __name__ == "__main__":
    I.start()
    print(f"Doc Sorter {version()} on :{PORT}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
