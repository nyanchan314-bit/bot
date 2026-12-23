"""プロスピA Vロード自動代行 — 定数・設定"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)

ACCOUNTS_FILE = DATA_DIR / "accounts.json"
STATE_FILE = DATA_DIR / "state.json"
LOG_FILE = DATA_DIR / "bot.log"


@dataclass(frozen=True)
class AppConfig:
    endpoint: str = "https://arb-as.mo.konami.net/arb/main/api/index.php"
    app_key: str = "7c9d0aa11e19e0dc6115da571aa450b2"
    app_version: str = "23.1.0"
    lang: str = "ja"
    platform_id: str = "2"
    user_agent: str = "PSA-Android-Pixel 6a-16-bluejay"
    content_type: str = "application/x-www-form-urlencoded;charset=utf-8"
    d9_val_a: str = "1"


@dataclass(frozen=True)
class RunnerConfig:
    inter_match_min: float = 2.0
    inter_match_max: float = 4.0
    human_pause_chance: float = 0.03
    human_pause_min: float = 15.0
    human_pause_max: float = 30.0
    long_break_every: int = 20
    long_break_min: float = 15.0
    long_break_max: float = 30.0
    max_matches_per_session: int = 40
    max_matches_per_day: int = 0
    auto_match: int = 1
    pennant_kind: int = 1
    default_difficulty: int = 1
    default_team_id: int = 4
    commentator_setting_bit: int = 1
    setting_flag: str = "1074514515465666784"
    setting_flag2: str = "3283845123"
    use_energy_recovery: bool = False
    min_rpc_gap: float = 0.2
    max_rpc_gap: float = 0.5

    # ---- 並列実行の上限 ----
    max_concurrent_signup: int = 50      # 新規発行の同時実行上限 (50台対応)
    max_concurrent_takeover: int = 50    # 引き継ぎ登録の同時実行上限 (50台対応)
    max_concurrent_runs: int = 0         # 同時稼働の全体上限 (0=無制限)


RUNNER = RunnerConfig()
APP = AppConfig()


def load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(ROOT / ".env")


def env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name, default)
    return v if v is not None and v != "" else default
