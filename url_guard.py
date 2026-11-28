# -*- coding: utf-8 -*-
"""Server-side requests to addresses users supply: public internet only.

The check runs on the address each connection actually uses (redirects
included), so a DNS answer that changes between check and use cannot reach
the internal network (SSRF).
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import urllib.request

ALLOWED_PORTS = (80, 443)
_BLOCKED_V6 = [ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")]


class BlockedAddress(OSError):
    pass


def is_public_ip(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(str(ip).split("%")[0])
    except ValueError:
        return False
    if a.version == 6:
        if a.ipv4_mapped:
            a = a.ipv4_mapped
        elif any(a in n for n in _BLOCKED_V6):  # IPv4 tunnelled in IPv6
            return False
    return a.is_global and not a.is_multicast


def _connect(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
    host, port = address
    if port not in ALLOWED_PORTS:
        raise BlockedAddress("port not allowed")
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos or not all(is_public_ip(i[4][0]) for i in infos):
        raise BlockedAddress("address not allowed")
    error = None
    for _family, _type, _proto, _name, addr in infos:
        try:
            return socket.create_connection((addr[0], port), timeout, source_address)
        except OSError as exc:
            error = exc
    raise error or OSError("connection failed")


class _HTTP(http.client.HTTPConnection):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._create_connection = _connect


class _HTTPS(http.client.HTTPSConnection):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._create_connection = _connect


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HTTP, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_HTTPS, req)


# No environment proxies, no file:/ftp:/data: handlers.
_opener = urllib.request.OpenerDirector()
for _h in (_HTTPHandler(), _HTTPSHandler(), urllib.request.HTTPRedirectHandler(),
           urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor()):
    _opener.add_handler(_h)


def open_public(req, timeout: float):
    return _opener.open(req, timeout=timeout)
