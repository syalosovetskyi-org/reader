"""Простой лимит частоты для гостевых пользователей (serg/tasks#3615).

Перевод, озвучка и ИИ-обложка тратят общие ресурсы (пул бесплатных провайдеров,
CPU Silero, генератор картинок). Владельцу библиотеки — без лимита; остальным —
не больше N запросов в минуту на каждый вид (READER_GUEST_RATE_PER_MIN, по
умолчанию 30). Сверх — 429 с понятным текстом. Счётчики в памяти процесса:
после рестарта начинаются заново — для защиты от разгона этого достаточно.
"""

from __future__ import annotations

import os
import threading
import time
from collections import defaultdict, deque

from fastapi import Depends, HTTPException

from .auth import current_user, is_owner

ENV = "READER_GUEST_RATE_PER_MIN"
DEFAULT_PER_MIN = 30
WINDOW_SEC = 60.0

_hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)
_lock = threading.Lock()

_LABELS = {"translate": "перевода", "tts": "озвучки", "cover": "генерации обложек"}


def per_min() -> int:
    raw = os.getenv(ENV, "").strip()
    if not raw:
        return DEFAULT_PER_MIN
    try:
        return max(1, int(raw))
    except ValueError:
        # Опечатка в env не должна снять лимит молча — берём дефолт и говорим.
        import logging

        logging.getLogger("reader.ratelimit").warning(
            "%s=%r — не число, лимит %s/мин", ENV, raw, DEFAULT_PER_MIN
        )
        return DEFAULT_PER_MIN


def check(bucket: str, user: str, now: float | None = None) -> None:
    """429, если `user` (не владелец) превысил лимит вида `bucket`."""
    if is_owner(user):
        return
    limit = per_min()
    t = time.monotonic() if now is None else now
    with _lock:
        q = _hits[(bucket, user)]
        while q and t - q[0] >= WINDOW_SEC:
            q.popleft()
        if len(q) >= limit:
            wait = int(WINDOW_SEC - (t - q[0])) + 1
            raise HTTPException(
                429,
                f"Слишком много запросов {_LABELS.get(bucket, bucket)}: не больше "
                f"{limit} в минуту. Попробуйте через {wait} с.",
                headers={"Retry-After": str(wait)},
            )
        q.append(t)


def reset() -> None:
    with _lock:
        _hits.clear()


def guest_limit(bucket: str):
    """Зависимость FastAPI: лимит частоты вида `bucket` для не-владельца."""

    async def _dep(user: str = Depends(current_user)) -> None:
        check(bucket, user)

    return Depends(_dep)
