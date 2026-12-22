"""プロキシプール (IP分散用)。

proxy.txt に 1 行 1 プロキシで書く:
    http://user:pass@host:port
    http://host:port
    socks5://user:pass@host:port

- アカウント (login_id) ごとに安定割当 (同じアカは常に同じプロキシ)
- 1 プロキシあたり最大 MAX_PER_PROXY アカウントまで
- proxy.txt が空 / 無ければ直通 (None)
"""
from __future__ import annotations

import hashlib
import os
from urllib.parse import urlparse

MAX_PER_PROXY = 3
_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "proxy.txt")

_proxies: list[str] | None = None
_assign: dict[str, str] = {}
_counts: dict[str, int] = {}


def _load() -> list[str]:
    global _proxies
    if _proxies is None:
        out: list[str] = []
        try:
            with open(_PATH, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        out.append(line)
        except FileNotFoundError:
            pass
        _proxies = out
    return _proxies


def acquire(account_key: str) -> str | None:
    """アカウントキー (login_id 等) に対して安定したプロキシを返す。無ければ None。"""
    pool = _load()
    if not pool:
        return None
    if account_key in _assign:
        return _assign[account_key]
    # ハッシュで開始位置を決めて、空きのあるプロキシを探す
    start = int(hashlib.md5(account_key.encode()).hexdigest(), 16) % len(pool)
    chosen = None
    for i in range(len(pool)):
        cand = pool[(start + i) % len(pool)]
        if _counts.get(cand, 0) < MAX_PER_PROXY:
            chosen = cand
            break
    if chosen is None:  # 全部上限 → 一番使われてないもの
        chosen = min(pool, key=lambda p: _counts.get(p, 0))
    _assign[account_key] = chosen
    _counts[chosen] = _counts.get(chosen, 0) + 1
    return chosen


def is_socks(proxy: str | None) -> bool:
    return bool(proxy) and proxy.startswith(("socks5://", "socks4://", "socks5h://"))


def masked(proxy: str | None) -> str:
    if not proxy:
        return "direct"
    u = urlparse(proxy)
    return f"{u.scheme}://{u.hostname}:{u.port}"


def connector_for(proxy: str | None):
    """SOCKS の場合は aiohttp 用コネクタを返す。HTTP/直通は None。"""
    if is_socks(proxy):
        from aiohttp_socks import ProxyConnector
        return ProxyConnector.from_url(proxy.replace("socks5h://", "socks5://"))
    return None


def request_proxy(proxy: str | None) -> str | None:
    """HTTP プロキシはリクエスト単位で渡す。SOCKS/直通は None。"""
    if proxy and not is_socks(proxy):
        return proxy
    return None
