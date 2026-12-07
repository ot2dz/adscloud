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
import hashlib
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
        self.ui_password = _env("GATEWAY_UI_PASSWORD")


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


# ------------------------------------------------------------ web dashboard

SESSION_DAYS = 7
_LOGIN_TRIES = {}
_LOGIN_LOCK = threading.Lock()


def _session_key():
    # Changes when the password or admin token changes, so old cookies die with it.
    return hashlib.sha256(f"ui|{CFG.ui_password}|{CFG.admin_token}".encode()).digest()


def make_session():
    exp = str(int(time.time()) + SESSION_DAYS * 86400)
    return exp + "." + hmac.new(_session_key(), exp.encode(), hashlib.sha256).hexdigest()


def session_ok(value):
    if not CFG.ui_password or not value or "." not in value:
        return False
    exp, _, sig = value.partition(".")
    good = hmac.new(_session_key(), exp.encode(), hashlib.sha256).hexdigest()
    return exp.isdigit() and int(exp) > time.time() and hmac.compare_digest(sig, good)


def login_allowed(ip):
    """At most 5 failed tries per address and 30 overall per 10 minutes."""
    now = time.time()
    with _LOGIN_LOCK:
        for k in list(_LOGIN_TRIES):
            _LOGIN_TRIES[k] = [t for t in _LOGIN_TRIES[k] if now - t < 600]
            if not _LOGIN_TRIES[k]:
                del _LOGIN_TRIES[k]
        total = sum(len(v) for v in _LOGIN_TRIES.values())
        return len(_LOGIN_TRIES.get(ip, [])) < 5 and total < 30


def login_failed(ip):
    with _LOGIN_LOCK:
        _LOGIN_TRIES.setdefault(ip, []).append(time.time())


_CSS = """
:root{--bg:#f4f6fb;--card:#fff;--text:#132033;--muted:#5d6b80;--line:#e2e8f0;--accent:#174ea6;
--ok:#0f7b45;--okbg:#e6f6ee;--bad:#b42318;--badbg:#fdecea;--warnbg:#fff7e6;--warn:#9a5b00}
@media (prefers-color-scheme:dark){:root{--bg:#0f1520;--card:#171f2d;--text:#e6ebf2;--muted:#94a3b8;
--line:#263246;--accent:#6ea2ff;--ok:#4ade80;--okbg:#10301f;--bad:#f87171;--badbg:#3a1616;--warnbg:#33260f;--warn:#fbbf24}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font-family:system-ui,-apple-system,"Segoe UI",Tahoma,sans-serif;line-height:1.6}
.wrap{max-width:860px;margin:0 auto;padding:24px 16px}
h1{font-size:22px;margin:0 0 4px}.sub{color:var(--muted);font-size:14px;margin:0 0 20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;margin-bottom:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}
.k{color:var(--muted);font-size:13px}.v{font-size:20px;font-weight:700;direction:ltr;text-align:right}
.badge{display:inline-block;padding:6px 12px;border-radius:999px;font-weight:700;font-size:15px}
.ok{background:var(--okbg);color:var(--ok)}.bad{background:var(--badbg);color:var(--bad)}.warn{background:var(--warnbg);color:var(--warn)}
button{font:inherit;font-weight:700;border:0;border-radius:10px;padding:10px 18px;cursor:pointer;background:var(--accent);color:#fff}
button.ghost{background:transparent;color:var(--muted);border:1px solid var(--line)}
button:disabled{opacity:.5;cursor:wait}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{padding:8px;border-bottom:1px solid var(--line);text-align:right}
th{color:var(--muted);font-weight:600}td.n{direction:ltr;text-align:right;font-variant-numeric:tabular-nums}
input{font:inherit;width:100%;padding:12px;border-radius:10px;border:1px solid var(--line);background:var(--bg);color:var(--text);margin:8px 0 14px}
.row{display:flex;gap:10px;align-items:center;justify-content:space-between;flex-wrap:wrap}
.err{color:var(--bad);font-weight:700}.mono{font-family:ui-monospace,Menlo,monospace;direction:ltr}
"""

LOGIN_HTML = """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>بوابة التابلت</title><style>%s</style></head>
<body><div class="wrap" style="max-width:380px;padding-top:12vh"><div class="card">
<h1>📶 بوابة التابلت</h1><p class="sub">أدخل كلمة السر لعرض لوحة التحكم.</p>
<form method="post" action="/login"><label class="k" for="p">كلمة السر</label>
<input id="p" name="password" type="password" autocomplete="current-password" autofocus required>
%s<button type="submit" style="width:100%%">دخول</button></form></div></div></body></html>"""

DASH_HTML = """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>بوابة التابلت</title><style>%s</style></head>
<body><div class="wrap">
<div class="row"><div><h1>📶 بوابة التابلت</h1><p class="sub">بروكسي الشريحة وتدوير الـIP لكل المشاريع. تتحدث كل 10 ثوانٍ.</p></div>
<form method="post" action="/logout"><button class="ghost" type="submit">خروج</button></form></div>

<div class="card"><div class="row"><span id="state" class="badge warn">… جاري التحميل</span>
<button id="rot" type="button">🔄 تدوير الـIP الآن</button></div>
<p id="problem" class="err" style="margin:12px 0 0"></p><p id="msg" class="sub" style="margin:8px 0 0"></p></div>

<div class="card"><div class="grid">
<div><div class="k">الـIP الحالي</div><div class="v" id="ip">—</div></div>
<div><div class="k">الشبكة</div><div class="v" id="asn" style="font-size:15px">—</div></div>
<div><div class="k">آخر فحص</div><div class="v" id="checked">—</div></div>
<div><div class="k">آخر تدوير</div><div class="v" id="lastrot">—</div></div>
</div></div>

<div class="card"><h2 style="font-size:17px;margin:0 0 10px">المشاريع</h2>
<table><thead><tr><th>المشروع</th><th>اتصالات</th><th>بيانات</th><th>فشل</th><th>طلبات تدوير</th><th>تدويرات</th></tr></thead>
<tbody id="projects"><tr><td colspan="6" class="k">لا يوجد استعمال بعد</td></tr></tbody></table></div>

<div class="card"><h2 style="font-size:17px;margin:0 0 6px">الاستعمال من مشروع</h2>
<p class="k" style="margin:0">البروكسي: <span class="mono" id="phost"></span> · الواجهة: <span class="mono" id="api"></span><br>
كلمة سر كل مشروع في متغير <span class="mono">GATEWAY_TOKENS</span> على Coolify.</p></div>
</div>
<script>
const $=id=>document.getElementById(id);
const ago=s=>s==null?'—':s<60?s+' ث':s<3600?Math.round(s/60)+' د':Math.round(s/3600)+' س';
const size=b=>b<1024?b+' B':b<1048576?(b/1024).toFixed(1)+' KB':b<1073741824?(b/1048576).toFixed(1)+' MB':(b/1073741824).toFixed(2)+' GB';
$('phost').textContent=location.hostname+':8888';$('api').textContent=location.origin;
async function load(){
  let d;try{const r=await fetch('/status',{cache:'no-store'});if(r.status===401){location.reload();return}d=await r.json()}
  catch(e){$('state').className='badge bad';$('state').textContent='تعذّر الاتصال بالبوابة';return}
  const st=$('state');
  if(d.rotating){st.className='badge warn';st.textContent='🔄 التدوير جارٍ…'}
  else if(d.ok){st.className='badge ok';st.textContent='🟢 يعمل بشكل سليم'}
  else{st.className='badge bad';st.textContent='🔴 يوجد عطل'}
  $('problem').textContent=d.problem||'';
  $('ip').textContent=d.ip||'—';$('asn').textContent=d.asn||'—';
  $('checked').textContent=ago(d.checked_ago);$('lastrot').textContent=ago(d.last_rotation_ago);
  const rows=Object.entries(d.projects||{});
  $('projects').innerHTML=rows.length?'':'<tr><td colspan="6" class="k">لا يوجد استعمال بعد</td></tr>';
  for(const [name,s] of rows){const tr=document.createElement('tr');
    for(const v of [name,s.connections,size(s.bytes),s.failed,s.rotate_requests,s.rotations]){
      const td=document.createElement('td');td.textContent=v;if(v!==name)td.className='n';tr.appendChild(td)}
    $('projects').appendChild(tr)}
}
$('rot').onclick=async()=>{
  if(!confirm('تغيير الـIP يقطع اتصالات كل المشاريع لنحو 30 ثانية. متابعة؟'))return;
  const b=$('rot');b.disabled=true;$('msg').textContent='جاري التدوير، انتظر حتى دقيقتين…';
  try{const r=await fetch('/rotate',{method:'POST',headers:{'Content-Type':'application/json'},body:'{"force":true}'});
    const d=await r.json();
    $('msg').textContent=d.ok?(d.skipped?'لم يُدوَّر: '+d.reason:'✅ تم: '+d.old_ip+' ← '+d.new_ip+' خلال '+d.seconds+' ث'):'❌ فشل التدوير: '+d.error}
  catch(e){$('msg').textContent='❌ انقطع الاتصال أثناء التدوير، حدّث الصفحة بعد قليل'}
  b.disabled=false;load()};
load();setInterval(load,10000);
</script></body></html>"""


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

    def send_html(self, code, html, headers=()):
        data = html.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, cookie=None):
        self.send_response(303)
        self.send_header("Location", "/")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def cookie_session(self):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "gw_session":
                return session_ok(v)
        return False

    def client_ip(self):
        fwd = self.headers.get("X-Forwarded-For", "")
        return fwd.split(",")[-1].strip() if fwd else self.client_address[0]

    def login_page(self, code=200, error=""):
        msg = f'<p class="err">{error}</p>' if error else ""
        if not CFG.ui_password:
            msg = '<p class="err">لوحة التحكم غير مفعّلة: اضبط GATEWAY_UI_PASSWORD</p>'
        return self.send_html(code, LOGIN_HTML % (_CSS, msg))

    def project(self):
        if self.cookie_session():
            return "admin"
        auth = self.headers.get("Authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else self.headers.get("X-Gateway-Token", "")
        return project_for(token.strip())

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            return self.send(200, {"ok": S.problem is None, "rotating": not S.ready.is_set()})
        if path == "/":
            if self.cookie_session():
                return self.send_html(200, DASH_HTML % _CSS)
            return self.login_page()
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
        if path == "/login":
            ip = self.client_ip()
            if not CFG.ui_password:
                return self.login_page(403)
            if not login_allowed(ip):
                return self.login_page(429, "محاولات كثيرة. انتظر 10 دقائق ثم أعد المحاولة.")
            n = min(int(self.headers.get("Content-Length") or 0), 4096)
            form = urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace"))
            given = (form.get("password") or [""])[0]
            if not hmac.compare_digest(given.encode(), CFG.ui_password.encode()):
                login_failed(ip)
                log.warning("dashboard: wrong password from %s", ip)
                return self.login_page(401, "كلمة السر غير صحيحة.")
            return self.redirect(f"gw_session={make_session()}; Path=/; Max-Age={SESSION_DAYS * 86400}; "
                                 "HttpOnly; Secure; SameSite=Strict")
        if path == "/logout":
            return self.redirect("gw_session=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict")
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
