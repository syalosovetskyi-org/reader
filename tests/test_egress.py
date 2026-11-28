"""Транспорт author.today: мёртвый прокси не должен ронять запросы (serg/tasks#3361)."""

import socket
import threading

from backend.downloaders import egress


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _fake_socks():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)

    def serve():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            with c:
                if c.recv(3) == b"\x05\x01\x00":
                    c.sendall(b"\x05\x00")

    threading.Thread(target=serve, daemon=True).start()
    return srv


def _capture(monkeypatch):
    seen = {}
    monkeypatch.setattr(egress, "guarded_client", lambda **kw: seen.update(kw) or kw)
    egress._probe_cache.clear()
    return seen


def test_dead_proxy_goes_direct(monkeypatch, caplog):
    seen = _capture(monkeypatch)
    monkeypatch.setenv(egress.AT_PROXY_ENV, f"socks5://127.0.0.1:{_free_port()}")
    with caplog.at_level("WARNING", logger="reader.egress"):
        egress.at_client(timeout=5)
    assert "proxy" not in seen
    assert any("недоступен" in r.message for r in caplog.records)


def test_live_proxy_is_used(monkeypatch):
    srv = _fake_socks()
    try:
        seen = _capture(monkeypatch)
        url = f"socks5://127.0.0.1:{srv.getsockname()[1]}"
        monkeypatch.setenv(egress.AT_PROXY_ENV, url)
        egress.at_client(timeout=5)
        assert seen["proxy"] == url
    finally:
        srv.close()


def test_no_proxy_env(monkeypatch):
    seen = _capture(monkeypatch)
    monkeypatch.delenv(egress.AT_PROXY_ENV, raising=False)
    egress.at_client(timeout=5)
    assert "proxy" not in seen


def test_probe_cached(monkeypatch):
    _capture(monkeypatch)
    calls = []
    monkeypatch.setattr(egress, "_probe", lambda p: calls.append(p) or False)
    for _ in range(3):
        assert egress.proxy_alive("socks5://127.0.0.1:1") is False
    assert len(calls) == 1
