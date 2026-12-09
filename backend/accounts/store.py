"""Хранение аккаунтов сайтов: пароль шифруется Fernet, наружу не отдаётся.

Аккаунты принадлежат пользователю (Account.owner, serg/tasks#3615). owner=None —
пользователь запроса/фонового задания (auth.acting_owner): учётка Сержа не
подставляется при скачивании книги папе. Раздел аккаунтов в UI — только владельцу.
"""
from __future__ import annotations

import logging
from urllib.parse import urlparse

from sqlmodel import Session, select

from ..app.auth import acting_owner
from ..app.crypto import decrypt, encrypt
from ..app.db.models import Account, utcnow

# Хост → каноничный ключ сайта (для кредов и фидов). Отдельно от FanFicFare-карты,
# т.к. сюда входят и сайты со своими адаптерами (author.today/readli/searchfloor).
_SITE_BY_HOST = {
    "ficbook.net": "ficbook",
    "fanfics.me": "fanfics",
    "archiveofourown.org": "ao3",
    "fanfiction.net": "ffn",
    "author.today": "authortoday",
    "readli.net": "readli",
    "searchfloor.org": "searchfloor",
}


def site_of_host(host: str) -> str:
    """Хост (в т.ч. поддомен) → ключ сайта; иначе сам хост."""
    host = (host or "").lower()
    for dom, key in _SITE_BY_HOST.items():
        if host == dom or host.endswith("." + dom):
            return key
    return host


def site_of_url(url: str) -> str:
    return site_of_host(urlparse(url).hostname or "")


_log = logging.getLogger("reader.accounts")


def _account(session: Session, site: str, owner: str | None) -> Account | None:
    owner = owner or acting_owner()
    return session.exec(
        select(Account).where(Account.site == site, Account.owner == owner)
    ).first()


def upsert_account(
    session: Session, site: str, username: str, password: str, owner: str | None = None
) -> Account:
    """Создать/обновить аккаунт сайта (пароль шифруется)."""
    owner = owner or acting_owner()
    acc = _account(session, site, owner)
    if acc:
        acc.username = username
        acc.enc_secret = encrypt(password)
    else:
        acc = Account(site=site, username=username, enc_secret=encrypt(password), owner=owner)
        session.add(acc)
    session.commit()
    session.refresh(acc)
    return acc


def list_accounts(session: Session, owner: str | None = None) -> list[dict]:
    """Аккаунты пользователя без секретов (для UI)."""
    owner = owner or acting_owner()
    accs = session.exec(select(Account).where(Account.owner == owner)).all()
    return [
        {"id": a.id, "site": a.site, "username": a.username,
         "last_check": a.last_check}
        for a in accs
    ]


def delete_account(session: Session, account_id: int, owner: str | None = None) -> bool:
    owner = owner or acting_owner()
    acc = session.get(Account, account_id)
    if not acc or acc.owner != owner:
        return False
    session.delete(acc)
    session.commit()
    return True


def creds_for_site(
    session: Session, site: str, owner: str | None = None
) -> tuple[str, str] | None:
    acc = _account(session, site, owner)
    if not acc or not acc.enc_secret:
        return None
    try:
        return (acc.username, decrypt(acc.enc_secret))
    except Exception as e:  # noqa: BLE001 — повреждённый/несовместимый токен
        _log.warning("аккаунт %s (%s): пароль не расшифровывается: %s", site, acc.owner, e)
        return None


def creds_for_host(
    session: Session, host: str, owner: str | None = None
) -> tuple[str, str] | None:
    return creds_for_site(session, site_of_host(host), owner=owner)


def set_cookies(session: Session, site: str, cookies: dict, owner: str | None = None) -> None:
    """Сохранить cookie-сессию аккаунта (шифрованно)."""
    import json
    acc = _account(session, site, owner)
    if acc:
        acc.cookies = encrypt(json.dumps(cookies))
        session.add(acc)
        session.commit()


def get_cookies(session: Session, site: str, owner: str | None = None) -> dict | None:
    import json
    acc = _account(session, site, owner)
    if not acc or not acc.cookies:
        return None
    try:
        return json.loads(decrypt(acc.cookies))
    except Exception as e:  # noqa: BLE001
        _log.warning("аккаунт %s (%s): куки не читаются: %s", site, acc.owner, e)
        return None


def touch_check(session: Session, site: str, owner: str | None = None) -> None:
    acc = _account(session, site, owner)
    if acc:
        acc.last_check = utcnow()
        session.add(acc)
        session.commit()
