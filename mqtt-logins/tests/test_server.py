"""End to end against a fake Supervisor and broker, with the real Code.gs run in Node.

    pip install cryptography paho-mqtt pytest && pytest mqtt-logins/tests
"""
import base64, contextlib, hashlib, importlib.util, io, json, shutil, socket, subprocess, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import pytest

HERE = Path(__file__).parent.parent
ME, CLAUDE = "andrew-id", "supervisor-id"
REQ = dict(name="Test", order="FKN-0001", mac="BD00", to="a@example.com", subject="Hi", thread_id="1a2b",
           body="Hi,\nUsername: {{USERNAME}}\nPassword: {{PASSWORD}}\n<b>")


def serve(handler):
    s = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s.server_address[1]


class World:
    def __init__(self):
        self.options = {"logins": [{"username": "old", "password": "keepme"}], "certfile": "x", "customize": {"active": False}}
        self.restarts, self.mail, self.broker_ok, self.mail_mode = 0, [], True, "ok"
        self.checks, self.answer = [], {"ok": True, "match": True}


def check(stored, given):
    _, alg, n, salt, key = stored.split("$")
    return hashlib.pbkdf2_hmac(alg, given.encode(), base64.b64decode(salt), int(n), 64) == base64.b64decode(key)


def broker(w):
    s = socket.create_server(("127.0.0.1", 0))

    def client(c):
        with c:
            c.recv(1)
            n, shift = 0, 0
            while True:
                b = c.recv(1)[0]; n |= (b & 127) << shift; shift += 7
                if b < 128: break
            d = c.recv(n); p = 10; out = []
            for _ in range(3):
                k = int.from_bytes(d[p:p + 2], "big"); out.append(d[p + 2:p + 2 + k].decode()); p += 2 + k
            row = next((x for x in w.options["logins"] if x["username"] == out[1]), None)
            ok = w.broker_ok and row and row.get("password_pre_hashed") and check(row["password"], out[2])
            c.sendall(bytes([32, 2, 0, 0 if ok else 5])); time.sleep(.1)

    def loop():
        while True: threading.Thread(target=client, args=(s.accept()[0],), daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()
    return s.getsockname()[1]


@pytest.fixture
def app(tmp_path, monkeypatch):
    w = World()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def out(self, b):
            self.send_response(200); self.end_headers(); self.wfile.write(b)
        def do_GET(self):
            self.out(json.dumps({"result": "ok", "data": {"options": w.options, "ip_address": "127.0.0.1"}}).encode())
        def do_POST(self):
            b = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path == "/mail":
                m = json.loads(b)
                if "check" in json.loads(base64.b64decode(m["payload"])):
                    w.checks.append(m)
                    return self.out(json.dumps(w.answer).encode())
                w.mail.append(m)
                return self.out(b"<html>" if w.mail_mode == "html" else json.dumps({"ok": w.mail_mode == "ok", "error": "nope"}).encode())
            if self.path.endswith("/options"): w.options = json.loads(b)["options"]
            if self.path.endswith("/restart"): w.restarts += 1
            self.out(b'{"result":"ok","data":{}}')
    port = serve(H)
    for k, v in dict(DATA_DIR=str(tmp_path), SUPERVISOR_URL=f"http://127.0.0.1:{port}", INGRESS_GATEWAY="127.0.0.1",
                     BROKER_PORT=str(broker(w)), BROKER_WAIT="1", MAIL_PREFIX="http://").items(): monkeypatch.setenv(k, v)
    (tmp_path / "options.json").write_text(json.dumps({"approvers": [ME], "mail_url": f"http://127.0.0.1:{port}/mail"}))
    spec = importlib.util.spec_from_file_location("srv", HERE / "server.py"); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    m.signing_key(); base = f"http://127.0.0.1:{serve(m.Handler)}"; w.dir, w.mod = tmp_path, m

    def call(path, body=None, user=CLAUDE, header=True):
        r = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), headers={"X-Remote-User-Id": user, **({"X-Requested-With": "mqtt-logins"} if header else {})})
        try:
            with urllib.request.urlopen(r) as x: return x.status, json.loads(x.read())
        except urllib.error.HTTPError as e: return e.code, json.loads(e.read())

    def finish(**extra):
        rid = call("/api/requests", {**REQ, **extra})[1]["id"]
        assert call(f"/api/requests/{rid}/approve", {}, ME)[0] == 202
        for _ in range(200):
            r = next(x for x in call("/api/status")[1]["requests"] if x["id"] == rid)
            if r["status"] != "working": return r
            time.sleep(.05)
    w.call, w.finish = call, finish
    return w


def sent_body(w): return json.loads(base64.b64decode(w.mail[-1]["payload"]))["body"]


def test_issue_and_secrecy(app):
    out = io.StringIO()
    with contextlib.redirect_stdout(out): r = app.finish()
    assert r["status"] == "done" and r["username"] == "test-0001-bd00"
    pw = sent_body(app).split("Password: ")[1].split("\n")[0]
    old, new = app.options["logins"]
    assert old == {"username": "old", "password": "keepme"} and app.options["certfile"] == "x"
    assert check(new["password"], pw) and len(pw) == 14
    everywhere = out.getvalue() + json.dumps(app.call("/api/status")[1]) + json.dumps(app.options) + "".join(f.read_text() for f in app.dir.iterdir())
    assert pw not in everywhere


def test_only_the_approver_can_approve(app):
    rid = app.call("/api/requests", REQ)[1]["id"]
    for user in (CLAUDE, "", "someone"): assert app.call(f"/api/requests/{rid}/approve", {}, user)[0] == 403
    assert app.call(f"/api/requests/{rid}/approve", {}, ME, header=False)[0] == 400
    assert app.restarts == 0 and not app.mail


def test_cannot_run_twice_or_duplicate(app):
    rid = app.call("/api/requests", REQ)[1]["id"]
    assert app.call("/api/requests", REQ)[0] == 400
    assert app.call(f"/api/requests/{rid}/cancel", {})[0] == 200
    assert app.call(f"/api/requests/{rid}/approve", {}, ME)[0] == 409


def test_existing_login_needs_replace(app):
    app.finish(); assert "already exists" in app.finish()["detail"]
    assert app.finish(replace=True)["status"] == "done" and len(app.options["logins"]) == 2


def test_bad_login_is_rolled_back_and_not_emailed(app):
    app.broker_ok = False; r = app.finish()
    assert r["status"] == "failed" and len(app.options["logins"]) == 1 and not app.mail


@pytest.mark.parametrize("mode", ["html", "refuse"])
def test_email_failure_keeps_login(app, mode):
    app.mail_mode = mode; assert app.finish()["status"] == "email_failed" and len(app.options["logins"]) == 2


def test_test_request_cleans_up(app):
    assert app.finish(test=True)["status"] == "done" and len(app.options["logins"]) == 1 and len(app.mail) == 1


@pytest.mark.parametrize("bad", [{"to": "a@b.c, d@e.f"}, {"body": "x"}, {"subject": "a\nb"}, {"mac": "zz"}, {"name": ""}, {"body": REQ["body"] + "{{PASSWORD}}"}])
def test_bad_requests(app, bad): assert app.call("/api/requests", {**REQ, **bad})[0] == 400


def test_stdin_files_and_cancels_but_never_approves(app):
    out = io.StringIO()
    def say(*rows):
        with contextlib.redirect_stdout(out): app.mod.read_stdin(io.StringIO("\n".join(x if isinstance(x, str) else json.dumps(x) for x in rows) + "\n"))
    say(REQ, "junk", [], {**REQ, "approve": True, "status": "done", "name": "other"})
    rows = app.call("/api/status")[1]["requests"]
    assert [r["status"] for r in rows] == ["waiting", "waiting"] and app.restarts == 0
    say({"approve": rows[0]["id"]}, {"cancel": rows[0]["id"]}, {"cancel": "nope"})
    assert [r["status"] for r in app.call("/api/status")[1]["requests"]] == ["cancelled", "waiting"] and app.restarts == 0
    assert "waiting for approval" in out.getvalue() and out.getvalue().count("refused") == 3


def auto(w, on=True):
    f = w.dir / "options.json"; f.write_text(json.dumps({**json.loads(f.read_text()), "auto_approve": on}))


def settle(w, rid):
    for _ in range(200):
        r = next(x for x in w.call("/api/status")[1]["requests"] if x["id"] == rid)
        if r["status"] not in ("waiting", "working") or r["detail"].startswith("Needs a person"): return r
        time.sleep(.05)
    raise AssertionError(r)


def ask(w, **extra): return settle(w, w.call("/api/requests", {**REQ, **extra})[1]["id"])


def test_auto_is_off_unless_switched_on(app):
    for value in (False, "true", None):
        auto(app, value); app.call("/api/requests", {**REQ, "name": f"n{value}"})
    time.sleep(.3)
    assert not app.checks and app.restarts == 0 and {r["status"] for r in app.call("/api/status")[1]["requests"]} == {"waiting"}


def test_auto_issues_on_a_match_from_stdin(app):
    auto(app); app.mod.read_stdin(io.StringIO(json.dumps(REQ) + "\n"))
    r = settle(app, app.call("/api/status")[1]["requests"][0]["id"])
    assert r["status"] == "done" and r["approved_by"] == app.mod.AUTO and len(app.mail) == 1
    assert json.loads(base64.b64decode(app.checks[0]["payload"]))["check"] == {"order": "0001", "to": "a@example.com", "mac": "bd00"}


@pytest.mark.parametrize("answer", [{"ok": True, "match": False, "why": "nope"}, {"ok": True, "match": "yes"}, {"ok": True}, {"ok": False, "error": "x"}, []])
def test_auto_waits_unless_it_matches(app, answer):
    auto(app); app.answer = answer; r = ask(app)
    assert r["status"] == "waiting" and app.restarts == 0 and not app.mail
    assert app.call(f"/api/requests/{r['id']}/approve", {}, ME)[0] == 202


@pytest.mark.parametrize("extra", [{"replace": True}, {"test": True}, {"mac": ""}, {"order": ""}, {"order": "12a"}])
def test_auto_never_covers_these(app, extra):
    auto(app); assert ask(app, **extra)["status"] == "waiting" and not app.checks and app.restarts == 0


def test_auto_daily_limit(app):
    auto(app); app.mod.AUTO_PER_DAY = 1
    assert ask(app)["status"] == "done"
    r = ask(app, name="second"); assert r["status"] == "waiting" and "last day" in r["detail"]


NODE = r"""
const fs=require('fs'),c=require('crypto');const [,,src,mail,mod]=process.argv;let sent=[],seen={};
global.Utilities={DigestAlgorithm:{},Charset:{},computeDigest:(a,s)=>[...c.createHash('sha256').update(s).digest()].map(x=>x>127?x-256:x),base64Decode:s=>Buffer.from(s,'base64'),newBlob:b=>({getDataAsString:()=>b.toString('utf8')})};
global.CacheService={getScriptCache:()=>({get:k=>seen[k],put:(k,v)=>{seen[k]=v}})};global.Logger=console;
const msg=(from,tag)=>({isDraft:()=>false,getReplyTo:()=>'',getFrom:()=>from,reply:(b,o)=>sent.push([tag,o.from,o.htmlBody])});
global.GmailApp={getThreadById:()=>({getMessages:()=>[msg('A <a@example.com>','customer'),msg('Andrew <andrew@faikin.au>','us')]}),sendEmail:()=>sent.push(['new'])};
const run=new Function(fs.readFileSync(src,'utf8').replace('__MODULUS__',mod)+';return handle_')();
const b=JSON.parse(fs.readFileSync(mail,'utf8'));const t=f=>{try{return f()}catch(e){return e.message}};
const bad={payload:Buffer.from('{}').toString('base64'),sig:b.sig},flip={payload:b.payload,sig:(b.sig[0]==='0'?'1':'0')+b.sig.slice(1)};
console.log(JSON.stringify([t(()=>run(bad)),t(()=>run(flip)),t(()=>run(b)),t(()=>run(b)),sent]));
"""


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_mail_script_accepts_only_our_signature(app):
    app.finish(); f = app.dir / "mail.json"; f.write_text(json.dumps(app.mail[-1])); js = app.dir / "t.js"; js.write_text(NODE)
    out = json.loads(subprocess.run(["node", str(js), str(HERE / "apps-script/Code.gs"), str(f), app.mod.public_modulus()], capture_output=True, text=True, check=True).stdout)
    assert out[:4] == ["bad signature", "bad signature", {"ok": True}, "already sent"]
    assert len(out[4]) == 1 and out[4][0][:2] == ["customer", "andrew@faikin.au"] and "&lt;b&gt;" in out[4][0][2]


ORDER = {"name": "FKN-0001", "email": "A@example.com", "cancelledAt": None, "metafield": {"value": '["E8:3D:C1:E9:BD:00"]'}}
CHECK = r"""
const fs=require('fs');const [,,src,orders,asks]=process.argv;
const props={SHOPIFY_SHOP:'s',SHOPIFY_CLIENT_ID:'i',SHOPIFY_CLIENT_SECRET:'x'};
global.PropertiesService={getScriptProperties:()=>({getProperty:k=>props[k]})};global.CacheService={getScriptCache:()=>({get:()=>null,put:()=>{}})};
global.UrlFetchApp={fetch:u=>({getResponseCode:()=>200,getContentText:()=>JSON.stringify(/oauth/.test(u)?{access_token:'t'}:{data:{orders:{nodes:JSON.parse(orders)}}})})};
const f=new Function(fs.readFileSync(src,'utf8')+';return checkOrder_')();console.log(JSON.stringify(JSON.parse(asks).map(f)));
"""


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_mail_script_order_check():
    good = {"order": "0001", "to": "a@example.com", "mac": "bd00"}

    def run(orders, *asks):
        return [x["match"] for x in json.loads(subprocess.run(["node", "-e", CHECK, "x", str(HERE / "apps-script/Code.gs"), json.dumps(orders), json.dumps(asks)], capture_output=True, text=True, check=True).stdout)]
    assert run([ORDER], good, {**good, "to": "b@example.com"}, {**good, "mac": "bd01"}, {**good, "order": "1 OR x"}, {**good, "to": ""}) == [True, False, False, False, False]
    for change in ({"cancelledAt": "2026-01-01"}, {"email": None}, {"metafield": None}, {"metafield": {"value": "[]"}}, {"name": "FKN-00011"}):
        assert run([{**ORDER, **change}], good) == [False]
    assert run([], good) == [False] and run([ORDER, ORDER], good) == [False]
