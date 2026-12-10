"""默认网络超时兜底：requests 注入 timeout、DNS 解析限时。"""

import socket
import time

import pytest
import requests

from quant.data.ingestion import base


def test_requests_gets_default_timeout(monkeypatch):
    seen = {}

    def fake_request(self, method, url, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        return "ok"

    monkeypatch.setattr(requests.Session, "request", fake_request)
    base._install_requests_timeout(7.5)

    assert requests.Session().request("GET", "https://example.invalid") == "ok"
    assert seen["timeout"] == 7.5


def test_requests_explicit_timeout_kept(monkeypatch):
    seen = {}

    def fake_request(self, method, url, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        return "ok"

    monkeypatch.setattr(requests.Session, "request", fake_request)
    base._install_requests_timeout(7.5)

    requests.Session().request("GET", "https://example.invalid", timeout=1)
    assert seen["timeout"] == 1


def test_install_is_idempotent(monkeypatch):
    def fake_request(self, method, url, **kwargs):
        return kwargs.get("timeout")

    monkeypatch.setattr(requests.Session, "request", fake_request)
    base._install_requests_timeout(3)
    base._install_requests_timeout(99)

    assert requests.Session().request("GET", "https://example.invalid") == 3


def test_dns_resolution_times_out(monkeypatch):
    def slow_resolve(*args, **kwargs):
        time.sleep(0.3)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", slow_resolve)
    base._install_getaddrinfo_timeout(0.05)

    started = time.monotonic()
    with pytest.raises(TimeoutError, match="DNS 解析"):
        socket.getaddrinfo("stall.invalid", 80)
    assert time.monotonic() - started < 0.25


def test_dns_fast_path_returns_result(monkeypatch):
    fake_result = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", 80))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: fake_result)
    base._install_getaddrinfo_timeout(1)

    assert socket.getaddrinfo("ok.example", 80) == fake_result


def test_dns_error_propagates(monkeypatch):
    def fail_resolve(*args, **kwargs):
        raise socket.gaierror("boom")

    monkeypatch.setattr(socket, "getaddrinfo", fail_resolve)
    base._install_getaddrinfo_timeout(1)

    with pytest.raises(socket.gaierror, match="boom"):
        socket.getaddrinfo("bad.example", 80)
