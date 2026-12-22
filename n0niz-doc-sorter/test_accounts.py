"""Run with python n0niz-doc-sorter/test_accounts.py on a development host."""
import http.client
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

APP = Path(__file__).resolve().parent / "app"
ROOT = "/doc-sorter/"


def request(path, cookie="", body=None, method=None, status=200):
    c = http.client.HTTPConnection("127.0.0.1", 18080, timeout=5)
    c.request(method or ("GET" if body is None else "POST"), ROOT + path,
              None if body is None else json.dumps(body),
              {"Cookie": cookie, "X-Doc-Sorter": "1"})
    r = c.getresponse()
    data = r.read()
    assert r.status == status, (path, r.status, data[:80])
    assert "no-store" in r.getheader("Cache-Control")
    return r.getheader("Set-Cookie", "").split(";")[0], data


def check(data):
    code = process.stdout.readline().strip().split()[-1]
    pw = "owner-test-12345"
    other = "work-test-12345"
    request("owner/api/docs", status=401)
    request("login", body={"code":"wrong"}, status=403)
    owner, _ = request("login", body={"code":code,"password":pw,"work":other})
    request("login", body={"user":"owner","password":other}, status=403)
    work, _ = request("login", body={"user":"work","password":other})
    for i in range(100):
        if all((d / "index.db").exists() for d in (data, data/"work")):
            time.sleep(.25)
            break
        time.sleep(.05)
    assert json.loads((data/"work/config.json").read_text())["ai_off"]
    assert json.loads(request("work/api/docs",work)[1])["docs"] == []
    for folder, title in [(data,"private"), (data/"work","business")]:
        with sqlite3.connect(folder/"index.db") as db:
            db.execute("INSERT INTO docs(id,path,title,state,ai) VALUES(1,?,?,'sorted',1)", (title+".txt",title))
        (folder/"thumbs/1.jpg").write_bytes(title.encode())
    for user, cookie, title, foreign in [("owner",owner,b"private","work"),("work",work,b"business","owner")]:
        for suffix in ("api/docs","api/search?q=test","api/status","api/doc/1","thumb/1","file/1"):
            request(f"{foreign}/{suffix}",cookie,status=401)
        request(f"{foreign}/file/1",cookie,method="HEAD",status=401)
        request(f"{foreign}/api/doc/1",cookie,{"title":"oops"},"PATCH",401)
        request(f"{user}/api/test",cookie,{"local":str(data)},status=403)
        assert title in request(user+"/api/docs",cookie)[1]
        assert request(user+"/thumb/1",cookie)[1] == title
        assert title in request(user+"/api/doc/1",cookie)[1]
    request("logout",work,{})
    request("work/api/docs",work,status=401)
    request("owner/api/docs",owner)
    print("Account isolation checks passed")


with tempfile.TemporaryDirectory() as tmp:
    process = subprocess.Popen([sys.executable,"-u",str(APP/"accounts.py")],
        env=dict(os.environ,DATA_DIR=tmp,PORT="18080",OLLAMA_URL="http://127.0.0.1:1"),
        start_new_session=True,stdout=subprocess.PIPE,text=True)
    try:
        check(Path(tmp))
    finally:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait()
