"""管理機器人：只給業主用，用來新增、換金鑰、停用客服機器人、配發給員工，並查看狀態與操作紀錄。

業主私訊這隻機器人：
- 開通步驟：開啟代管模式（一鍵建立）、把它加進監督群組並給它「管理話題」權限。
- 新增機器人：貼上金鑰，或（開啟代管模式後）一鍵建立。
- 機器人清單：每一隻的狀態、員工、綁定的話題；可以配發給員工、換員工、換金鑰、停用、重新啟用。
  監督群組設定好之後，還可以直接選話題綁定、換話題、解除綁定，不必到話題裡輸入指令。
- 配發給員工：產生一次性的配對連結（寫進 bots/<代號>/assign_code，由客服機器人接手）。
  員工按了「開始」之後，定時查看會發現換了員工：在監督群組替他開一個話題、綁過去，並通知業主。
- 話題：列出監督群組的話題、建立新的話題。
- 操作紀錄：誰在什麼時候做了什麼。
- 有人加入監督群組時私訊通知業主（員工被誤加進去就全部露餡）。

程式裡的「後台群組」（staff）就是監督群組。

業主＝共用設定 OWNER_IDS 裡的人，加上用認領連結（開發者用 ./botctl claim 產生）加入的人。
不是業主的人，傳什麼都不會得到回應。

它不面對用戶。只待在一個群組：業主把它加進去的後台群組；在那裡不發言，只查群組資訊與自己的權限，
並替業主建立話題。被加進其他群組會立刻退出。
它自己不啟動任何程式，只把金鑰與綁定要求寫進 bots/<代號>/，由行程管理（supervisor.py）與客服機器人接手。
它在自己的容器裡執行，客服機器人的程式讀不到它的金鑰。

    python manager.py            啟動（管理機器人那個容器的主程式）
    python manager.py --status   已經連上 Telegram 時結束代碼為 0，否則為 1（部署時用來確認它起來了）
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import secrets
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from telegram import (
    Bot,
    BotCommand,
    BotCommandScopeChat,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import ChatMigrated, Forbidden, InvalidToken, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    ChatMemberHandler,
    ContextTypes,
    ManagedBotUpdatedHandler,
    MessageHandler,
    filters,
)
from telegram.request import BaseRequest, HTTPXRequest

import bot as relay  # 沿用客服機器人的紀錄設定、限速器、金鑰失效偵測與結束代碼
import botctl
import config
import supervisor
import texts
from db import AUDIT_ACTIONS, AuditLog, ManagerStore
from guard import GuardedRequest, check_manager_outbound

log = logging.getLogger("manager")
Ctx = ContextTypes.DEFAULT_TYPE

ALLOWED_UPDATES = ["message", "callback_query", "managed_bot", "my_chat_member"]
PENDING_SECONDS = 300  # 貼上的金鑰等業主按確認，最多放多久（只放在記憶體）
NAME_SECONDS = 300  # 等業主輸入話題名稱，最多等多久
START_WAIT_SECONDS = 20  # 寫入後等行程管理把機器人開起來，最多等多久
STOP_WAIT_SECONDS = 60  # 重新產生金鑰前，等機器人先停下來，最多等多久
BIND_WAIT_SECONDS = 20  # 寫下綁定要求後，等客服機器人回報，最多等多久（之後由定時查看接手，完成時通知業主）
WATCH_SECONDS = 30  # 多久看一次各機器人的狀態
LOG_SHOWN = 15
TOPICS_SHOWN = 20  # 選話題的畫面最多列幾個
TOPIC_NAME_MAX = 128  # Telegram 的話題名稱上限
STATE_FILE = "state.json"
BOTFATHER_APP = "https://t.me/BotFather?startapp"  # 官方文件提供的 @BotFather 小程式連結
STAFF_RIGHTS = "manage_topics"  # 加進後台群組時向業主要的管理員權限：只要「管理話題」
COMMANDS = [
    ("menu", "主選單"),
    ("setup", "開通步驟"),
    ("add", "新增機器人"),
    ("bots", "機器人清單"),
    ("topics", "話題"),
    ("log", "操作紀錄"),
    ("help", "使用說明"),
    ("cancel", "取消目前的操作"),
]


# ============================== 執行中的狀態 ==============================


@dataclass
class Pending:
    """業主貼了金鑰、還沒按確認的那一筆。只存在記憶體，過期就丟。"""

    token: str = field(repr=False)
    me: dict
    slot: str | None  # 要換金鑰的代號；None＝新增
    nonce: str
    expires: float


@dataclass
class Hub:
    cfg: config.ManagerConfig
    audit: AuditLog
    store: ManagerStore
    clock: Callable[[], float] = time.time
    fetch_me: Callable[[str], dict] = botctl.fetch_me  # 用候選的金鑰向 Telegram 查身分（不經過這隻機器人的出口閘門）
    fetch_webhook_url: Callable[[str], str] = botctl.fetch_webhook_url
    health: Callable[[str], dict] = supervisor.health
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    start_wait: float = START_WAIT_SECONDS
    stop_wait: float = STOP_WAIT_SECONDS
    bind_wait: float = BIND_WAIT_SECONDS
    pending: dict[int, Pending] = field(default_factory=dict)
    awaiting: dict[int, tuple[str | None, float]] = field(default_factory=dict)  # 業主 →（要換的代號, 期限）
    naming: dict[int, tuple[str | None, float]] = field(default_factory=dict)  # 業主 →（建好話題後要綁過去的代號, 期限）
    watching: dict[str, dict] = field(default_factory=dict)  # 代號 → 還沒完成的綁定要求（完成時要通知誰）
    alerted: set[str] = field(default_factory=set)  # 已經通知過「無法運作」的代號
    strangers: dict[int, float] = field(default_factory=dict)  # 非業主上次來訊的時間（只用來避免紀錄洗版）
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # 改動機器人的檔案時一次只做一件
    claimed: set[int] = field(default_factory=set)  # 用認領連結加入的業主（資料庫裡的副本）
    staff: dict | None = None  # 後台群組的設定進度（資料庫裡的副本）；None＝還沒被加進任何群組
    can_create: bool | None = None  # 最近一次查到的代管模式；None＝還沒查過，用啟動時的

    def owners(self) -> frozenset[int]:
        return self.cfg.owner_ids | frozenset(self.claimed)

    def staff_chat_id(self) -> int | None:
        return self.staff["chat_id"] if self.staff else None

    def staff_ready(self) -> bool:
        return bool(self.staff and self.staff["ready"])

    def save_staff(self, staff: dict) -> None:
        self.staff = staff
        self.store.set_staff(staff)


def _hub(context: Ctx) -> Hub:
    return context.application.bot_data["hub"]


def _is_owner(hub: Hub, update: Update) -> bool:
    user, chat = update.effective_user, update.effective_chat
    return user is not None and user.id in hub.owners() and chat is not None and chat.type == ChatType.PRIVATE


def button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=f"m:{data}")


def keyboard(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([row for row in rows if row])


def join_link(username: str, *, admin: bool = False) -> str:
    """把機器人加進群組的連結：業主點了、選群組就加進去。admin＝順便請業主給它「管理話題」權限。"""
    return f"https://t.me/{username}?startgroup" + (f"&admin={STAFF_RIGHTS}" if admin else "")


def bot_row(hub: Hub, name: str) -> dict:
    """清單與詳細資料要用的一筆：基本資料加上目前的狀況。"""
    info, health = botctl.load_info(name), hub.health(name)
    return {
        "name": name,
        # 沒有基本資料檔時（第一版放上主機的機器人就沒有），改用機器人自己回報的名稱與帳號
        "display": info.get("name") or health.get("name") or "",
        "username": info.get("username") or health.get("username") or "?",
        "bot_id": info.get("id"),
        "source": info.get("source") or "",
        "added_at": info.get("added_at"),
        "state": health["state"],
        "reason": health["reason"],
        "binding": health["binding"],
        "request": health.get("request"),
        "employee": health.get("employee"),
        "mirror": health.get("mirror"),
    }


def suggest_identity(manager_username: str, taken: set[str], taken_names: set[str] = frozenset()) -> tuple[str, str]:
    """替「一鍵建立」預先填好帳號與名稱（業主在 Telegram 的視窗裡可以改）。

    帳號沿用管理機器人帳號的開頭，後面接一個字母，例如 demo_kf_LD_bot → demo_kf_B_bot；
    管理機器人帳號沒有底線時整段沿用，例如 kfdemobot → kfdemo_A_bot（kf_ 這種短開頭在 Telegram 上多半早就被別人用掉）。
    帳號避開 taken、名稱（客服A、客服B…）避開 taken_names：業主改過帳號的機器人，名稱也不會再預填一次。
    """
    stem = manager_username[:-3].rstrip("_") if manager_username.lower().endswith("bot") else manager_username
    head = (stem.rsplit("_", 1)[0] if "_" in stem else stem)[: 32 - len("_A_bot")].rstrip("_") or "kf"
    prefix = head + "_"
    used_names = {"".join(name.split()).casefold() for name in taken_names}  # 「客服 a」也算用過「客服A」
    for letter in "ABCDEFGHJKMNPQRSTUVWXYZ":
        candidate, name = f"{prefix}{letter}_bot", f"客服{letter}"
        if candidate.lower() not in taken and name.casefold() not in used_names:
            return candidate, name
    return f"{prefix[:24]}{secrets.token_hex(2)}_bot", "客服"


def can_create(context: Ctx, hub: Hub) -> bool:
    """代管模式開了沒：用最近一次查到的；還沒查過就用啟動時的。"""
    return hub.can_create if hub.can_create is not None else bool(context.bot.bot.can_manage_bots)


async def refresh_me(context: Ctx, hub: Hub):
    """重新向 Telegram 查自己的身分。代管模式是在 @BotFather 開關的，開了之後不必重啟就會生效。"""
    try:
        me = await context.bot.get_me()
    except TelegramError:
        me = context.bot.bot
    hub.can_create = bool(me.can_manage_bots)
    return me


# ============================== 說話的出口 ==============================


async def say(bot: Bot, owner_id: int, text: str, markup: InlineKeyboardMarkup | None = None) -> Message | None:
    """私訊一位業主。送不出去（例如他還沒對這隻機器人按過開始）只記錄。"""
    try:
        return await bot.send_message(owner_id, text, reply_markup=markup)
    except TelegramError as e:
        log.warning("無法私訊業主 %s：%s", owner_id, relay._brief(e))
        return None


async def show(update: Update, context: Ctx, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """顯示一個畫面：業主是按按鈕來的就改寫那一則訊息，不是的話發一則新的。"""
    query = update.callback_query
    if query is not None:
        try:
            await query.edit_message_text(text, reply_markup=markup)
            return
        except TelegramError as e:
            if "not modified" in str(e).lower():
                return
    await say(context.bot, update.effective_user.id, text, markup)


async def leave(bot: Bot, chat_id: int) -> None:
    try:
        await bot.leave_chat(chat_id)
    except TelegramError as e:
        log.error("退出群組 %s 失敗：%s", chat_id, relay._brief(e))


# ============================== 各個畫面 ==============================

BACK_TO_MENU = [button(texts.BTN_MENU, "menu")]


def menu_view(context: Ctx, hub: Hub) -> tuple[str, InlineKeyboardMarkup]:
    missing = texts.setup_missing(can_create(context, hub), hub.staff)
    return texts.MANAGER_MENU, keyboard(
        [button(texts.setup_button(missing), "setup")] if missing else [],
        [button(texts.BTN_ADD, "add")],
        [button(texts.BTN_BOTS, "bots")],
        [button(texts.BTN_TOPICS, "topics")] if hub.staff_ready() else [],
        [button(texts.BTN_LOG, "log"), button(texts.BTN_HELP, "help")],
    )


async def setup_view(context: Ctx, hub: Hub) -> tuple[str, InlineKeyboardMarkup]:
    """開通步驟：每次都重新查一次代管模式；缺什麼就給什麼按鈕。"""
    me = await refresh_me(context, hub)
    rows = []
    if not me.can_manage_bots:
        rows.append([InlineKeyboardButton(texts.BTN_BOTFATHER, url=BOTFATHER_APP)])
    if not hub.staff_ready():
        rows.append([InlineKeyboardButton(texts.BTN_JOIN_STAFF, url=join_link(me.username, admin=True))])
    if rows:
        rows.append([button(texts.BTN_RECHECK, "setup_check")])
    return texts.setup_steps(bool(me.can_manage_bots), me.username, hub.staff), keyboard(*rows, BACK_TO_MENU)


async def add_view(context: Ctx, hub: Hub) -> tuple[str, InlineKeyboardMarkup]:
    # 代管模式是在 @BotFather 開關的，每次都重新問一次，開了之後不必重啟就會出現「一鍵建立」
    me = await refresh_me(context, hub)
    create, setup = [], []
    if me.can_manage_bots:
        # 帳號與名稱都用清單上顯示的（沒有基本資料檔的，改用機器人自己回報的）
        rows = [bot_row(hub, name) for name in botctl.slot_names()]
        taken = {str(row["username"]).lower() for row in rows} | {me.username.lower()}
        username, name = suggest_identity(me.username, taken, {row["display"] for row in rows if row["display"]})
        url = f"https://t.me/newbot/{me.username}/{username}?name={quote(name)}"
        create = [InlineKeyboardButton(texts.BTN_CREATE, url=url)]
    else:
        setup = [button(texts.BTN_SETUP, "setup")]
    return texts.add_menu(bool(me.can_manage_bots)), keyboard(create, setup, [button(texts.BTN_PASTE, "paste")], BACK_TO_MENU)


def bots_view(hub: Hub) -> tuple[str, InlineKeyboardMarkup]:
    rows = [bot_row(hub, name) for name in botctl.slot_names()]
    if not rows:
        return texts.NO_BOTS, keyboard([button(texts.BTN_ADD, "add")], BACK_TO_MENU)
    buttons = [[button(row["display"] or f"@{row['username']}", f"bot:{row['name']}")] for row in rows]
    return texts.bots_list(rows, hub.cfg.max_bots), keyboard(*buttons, [button(texts.BTN_ADD, "add")], BACK_TO_MENU)


def bot_view(hub: Hub, name: str) -> tuple[str, InlineKeyboardMarkup]:
    if name not in botctl.slot_names():
        return texts.GONE, keyboard([button(texts.BTN_BACK_LIST, "bots")])
    row = bot_row(hub, name)
    ready = hub.staff_ready()  # 後台群組設定好了：綁定、換話題都在這裡做
    # 配發連結停用時也能產生：換員工時先停用、新員工按過「開始」再重新啟用，配對就會完成
    actions = [[button(texts.BTN_REASSIGN if row["employee"] else texts.BTN_ASSIGN, f"as:{name}")]]
    if row["state"] == supervisor.DISABLED:
        actions.append([button(texts.BTN_ENABLE, f"on:{name}")])
    else:
        if ready:
            actions.append([button(texts.BTN_REBIND if row["binding"] else texts.BTN_BIND, f"bpick:{name}")])
            if row["binding"]:
                actions.append([button(texts.BTN_UNBIND, f"ub:{name}")])
            actions.append([InlineKeyboardButton(texts.add_to_group_button(row["username"]), url=join_link(row["username"]))])
        if row["source"] == "managed":
            actions.append([button(texts.BTN_REGEN, f"regen:{name}")])
        actions.append([button(texts.BTN_REPLACE, f"rep:{name}")])
        actions.append([button(texts.BTN_DISABLE, f"off:{name}")])
    copy = [] if ready else [InlineKeyboardButton(texts.BTN_COPY_BIND, copy_text=CopyTextButton(f"/bind@{row['username']}"))]
    return texts.bot_detail(row, hub.cfg.tz, ready), keyboard(copy, *actions, [button(texts.BTN_BACK_LIST, "bots")])


def log_view(hub: Hub) -> tuple[str, InlineKeyboardMarkup]:
    rows = hub.audit.recent(LOG_SHOWN)
    text = texts.audit_lines(rows, AUDIT_ACTIONS, hub.cfg.tz) if rows else texts.NO_LOG
    return text, keyboard(BACK_TO_MENU)


def after_import_markup(username: str) -> InlineKeyboardMarkup:
    return keyboard(
        [InlineKeyboardButton(texts.BTN_COPY_BIND, copy_text=CopyTextButton(f"/bind@{username}"))],
        [button(texts.BTN_BOTS, "bots")],
        BACK_TO_MENU,
    )


def imported_screen(hub: Hub, name: str, display: str, username: str, state: str | None, reason: str):
    """新增完成之後的畫面。監督群組設定好了就接著顯示這隻機器人（下一步是配發給員工，話題在員工配好時自動開）；
    還沒有就照舊教業主到話題裡輸入綁定指令。"""
    if hub.staff_ready():
        text, markup = bot_view(hub, name)
        return f"{texts.imported_ready(display, username, state, reason)}\n\n{text}", markup
    return texts.imported(display, username, state, reason), after_import_markup(username)


# ============================== 寫入金鑰（新增、換金鑰共用） ==============================


async def wait_for(hub: Hub, name: str, done: Callable[[dict], bool], timeout: float) -> dict | None:
    """每半秒看一次某隻機器人的狀況，直到 done 成立；等超過 timeout 秒就回傳 None。"""
    deadline = hub.clock() + timeout
    while True:
        info = hub.health(name)
        if done(info):
            return info
        if hub.clock() >= deadline:
            return None
        await hub.sleep(0.5)


async def apply_token(
    hub: Hub, token: str, me: dict, slot: str | None, *, action: str, actor: int | None, extra: dict
) -> tuple[dict, dict | None]:
    """把金鑰寫進系統（新增或換金鑰）、留下操作紀錄，並等行程管理把機器人開起來。

    回傳（寫入的結果, 啟動後的狀況）；狀況是 None 代表等了一陣子還沒看到結果。寫不進去會丟出 CtlError。
    """
    async with hub.lock:
        before = hub.health(slot)["pid"] if slot else None
        since = int(time.time())
        result = botctl.provision(token, me, slot, replace=slot is not None, extra=extra)
        swapped = result["replaced"] and result["old"].get("id") != me["id"]
        detail = f"@{result['username']}" + (f"（取代 @{result['old'].get('username', '?')}）" if swapped else "")
        hub.audit.record(
            action, actor_id=actor, slot=result["name"], bot_id=me["id"], detail=detail, now=int(hub.clock())
        )
        hub.alerted.discard(result["name"])
    outcome = await wait_for(
        hub,
        result["name"],
        lambda info: (info["state"] == supervisor.RUNNING and info["pid"] not in (None, before))
        or (info["state"] == supervisor.FAILED and (info["since"] or 0) >= since),
        hub.start_wait,
    )
    return result, outcome


def outcome_of(info: dict | None) -> tuple[str | None, str]:
    return (None, "") if info is None else (info["state"], info["reason"])


def identity(info: dict) -> dict:
    """由記下來的基本資料拼出「查身分」會得到的樣子（代管的機器人取金鑰時不會另外查一次）。"""
    return {"id": info["id"], "is_bot": True, "first_name": info.get("name") or "", "username": info.get("username")}


# ============================== 貼上金鑰 ==============================


async def start_paste(update: Update, context: Ctx, hub: Hub, slot: str | None = None) -> None:
    owner = update.effective_user.id
    hub.pending.pop(owner, None)
    hub.naming.pop(owner, None)
    hub.awaiting[owner] = (slot, hub.clock() + PENDING_SECONDS)
    if slot is None:
        text = texts.ASK_TOKEN
    else:
        info = botctl.load_info(slot)
        text = texts.ask_token_for(info.get("name") or "", info.get("username") or "?")
    await show(update, context, text, keyboard([button(texts.BTN_CANCEL, "cancel")]))


async def handle_token(context: Ctx, hub: Hub, owner: int, token: str, slot: str | None, deleted: bool) -> None:
    """業主貼了一把金鑰（那則訊息已經先刪掉了）：查出是哪一隻，請業主確認。"""
    note = "" if deleted else texts.TOKEN_NOT_DELETED + "\n\n"
    try:
        me = await asyncio.to_thread(hub.fetch_me, token)
    except botctl.CtlError as e:
        await say(context.bot, owner, note + texts.token_rejected(str(e)), keyboard(BACK_TO_MENU))
        return
    if me["id"] == context.bot.id:
        await say(context.bot, owner, note + texts.TOKEN_IS_MINE, keyboard(BACK_TO_MENU))
        return

    display, username = me.get("first_name") or "", me.get("username") or "?"
    existing = botctl.find_slot(me["id"])
    if slot is not None and slot not in botctl.slot_names():
        slot = None  # 等他貼金鑰的這段時間，那個代號被停用移除了
    if slot is None:
        slot = existing  # 這隻機器人已經在系統裡：改成更新它的金鑰
    elif existing is not None and existing != slot:
        other = botctl.load_info(existing)
        label = texts.bot_label(other.get("name") or "", other.get("username") or "?")
        await say(context.bot, owner, note + texts.in_other_slot(username, label), keyboard(BACK_TO_MENU))
        return
    if slot is None and len(botctl.slot_names()) >= hub.cfg.max_bots:
        await say(context.bot, owner, note + texts.limit_reached(hub.cfg.max_bots), keyboard(BACK_TO_MENU))
        return

    if slot is None:
        text = texts.confirm_import(display, username)
    elif existing == slot:
        text = texts.confirm_refresh(display, username)
    else:
        old = botctl.load_info(slot)
        text = texts.confirm_swap(old.get("name") or "", old.get("username") or "?", display, username)
    warnings = []
    hooked = await asyncio.to_thread(hub.fetch_webhook_url, token)
    if hooked:
        warnings.append(texts.used_elsewhere(username, hooked))
    if me.get("can_join_groups") is False:
        warnings.append(texts.cannot_join_groups(username))
    if warnings:
        text += "\n\n" + "\n".join(warnings)

    nonce = secrets.token_hex(4)
    hub.pending[owner] = Pending(token, me, slot, nonce, hub.clock() + PENDING_SECONDS)
    markup = keyboard([button(texts.BTN_CONFIRM, f"ok:{nonce}"), button(texts.BTN_CANCEL, "cancel")])
    await say(context.bot, owner, note + text, markup)


async def confirm_pending(update: Update, context: Ctx, hub: Hub, nonce: str) -> None:
    owner = update.effective_user.id
    pending = hub.pending.pop(owner, None)
    if pending is None or pending.nonce != nonce or pending.expires < hub.clock():
        await show(update, context, texts.PENDING_EXPIRED, keyboard(BACK_TO_MENU))
        return
    me, slot = pending.me, pending.slot
    replacing = slot is not None
    same_bot = replacing and str(me["id"]) == botctl.token_bot_id(slot)
    await show(update, context, texts.STARTING)
    try:
        result, outcome = await apply_token(
            hub,
            pending.token,
            me,
            slot,
            action="replace_token" if replacing else "import_paste",
            actor=owner,
            extra={"changed_by": owner} if replacing else {"source": "paste", "added_by": owner},
        )
    except botctl.CtlError as e:
        await show(update, context, texts.action_failed(str(e)), keyboard(BACK_TO_MENU))
        return
    display, username = result["display"], result["username"]
    state, reason = outcome_of(outcome)
    if not replacing:
        await show(update, context, *imported_screen(hub, result["name"], display, username, state, reason))
    elif same_bot:
        await show(update, context, texts.refreshed(display, username, state, reason), keyboard([button(texts.BTN_BOTS, "bots")]))
    else:
        await show(update, context, texts.swapped(display, username, state, reason), keyboard([button(texts.BTN_BOTS, "bots")]))


# ============================== 一鍵建立（Telegram 的代管功能） ==============================


async def open_access(bot: Bot, bot_id: int) -> None:
    """確認代管的機器人對所有人開放。客服機器人要讓任何用戶都能用；被設成「只限指定的人」就失去作用了。"""
    try:
        settings = await bot.get_managed_bot_access_settings(bot_id)
        if settings.is_access_restricted:
            await bot.set_managed_bot_access_settings(bot_id, is_access_restricted=False)
            log.info("機器人 %s 原本只開放給指定的人，已改成對所有人開放。", bot_id)
    except TelegramError as e:
        log.warning("無法確認機器人 %s 是否對所有人開放：%s", bot_id, relay._brief(e))


async def sync_token(bot: Bot, hub: Hub, slot: str, me: dict | None = None) -> bool:
    """向 Telegram 取代管機器人目前的金鑰；和系統裡的不一樣就換上。重複呼叫不會有副作用。回傳有沒有換。"""
    info = botctl.load_info(slot)
    try:
        token = await bot.get_managed_bot_token(info["id"])
    except (TelegramError, KeyError) as e:
        log.warning("取不到 %s 的金鑰：%s", slot, relay._brief(e))
        return False
    try:
        current = (botctl.bots_dir() / slot / botctl.TOKEN_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        current = ""
    if token == current:
        return False
    await apply_token(hub, token, me or identity(info), slot, action="token_refreshed", actor=None, extra={})
    label = (info.get("name") or "", info.get("username") or "?")
    for owner in sorted(hub.owners()):
        await say(bot, owner, texts.auto_refreshed(*label))
    return True


async def on_managed_bot(update: Update, context: Ctx) -> None:
    """Telegram 通知：有人透過這隻機器人建立了新的機器人，或代管中的機器人金鑰、擁有者有變動。"""
    hub, event = _hub(context), update.managed_bot
    creator, managed = event.user, event.bot
    me = {"id": managed.id, "is_bot": True, "first_name": managed.first_name, "username": managed.username}
    slot = botctl.find_slot(managed.id)
    if slot is not None:
        await sync_token(context.bot, hub, slot, me)  # 已經在系統裡：金鑰可能在 Telegram 端換過
        return
    if creator.id not in hub.owners():
        # 建立用的連結任何人都打得開。不是業主建立的，就不去取它的金鑰，也不回應
        log.warning("非業主 %s 透過代管連結建立了機器人 %s，不予處理。", creator.id, managed.id)
        return
    if len(botctl.slot_names()) >= hub.cfg.max_bots:
        await say(context.bot, creator.id, texts.limit_reached(hub.cfg.max_bots), keyboard(BACK_TO_MENU))
        return
    try:
        token = await context.bot.get_managed_bot_token(managed.id)
    except TelegramError as e:
        log.error("取不到新機器人 %s 的金鑰：%s", managed.id, relay._brief(e))
        await say(context.bot, creator.id, texts.action_failed(texts.MANAGED_TOKEN_FAILED), keyboard(BACK_TO_MENU))
        return
    await open_access(context.bot, managed.id)
    try:
        result, outcome = await apply_token(
            hub, token, me, None, action="import_managed", actor=creator.id,
            extra={"source": "managed", "added_by": creator.id},
        )
    except botctl.CtlError as e:
        await say(context.bot, creator.id, texts.action_failed(str(e)), keyboard(BACK_TO_MENU))
        return
    state, reason = outcome_of(outcome)
    await say(context.bot, creator.id, *imported_screen(hub, result["name"], result["display"], result["username"], state, reason))


async def regenerate(update: Update, context: Ctx, hub: Hub, name: str) -> None:
    """重新產生代管機器人的金鑰（懷疑外流時用）。

    舊金鑰一重新產生就失效，所以順序是：先讓機器人停下來（把手上的訊息處理完）→ 重新產生 → 換上 → 再啟動。
    """
    info, owner = botctl.load_info(name), update.effective_user.id
    label = (info.get("name") or "", info.get("username") or "?")
    await show(update, context, texts.STARTING)
    botctl.set_disabled(name, True)
    try:
        await wait_for(hub, name, lambda health: health["pid"] is None, hub.stop_wait)
        token = await context.bot.replace_managed_bot_token(info["id"])
    except (TelegramError, KeyError) as e:
        botctl.set_disabled(name, False)
        log.error("重新產生 %s 的金鑰失敗：%s", name, relay._brief(e))
        await show(update, context, texts.action_failed(texts.REGEN_FAILED), keyboard([button(texts.BTN_BACK_LIST, "bots")]))
        return
    try:
        async with hub.lock:
            botctl.provision(token, identity(info), name, replace=True, extra={"changed_by": owner})
            hub.audit.record(
                "regenerate_token", actor_id=owner, slot=name, bot_id=info["id"], detail=f"@{label[1]}", now=int(hub.clock())
            )
            hub.alerted.discard(name)
    finally:
        botctl.set_disabled(name, False)
    outcome = await wait_for(hub, name, lambda health: health["state"] == supervisor.RUNNING, hub.start_wait)
    text = texts.refreshed(*label, *outcome_of(outcome))
    await show(update, context, text, keyboard([button(texts.BTN_BACK_LIST, "bots")]))


# ============================== 停用、重新啟用 ==============================


async def set_enabled(update: Update, context: Ctx, hub: Hub, name: str, enabled: bool) -> None:
    info, owner = botctl.load_info(name), update.effective_user.id
    label = (info.get("name") or "", info.get("username") or "?")
    async with hub.lock:
        botctl.set_disabled(name, not enabled)
        hub.audit.record(
            "enable" if enabled else "disable",
            actor_id=owner, slot=name, bot_id=info.get("id"), detail=f"@{label[1]}", now=int(hub.clock()),
        )
        hub.alerted.discard(name)
    text = texts.enabled(*label) if enabled else texts.disabled(*label)
    await show(update, context, text, keyboard([button(texts.BTN_BACK_LIST, "bots")]))


# ============================== 認領連結：新的業主怎麼被認得 ==============================


def read_claim_code() -> str:
    """開發者用 ./botctl claim 放進 manager/ 的認領碼（已正規化）；沒有就回傳空字串。"""
    try:
        return config.normalize_code((botctl.manager_dir() / config.CLAIM_CODE_FILE).read_text(encoding="utf-8"))
    except OSError:
        return ""


async def try_claim(update: Update, context: Ctx, hub: Hub) -> bool:
    """不是業主的人用認領連結按了「開始」：認領碼對、也還沒用過，就讓他成為業主。回傳有沒有認領成功。

    認領連結長這樣：https://t.me/<管理機器人帳號>?start=<認領碼>。點開按「開始」，Telegram 會送出 /start <認領碼>。
    碼不對、用過了，都和其他陌生人一樣不回應。
    """
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if msg is None or user is None or user.is_bot or chat is None or chat.type != ChatType.PRIVATE:
        return False
    command = relay.parse_command(msg)
    if command is None or command[0] != "start" or not command[2]:
        return False
    code = read_claim_code()
    if not code or not hmac.compare_digest(config.normalize_code(command[2]).encode(), code.encode()):
        return False
    who = texts.describe_owner(user.full_name, user.username)
    if not hub.store.add_owner(user.id, user.full_name, user.username, config.code_hash(code), int(hub.clock())):
        log.warning("ID %s 用了已經用過的認領碼，不予處理。", user.id)
        return False
    hub.claimed.add(user.id)
    hub.audit.record("claim_owner", actor_id=user.id, slot=None, bot_id=None, detail=who, now=int(hub.clock()))
    log.info("ID %s 用認領連結成為業主。", user.id)
    # 用過的碼就沒用了：刪掉這裡的檔案（下次部署時本機那一份還會送上來，但已經記成用過，不會再生效）
    try:
        (botctl.manager_dir() / config.CLAIM_CODE_FILE).unlink(missing_ok=True)
    except OSError as e:
        log.warning("刪不掉用過的認領碼檔案：%s", e.strerror)
    try:
        await context.bot.set_my_commands([BotCommand(n, t) for n, t in COMMANDS], scope=BotCommandScopeChat(user.id))
    except TelegramError as e:
        log.warning("沒有替新的業主 %s 設好指令選單：%s", user.id, relay._brief(e))
    for other in sorted(hub.owners() - {user.id}):
        await say(context.bot, other, texts.new_owner_joined(who))
    text, markup = await setup_view(context, hub)
    await say(context.bot, user.id, texts.CLAIMED + "\n\n" + text, markup)
    return True


# ============================== 後台群組 ==============================


def write_staff_lock(staff: dict) -> None:
    """把設定好的後台群組寫給客服機器人看（bots/staff.json，沒有機密）。共用設定有填 STAFF_CHAT_ID 時，客服機器人以共用設定為準。"""
    data = {"chat_id": staff["chat_id"], "title": staff.get("title"), "at": int(time.time())}
    try:
        botctl.write_secret(botctl.bots_dir() / config.STAFF_FILE, json.dumps(data, ensure_ascii=False))
    except OSError as e:
        log.error("寫不了後台群組鎖定檔：%s", e.strerror)


def follow_migration(hub: Hub, old_id: int, new_id: int) -> None:
    """一般群組升級成超級群組（例如剛開啟話題）時編號會換，跟著換過去。"""
    if hub.staff is None or hub.staff["chat_id"] != old_id or old_id == new_id:
        return
    log.info("後台群組升級成超級群組，編號由 %s 換成 %s。", old_id, new_id)
    hub.store.move_topics(old_id, new_id)
    hub.save_staff(dict(hub.staff, chat_id=new_id))


async def check_staff(bot: Bot, hub: Hub) -> list[str]:
    """查後台群組設定好了沒：開了話題沒、我是不是管理員、有沒有「管理話題」權限。回傳還缺的項目（空的＝都好了）。

    暫時查不到（例如網路問題）時不改變記下的進度，回傳 ["unknown"]。
    """
    staff = hub.staff
    if staff is None:
        return []
    try:
        try:
            chat = await bot.get_chat(staff["chat_id"])
        except ChatMigrated as e:
            follow_migration(hub, staff["chat_id"], e.new_chat_id)
            chat = await bot.get_chat(hub.staff["chat_id"])
        member = await bot.get_chat_member(hub.staff["chat_id"], bot.id)
    except TelegramError as e:
        if not (isinstance(e, Forbidden) or "chat not found" in str(e).lower()):
            log.warning("查不到後台群組的狀態：%s", relay._brief(e))
            return ["unknown"]
        problems, title = ["not_member"], hub.staff.get("title")
    else:
        problems, title = [], chat.title or hub.staff.get("title")
        if chat.type != ChatType.SUPERGROUP or not chat.is_forum:
            problems.append("no_topics")
        if member.status != ChatMemberStatus.ADMINISTRATOR:
            problems.append("not_admin")
        elif not getattr(member, "can_manage_topics", False):
            problems.append("no_manage_topics")
    was_ready = hub.staff_ready()
    current = dict(hub.staff, title=title, problems=problems, ready=not problems, checked_at=int(hub.clock()))
    hub.save_staff(current)
    if current["ready"]:
        write_staff_lock(current)
        if not was_ready:
            hub.audit.record(
                "staff_group_set", actor_id=current.get("added_by"), slot=None, bot_id=None,
                detail=f"「{title or '?'}」", now=int(hub.clock()),
            )
            log.info("後台群組「%s」（%s）設定好了。", title, current["chat_id"])
    return problems


async def tell_owners(bot: Bot, hub: Hub, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    for owner in sorted(hub.owners()):
        await say(bot, owner, text, markup)


async def staff_changed(context: Ctx, hub: Hub, present: bool) -> None:
    """我在後台群組裡的身分變了（被設為管理員、權限被調整、被移出…）：重新檢查，有變化就告訴業主。"""
    title = hub.staff.get("title") or "?"
    before = hub.staff_ready()
    if not present:
        log.error("管理機器人已不在後台群組 %s。", hub.staff["chat_id"])
        hub.save_staff(dict(hub.staff, ready=False, problems=["not_member"]))
        await tell_owners(context.bot, hub, texts.staff_lost(title), keyboard([button(texts.BTN_SETUP, "setup")]))
        return
    await check_staff(context.bot, hub)
    if hub.staff_ready() and not before:
        await tell_owners(context.bot, hub, texts.staff_ready_notice(hub.staff.get("title") or title), keyboard(BACK_TO_MENU))
    elif before and not hub.staff_ready():
        await tell_owners(context.bot, hub, texts.staff_problem_notice(title), keyboard([button(texts.BTN_SETUP, "setup")]))


async def adopt_configured_staff(bot: Bot, hub: Hub) -> None:
    """共用設定指定了後台群組（STAFF_CHAT_ID）時，一啟動就直接採用它，並檢查設定好了沒。

    那個群組是開發者決定的，不必等業主把管理機器人加進去：管理機器人可能早就在群組裡了，Telegram 不會再通知一次，
    業主也不一定會（或願意）去動群組設定。已經記著的是別的群組時，以共用設定為準。
    """
    fixed = hub.cfg.staff_chat_id
    if fixed is None:
        return
    if hub.staff is not None and hub.staff["chat_id"] == fixed:
        if not hub.staff_ready():
            await check_staff(bot, hub)  # 上次還沒設定好（例如那時還不是管理員）：重新看一次
        return
    if hub.staff is not None:
        log.warning("記著的後台群組 %s 和共用設定的 STAFF_CHAT_ID 不一樣，改用共用設定的。", hub.staff["chat_id"])
    hub.save_staff({"chat_id": fixed, "title": None, "ready": False, "problems": [], "added_by": None, "at": int(hub.clock())})
    problems = await check_staff(bot, hub)
    title = hub.staff.get("title") or "?"
    if hub.staff_ready():
        log.info("依共用設定採用後台群組「%s」（%s），已經設定好。", title, fixed)
        await tell_owners(bot, hub, texts.staff_ready_notice(title), keyboard(BACK_TO_MENU))
    else:
        log.warning("依共用設定採用後台群組 %s，但還沒設定好：%s", fixed, "、".join(problems) or "?")


async def on_my_chat_member(update: Update, context: Ctx) -> None:
    """管理機器人只待在一個群組：業主把它加進去的後台群組。其他群組一律退出，不發言。"""
    hub, change = _hub(context), update.my_chat_member
    if change is None or change.chat.type == ChatType.PRIVATE:
        return
    chat, staff = change.chat, hub.staff
    present = change.new_chat_member.status not in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED)
    if staff is not None and chat.id == staff["chat_id"]:
        await staff_changed(context, hub, present)
        return
    if not present:
        return
    adder = change.from_user
    fixed = hub.cfg.staff_chat_id  # 共用設定指定了後台群組：只接受那一個
    by_owner = adder is not None and adder.id in hub.owners()
    if not by_owner or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP) or (fixed is not None and chat.id != fixed):
        log.warning("管理機器人被加進群組 %s（不是業主加的，或不是指定的後台群組），直接退出。", chat.id)
        await leave(context.bot, chat.id)
        return
    if hub.staff_ready():
        log.warning("業主把管理機器人加進另一個群組 %s；已經有後台群組了，直接退出。", chat.id)
        await leave(context.bot, chat.id)
        await say(context.bot, adder.id, texts.staff_already(staff.get("title") or "?"), keyboard(BACK_TO_MENU))
        return
    # 還沒有設定好的後台群組：業主剛把我加進來的這一個就是。上一個沒設定好的（如果有）退出
    hub.save_staff({"chat_id": chat.id, "title": chat.title, "ready": False, "problems": [], "added_by": adder.id, "at": int(hub.clock())})
    if staff is not None:
        await leave(context.bot, staff["chat_id"])
    log.info("業主 %s 把管理機器人加進群組「%s」（%s），當作後台群組。", adder.id, chat.title, chat.id)
    await check_staff(context.bot, hub)
    await say(context.bot, adder.id, *await setup_view(context, hub))


async def on_group_message(update: Update, context: Ctx) -> None:
    """群組裡的訊息：只看後台群組的話題建立、改名、關閉、重開、群組升級與有人加入這幾種系統訊息，其他一律不看、不存。"""
    hub, msg = _hub(context), update.effective_message
    if msg is None:
        return
    staff = hub.staff
    if staff is not None and msg.migrate_from_chat_id == staff["chat_id"]:
        follow_migration(hub, staff["chat_id"], msg.chat_id)
        await staff_changed(context, hub, True)
        return
    if staff is None or msg.chat_id != staff["chat_id"]:
        # 加入與退出群組由成員身分的通知決定；這裡只在後台群組已經設定好之後，才離開其他群組
        if hub.staff_ready():
            log.warning("管理機器人出現在不是後台群組的群組 %s，直接退出。", msg.chat_id)
            await leave(context.bot, msg.chat_id)
        return
    if msg.migrate_to_chat_id:
        follow_migration(hub, staff["chat_id"], msg.migrate_to_chat_id)
        await staff_changed(context, hub, True)
        return
    if msg.new_chat_members:
        if hub.staff_ready():
            await staff_members_joined(context, hub, msg.new_chat_members)
        return
    thread, now = msg.message_thread_id, int(hub.clock())
    if thread is None:
        return
    if msg.forum_topic_created:
        hub.store.add_topic(staff["chat_id"], thread, msg.forum_topic_created.name, msg.from_user.id if msg.from_user else None, now)
    elif msg.forum_topic_edited and msg.forum_topic_edited.name:
        hub.store.rename_topic(staff["chat_id"], thread, msg.forum_topic_edited.name)
    elif msg.forum_topic_closed:
        hub.store.set_topic_closed(staff["chat_id"], thread, True)
    elif msg.forum_topic_reopened:
        hub.store.set_topic_closed(staff["chat_id"], thread, False)


# ============================== 話題 ==============================


def need_setup_view() -> tuple[str, InlineKeyboardMarkup]:
    return texts.TOPICS_NEED_SETUP, keyboard([button(texts.BTN_SETUP, "setup")], BACK_TO_MENU)


def topics_view(hub: Hub) -> tuple[str, InlineKeyboardMarkup]:
    if not hub.staff_ready():
        return need_setup_view()
    chat_id = hub.staff["chat_id"]
    bound: dict[int, list[str]] = {}
    for name in botctl.slot_names():
        row = bot_row(hub, name)
        binding = row["binding"] or {}
        if binding.get("chat_id") == chat_id:
            bound.setdefault(binding.get("thread_id"), []).append(row["display"] or f"@{row['username']}")
    text = texts.topics_list(hub.staff.get("title") or "?", hub.store.topics(chat_id), bound)
    return text, keyboard([button(texts.BTN_NEW_TOPIC, "tnew")], BACK_TO_MENU)


async def start_naming(update: Update, context: Ctx, hub: Hub, slot: str | None = None) -> None:
    """請業主輸入新話題的名稱；slot 有給的話，建好之後接著把那隻機器人綁過去。"""
    owner = update.effective_user.id
    hub.awaiting.pop(owner, None)
    hub.pending.pop(owner, None)
    hub.naming[owner] = (slot, hub.clock() + NAME_SECONDS)
    await show(update, context, texts.ASK_TOPIC_NAME, keyboard([button(texts.BTN_CANCEL, "cancel")]))


async def create_topic(update: Update, context: Ctx, hub: Hub, name: str, slot: str | None) -> None:
    """在後台群組建立一個話題；slot 有給的話，建好之後接著把那隻機器人綁過去。"""
    owner = update.effective_user.id
    if not hub.staff_ready():
        await show(update, context, *need_setup_view())
        return
    name = name.strip()
    if not 1 <= len(name) <= TOPIC_NAME_MAX:
        hub.naming[owner] = (slot, hub.clock() + NAME_SECONDS)
        await show(update, context, texts.TOPIC_NAME_BAD, keyboard([button(texts.BTN_CANCEL, "cancel")]))
        return
    chat_id = hub.staff["chat_id"]
    try:
        topic = await context.bot.create_forum_topic(chat_id, name)
    except TelegramError as e:
        log.error("建立話題失敗：%s", relay._brief(e))
        await show(update, context, texts.topic_failed(f"Telegram 回應：{e}"), keyboard([button(texts.BTN_TOPICS, "topics")], BACK_TO_MENU))
        return
    hub.store.add_topic(chat_id, topic.message_thread_id, topic.name, owner, int(hub.clock()))
    hub.audit.record("create_topic", actor_id=owner, slot=slot, bot_id=None, detail=f"「{topic.name}」", now=int(hub.clock()))
    if slot is not None and slot in botctl.slot_names():
        await request_bind(update, context, hub, slot, topic.message_thread_id, topic.name)
        return
    await show(update, context, texts.topic_created(topic.name), keyboard([button(texts.BTN_TOPICS, "topics")], BACK_TO_MENU))


# ============================== 從這裡綁定、換話題、解除綁定 ==============================
#
# 管理機器人不能替客服機器人在話題裡發言，所以只把要求寫進 bots/<代號>/bind_request.json，
# 由客服機器人自己套用（它要先在那個話題發得出確認訊息才算數），再看它的近況檔回報結果。


def write_request(name: str, request: dict) -> None:
    botctl.write_secret(botctl.bots_dir() / name / config.REQUEST_FILE, json.dumps(request, ensure_ascii=False))


def bound_to(info: dict | None, chat_id: int, thread_id: int) -> bool:
    binding = (info or {}).get("binding") or {}
    return binding.get("chat_id") == chat_id and binding.get("thread_id") == thread_id


def request_status(info: dict | None, nonce: str) -> str:
    """客服機器人回報的、這一次要求的處理結果（waiting／done／failed）；還沒處理過就是空字串。"""
    note = (info or {}).get("request") or {}
    if note.get("nonce") != nonce:
        return ""
    return note.get("status") or ""


def request_reason(info: dict | None) -> str:
    return ((info or {}).get("request") or {}).get("reason") or ""


def bind_pick_view(hub: Hub, name: str, header: str = "") -> tuple[str, InlineKeyboardMarkup]:
    """選話題的畫面：列出知道的話題（沒關閉的），另外可以直接新建一個。"""
    if name not in botctl.slot_names():
        return texts.GONE, keyboard([button(texts.BTN_BACK_LIST, "bots")])
    if not hub.staff_ready():
        return need_setup_view()
    row = bot_row(hub, name)
    chat_id = hub.staff["chat_id"]
    binding = row["binding"] or {}
    current = binding.get("thread_id") if binding.get("chat_id") == chat_id else None
    topics = [topic for topic in hub.store.topics(chat_id) if not topic["closed"]][:TOPICS_SHOWN]
    rows = [
        [button(("✅ " if topic["thread_id"] == current else "🧵 ") + topic["name"], f"bt:{name}:{topic['thread_id']}")]
        for topic in topics
    ]
    rows.append([button(texts.new_topic_button(row["display"] or row["username"]), f"btn:{name}")])
    rows.append([button(texts.BTN_NEW_TOPIC_CUSTOM, f"btname:{name}")])
    rows.append([button(texts.BTN_CANCEL, f"bot:{name}")])
    text = texts.bind_pick(texts.bot_label(row["display"], row["username"]), bool(topics))
    return (f"{header}\n\n{text}" if header else text), keyboard(*rows)


def send_bind_request(hub: Hub, name: str, row: dict, thread_id: int, topic_name: str, by: int | None) -> str:
    """寫下「綁到監督群組的這個話題」的要求並留下操作紀錄，回傳這一次的記號。by 是 None＝系統自己決定的（配好員工時）。

    寫不進去會丟出 OSError。
    """
    staff, nonce = hub.staff, secrets.token_hex(4)
    request = {
        "action": "bind",
        "chat_id": staff["chat_id"],
        "thread_id": thread_id,
        "chat_title": staff.get("title"),
        "topic_name": topic_name,
        "by": by,
        "nonce": nonce,
        "at": int(hub.clock()),
    }
    write_request(name, request)
    hub.audit.record(
        "bind_request", actor_id=by, slot=name, bot_id=row["bot_id"], detail=f"@{row['username']} → 「{topic_name}」", now=int(hub.clock())
    )
    return nonce


async def request_bind(update: Update, context: Ctx, hub: Hub, name: str, thread_id: int, topic_name: str) -> None:
    owner, chat_id = update.effective_user.id, hub.staff["chat_id"]
    row = bot_row(hub, name)
    label, username = texts.bot_label(row["display"], row["username"]), row["username"]
    try:
        nonce = send_bind_request(hub, name, row, thread_id, topic_name, owner)
    except OSError as e:
        await show(update, context, texts.action_failed(e.strerror or "寫不了檔案"), keyboard([button(texts.BTN_BACK_LIST, "bots")]))
        return
    await show(update, context, texts.BINDING)
    outcome = await wait_for(
        hub, name, lambda info: bound_to(info, chat_id, thread_id) or request_status(info, nonce) in ("waiting", "failed"), hub.bind_wait
    )
    back = [button(texts.BTN_BOTS, "bots")]
    if bound_to(outcome, chat_id, thread_id):
        hub.watching.pop(name, None)
        await show(update, context, texts.bind_done(label, topic_name), keyboard(back, BACK_TO_MENU))
        return
    if request_status(outcome, nonce) == "failed":
        hub.watching.pop(name, None)
        await show(update, context, texts.bind_failed(label, request_reason(outcome)), keyboard([button(texts.BTN_REBIND, f"bpick:{name}")], back))
        return
    # 還在等（多半是還沒被加進後台群組）：定時查看會在完成時通知業主
    hub.watching[name] = {"owner": owner, "nonce": nonce, "action": "bind", "chat_id": chat_id, "thread_id": thread_id, "topic": topic_name}
    add = [InlineKeyboardButton(texts.add_to_group_button(username), url=join_link(username))]
    text = texts.bind_waiting(label, username) if request_status(outcome, nonce) == "waiting" else texts.bind_later(label)
    await show(update, context, text, keyboard(add, back))


async def request_unbind(update: Update, context: Ctx, hub: Hub, name: str) -> None:
    owner = update.effective_user.id
    row = bot_row(hub, name)
    label = texts.bot_label(row["display"], row["username"])
    nonce = secrets.token_hex(4)
    try:
        write_request(name, {"action": "unbind", "by": owner, "nonce": nonce, "at": int(hub.clock())})
    except OSError as e:
        await show(update, context, texts.action_failed(e.strerror or "寫不了檔案"), keyboard([button(texts.BTN_BACK_LIST, "bots")]))
        return
    hub.audit.record("unbind_request", actor_id=owner, slot=name, bot_id=row["bot_id"], detail=f"@{row['username']}", now=int(hub.clock()))
    await show(update, context, texts.UNBINDING)
    outcome = await wait_for(hub, name, lambda info: not info.get("binding") or request_status(info, nonce) == "failed", hub.bind_wait)
    back = keyboard([button(texts.BTN_BOTS, "bots")], BACK_TO_MENU)
    if outcome is not None and not outcome.get("binding"):
        hub.watching.pop(name, None)
        await show(update, context, texts.unbind_done(label), back)
        return
    hub.watching[name] = {"owner": owner, "nonce": nonce, "action": "unbind"}
    await show(update, context, texts.unbind_later(label), back)


async def check_requests(app: Application) -> None:
    """還沒完成的綁定要求：客服機器人回報完成或失敗時，通知當初操作的業主（系統自己發的要求就通知每一位業主）。"""
    hub: Hub = app.bot_data["hub"]
    for name, watch in list(hub.watching.items()):
        if name not in botctl.slot_names():
            del hub.watching[name]
            continue
        info, row = hub.health(name), bot_row(hub, name)
        label = texts.bot_label(row["display"], row["username"])
        status = request_status(info, watch["nonce"])
        if watch["action"] == "bind" and bound_to(info, watch["chat_id"], watch["thread_id"]):
            text = texts.bind_done(label, watch["topic"])
        elif watch["action"] == "unbind" and not info.get("binding"):
            text = texts.unbind_done(label)
        elif status == "failed":
            text = texts.bind_failed(label, request_reason(info))
        else:
            continue
        del hub.watching[name]
        if watch["owner"] is None:
            await tell_owners(app.bot, hub, text, keyboard([button(texts.BTN_BOTS, "bots")]))
        else:
            await say(app.bot, watch["owner"], text, keyboard([button(texts.BTN_BOTS, "bots")]))


# ============================== 配發給員工、換員工 ==============================
#
# 管理機器人不能替客服機器人跟員工說話，所以只把一次性的配對碼寫進 bots/<代號>/assign_code，
# 由客服機器人在員工按「開始」時比對（見 bot.py 的 try_assign）。員工配好之後，客服機器人在近況檔回報 employee，
# 定時查看（check_employees）看到換了人，就替他在監督群組開話題、綁過去，並通知業主。


def assign_link(username: str, code: str) -> str:
    return f"https://t.me/{username}?start={code.replace('-', '')}"


async def issue_assign_link(update: Update, context: Ctx, hub: Hub, name: str) -> None:
    """產生配發（或換員工）的一次性連結。再產生一條，前一條就作廢（檔案被蓋掉）。"""
    owner = update.effective_user.id
    row = bot_row(hub, name)
    label, username = texts.bot_label(row["display"], row["username"]), row["username"]
    back = [button(texts.BTN_BACK_BOT, f"bot:{name}")]
    if username == "?":
        await show(update, context, texts.action_failed("還不知道這隻機器人的帳號，請等它上線後再試"), keyboard(back))
        return
    code = botctl.new_code()
    async with hub.lock:
        try:
            botctl.write_secret(botctl.bots_dir() / name / config.ASSIGN_CODE_FILE, code)
        except OSError as e:
            await show(update, context, texts.action_failed(e.strerror or "寫不了檔案"), keyboard(back))
            return
        hub.audit.record(
            "assign_link", actor_id=owner, slot=name, bot_id=row["bot_id"],
            detail=f"@{username}" + ("（換員工）" if row["employee"] else ""), now=int(hub.clock()),
        )
    link = assign_link(username, code)
    current = texts.describe_employee(row["employee"]) if row["employee"] else None
    copy = [InlineKeyboardButton(texts.BTN_COPY_LINK, copy_text=CopyTextButton(link))]
    await show(update, context, texts.assign_link(label, link, current), keyboard(copy, back))


async def open_employee_topic(bot: Bot, hub: Hub, name: str, row: dict, employee: dict) -> str:
    """在監督群組替新員工開一個話題並綁過去；回傳給業主看的說明（開好了、或為什麼沒開）。"""
    topic_name = texts.employee_topic_name(employee.get("name"), row["username"])
    chat_id = hub.staff["chat_id"]
    try:
        topic = await bot.create_forum_topic(chat_id, topic_name)
    except TelegramError as e:
        log.error("替 %s 的新員工開話題失敗：%s", name, relay._brief(e))
        return texts.EMPLOYEE_TOPIC_FAILED
    now = int(hub.clock())
    hub.store.add_topic(chat_id, topic.message_thread_id, topic.name, None, now)
    hub.audit.record("create_topic", actor_id=None, slot=name, bot_id=None, detail=f"「{topic.name}」", now=now)
    try:
        nonce = send_bind_request(hub, name, row, topic.message_thread_id, topic.name, None)
    except OSError as e:
        log.error("寫不了 %s 的綁定要求：%s", name, e.strerror)
        return texts.EMPLOYEE_TOPIC_FAILED
    # 客服機器人套用之後（它要先在話題發得出確認訊息），定時查看會通知每一位業主
    hub.watching[name] = {
        "owner": None, "nonce": nonce, "action": "bind", "chat_id": chat_id, "thread_id": topic.message_thread_id, "topic": topic.name,
    }
    return texts.employee_topic_opened(topic.name)


async def employee_arrived(bot: Bot, hub: Hub, name: str, employee: dict, replaced: bool) -> None:
    row = bot_row(hub, name)
    label, who = texts.bot_label(row["display"], row["username"]), texts.describe_employee(employee)
    hub.audit.record("employee_assigned", actor_id=None, slot=name, bot_id=row["bot_id"], detail=f"@{row['username']} → {who}", now=int(hub.clock()))
    log.info("%s 配給了員工 %s%s。", name, employee.get("user_id"), "（換人）" if replaced else "")
    if not hub.staff_ready():
        where = texts.EMPLOYEE_TOPIC_NOT_READY
    elif row["binding"] and not replaced:
        where = texts.EMPLOYEE_TOPIC_SAME
    else:
        # 第一次配發、還沒綁定話題，或換了員工：一位員工一個話題（舊員工的話題留著）
        where = await open_employee_topic(bot, hub, name, row, employee)
    await tell_owners(bot, hub, texts.employee_assigned(label, who, replaced, where), keyboard([button(texts.BTN_BOTS, "bots")]))


async def check_employees(app: Application) -> None:
    """各機器人回報的員工和上次看到的不一樣（新員工用配對連結按了開始）：開話題、通知業主。

    第一次看到某隻機器人時：已經有員工而且綁好話題的，只記下來（是管理機器人開始看之前就配好的）；
    有員工但還沒綁定的，當作剛配好。近況檔暫時讀不到員工（例如機器人重啟中）時不當作換人。
    """
    hub: Hub = app.bot_data["hub"]
    for name in botctl.slot_names():
        info = hub.health(name)
        employee = info.get("employee") or None
        user_id = employee.get("user_id") if employee else None
        seen, known = hub.store.known_employee(name)
        if (seen and known == user_id) or (seen and user_id is None):
            continue
        hub.store.set_known_employee(name, user_id, int(hub.clock()))
        if user_id is None or (not seen and info.get("binding")):
            continue
        await employee_arrived(app.bot, hub, name, employee, replaced=known is not None)


# ============================== 有人加入監督群組 ==============================


async def staff_members_joined(context: Ctx, hub: Hub, members) -> None:
    """有人加入監督群組時私訊每一位業主。業主、管理機器人自己和這套系統的客服機器人不通知；
    員工被加進去最嚴重（他就知道有人在看），另外用警告的說法。"""
    title = hub.staff.get("title") or "?"
    slots = botctl.slot_names()
    ours = {botctl.load_info(name).get("id") for name in slots} | {context.bot.id}
    employees = {}
    for name in slots:
        employee = hub.health(name).get("employee") or {}
        if employee.get("user_id") is not None:
            employees[employee["user_id"]] = name
    for member in members:
        if member.id in ours or member.id in hub.owners():
            continue
        who = texts.describe_employee({"name": member.full_name, "username": member.username, "user_id": member.id})
        if member.is_bot:
            text = texts.staff_joined_bot(who, title)
        elif member.id in employees:
            row = bot_row(hub, employees[member.id])
            text = texts.staff_joined_employee(who, title, texts.bot_label(row["display"], row["username"]))
        else:
            text = texts.staff_joined(who, title)
        hub.audit.record(
            "staff_joined", actor_id=None, slot=employees.get(member.id), bot_id=None,
            detail=who + ("（員工）" if member.id in employees else ""), now=int(hub.clock()),
        )
        log.warning("ID %s 加入了監督群組。", member.id)
        await tell_owners(context.bot, hub, text, keyboard(BACK_TO_MENU))


# ============================== 收到業主的訊息與按鈕 ==============================


async def on_private_message(update: Update, context: Ctx) -> None:
    hub, msg = _hub(context), update.effective_message
    if msg is None:
        return
    if not _is_owner(hub, update):
        if not await try_claim(update, context, hub):
            note_stranger(hub, update)
        return
    owner = update.effective_user.id
    found = config.TOKEN_PATTERN.search(msg.text or msg.caption or "")
    if found:
        # 不論現在在做什麼，只要訊息裡有金鑰就先刪掉，再處理
        try:
            deleted = bool(await context.bot.delete_message(msg.chat_id, msg.message_id))
        except TelegramError as e:
            log.warning("刪不掉業主貼的金鑰訊息：%s", relay._brief(e))
            deleted = False
        hub.naming.pop(owner, None)
        slot, expires = hub.awaiting.pop(owner, (None, 0.0))
        await handle_token(context, hub, owner, found.group(0), slot if expires >= hub.clock() else None, deleted)
        return

    command = relay.parse_command(msg)
    name = command[0] if command else ""
    if name == "add":
        await show(update, context, *await add_view(context, hub))
    elif name == "bots":
        await show(update, context, *bots_view(hub))
    elif name == "topics":
        await show(update, context, *topics_view(hub))
    elif name == "setup":
        await show(update, context, *await setup_view(context, hub))
    elif name == "log":
        await show(update, context, *log_view(hub))
    elif name == "help":
        await show(update, context, texts.MANAGER_HELP, keyboard(BACK_TO_MENU))
    elif name == "cancel":
        hub.awaiting.pop(owner, None)
        hub.pending.pop(owner, None)
        hub.naming.pop(owner, None)
        await show(update, context, texts.CANCELLED, keyboard(BACK_TO_MENU))
    elif not name and hub.naming.get(owner, (None, 0.0))[1] >= hub.clock():
        slot, _ = hub.naming.pop(owner)
        await create_topic(update, context, hub, msg.text or "", slot)
    elif not name and hub.awaiting.get(owner, (None, 0.0))[1] >= hub.clock():
        await show(update, context, texts.NOT_A_TOKEN, keyboard([button(texts.BTN_CANCEL, "cancel")]))
    else:
        await show(update, context, *menu_view(context, hub))


# 帶著代號的按鈕：代號已經不在系統裡時，一律回「找不到」
SLOT_ACTIONS = frozenset({"bot", "as", "rep", "regen", "regen_ok", "off", "off_ok", "on", "bpick", "bt", "btn", "btname", "ub", "ub_ok"})


async def on_button(update: Update, context: Ctx) -> None:
    hub, query = _hub(context), update.callback_query
    if not _is_owner(hub, update):
        note_stranger(hub, update)
        return
    await query.answer()
    owner = update.effective_user.id
    action, _, arg = query.data[2:].partition(":")
    slot, _, extra = arg.partition(":")  # 選話題的按鈕是「代號:話題編號」
    if action in SLOT_ACTIONS and slot not in botctl.slot_names():
        await show(update, context, texts.GONE, keyboard([button(texts.BTN_BACK_LIST, "bots")]))
        return
    info = botctl.load_info(slot) if slot else {}
    label = (info.get("name") or "", info.get("username") or "?")
    back = [button(texts.BTN_CANCEL, f"bot:{slot}")]

    if action == "menu":
        await show(update, context, *menu_view(context, hub))
    elif action == "setup":
        await show(update, context, *await setup_view(context, hub))
    elif action == "setup_check":
        await check_staff(context.bot, hub)
        await show(update, context, *await setup_view(context, hub))
    elif action == "add":
        await show(update, context, *await add_view(context, hub))
    elif action == "paste":
        await start_paste(update, context, hub)
    elif action == "bots":
        await show(update, context, *bots_view(hub))
    elif action == "bot":
        await show(update, context, *bot_view(hub, slot))
    elif action == "topics":
        await show(update, context, *topics_view(hub))
    elif action == "tnew":
        if hub.staff_ready():
            await start_naming(update, context, hub)
        else:
            await show(update, context, *need_setup_view())
    elif action == "log":
        await show(update, context, *log_view(hub))
    elif action == "help":
        await show(update, context, texts.MANAGER_HELP, keyboard(BACK_TO_MENU))
    elif action == "cancel":
        hub.awaiting.pop(owner, None)
        hub.pending.pop(owner, None)
        hub.naming.pop(owner, None)
        await show(update, context, texts.CANCELLED, keyboard(BACK_TO_MENU))
    elif action == "ok":
        await confirm_pending(update, context, hub, arg)
    elif action == "as":
        await issue_assign_link(update, context, hub, slot)
    elif action == "rep":
        await start_paste(update, context, hub, slot)
    elif action == "regen":
        await show(update, context, texts.confirm_regen(*label), keyboard([button(texts.BTN_CONFIRM, f"regen_ok:{slot}")], back))
    elif action == "regen_ok":
        await regenerate(update, context, hub, slot)
    elif action == "off":
        await show(update, context, texts.confirm_disable(*label), keyboard([button(texts.BTN_CONFIRM, f"off_ok:{slot}")], back))
    elif action == "off_ok":
        await set_enabled(update, context, hub, slot, False)
    elif action == "on":
        await set_enabled(update, context, hub, slot, True)
    elif action == "bpick":
        await show(update, context, *bind_pick_view(hub, slot))
    elif action == "bt":
        topic = hub.store.get_topic(hub.staff_chat_id(), int(extra)) if hub.staff_ready() and extra.isdigit() else None
        if topic is None or topic["closed"]:
            await show(update, context, *bind_pick_view(hub, slot))  # 話題不見了或已關閉：重新選
        else:
            await request_bind(update, context, hub, slot, topic["thread_id"], topic["name"])
    elif action == "btn":
        await create_topic(update, context, hub, label[0] or label[1], slot)
    elif action == "btname":
        await start_naming(update, context, hub, slot)
    elif action == "ub":
        binding = hub.health(slot)["binding"] or {}
        topic = binding.get("topic_name") or str(binding.get("thread_id") or "?")
        await show(update, context, texts.confirm_unbind(texts.bot_label(*label), topic), keyboard([button(texts.BTN_CONFIRM, f"ub_ok:{slot}")], back))
    elif action == "ub_ok":
        await request_unbind(update, context, hub, slot)
    else:
        await show(update, context, *menu_view(context, hub))


def note_stranger(hub: Hub, update: Update) -> None:
    """不是業主的人來訊：不回應，只在紀錄留一行（同一個人一小時最多一行），方便開發者查出是誰在試。"""
    user = update.effective_user
    if user is None:
        return
    now = hub.clock()
    if now - hub.strangers.get(user.id, 0.0) >= 3600:
        if len(hub.strangers) > 1000:
            hub.strangers.clear()
        hub.strangers[user.id] = now
        log.info("不是業主的人（ID %s）傳訊息給管理機器人，不予回應。", user.id)


# ============================== 定時查看各機器人的狀態 ==============================


async def check_bots(app: Application) -> None:
    """有機器人從正常變成無法運作時通知業主（每一次故障只通知一次）。

    代管的機器人若是金鑰被拒，先試著向 Telegram 取新的金鑰：可能只是金鑰在 Telegram 端換過。
    """
    hub: Hub = app.bot_data["hub"]
    names = botctl.slot_names(include_disabled=False)
    for name in names:
        health = hub.health(name)
        if health["state"] != supervisor.FAILED:
            if health["state"] == supervisor.RUNNING:
                hub.alerted.discard(name)
            continue
        if name in hub.alerted:
            continue
        info = botctl.load_info(name)
        if info.get("source") == "managed" and health["last_exit"] == relay.EXIT_TOKEN_REJECTED:
            if await sync_token(app.bot, hub, name):
                continue
        hub.alerted.add(name)
        hub.audit.record(
            "alert_failed", actor_id=None, slot=name, bot_id=info.get("id"),
            detail=f"@{info.get('username', '?')}：{health['reason']}", now=int(hub.clock()),
        )
        text = texts.alert_failed(info.get("name") or "", info.get("username") or "?", health["reason"])
        await tell_owners(app.bot, hub, text, keyboard([button(texts.BTN_BOTS, "bots")]))
    hub.alerted &= set(names)


async def watch(app: Application, interval: float = WATCH_SECONDS) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await check_bots(app)
            await check_employees(app)
            await check_requests(app)
        except Exception:
            log.exception("查看機器人狀態時出錯")


# ============================== 組裝與啟動 ==============================


def state_path() -> Path:
    return botctl.manager_dir() / STATE_FILE


async def _post_init(app: Application) -> None:
    hub: Hub = app.bot_data["hub"]
    commands = [BotCommand(name, text) for name, text in COMMANDS]
    for owner in sorted(hub.owners()):
        try:
            await app.bot.set_my_commands(commands, scope=BotCommandScopeChat(owner))
        except TelegramError as e:
            # 業主還沒對這隻機器人按過「開始」時會失敗，不影響運作
            log.warning("沒有替業主 %s 設好指令選單（他可能還沒按過開始）：%s", owner, relay._brief(e))
    await adopt_configured_staff(app.bot, hub)
    if not hub.owners():
        log.warning(
            "還沒有業主（共用設定的 OWNER_IDS 是空的，也還沒有人用認領連結加入）：管理機器人不會回應任何人。"
            "要讓業主加入，請在本機執行 ./botctl claim 產生認領連結。"
        )
    state = {
        "at": int(time.time()),
        "bot_id": app.bot.id,
        "username": app.bot.username,
        "owners": len(hub.owners()),
        "can_manage_bots": bool(app.bot.bot.can_manage_bots),
        "staff_ready": hub.staff_ready(),
    }
    try:
        botctl.write_secret(state_path(), json.dumps(state, ensure_ascii=False))
    except OSError as e:
        log.error("寫不了近況檔：%s", e.strerror)
    log.info(
        "管理機器人 @%s 已就緒：業主 %d 位、機器人上限 %d、一鍵建立%s、後台群組%s。",
        app.bot.username, len(hub.owners()), hub.cfg.max_bots,
        "已開啟" if app.bot.bot.can_manage_bots else "未開啟",
        "已設定" if hub.staff_ready() else "未設定",
    )
    app.bot_data["tasks"] = [asyncio.create_task(watch(app)), asyncio.create_task(relay.watchdog(app))]


async def _post_stop(app: Application) -> None:
    for task in app.bot_data.pop("tasks", []):
        task.cancel()


async def _post_shutdown(app: Application) -> None:
    hub: Hub = app.bot_data["hub"]
    hub.audit.close()
    hub.store.close()


def build_application(
    cfg: config.ManagerConfig,
    audit: AuditLog,
    *,
    request: BaseRequest | None = None,
    rate_limit: bool = True,
    store: ManagerStore | None = None,
    **overrides,
) -> Application:
    """overrides 可以換掉 Hub 的任何一項（測試時換成假的時鐘、假的查身分、假的狀態來源）。"""
    store = store if store is not None else ManagerStore(":memory:")
    hub = Hub(cfg=cfg, audit=audit, store=store, **overrides)
    hub.claimed = store.claimed_owner_ids()
    hub.staff = store.get_staff()
    inner = request if request is not None else HTTPXRequest(connection_pool_size=8)
    guard = GuardedRequest(
        inner,
        lambda endpoint, params: check_manager_outbound(
            endpoint, params, hub.owners(), hub.staff_chat_id(), hub.staff_ready(), cfg.bot_id
        ),
    )
    builder = (
        ApplicationBuilder()
        .token(cfg.bot_token)
        .request(guard)
        .job_queue(None)
        .post_init(_post_init)
        .post_stop(_post_stop)
        .post_shutdown(_post_shutdown)
    )
    if rate_limit:
        builder = builder.rate_limiter(relay.RelayRateLimiter(max_retries=3))
    app = builder.build()
    app.bot_data.update(hub=hub, guard=guard)

    private = filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE
    groups = filters.ChatType.GROUPS & filters.UpdateType.MESSAGE
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^m:"))
    app.add_handler(ManagedBotUpdatedHandler(on_managed_bot))
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    # 「某人建立了由我代管的機器人」那一則系統訊息不必處理（上面的通知已經處理過了）
    app.add_handler(MessageHandler(private & ~filters.StatusUpdate.ALL, on_private_message))
    app.add_handler(MessageHandler(groups, on_group_message))
    app.add_error_handler(relay.on_error)
    return app


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if "--status" in args:
        state = supervisor.read_json(state_path())
        if not state:
            raise relay.fail("管理機器人還沒連上 Telegram。", 1)
        staff = "，後台群組已設定" if state.get("staff_ready") else ""
        print(f"管理機器人 @{state.get('username')} 已就緒（業主 {state.get('owners')} 位{staff}）。")
        return
    try:
        cfg = config.load_manager(botctl.manager_dir(), Path(os.environ.get("SHARED_ENV", "shared.env")))
    except config.ConfigError as e:
        raise relay.fail(f"設定錯誤：{e}", relay.EXIT_CONFIG) from None
    relay.setup_logging(cfg.bot_token, cfg.tz, "manager")
    for warning in config.permission_warnings(botctl.manager_dir() / config.TOKEN_FILE):
        log.warning(warning)
    state_path().unlink(missing_ok=True)  # 上一次留下的近況不算數，等這一次真的連上才重寫
    app = build_application(cfg, AuditLog(cfg.db_path), store=ManagerStore(cfg.db_path))
    log.info("管理機器人啟動中。")
    try:
        app.run_polling(allowed_updates=ALLOWED_UPDATES)
    except InvalidToken:
        raise relay.fail(relay.EXIT_TEXT[relay.EXIT_TOKEN_REJECTED], relay.EXIT_TOKEN_REJECTED) from None
    code = app.bot_data.get("exit_code")
    if code:
        raise relay.fail(relay.EXIT_TEXT[code], code)


if __name__ == "__main__":
    main()
