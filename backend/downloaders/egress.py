"""Исходящий транспорт для сайтов, закрытых Cloudflare от датацентровых IP.

author.today встал за Cloudflare managed challenge (2026-08): ЛЮБОЙ запрос с
VPS — httpx, cloudscraper, сохранённые cookies — получает 403 с заголовком
`cf-mitigated: challenge` и страницей «Just a moment… Enable JavaScript and
cookies to continue». Тот же самый запрос с домашней ноды меша (OpenWrt,
резидентный IP) отдаёт 200.

Значит фильтр — репутация IP, а не отпечаток клиента, и headless-браузер или
FlareSolverr на VPS его не обходят: нужен другой egress. Поэтому запросы к AT
идут через SOCKS5-туннель VPS→домашняя нода (systemd `reader-egress-proxy`),
адрес — в READER_AT_PROXY.

Прокси НЕОБЯЗАТЕЛЕН: если переменная пуста или туннель лежит, клиент работает
напрямую — ровно так же, как до фикса. Сервис поднимается и на машине без
туннеля, просто AT снова упрётся в challenge.

«Туннель лежит» до 28.11.2026 не проверялся: адрес прокси в окружении есть —
значит, ходим через него, и при упавшем туннеле (домашний роутер офлайн) ВСЕ
запросы к AT падали с ошибкой соединения, хотя сам AT с VPS к тому времени
снова отвечал напрямую (serg/tasks#3361, Серж: «не парсятся книжки с автор
тудей»). Теперь перед выбором транспорта прокси проверяется SOCKS-рукопожатием
(результат держится PROBE_TTL секунд); мёртвый прокси — warning в лог и
запрос напрямую.

Ficbook сюда НЕ заворачиваем: он проходит с VPS через cloudscraper (проверено),
а лишний хоп через домашний канал только замедлил бы скачивание.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
from urllib.parse import urlsplit

import httpx

from .redirect_guard import guarded_client

AT_PROXY_ENV = "READER_AT_PROXY"
PROBE_TTL = 60.0
PROBE_TIMEOUT = 3.0

log = logging.getLogger("reader.egress")
_probe_lock = threading.Lock()
_probe_cache: dict[str, tuple[float, bool]] = {}


def _probe(proxy: str) -> bool:
    """Жив ли прокси: TCP-соединение и (для SOCKS5) ответ на приветствие.

    `ssh -D` слушает порт, только пока туннель поднят, и на приветствие
    отвечает сам — этого достаточно, чтобы отличить «туннель есть» от «нет».
    """
    u = urlsplit(proxy)
    host, port = u.hostname or "127.0.0.1", u.port or (1080 if u.scheme.startswith("socks") else 8080)
    try:
        with socket.create_connection((host, port), timeout=PROBE_TIMEOUT) as s:
            if u.scheme.startswith("socks5"):
                s.settimeout(PROBE_TIMEOUT)
                s.sendall(b"\x05\x01\x00")
                return s.recv(2)[:1] == b"\x05"
            return True
    except OSError as e:
        log.debug("egress: проба %s:%s не прошла: %s", host, port, e)
        return False


def proxy_alive(proxy: str) -> bool:
    now = time.monotonic()
    with _probe_lock:
        hit = _probe_cache.get(proxy)
        if hit and now - hit[0] < PROBE_TTL:
            return hit[1]
    ok = _probe(proxy)
    with _probe_lock:
        prev = _probe_cache.get(proxy)
        _probe_cache[proxy] = (now, ok)
    if not ok and (prev is None or prev[1]):
        log.warning("egress: прокси для author.today %s недоступен — иду напрямую "
                    "(проверю снова через %.0f с)", proxy, PROBE_TTL)
    elif ok and prev is not None and not prev[1]:
        log.warning("egress: прокси для author.today %s снова доступен", proxy)
    return ok


def at_proxy() -> str | None:
    """Адрес SOCKS5/HTTP-прокси для author.today или None (идём напрямую).

    Остаточный риск: author.today через SOCKS: имя резолвит прокси.
    При соединении через SOCKS-прокси (socks5:// или socks5h://) httpcore
    передаёт прокси-серверу доменное имя (DOMAIN_NAME), поэтому итоговое DNS-разрешение
    выполняется на стороне прокси, а не локально на VPS.
    """
    return (os.getenv(AT_PROXY_ENV) or "").strip() or None


def at_client(**kw) -> httpx.Client:
    """httpx.Client для author.today — через домашний egress, если он настроен.

    Вызывающий код передаёт свои timeout/headers/cookies как обычно; здесь
    добавляется только транспорт, чтобы не дублировать знание о прокси в
    девяти местах (downloader, фиды подписок, интерактивный вход).
    """
    proxy = at_proxy()
    if proxy and "proxy" not in kw and proxy_alive(proxy):
        kw["proxy"] = proxy
    # Каждый хоп редиректа — через проверку IP (serg/tasks#2330).
    return guarded_client(**kw)
