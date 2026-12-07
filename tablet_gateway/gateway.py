# -*- coding: utf-8 -*-
"""Tablet gateway: one shared door to the shop tablet's SIM proxy and IP rotation.

Every project talks to this gateway, never to the tablet directly:

  * Proxy port (GATEWAY_PROXY_PORT, default 8888): an HTTPS (CONNECT) proxy with
    a password per project. Traffic is relayed to the tablet's proxy, so projects
    outside Tailscale can use it too.
  * API port (GATEWAY_API_PORT, default 8000):
      GET  /health          public, {"ok": true/false}
      GET  /ip              current SIM IP                       (project token)
      GET  /status          full state and per-project counters  (project token)
      POST /rotate          {"bad_ip": "...", "force": false}    (project token)

Why a gateway: the tablet has ONE IP shared by everyone. The gateway allows a
single rotation at a time across all machines, merges rotation requests that
arrive together, holds new connections while a rotation runs, watches the
tablet's health and sends a Telegram alert when something breaks (SIM bundle
used up, Termux stopped, traffic leaving through Wi-Fi...).

Standard library only. Configuration comes from environment variables, see
README.md.
"""
import base64
import hmac
import json
import logging
import os
import select
import socket
import socketserver
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("gateway")


def _env(key, default=""):
    return os.environ.get(key, default).strip()


def _tokens(raw):
    """'name:token,name2:token2' -> {token: name}"""
    out = {}
    for part in raw.split(","):
        name, _, tok = part.strip().partition(":")
        if name and tok:
            out[tok] = name
    return out


class Config:
    def __init__(self):
        self.tablet_host = _env("TABLET_HOST", "100.74.85.73")
        self.tablet_proxy_port = int(_env("TABLET_PROXY_PORT", "8080"))
        self.tablet_api = f"http://{self.tablet_host}:{int(_env('TABLET_API_PORT', '8787'))}"
        self.tablet_token = _env("TABLET_ROTATE_TOKEN")
        self.api_port = int(_env("GATEWAY_API_PORT", "8000"))
        self.proxy_port = int(_env("GATEWAY_PROXY_PORT", "8888"))
        self.tokens = _tokens(_env("GATEWAY_TOKENS"))
        self.admin_token = _env("GATEWAY_ADMIN_TOKEN")
        self.min_interval = float(_env("MIN_ROTATE_INTERVAL", "120"))
        self.rotate_timeout = float(_env("ROTATE_TIMEOUT", "180"))
        self.health_interval = float(_env("HEALTH_INTERVAL", "60"))
        self.expected_asn = _env("EXPECTED_ASN", "AS327712")
        self.tg_token = _env("TELEGRAM_TOKEN")
        self.tg_chat = _env("TELEGRAM_CHAT_ID")


CFG = Config()
_BUSY = ("rotating", "running", "starting", "pending", "accepted")


# ---------------------------------------------------------------- tablet calls

def tablet_api(method, path, timeout=10):
    """Call the tablet's rotation API. Returns (http_code, body); code 0 = unreachable."""
    headers = {"Content-Type": "application/json"}
    if CFG.tablet_token:
        headers["X-Rotate-Token"] = CFG.tablet_token
    req = urllib.request.Request(CFG.tablet_api + path, method=method, headers=headers,
                                 data=b"{}" if method == "POST" else None)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except Exception:
            return e.code, None
    except Exception:
        return 0, None


def tablet_status():
    code, body = tablet_api("GET", "/status")
    return body if code == 200 and isinstance(body, dict) else None


def ip_through_tablet(timeout=20):
    proxy = f"http://{CFG.tablet_host}:{CFG.tablet_proxy_port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": proxy, "http": proxy}))
    try:
        with opener.open("https://api.ipify.org", timeout=timeout) as r:
            return r.read().decode().strip() or None
    except Exception:
        return None


_ASN_CACHE = {}


def asn_of(ip):
    if ip in _ASN_CACHE:
        return _ASN_CACHE[ip]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"https://ipinfo.io/{ip}/org", timeout=10) as r:
            org = r.read().decode().strip()
    except Exception:
        return None
    _ASN_CACHE[ip] = org
    return org


def telegram(text):
    if not (CFG.tg_token and CFG.tg_chat):
        log.warning("alert (telegram not set): %s", text)
        return
    data = urllib.parse.urlencode({"chat_id": CFG.tg_chat, "text": text}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{CFG.tg_token}/sendMessage",
                               data=data, timeout=10).close()
    except Exception as e:
        log.warning("telegram failed: %s", e)


# ---------------------------------------------------------------------- state

class State:
    def __init__(self):
        self.lock = threading.Lock()          # guards the fields below
        self.rotate_lock = threading.Lock()   # one rotation at a time
        self.ready = threading.Event()        # cleared while rotating
        self.ready.set()
        self.ip = None
        self.asn = None
        self.problem = None
        self.fails = 0
        self.checked_at = 0.0
        self.last_rotate = 0.0
        self.last_result = None
        self.stats = {}

    def bump(self, project, key, n=1):
        with self.lock:
            s = self.stats.setdefault(project, {"connections": 0, "bytes": 0, "failed": 0,
                                                "rotate_requests": 0, "rotations": 0})
            s[key] += n


S = State()


def _wait_rotation(prev_start):
    """Poll the tablet until a rotation other than prev_start finishes."""
    deadline = time.time() + CFG.rotate_timeout
    last = None
    time.sleep(5)
    while time.time() < deadline:
        s = tablet_status()  # None while Wi-Fi/Tailscale drops mid-rotation
        if s:
            last = s
            fresh = prev_start is None or s.get("started_at") != prev_start
            if fresh and s.get("status") not in _BUSY:
                return s
        time.sleep(3)
    return last


def do_rotate():
    """One rotation on the tablet. Returns {"ok", "old_ip", "new_ip", "seconds", "error"}."""
    out = {"ok": False, "old_ip": None, "new_ip": None, "seconds": None, "error": None}
    before = tablet_status() or {}
    code, body = tablet_api("POST", "/rotate")
    if code == 0:
        out["error"] = "tablet unreachable"
        return out
    if code in (401, 403):
        out["error"] = "tablet refused: check TABLET_ROTATE_TOKEN"
        return out
    if code not in (200, 409):
        out["error"] = f"tablet answered HTTP {code}: {body}"
        return out
    s = _wait_rotation(None if code == 409 else before.get("started_at"))
    if not s:
        out["error"] = "no status from tablet before timeout"
        return out
    out.update(old_ip=s.get("old_ip"), new_ip=s.get("new_ip"), seconds=s.get("seconds"))
    if s.get("status") in _BUSY:
        out["error"] = f"still {s.get('status')} after {CFG.rotate_timeout:.0f}s"
    elif s.get("last_error"):
        out["error"] = str(s["last_error"])
    elif not s.get("new_ip") or s.get("new_ip") == s.get("old_ip"):
        out["error"] = "IP did not change"
    else:
        out["ok"] = True
    return out


def rotate(project, bad_ip=None, force=False):
    """Rotate for `project`, merging requests that arrive together.

    - Requests queue on one lock, so only one rotation runs at a time.
    - bad_ip: the IP the caller saw blocked. If the IP already changed since,
      nothing is done (someone else rotated already).
    - Without force, no new rotation within MIN_ROTATE_INTERVAL seconds.
    """
    S.bump(project, "rotate_requests")
    with S.rotate_lock:
        cur = S.ip
        if bad_ip and cur and cur != bad_ip:
            return {"ok": True, "skipped": True, "reason": "IP already changed", "ip": cur}
        age = time.time() - S.last_rotate
        if not force and age < CFG.min_interval:
            return {"ok": True, "skipped": True, "reason": f"rotated {int(age)}s ago", "ip": cur}
        S.ready.clear()
        try:
            res = do_rotate()
        except Exception as e:  # never leave proxies blocked
            res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        finally:
            S.ready.set()
        S.last_rotate = time.time()
        S.last_result = res
        if res.get("ok"):
            with S.lock:
                S.ip = res["new_ip"]
            S.bump(project, "rotations")
            log.info("rotation by %s: %s -> %s (%ss)", project, res["old_ip"], res["new_ip"], res["seconds"])
        else:
            log.warning("rotation by %s failed: %s", project, res.get("error"))
            telegram(f"⚠️ تابلت: فشل تدوير الـIP ({project}): {res.get('error')}")
        res["skipped"] = False
        res["ip"] = S.ip
        return res


# --------------------------------------------------------------------- health

def check_health():
    """One health check. Alerts on the second failure in a row, and on recovery."""
    if not S.ready.is_set():
        return  # mid-rotation: drops are expected
    problem, ip, asn = None, None, None
    if tablet_status() is None:
        problem = "التابلت لا يرد: Tailscale أو Termux متوقف"
    else:
        ip = ip_through_tablet()
        if not ip:
            problem = "البروكسي يرفض الطلبات: الشريحة بلا إنترنت (الباقة؟) أو Termux متوقف"
        else:
            asn = asn_of(ip)
            if CFG.expected_asn and asn and CFG.expected_asn not in asn:
                problem = f"البروكسي يخرج بـ {ip} عبر {asn} وليس عبر الشريحة"
    with S.lock:
        before = S.problem
        S.checked_at = time.time()
        if ip:
            S.ip, S.asn = ip, asn
        S.fails = S.fails + 1 if problem else 0
        if problem and S.fails < 2:
            return  # wait for a second failure before declaring it
        S.problem = problem
    if problem and problem != before:
        log.warning("health: %s", problem)
        telegram(f"🔴 تابلت: {problem}")
    elif before and not problem:
        log.info("health: recovered (%s)", ip)
        telegram(f"🟢 تابلت: عاد للعمل. الـIP الحالي {ip}")


def health_loop():
    while True:
        try:
            check_health()
        except Exception as e:
            log.warning("health check crashed: %s", e)
        time.sleep(CFG.health_interval)


# ---------------------------------------------------------------------- auth

def project_for(token):
    """The project name for a token, or None. Admin token maps to 'admin'."""
    if not token:
        return None
    if CFG.admin_token and hmac.compare_digest(token, CFG.admin_token):
        return "admin"
    for tok, name in CFG.tokens.items():
        if hmac.compare_digest(token, tok):
            return name
    return None


# --------------------------------------------------------------------- proxy

def _read_head(sock, limit=16384):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            return None, b""
        data += chunk
        if len(data) > limit:
            return None, b""
    head, _, rest = data.partition(b"\r\n\r\n")
    return head.decode("latin-1"), rest


def _relay(a, b):
    """Copy bytes both ways until one side closes. Returns bytes moved."""
    moved = 0
    socks = [a, b]
    try:
        while True:
            r, _, x = select.select(socks, [], socks, 300)
            if x or not r:
                return moved
            for s in r:
                data = s.recv(65536)
                if not data:
                    return moved
                (b if s is a else a).sendall(data)
                moved += len(data)
    except OSError:
        return moved


class ProxyHandler(socketserver.BaseRequestHandler):
    def reply(self, status, extra=""):
        self.request.sendall(f"HTTP/1.1 {status}\r\n{extra}Content-Length: 0\r\n\r\n".encode())

    def handle(self):
        c = self.request
        c.settimeout(30)
        head, rest = _read_head(c)
        if not head:
            return
        lines = head.split("\r\n")
        parts = lines[0].split()
        if len(parts) != 3:
            return self.reply("400 Bad Request")
        method, target = parts[0].upper(), parts[1]
        headers = {}
        for line in lines[1:]:
            k, _, v = line.partition(":")
            headers[k.strip().lower()] = v.strip()

        project = None
        auth = headers.get("proxy-authorization", "")
        if auth.lower().startswith("basic "):
            try:
                _, _, pw = base64.b64decode(auth[6:]).decode().partition(":")
                project = project_for(pw)
            except Exception:
                project = None
        if not project:
            return self.reply("407 Proxy Authentication Required",
                              'Proxy-Authenticate: Basic realm="tablet"\r\n')
        if method != "CONNECT":
            return self.reply("405 Method Not Allowed")  # the tablet tunnels https only

        if not S.ready.wait(CFG.rotate_timeout):  # hold new tunnels while rotating
            return self.reply("503 Service Unavailable")
        try:
            up = socket.create_connection((CFG.tablet_host, CFG.tablet_proxy_port), timeout=20)
        except OSError:
            S.bump(project, "failed")
            return self.reply("502 Bad Gateway")
        try:
            up.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
            up_head, up_rest = _read_head(up)
            if not up_head or up_head.split()[1:2] != ["200"]:
                S.bump(project, "failed")
                return self.reply("502 Bad Gateway")
            c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            if rest:
                up.sendall(rest)
            if up_rest:
                c.sendall(up_rest)
            c.settimeout(None)
            up.settimeout(None)
            S.bump(project, "connections")
            S.bump(project, "bytes", _relay(c, up))
        finally:
            up.close()


class ProxyServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


# ----------------------------------------------------------------------- API

class ApiHandler(BaseHTTPRequestHandler):
    server_version = "tablet-gateway"

    def log_message(self, fmt, *args):
        log.debug("api %s", fmt % args)

    def send(self, code, body):
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def project(self):
        auth = self.headers.get("Authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else self.headers.get("X-Gateway-Token", "")
        return project_for(token.strip())

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            return self.send(200, {"ok": S.problem is None, "rotating": not S.ready.is_set()})
        project = self.project()
        if not project:
            return self.send(401, {"error": "missing or wrong token"})
        if path == "/ip":
            return self.send(200, {"ip": S.ip, "rotating": not S.ready.is_set()})
        if path == "/status":
            with S.lock:
                body = {
                    "ok": S.problem is None, "problem": S.problem, "ip": S.ip, "asn": S.asn,
                    "rotating": not S.ready.is_set(),
                    "checked_ago": int(time.time() - S.checked_at) if S.checked_at else None,
                    "last_rotation_ago": int(time.time() - S.last_rotate) if S.last_rotate else None,
                    "last_rotation": S.last_result,
                    "min_rotate_interval": CFG.min_interval,
                }
                if project == "admin":
                    body["projects"] = json.loads(json.dumps(S.stats))
                else:
                    body["you"] = dict(S.stats.get(project, {}))
            return self.send(200, body)
        return self.send(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        project = self.project()
        if not project:
            return self.send(401, {"error": "missing or wrong token"})
        if path != "/rotate":
            return self.send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        except Exception:
            return self.send(400, {"error": "bad json"})
        res = rotate(project, bad_ip=body.get("bad_ip"),
                     force=bool(body.get("force")) and project == "admin")
        return self.send(200 if res.get("ok") else 502, res)


def serve():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    if not CFG.tokens and not CFG.admin_token:
        raise SystemExit("set GATEWAY_TOKENS (name:token,...) and/or GATEWAY_ADMIN_TOKEN")
    proxy = ProxyServer(("0.0.0.0", CFG.proxy_port), ProxyHandler)
    api = ThreadingHTTPServer(("0.0.0.0", CFG.api_port), ApiHandler)
    api.daemon_threads = True
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    threading.Thread(target=health_loop, daemon=True).start()
    log.info("gateway up: api :%d, proxy :%d, tablet %s, projects: %s",
             CFG.api_port, CFG.proxy_port, CFG.tablet_host, ", ".join(sorted(CFG.tokens.values())) or "-")
    api.serve_forever()


if __name__ == "__main__":
    serve()
