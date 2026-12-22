"""Vロード自動代行のコアループ。

キャプチャで観測した 1 試合分のコマンド順を忠実に再現:
    menu.GetMatchMenu
    pennant.GetPennantV2
    pennant.ConfirmPennantMatch       (難易度・相手)
    exhibition.GetPartner             (助っ人)
    pennant.GetPennantMatch           (試合準備)
    pennant.DoPennantMatch            (試合開始, スタミナ消費)
    user.GetExp
    pennant.FinishPennantMatch        (結果送信, auto_match=1)
    pass.monthly.GetProgressNotice

BAN 要件側のルールは config.RUNNER を参照。
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Awaitable

from config import RUNNER
from psp_client import PspClient, PspApiError
from storage import Account, AccountStore

log = logging.getLogger(__name__)


@dataclass
class RunStats:
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    matches_done: int = 0
    matches_won: int = 0
    matches_lost: int = 0
    laps_done: int = 0
    stopped_reason: str = ""
    last_error: str = ""
    last_stamina: int | None = None
    last_energy: int | None = None
    last_medal: int | None = None


@dataclass
class VroadStatus:
    """起動した自動代行 1 個の状態。discord 側から参照する。"""

    account: Account
    stats: RunStats = field(default_factory=RunStats)
    running: bool = False
    task: asyncio.Task | None = None
    _stop_flag: asyncio.Event = field(default_factory=asyncio.Event)
    on_event: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None
    # feed_server が更新した最新値を取り直せるようにする
    store: "AccountStore | None" = None

    def request_stop(self, reason: str = "manual") -> None:
        self.stats.stopped_reason = reason
        self._stop_flag.set()

    def should_stop(self) -> bool:
        return self._stop_flag.is_set()

    def refresh_account(self) -> Account:
        """feed で更新された token / d9_val を反映した最新 Account を返す。"""
        if self.store is None:
            return self.account
        latest = self.store.get(self.account.discord_user_id, self.account.login_id)
        if latest is not None:
            self.account = latest
        return self.account


class VroadRunner:
    """1 アカウント = 1 インスタンス。"""

    def __init__(self, status: VroadStatus):
        self.s = status
        self.a = status.refresh_account()
        self._last_round_no: int | None = None

    async def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        if self.s.on_event:
            try:
                await self.s.on_event(kind, payload)
            except Exception:
                log.exception("on_event handler raised")

    async def _sleep_between_matches(self) -> None:
        d = random.uniform(RUNNER.inter_match_min, RUNNER.inter_match_max)
        if random.random() < RUNNER.human_pause_chance:
            d += random.uniform(RUNNER.human_pause_min, RUNNER.human_pause_max)
        log.info("[%s] sleep %.1fs", self.a.login_id, d)
        try:
            await asyncio.wait_for(self.s._stop_flag.wait(), timeout=d)
        except asyncio.TimeoutError:
            pass

    async def _long_break(self) -> None:
        d = random.uniform(RUNNER.long_break_min, RUNNER.long_break_max)
        await self._emit("long_break", {"seconds": d})
        try:
            await asyncio.wait_for(self.s._stop_flag.wait(), timeout=d)
        except asyncio.TimeoutError:
            pass

    async def run(self) -> None:
        self.s.running = True
        self.s.stats = RunStats()
        try:
            import proxy_pool
            _proxy = proxy_pool.acquire(self.a.login_id)
            log.info("[%s] proxy=%s", self.a.login_id, proxy_pool.masked(_proxy))
            async with PspClient(
                proxy=_proxy,
                login_id=self.a.login_id,
                token=self.a.token,
                device_unique_id=self.a.device_unique_id,
                d9_val=self.a.d9_val,
                user_agent=self.a.user_agent,
            ) as c:
                await c.login()
                await self._emit("login_ok", {"session": c.session.session_key[:12]})

                # 実機が login 直後に叩く補助コマンド群 (順序はキャプチャ準拠)
                try:
                    await c.set_fraud_detection(codes="2103")
                except PspApiError as e:
                    log.warning("[%s] fraud detection notice failed: %s", self.a.login_id, e)
                try:
                    await c.is_interrupt(
                        setting_flag=RUNNER.setting_flag,
                        setting_flag2=RUNNER.setting_flag2,
                    )
                except PspApiError as e:
                    log.warning("[%s] is_interrupt failed: %s", self.a.login_id, e)

                # 現在の Vロード状況
                pv = await c.get_pennant_v2()
                rem = pv.get("rem_cnt", 0)
                win_quota = pv.get("win_quota", 0)
                await self._emit("vroad_status", {
                    "rem_cnt": rem, "win_quota": win_quota,
                    "win": pv.get("win"), "lose": pv.get("lose"),
                    "medal": pv.get("medal"),
                })
                if rem <= 0:
                    self.s.stats.stopped_reason = "rem_cnt=0 (ノルマ達成済)"
                    return
                # 周回数カウンタ (target_laps=0 なら無制限)
                laps_target = int(self.a.target_laps or 0)
                laps_done = 0
                session_matches = 0   # このセッションで消化した試合数 (上限で休憩)

                # ----- マッチングループ -----
                while not self.s.should_stop():
                    if (RUNNER.max_matches_per_session > 0
                            and session_matches >= RUNNER.max_matches_per_session):
                        # セッション上限: 止めずに長めの休憩 + 再ログインして続行
                        break_sec = random.uniform(165, 195)   # 約3分
                        log.info("[%s] session cap %d reached, break %.0fs then continue",
                                 self.a.login_id, RUNNER.max_matches_per_session, break_sec)
                        await self._emit("session_break", {"sec": break_sec})
                        try:
                            await asyncio.wait_for(self.s._stop_flag.wait(),
                                                   timeout=break_sec)
                            break   # 休憩中に停止指示が出た
                        except asyncio.TimeoutError:
                            pass
                        try:
                            await c.login()
                        except Exception as le:
                            log.warning("[%s] re-login after break failed: %s",
                                        self.a.login_id, le)
                        session_matches = 0
                        continue
                    if RUNNER.max_matches_per_day > 0 and self.a.daily_count >= RUNNER.max_matches_per_day:
                        self.s.stats.stopped_reason = (
                            f"日次上限 {RUNNER.max_matches_per_day} 試合"
                        )
                        break

                    # 毎試合の頭で最新値を取り直す (feed_server が更新していれば反映)
                    latest = self.s.refresh_account()
                    if c.session is not None:
                        if latest.d9_val != c.session.d9_val:
                            log.info("[%s] d9-val rotated %s -> %s",
                                     latest.login_id, c.session.d9_val[:6], latest.d9_val[:6])
                            c.session.d9_val = latest.d9_val
                        self.a = latest

                    try:
                        await self._play_one(c)
                        self._auth_retries = 0
                    except PspApiError as e:
                        self.s.stats.last_error = str(e)
                        log.warning("[%s] rpc error: %s", self.a.login_id, e)
                        await self._emit("rpc_error", {"error": str(e)})
                        # 認証系エラーはセッション切れの可能性が高いので再ログインして続行
                        if e.status_code in (401, 403, 419) or "session" in e.msg.lower():
                            self._auth_retries = getattr(self, "_auth_retries", 0) + 1
                            if self._auth_retries > 3:
                                self.s.stats.stopped_reason = "認証エラー (再ログイン3回失敗) → 停止"
                                break
                            log.info("[%s] session expired? re-login attempt %d",
                                     self.a.login_id, self._auth_retries)
                            await self._emit("relogin", {"attempt": self._auth_retries})
                            try:
                                await c.login()
                            except Exception as le:
                                log.warning("[%s] re-login failed: %s", self.a.login_id, le)
                                await asyncio.sleep(10)
                            continue
                        # それ以外は少し待って続行
                        await asyncio.sleep(10)
                        continue
                    except Exception as e:
                        self.s.stats.last_error = repr(e)
                        log.exception("[%s] unexpected", self.a.login_id)
                        self.s.stats.stopped_reason = f"例外: {e}"
                        break

                    session_matches += 1

                    # 試合間待機
                    if self.s.should_stop():
                        break
                    if self.s.stats.matches_done % RUNNER.long_break_every == 0:
                        await self._long_break()
                    else:
                        await self._sleep_between_matches()

                self.s.stats.finished_at = time.time()
                await self._emit("session_end", {
                    "matches": self.s.stats.matches_done,
                    "won": self.s.stats.matches_won,
                    "lost": self.s.stats.matches_lost,
                    "reason": self.s.stats.stopped_reason,
                })
        finally:
            self.s.running = False

    # ------------------------------------------------------------------
    # 1 試合分の RPC シーケンス
    # ------------------------------------------------------------------
    async def _recover_with_gift_fallback(self, c) -> dict[str, Any]:
        """エナジー回復。失敗 (エナジー切れ等) したらプレゼントBOXの
        エナジーを受け取ってから回復を再試行する。"""
        rec = await c.use_energy_recovery()
        if rec.get("ok"):
            return rec
        try:
            claim = await c.claim_energy_gifts(self.a.team_id)
        except Exception as e:
            log.warning("[%s] claim energy gifts failed: %s", self.a.login_id, e)
            return rec
        if claim.get("claimed"):
            log.info("[%s] claimed %d energy gifts (+%d, balance=%s)",
                     self.a.login_id, claim["claimed"], claim["amount"],
                     claim.get("energy"))
            await self._emit("gift_energy_claimed", {
                "count": claim["claimed"], "amount": claim["amount"],
                "energy": claim.get("energy")})
            if claim.get("energy") is not None:
                self.s.stats.last_energy = claim["energy"]
            rec2 = await c.use_energy_recovery()
            if rec2.get("ok"):
                return rec2
        return rec

    async def _play_one(self, c: PspClient) -> None:
        # メニュー画面を 1 回触る (実機の自然な遷移)
        menu = await c.get_match_menu()
        pv = await c.get_pennant_v2()

        # 実機は Vロード入場時に AbortPennant で残存状態を掃除してから入り直す
        # (Bot の中途半端な Confirm 残りがあると GetPennantMatch が 409 になる)
        try:
            await c.abort_pennant()
            pv = await c.get_pennant_v2()
        except Exception:
            pass

        # 周回完了検知: latest_round_no が増えたら 1 周完了
        cur_round = int(pv.get("latest_round_no") or 0)
        if self._last_round_no is not None and cur_round > self._last_round_no:
            self.s.stats.laps_done = (self.s.stats.laps_done or 0) + 1
            await self._emit("lap_done", {
                "laps_done": self.s.stats.laps_done,
                "laps_target": self.a.target_laps,
                "round_no": cur_round,
            })
            if self.a.target_laps and self.s.stats.laps_done >= self.a.target_laps:
                self.s.stats.stopped_reason = f"目標 {self.a.target_laps} 周達成"
                self.s.request_stop("laps_target reached")
                return
        self._last_round_no = cur_round

        if pv.get("rem_cnt", 0) <= 0:
            self.s.stats.stopped_reason = "rem_cnt=0 到達"
            self.s.request_stop("rem_cnt=0")
            return

        # 試合準備
        confirm = await c.confirm_pennant_match(
            difficulty=self.a.difficulty,
            team_id=self.a.team_id,
            pennant_kind=RUNNER.pennant_kind,
        )
        starters = confirm.get("starters", [])
        pennant_detail = confirm.get("pennantDetail", [])
        # ここで取り出せる優先選手シリアルを aplog に乗せる
        prio_player = confirm.get("priority_player_info", {}) or {}
        prio_serial = str(prio_player.get("serial_no") or self.a.priority_serial_id or "0")
        team_spirits = int(confirm.get("team_spirits") or 0)
        # mvp 用にスターターの serial_no 取得 (auto_match=1 時は starter が mvp)
        starter_serial = ""
        for s in starters:
            if isinstance(s, dict) and s.get("serial_no"):
                starter_serial = str(s["serial_no"])
                break

        # 助っ人取得
        partner_res = await c.get_partner(jump_id=2)
        partner = partner_res.get("partner", {})
        partner_cd = partner.get("unique_cd")
        if not partner_cd:
            raise PspApiError(500, "exhibition.GetPartner", 500,
                              "partner.unique_cd missing", partner_res)

        # 試合番号は Vロード round の中で順繰り。キャプチャは 101,102 …
        pennant_match_id = self._next_match_id(pv)

        # 試合準備 (サーバに現有オーダーを問い合わせ)
        prep = await c.get_pennant_match(
            pennant_match_id=pennant_match_id,
            partner_unique_cd=partner_cd,
            setting_flag=RUNNER.setting_flag,
            setting_flag2=RUNNER.setting_flag2,
            commentator_setting_bit=RUNNER.commentator_setting_bit,
        )
        self_info = prep.get("self_info", {})
        opp_info = prep.get("npc_info", {})
        self_spirits = int(self_info.get("spirits") or team_spirits or 0)
        opp_spirits = int(opp_info.get("spirits") or 0)
        combo_self = sum(c.get("spirits", 0) for c in self_info.get("combos", []) if isinstance(c, dict))
        combo_opp = sum(c.get("spirits", 0) for c in opp_info.get("combos", []) if isinstance(c, dict))
        used_uniforms = self._collect_uniforms(self_info.get("orders", []))

        # 試合開始前にスタミナ確認 (必要なら回復)
        current_stamina = int(do_res_prev_action if (do_res_prev_action := self.s.stats.last_stamina) else 100)
        if current_stamina < 20:
            # 自然回復 or エナジー使用
            if self.a.use_energy:
                rec = await self._recover_with_gift_fallback(c)
                if rec.get("ok"):
                    log.info("[%s] energy recovery via %s", self.a.login_id, rec.get("command"))
                    await self._emit("energy_recovered", {"command": rec.get("command")})
                else:
                    # 回復失敗 → 待機フォールバック
                    wait_sec = 600
                    log.warning("[%s] energy recovery failed, falling back to wait %.0fs: %s",
                                self.a.login_id, wait_sec, rec.get("errors"))
                    try:
                        await asyncio.wait_for(self.s._stop_flag.wait(), timeout=wait_sec)
                    except asyncio.TimeoutError:
                        pass
            else:
                # スタミナ自然回復待ち (20 分 = 1 回復なので 100 回復に 33 分、安全目に 10 分)
                wait_sec = 600
                log.info("[%s] stamina low (%d), waiting %ds", self.a.login_id, current_stamina, wait_sec)
                await self._emit("stamina_wait", {"stamina": current_stamina, "wait_sec": wait_sec})
                try:
                    await asyncio.wait_for(self.s._stop_flag.wait(), timeout=wait_sec)
                except asyncio.TimeoutError:
                    pass

        # 試合開始 (スタミナ消費)
        do_res = await c.do_pennant_match(
            pennant_match_id=pennant_match_id,
            partner_unique_cd=partner_cd,
            setting_flag=RUNNER.setting_flag,
            setting_flag2=RUNNER.setting_flag2,
            commentator_setting_bit=RUNNER.commentator_setting_bit,
        )
        # 実機フロー: スタミナ不足 (error_cd) ならエナジー回復 → GetPennantMatch から再試行
        if do_res.get("error_cd"):
            recovered = False
            if self.a.use_energy:
                rec = await self._recover_with_gift_fallback(c)
                if rec.get("ok"):
                    recovered = True
                    log.info("[%s] energy recovery (after error_cd) via %s",
                             self.a.login_id, rec.get("command"))
                    await self._emit("energy_recovered", {"command": rec.get("command")})
                    prep = await c.get_pennant_match(
                        pennant_match_id=pennant_match_id,
                        partner_unique_cd=partner_cd,
                        setting_flag=RUNNER.setting_flag,
                        setting_flag2=RUNNER.setting_flag2,
                        commentator_setting_bit=RUNNER.commentator_setting_bit,
                    )
                    do_res = await c.do_pennant_match(
                        pennant_match_id=pennant_match_id,
                        partner_unique_cd=partner_cd,
                        setting_flag=RUNNER.setting_flag,
                        setting_flag2=RUNNER.setting_flag2,
                        commentator_setting_bit=RUNNER.commentator_setting_bit,
                    )
            if not recovered or do_res.get("error_cd"):
                # 試合が開始できていない (スタミナ不足等) のに終了送信すると
                # FinishPennantMatch が 409 になる。送らず待機して次で再試行。
                wait_sec = 600
                log.warning("[%s] match not started (error_cd=%s), waiting %ds",
                            self.a.login_id, do_res.get("error_cd"), wait_sec)
                await self._emit("stamina_wait", {
                    "stamina": self.s.stats.last_stamina, "wait_sec": wait_sec})
                try:
                    await asyncio.wait_for(self.s._stop_flag.wait(), timeout=wait_sec)
                except asyncio.TimeoutError:
                    pass
                return
        self.s.stats.last_stamina = do_res.get("after_action")

        # 試合進行相当の時間 (auto_match=1 の実機所要秒を模す)
        match_dur = random.uniform(22.0, 35.0)  # 22秒未満は Finish が 409 になるため下限は実績値 (2026-12-02)
        log.info("[%s] match %d simulating %.1fs", self.a.login_id, pennant_match_id, match_dur)
        try:
            await asyncio.wait_for(self.s._stop_flag.wait(), timeout=match_dur)
            # stop flag が立った → 試合は FinishPennantMatch で畳む (捨て試合として敗北送信)
        except asyncio.TimeoutError:
            pass

        # 経験値情報は実機が必ず叩いているので挟む
        await c.get_exp()

        # 勝敗を spirits 差で決め打ち。勝率を少し落として (0.85 相当)
        my_score, opp_score, result = self._pick_outcome(self_spirits + combo_self,
                                                       opp_spirits + combo_opp)

        # aplog を組む (auto_match=1 時はカウンタ系フィールドを送らない — キャプチャ準拠)
        aplog = {
            "player_spirits": {
                "before_match_base": self_spirits,
                "combo": combo_self,
                "before_match_all": self_spirits + combo_self,
                "request": 0,
                "match_result_base": self_spirits,
                "match_result_all": self_spirits + combo_self,
            },
            "opponent_spirits": {
                "before_match_base": opp_spirits,
                "combo": combo_opp,
                "before_match_all": opp_spirits + combo_opp,
                "request": 0,
                "match_result_base": opp_spirits,
                "match_result_all": opp_spirits + combo_opp,
            },
            "auto_match": RUNNER.auto_match,
            "priority_action": 0,
            "priority_serial_id": prio_serial,
            "match_status": 1,
            "request_point": 0,
            "inning_side": 0 if RUNNER.auto_match else 1,
            "stadium": int(prep.get("stadium") or 0),
            "event_kind": 1,
            "match_count": 1,
            "used_uniforms": used_uniforms,
        }
        if RUNNER.auto_match == 0:
            # 手動時だけアクションカウントを送る
            aplog["play_count"] = 3
            aplog["action_count"] = 3
            aplog["action_batting_count"] = 1
            aplog["action_pitching_count"] = 2
            aplog["priority_action_count"] = 0
            aplog["priority_action_play_count"] = 0
            aplog["batting_count"] = 1
            aplog["pitching_count"] = 2

        fin = await c.finish_pennant_match(
            pennant_match_id=pennant_match_id,
            result=result,
            my_score=my_score,
            opp_score=opp_score,
            aplog=aplog,
            mode=1,
            pennant_kind=RUNNER.pennant_kind,
            mvp=[starter_serial] if starter_serial else ([prio_serial] if prio_serial and prio_serial != "0" else []),
            setting_flag=RUNNER.setting_flag,
            setting_flag2=RUNNER.setting_flag2,
            commentator_setting_bit=RUNNER.commentator_setting_bit if RUNNER.auto_match == 0 else 0,
        )
        await c.monthly_progress_notice()

        hdr = fin.get("header", {}) or {}
        rec = fin.get("pennant_record", {}) or {}
        self.s.stats.last_stamina = hdr.get("action") or self.s.stats.last_stamina
        self.s.stats.last_energy = hdr.get("energy")
        self.s.stats.last_medal = fin.get("medal")
        self.s.stats.matches_done += 1
        if result == 1:
            self.s.stats.matches_won += 1
        elif result == 2:
            self.s.stats.matches_lost += 1

        await self._emit("match_done", {
            "match_id": pennant_match_id,
            "result": result,
            "my_score": my_score,
            "opp_score": opp_score,
            "stamina": self.s.stats.last_stamina,
            "energy": self.s.stats.last_energy,
            "medal": self.s.stats.last_medal,
            "record": {"win": rec.get("win"), "lose": rec.get("lose"), "draw": rec.get("draw")},
        })

    # ------------------------------------------------------------------
    @staticmethod
    def _next_match_id(pv: dict[str, Any]) -> int:
        """Vロードの試合 ID を推定。
        キャプチャは round1 で 101 → 102 と並んでいたので、
        latest_round_no * 100 + 試合連番 を基本にする。
        """
        rnd = int(pv.get("latest_round_no") or 1)
        win = int(pv.get("win") or 0)
        lose = int(pv.get("lose") or 0)
        draw = int(pv.get("draw") or 0)
        gu = int(pv.get("giveup") or 0)
        idx = win + lose + draw + gu + 1  # 1-based
        return rnd * 100 + idx

    @staticmethod
    def _collect_uniforms(orders: list[Any]) -> list[int]:
        """used_uniforms フィールド。
        実機キャプチャは両試合とも固定で [101, 201, 102, 202, ..., 112, 212] の 24 件。
        orders の個別選手情報には uniform フィールドが無いため、固定パターンを返す。
        (サーバー側は値を見てない可能性が高いが、構造は保つ)"""
        out: list[int] = []
        for i in range(1, 13):
            out.append(100 + i)   # ホーム側
            out.append(200 + i)   # ビジター側
        return out

    @staticmethod
    def _pick_outcome(self_power: int, opp_power: int) -> tuple[int, int, int]:
        """result: 1=勝ち, 2=負け, 3=引き分け。
        スピリッツ差 + 乱数で勝ちやすくするが、連勝しすぎないよう揺らぎを入れる。"""
        # 常時勝ち (2026-12-02 MA指定)。スコアは勝ちとして自然な形に。
        opp = random.randint(0, 3)
        mine = opp + random.randint(1, 4)
        return mine, opp, 1
