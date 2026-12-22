"""アカウント情報の永続化。
JSON 1 枚で済ませる。パスワードや token は AES-GCM で暗号化して保存。
鍵は OS のユーザーディレクトリ下の key.bin に置く (Windows ACL 任せ)。
"""
from __future__ import annotations

import base64
import json
import os
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from config import ACCOUNTS_FILE, DATA_DIR

KEY_FILE = DATA_DIR / "key.bin"


def _load_key() -> bytes:
    if KEY_FILE.exists():
        return KEY_FILE.read_bytes()
    k = AESGCM.generate_key(bit_length=256)
    KEY_FILE.write_bytes(k)
    try:
        os.chmod(KEY_FILE, 0o600)
    except OSError:
        pass
    return k


def _enc(aes: AESGCM, s: str) -> str:
    n = secrets.token_bytes(12)
    c = aes.encrypt(n, s.encode("utf-8"), b"psp-bot")
    return base64.b64encode(n + c).decode("ascii")


def _dec(aes: AESGCM, blob: str) -> str:
    raw = base64.b64decode(blob)
    return aes.decrypt(raw[:12], raw[12:], b"psp-bot").decode("utf-8")


@dataclass
class Account:
    discord_user_id: int
    login_id: str              # psa-userid, 272-876-212 形式
    token: str                 # login.Authorize に渡す認証トークン
    device_unique_id: str      # A02- + 32hex
    d9_val: str = "a5ee7d"     # GameGuard 由来、実機で更新する
    difficulty: int = 1
    team_id: int = 4
    priority_serial_id: str = "0"   # Vロードの優先選手。無い場合は "0"
    daily_count: int = 0
    daily_reset_ts: float = 0.0
    note: str = ""
    # BAN 対策: アカウント毎に端末 fingerprint も別にする
    user_agent: str = ""       # 空なら APP.user_agent (全アカ共通既定値)
    device_name: str = ""      # 機種名ログ用
    # エナジー使用 (スタミナ切れ時に自動で回復するか)
    use_energy: bool = False
    # 目標周回数 (0 = 無制限 / rem_cnt=0 まで)
    target_laps: int = 0

    def redacted(self) -> dict[str, Any]:
        d = asdict(self)
        d["token"] = self.token[:4] + "…"
        d["device_unique_id"] = self.device_unique_id[:8] + "…"
        return d


class AccountStore:
    """discord_user_id → list[Account] を 1 ユーザー複数アカウント想定で持つ。"""

    def __init__(self) -> None:
        self._aes = AESGCM(_load_key())
        self._data: dict[str, list[Account]] = {}
        self._load()

    # ----- IO -----
    def _load(self) -> None:
        if not ACCOUNTS_FILE.exists():
            return
        raw = json.loads(ACCOUNTS_FILE.read_text("utf-8"))
        for uid, lst in raw.items():
            accs: list[Account] = []
            for enc in lst:
                a = Account(**{**enc, "token": _dec(self._aes, enc["token"])})
                accs.append(a)
            self._data[uid] = accs

    def _save(self) -> None:
        out: dict[str, list[dict[str, Any]]] = {}
        for uid, lst in self._data.items():
            out[uid] = []
            for a in lst:
                d = asdict(a)
                d["token"] = _enc(self._aes, a.token)
                out[uid].append(d)
        tmp = ACCOUNTS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(ACCOUNTS_FILE)

    # ----- api -----
    def list(self, uid: int) -> list[Account]:
        return list(self._data.get(str(uid), []))

    def add(self, acc: Account) -> None:
        bucket = self._data.setdefault(str(acc.discord_user_id), [])
        bucket = [a for a in bucket if a.login_id != acc.login_id]
        bucket.append(acc)
        self._data[str(acc.discord_user_id)] = bucket
        self._save()

    def remove(self, uid: int, login_id: str) -> bool:
        bucket = self._data.get(str(uid), [])
        new = [a for a in bucket if a.login_id != login_id]
        if len(new) == len(bucket):
            return False
        self._data[str(uid)] = new
        self._save()
        return True

    def update(self, acc: Account) -> None:
        self.add(acc)

    def get(self, uid: int, login_id: str) -> Account | None:
        for a in self._data.get(str(uid), []):
            if a.login_id == login_id:
                return a
        return None
