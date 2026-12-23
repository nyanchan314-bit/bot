"""プロスピA 新規アカウント発行の探査 + 自動登録ロジック。

キャプチャ (`capture_psp.jsonl`) には既存アカウントの login.Authorize 以降しか
写っていない。新規アカウントは初回起動時に以下のような流れで払い出される (推定):

    GetSystemInfo                    # 固定
    [何らかの新規発行コマンド]        # ← 不明、探査対象
    login.Authorize                  # ここで初出 login_id + token が渡る

探査戦略:
1. 事前に候補コマンド名を複数用意 (`CANDIDATE_CREATE_COMMANDS`)
2. 新規デバイス識別子でそれぞれを順に叩き、statusCode 200 で `login_id` と
   `token` が返ってきたものが本物
3. 成功したものは Account として保存
"""
from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any

import aiohttp

import json

from config import APP
from psp_client import AccountSession, PspApiError
from device_profiles import pick as pick_profile, DeviceProfile

def _mk_http(account_key: str):
    """プロキシ対応の ClientSession と、リクエスト用プロキシ文字列を返す。"""
    import proxy_pool
    proxy = proxy_pool.acquire(account_key)
    connector = proxy_pool.connector_for(proxy)
    http = aiohttp.ClientSession(connector=connector)
    return http, (proxy_pool.request_proxy(proxy) or ""), proxy


log = logging.getLogger(__name__)

# 新規アカウント発行 API の候補 (リバースエンジニアリング未確認, 推定)
# KONAMI 系ゲームの命名傾向と プロスピA の既知 command 名から類推
CANDIDATE_CREATE_COMMANDS: list[tuple[str, dict[str, Any]]] = [
    # libAll.so の strings から特定した命名規則候補
    ("scenario.GetStartInfo", {"device_unique_id": None, "client_type": 2}),
    ("GetStartInfo", {"device_unique_id": None, "client_type": 2}),
    ("start.GetStartInfo", {"device_unique_id": None, "client_type": 2}),
    ("account.GetStartInfo", {"device_unique_id": None, "client_type": 2}),
    # 一般的な命名パターン
    ("login.CreateAccount", {"device_unique_id": None, "client_type": 2}),
    ("account.CreateAccount", {"device_unique_id": None}),
    ("account.CreateNewUser", {"device_unique_id": None, "client_type": 2}),
    ("account.Register", {"device_unique_id": None}),
    ("login.NewAccount", {"device_unique_id": None}),
    ("login.Issue", {"device_unique_id": None}),
    ("user.CreateUser", {"device_unique_id": None}),
    ("tutorial.CreateAccount", {"device_unique_id": None}),
    ("start.Start", {"device_unique_id": None}),
]


def new_device_unique_id() -> str:
    """A02- + 32hex の新規デバイス ID を作る。"""
    return "A02-" + secrets.token_hex(16)


@dataclass
class CreateProbeResult:
    command: str
    status_code: int
    ok: bool
    login_id: str | None = None
    token: str | None = None
    raw: dict[str, Any] | None = None
    error: str | None = None


async def create_full_account(user_agent: str | None = None,
                               device_name: str | None = None,
                               user_name: str = "プロスピA",
                               team_id: int = 12,
                               d9_val: str = "error:empty uc.") -> dict[str, Any]:
    """アカウント完全生成: Signup → チュートリアル全スキップ → 引き継ぎPW設定 → trans_cd 取得。

    返却: {
      ok: bool,
      login_id, token, device_unique_id, user_agent, device_name,
      trans_cd, trans_password  (引き継ぎ情報),
      user_name, team_id,
      errors: list[str]  (失敗時)
    }
    """
    import secrets as _secrets
    device_id = new_device_unique_id()
    prof = None
    if user_agent is None:
        prof = pick_profile()
        user_agent = prof.user_agent()
        if device_name is None:
            device_name = prof.model

    errors: list[str] = []
    # 1. Signup
    signup = await login_signup(d9_val=d9_val, device_unique_id=device_id,
                                 user_agent=user_agent, device_name=device_name)
    if not signup.ok:
        return {"ok": False, "errors": [f"Signup: {signup.error}"]}
    login_id = signup.login_id
    token = signup.token

    # 2. Authorize でセッション確立
    http, _px, _raw_proxy = _mk_http(device_id)
    async with http:
        sess = AccountSession(
            login_id=login_id, token=token, device_unique_id=device_id,
            d9_val=d9_val, http=http, user_agent=user_agent, proxy=_px,
        )
        try:
            r = await sess.call("login.Authorize", {
                "login_id": login_id, "token": token, "device_unique_id": device_id,
            })
        except PspApiError as e:
            return {"ok": False, "errors": [f"Authorize: {e}"],
                    "login_id": login_id, "token": token}
        sess.session_key = r.get("session_key", "null")

        # 3. チュートリアル (2026-12-02 実キャプチャのシーケンス準拠)
        #    (command, params, previous-step)
        tut_steps = [
            ("tutorial.GetTutorialPhase",   {},                       "2"),
            ("tutorial.SetIntro",           {"team_id": team_id},     "2"),
            ("tutorial.SetUserName",        {"user_name": user_name}, "2"),
            ("exhibition.GetExhibitionInfo", {},                      "3"),
            ("tutorial.DoPracticeMatch",    {},                       "3"),
            ("tutorial.SetZone",            {"is_success": 1},        ""),
            ("tutorial.SetYama",            {"is_success": 1},        ""),
            ("tutorial.DoPracticeMatch",    {},                       "0"),
            ("tutorial.SetPitching",        {"is_success": 1},        ""),
            ("tutorial.SetGameStart",       {},                       "0"),
            ("tutorial.DoTutorialMatch",    {},                       "0"),
            ("tutorial.SetGameEnd",         {"mg_req_ratio": 350},    "0"),
            ("tutorial.GetTutorialProfile", {},                       "0"),
            ("tutorial.SetProfileTeam",     {"team_id": team_id},     "0"),
            ("tutorial.GetTutorialPhase",   {},                       ""),
            ("user.GetUserInfo",            {"location": 1},          ""),
            ("user.GetUserSystemInfo",      {"device_platform_id": 2}, ""),
            ("user.GetClientctlInfo",       {},                       ""),
            ("analyze.SetFraudDetection",   {"codes": ""},            ""),
            ("tutorial.SetFinish",          {},                       ""),
        ]
        for cmd, p, prev in tut_steps:
            sess.prev_step = prev
            try:
                await sess.call(cmd, dict(p), raise_on_error=False)
            except PspApiError as e:
                errors.append(f"{cmd}: cd={e.error_cd} {e.msg!r}")
        sess.prev_step = ""

        # 4. 引き継ぎパスワード設定
        trans_password = _secrets.token_urlsafe(12).replace("-", "a").replace("_", "b")[:16]
        try:
            regist_raw = await sess.call("trans.RegistPass", {
                "password": trans_password,
                "device_unique_id": device_id,
            }, raise_on_error=False)
        except PspApiError as e:
            errors.append(f"trans.RegistPass: {e}")
            return {"ok": False, "errors": errors,
                    "login_id": login_id, "token": token,
                    "device_unique_id": device_id, "user_agent": user_agent,
                    "device_name": device_name}


        # RegistPass の応答を必ず検証する (失敗を成功と誤認しない)
        if isinstance(regist_raw, dict) and regist_raw.get("statusCode") not in (None, 200):
            errors.append(
                f"trans.RegistPass failed: statusCode={regist_raw.get('statusCode')} "
                f"errorMessage={regist_raw.get('errorMessage')!r} raw={regist_raw!r}")
        elif isinstance(regist_raw, dict) and regist_raw.get("is_finished") is False:
            errors.append(f"trans.RegistPass not finished: {regist_raw!r}")
        # 5. user.GetUserInfo で trans_cd 取得
        trans_cd = None
        is_set_pw = None
        try:
            info = await sess.call("user.GetUserInfo", {"location": 1},
                                    raise_on_error=False)
            if isinstance(info, dict):
                trans_cd = info.get("trans_cd")
                is_set_pw = info.get("is_set_trans_password")
        except PspApiError as e:
            errors.append(f"user.GetUserInfo: {e}")

    if is_set_pw is not True:
        errors.append(
            f"trans password NOT registered on server "
            f"(is_set_trans_password={is_set_pw}, RegistPass raw={regist_raw!r})")
    return {
        "ok": bool(trans_cd) and is_set_pw is True,
        "login_id": login_id,
        "token": token,
        "device_unique_id": device_id,
        "user_agent": user_agent,
        "device_name": device_name,
        "trans_cd": trans_cd,
        "trans_password": trans_password,
        "user_name": user_name,
        "team_id": team_id,
        "errors": errors,
    }


async def login_signup(d9_val: str = "error:empty uc.",
                       device_unique_id: str | None = None,
                       device_platform_id: int = 2,
                       user_agent: str | None = None,
                       device_name: str | None = None) -> CreateProbeResult:
    """**本物の新規発行 API**。キャプチャ 08:23:07 で判明。

    login.Signup コマンドを叩くと、サーバーが新規 login_id + token を払い出す。
    同じ device_unique_id でも試行ごとに新規発行される (回数制限あるかも)。

    実機キャプチャ由来の正確な仕様:
    - headers: device_unique_id, previous-step: 2, d9-session-key: null,
               d9-val: "error:empty uc." (GameGuard 未初期化時)
    - body params: device_platform_id, device_unique_id
    - response.result: {login_id, token}
    """
    device_unique_id = device_unique_id or new_device_unique_id()
    if user_agent is None:
        prof = pick_profile()
        user_agent = prof.user_agent()
        if device_name is None:
            device_name = prof.model
    http, _px, _raw_proxy = _mk_http(device_unique_id)
    async with http:
        # GetSystemInfo を先に 1 発 (実機のシーケンス準拠)
        sess = AccountSession(
            login_id="", token="", device_unique_id=device_unique_id,
            d9_val=d9_val, http=http, user_agent=user_agent, proxy=_px,
        )
        try:
            await sess.call("GetSystemInfo", {"client_type": 2})
        except PspApiError:
            pass

        # Signup 本体 — 特殊ヘッダ previous-step を付ける
        # psp_client のラッパだと通常ヘッダしか付けられないので直接 HTTP 叩く
        import json as _json
        body = _json.dumps({
            "command_name": "login.Signup",
            "params": {
                "device_platform_id": device_platform_id,
                "device_unique_id": device_unique_id,
                "app_api_count": sess.api_count,
                "app_api_error_cd": 0,
            }
        }, ensure_ascii=False).encode("utf-8")
        sess.api_count += 1
        headers = sess._headers("login.Signup")
        headers["previous-step"] = "2"
        try:
            async with http.post(APP.endpoint, headers=headers, data=body, proxy=_raw_proxy if _px else None,
                                 timeout=aiohttp.ClientTimeout(total=30)) as r:
                raw = await r.read()
                text = raw.decode("utf-8", errors="replace")
                status = r.status
        except aiohttp.ClientError as e:
            return CreateProbeResult(command="login.Signup", status_code=0,
                                      ok=False, error=f"network: {e}")
        try:
            data = _json.loads(text) if text else {}
        except _json.JSONDecodeError:
            return CreateProbeResult(command="login.Signup", status_code=status,
                                      ok=False, error=f"non-json: {text[:200]}")
        result = data.get("result") or {}
        login_id = result.get("login_id")
        token = result.get("token")
        if login_id and token:
            return CreateProbeResult(
                command="login.Signup", status_code=200, ok=True,
                login_id=login_id, token=token,
                raw={"login_id": login_id, "token": token,
                     "user_agent": user_agent, "device_name": device_name},
            )
        err_msg = data.get("errorMessage") or data.get("systemMessage") or f"no login_id/token in result ({list(result)})"
        return CreateProbeResult(
            command="login.Signup", status_code=data.get("statusCode", status),
            ok=False, error=err_msg,
        )


async def try_login_authorize_newdevice(d9_val: str = "a5ee7d",
                                         device_unique_id: str | None = None,
                                         token_variants: list[str] | None = None
                                        ) -> list[CreateProbeResult]:
    """新規 device_unique_id + 各種 token 変種で login.Authorize を叩き、
    新規発行してくれるパターンを探す。"""
    device_unique_id = device_unique_id or new_device_unique_id()
    if token_variants is None:
        token_variants = [
            "",
            "0" * 64,
            "init",
            "new",
            secrets.token_urlsafe(48),
        ]
    out: list[CreateProbeResult] = []
    http, _px, _raw_proxy = _mk_http(device_unique_id)
    async with http:
        for tok in token_variants:
            sess = AccountSession(
                login_id="",
                token=tok,
                device_unique_id=device_unique_id,
                d9_val=d9_val,
                http=http,
                proxy=_px,
            )
            try:
                await sess.call("GetSystemInfo", {"client_type": 2})
            except PspApiError:
                pass
            try:
                res = await sess.call("login.Authorize", {
                    "login_id": "",
                    "token": tok,
                    "device_unique_id": device_unique_id,
                }, raise_on_error=False)
                raw = res if isinstance(res, dict) else {}
                sk = raw.get("session_key")
                # サーバーから新規 login_id が付与された session_key は "XXX-YYY-ZZZ..." 形式
                ok = bool(sk) and "-" in str(sk)
                login_id = None
                if ok:
                    # session_key は "{login_id}{noise}" の形で返る
                    parts = str(sk).split()
                    for cand in [sk, parts[0]]:
                        import re
                        m = re.match(r"^(\d{3}-\d{3}-\d{3})", cand)
                        if m:
                            login_id = m.group(1)
                            break
                out.append(CreateProbeResult(
                    command=f"login.Authorize(token={tok[:8]!r})",
                    status_code=200 if ok else 0,
                    ok=ok,
                    login_id=login_id,
                    token=tok if ok else None,
                    raw=raw if ok else None,
                ))
                if ok:
                    break
            except PspApiError as e:
                out.append(CreateProbeResult(
                    command=f"login.Authorize(token={tok[:8]!r})",
                    status_code=e.status_code,
                    ok=False,
                    error=f"cd={e.error_cd} msg={e.msg!r}",
                ))
    return out


async def probe_create_commands(d9_val: str = "a5ee7d",
                                device_unique_id: str | None = None) -> list[CreateProbeResult]:
    """候補 command_name を順に叩いて、新規発行っぽいレスポンスを探す。

    注意:
    - 失敗応答でも KONAMI サーバー側にログが残る
    - 本気で量産目的ではなく、API 仕様特定のための **試行** 用
    """
    device_unique_id = device_unique_id or new_device_unique_id()
    out: list[CreateProbeResult] = []

    http, _px, _raw_proxy = _mk_http(device_unique_id)
    async with http:
        sess = AccountSession(
            login_id="",
            token="",
            device_unique_id=device_unique_id,
            d9_val=d9_val,
            http=http,
            proxy=_px,
        )

        # まず GetSystemInfo を叩いて正常系を確認
        try:
            await sess.call("GetSystemInfo", {"client_type": 2})
        except PspApiError as e:
            log.warning("probe: GetSystemInfo failed %s", e)

        for cmd, params_template in CANDIDATE_CREATE_COMMANDS:
            params = dict(params_template)
            if "device_unique_id" in params and params["device_unique_id"] is None:
                params["device_unique_id"] = device_unique_id
            try:
                res = await sess.call(cmd, params, raise_on_error=False)
                # raise_on_error=False でも result が入っていれば成功系の可能性
                raw = res if isinstance(res, dict) else {}
                login_id = raw.get("login_id") or raw.get("user_id") or raw.get("psa_userid")
                token = raw.get("token") or raw.get("auth_token") or raw.get("session_key")
                ok = bool(login_id and token)
                out.append(CreateProbeResult(
                    command=cmd,
                    status_code=200 if ok else 0,
                    ok=ok,
                    login_id=login_id,
                    token=token,
                    raw=raw if ok else None,
                ))
                if ok:
                    log.info("probe HIT: %s -> login_id=%s", cmd, login_id)
                    break
            except PspApiError as e:
                out.append(CreateProbeResult(
                    command=cmd,
                    status_code=e.status_code,
                    ok=False,
                    error=f"cd={e.error_cd} msg={e.msg!r}",
                ))
            except Exception as e:
                out.append(CreateProbeResult(
                    command=cmd,
                    status_code=0,
                    ok=False,
                    error=repr(e),
                ))
    return out
