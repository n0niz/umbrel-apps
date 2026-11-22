"""Doc Sorter index: reads the shared Windows folder, never writes to it and keeps no copies.

Stored on the Umbrel (in the app's data folder): the recognised text, the sorting (category,
tags, sender, date, amount, deadline, title), your own edits and one small preview image per
document. The files themselves stay only on the PC; opening one reads it live from the share.

Pipeline: scan (list files, every minute) -> read (text via pdftotext, OCR with tesseract for
scans and photos, preview image) -> sort (instant rules, then the AI model from Ollama if it is
there). A renamed or moved file keeps its sorting and your edits (recognised by its content).
"""
import hashlib
import importlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

import facts
import rules

DATA = os.environ.get("DATA_DIR", "/data")
DB_FILE = os.path.join(DATA, "index.db")
THUMBS = os.path.join(DATA, "thumbs")
PYLIB = os.path.join(DATA, "pylib")
CFG_FILE = os.path.join(DATA, "config.json")
OLLAMA = os.environ.get("OLLAMA_URL", "http://ollama_ollama_1:11434")
os.makedirs(THUMBS, exist_ok=True)
if PYLIB not in sys.path:
    sys.path.insert(0, PYLIB)

EXTS = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".tif": "image/tiff", ".tiff": "image/tiff", ".webp": "image/webp", ".gif": "image/gif",
        ".bmp": "image/bmp", ".txt": "text/plain"}
SKIP = re.compile(r"^(~\$|\.|thumbs\.db$|desktop\.ini$|\$recycle\.bin$|system volume information$)", re.I)
MAX_BYTES = 150 * 1024 * 1024
EDITABLE = ("title", "cat", "tags", "sender", "date", "amount", "due", "note")

LOCK = threading.RLock()
WAKE = threading.Event()
AIWAKE = threading.Event()
RUN = {"scan": "", "error": "", "online": None, "last": 0, "listed": 0, "phase": "", "installing": False,
       "ai": "", "ai_error": "", "current": ""}


# ---------------------------------------------------------------- config
def load_cfg():
    try:
        with open(CFG_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_cfg(c):
    tmp = CFG_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(c, f, indent=1)
    os.replace(tmp, CFG_FILE)


def share_cfg():
    c = load_cfg()
    s = dict(c.get("sync") or {})  # carried over from the Paperless-based versions
    s.setdefault("every", 60)
    return s


# ---------------------------------------------------------------- database
DB = sqlite3.connect(DB_FILE, check_same_thread=False, isolation_level=None)
DB.row_factory = sqlite3.Row
DB.execute("PRAGMA journal_mode=WAL")
DB.executescript("""
CREATE TABLE IF NOT EXISTS docs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE, size INTEGER, mtime INTEGER, sha TEXT,
  ext TEXT, pages INTEGER, text TEXT DEFAULT '', title TEXT DEFAULT '', cat TEXT DEFAULT '',
  tags TEXT DEFAULT '[]', sender TEXT DEFAULT '', date TEXT DEFAULT '', amount TEXT DEFAULT '',
  due TEXT DEFAULT '', summary TEXT DEFAULT '', note TEXT DEFAULT '', manual TEXT DEFAULT '[]',
  state TEXT DEFAULT 'new', ai INTEGER DEFAULT 0, err TEXT DEFAULT '', added REAL, seen REAL,
  miss INTEGER DEFAULT 0, gone REAL DEFAULT 0, ocr INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS docs_state ON docs(state);
CREATE INDEX IF NOT EXISTS docs_sha ON docs(sha);
""")
try:
    DB.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(title, sender, tags, text, path, tokenize='unicode61 remove_diacritics 2')")
    FTS = True
except sqlite3.OperationalError:
    FTS = False


def q(sql, *a):
    with LOCK:
        return DB.execute(sql, a).fetchall()


def q1(sql, *a):
    with LOCK:
        return DB.execute(sql, a).fetchone()


def ex(sql, *a):
    with LOCK:
        return DB.execute(sql, a)


def fts_update(did):
    if not FTS:
        return
    r = q1("SELECT * FROM docs WHERE id=?", did)
    with LOCK:
        DB.execute("DELETE FROM fts WHERE rowid=?", (did,))
        if r and not r["gone"]:
            DB.execute("INSERT INTO fts(rowid,title,sender,tags,text,path) VALUES (?,?,?,?,?,?)",
                       (did, r["title"], r["sender"], " ".join(json.loads(r["tags"] or "[]")), r["text"], r["path"]))


def set_fields(did, vals, by_user=False):
    """Update sorting fields. Fields the user edited are never overwritten by rules or AI."""
    r = q1("SELECT manual FROM docs WHERE id=?", did)
    if not r:
        return
    manual = set(json.loads(r["manual"] or "[]"))
    upd = {}
    for k, v in vals.items():
        if k not in EDITABLE and k not in ("summary",):
            continue
        if not by_user and k in manual:
            continue
        if k in ("tags", "amount", "due"):
            v = json.dumps(v, ensure_ascii=False) if v not in ("", None) else ("[]" if k == "tags" else "")
        upd[k] = v if v is not None else ""
        if by_user:
            manual.add(k)
    if not upd:
        return
    upd["manual"] = json.dumps(sorted(manual))
    ex(f"UPDATE docs SET {', '.join(k + '=?' for k in upd)} WHERE id=?", *upd.values(), did)
    fts_update(did)


# ---------------------------------------------------------------- share access
def parse_unc(s):
    s = (s or "").strip().replace("/", "\\")
    m = re.match(r"^\\\\([^\\]+)\\([^\\]+)(?:\\(.*))?$", s)
    if not m:
        raise ValueError("Write the folder like \\\\PC-NAME\\Share (or \\\\192.168.178.20\\Share\\Subfolder)")
    return m.group(1), m.group(2), (m.group(3) or "").strip("\\")


def pip_module(mod, pkg):
    try:
        return importlib.import_module(mod)
    except ImportError:
        pass
    RUN["installing"] = True
    try:
        os.makedirs(PYLIB, exist_ok=True)
        r = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-cache-dir",
                            "--target", PYLIB, pkg], capture_output=True, text=True, timeout=900)
        if r.returncode:
            raise RuntimeError(f"Could not install {pkg}: " + (r.stderr or r.stdout).strip()[-300:])
        importlib.invalidate_caches()
        return importlib.import_module(mod)
    finally:
        RUN["installing"] = False


class Smb:
    def __init__(self, c):
        self.host, self.share, self.sub = parse_unc(c.get("unc"))
        self.base = f"\\\\{self.host}\\{self.share}" + (f"\\{self.sub}" if self.sub else "")
        self.cli = pip_module("smbclient", "smbprotocol>=1.13")
        self.cli.register_session(self.host, username=c.get("user") or None, password=c.get("pass") or None,
                                  port=int(c.get("port") or 445), connection_timeout=15)
        self.label = self.base

    def walk(self):
        out = {}

        def rec(path, rel, depth):
            for e in self.cli.scandir(path):
                n = e.name
                if n in (".", "..") or SKIP.match(n):
                    continue
                if e.is_dir():
                    if depth < 12:
                        rec(path + "\\" + n, rel + n + "/", depth + 1)
                elif e.is_file():
                    st = e.stat()
                    out[rel + n] = [int(st.st_size), int(st.st_mtime)]
        rec(self.base, "", 0)
        return out

    def win_path(self, rel):
        return self.base + "\\" + rel.replace("/", "\\")

    def read(self, rel):
        with self.cli.open_file(self.win_path(rel), mode="rb") as f:
            return f.read()

    def exists(self, rel):
        self.cli.stat(self.win_path(rel))
        return True


class Local:
    """A folder on the Umbrel itself (used by the tests)."""

    def __init__(self, c):
        self.root = c["local"]
        if not os.path.isdir(self.root):
            raise FileNotFoundError(self.root)
        self.label = self.root

    def walk(self):
        out = {}
        for d, dirs, files in os.walk(self.root):
            dirs[:] = [x for x in dirs if not SKIP.match(x)]
            for n in files:
                if not SKIP.match(n):
                    p = os.path.join(d, n)
                    st = os.stat(p)
                    out[os.path.relpath(p, self.root).replace(os.sep, "/")] = [int(st.st_size), int(st.st_mtime)]
        return out

    def win_path(self, rel):
        return os.path.join(self.root, rel)

    def read(self, rel):
        with open(os.path.join(self.root, rel), "rb") as f:
            return f.read()

    def exists(self, rel):
        if not os.path.exists(os.path.join(self.root, rel)):
            raise FileNotFoundError(rel)
        return True


_SRC = {"key": None, "src": None}


def source(c=None):
    c = c or share_cfg()
    key = json.dumps([c.get("local"), c.get("unc"), c.get("user"), c.get("pass")])
    if _SRC["key"] != key or _SRC["src"] is None:
        _SRC.update(key=key, src=Local(c) if c.get("local") else Smb(c))
    return _SRC["src"]


def reset_source():
    _SRC.update(key=None, src=None)
    try:
        import smbclient
        smbclient.reset_connection_cache()
    except Exception:  # noqa: BLE001
        pass


def wanted(rel):
    return os.path.splitext(rel)[1].lower() in EXTS


def nice_err(e):
    t = f"{type(e).__name__}: {e}"
    low = t.lower()
    if isinstance(e, ValueError):
        return str(e)[:300]
    if "logon" in low and "fail" in low:
        return "Windows did not accept the user name or password (Microsoft account: e-mail address and account password, not the PIN)."
    if "bad_network_name" in low or "badnetworkname" in low:
        return "The PC answers, but there is no share with that name."
    if "access_denied" in low or "accessdenied" in low:
        return "Windows refused access – give the user Read permission on the share and on the folder's Security tab."
    if "gaierror" in low or "name or service not known" in low or "no address associated" in low:
        return "The PC name was not found – use its IP address instead, e.g. \\\\192.168.178.20\\Documents."
    if "timed out" in low or "timeout" in low or "refused" in low or "unreachable" in low or "no route" in low:
        return "The PC is not reachable – is it switched on (not asleep) and on the same network?"
    if "object_name_not_found" in low or "object_path_not_found" in low or "filenotfound" in low:
        return "The folder was not found on the share."
    return t[:300]


# ---------------------------------------------------------------- scan
def scan():
    c = share_cfg()
    if not (c.get("unc") or c.get("local")):
        RUN.update(online=None, error="")
        return
    RUN["phase"] = "looking for new and changed files"
    try:
        src = source(c)
        listing = {k: v for k, v in src.walk().items() if wanted(k)}
    except Exception as e:  # noqa: BLE001
        reset_source()
        RUN.update(online=False, error=nice_err(e), phase="", last=time.time())
        return
    RUN.update(online=True, error="", listed=len(listing), last=time.time())
    now = time.time()
    rows = {r["path"]: r for r in q("SELECT id,path,size,mtime,gone,miss FROM docs")}
    present = [p for p, r in rows.items() if not r["gone"]]
    if present and not listing:
        RUN.update(error="The folder looks empty – nothing was changed in the index.", phase="")
        return
    missing = [p for p in present if p not in listing]
    mass = len(missing) > 5 and len(missing) > 0.5 * len(present)
    for rel, (size, mtime) in listing.items():
        r = rows.get(rel)
        if r is None:
            ex("INSERT INTO docs(path,size,mtime,ext,state,added,seen) VALUES (?,?,?,?, 'new', ?, ?)",
               rel, size, mtime, os.path.splitext(rel)[1].lower(), now, now)
        elif r["gone"] or r["miss"] or [r["size"], r["mtime"]] != [size, mtime]:
            changed = [r["size"], r["mtime"]] != [size, mtime]
            ex("UPDATE docs SET size=?, mtime=?, gone=0, miss=0, seen=?" + (", state='new'" if changed else "") + " WHERE id=?",
               size, mtime, now, r["id"])
            if r["gone"]:
                fts_update(r["id"])
    for rel in missing:
        r = rows[rel]
        miss = (r["miss"] or 0) + 1
        if miss >= 2 and not mass:  # gone from the PC: hide it (kept 30 days in case it comes back)
            ex("UPDATE docs SET miss=?, gone=? WHERE id=?", miss, now, r["id"])
            fts_update(r["id"])
        else:
            ex("UPDATE docs SET miss=? WHERE id=?", miss, r["id"])
    ex("DELETE FROM docs WHERE gone>0 AND gone<?", now - 30 * 86400)
    RUN["phase"] = ""
    if q1("SELECT 1 FROM docs WHERE state='new' AND gone=0 LIMIT 1"):
        WAKE.set()


# ---------------------------------------------------------------- read: text, OCR, preview
def run(cmd, timeout=180, data=None):
    r = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout)
    return r.stdout if r.returncode == 0 else b""


def have(tool):
    from shutil import which
    return which(tool) is not None


def ocr_image(path):
    if not have("tesseract"):
        return ""
    return run(["tesseract", path, "-", "-l", "deu+eng", "--psm", "1"], timeout=240).decode("utf-8", "replace")


def thumb_image(src, dst):
    for tool in ("magick", "convert"):
        if have(tool):
            run([tool, src + "[0]", "-auto-orient", "-thumbnail", "420x560", "-background", "white", "-flatten", "-quality", "78", dst], timeout=60)
            if os.path.exists(dst):
                return True
    try:
        Image = pip_module("PIL.Image", "pillow")
        with Image.open(src) as im:
            im.thumbnail((420, 560))
            im.convert("RGB").save(dst, "JPEG", quality=78)
        return True
    except Exception:  # noqa: BLE001
        return False


def read_doc(r, data):
    """-> text, pages, used_ocr; writes the preview image."""
    ext, did = r["ext"], r["id"]
    thumb = os.path.join(THUMBS, f"{did}.jpg")
    with tempfile.TemporaryDirectory() as tmp:
        f = os.path.join(tmp, "doc" + ext)
        with open(f, "wb") as o:
            o.write(data)
        if ext == ".txt":
            return data.decode("utf-8", "replace")[:200000], 1, False
        if ext == ".pdf":
            pages = 1
            info = run(["pdfinfo", f], timeout=30).decode("utf-8", "replace")
            m = re.search(r"Pages:\s+(\d+)", info)
            if m:
                pages = int(m.group(1))
            text = run(["pdftotext", "-layout", "-l", "12", f, "-"], timeout=120).decode("utf-8", "replace")
            run(["pdftoppm", "-jpeg", "-jpegopt", "quality=78", "-f", "1", "-l", "1", "-scale-to", "560", f, os.path.join(tmp, "t")], timeout=60)
            t = next((os.path.join(tmp, x) for x in os.listdir(tmp) if x.startswith("t") and x.endswith(".jpg")), None)
            if t:
                os.replace(t, thumb)
            used = False
            if len(re.sub(r"\s+", "", text)) < 60:  # a scan without text layer: OCR the first pages
                run(["pdftoppm", "-r", "220", "-gray", "-png", "-f", "1", "-l", "3", f, os.path.join(tmp, "o")], timeout=240)
                imgs = sorted(os.path.join(tmp, x) for x in os.listdir(tmp) if x.startswith("o") and x.endswith(".png"))
                text = "\n\f".join(ocr_image(i) for i in imgs)
                used = True
            return text[:200000], pages, used
        # images
        thumb_image(f, thumb)
        return ocr_image(f)[:200000], 1, True


def process_one(r):
    src = source()
    RUN["current"] = r["path"]
    if (r["size"] or 0) > MAX_BYTES:
        ex("UPDATE docs SET state='error', err=? WHERE id=?", f"larger than {MAX_BYTES // 1048576} MB – skipped", r["id"])
        return
    data = src.read(r["path"])
    sha = hashlib.sha256(data).hexdigest()
    # same content as a document that just disappeared (renamed / moved): keep its sorting and edits
    old = q1("SELECT * FROM docs WHERE sha=? AND id<>? AND (gone>0 OR miss>0) ORDER BY gone DESC LIMIT 1", sha, r["id"])
    if old:
        keep = {k: old[k] for k in ("text", "pages", "title", "cat", "tags", "sender", "date", "amount", "due", "summary", "note", "manual", "ai", "ocr")}
        name_changed = old["path"].rsplit("/", 1)[-1] != r["path"].rsplit("/", 1)[-1]
        manual = set(json.loads(old["manual"] or "[]"))
        ex("DELETE FROM docs WHERE id=?", old["id"])
        if FTS:
            ex("DELETE FROM fts WHERE rowid=?", old["id"])
        ex(f"UPDATE docs SET sha=?, state='sorted', err='', {', '.join(k + '=?' for k in keep)} WHERE id=?", sha, *keep.values(), r["id"])
        ot, nt = os.path.join(THUMBS, f"{old['id']}.jpg"), os.path.join(THUMBS, f"{r['id']}.jpg")
        if os.path.exists(ot):
            os.replace(ot, nt)
        if name_changed and "title" not in manual:
            nr = q1("SELECT * FROM docs WHERE id=?", r["id"])
            set_fields(r["id"], {"title": rules.title(r["path"].rsplit("/", 1)[-1], nr["cat"], nr["sender"], nr["date"])})
        fts_update(r["id"])
        return
    if r["sha"] == sha and r["text"]:  # only touched, content unchanged
        ex("UPDATE docs SET state='sorted' WHERE id=?", r["id"])
        return
    text, pages, used = read_doc(r, data)
    name = r["path"].rsplit("/", 1)[-1]
    folder = r["path"].rsplit("/", 1)[0] if "/" in r["path"] else ""
    file_date = time.strftime("%Y-%m-%d", time.localtime(r["mtime"] or time.time()))
    s = rules.sort(text, name, folder, file_date)
    f = facts.extract(text, s["date"])
    # on payslips and bank statements the "amount" would be a salary or a balance – not something to pay
    amt = f.get("amount") if s["cat"] not in ("Lohnabrechnung", "Kontoauszug") else None
    due = f.get("deadline")
    ex("UPDATE docs SET sha=?, text=?, pages=?, ocr=?, state=?, err='', ai=0 WHERE id=?",
       sha, text, pages, 1 if used else 0, "sorted" if not ai_ready() else "text", r["id"])
    set_fields(r["id"], {**s,
                         "amount": {"v": amt["v"], "c": amt.get("c") or "EUR", "k": amt.get("kind"), "p": amt.get("p")} if amt else "",
                         "due": {"d": due["d"], "k": due.get("kind")} if due else ""})
    AIWAKE.set()


def worker():
    while True:
        WAKE.wait(20)
        WAKE.clear()
        while True:
            r = q1("SELECT * FROM docs WHERE state='new' AND gone=0 ORDER BY mtime DESC LIMIT 1")
            if not r:
                break
            RUN["phase"] = "reading documents"
            try:
                process_one(r)
            except Exception as e:  # noqa: BLE001
                msg = nice_err(e)
                if any(w in msg for w in ("not reachable", "not found –", "did not accept")):
                    RUN.update(online=False, error=msg)
                    reset_source()
                    break  # PC gone: try again later
                ex("UPDATE docs SET state='error', err=? WHERE id=?", msg, r["id"])
        RUN.update(phase="", current="")


def scan_loop():
    time.sleep(3)
    while True:
        try:
            scan()
        except Exception as e:  # noqa: BLE001
            RUN["error"] = nice_err(e)
        time.sleep(max(30, int(share_cfg().get("every") or 60)))


# ---------------------------------------------------------------- AI (Ollama, optional)
_AI = {"ok": None, "t": 0, "models": []}


def ai_model():
    c = load_cfg()
    return c.get("ai_model") or c.get("model") or ""


def ai_ready():
    if load_cfg().get("ai_off"):
        return False
    if time.time() - _AI["t"] > 60:
        _AI["t"] = time.time()
        try:
            with urllib.request.urlopen(OLLAMA + "/api/tags", timeout=4) as r:
                _AI["models"] = [m["name"] for m in json.load(r).get("models", [])]
            _AI["ok"] = True
        except Exception:  # noqa: BLE001
            _AI["ok"], _AI["models"] = False, []
    m = ai_model()
    return bool(_AI["ok"] and m and any(x == m or x.split(":")[0] == m.split(":")[0] for x in _AI["models"]))


PROMPT = """Du sortierst private Dokumente. Antworte NUR mit JSON:
{{"title": "kurzer, sprechender Titel (max. 60 Zeichen, z.B. 'Nebenkostenabrechnung 2025')",
 "category": "eine aus: {cats}",
 "tags": ["1-3 aus: {tags}"],
 "sender": "Absender (Firma/Behörde/Person), leer wenn unklar",
 "date": "Datum des Dokuments YYYY-MM-DD oder leer",
 "summary": "ein Satz auf Deutsch: worum geht es, was ist zu tun"}}

Dateiname: {name}
Ordner: {folder}
Text:
{text}"""


def ai_sort(r):
    name = r["path"].rsplit("/", 1)[-1]
    folder = r["path"].rsplit("/", 1)[0] if "/" in r["path"] else ""
    text = re.sub(r"[ \t]{2,}", " ", r["text"] or "")[:3500] or "(kein Text erkannt)"
    model = ai_model()
    body = {"model": model, "stream": False, "format": "json", "keep_alive": "15m",
            "options": {"temperature": 0.1, "num_ctx": 4096},
            "messages": [{"role": "user", "content": PROMPT.format(cats=", ".join(rules.CAT_NAMES), tags=", ".join(rules.TAG_NAMES),
                                                                   name=name, folder=folder, text=text)}]}
    if re.search(r"qwen3|deepseek-r1|gpt-oss|magistral|gemma4|gemma-4|granite4|phi4-reasoning", model, re.I):
        body["think"] = False
    req = urllib.request.Request(OLLAMA + "/api/chat", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as resp:
        out = json.loads(json.load(resp)["message"]["content"])
    cat = out.get("category") if out.get("category") in rules.CAT_NAMES else None
    tags = []
    for t in out.get("tags") or []:
        t = str(t).strip()[:30]
        hit = next((x for x in rules.TAG_NAMES if x.lower() == t.lower()), None)
        if (hit or t) and (hit or t) not in tags:
            tags.append(hit or t)
    vals = {"summary": str(out.get("summary") or "")[:300]}
    if out.get("title"):
        vals["title"] = str(out["title"]).strip()[:120]
    rule_cat = rules.category(r["text"] or "", name)
    # an unsure AI ("Sonstiges") doesn't undo a clear rule hit
    vals["cat"] = rule_cat if (not cat or (cat == rules.OTHER[0] and rule_cat != rules.OTHER[0])) else cat
    merged = [t for t in rules.tags(r["text"] or "", name, folder)]
    for t in tags:
        if t not in merged:
            merged.append(t)
    vals["tags"] = merged[:5]
    if out.get("sender"):
        vals["sender"] = str(out["sender"]).strip()[:80]
    if re.fullmatch(r"\d{4}-\d\d-\d\d", str(out.get("date") or "")):
        vals["date"] = out["date"]
    set_fields(r["id"], vals)
    ex("UPDATE docs SET ai=1, state='sorted' WHERE id=?", r["id"])


def ai_loop():
    time.sleep(10)
    while True:
        AIWAKE.wait(30)
        AIWAKE.clear()
        if not ai_ready():
            if q1("SELECT 1 FROM docs WHERE state='text' LIMIT 1"):
                ex("UPDATE docs SET state='sorted' WHERE state='text'")  # no AI: the rules' sorting stays
            RUN["ai"] = ""
            continue
        while ai_ready():
            r = q1("SELECT * FROM docs WHERE (state='text' OR (state='sorted' AND ai=0)) AND gone=0 ORDER BY mtime DESC LIMIT 1")
            if not r:
                break
            RUN["ai"] = r["path"]
            try:
                ai_sort(r)
                RUN["ai_error"] = ""
            except Exception as e:  # noqa: BLE001
                RUN["ai_error"] = nice_err(e)
                ex("UPDATE docs SET ai=-1, state='sorted' WHERE id=?", r["id"])  # keep the rules' result, don't retry forever
        RUN["ai"] = ""


def start():
    for fn in (scan_loop, worker, ai_loop):
        threading.Thread(target=fn, daemon=True).start()
