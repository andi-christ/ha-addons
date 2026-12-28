"""
MQTT Logins: issues a customer login on the Mosquitto add-on and emails it.

An assistant (or anyone signed in to Home Assistant) files a REQUEST: who the
login is for and the email to send, with {{USERNAME}} and {{PASSWORD}} where
the details go. Nothing happens until an approver presses Approve on the page,
or, when the auto_approve option is on, the mail script finds that the order
number, email address and module MAC all match one Shopify order. Then this server makes the password, adds the login, restarts the broker,
checks the login works, and has the mail script send the email.

The password exists only in this process's memory and in the customer's email.
Mosquitto is given a hash. It is never logged, stored or returned by the API.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import paho.mqtt.client as mqtt
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

DATA = Path(os.environ.get("DATA_DIR", "/data"))
SUPERVISOR = os.environ.get("SUPERVISOR_URL", "http://supervisor")
TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
BROKER = os.environ.get("BROKER_SLUG", "core_mosquitto")
# Home Assistant's Ingress gateway. Nothing else may talk to this server, as
# the user headers are only trustworthy when they come from there.
GATEWAY = os.environ.get("INGRESS_GATEWAY", "172.30.32.2")
PORT = int(os.environ.get("PORT", "8099"))
WAIT = float(os.environ.get("BROKER_WAIT", "90"))
MAIL_PREFIX = os.environ.get("MAIL_PREFIX", "https://script.google.com/")
PAGE = Path(__file__).with_name("page.html")

ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
EMAIL = re.compile(r"^[^@\s<>,;\"]+@[^@\s<>,;\"]+\.[^@\s<>,;\"]+$")
ITERATIONS = 100000
AUTO = "Automatic order check"
AUTO_PER_DAY = 5   # each login restarts the broker; any more wait for a person

state_lock = threading.RLock()   # requests file
broker_lock = threading.Lock()   # one broker change at a time


def log(msg: str) -> None:
    print(f"[mqtt-logins] {msg}", flush=True)


def options() -> dict:
    f = DATA / "options.json"
    return json.loads(f.read_text()) if f.exists() else {}


# ---------------------------------------------------------------- requests


def load() -> list[dict]:
    f = DATA / "requests.json"
    return json.loads(f.read_text()) if f.exists() else []


def save(rows: list[dict]) -> None:
    tmp = DATA / "requests.tmp"
    tmp.write_text(json.dumps(rows[-200:], indent=1))
    tmp.replace(DATA / "requests.json")


def update(rid: str, **changes) -> None:
    with state_lock:
        rows = load()
        for r in rows:
            if r["id"] == rid:
                r.update(changes, updated=int(time.time()))
                log(f"{rid} {r['username']}: {r['status']}" + (f": {r['detail']}" if r["detail"] else ""))
        save(rows)


def file_request(b) -> dict:
    """Add a waiting request. Raises ValueError when it cannot be accepted."""
    if not isinstance(b, dict):
        raise ValueError("send a JSON object")
    r = make_request(b)
    with state_lock:
        rows = load()
        if any(x["username"] == r["username"] and x["status"] in ("waiting", "working") for x in rows):
            raise ValueError("a request for that login is already waiting")
        save(rows + [r])
    log(f"{r['id']} {r['username']}: waiting for approval")
    if options().get("auto_approve") is True:
        threading.Thread(target=auto_approve, args=(r,), daemon=True).start()
    return r


def start(rid: str, approved_by: str) -> dict | None:
    """Claim a waiting request and issue it. None if it is no longer waiting."""
    with state_lock:
        r = next((x for x in load() if x["id"] == rid and x["status"] == "waiting"), None)
        if not r:
            return None
        update(rid, status="working", detail="Starting", approved_by=approved_by, approved_at=int(time.time()))
    threading.Thread(target=issue, args=(r,), daemon=False).start()
    return r


def auto_approve(r: dict) -> None:
    """Issue without a person only on a full match. Anything else, errors included, stays waiting."""
    try:
        why = auto_refusal(r)
    except Exception as e:
        why = f"the order could not be checked ({type(e).__name__})"
    with state_lock:
        now = time.time()
        if not why and sum(x.get("approved_by") == AUTO and now - x.get("approved_at", 0) < 86400 for x in load()) >= AUTO_PER_DAY:
            why = f"{AUTO_PER_DAY} logins were already approved automatically in the last day"
        if not why:
            start(r["id"], AUTO)
        elif any(x["id"] == r["id"] and x["status"] == "waiting" for x in load()):
            update(r["id"], detail=f"Needs a person: {why}")


def auto_refusal(r: dict) -> str:
    """Why this request needs a person, or an empty string."""
    if r["test"]:
        return "it is a test"
    if r["replace"]:
        return "it replaces a password"
    if not r["order"].isdigit() or not r["mac"]:
        return "it has no order number or MAC"
    out = call_script({"check": {"order": r["order"], "to": r["to"], "mac": r["mac"]}})
    if out.get("match") is True:
        return ""
    return str(out.get("why") or "the order did not match")[:200]


def cancel(rid: str) -> bool:
    with state_lock:
        if not any(x["id"] == rid and x["status"] == "waiting" for x in load()):
            return False
        update(rid, status="cancelled", detail="")
    return True


def read_stdin(stream=None) -> None:
    """Requests from Home Assistant's app_stdin action. There is deliberately no way to approve here.

    With auto_approve on, a request is still only issued if Shopify agrees with it."""
    for line in stream or sys.stdin:
        if not line.strip():
            continue
        try:
            b = json.loads(line)
            if isinstance(b, dict) and "cancel" in b:
                if not cancel(str(b["cancel"])):
                    log("cancel ignored: that request is not waiting")
            else:
                file_request(b)
        except ValueError as e:
            log(f"request refused: {e}")


def slug(text: str, keep: str = "a-z0-9") -> str:
    return re.sub(f"[^{keep}]", "", str(text or "").lower())


def make_request(b: dict) -> dict:
    """Validate a request. Raises ValueError with a message worth showing."""
    name, order = slug(b.get("name")), slug(b.get("order"))
    mac = slug(b.get("mac"))
    order = order[3:] if order.startswith("fkn") else order
    if not name:
        raise ValueError("name is required")
    if mac and not re.fullmatch(r"[0-9a-f]{4}|[0-9a-f]{12}", mac):
        raise ValueError("mac must be the last four characters, or the full address")
    username = "-".join(x for x in (name, order, mac[-4:]) if x)
    if username in ("homeassistant", "addons") or len(username) > 60:
        raise ValueError("that name cannot be used")
    to = str(b.get("to") or "").strip()
    if not EMAIL.match(to):
        raise ValueError("to must be one email address")
    subject = str(b.get("subject") or "").strip()
    body = str(b.get("body") or "").strip()
    if not subject or "\n" in subject or len(subject) > 200:
        raise ValueError("subject must be one line")
    if len(body) > 10000:
        raise ValueError("body is too long")
    for tag in ("{{USERNAME}}", "{{PASSWORD}}"):
        if body.count(tag) != 1:
            raise ValueError(f"body must contain {tag} exactly once")
    if "{{" in subject:
        raise ValueError("the subject cannot carry login details")
    return {
        "id": secrets.token_hex(6),
        "created": int(time.time()),
        "updated": int(time.time()),
        "status": "waiting",
        "detail": "",
        "username": username,
        "order": order,
        "mac": mac[-4:],
        "to": to,
        "subject": subject,
        "body": body,
        "thread_id": slug(b.get("thread_id"), "a-f0-9"),
        "replace": b.get("replace") is True,
        "test": b.get("test") is True,
        "reason": str(b.get("reason") or "")[:500],
    }


# ---------------------------------------------------------------- broker


def supervisor(method: str, path: str, body: dict | None = None, timeout: int = 120) -> dict:
    req = urllib.request.Request(
        SUPERVISOR + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        out = json.loads(resp.read() or b"{}")
    if out.get("result") not in (None, "ok"):
        raise RuntimeError("Home Assistant refused the change")
    return out.get("data") or {}


def broker_info() -> dict:
    return supervisor("GET", f"/addons/{BROKER}/info")


def hash_password(password: str) -> str:
    """The format of the Mosquitto add-on's own `pw` command."""
    salt = secrets.token_bytes(16)
    key = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, ITERATIONS, 64)
    b64 = lambda x: base64.b64encode(x).decode()
    return f"PBKDF2$sha512${ITERATIONS}${b64(salt)}${b64(key)}"


def set_logins(opts: dict, logins: list[dict]) -> None:
    supervisor("POST", f"/addons/{BROKER}/options", {"options": {**opts, "logins": logins}})
    supervisor("POST", f"/addons/{BROKER}/restart")


def can_log_in(host: str, username: str, password: str, wait: float) -> bool:
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        result, done = [], threading.Event()
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"login-check-{secrets.token_hex(4)}")
        c.username_pw_set(username, password)

        def on_connect(client, userdata, flags, rc, props=None):
            result.append(not rc.is_failure)
            done.set()

        c.on_connect = on_connect
        try:
            c.connect(host, int(os.environ.get("BROKER_PORT", "1883")), keepalive=15)
            c.loop_start()
            done.wait(10)
        except OSError:
            pass
        finally:
            c.disconnect()
            c.loop_stop()
        if result and result[0]:
            return True
        time.sleep(2)
    return False


# ---------------------------------------------------------------- email


def signing_key():
    f = DATA / "signing_key.pem"
    if f.exists():
        return serialization.load_pem_private_key(f.read_bytes(), None)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(pem)
    return key


def public_modulus() -> str:
    return format(signing_key().public_key().public_numbers().n, "x")


def send_mail(r: dict, password: str) -> None:
    call_script({
        "to": r["to"],
        "subject": r["subject"],
        "thread_id": r["thread_id"],
        "body": r["body"].replace("{{USERNAME}}", r["username"]).replace("{{PASSWORD}}", password),
    })


def script_url() -> str:
    url = str(options().get("mail_url") or "")
    if not url.startswith(MAIL_PREFIX):
        raise RuntimeError("mail_url is not set")
    return url


def call_script(message: dict) -> dict:
    """Send one signed message to the mail script and return its answer."""
    url = script_url()
    payload = base64.b64encode(json.dumps({"id": secrets.token_hex(12), "at": int(time.time()), **message}).encode())
    sig = signing_key().sign(payload, padding.PKCS1v15(), hashes.SHA256())
    req = urllib.request.Request(
        url,
        data=json.dumps({"payload": payload.decode(), "sig": sig.hex()}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        raw = resp.read()
    try:
        out = json.loads(raw)
    except ValueError:
        raise RuntimeError("the mail script did not answer properly; it may need authorising") from None
    if not out.get("ok"):
        raise RuntimeError(str(out.get("error") or "the mail script refused"))
    return out


# ---------------------------------------------------------------- issue


def issue(r: dict) -> None:
    """Runs after approval. Every way out sets a final status."""
    rid, user = r["id"], r["username"]
    with broker_lock:
        try:
            script_url()
            info = broker_info()
            opts, before = info["options"], list(info["options"].get("logins") or [])
            host = info.get("ip_address") or info.get("hostname")
            others = [x for x in before if x.get("username") != user]
            if len(others) != len(before) and not r["replace"]:
                raise RuntimeError("that login already exists")
            password = "".join(secrets.choice(ALPHABET) for _ in range(14))
            entry = {"username": user, "password": hash_password(password), "password_pre_hashed": True}
        except Exception as e:
            log(f"{user}: not started: {type(e).__name__}")
            return update(rid, status="failed", detail=f"Nothing was changed: {e}")

        try:
            update(rid, detail="Adding the login and restarting the broker")
            set_logins(opts, others + [entry])
            if not can_log_in(host, user, password, WAIT):
                raise RuntimeError("the new login did not work")
        except Exception as e:
            log(f"{user}: broker step failed: {type(e).__name__}")
            return update(rid, status="failed", detail=f"{e}. {undo(opts, before)}")

        sent = ""
        try:
            update(rid, detail="Login works. Sending the email")
            send_mail(r, password)
        except Exception as e:
            log(f"{user}: email step failed: {type(e).__name__}")
            # A timeout can mean the email went out, so the login is left alone.
            sent = f"The login works, but the email was not confirmed: {e}. Check Sent in Gmail."
        finally:
            del password

        if r["test"]:
            note = undo(opts, before)
            return update(rid, status="failed" if sent else "done", detail=f"{sent or 'Test passed and email sent.'} {note}")
        if sent:
            return update(rid, status="email_failed", detail=sent)
        log(f"{user}: issued")
        update(rid, status="done", detail="Login added, checked and emailed")


def undo(opts: dict, before: list[dict]) -> str:
    try:
        set_logins(opts, before)
        return "The logins were put back as they were."
    except Exception:
        return "PUTTING THE LOGINS BACK ALSO FAILED: check the Mosquitto add-on."


# ---------------------------------------------------------------- web


class Handler(BaseHTTPRequestHandler):
    server_version = "mqtt-logins"
    sys_version = ""

    def log_message(self, *a):
        pass

    def reply(self, code: int, body, ctype: str = "application/json") -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def user(self) -> dict:
        return {"id": self.headers.get("X-Remote-User-Id") or "", "name": self.headers.get("X-Remote-User-Display-Name") or self.headers.get("X-Remote-User-Name") or ""}

    def may_approve(self) -> bool:
        uid = self.user()["id"]
        return bool(uid) and uid in (options().get("approvers") or [])

    def gateway(self) -> bool:
        if self.client_address[0] == GATEWAY:
            return True
        self.reply(403, {"error": "open this from Home Assistant"})
        return False

    def do_GET(self):
        if not self.gateway():
            return
        path = self.path.split("?")[0].rstrip("/")
        if path == "":
            return self.reply(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/status":
            return self.reply(200, {
                "you": self.user(),
                "you_can_approve": self.may_approve(),
                "mail_ready": bool(options().get("mail_url")),
                "mail_public_key": public_modulus(),
                "requests": load()[::-1][:50],
            })
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        if not self.gateway():
            return
        # A custom header, so another web page cannot post here from a browser.
        if self.headers.get("X-Requested-With") != "mqtt-logins":
            return self.reply(400, {"error": "send the header X-Requested-With: mqtt-logins"})
        size = int(self.headers.get("Content-Length") or 0)
        if size > 50000:
            return self.reply(413, {"error": "too large"})
        raw = self.rfile.read(size)
        if self.path == "/api/requests":
            try:
                r = file_request(json.loads(raw))
            except ValueError as e:
                return self.reply(400, {"error": str(e)})
            return self.reply(201, {"id": r["id"], "username": r["username"], "status": "waiting"})
        m = re.fullmatch(r"/api/requests/([0-9a-f]{12})/(approve|cancel)", self.path)
        if not m:
            return self.reply(404, {"error": "not found"})
        rid, action = m.groups()
        if action == "approve" and not self.may_approve():
            return self.reply(403, {"error": "only an approver can do this"})
        if not (cancel(rid) if action == "cancel" else start(rid, self.user()["name"])):
            return self.reply(409, {"error": "this request is no longer waiting"})
        if action == "cancel":
            return self.reply(200, {"status": "cancelled"})
        self.reply(202, {"status": "working"})


def main() -> None:
    DATA.mkdir(exist_ok=True)
    signing_key()
    with state_lock:
        rows = load()
        for r in rows:
            if r["status"] == "working":
                r.update(status="failed", detail="Interrupted by a restart. Check the Mosquitto logins and Sent in Gmail.")
        save(rows)
    log(f"ready on {PORT}; approvers set: {len(options().get('approvers') or [])}; mail set: {bool(options().get('mail_url'))}; auto approve: {options().get('auto_approve') is True}")
    log(f"mail public key: {public_modulus()}")
    threading.Thread(target=read_stdin, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
