"""プロスピA Vロード自動代行 — 定数・設定

キャプチャ (capture_psp.jsonl, 2026-11-20) から読み取った
サーバ側が期待する固定値をここに集約。バージョンアップで変わる値は
AppConfig 側を触るだけで差し替えられるようにしておく。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)

ACCOUNTS_FILE = DATA_DIR / "accounts.json"
STATE_FILE = DATA_DIR / "state.json"
LOG_FILE = DATA_DIR / "bot.log"


# ---------------------------------------------------------------------------
# アプリ側の固定値 (キャプチャから観測)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AppConfig:
    """`arb-as.mo.konami.net` にリクエストを打つための固定ヘッダ値群。

    `app_version` と `app_key` は定期的にアップデートで変わる。
    手元の実機で mitmproxy を一度流せば新しい値が取れるので、
    変わったらここだけ書き換える。
    """

    endpoint: str = "https://arb-as.mo.konami.net/arb/main/api/index.php"
    app_key: str = "7c9d0aa11e19e0dc6115da571aa450b2"
    app_version: str = "23.1.0"
    lang: str = "ja"
    # Android=2, iOS=1
    platform_id: str = "2"
    user_agent: str = "PSA-Android-Pixel 6a-16-bluejay"
    content_type: str = "application/x-www-form-urlencoded;charset=utf-8"
    # d9-val-a は 1 固定
    d9_val_a: str = "1"


# ---------------------------------------------------------------------------
# Vロード運転側のチューニング
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RunnerConfig:
    """1台のアカウントを回すときの安全策。BAN_要件.md と対応。"""

    # 試合間の最小/最大待機 (秒)。 1周≒10分 目標の高速設定 (ランダム幅は維持)
    inter_match_min: float = 2.0
    inter_match_max: float = 4.0
    # ときどき入る「人間っぽい」長めの手止まり (スマホを置く/画面を見る等)
    human_pause_chance: float = 0.03
    human_pause_min: float = 15.0
    human_pause_max: float = 30.0
    # N 試合ごとに長休憩
    long_break_every: int = 20
    long_break_min: float = 15.0
    long_break_max: float = 30.0
    # 1 セッションで回す最大試合数 (スタミナ+エナジー想定の上限)
    max_matches_per_session: int = 40
    # 1 日あたりの絶対上限 (0 = 無制限)
    max_matches_per_day: int = 0
    # auto_match 固定運用
    auto_match: int = 1
    # Vロード pennant_kind (キャプチャは 1 = レギュラー)
    pennant_kind: int = 1
    # ConfirmPennantMatch 既定値 (アカウントごとに上書き可)
    default_difficulty: int = 1
    default_team_id: int = 4
    # commentator_setting_bit は実機の値を流用
    commentator_setting_bit: int = 1
    # pitching 設定 (GetPennantMatch にそのまま乗る)
    setting_flag: str = "1074514515465666784"
    setting_flag2: str = "3283845123"
    # エナジー回復の既定値メモ (実際はアカウント毎の use_energy が優先。
    # 切替は注文時の選択 or Discord の /エナジー切替 コマンド)
    use_energy_recovery: bool = False
    # API コール間に挟む最小スリープ (秒) — 人間操作のクリック間隔を再現
    min_rpc_gap: float = 0.2
    max_rpc_gap: float = 0.5

    # ---- 並列実行の上限 ----
    # /新規発行 で同時に作成できる最大台数（プロキシ数×MAX_PER_PROXY を目安）
    max_concurrent_signup: int = 5
    # 引き継ぎ登録の同時実行数上限
    max_concurrent_takeover: int = 5
    # 同時稼働できる代行アカウント数の全体上限（0 = 無制限）
    max_concurrent_runs: int = 0


RUNNER = RunnerConfig()
APP = AppConfig()


# ---------------------------------------------------------------------------
# .env ロード (python-dotenv が無くても落ちないように)
# ---------------------------------------------------------------------------

def load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(ROOT / ".env")


def env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name, default)
    return v if v is not None and v != "" else default
