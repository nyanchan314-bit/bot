"""
PayPay連携（paypaython ラッパー）— 有料代行の運営アカウント用

- ログインは「パスワード認証 → OTLリンク認証」の2段階（paypaython）
- パスワードは保存しない。access_token / refresh_token のみを保存する
  （access_token は約90日有効、期限切れ時は refresh_token で自動更新する）
- 請求は P2Pコード（https://qr.paypay.ne.jp/<code>）を発行する方式
- 支払い確認は、運営アカウントの直近の取引履歴で取引番号を照合する
  （受取・完了・金額一致。PuniFarm の有料版と同じ判定）
- paypaython は同期ライブラリのため asyncio.to_thread で実行する
"""
import asyncio
import json
import os
import re
import unicodedata

from paypaython import PayPay, PayPayError, PayPayLoginError, PayPayNetWorkError

PAYPAY_DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "paypay_data.json")
OPERATOR_KEY = "operator"
HISTORY_LIMIT = 20  # 照合で見る取引履歴（直近の件数）

_DONE_STATUS = {"COMPLETED", "RECEIVED", "SUCCESS"}
_INCOMING = {"CASHBACK", "P2P_CODE_RECEPTION", "INTEREST", "P2PRECEIVE",
             "RECEIVE", "CAMPAIGN_REWARD", "POINT_CONVERSION", "GIFT"}
_OUTGOING = {"P2PSEND", "PAYMENT", "TOPUP", "WITHDRAW", "BANK_TRANSFER",
             "DONATION", "PURCHASE", "SEND", "TOPUP_BANK"}


class PayPayOpError(Exception):
    """そのまま表示できる文面を持つエラー"""


def load_paypay_data():
    if os.path.exists(PAYPAY_DATA_FILE):
        try:
            with open(PAYPAY_DATA_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError:
            return {}
    return {}


def save_paypay_data(data):
    with open(PAYPAY_DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)


def error_message(exc: Exception) -> str:
    if isinstance(exc, PayPayNetWorkError):
        return "PayPayに接続できませんでした（日本国外からの接続はできません）。"
    if isinstance(exc, (PayPayLoginError, PayPayError)):
        resp = exc.args[0] if exc.args else None
        stage = getattr(exc, "stage", None)
        if isinstance(resp, dict):
            err = resp.get("error") or {}
            disp = err.get("displayErrorResponse") or {}
            desc = disp.get("description") or disp.get("title")
            if desc:
                return f"{desc}（段階: {stage}）" if stage and stage != "login" else str(desc)
            code = (resp.get("header") or {}).get("resultCode")
            if code:
                return f"PayPayエラー（{code}）"
        elif resp:
            return str(resp)
        return "PayPayの処理に失敗しました。"
    return str(exc)


def get_record():
    return load_paypay_data().get(OPERATOR_KEY)


def is_ready() -> bool:
    rec = get_record()
    return bool(rec and rec.get("access_token"))


def clear_record():
    data = load_paypay_data()
    data.pop(OPERATOR_KEY, None)
    save_paypay_data(data)


def build_client(record: dict) -> PayPay:
    client = PayPay(
        access_token=record.get("access_token"),
        device_uuid=record.get("device_uuid"),
        client_uuid=record.get("client_uuid"),
    )
    client.refresh_token = record.get("refresh_token")
    return client


def _save_tokens(client: PayPay):
    data = load_paypay_data()
    record = data.get(OPERATOR_KEY)
    if not record:
        return
    if record.get("access_token") != client.access_token or record.get("refresh_token") != client.refresh_token:
        record["access_token"] = client.access_token
        record["refresh_token"] = client.refresh_token
        data[OPERATOR_KEY] = record
        save_paypay_data(data)


async def _refresh(record: dict, client: PayPay) -> PayPay:
    refresh_token = record.get("refresh_token")
    if not refresh_token:
        raise PayPayOpError("運営のPayPayログインが切れています。有料設定から再ログインしてください。")
    try:
        await asyncio.to_thread(client.token_refresh, refresh_token)
    except Exception:
        raise PayPayOpError("運営のPayPayログインが切れています。有料設定から再ログインしてください。")
    _save_tokens(client)
    return client


async def _with_client(fn):
    """保存済みトークンでクライアントを作り、fn(client) を実行する（自動リフレッシュ1回）"""
    record = get_record()
    if not record or not record.get("access_token"):
        raise PayPayOpError("運営のPayPayアカウントが設定されていません。有料設定からログインしてください。")
    client = build_client(record)
    try:
        result = await asyncio.to_thread(fn, client)
        _save_tokens(client)
        return result
    except PayPayLoginError:
        client = await _refresh(record, client)
        try:
            result = await asyncio.to_thread(fn, client)
            _save_tokens(client)
            return result
        except PayPayLoginError:
            raise PayPayOpError("運営のPayPayログインが切れています。有料設定から再ログインしてください。")
    except (PayPayError, PayPayNetWorkError) as e:
        raise PayPayOpError(error_message(e))


# ---------------------------------------------------------------------------
# ログイン（運営用・2段階）
# ---------------------------------------------------------------------------
async def start_login(phone: str, password: str) -> PayPay:
    """第1段階: パスワード認証を行い、OTL認証を開始する。戻り値は第2段階まで保持すること"""
    # WAF解決に必須のライブラリが無いと、ログイン途中で誤った文面のエラーになるため事前に確認する
    import importlib.util
    missing = [m for m in ("cryptography", "curl_cffi") if importlib.util.find_spec(m) is None]
    if missing:
        raise PayPayOpError(
            f"PayPayログインに必要なライブラリが不足しています: {', '.join(missing)}。"
            "run_all.py 経由で起動するか、pip install cryptography curl-cffi を実行してください。")
    return await asyncio.to_thread(PayPay, phone, password)


async def complete_login(client: PayPay) -> dict:
    """第2段階: OTLリンクで認証を完了し、トークンを保存する"""
    return {
        "access_token": client.access_token,
        "refresh_token": client.refresh_token,
        "device_uuid": client.device_uuid,
        "client_uuid": client.client_uuid,
    }


def save_record(record: dict):
    data = load_paypay_data()
    data[OPERATOR_KEY] = record
    save_paypay_data(data)


async def login_with_otl(client: PayPay, otl_url: str) -> dict:
    await asyncio.to_thread(client.login, otl_url)
    record = await complete_login(client)
    save_record(record)
    return record


async def get_profile():
    return await _with_client(lambda c: c.get_profile())


async def get_balance():
    return await _with_client(lambda c: c.get_balance())


# ---------------------------------------------------------------------------
# 請求リンク（P2Pコード）
# ---------------------------------------------------------------------------
_QR_HOSTS = (
    "https://qr.paypay.ne.jp/", "http://qr.paypay.ne.jp/",
    "https://pay.paypay.ne.jp/", "http://pay.paypay.ne.jp/",
    "https://www.paypay.ne.jp/", "http://www.paypay.ne.jp/",
    "qr.paypay.ne.jp/", "pay.paypay.ne.jp/", "www.paypay.ne.jp/",
)


def normalize_billing_link(value) -> str:
    """p2pCode や混在URLを https://qr.paypay.ne.jp/<code> に正規化する"""
    if not value:
        return ""
    value = str(value).strip()
    changed = True
    while changed:
        changed = False
        for host in _QR_HOSTS:
            if value.lower().startswith(host.lower()):
                value = value[len(host):]
                changed = True
                break
    if value.startswith("http://") or value.startswith("https://"):
        return value
    return f"https://qr.paypay.ne.jp/{value}"


async def create_billing_link(amount: int) -> str:
    """金額入りの請求リンク（P2Pコード）を発行する"""
    def _make(client):
        res = client.create_p2pcode(int(amount))
        raw = getattr(res, "raw", {}) or {}
        payload = raw.get("payload", {}) or {}
        code = payload.get("link") or payload.get("url") or payload.get("p2pLink") \
            or getattr(res, "p2pcode", "") or payload.get("p2pCode") or ""
        return normalize_billing_link(code)
    link = await _with_client(_make)
    if not link:
        raise PayPayOpError("請求リンクを作成できませんでした。少し待ってからもう一度お試しください。")
    return link


# ---------------------------------------------------------------------------
# 取引番号の照合
# ---------------------------------------------------------------------------
def normalize_order_id(raw) -> str:
    """全角・空白混じりで貼られても照合できるように整える"""
    s = unicodedata.normalize("NFKC", str(raw or ""))
    return re.sub(r"\s+", "", s)


def canonical_order_id(detail, fallback="") -> str:
    """照合できた明細を一意に指すID（同じ入金を別IDで使い回せないように1つに揃える）"""
    d = detail or {}
    for key in ("orderId", "transactionId", "subOrderId"):
        v = str(d.get(key) or "").strip()
        if v:
            return v
    return str(fallback or "").strip()


def _is_incoming(order_type) -> bool:
    if not order_type:
        return False
    ot = str(order_type).upper()
    if ot in _INCOMING:
        return True
    if ot in _OUTGOING:
        return False
    return any(k in ot for k in ("RECEIVE", "CASHBACK", "INTEREST", "REWARD", "GIFT"))


def _history_items(history) -> list:
    if not isinstance(history, dict):
        return []
    payload = history.get("payload")
    if not isinstance(payload, dict):
        payload = history
    for key in ("paymentInfoList", "paymentHistoryList", "histories", "items"):
        items = payload.get(key)
        if isinstance(items, list):
            return items
    return []


def verify_in_history(history, expected_amount: int, order_id: str):
    """履歴データから取引番号を探して照合する（純粋関数・テスト可能）→ (ok, msg, detail|None)"""
    items = _history_items(history)
    for item in items[:HISTORY_LIMIT]:
        if not isinstance(item, dict):
            continue
        ids = {str(item.get(k) or "") for k in ("orderId", "subOrderId", "transactionId")}
        if order_id not in ids:
            continue
        try:
            got = abs(int(item.get("totalAmount") or item.get("amount") or 0))
        except (TypeError, ValueError):
            got = 0
        status = str(item.get("orderStatus") or "").upper()
        if not _is_incoming(item.get("orderType")):
            return False, "この取引番号は支払い（出金）の取引です。受け取りの取引番号を入力してください。", item
        if status and status not in _DONE_STATUS:
            return False, (f"取引は見つかりましたが、まだ完了していません（{status}）。"
                           "少し待ってから同じ取引番号でもう一度お試しください。"), item
        if got != int(expected_amount):
            return False, f"金額が一致しません。必要額: {int(expected_amount):,}円 / この取引: {got:,}円", item
        return True, f"支払い確認OK: {got:,}円", item
    return False, (f"取引番号が直近{HISTORY_LIMIT}件の取引履歴に見つかりませんでした。\n"
                   "番号が正しいか確認してください。支払った直後は反映まで少しかかることがあります"
                   "（数十秒後にもう一度お試しください）。"), None


async def verify_payment(expected_amount: int, order_id: str):
    """取引番号を運営アカウントの直近の取引履歴で照合する → (ok, msg, detail|None)"""
    order_id = normalize_order_id(order_id)
    if not order_id:
        return False, "取引番号を入力してください。", None
    history = await _with_client(lambda c: c.get_history(HISTORY_LIMIT))
    return verify_in_history(history, expected_amount, order_id)
