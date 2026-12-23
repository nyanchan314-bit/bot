"""プロスピA Vロード 自動代行 Discord Bot — 販売用最小構成"""
from __future__ import annotations

import asyncio
import io
import logging
import logging.handlers
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from config import DATA_DIR, LOG_FILE, RUNNER, env, load_env
from storage import Account, AccountStore
from vroad_runner import VroadRunner, VroadStatus

load_env()

TOKEN = env("DISCORD_TOKEN")
DISCORD_GUILD_ID = int(env("DISCORD_GUILD_ID", "0") or "0")
LOG_LEVEL = env("LOG_LEVEL", "INFO")

logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
    handlers=[
        logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=5_000_000,
                                             backupCount=5, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("vroad_bot")

intents = discord.Intents.default()
intents.message_content = False


class VroadBot(commands.Bot):
    def __init__(self) -> None:
        super().__init__(command_prefix="!", intents=intents)
        self.store = AccountStore()
        self.statuses: dict[int, dict[str, VroadStatus]] = {}
        self.signup_sem = asyncio.Semaphore(max(1, RUNNER.max_concurrent_signup))
        self.takeover_sem = asyncio.Semaphore(max(1, RUNNER.max_concurrent_takeover))
        self.paypay_pending_login: dict[int, Any] = {}
        self.pending_orders: dict[int, dict[str, Any]] = {}

    def get_status(self, uid: int, login_id: str) -> VroadStatus | None:
        return self.statuses.get(uid, {}).get(login_id)

    def set_status(self, uid: int, login_id: str, st: VroadStatus) -> None:
        self.statuses.setdefault(uid, {})[login_id] = st

    def running_statuses(self, uid: int) -> dict[str, VroadStatus]:
        return {lid: s for lid, s in self.statuses.get(uid, {}).items() if s.running}

    def total_running_count(self) -> int:
        return sum(len(self.running_statuses(uid)) for uid in self.statuses)

    async def setup_hook(self) -> None:
        self.add_view(SalesPanel())
        self.add_view(PayConfirmView())
        if DISCORD_GUILD_ID:
            guild = discord.Object(id=DISCORD_GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            self.tree.clear_commands(guild=None)
            await self.tree.sync()
        else:
            await self.tree.sync()
        log.info("slash commands synced")


bot = VroadBot()


def _truncate_field(text: str, limit: int = 1000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rsplit("\n", 1)[0] + "\n…(省略)"


def _safe_add_field(embed: discord.Embed, name: str, lines: list[str],
                    limit: int = 1000, inline: bool = False) -> None:
    body = "\n".join(lines)
    if len(body) > limit:
        body = body[:limit].rsplit("\n", 1)[0] + "\n…(省略)"
    if body:
        embed.add_field(name=name, value="```\n" + body + "\n```", inline=inline)


async def _send_or_dm(interaction: discord.Interaction, content: str,
                       ephemeral: bool = True) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(content, ephemeral=ephemeral)
        else:
            await interaction.response.send_message(content, ephemeral=ephemeral)
    except discord.HTTPException as e:
        log.warning("send fail: %s", e)


def _is_admin(interaction: discord.Interaction) -> bool:
    if interaction.guild is None:
        return False
    perms = getattr(interaction.user, "guild_permissions", None)
    if perms is None:
        return False
    return perms.administrator


PRICES: dict[str, int] = {"rank": 250, "laps10": 550}
_PRICES_FILE = DATA_DIR / "prices.json"


def _load_prices() -> None:
    try:
        import json as _json
        d = _json.loads(_PRICES_FILE.read_text(encoding="utf-8"))
        for k in PRICES:
            if k in d and int(d[k]) >= 0:
                PRICES[k] = int(d[k])
    except Exception:
        pass


def _save_prices() -> None:
    import json as _json
    _PRICES_FILE.write_text(
        _json.dumps(PRICES, ensure_ascii=False, indent=2), encoding="utf-8")


_load_prices()

FREE_ROLE: dict[str, int] = {"role_id": 0}
_FREE_ROLE_FILE = DATA_DIR / "free_role.json"


def _load_free_role() -> None:
    try:
        import json as _json
        d = _json.loads(_FREE_ROLE_FILE.read_text(encoding="utf-8"))
        FREE_ROLE["role_id"] = int(d.get("role_id", 0) or 0)
    except Exception:
        pass


def _save_free_role() -> None:
    import json as _json
    _FREE_ROLE_FILE.write_text(
        _json.dumps(FREE_ROLE, ensure_ascii=False, indent=2), encoding="utf-8")


_load_free_role()


def _is_free_user(user) -> bool:
    rid = FREE_ROLE["role_id"]
    if not rid:
        return False
    roles = getattr(user, "roles", None)
    if not roles:
        return False
    return any(int(r.id) == int(rid) for r in roles)


def _price_for_laps(laps: int) -> int:
    return ((laps + 9) // 10) * PRICES["laps10"]


TEAM_NAMES = {
    1: "読売ジャイアンツ", 2: "阪神タイガース", 3: "中日ドラゴンズ",
    4: "横浜DeNAベイスターズ", 5: "広島東洋カープ", 6: "東京ヤクルトスワローズ",
    7: "北海道日本ハムファイターズ", 8: "東北楽天ゴールデンイーグルス",
    9: "埼玉西武ライオンズ", 10: "千葉ロッテマリーンズ",
    11: "オリックス・バファローズ", 12: "福岡ソフトバンクホークス",
}


def _build_lap_takeover_modal(default_laps: int, use_energy: bool,
                               product_label: str) -> type:
    class LapTakeover(discord.ui.Modal, title=f"引き継ぎ入力 ({product_label})"):
        inheritance_id = discord.ui.TextInput(
            label="引き継ぎコード (trans_cd, 8 文字)",
            placeholder="例: 4ghszm7k",
            required=True, min_length=4, max_length=16,
        )
        password = discord.ui.TextInput(
            label="引き継ぎパスワード",
            placeholder="データ引き継ぎ設定で設定したパスワード",
            required=True, min_length=4, max_length=64,
        )
        laps = discord.ui.TextInput(
            label="周回数 (10単位)", placeholder=str(default_laps),
            required=True, min_length=1, max_length=5, default=str(default_laps),
        )

        async def on_submit(self, interaction: discord.Interaction) -> None:
            try:
                n = int(self.laps.value)
            except Exception:
                await interaction.response.send_message("周回数が不正", ephemeral=True)
                return
            await _run_takeover(interaction, self.inheritance_id.value.strip(),
                                self.password.value.strip(), n, use_energy,
                                product_label)
    return LapTakeover


try:
    import paypay_client as pp
except Exception:
    pp = None  # type: ignore

_USED_ORDERS_FILE = DATA_DIR / "used_orders.json"


def _paypay_ready() -> bool:
    try:
        return bool(pp and pp.is_ready())
    except Exception:
        return False


def _load_used_orders() -> set:
    try:
        import json as _json
        return set(_json.loads(_USED_ORDERS_FILE.read_text(encoding="utf-8")))
    except Exception:
        return set()


def _mark_order_used(canonical_id: str) -> None:
    import json as _json
    used = _load_used_orders()
    used.add(canonical_id)
    _USED_ORDERS_FILE.write_text(
        _json.dumps(sorted(used), ensure_ascii=False, indent=2), encoding="utf-8")


class PayOrderModal(discord.ui.Modal, title="支払い確認 (取引番号の入力)"):
    order_id = discord.ui.TextInput(
        label="PayPayの取引番号",
        placeholder="支払い完了画面 / 取引履歴に表示される番号",
        required=True, min_length=4, max_length=64,
    )

    def __init__(self, uid: int):
        super().__init__()
        self.uid = uid

    async def on_submit(self, interaction: discord.Interaction) -> None:
        pending = bot.pending_orders.get(self.uid)
        if not pending:
            await interaction.response.send_message(
                "支払い待ちの注文がありません", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            ok, msg, detail = await pp.verify_payment(
                pending["amount"], self.order_id.value)
        except Exception as e:
            await interaction.followup.send(f"❌ 確認エラー: {e}", ephemeral=True)
            return
        if not ok:
            await interaction.followup.send(f"❌ {msg}", ephemeral=True)
            return
        canonical = pp.canonical_order_id(detail, self.order_id.value)
        if canonical in _load_used_orders():
            await interaction.followup.send(
                "❌ この取引番号は既に使用済みです", ephemeral=True)
            return
        _mark_order_used(canonical)
        bot.pending_orders.pop(self.uid, None)
        await interaction.followup.send(
            f"✅ 支払い確認OK ({pending['amount']:,}円)。代行を開始します",
            ephemeral=True)
        await _execute_order(
            interaction, pending["trans_cd"], pending["password"],
            pending["laps"], pending["use_energy"], pending["product_label"])


class PayConfirmView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="💴 取引番号を入力して確認", style=discord.ButtonStyle.primary,
                       custom_id="pay_confirm_btn")
    async def confirm_btn(self, interaction: discord.Interaction, _: discord.ui.Button):
        if interaction.user.id not in bot.pending_orders:
            await interaction.response.send_message(
                "支払い待ちの注文がありません", ephemeral=True)
            return
        await interaction.response.send_modal(PayOrderModal(interaction.user.id))

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary,
                       custom_id="pay_cancel_btn")
    async def cancel_btn(self, interaction: discord.Interaction, _: discord.ui.Button):
        if bot.pending_orders.pop(interaction.user.id, None):
            await interaction.response.send_message("注文をキャンセルしました", ephemeral=True)
        else:
            await interaction.response.send_message(
                "支払い待ちの注文がありません", ephemeral=True)


def _format_progress(st: VroadStatus) -> str:
    s = st.stats
    state = "▶ 稼働中" if st.running else "■ 停止"
    elapsed = int((s.finished_at or time.time()) - s.started_at)
    return (
        f"{state} `{st.account.login_id}`\n"
        f"試合: {s.matches_done} (勝 {s.matches_won} / 負 {s.matches_lost})\n"
        f"経過: {elapsed}s\n"
        f"スタミナ: {s.last_stamina} エナジー: {s.last_energy} Vメダル: {s.last_medal}\n"
        f"停止理由: {s.stopped_reason or '-'}"
    )


def _make_on_event(user: discord.abc.Messageable,
                   status: VroadStatus,
                   laps: int,
                   product_label: str):
    delivered = {"count": 0}

    async def on_event(kind: str, payload: dict[str, Any]) -> None:
        if kind == "vroad_status" and payload.get("rem_cnt") == 0:
            delivered["count"] += 1
            try:
                await user.send(
                    f"🏆 `{status.account.login_id}` {delivered['count']}/{laps} 周完了")
            except discord.HTTPException:
                pass
            if delivered["count"] >= laps:
                status.request_stop(f"目標 {laps} 周達成")
        elif kind == "session_end":
            try:
                await user.send(
                    f"✅ `{status.account.login_id}` 代行完了 ({delivered['count']}/{laps})")
            except discord.HTTPException:
                pass
            bot.store.remove(status.account.discord_user_id, status.account.login_id)

    return on_event


def _start_runner(acc: Account, user: discord.abc.Messageable,
                  laps: int, product_label: str) -> VroadStatus:
    status = VroadStatus(account=acc, store=bot.store)
    status.on_event = _make_on_event(user, status, laps, product_label)
    runner = VroadRunner(status)
    status.task = asyncio.create_task(runner.run(), name=f"run-{acc.login_id}")
    bot.set_status(acc.discord_user_id, acc.login_id, status)
    return status


async def _run_takeover(interaction: discord.Interaction,
                        inheritance_id: str, password: str,
                        laps: int, use_energy: bool, product_label: str) -> None:
    price = _price_for_laps(laps) if product_label.startswith("★M") else PRICES["rank"]
    if not _paypay_ready() or price <= 0 or _is_free_user(interaction.user):
        await _execute_order(interaction, inheritance_id, password,
                             laps, use_energy, product_label)
        return
    uid = interaction.user.id
    if uid in bot.pending_orders:
        await interaction.response.send_message(
            "既に支払い待ちの注文があります。DMのリンクから支払いを完了するか、"
            "キャンセルしてから新しい注文をしてください", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        link = await pp.create_billing_link(price)
    except Exception as e:
        await interaction.followup.send(
            f"❌ 請求リンクの発行に失敗しました: {e}", ephemeral=True)
        return
    bot.pending_orders[uid] = {
        "trans_cd": inheritance_id, "password": password, "laps": laps,
        "use_energy": use_energy, "product_label": product_label, "amount": price,
    }
    embed = discord.Embed(title="💴 お支払いのお願い", color=0x00B900)
    embed.add_field(name="商品", value=product_label, inline=False)
    embed.add_field(name="金額", value=f"{price:,}円", inline=True)
    embed.add_field(name="請求リンク", value=link, inline=False)
    embed.description = (
        "リンクから支払いを完了したら、下のボタンから **取引番号** を入力してください。\n"
        "確認が取れ次第、自動で代行を開始します。")
    try:
        await interaction.user.send(embed=embed, view=PayConfirmView())
        await interaction.followup.send(
            f"💴 請求リンクを DM に送りました ({price:,}円)。支払い後に取引番号を入力してください",
            ephemeral=True)
    except discord.HTTPException:
        await interaction.followup.send(
            "DMを送れませんでした。DMを開放してから注文し直してください", ephemeral=True)
        bot.pending_orders.pop(uid, None)


async def _execute_order(interaction: discord.Interaction,
                         inheritance_id: str, password: str,
                         laps: int, use_energy: bool, product_label: str) -> None:
    from psp_client import PspClient, PspApiError
    from device_profiles import pick as pick_profile
    from account_creator import new_device_unique_id

    prof = pick_profile()
    device_id = new_device_unique_id()
    async with PspClient(login_id="", token="", device_unique_id=device_id,
                         d9_val="error:empty uc.", user_agent=prof.user_agent()) as c:
        try:
            await c.get_system_info()
        except PspApiError:
            pass
        async with bot.takeover_sem:
            res = await c.takeover_by_password(inheritance_id, password)

    if not res.get("ok"):
        step = res.get("step", "?")
        await interaction.followup.send(
            f"❌ 引き継ぎ失敗 ({step}):\n" + "\n".join(res.get("errors", []))[:1500],
            ephemeral=True)
        return

    acc = Account(
        discord_user_id=interaction.user.id,
        login_id=res["login_id"], token=res["token"],
        device_unique_id=device_id,
        user_agent=prof.user_agent(), device_name=prof.model,
        note=f"{product_label} ({laps}周 / エナジー{'有' if use_energy else '無'})",
        use_energy=use_energy,
        target_laps=laps,
    )
    bot.store.add(acc)

    prev = res.get("preview") or {}
    raw = res.get("raw") or {}
    user = interaction.user

    team_name = TEAM_NAMES.get(prev.get("team_id"), f"team_id={prev.get('team_id')}")
    status_embed = discord.Embed(title="🔗 引き継ぎ成功 — アカウント情報", color=0x00C851)
    status_embed.add_field(name="プレイヤー名", value=prev.get("user_name", "-"), inline=True)
    status_embed.add_field(name="球団", value=team_name, inline=True)
    status_embed.add_field(name="プレイヤー Lv", value=str(prev.get("level", "-")), inline=True)
    status_embed.add_field(name="登録日", value=prev.get("regist_time", "-"), inline=True)
    status_embed.add_field(name="最終ログイン", value=prev.get("last_access", "-"), inline=True)
    status_embed.add_field(
        name="BAN 状態",
        value=f"あり ⚠ 回数={prev.get('ban_cnt')}" if prev.get("ban") else "なし",
        inline=True)
    status_embed.add_field(
        name="削除リクエスト",
        value="あり ⚠" if raw.get("request_user_delete") else "なし",
        inline=True)
    status_embed.add_field(
        name="引き継ぎ残回数",
        value=str(raw.get("remaining", "-")),
        inline=True)
    status_embed.add_field(name="商品", value=product_label, inline=False)
    status_embed.add_field(
        name="目標周回",
        value=f"{laps} 周 (エナジー{'有' if use_energy else '無'})",
        inline=False)
    try:
        await user.send(embed=status_embed,
                         view=DMControlView(interaction.user.id, res["login_id"]))
    except discord.HTTPException:
        pass

    _start_runner(acc, user, laps, product_label)

    price = _price_for_laps(laps) if product_label.startswith("★M") else PRICES["rank"]
    await interaction.followup.send(
        f"✅ {product_label} 代行開始\n"
        f"login_id = `{res['login_id']}` 周回 {laps} 料金 {price:,} 円\n"
        f"進捗は DM の 📊 進捗確認 ボタンから確認できます",
        ephemeral=True)


class DMControlView(discord.ui.View):
    def __init__(self, uid: int, login_id: str):
        super().__init__(timeout=None)
        self.uid = uid
        self.login_id = login_id
        self.children[0].custom_id = f"ctrl_status_{uid}_{login_id}"
        self.children[1].custom_id = f"ctrl_stop_{uid}_{login_id}"

    @discord.ui.button(label="📊 進捗確認", style=discord.ButtonStyle.primary)
    async def status_btn(self, interaction: discord.Interaction, _: discord.ui.Button):
        if interaction.user.id != self.uid:
            await interaction.response.send_message("他人の代行は操作できません", ephemeral=True)
            return
        st = bot.get_status(self.uid, self.login_id)
        if not st:
            await interaction.response.send_message("履歴がありません", ephemeral=True)
            return
        await interaction.response.send_message(_format_progress(st), ephemeral=False)

    @discord.ui.button(label="🛑 代行停止", style=discord.ButtonStyle.danger)
    async def stop_btn(self, interaction: discord.Interaction, _: discord.ui.Button):
        if interaction.user.id != self.uid:
            await interaction.response.send_message("他人の代行は停止できません", ephemeral=True)
            return
        st = bot.get_status(self.uid, self.login_id)
        if not st or not st.running:
            await interaction.response.send_message("稼働中の代行はありません", ephemeral=True)
            return
        st.request_stop("customer_dm")
        await interaction.response.send_message(
            f"🛑 停止要求を受け付けました。現在試合終了後に停止します。", ephemeral=False)


class SalesPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        defs = [
            ("buy_rank",     f"★1〜★8 各1回 日本一 ({PRICES['rank']}円)", discord.ButtonStyle.danger,    self.buy_rank),
            ("buy_m10",      f"★M 10周 ({PRICES['laps10']}円)",            discord.ButtonStyle.primary,   self.buy_m10),
            ("buy_m20",      f"★M 20周 ({PRICES['laps10']*2}円)",          discord.ButtonStyle.primary,   self.buy_m20),
            ("buy_m30",      f"★M 30周 ({PRICES['laps10']*3}円)",          discord.ButtonStyle.primary,   self.buy_m30),
            ("buy_mcustom",  "★M 周回数カスタム",                            discord.ButtonStyle.success,   self.buy_mcustom),
            ("buy_rank_eng", f"エナジーあり ★1〜★8 ({PRICES['rank']}円)",   discord.ButtonStyle.secondary, self.buy_rank_energy),
        ]
        for cid, label, style, cb in defs:
            btn = discord.ui.Button(label=label, style=style, custom_id=cid)
            btn.callback = cb
            self.add_item(btn)
        admin_defs = [
            ("panel_bulk_run",  "⚡ 一括周回",   discord.ButtonStyle.success,   self.bulk_run),
            ("panel_status",    "📊 状況確認",   discord.ButtonStyle.secondary, self.status_check),
            ("panel_bulk_stop", "🛑 一括停止",   discord.ButtonStyle.danger,    self.bulk_stop),
        ]
        for cid, label, style, cb in admin_defs:
            btn = discord.ui.Button(label=label, style=style, custom_id=cid, row=1)
            btn.callback = cb
            self.add_item(btn)

    async def buy_rank(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_build_lap_takeover_modal(1, False, "★1〜★8 各1回")())

    async def buy_m10(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_build_lap_takeover_modal(10, False, "★M 10周")())

    async def buy_m20(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_build_lap_takeover_modal(20, False, "★M 20周")())

    async def buy_m30(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_build_lap_takeover_modal(30, False, "★M 30周")())

    async def buy_mcustom(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_build_lap_takeover_modal(10, False, "★M カスタム")())

    async def buy_rank_energy(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_build_lap_takeover_modal(1, True, "★1〜★8 エナジー有")())

    async def bulk_run(self, interaction: discord.Interaction):
        if not _is_admin(interaction):
            await interaction.response.send_message("❌ 管理者権限が必要です", ephemeral=True)
            return
        await _do_bulk_run(interaction, 0)

    async def status_check(self, interaction: discord.Interaction):
        if not _is_admin(interaction):
            await interaction.response.send_message("❌ 管理者権限が必要です", ephemeral=True)
            return
        await _do_status(interaction)

    async def bulk_stop(self, interaction: discord.Interaction):
        if not _is_admin(interaction):
            await interaction.response.send_message("❌ 管理者権限が必要です", ephemeral=True)
            return
        await _do_bulk_stop(interaction)


async def _do_bulk_run(interaction: discord.Interaction, 台数: int = 0) -> None:
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)
    started_ids: list[str] = []
    skipped_ids: list[str] = []
    failed_ids: list[str] = []
    for uid, accs in list(bot.store._data.items()):
        for acc in accs:
            if 台数 > 0 and len(started_ids) >= 台数:
                break
            st = bot.get_status(uid, acc.login_id)
            if st and st.running:
                skipped_ids.append(acc.login_id)
                continue
            try:
                laps = acc.target_laps or 1
                user = interaction.client.get_user(uid) or interaction.user
                _start_runner(acc, user, laps, "一括")
                started_ids.append(acc.login_id)
                await asyncio.sleep(0.15)
            except Exception as e:
                failed_ids.append(f"{acc.login_id} ({e!r})")

    embed = discord.Embed(
        title="▶ 一括代行 実行結果",
        color=0x00C851 if started_ids else 0xFFA500,
    )
    embed.add_field(name="開始", value=f"{len(started_ids)} 台", inline=True)
    embed.add_field(name="稼働中スキップ", value=f"{len(skipped_ids)} 台", inline=True)
    embed.add_field(name="失敗", value=f"{len(failed_ids)} 台", inline=True)
    if started_ids:
        _safe_add_field(embed, "開始した login_id", started_ids, limit=1000)
    if skipped_ids:
        _safe_add_field(embed, "スキップ (既に稼働中)", skipped_ids, limit=1000)
    if failed_ids:
        _safe_add_field(embed, "失敗", failed_ids, limit=1000)
    embed.set_footer(text="詳細は 📊 状況確認 で確認できます")
    await interaction.followup.send(embed=embed, ephemeral=True)


async def _do_bulk_stop(interaction: discord.Interaction) -> None:
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)
    stopped_ids: list[str] = []
    for uid, m in bot.statuses.items():
        for lid, st in m.items():
            if st.running:
                st.request_stop("bulk_stop")
                stopped_ids.append(lid)
    embed = discord.Embed(
        title="🛑 一括停止 実行結果",
        description=f"{len(stopped_ids)} 台に停止要求を送信しました",
        color=0xFF3B30,
    )
    if stopped_ids:
        _safe_add_field(embed, "停止要求した login_id", stopped_ids, limit=1000)
    embed.set_footer(text="実際の停止は現在の試合終了後です")
    await interaction.followup.send(embed=embed, ephemeral=True)


async def _do_status(interaction: discord.Interaction) -> None:
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)
    is_admin = _is_admin(interaction)
    all_entries: list[tuple[int, Account, VroadStatus | None]] = []
    for uid, accs in bot.store._data.items():
        if not is_admin and uid != interaction.user.id:
            continue
        for acc in accs:
            st = bot.get_status(uid, acc.login_id)
            all_entries.append((uid, acc, st))

    if not all_entries:
        await interaction.followup.send("登録アカウントがありません", ephemeral=True)
        return

    running = sum(1 for _, _, st in all_entries if st and st.running)
    stopped = sum(1 for _, _, st in all_entries if st and not st.running)
    idle = sum(1 for _, _, st in all_entries if st is None)

    embed = discord.Embed(
        title="📊 状況サマリー",
        description=(
            f"登録 **{len(all_entries)}** 台 ／ "
            f"稼働中 **{running}** ／ 停止 **{stopped}** ／ 未起動 **{idle}**"
        ),
        color=0x5865F2,
    )
    sorted_entries = sorted(
        all_entries,
        key=lambda x: (0 if (x[2] and x[2].running) else 1, x[1].login_id),
    )
    lines = []
    for i, (uid, acc, st) in enumerate(sorted_entries[:25], 1):
        if st is None:
            lines.append(f"`{acc.login_id}` ⏸ 未起動 (目標 {acc.target_laps or 1}周)")
        elif st.running:
            s = st.stats
            lines.append(
                f"`{acc.login_id}` ▶ 稼働中 試合{s.matches_done} "
                f"(勝{s.matches_won}/負{s.matches_lost}) 周{s.laps_done or 0} "
                f"スタミナ{s.last_stamina or '-'}"
            )
        else:
            s = st.stats
            lines.append(
                f"`{acc.login_id}` ■ 停止 ({s.stopped_reason or '理由不明'}) "
                f"試合{s.matches_done} 周{s.laps_done or 0}"
            )
    if len(sorted_entries) > 25:
        lines.append(f"…他 {len(sorted_entries) - 25} 台 (省略)")
    _safe_add_field(embed, "一覧 (稼働中を上位表示 / 最大25件)", lines, limit=1000)
    embed.set_footer(text="個別詳細は各アカウントの DM 進捗確認ボタンで")
    await interaction.followup.send(embed=embed, ephemeral=True)


async def _unlock_vroad_one(acc: Account) -> tuple[bool, str]:
    """1アカウントの Vロード解放を試みる。401時は再ログインして最大3回リトライ。"""
    from psp_client import PspClient, PspApiError
    import proxy_pool
    proxy = proxy_pool.acquire(acc.login_id)

    async def _attempt() -> tuple[bool, str]:
        async with PspClient(
            proxy=proxy,
            login_id=acc.login_id,
            token=acc.token,
            device_unique_id=acc.device_unique_id,
            d9_val=acc.d9_val or "error:empty uc.",
            user_agent=acc.user_agent,
        ) as c:
            await c.login()
            await asyncio.sleep(0.5)

            try:
                await c.complete_tutorial(user_name="プロスピA", team_id=acc.team_id or 12)
            except PspApiError as e:
                log.debug("[%s] complete_tutorial: %s", acc.login_id, e)

            try:
                await c.get_match_menu()
            except PspApiError:
                pass
            try:
                pv = await c.get_pennant_v2()
            except PspApiError as e:
                if e.status_code == 401:
                    return False, "__RETRY__"
                return False, f"GetPennantV2: {e}"
            rem = int(pv.get("rem_cnt", 0) or 0)
            if rem > 0:
                return True, f"解放済 (rem_cnt={rem})"

            try:
                await c.abort_pennant()
            except Exception:
                pass
            try:
                await c.confirm_pennant_match(
                    difficulty=RUNNER.default_difficulty,
                    team_id=acc.team_id or RUNNER.default_team_id,
                    pennant_kind=RUNNER.pennant_kind,
                )
            except PspApiError as e:
                log.debug("[%s] ConfirmPennantMatch: %s", acc.login_id, e)
            try:
                await c.abort_pennant()
            except Exception:
                pass
            try:
                pv2 = await c.get_pennant_v2()
            except PspApiError as e:
                if e.status_code == 401:
                    return False, "__RETRY__"
                return False, f"GetPennantV2(2): {e}"
            rem2 = int(pv2.get("rem_cnt", 0) or 0)
            if rem2 > 0:
                return True, f"解放成功 (rem_cnt={rem2})"
            return False, "解放シーケンス後も rem_cnt=0"

    for attempt in range(3):
        try:
            ok, msg = await _attempt()
            if msg == "__RETRY__":
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            return ok, msg
        except Exception as e:
            if attempt < 2:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            return False, f"例外: {e!r}"
    return False, "401 (再ログイン3回失敗)"


@bot.tree.command(name="vロード解放",
                  description="(管理者) 登録済みアカウントの Vロードを一括解放する")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(台数="解放を試みる台数 (0=登録済み全部)")
async def psp_unlock_vroad(interaction: discord.Interaction, 台数: int = 0) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    await interaction.response.defer(ephemeral=True)

    targets: list[Account] = []
    for uid, accs in list(bot.store._data.items()):
        for acc in accs:
            if 台数 > 0 and len(targets) >= 台数:
                break
            targets.append(acc)

    if not targets:
        await interaction.followup.send("登録アカウントがありません", ephemeral=True)
        return

    sem = asyncio.Semaphore(10)

    async def _guarded(acc: Account):
        async with sem:
            await asyncio.sleep(0.3)
            return await _unlock_vroad_one(acc)

    results = await asyncio.gather(*[_guarded(a) for a in targets],
                                   return_exceptions=True)
    ok_list: list[str] = []
    ng_list: list[str] = []
    for acc, r in zip(targets, results):
        if isinstance(r, Exception):
            ng_list.append(f"{acc.login_id}: 例外 {r!r}")
            continue
        ok, msg = r
        if ok:
            ok_list.append(f"{acc.login_id}: {msg}")
        else:
            ng_list.append(f"{acc.login_id}: {msg}")

    embed = discord.Embed(
        title="🔓 Vロード解放 実行結果",
        color=0x00C851 if ok_list else 0xFFA500,
    )
    embed.add_field(name="解放成功", value=f"{len(ok_list)} 台", inline=True)
    embed.add_field(name="失敗/未開放", value=f"{len(ng_list)} 台", inline=True)
    if ok_list:
        _safe_add_field(embed, "成功", ok_list, limit=1000)
    if ng_list:
        _safe_add_field(embed, "失敗", ng_list, limit=1000)
    embed.set_footer(text="解放後は /一括代行 で周回を開始できます")
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="販売パネル", description="販売パネルを設置 (サーバー管理者向け)")
@app_commands.default_permissions(administrator=True)
async def psp_panel(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    embed = discord.Embed(
        title="🏆 プロスピA Vロード 日本一 代行サービス",
        description=(
            "**Vロード (ペナント)** を自動で周回代行します。\n"
            "試合進行・助っ人選択・オーダー調整まで全て自動、"
            "お客様は結果だけ受け取れます。"
        ),
        color=0xFFD700,
    )
    embed.add_field(
        name="💰 料金",
        value=(
            "```\n"
            f"★1〜★8 各1回 日本一    {PRICES['rank']}円\n"
            f"★M 10周              {PRICES['laps10']*1:>7,}円\n"
            f"★M 20周              {PRICES['laps10']*2:>7,}円\n"
            f"★M 30周              {PRICES['laps10']*3:>7,}円\n"
            f"★M 100周             {PRICES['laps10']*10:>7,}円\n"
            f"★M 10000周           {PRICES['laps10']*1000:>7,}円\n"
            "```"
        ),
        inline=False)
    embed.add_field(
        name="⏱ 速度の目安",
        value=(
            "・1 周 = 約 **15 分** (高速設定 / 日本一 28 勝達成まで)\n"
            "・エナジー使用は注文時の選択 or /エナジー切替 で変更可\n"
            "・1 セッション 40 試合まで (1 日の上限なし)"
        ),
        inline=False)
    embed.add_field(
        name="🎁 エナジー使用について",
        value=(
            "・**使用あり**: 10 周で約 350 エナジー、高速完了\n"
            "・**使用なし**: 時間はかかるが安全・エナジー温存"
        ),
        inline=False)
    embed.add_field(
        name="⚠ 制約事項",
        value=(
            "・**引き継ぎコード + パスワード**が必須 (アプリ内で発行)\n"
            "・**プレイヤー Lv.5 前後** で Vロード解放\n"
            "・**BAN リスクはお客様負担**\n"
            "・途中停止可、完了分の返金なし"
        ),
        inline=False)
    embed.add_field(
        name="📝 ご依頼の流れ",
        value=(
            "1️⃣ 下のボタンから商品を選択\n"
            "2️⃣ 引き継ぎコード (`trans_cd`, 8 文字) + パスワード入力\n"
            "3️⃣ 自動代行開始、進捗は **DM の 📊 進捗確認 ボタン** で確認\n"
            "4️⃣ 完了後 DM で最終通知"
        ),
        inline=False)
    embed.set_footer(text="👇 ご依頼はこちらから 👇 (管理者は下段の一括操作ボタンも利用可)")

    await interaction.channel.send(embed=embed, view=SalesPanel())
    await interaction.response.send_message("販売パネルを設置した", ephemeral=True)


@bot.tree.command(name="新規発行",
                  description="(管理者) 新規アカウント作成 → 引き継ぎコード/パスワードを DM")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(台数=f"同時に作成する台数 (既定 1 / 最大 {RUNNER.max_concurrent_signup})")
async def psp_create(interaction: discord.Interaction, 台数: int = 1) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    from account_creator import create_full_account

    max_n = max(1, int(RUNNER.max_concurrent_signup))
    n = max(1, min(int(台数), max_n))
    await interaction.response.defer(ephemeral=True)

    async def _one():
        async with bot.signup_sem:
            return await create_full_account()

    results = await asyncio.gather(*[_one() for _ in range(n)],
                                   return_exceptions=True)

    ok_list: list[dict[str, Any]] = []
    ng_list: list[str] = []
    for i, r in enumerate(results, 1):
        if isinstance(r, Exception):
            ng_list.append(f"#{i}: 例外 {r!r}")
            continue
        if not isinstance(r, dict):
            ng_list.append(f"#{i}: 不正な戻り値 {type(r).__name__}")
            continue
        if not r.get("ok"):
            ng_list.append(f"#{i}: " + " / ".join(r.get("errors", []))[:300])
            continue
        ok_list.append(r)

    if ok_list:
        lines = []
        for full in ok_list:
            lines.append(f"{full.get('trans_cd', '-')} : {full.get('trans_password', '-')}")
        txt = "\n".join(lines) + "\n"
        filename = f"accounts_{int(time.time())}.txt"
        file = discord.File(fp=io.BytesIO(txt.encode("utf-8")), filename=filename)
        try:
            await interaction.user.send(
                content=f"🆕 新規発行完了: 成功 {len(ok_list)} 台",
                file=file)
            dm_note = f"成功 {len(ok_list)} 件を {filename} にまとめて DM 送信"
        except discord.HTTPException as e:
            dm_note = f"DM 送信失敗 ({e})"
    else:
        dm_note = "成功なし"

    lines_out = [f"✅ 新規発行: 成功 {len(ok_list)} / 依頼 {n} 台"]
    if ng_list:
        lines_out.append("❌ 失敗:")
        lines_out.extend(f"  {x}" for x in ng_list[:10])
    lines_out.append(dm_note)
    await interaction.followup.send("\n".join(lines_out)[:1900], ephemeral=True)


def _parse_pairs(text: str) -> list[tuple[str, str]]:
    import re
    out: list[tuple[str, str]] = []
    for raw in re.split(r"[\n,]+", text.strip()):
        raw = raw.strip()
        if not raw:
            continue
        if ":" in raw:
            cd, pw = raw.split(":", 1)
        elif "," in raw:
            cd, pw = raw.split(",", 1)
        else:
            continue
        cd, pw = cd.strip(), pw.strip()
        if cd and pw:
            out.append((cd, pw))
    return out


@bot.tree.command(name="一括引き継ぎ",
                  description="(管理者) trans_cd:パスワード を複数まとめて登録し一括代行開始")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(
    リスト="1行 or カンマ区切りで `trans_cd:パスワード` を並べる",
    周回数="各アカウントの目標周回 (既定 1)",
    エナジー="エナジー回復を使うか",
)
async def psp_bulk_takeover(interaction: discord.Interaction,
                            リスト: str,
                            周回数: int = 1,
                            エナジー: bool = False) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    pairs = _parse_pairs(リスト)
    if not pairs:
        await interaction.response.send_message(
            "❌ 形式が不正です。`trans_cd:パスワード` を1行ずつ並べてください", ephemeral=True)
        return

    max_n = max(1, int(RUNNER.max_concurrent_takeover))
    pairs = pairs[:max_n]

    await interaction.response.defer(ephemeral=True)

    from psp_client import PspClient, PspApiError
    from device_profiles import pick as pick_profile
    from account_creator import new_device_unique_id

    ok_list: list[dict[str, Any]] = []
    ng_list: list[str] = []

    async def _one(cd: str, pw: str):
        prof = pick_profile()
        device_id = new_device_unique_id()
        async with PspClient(login_id="", token="", device_unique_id=device_id,
                             d9_val="error:empty uc.", user_agent=prof.user_agent()) as c:
            try:
                await c.get_system_info()
            except PspApiError:
                pass
            async with bot.takeover_sem:
                res = await c.takeover_by_password(cd, pw)
        return res, prof, device_id

    results = await asyncio.gather(
        *[_one(cd, pw) for cd, pw in pairs], return_exceptions=True)

    for i, item in enumerate(results, 1):
        if isinstance(item, Exception):
            ng_list.append(f"#{i}: 例外 {item!r}")
            continue
        res, prof, device_id = item
        if not res.get("ok"):
            ng_list.append(f"#{i}: {res.get('step', '?')} / " + " / ".join(res.get("errors", []))[:200])
            continue

        acc = Account(
            discord_user_id=interaction.user.id,
            login_id=res["login_id"], token=res["token"],
            device_unique_id=device_id,
            user_agent=prof.user_agent(), device_name=prof.model,
            note=f"一括 {周回数}周 / エナジー{'有' if エナジー else '無'}",
            use_energy=エナジー,
            target_laps=周回数,
        )
        bot.store.add(acc)
        ok_list.append({"acc": acc, "login_id": res["login_id"]})
        _start_runner(acc, interaction.user, 周回数, "一括")

    lines = [f"✅ 一括引き継ぎ: 成功 {len(ok_list)} / 依頼 {len(pairs)} 台"]
    if ok_list:
        lines.append("開始: " + ", ".join(x["login_id"] for x in ok_list[:15])
                     + (" ..." if len(ok_list) > 15 else ""))
    if ng_list:
        lines.append("❌ 失敗:")
        lines.extend(f"  {x}" for x in ng_list[:10])
    await interaction.followup.send("\n".join(lines)[:1900], ephemeral=True)


@bot.tree.command(name="一括代行",
                  description="(管理者) 登録済みアカウントを一括で代行開始")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(台数="開始する台数 (0=登録済み全部)")
async def psp_bulk_run(interaction: discord.Interaction, 台数: int = 0) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    await _do_bulk_run(interaction, 台数)


@bot.tree.command(name="一括停止",
                  description="(管理者) 稼働中の代行を一斉停止")
@app_commands.default_permissions(administrator=True)
async def psp_bulk_stop(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    await _do_bulk_stop(interaction)


@bot.tree.command(name="状況",
                  description="登録アカウントと代行の稼働状況を一覧表示")
async def psp_status(interaction: discord.Interaction) -> None:
    await _do_status(interaction)


@bot.tree.command(name="エナジー切替",
                  description="自分の登録アカウントのエナジー回復 使用/不使用を切り替える")
async def psp_energy_toggle(interaction: discord.Interaction) -> None:
    accs = bot.store.list(interaction.user.id)
    if not accs:
        await interaction.response.send_message(
            "登録済みアカウントがありません", ephemeral=True)
        return
    new_val = not accs[0].use_energy
    for a in accs:
        a.use_energy = new_val
        bot.store.update(a)
    await interaction.response.send_message(
        f"⚡ エナジー回復を **{'使用する' if new_val else '使用しない'}** に切り替えました"
        f" (対象 {len(accs)} アカウント / 次の試合から反映)",
        ephemeral=True)


class PayPayLoginModal(discord.ui.Modal, title="PayPayログイン (運営用)"):
    phone = discord.ui.TextInput(
        label="電話番号", placeholder="09012345678", required=True,
        min_length=10, max_length=15)
    passcode = discord.ui.TextInput(
        label="パスワード", required=True, min_length=4, max_length=64)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if pp is None:
            await interaction.response.send_message(
                "❌ PayPayライブラリが読み込めていません", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            client = await pp.start_login(self.phone.value.strip(),
                                          self.passcode.value)
        except Exception as e:
            msg = pp.error_message(e) if hasattr(pp, "error_message") else str(e)
            await interaction.followup.send(f"❌ ログイン1失敗: {msg}", ephemeral=True)
            return
        bot.paypay_pending_login[interaction.user.id] = client
        await interaction.followup.send(
            "📩 PayPayから SMS でワンタイムリンク (OTL) が届きます。\n"
            "届いたら、そのURLを `/paypayログイン2` に貼ってください。\n"
            "-# リンクの有効時間は短めです。届いたらすぐ進めてください。"
            "Botを再起動するとログイン1からやり直しです。",
            ephemeral=True)


@bot.tree.command(name="paypayログイン1",
                  description="(管理者) 運営PayPayログイン 第1段階 (電話番号+パスワード)")
@app_commands.default_permissions(administrator=True)
async def psp_paypay_login1(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("❌ 管理者権限が必要です", ephemeral=True)
        return
    await interaction.response.send_modal(PayPayLoginModal())


@bot.tree.command(name="paypayログイン2",
                  description="(管理者) 運営PayPayログイン 第2段階 (SMSのOTL URLを貼る)")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(otl_url="SMSに届いたワンタイムリンクのURL")
async def psp_paypay_login2(interaction: discord.Interaction, otl_url: str) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("❌ 管理者権限が必要です", ephemeral=True)
        return
    client = bot.paypay_pending_login.get(interaction.user.id)
    if client is None or pp is None:
        await interaction.response.send_message(
            "❌ 先に /paypayログイン1 を実行してください", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        await pp.login_with_otl(client, otl_url.strip())
    except Exception as e:
        msg = pp.error_message(e) if hasattr(pp, "error_message") else str(e)
        await interaction.followup.send(f"❌ ログイン2失敗: {msg}", ephemeral=True)
        return
    bot.paypay_pending_login.pop(interaction.user.id, None)
    await interaction.followup.send(
        "✅ PayPayログイン完了。以後の注文は「支払い確認後に開始」になります",
        ephemeral=True)


@bot.tree.command(name="paypay状態",
                  description="(管理者) 運営PayPayのログイン状態と残高を確認")
@app_commands.default_permissions(administrator=True)
async def psp_paypay_status(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("❌ 管理者権限が必要です", ephemeral=True)
        return
    if not _paypay_ready():
        await interaction.response.send_message(
            "PayPay未ログインです (/paypayログイン1 から設定してください)", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        bal = await pp.get_balance()
        await interaction.followup.send(f"✅ ログイン済み\n残高情報: `{bal}`", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"ログイン済み (残高取得は失敗: {e})", ephemeral=True)


@bot.tree.command(name="paypayログアウト",
                  description="(管理者) 運営PayPayからログアウト (保存トークンを削除)")
@app_commands.default_permissions(administrator=True)
async def psp_paypay_logout(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("❌ 管理者権限が必要です", ephemeral=True)
        return
    if pp is None:
        await interaction.response.send_message(
            "PayPayライブラリが読み込めていないため、この環境ではログアウトできません",
            ephemeral=True)
        return
    if not pp.is_ready():
        await interaction.response.send_message("ℹ️ PayPayにはログインしていません", ephemeral=True)
        return
    pp.clear_record()
    bot.paypay_pending_login.pop(interaction.user.id, None)
    await interaction.response.send_message(
        "✅ PayPayからログアウトしました (保存していたトークンを削除)。\n"
        "再び使うときは `/paypayログイン1` からやり直してください。\n"
        "※ ログアウト中は注文時の支払い確認が無効になり、注文は即開始になります",
        ephemeral=True)


@bot.tree.command(name="価格設定",
                  description="(管理者) Vロードの価格を変更 / 引数なしで現在価格を表示")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(rank_price="★1〜★8 各1回 日本一 の価格 (円)",
                       laps10_price="★M 10周あたりの価格 (円)")
async def psp_price(interaction: discord.Interaction,
                    rank_price: int = None,
                    laps10_price: int = None) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("❌ 管理者権限が必要です", ephemeral=True)
        return
    changed = []
    if rank_price is not None:
        if rank_price < 0:
            await interaction.response.send_message("価格は0円以上で指定してください", ephemeral=True)
            return
        PRICES["rank"] = rank_price
        changed.append(f"★1〜★8: {rank_price}円")
    if laps10_price is not None:
        if laps10_price < 0:
            await interaction.response.send_message("価格は0円以上で指定してください", ephemeral=True)
            return
        PRICES["laps10"] = laps10_price
        changed.append(f"★M 10周: {laps10_price}円")
    if changed:
        _save_prices()
        msg = "💰 価格を変更しました\n" + "\n".join(changed)
        msg += "\n※ パネルの表示は /販売パネル の再設置で反映されます (請求額は即反映)"
    else:
        msg = (f"💰 現在の価格\n★1〜★8 各1回 日本一: {PRICES['rank']}円\n"
               f"★M 10周あたり: {PRICES['laps10']}円")
    await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(name="無料ロール",
                  description="指定ロールの人を無料・無制限にする設定 (管理者用)")
@app_commands.describe(role="無料にするロール (省略時は現在の設定を表示)",
                       off="Trueにすると無料ロールを解除します")
@app_commands.default_permissions(administrator=True)
async def psp_free_role(interaction: discord.Interaction,
                        role: discord.Role = None,
                        off: bool = False) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("❌ 管理者権限が必要です", ephemeral=True)
        return
    if off:
        FREE_ROLE["role_id"] = 0
        _save_free_role()
        await interaction.response.send_message(
            "✅ 無料ロールを解除しました（全員通常料金）", ephemeral=True)
        return
    if role is not None:
        FREE_ROLE["role_id"] = int(role.id)
        _save_free_role()
        await interaction.response.send_message(
            f"✅ 無料ロールを {role.mention} に設定しました。"
            "このロールの人は支払いなしで何度でも注文できます", ephemeral=True)
        return
    rid = FREE_ROLE["role_id"]
    msg = (f"現在の無料ロール: <@&{rid}>" if rid
           else "無料ロールは未設定です（全員通常料金）")
    await interaction.response.send_message(msg, ephemeral=True)


@tasks.loop(minutes=10)
async def daily_reset_loop() -> None:
    now = time.time()
    for uid, accs in list(bot.store._data.items()):
        touched = False
        for a in accs:
            if now - a.daily_reset_ts > 24 * 3600:
                a.daily_count = 0
                a.daily_reset_ts = now
                touched = True
        if touched:
            bot.store._save()


@bot.event
async def on_ready() -> None:
    log.info("ready as %s", bot.user)
    if not daily_reset_loop.is_running():
        daily_reset_loop.start()


def main() -> None:
    if not TOKEN:
        print("DISCORD_TOKEN を .env に入れてください (.env.example を参考に)")
        return
    bot.run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
