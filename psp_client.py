"""プロスピA API 低レベルクライアント。

キャプチャで観測した
    POST https://arb-as.mo.konami.net/arb/main/api/index.php
    body: {"command_name": "...", "params": {...}}
    各種 d9-* ヘッダと device_unique_id / psa-userid
を再現する。

- app_api_count は AccountSession 内で 1 から自動連番
- login.Authorize で session_key を取り、以降 d9-session-key に乗せる
- d9-val は GameGuard 由来 — 実機から取得した文字列を Account.d9_val に保存して流用
- エラー時 app_api_error_cd をサーバに返す運用 (次 API のカウンタに前回エラーを乗せる)
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from config import APP, RUNNER

log = logging.getLogger(__name__)


class PspApiError(RuntimeError):
    def __init__(self, status_code: int, command: str, error_cd: int, msg: str, raw: dict):
        super().__init__(f"{command} failed status={status_code} cd={error_cd} msg={msg!r}")
        self.status_code = status_code
        self.command = command
        self.error_cd = error_cd
        self.msg = msg
        self.raw = raw


@dataclass
class AccountSession:
    """1 アカウント分のステート。

    毎回 PspClient から new する。同一 Bot プロセス内で複数アカウントを並走させるときは
    別インスタンスにすること (api_count / session_key の相互干渉を避ける)。
    """

    login_id: str
    token: str
    device_unique_id: str
    d9_val: str
    http: aiohttp.ClientSession

    proxy: str = ""   # HTTPプロキシ (リクエスト単位で渡す)。SOCKS時は空 (コネクタ側で処理)
    prev_step: str = ""   # previous-step ヘッダ (必要な局面でセット。空なら送らない)
    session_key: str = "null"
    api_count: int = 1
    last_error_cd: int = 0
    user_agent: str = ""   # 空なら APP.user_agent (全アカ共通既定)

    def _headers(self, api_name: str) -> dict[str, str]:
        return {
            "Cache-Control": "no-cache",
            "User-Agent": self.user_agent or APP.user_agent,
            "Content-Type": APP.content_type,
            "d9-app-key": APP.app_key,
            "d9-app-version": APP.app_version,
            "d9-lang": APP.lang,
            "d9-session-key": self.session_key,
            "device-platform-id": APP.platform_id,
            "device_unique_id": self.device_unique_id,
            "psa-userid": self.login_id,
            "api-name": api_name,
            "d9-val": self.d9_val,
            "d9-val-a": APP.d9_val_a,
            "Host": "arb-as.mo.konami.net",
            "Connection": "Keep-Alive",
            "Accept-Encoding": "gzip",
        }

    async def _gap(self) -> None:
        await asyncio.sleep(random.uniform(RUNNER.min_rpc_gap, RUNNER.max_rpc_gap))

    async def call(self, command_name: str, params: dict[str, Any] | None = None,
                   *, raise_on_error: bool = True) -> dict[str, Any]:
        """1 コマンド呼び出し。戻り値は `result` の中身だけ返す。"""
        await self._gap()
        p = dict(params or {})
        p["app_api_count"] = self.api_count
        p["app_api_error_cd"] = self.last_error_cd
        body = {"command_name": command_name, "params": p}

        hdr = self._headers(command_name)
        if self.prev_step:
            hdr["previous-step"] = self.prev_step
        self.api_count += 1

        try:
            _kw = {}
            if self.proxy:
                _kw["proxy"] = self.proxy
            async with self.http.post(APP.endpoint, headers=hdr,
                                      data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                      timeout=aiohttp.ClientTimeout(total=30), **_kw) as r:
                raw_bytes = await r.read()
                text = raw_bytes.decode("utf-8", errors="replace")
                status = r.status
        except aiohttp.ClientError as e:
            self.last_error_cd = 9001
            raise PspApiError(0, command_name, 9001, f"network: {e}", {})

        try:
            data = json.loads(text) if text else {}
        except json.JSONDecodeError:
            self.last_error_cd = 9002
            raise PspApiError(status, command_name, 9002, "non-json", {"body": text[:400]})

        sc = int(data.get("statusCode", 0))
        err_msg = data.get("errorMessage") or data.get("systemMessage") or ""
        if sc != 200:
            self.last_error_cd = sc
            if raise_on_error:
                raise PspApiError(sc, command_name, sc, err_msg, data)
            return data
        self.last_error_cd = 0

        _res = data.get("result")
        log.debug("ok cmd=%s count=%s session=%s result_keys=%s",
                  command_name, p["app_api_count"], self.session_key[:12],
                  list(_res.keys())[:8] if isinstance(_res, dict) else type(_res).__name__)
        return data.get("result", {}) or {}


class PspClient:
    """アカウント 1 つを一通り回すための高レベルラッパ。

    Pythonic な async context manager として使う。
        async with PspClient(acc) as c:
            await c.login()
            await c.run_vroad_loop(...)
    """

    def __init__(self, login_id: str, token: str, device_unique_id: str, d9_val: str,
                 user_agent: str = "", proxy: str | None = None):
        self.login_id = login_id
        self.token = token
        self.device_unique_id = device_unique_id
        self.d9_val = d9_val
        self.user_agent = user_agent
        self.proxy = proxy
        self._http: aiohttp.ClientSession | None = None
        self.session: AccountSession | None = None

    async def __aenter__(self) -> "PspClient":
        self._http = aiohttp.ClientSession(
            headers={"Accept": "*/*"},
            timeout=aiohttp.ClientTimeout(total=30),
        )
        self.session = AccountSession(
            login_id=self.login_id,
            token=self.token,
            device_unique_id=self.device_unique_id,
            d9_val=self.d9_val,
            user_agent=self.user_agent,
            http=self._http,
        )
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._http:
            await self._http.close()

    # ---------- high-level ----------
    async def get_system_info(self) -> dict[str, Any]:
        assert self.session
        return await self.session.call("GetSystemInfo", {"client_type": 2})

    async def login(self) -> str:
        """login.Authorize → session_key を受け取ってセットする。"""
        assert self.session
        # 初回起動を忠実に真似て GetSystemInfo を先に 1 発
        try:
            await self.get_system_info()
        except PspApiError as e:
            log.warning("GetSystemInfo failed, continuing: %s", e)

        res = await self.session.call("login.Authorize", {
            "login_id": self.login_id,
            "token": self.token,
            "device_unique_id": self.device_unique_id,
        })
        sk = res.get("session_key")
        if not sk:
            raise PspApiError(500, "login.Authorize", 500, "no session_key", res)
        self.session.session_key = sk
        log.info("login ok %s → session=%s…", self.login_id, sk[:12])
        return sk

    async def use_energy_recovery(self, portion: int = 0) -> dict[str, Any]:
        """エナジー消費でスタミナ (action) を回復する。

        APK 解析 (libAll.so) で判明した正式 API:
          item.RecoverAction      - 全回復 (既定)
          item.Recover20Action    - 20 回復
          item.Recover40Action    - 40 回復
          item.Recover60Action    - 60 回復
          item.Recover80Action    - 80 回復
        """
        cmd = {
            20: "item.Recover20Action",
            40: "item.Recover40Action",
            60: "item.Recover60Action",
            80: "item.Recover80Action",
        }.get(portion, "item.RecoverAction")
        try:
            # 実機キャプチャ (2026-12-02): パラメータは {"jump_id": 2}、
            # 成功時の result は null (空) が正常。エラー時のみ statusCode 付き dict が返る
            res = await self.session.call(cmd, {"jump_id": 2}, raise_on_error=False)
            log.info("energy recovery %s raw response: %r", cmd, res)
            if isinstance(res, dict) and res.get("statusCode") not in (None, 200):
                return {"ok": False, "command": cmd,
                        "errors": [f"statusCode={res.get('statusCode')} "
                                   f"errorMessage={res.get('errorMessage')!r}"]}
            return {"ok": True, "command": cmd, "raw": res}
        except PspApiError as e:
            return {"ok": False, "command": cmd,
                    "errors": [f"cd={e.error_cd} msg={e.msg!r}"]}

    async def get_energy_info(self) -> dict[str, Any]:
        """エナジー保有数・課金エナジー等の情報取得 (APK 解析由来)。"""
        return await self.session.call("shop.GetEnergyInfo")

    # ---- プレゼントBOX (gift) ----
    # 実機キャプチャ (2026-12-02 Capture E) で確認:
    #   gift.GetGiftList {limit_type:2, limit:100, offset:0, team_id, kind:0, is_desc:false}
    #     -> result.gift_array[] {gift_id, type, type_sub, amount, msg, limit_time}
    #        エナジーは type=4 かつ type_sub=990000005、amount がエナジー数
    #   gift.ReceiveGift {gift_id: "文字列", team_id} -> result {energy, success}
    async def get_gift_list(self, team_id: int, limit: int = 100,
                            offset: int = 0) -> dict[str, Any]:
        return await self.session.call(
            "gift.GetGiftList",
            {"limit_type": 2, "limit": limit, "offset": offset,
             "team_id": team_id, "kind": 0, "is_desc": False},
            raise_on_error=False)

    async def receive_gift(self, gift_id: Any, team_id: int) -> dict[str, Any]:
        return await self.session.call(
            "gift.ReceiveGift",
            {"gift_id": str(gift_id), "team_id": team_id},
            raise_on_error=False)

    async def claim_energy_gifts(self, team_id: int) -> dict[str, Any]:
        """プレゼントBOX内のエナジーを全て受け取る。
        戻り値: {"claimed": 件数, "amount": 合計エナジー, "energy": 受取後残高 or None}
        実機 (Capture E) は gift 系を previous-step: 5 で呼ぶので合わせる。
        team_id が合わないと一覧が取れない場合があるため候補を試す。"""
        claimed = 0
        amount = 0
        energy: int | None = None
        prev = self.session.prev_step
        self.session.prev_step = "5"
        try:
            use_team = team_id
            lst = await self.get_gift_list(use_team)
            if not isinstance(lst.get("gift_array"), list):
                log.warning("get_gift_list unexpected response (team=%s): %s",
                            use_team, str(lst)[:300])
                for alt in (12, 4):
                    if alt == use_team:
                        continue
                    lst2 = await self.get_gift_list(alt)
                    if isinstance(lst2.get("gift_array"), list):
                        use_team = alt
                        lst = lst2
                        break
                    log.warning("get_gift_list unexpected response (team=%s): %s",
                                alt, str(lst2)[:300])
            for _ in range(5):  # 受け取るたびに一覧が縮むので常に先頭を見直す
                gifts = lst.get("gift_array") if isinstance(lst, dict) else None
                if not isinstance(gifts, list):
                    break
                if isinstance(lst.get("energy"), int):
                    energy = lst["energy"]
                targets = [g for g in gifts
                           if isinstance(g, dict) and g.get("type") == 4
                           and g.get("type_sub") == 990000005
                           and g.get("gift_id") is not None]
                if not targets:
                    break
                for g in targets:
                    res = await self.receive_gift(g["gift_id"], use_team)
                    if isinstance(res, dict) and res.get("success"):
                        claimed += 1
                        amount += int(g.get("amount") or 0)
                        if isinstance(res.get("energy"), int):
                            energy = res["energy"]
                    else:
                        log.warning("receive gift %s failed: %r", g.get("gift_id"), res)
                lst = await self.get_gift_list(use_team)
        finally:
            self.session.prev_step = prev
        log.info("claim_energy_gifts: claimed=%d amount=%d energy=%s",
                 claimed, amount, energy)
        return {"claimed": claimed, "amount": amount, "energy": energy}
    async def request_user_delete(self) -> dict[str, Any]:
        """アカウント削除リクエスト (APK 解析由来)。処理には猶予期間あり (通常 30 日等)。"""
        return await self.session.call("user.RequestUserDelete")

    async def cancel_user_delete(self) -> dict[str, Any]:
        """アカウント削除キャンセル (猶予期間中にキャンセル可能)。"""
        return await self.session.call("user.CancelUserDelete")

    async def complete_tutorial(self, user_name: str = "プロスピA",
                                 team_id: int = 12) -> dict[str, Any]:
        """チュートリアルを実機シーケンス通り実行して完了させる。

        2026-12-02 の実キャプチャ (初回起動→Vロード到達) 準拠。
        手順: phase確認 → SetIntro/SetUserName → 練習試合ブロック →
        本試合ブロック → プロフィール決定 → (phase 11確認) → SetFinish。
        失敗しても次へ進む (途中状態からでも SetFinish で完了扱いになる)。
        """
        results = {}
        # (command, params, previous-step)
        steps = [
            ("tutorial.GetTutorialPhase",   {},                          "2"),
            ("tutorial.SetIntro",           {"team_id": team_id},        "2"),
            ("tutorial.SetUserName",        {"user_name": user_name},    "2"),
            ("exhibition.GetExhibitionInfo", {},                         "3"),
            ("tutorial.DoPracticeMatch",    {},                          "3"),
            ("tutorial.SetZone",            {"is_success": 1},           ""),
            ("tutorial.SetYama",            {"is_success": 1},           ""),
            ("tutorial.DoPracticeMatch",    {},                          "0"),
            ("tutorial.SetPitching",        {"is_success": 1},           ""),
            ("tutorial.SetGameStart",       {},                          "0"),
            ("tutorial.DoTutorialMatch",    {},                          "0"),
            ("tutorial.SetGameEnd",         {"mg_req_ratio": 350},       "0"),
            ("tutorial.GetTutorialProfile", {},                          "0"),
            ("tutorial.SetProfileTeam",     {"team_id": team_id},        "0"),
            ("tutorial.GetTutorialPhase",   {},                          ""),
            ("user.GetUserInfo",            {"location": 1},             ""),
            ("user.GetUserSystemInfo",      {"device_platform_id": int(APP.platform_id)}, ""),
            ("user.GetClientctlInfo",       {},                          ""),
            ("analyze.SetFraudDetection",   {"codes": ""},               ""),
            ("tutorial.SetFinish",          {},                          ""),
        ]
        for cmd, params, prev in steps:
            self.session.prev_step = prev
            try:
                r = await self.session.call(cmd, dict(params), raise_on_error=False)
                results[cmd] = {"ok": True, "result": r if isinstance(r, dict) else None}
            except PspApiError as e:
                results[cmd] = {"ok": False, "error": f"cd={e.error_cd} {e.msg!r}"}
        self.session.prev_step = ""
        return results

    async def get_user_info(self) -> dict[str, Any]:
        """user.GetUserInfo を叩く (trans_cd 取得用)。"""
        return await self.session.call("user.GetUserInfo", {"location": 0})

    async def register_takeover_password(self, password: str) -> dict[str, Any]:
        """ログイン済セッションで引き継ぎパスワードを登録する (APK + 実機キャプチャで確定)。

        trans.RegistPass 仕様:
          params: password, device_unique_id
          response.result: {is_finished, message}

        register 後、引き継ぎ ID は **自分の login_id (psa-userid, XXX-XXX-XXX)** = `self.login_id`
        別端末での引き継ぎ時に ID として入力する。
        """
        return await self.session.call("trans.RegistPass", {
            "password": password,
            "device_unique_id": self.device_unique_id,
        })

    async def takeover_by_password(self, trans_cd: str, password: str,
                                    *, preview_only: bool = False,
                                    ) -> dict[str, Any]:
        """引き継ぎコード (trans_cd, 8文字) + パスワードでアカウントを引き継ぐ。

        **実機キャプチャで完全確定した仕様 (2 ステップ):**

        Step 1: trans.GetTransitionData  (preview, 引き継ぎ対象確認)
          params: trans_cd, password
          res.result: {user_name, team_id, level, ban, regist_time, last_access}

        Step 2: trans.TransitionData     (本処理, 新端末へ引き継ぎ実行)
          params: trans_cd, password, device_unique_id
          res.result: {unique_cd(=login_id), new_token, remaining, used_uniforms, user_settings}

        preview_only=True なら Step 1 だけで戻る (業者側で情報確認用)。
        False なら Step 2 まで実行して {login_id, token} 返す。
        """
        # Step 1: プレビュー
        try:
            prev = await self.session.call("trans.GetTransitionData", {
                "trans_cd": trans_cd,
                "password": password,
            }, raise_on_error=False)
        except PspApiError as e:
            return {"ok": False, "step": "GetTransitionData",
                    "errors": [f"cd={e.error_cd} msg={e.msg!r}"]}
        if not isinstance(prev, dict) or not prev.get("user_name"):
            return {"ok": False, "step": "GetTransitionData",
                    "errors": [f"invalid preview: {prev!r}"]}
        if prev.get("ban"):
            return {"ok": False, "step": "GetTransitionData",
                    "errors": [f"アカウント BAN 状態 (ban={prev.get('ban')}, ban_cnt={prev.get('ban_cnt')})"]}
        if preview_only:
            return {"ok": True, "step": "preview", "preview": prev}

        # Step 2: 本処理
        try:
            res = await self.session.call("trans.TransitionData", {
                "trans_cd": trans_cd,
                "password": password,
                "device_unique_id": self.device_unique_id,
            }, raise_on_error=False)
        except PspApiError as e:
            return {"ok": False, "step": "TransitionData",
                    "errors": [f"cd={e.error_cd} msg={e.msg!r}"]}
        if not isinstance(res, dict):
            return {"ok": False, "step": "TransitionData",
                    "errors": [f"invalid response: {res!r}"]}
        login_id = res.get("unique_cd")
        new_token = res.get("new_token")
        if not (login_id and new_token):
            return {"ok": False, "step": "TransitionData",
                    "errors": [f"missing unique_cd/new_token: {list(res)}"]}
        return {
            "ok": True, "command": "trans.TransitionData",
            "login_id": login_id, "token": new_token,
            "preview": prev, "raw": res,
        }

    async def set_fraud_detection(self, codes: str = "2103") -> dict[str, Any]:
        """GameGuard 検知コード送信。'2103' は正常起動時の既定値 (キャプチャ準拠)。"""
        return await self.session.call("analyze.SetFraudDetection", {"codes": codes})

    async def is_interrupt(self, *, setting_flag: str, setting_flag2: str,
                           setting_version: int = 21,
                           commentator_setting_bit: int = 1,
                           locked_card_num: int = 0,
                           opengl_version: str = "OpenGL ES 3.2 v1.r54p1-12eac0",
                           satisfied_opengl: int = 1,
                           check_support_abi: int = 3) -> dict[str, Any]:
        """端末情報送信 + 中断確認。ログイン直後にアプリが必ず叩く。"""
        return await self.session.call("user.IsInterrupt", {
            "setting_flag": setting_flag,
            "setting_flag2": setting_flag2,
            "setting_version": setting_version,
            "commentator_setting_bit": commentator_setting_bit,
            "locked_card_num": locked_card_num,
            "OpenGLESVersion": opengl_version,
            "SatisfiedOpenGLES": satisfied_opengl,
            "check_support_abi": check_support_abi,
        })

    async def get_match_menu(self) -> dict[str, Any]:
        return await self.session.call("menu.GetMatchMenu")

    async def get_pennant_v2(self) -> dict[str, Any]:
        return await self.session.call("pennant.GetPennantV2")

    async def abort_pennant(self) -> dict[str, Any]:
        """pennant.AbortPennant: 実機は Vロード入場時に残存マッチ状態を掃除する。"""
        return await self.session.call("pennant.AbortPennant", {})

    async def confirm_pennant_match(self, difficulty: int, team_id: int,
                                    pennant_kind: int) -> dict[str, Any]:
        return await self.session.call("pennant.ConfirmPennantMatch", {
            "difficulty": difficulty,
            "team_id": team_id,
            "pennant_kind": pennant_kind,
        })

    async def get_partner(self, jump_id: int = 2) -> dict[str, Any]:
        return await self.session.call("exhibition.GetPartner", {"jump_id": jump_id})

    async def get_pennant_match(self, pennant_match_id: int, partner_unique_cd: str,
                                *, mode: int = 1, pennant_kind: int = 1,
                                setting_flag: str, setting_flag2: str,
                                commentator_setting_bit: int) -> dict[str, Any]:
        return await self.session.call("pennant.GetPennantMatch", {
            "pennant_kind": pennant_kind,
            "pennant_match_id": pennant_match_id,   # 実機は int 送信 (2026-12-02 キャプチャ)
            "partner_unique_cd": partner_unique_cd,
            "mode": mode,
            "setting_flag": setting_flag,
            "setting_flag2": setting_flag2,
            "commentator_setting_bit": commentator_setting_bit,
        })

    async def do_pennant_match(self, pennant_match_id: int, partner_unique_cd: str,
                               *, mode: int = 1, pennant_kind: int = 1,
                               setting_flag: str, setting_flag2: str,
                               commentator_setting_bit: int) -> dict[str, Any]:
        return await self.session.call("pennant.DoPennantMatch", {
            "pennant_kind": pennant_kind,
            "pennant_match_id": pennant_match_id,   # 実機は int 送信 (2026-12-02 キャプチャ)
            "partner_unique_cd": partner_unique_cd,
            "mode": mode,
            "setting_flag": setting_flag,
            "setting_flag2": setting_flag2,
            "commentator_setting_bit": commentator_setting_bit,
        })

    async def get_exp(self) -> dict[str, Any]:
        return await self.session.call("user.GetExp")

    async def finish_pennant_match(self, *, pennant_match_id: int, result: int,
                                   my_score: int, opp_score: int,
                                   aplog: dict[str, Any],
                                   mode: int = 1, pennant_kind: int = 1,
                                   mvp: list[str] | None = None,
                                   profile_p: list[int] | None = None,
                                   profile_b: list[int] | None = None,
                                   results: list[int] | None = None,
                                   mg_req_ratio: int = 0,
                                   stats: dict[str, Any] | None = None,
                                   client: dict[str, Any] | None = None,
                                   changed_game_settings: int = 0,
                                   setting_change_count: str = "0",
                                   setting_flag: str = "1074514515465666784",
                                   setting_flag2: str = "3283845123",
                                   commentator_setting_bit: int = 0,
                                   ) -> dict[str, Any]:
        """pennant.FinishPennantMatch 送信。キャプチャで観測された 30 以上のフィールドを全部埋める。"""
        pp = profile_p or [0, 0, 0, 0, 0]
        pb = profile_b or [0, 0, 0, 0, 0]
        rs = results or [0, 0, 0, 0, 0]
        pp = (pp + [0]*5)[:5]
        pb = (pb + [0]*5)[:5]
        rs = (rs + [0]*5)[:5]
        params = {
            "aplog": aplog,
            "mode": mode,
            "pennant_kind": pennant_kind,
            "setting_change_count": str(setting_change_count),
            "pennant_match_id": pennant_match_id,
            "result": result,
            "my_score": my_score,
            "opp_score": opp_score,
            "mvp": mvp or [],
            "profile_p1": pp[0], "profile_p2": pp[1], "profile_p3": pp[2],
            "profile_p4": pp[3], "profile_p5": pp[4],
            "profile_b1": pb[0], "profile_b2": pb[1], "profile_b3": pb[2],
            "profile_b4": pb[3], "profile_b5": pb[4],
            "result1": rs[0], "result2": rs[1], "result3": rs[2],
            "result4": rs[3], "result5": rs[4],
            "mg_req_ratio": mg_req_ratio,
            "stats": stats or _default_stats(),
            "client": client or {"a8": 0, "a_inning": 0, "g_type": 0, "mt": 1, "sp": 1},
            "changed_game_settings": changed_game_settings,
            "setting_flag": setting_flag,
            "setting_flag2": setting_flag2,
            "commentator_setting_bit": commentator_setting_bit,
        }
        return await self.session.call("pennant.FinishPennantMatch", params)

    async def monthly_progress_notice(self) -> dict[str, Any]:
        return await self.session.call("pass.monthly.GetProgressNotice")


def _default_stats() -> dict[str, Any]:
    """FinishPennantMatch.params.stats の既定値 (auto_match=1 の時、全ゼロでサーバ受理)。"""
    return {
        "2hr": 0, "3hr": 0, "a_wild": 0, "app": 0, "b_so": 0, "bb": 0,
        "double": 0, "dp": 0, "fdb": 0, "gro": 0, "gs": 0, "hit": 0, "hr": 0,
        "ia": [{"b": 0, "t": 0} for _ in range(18)],
        "p_hit": 0, "p_hr": 0, "p_outs": 0, "pa": 0, "ph_hit": 0,
        "pitch_out": 0, "ra": 0, "raa": 0, "rbi": 0, "sb": 0,
        "sh_and_sf": 0, "so": 0, "sub": 0, "triple": 0, "wild": 0,
    }
