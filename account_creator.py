"""新規アカウント作成フロー (並列安全ラッパー)。

既存の create_full_account をそのまま呼び出すが、
並列実行時に競合しうるグローバル状態がないことを前提とする。
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

log = logging.getLogger(__name__)


def new_device_unique_id() -> str:
    """端末ごとの device_unique_id を生成する (アカウントごとに独立)。"""
    return str(uuid.uuid4())


async def create_full_account() -> dict[str, Any]:
    """新規アカウントを1つ作成する。

    並列安全: 呼び出しごとに独立した端末プロファイル・device_unique_id を使い、
    グローバル状態を共有しないこと。

    戻り値:
        {"ok": True, "login_id": ..., "token": ..., "user_name": ...,
         "trans_cd": ..., "trans_password": ..., "device_name": ...}
        または {"ok": False, "errors": [...]}
    """
    # ★ ここに既存の account_creator.py の実装をそのまま入れる ★
    # 以下はプレースホルダーです。実際の実装に置き換えてください。
    raise NotImplementedError(
        "account_creator.py の create_full_account 実装をここに貼り付けてください")
