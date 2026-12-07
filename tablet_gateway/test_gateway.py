# -*- coding: utf-8 -*-
"""Gateway tests with a fake tablet. Run: python -m unittest -v test_gateway"""
import base64
import json
import socket
import socketserver
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

import gateway as gw


class FakeTabletProxy(socketserver.BaseRequestHandler):
    """Answers CONNECT with 200 (or 502 when .refuse), then echoes bytes back."""
    refuse = False

    def handle(self):
        head, _ = gw._read_head(self.request)
        if not head or not head.startswith("CONNECT "):
            return
        if FakeTabletProxy.refuse:
            self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            return
        self.request.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        while True:
            data = self.request.recv(4096)
            if not data:
                return
            self.request.sendall(data)


def _serve(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1]


class GatewayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tablet = gw.ProxyServer(("127.0.0.1", 0), FakeTabletProxy)
        tablet_port = _serve(cls.tablet)
        cls.cfg = mock.patch.multiple(gw.CFG, tablet_host="127.0.0.1", tablet_proxy_port=tablet_port,
                                      tokens={"tok-a": "shop", "tok-b": "spy"}, admin_token="adm",
                                      min_interval=120, rotate_timeout=5, tg_token="", tg_chat="")
        cls.cfg.start()
        cls.proxy = gw.ProxyServer(("127.0.0.1", 0), gw.ProxyHandler)
        cls.proxy_port = _serve(cls.proxy)
        cls.api = ThreadingHTTPServer(("127.0.0.1", 0), gw.ApiHandler)
        cls.api_port = _serve(cls.api)

    @classmethod
    def tearDownClass(cls):
        for s in (cls.tablet, cls.proxy, cls.api):
            s.shutdown()
        cls.cfg.stop()

    def setUp(self):
        gw.S.__init__()
        gw.S.ip = "1.1.1.1"
        FakeTabletProxy.refuse = False

    # ---- proxy

    def connect(self, token=None):
        s = socket.create_connection(("127.0.0.1", self.proxy_port), timeout=5)
        auth = ""
        if token:
            auth = "Proxy-Authorization: Basic " + base64.b64encode(f"x:{token}".encode()).decode() + "\r\n"
        s.sendall(f"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n{auth}\r\n".encode())
        head, rest = gw._read_head(s)
        return s, head.split()[1], rest

    def test_proxy_needs_a_project_password(self):
        for tok in (None, "wrong"):
            s, code, _ = self.connect(tok)
            self.assertEqual(code, "407")
            s.close()

    def test_proxy_tunnels_and_counts(self):
        s, code, _ = self.connect("tok-a")
        self.assertEqual(code, "200")
        s.sendall(b"hello")
        self.assertEqual(s.recv(5), b"hello")
        s.close()
        time.sleep(0.2)
        st = gw.S.stats["shop"]
        self.assertEqual((st["connections"], st["bytes"]), (1, 10))

    def test_proxy_reports_tablet_refusal(self):
        FakeTabletProxy.refuse = True
        s, code, _ = self.connect("tok-b")
        self.assertEqual(code, "502")
        s.close()
        self.assertEqual(gw.S.stats["spy"]["failed"], 1)

    def test_proxy_waits_while_rotating(self):
        gw.S.ready.clear()
        threading.Timer(0.5, gw.S.ready.set).start()
        t = time.time()
        s, code, _ = self.connect("tok-a")
        self.assertEqual(code, "200")
        self.assertGreaterEqual(time.time() - t, 0.4)
        s.close()

    # ---- rotation

    def test_requests_that_arrive_together_rotate_once(self):
        calls = []

        def fake():
            calls.append(1)
            time.sleep(0.3)
            return {"ok": True, "old_ip": "1.1.1.1", "new_ip": "2.2.2.2", "seconds": 30, "error": None}

        out = []
        with mock.patch.object(gw, "do_rotate", fake):
            ts = [threading.Thread(target=lambda p=p: out.append(gw.rotate(p, bad_ip="1.1.1.1")))
                  for p in ("shop", "spy", "shop")]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(r["ok"] and r["ip"] == "2.2.2.2" for r in out))
        self.assertEqual(sum(r["skipped"] for r in out), 2)

    def test_min_interval_and_admin_force(self):
        ok = {"ok": True, "old_ip": "1.1.1.1", "new_ip": "3.3.3.3", "seconds": 30, "error": None}
        with mock.patch.object(gw, "do_rotate", return_value=ok) as d:
            self.assertFalse(gw.rotate("shop")["skipped"])
            self.assertTrue(gw.rotate("shop")["skipped"])
            r = self._post("/rotate", "tok-a", {"force": True})  # projects cannot force
            self.assertTrue(r["skipped"])
            r = self._post("/rotate", "adm", {"force": True})
            self.assertFalse(r["skipped"])
            self.assertEqual(d.call_count, 2)

    def test_failed_rotation_alerts_and_releases_proxies(self):
        bad = {"ok": False, "error": "no SIM connectivity on rmnet0"}
        with mock.patch.object(gw, "do_rotate", return_value=bad), \
                mock.patch.object(gw, "telegram") as tg:
            r = gw.rotate("shop")
        self.assertFalse(r["ok"])
        self.assertTrue(gw.S.ready.is_set())
        self.assertIn("rmnet0", tg.call_args.args[0])

    def test_do_rotate_reads_tablet_status(self):
        seq = iter([{"status": "done", "started_at": 1.0},          # before
                    {"status": "rotating", "started_at": 2.0},
                    {"status": "done", "started_at": 2.0, "old_ip": "1.1.1.1", "new_ip": "4.4.4.4",
                     "seconds": 31, "last_error": None}])
        with mock.patch.object(gw, "tablet_status", lambda: next(seq)), \
                mock.patch.object(gw, "tablet_api", return_value=(200, {"accepted": True})), \
                mock.patch.object(gw.time, "sleep"):
            r = gw.do_rotate()
        self.assertEqual((r["ok"], r["new_ip"]), (True, "4.4.4.4"))

    # ---- health

    def test_health_alerts_on_second_failure_and_on_recovery(self):
        with mock.patch.object(gw, "tablet_status", return_value={"status": "idle"}), \
                mock.patch.object(gw, "ip_through_tablet", return_value=None), \
                mock.patch.object(gw, "telegram") as tg:
            gw.check_health()
            tg.assert_not_called()
            gw.check_health()
            self.assertIn("الباقة", tg.call_args.args[0])
            gw.check_health()
            self.assertEqual(tg.call_count, 1)  # same problem, no repeat
        with mock.patch.object(gw, "tablet_status", return_value={"status": "idle"}), \
                mock.patch.object(gw, "ip_through_tablet", return_value="5.5.5.5"), \
                mock.patch.object(gw, "asn_of", return_value="AS327712 Telecom Algeria"), \
                mock.patch.object(gw, "telegram") as tg:
            gw.check_health()
            self.assertIn("5.5.5.5", tg.call_args.args[0])
        self.assertIsNone(gw.S.problem)

    def test_health_flags_wifi_egress(self):
        with mock.patch.object(gw, "tablet_status", return_value={"status": "idle"}), \
                mock.patch.object(gw, "ip_through_tablet", return_value="197.200.51.54"), \
                mock.patch.object(gw, "asn_of", return_value="AS36947 Telecom Algeria"), \
                mock.patch.object(gw, "telegram"):
            gw.check_health()
            gw.check_health()
        self.assertIn("AS36947", gw.S.problem)

    # ---- API

    def _req(self, method, path, token=None, body=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.api_port}{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def _post(self, path, token, body):
        return self._req("POST", path, token, body)[1]

    def test_api_auth_and_views(self):
        self.assertEqual(self._req("GET", "/health")[0], 200)
        self.assertEqual(self._req("GET", "/status")[0], 401)
        self.assertEqual(self._req("POST", "/rotate", "nope", {})[0], 401)
        code, body = self._req("GET", "/status", "tok-a")
        self.assertEqual((code, body["ip"]), (200, "1.1.1.1"))
        self.assertNotIn("projects", body)  # a project sees only itself
        gw.S.bump("spy", "connections")
        self.assertIn("spy", self._req("GET", "/status", "adm")[1]["projects"])


class DashboardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = mock.patch.multiple(gw.CFG, tokens={"tok-a": "shop"}, admin_token="adm",
                                      ui_password="pass-123", tg_token="", tg_chat="")
        cls.cfg.start()
        cls.api = ThreadingHTTPServer(("127.0.0.1", 0), gw.ApiHandler)
        cls.port = _serve(cls.api)

    @classmethod
    def tearDownClass(cls):
        cls.api.shutdown()
        cls.cfg.stop()

    def setUp(self):
        gw.S.__init__()
        gw._LOGIN_TRIES.clear()

    def call(self, method, path, body=None, cookie=None, form=False):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        data = None
        if body is not None:
            data = urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            r = urllib.request.build_opener(NoRedirect).open(req, timeout=5)
        except urllib.error.HTTPError as e:
            r = e
        return r.status if hasattr(r, "status") else r.code, r.headers, r.read().decode()

    def login(self, pw):
        code, headers, _ = self.call("POST", "/login", {"password": pw}, form=True)
        cookie = (headers.get("Set-Cookie") or "").split(";")[0]
        return code, cookie

    def test_root_shows_login_not_json(self):
        code, _, html = self.call("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn('type="password"', html)

    def test_wrong_password_is_refused_and_throttled(self):
        for _ in range(5):
            self.assertEqual(self.login("nope")[0], 401)
        self.assertEqual(self.login("pass-123")[0], 429)  # even the right one, for 10 minutes

    def test_login_opens_dashboard_and_admin_api(self):
        code, cookie = self.login("pass-123")
        self.assertEqual(code, 303)
        self.assertTrue(cookie.startswith("gw_session="))
        _, _, html = self.call("GET", "/", cookie=cookie)
        self.assertIn("تدوير الـIP الآن", html)
        gw.S.bump("shop", "connections")
        code, _, body = self.call("GET", "/status", cookie=cookie)
        self.assertIn("shop", json.loads(body)["projects"])
        ok = {"ok": True, "old_ip": "1.1.1.1", "new_ip": "2.2.2.2", "seconds": 20, "error": None}
        with mock.patch.object(gw, "do_rotate", return_value=ok) as d:
            gw.S.last_rotate = time.time()  # dashboard forces past the interval
            code, _, body = self.call("POST", "/rotate", {"force": True}, cookie=cookie)
        self.assertEqual((code, json.loads(body)["new_ip"], d.call_count), (200, "2.2.2.2", 1))

    def test_forged_or_expired_cookie_is_refused(self):
        for bad in ("gw_session=123.abc", f"gw_session={int(time.time()) - 10}.x", "gw_session="):
            self.assertEqual(self.call("GET", "/status", cookie=bad)[0], 401)
            self.assertIn('type="password"', self.call("GET", "/", cookie=bad)[2])
        old = gw.make_session()
        with mock.patch.object(gw.CFG, "ui_password", "changed"):
            self.assertFalse(gw.session_ok(old))  # changing the password logs everyone out


if __name__ == "__main__":
    unittest.main()
