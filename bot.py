"""客服中轉機器人主程式（客服中轉監督版：員工在自己和機器人的私訊裡收發）。

上行：客戶（程式裡叫 user，用戶）私訊機器人 → 機器人把訊息轉發到配發到的那位員工的私訊。
下行：員工在私訊裡對客戶的訊息按「回覆」→ 機器人把內容複製給那位客戶。
客戶只看得到機器人，看不到員工的個人帳號。

配發給員工：一次性的配對碼放在 bots/<代號>/assign_code，做成連結 https://t.me/<機器人帳號>?start=<配對碼>；
第一個用它按「開始」的人就是這隻機器人的員工。換人時用新的配對碼，原本的員工之後傳的訊息不轉給任何人。

綁定的話題（監督群組裡這位員工的話題）是「對話的副本送到哪裡」：客戶傳進來的、員工說出去的每一則，
都另外送一份過去（見「監督群組的副本」那一段）。那個話題只看不回，那裡的話不會送給員工或客戶。
員工那一端不可以露出這件事的任何痕跡（文案見 texts.py「給員工看的」）。

啟動方式：
    python bot.py 代號              讀 bots/<代號>/ 裡的金鑰與資料（本機）
    BOT_DIR=/app/slot python bot.py  由環境變數指定資料夾（容器內）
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
import traceback
import warnings
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from telegram import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyParameters,
    Update,
    User,
)
from telegram.constants import ChatID, ChatMemberStatus, ChatType
from telegram.error import BadRequest, Conflict, Forbidden, InvalidToken, NetworkError, RetryAfter, TelegramError
from telegram.ext import (
    AIORateLimiter,
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    ChatMemberHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.request import BaseRequest, HTTPXRequest

import config
import texts
from db import DB, EDIT, IN, NEW, NOTE, OUT, VIA_REPLY
from guard import GuardedRequest, OutboundBlocked, Target, check_outbound

log = logging.getLogger("bot")
Ctx = ContextTypes.DEFAULT_TYPE

ALLOWED_UPDATES = ["message", "edited_message", "callback_query", "my_chat_member"]

VERIFY_EMOJI = ["🍎", "🚗", "🐶", "⭐", "🎵", "🌙", "🔑", "🐟", "🌳", "⚽", "☂", "🎈"]
VERIFY_CHOICES = 8  # 一題給幾個按鈕（亂點一次猜中的機率是八分之一）
VERIFY_ROW = 4  # 一排放幾個按鈕
VERIFY_MAX_FAILS = 3  # 連錯幾次就暫時鎖定
VERIFY_LOCK_SECONDS = 600
VERIFY_HOLD_LIMIT = 10  # 驗證通過前最多暫留幾則訊息的編號（只留編號不留內容；10 則剛好是一組相簿）
VERIFY_REPROMPT_SECONDS = 60  # 題目發出後這段時間內不重複發
VERIFY_FORGET_SECONDS = 3600  # 出題後這麼久都沒作答，就不再記著這一題
ALBUM_TTL_SECONDS = 60  # 員工一次回覆多張圖時，後面幾張沿用第一張的對象，這段時間內有效
BLOCKLIST_SHOWN = 50
WATCHDOG_SECONDS = 300  # 每隔多久確認一次金鑰還有效
REQUEST_SCAN_SECONDS = 2.0  # 多久看一次管理機器人有沒有轉交綁定要求
REQUEST_RETRY_SECONDS = 60.0  # 還沒被加進後台群組時，多久再試一次（被加進去的那一刻也會馬上試）
MIRROR_SEND_INTERVAL = 3.2  # 副本兩次送進監督群組之間至少隔幾秒：Telegram 限制每隻機器人對同一個群組每分鐘約 20 則，這裡保守一點
MIRROR_SCAN_SECONDS = 10.0  # 沒有新的副本要送時，多久再看一次待送清單
MIRROR_RETRY_SECONDS = 60.0  # 監督群組送不進去（被移出群組、話題關了、連線問題）時，多久再試
MIRROR_MAX_ATTEMPTS = 5  # 同一筆因為它自己的問題一直送不進去，試這麼多次就放棄，免得卡住後面的（內容仍在對話紀錄裡）

# 啟動完成時會寫進紀錄的話：綁定（兩句其中之一）與員工（兩句其中之一），看紀錄就知道機器人起來了沒
READY_BOUND = "綁定於"
READY_UNBOUND = "尚未綁定話題"
READY_EMPLOYEE = "配發給員工"
READY_NO_EMPLOYEE = "尚未配發給員工"

# 程式結束時的代碼。行程管理（supervisor.py）靠它決定要不要馬上重啟：
# 下面這幾種情況重啟也沒用，要等金鑰檔或設定更新。
EXIT_CONFLICT = 76  # 同一把金鑰同時被別的程式拿去收訊息
EXIT_TOKEN_REJECTED = 77
EXIT_CONFIG = 78
CONFLICT_GRACE_SECONDS = 60  # 金鑰被別的程式佔用持續這麼久，就結束程式並回報
EXIT_TEXT = {
    EXIT_CONFLICT: "金鑰同時被別的程式使用：這隻機器人還接在別的系統上，兩邊會互搶訊息。",
    EXIT_TOKEN_REJECTED: "金鑰無效：Telegram 不接受這把金鑰（可能已在 @BotFather 重新產生，或機器人已被刪除、停用）。",
}


# ============================== 執行中的狀態 ==============================


class FloodGate:
    """頻率限制：單一用戶在一段時間內最多轉入幾則。

    這是「我們對用戶的限制」，用來防洗版；和 Telegram 對機器人的平台頻率限制是兩件事。
    一次傳一組相簿（最多 10 張）只算一則。
    """

    def __init__(self, max_messages: int, window_seconds: int) -> None:
        self.max_messages = max_messages
        self.window = window_seconds
        self._seen: dict[int, deque[float]] = {}
        self._notified: dict[int, float] = {}
        self._albums: dict[int, str] = {}  # 每位用戶最近一次被接受的相簿
        self._calls = 0

    def allow(self, user_id: int, now: float, album: str | None = None) -> bool:
        self._calls += 1
        if self._calls % 500 == 0:
            self._forget_idle(now)
        if album and self._albums.get(user_id) == album:
            return True  # 同一組相簿的後面幾張，跟著第一張一起放行
        seen = self._seen.setdefault(user_id, deque())
        while seen and now - seen[0] >= self.window:
            seen.popleft()
        if len(seen) >= self.max_messages:
            return False
        seen.append(now)
        if album:
            self._albums[user_id] = album
        else:
            self._albums.pop(user_id, None)
        return True

    def should_notify(self, user_id: int, now: float) -> bool:
        """超過上限時只提示一次，過了一段時間才會再提示。"""
        last = self._notified.get(user_id)
        if last is not None and now - last < self.window:
            return False
        self._notified[user_id] = now
        return True

    def _forget_idle(self, now: float) -> None:
        """清掉已經安靜下來的用戶，避免紀錄越積越多。"""
        for user_id in [u for u, seen in self._seen.items() if not seen or now - seen[-1] >= self.window]:
            del self._seen[user_id]
            self._albums.pop(user_id, None)
        for user_id in [u for u, last in self._notified.items() if now - last >= self.window]:
            del self._notified[user_id]


@dataclass
class Challenge:
    """一位用戶進行中的首次驗證。只存在記憶體，機器人重啟後用戶再傳訊息會重新出題。"""

    nonce: str
    options: list[str]
    answer: int  # 正確答案是第幾個按鈕
    prompted_at: float
    fails: int = 0
    locked_until: float = 0.0
    held: list[tuple[int, bool]] = field(default_factory=list)  # 通過前暫留的（訊息編號, 是否為轉傳的內容）
    dropped: int = 0  # 超過暫留上限而沒有保留的則數


@dataclass
class Runtime:
    cfg: config.Config
    db: DB
    target: Target | None  # 目前綁定的位置；None＝尚未綁定
    flood: FloodGate
    clock: Callable[[], float] = time.time
    employee: int | None = None  # 配發到的員工（他的 Telegram 編號，也就是他和機器人私訊的編號）；None＝還沒配發
    challenges: dict[int, Challenge] = field(default_factory=dict)
    # 員工回覆的相簿編號 →（用戶, 時間）；用戶是 None＝這組相簿沒有回覆對象，已經提醒過員工
    albums: dict[str, tuple[int | None, float]] = field(default_factory=dict)
    last_inbound: tuple[int, bool] | None = None  # 機器人最近轉給員工的那一則：（用戶, 是否為轉傳的內容）
    reaction_warned: bool = False
    # 管理機器人轉交的綁定要求（見「管理機器人轉交的綁定」那一段）
    request_stamp: tuple[int, int] | None = None  # 上次看到的要求檔的記號（修改時間, 檔案編號）
    request_chat: int | None = None  # 正在等「被加進這個群組」才能套用的要求；None＝沒有在等
    request_retry_at: float = 0.0
    request_note: dict | None = None  # 最近一次要求的結果，寫進近況檔給管理機器人看
    # 監督群組的副本（見「監督群組的副本」那一段）
    mirror_wake: asyncio.Event | None = None  # 背景送副本的程式在等的信號；None＝它沒有在跑（例如測試時）
    mirror_interval: float = MIRROR_SEND_INTERVAL
    mirror_last_send: float = 0.0  # 上一次送進監督群組的時間（time.monotonic）
    mirror_last_inbound: tuple[int, bool] | None = None  # 最近送進話題的客戶訊息：（客戶, 是否為轉傳的內容）
    mirror_retry_at: float = 0.0  # 送不進去之後，這個時間之前不再試
    mirror_error: str | None = None  # 最近一次送不進去的原因；送成功就清掉
    mirror_note: dict | None = None  # 寫進近況檔給管理機器人看：還有幾筆沒送、最近一次的問題

    def is_employee(self, user_id: int) -> bool:
        return self.employee is not None and user_id == self.employee

    def bind_pending(self) -> bool:
        """設定裡有一組還沒用過的綁定碼（尚未綁定，或正在等改綁）。"""
        return bool(self.cfg.bind_code) and not self.db.code_was_used(config.code_hash(self.cfg.bind_code))

    def staff_chat(self) -> int | None:
        """鎖定的後台群組：共用設定有填就以它為準，否則看管理機器人寫的鎖定檔；都沒有＝還沒鎖定。"""
        if self.cfg.staff_chat_id is not None:
            return self.cfg.staff_chat_id
        return config.read_staff_lock(self.cfg.staff_file) if self.cfg.staff_file else None

    def is_foreign(self, chat_id: int) -> bool:
        """這個群組是不是機器人不該待的地方。"""
        if self.target is not None and chat_id == self.target.chat_id:
            return False
        if chat_id == self.request_chat:
            return False  # 管理機器人要它綁到這個群組，正在等被加進來
        staff = self.staff_chat()
        if staff is not None:
            return chat_id != staff  # 鎖定了後台群組：其他群組一律不待
        # 還沒綁定、或正在等改綁時，還不知道該待在哪裡；新的群組可能就是要綁定的地方
        return self.target is not None and not self.bind_pending()


def _rt(context: Ctx) -> Runtime:
    return context.application.bot_data["rt"]


def parse_command(msg: Message) -> tuple[str, str, str] | None:
    """訊息是指令時回傳（指令名稱, 指名的機器人帳號, 後面的文字），不是指令就回傳 None。

    圖片或檔案的說明文字以 / 開頭也算指令，免得員工「附圖的 /block」被當成一般訊息送給客戶。
    """
    text = msg.text or msg.caption or ""
    if not text.startswith("/"):
        return None
    parts = text.split(None, 1)
    name, _, mention = parts[0][1:].partition("@")
    return name.lower(), mention.lower(), parts[1].strip() if len(parts) > 1 else ""


def _brief(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"


def write_state(rt: Runtime, me) -> None:
    """把近況寫成一個小檔案：這個程式已經連上 Telegram、配發給哪位員工、目前綁定在哪裡。

    行程管理靠它判斷「真的上線了」（不是程式有開就算），管理機器人靠它顯示員工與綁定的話題。裡面沒有金鑰。
    me 是機器人自己的資料（編號、帳號、名稱）。
    """
    if not rt.cfg.state_path:
        return
    binding, employee = rt.db.get_binding(), rt.db.get_employee()
    state = {
        "pid": os.getpid(),
        # 行程管理這一次啟動時給的記號，原樣寫回去：它看到同一個記號，才知道這份近況是這一次啟動的程式寫的，
        # 不是上一次留下來的（程式編號在全新的容器裡會重複，不能拿來分辨）。不是由行程管理啟動的就沒有。
        "launch": os.environ.get(config.LAUNCH_ENV),
        "at": int(time.time()),
        "bot_id": me.id,
        "username": me.username,
        "name": me.first_name,
        "employee": None
        if employee is None
        else {
            "user_id": employee.user_id,
            "name": employee.name,
            "username": employee.username,
            "assigned_at": employee.assigned_at,
        },
        "binding": None
        if binding is None
        else {
            "chat_id": binding.chat_id,
            "thread_id": binding.thread_id,
            "chat_title": binding.chat_title,
            "topic_name": binding.topic_name,
            "bound_at": binding.bound_at,
        },
        # 管理機器人轉交的綁定要求處理得怎樣了（記號、waiting／done／failed、原因）；沒有要求過就是 None
        "request": rt.request_note,
        # 監督群組的副本：還有幾筆沒送、最近一次送不進去的原因；還沒送過就是 None
        "mirror": rt.mirror_note,
    }
    path = Path(rt.cfg.state_path)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as e:
        log.error("寫不了近況檔 %s：%s", path, e.strerror)


# ============================== 對話紀錄 ==============================


def _seconds(media) -> str:
    """媒體的長度。程式庫正在把這個欄位從秒數改成時間長度，兩種都接受，也不讓它的改版預告洗版。"""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        value = media.duration
    return f"{int(value.total_seconds() if hasattr(value, 'total_seconds') else value)} 秒"


def describe_message(msg: Message) -> tuple[str, str | None, str | None]:
    """一則訊息要記進對話紀錄的樣子：（種類, 文字, 媒體的註記）。只記註記，不下載媒體檔。"""
    notes: list[str] = []
    if msg.text is not None:
        kind = "文字"
    elif msg.photo:
        kind = "圖片"
    elif msg.animation:
        kind = "動圖"
        notes.append(msg.animation.file_name or "")
    elif msg.document:
        kind = "檔案"
        notes += [msg.document.file_name or "", msg.document.mime_type or ""]
        if msg.document.file_size:
            notes.append(f"{msg.document.file_size} 位元組")
    elif msg.video:
        kind = "影片"
        notes += [msg.video.file_name or "", _seconds(msg.video)]
    elif msg.voice:
        kind = "語音"
        notes.append(_seconds(msg.voice))
    elif msg.audio:
        kind = "音訊"
        notes += [msg.audio.title or msg.audio.file_name or "", _seconds(msg.audio)]
    elif msg.video_note:
        kind = "圓形影片"
        notes.append(_seconds(msg.video_note))
    elif msg.sticker:
        kind = "貼圖"
        notes.append(msg.sticker.emoji or "")
    elif msg.venue:
        kind = "地點"
        notes += [msg.venue.title, msg.venue.address]
    elif msg.location:
        kind = "位置"
        notes.append(f"{msg.location.latitude}, {msg.location.longitude}")
    elif msg.contact:
        kind = "聯絡人"
        notes += [f"{msg.contact.first_name} {msg.contact.last_name or ''}".strip(), msg.contact.phone_number]
    elif msg.poll:
        kind = "投票"
        notes.append(msg.poll.question)
    elif msg.dice:
        kind = "骰子"
        notes.append(f"{msg.dice.emoji} {msg.dice.value}")
    else:
        kind = "其他"
    if msg.media_group_id:
        notes.append("相簿的其中一則")
    if msg.forward_origin is not None:
        notes.append("轉傳來的內容")
    note = "；".join(part for part in notes if part)
    return kind, msg.text if msg.text is not None else msg.caption, note or None


def record(
    rt: Runtime,
    msg: Message,
    user_id: int,
    direction: str,
    event: str,
    *,
    delivered: bool,
    only_if_known: bool = False,
    text: str | None = None,
) -> None:
    """把一則訊息記進對話紀錄。記不下來只留一行錯誤，不影響中轉。

    only_if_known：只有這一則先前記過才記（用戶修改了一則當初沒被收下的訊息時，不必記）。
    text：實際送出去的文字和這一則不同時（業主插話拿掉了開頭的 /say）。
    """
    sender = msg.from_user
    kind, said, note = describe_message(msg)
    text = said if text is None else text
    try:
        if only_if_known and not rt.db.has_transcript(msg.chat_id, msg.message_id):
            return
        rt.db.add_transcript(
            user_id=user_id,
            direction=direction,
            event=event,
            chat_id=msg.chat_id,
            message_id=msg.message_id,
            sender_id=sender.id if sender else None,
            sender_name=sender.full_name if sender else None,
            kind=kind,
            text=text,
            media_note=note,
            delivered=delivered,
            now=int(rt.clock()),
        )
    except Exception as e:  # 紀錄是附帶的工作，出任何錯都不可以讓訊息送不出去
        log.error("對話紀錄沒有寫入（%s 的訊息 %s）：%s", user_id, msg.message_id, _brief(e))


def record_delivered(rt: Runtime, chat_id: int, message_id: int) -> None:
    """對話紀錄裡的這一則已經送到對方那邊了。"""
    try:
        rt.db.mark_delivered(chat_id, message_id)
    except Exception as e:
        log.error("對話紀錄沒有更新（對話 %s 的訊息 %s）：%s", chat_id, message_id, _brief(e))


def known_deleted(rt: Runtime, chat_id: int, message_id: int) -> bool:
    """對話紀錄裡這一則是不是已經標註為已刪除。查不了就當作沒有。"""
    try:
        return rt.db.is_marked_deleted(chat_id, message_id)
    except Exception:
        return False


def record_deletion(rt: Runtime, user_id: int, chat_id: int, message_id: int, direction: str, via: str) -> None:
    """對話紀錄：發現這一則已經被刪除。記不下來只留一行錯誤，不影響中轉。"""
    try:
        added = rt.db.add_deletion(
            chat_id=chat_id, message_id=message_id, user_id=user_id, direction=direction, via=via, now=int(rt.clock())
        )
    except Exception as e:
        log.error("對話紀錄沒有標註刪除（對話 %s 的訊息 %s）：%s", chat_id, message_id, _brief(e))
        return
    if added:
        log.info("發現用戶 %s 的訊息 %s 已經被刪除，已在對話紀錄標註。", user_id, message_id)
        queue_mirror(rt, NOTE, user_id, note=NOTE_DELETED, quote=(chat_id, message_id))


# ============================== 發言的出口 ==============================


async def tell_user(context: Ctx, user_id: int, text: str, **kwargs) -> Message | None:
    """私訊用戶一句話。送不出去（例如對方封鎖了機器人）只記錄，不中斷處理流程。"""
    try:
        return await context.bot.send_message(user_id, text, **kwargs)
    except TelegramError as e:
        log.warning("無法私訊用戶 %s：%s", user_id, _brief(e))
        return None


async def tell_employee(context: Ctx, rt: Runtime, text: str, reply_to: int | None = None) -> Message | None:
    """私訊員工一句話。送不出去只記錄，不中斷處理流程。

    只說 texts.py「給員工看的」那一段的話：不可以提到業主、管理員、群組、話題、副本或任何監督的事。
    """
    if rt.employee is None:
        return None
    reply = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None
    try:
        return await context.bot.send_message(rt.employee, text, reply_parameters=reply)
    except TelegramError as e:
        log.error("無法私訊員工 %s：%s", rt.employee, _brief(e))
        return None


async def tell_topic(context: Ctx, rt: Runtime, text: str, reply_to: int | None = None) -> Message | None:
    """在綁定的話題裡說一句話。送不出去只記錄，不中斷處理流程。"""
    target = rt.target
    if target is None:
        return None
    reply = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None
    try:
        return await context.bot.send_message(
            target.chat_id, text, message_thread_id=target.thread_id, reply_parameters=reply
        )
    except TelegramError as e:
        log.error("無法在綁定的話題發言：%s", _brief(e))
        return None


async def react(context: Ctx, rt: Runtime, msg: Message, emoji: str) -> None:
    """在員工的訊息上標一個表情當作回條。標不上（例如表情不能用）不影響中轉。"""
    try:
        await context.bot.set_message_reaction(msg.chat_id, msg.message_id, emoji)
    except TelegramError as e:
        if not rt.reaction_warned:
            rt.reaction_warned = True
            log.warning("無法在員工的訊息上標表情回應：%s", _brief(e))


async def leave(context: Ctx, chat_id: int) -> None:
    log.warning("機器人出現在不是綁定對象的群組 %s，直接退出，不發言。", chat_id)
    try:
        await context.bot.leave_chat(chat_id)
    except TelegramError as e:
        log.error("退出群組 %s 失敗：%s", chat_id, _brief(e))


# ============================== 配發給員工 ==============================


def read_assign_code(rt: Runtime) -> str:
    """bots/<代號>/assign_code 裡的配對碼（已正規化）；沒有就回傳空字串。"""
    if not rt.cfg.assign_path:
        return ""
    try:
        return config.normalize_code(Path(rt.cfg.assign_path).read_text(encoding="utf-8"))
    except OSError:
        return ""


async def try_assign(context: Ctx, rt: Runtime, msg: Message, user: User) -> bool:
    """有人用配對連結按了「開始」：配對碼對、也還沒用過，他就成為這隻機器人的員工。回傳有沒有配對成功。

    配對連結長這樣：https://t.me/<機器人帳號>?start=<配對碼>。點開按「開始」，Telegram 會送出 /start <配對碼>。
    碼不對、用過了，都當成一般客戶的 /start。換人時，原本的員工從此收不到任何客戶的訊息，他傳來的也不轉給任何人。
    """
    command = parse_command(msg) if msg.text else None
    if command is None or command[0] != "start" or not command[2]:
        return False
    code = read_assign_code(rt)
    if not code or not hmac.compare_digest(config.normalize_code(command[2]).encode(), code.encode()):
        return False
    previous = rt.employee
    if not rt.db.assign_employee(user.id, user.full_name, user.username, config.code_hash(code), int(rt.clock())):
        log.warning("ID %s 用了已經用過的配對碼，當成一般的開始。", user.id)
        return False
    rt.employee = user.id
    rt.last_inbound = None
    rt.albums.clear()
    rt.challenges.pop(user.id, None)
    try:
        Path(rt.cfg.assign_path).unlink(missing_ok=True)  # 用過的碼就沒用了
    except OSError as e:
        log.warning("刪不掉用過的配對碼檔案：%s", e.strerror)
    write_state(rt, context.bot)
    if previous is not None and previous != user.id:
        log.warning("員工由 %s 換成 %s：之前的員工之後傳來的訊息不會轉給任何人。", previous, user.id)
    else:
        log.info("ID %s 用配對連結成為這隻機器人的員工。", user.id)
    await tell_employee(context, rt, texts.employee_welcome())
    return True


# ============================== 私訊：先分出是員工還是客戶 ==============================


async def on_private_message(update: Update, context: Ctx) -> None:
    rt, msg, user = _rt(context), update.effective_message, update.effective_user
    if msg is None or user is None:
        return
    if rt.is_employee(user.id):
        await on_employee_message(update, context)
        return
    if await try_assign(context, rt, msg, user):
        return
    if rt.db.is_former_employee(user.id):
        return  # 以前的員工：傳來的訊息不轉給任何人，也不回應
    await on_user_message(update, context)


async def on_private_edit(update: Update, context: Ctx) -> None:
    rt, user = _rt(context), update.effective_user
    if user is None:
        return
    if rt.is_employee(user.id):
        await on_employee_edit(update, context)
    elif not rt.db.is_former_employee(user.id):
        await on_user_edit(update, context)


# ============================== 上行：客戶 → 員工 ==============================


async def relay_in(context: Ctx, rt: Runtime, user: User, message_id: int, is_forward: bool = False) -> bool:
    """把客戶的一則訊息轉發到員工的私訊。回傳是否成功；失敗時已經告知客戶。

    is_forward：這一則本身是客戶從別處轉傳來的。Telegram 會顯示原作者而不是這位客戶，
    所以轉發前先貼一行說明是誰傳的（連續幾則都是同一人轉傳時只說一次）。
    """
    employee = rt.employee
    if employee is None:
        await tell_user(context, user.id, texts.NOT_READY)
        return False
    now, me = int(rt.clock()), context.bot.id
    who = (user.full_name, user.username, user.id)
    try:
        if rt.db.needs_card(user.id):
            card = await context.bot.send_message(employee, texts.user_card(*who))
            rt.db.add_mapping(employee, card.message_id, user.id, None, NOTE, now, me)
            rt.db.set_card(user.id, card.message_id)
            rt.last_inbound = None
        if is_forward and rt.last_inbound != (user.id, True):
            note = await context.bot.send_message(employee, texts.forwarded_by(texts.describe_user(*who)))
            rt.db.add_mapping(employee, note.message_id, user.id, None, NOTE, now, me)
        forwarded = await context.bot.forward_message(chat_id=employee, from_chat_id=user.id, message_id=message_id)
    except TelegramError as e:
        log.error("客戶 %s 的訊息沒有轉給員工：%s", user.id, _brief(e))
        await tell_user(context, user.id, texts.RELAY_FAILED)
        # 業主照樣看得到這一則，而且知道它沒有轉給員工（例如員工封鎖了機器人）
        queue_mirror(rt, IN, user.id, source=(user.id, message_id), forwarded=is_forward, undelivered=True)
        return False
    rt.db.add_mapping(employee, forwarded.message_id, user.id, message_id, IN, now, me)
    record_delivered(rt, user.id, message_id)  # 私訊的對話編號就是客戶的編號
    rt.last_inbound = (user.id, is_forward)
    queue_mirror(rt, IN, user.id, source=(user.id, message_id), forwarded=is_forward)
    return True


async def on_user_message(update: Update, context: Ctx) -> None:
    rt, msg, user = _rt(context), update.effective_message, update.effective_user
    if msg is None or user is None or filters.StatusUpdate.ALL.check_update(update):
        return
    if rt.db.is_blocked(user.id):
        return  # 黑名單：不轉入，也不回應
    now = rt.clock()
    if not rt.flood.allow(user.id, now, msg.media_group_id):
        if rt.flood.should_notify(user.id, now):
            await tell_user(context, user.id, texts.slow_down(rt.cfg.flood_window_seconds))
        return
    rt.db.see_user(user.id, user.full_name, user.username, int(now))

    command = parse_command(msg) if msg.text else None
    is_start = command is not None and command[0] == "start"
    is_forward = msg.forward_origin is not None
    if not is_start:
        # 收下的當下就記：驗證通過前暫留的訊息，之後只剩編號，拿不到內容
        record(rt, msg, user.id, IN, NEW, delivered=False)
    if rt.cfg.verify_enabled and not rt.db.is_verified(user.id):
        held = None if is_start else (msg.message_id, is_forward)
        await ask_verification(context, rt, user, held, greet=is_start)
        return
    if is_start:
        await tell_user(context, user.id, rt.cfg.welcome_text)
        return
    await relay_in(context, rt, user, msg.message_id, is_forward)


async def on_user_edit(update: Update, context: Ctx) -> None:
    """客戶修改了已經轉給員工的訊息：在員工私訊補一則註記，再把新內容轉發一次。"""
    rt, msg, user = _rt(context), update.effective_message, update.effective_user
    employee = rt.employee
    if msg is None or user is None or employee is None or rt.db.is_blocked(user.id):
        return
    record(rt, msg, user.id, IN, EDIT, delivered=False, only_if_known=True)  # 轉給員工成功時會改記為已送達
    row = rt.db.latest_inbound(user.id, msg.message_id)
    if row is None:
        return  # 這一則當初沒有轉過去（驗證前、被限速），修改也不轉
    now = rt.clock()
    if not rt.flood.allow(user.id, now):
        return  # 修改也算一則，超過上限就不再補送
    original = row["staff_message_id"] if row["staff_chat_id"] == employee else None  # 換過員工的話，舊的那一則不在新員工那邊
    note = await tell_employee(context, rt, texts.USER_EDITED, reply_to=original)
    if note is not None:
        rt.db.add_mapping(employee, note.message_id, user.id, None, NOTE, int(now), context.bot.id)
        rt.last_inbound = None
    queue_mirror(rt, NOTE, user.id, note=NOTE_USER_EDITED, quote=(user.id, msg.message_id))
    await relay_in(context, rt, user, msg.message_id, msg.forward_origin is not None)


# ============================== 首次驗證 ==============================


def _new_challenge(now: float) -> Challenge:
    rng = secrets.SystemRandom()
    return Challenge(
        nonce=secrets.token_hex(4),
        options=rng.sample(VERIFY_EMOJI, VERIFY_CHOICES),
        answer=rng.randrange(VERIFY_CHOICES),
        prompted_at=now,
    )


def _challenge_keyboard(challenge: Challenge) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(emoji, callback_data=f"v:{challenge.nonce}:{index}")
        for index, emoji in enumerate(challenge.options)
    ]
    return InlineKeyboardMarkup([buttons[i : i + VERIFY_ROW] for i in range(0, len(buttons), VERIFY_ROW)])


def _minutes_left(challenge: Challenge, now: float) -> int:
    return max(1, int((challenge.locked_until - now + 59) // 60))


def _forget_stale_challenges(rt: Runtime, now: float) -> None:
    """很多人出了題卻不作答時（例如被大量帳號灌訊息），把放太久的題目清掉，避免越積越多。"""
    if len(rt.challenges) < 1000:
        return
    for user_id in [
        u for u, c in rt.challenges.items() if now - c.prompted_at >= VERIFY_FORGET_SECONDS and c.locked_until <= now
    ]:
        del rt.challenges[user_id]


async def ask_verification(
    context: Ctx, rt: Runtime, user: User, held: tuple[int, bool] | None, *, greet: bool
) -> None:
    """用戶尚未通過驗證：出題，並暫留這則訊息的編號，通過後再補送。"""
    now = rt.clock()
    challenge = rt.challenges.get(user.id)
    if challenge is not None and challenge.locked_until > now:
        await tell_user(context, user.id, texts.verify_locked(_minutes_left(challenge, now)))
        return
    if challenge is not None and challenge.locked_until:
        challenge = None  # 鎖定期滿，重新出題

    fresh = challenge is None
    if challenge is None:
        _forget_stale_challenges(rt, now)
        challenge = rt.challenges[user.id] = _new_challenge(now)
    if held is not None:
        challenge.held.append(held)
        if len(challenge.held) > VERIFY_HOLD_LIMIT:
            challenge.held.pop(0)
            challenge.dropped += 1
    if fresh or now - challenge.prompted_at >= VERIFY_REPROMPT_SECONDS:
        challenge.prompted_at = now
        text = texts.verify_prompt(challenge.options[challenge.answer])
        if greet:
            text = f"{rt.cfg.welcome_text}\n\n{text}"
        await tell_user(context, user.id, text, reply_markup=_challenge_keyboard(challenge))


async def _show_on_prompt(context: Ctx, update: Update, text: str, keyboard: InlineKeyboardMarkup | None = None) -> None:
    """把結果寫回驗證題那一則訊息；那一則太舊改不了時，改發一則新的。"""
    query = update.callback_query
    try:
        await query.edit_message_text(text, reply_markup=keyboard)
    except TelegramError:
        await tell_user(context, query.from_user.id, text, reply_markup=keyboard)


async def on_verify_click(update: Update, context: Ctx) -> None:
    rt, query = _rt(context), update.callback_query
    user = query.from_user
    _, nonce, index = query.data.split(":")
    now = rt.clock()
    if rt.db.is_blocked(user.id):
        await query.answer()
        return
    if rt.db.is_verified(user.id):
        await query.answer(texts.VERIFY_ALREADY)
        return
    challenge = rt.challenges.get(user.id)
    if challenge is None or challenge.nonce != nonce:
        await query.answer(texts.VERIFY_EXPIRED, show_alert=True)
        return
    if challenge.locked_until > now:
        await query.answer(texts.verify_locked(_minutes_left(challenge, now)), show_alert=True)
        return
    await query.answer()

    if int(index) != challenge.answer:
        challenge.fails += 1
        if challenge.fails >= VERIFY_MAX_FAILS:
            # 鎖定期間不暫留訊息；先前暫留的也放掉，期滿後請用戶重新傳
            challenge.locked_until = now + VERIFY_LOCK_SECONDS
            challenge.held.clear()
            await _show_on_prompt(context, update, texts.verify_locked(VERIFY_LOCK_SECONDS // 60))
            return
        again = _new_challenge(now)
        challenge.nonce, challenge.options, challenge.answer = again.nonce, again.options, again.answer
        await _show_on_prompt(
            context, update, texts.verify_retry(challenge.options[challenge.answer]), _challenge_keyboard(challenge)
        )
        return

    rt.db.see_user(user.id, user.full_name, user.username, int(now))
    rt.db.mark_verified(user.id, int(now))
    del rt.challenges[user.id]
    sent = 0
    if challenge.held and rt.employee is None:
        await tell_user(context, user.id, texts.NOT_READY)
    else:
        for message_id, is_forward in challenge.held:
            sent += await relay_in(context, rt, user, message_id, is_forward)
    text = texts.VERIFY_OK_SENT if sent else texts.VERIFY_OK
    if challenge.dropped:
        text += "\n" + texts.verify_dropped(challenge.dropped)
    await _show_on_prompt(context, update, text)


async def on_unknown_callback(update: Update, context: Ctx) -> None:
    await update.callback_query.answer()


# ============================== 綁定 ==============================


def _is_owner(rt: Runtime, msg: Message) -> bool:
    """發這則訊息的人是不是業主。以群組或頻道名義發言時認不出本人，一律不算。"""
    sender = msg.from_user
    return sender is not None and not sender.is_bot and sender.id in rt.cfg.owner_ids


async def try_bind(context: Ctx, rt: Runtime, msg: Message) -> bool:
    """處理綁定指令。兩種人可以綁定：

    - 業主：在話題裡輸入 /bind@機器人帳號，不需要綁定碼。
    - 拿到一次性綁定碼的人：/bind@機器人帳號 綁定碼（開發者用管理工具發的）。

    回傳 True 代表這則訊息是綁定指令（不論成功與否），不必再往下處理。
    沒有資格、綁定碼不對或已用過、不是貼在話題裡，一律不回應：機器人在綁定的話題以外不發言。
    """
    command = parse_command(msg)
    if command is None or command[0] != "bind":
        return False
    _, mention, given = command
    if mention != context.bot.username.lower():
        return True  # 沒指名（同一個群組裡有好幾隻機器人）或指名別隻：不理會

    expected = rt.cfg.bind_code
    pending = rt.bind_pending()
    by_code = pending and hmac.compare_digest(config.normalize_code(given).encode(), expected.encode())
    by_owner = _is_owner(rt, msg)
    if not by_code and not by_owner:
        log.warning("群組 %s 有人輸入綁定指令，但他不是業主，綁定碼也不符或已經用過，不予回應。", msg.chat_id)
        return True
    staff = rt.staff_chat()
    if staff is not None and msg.chat_id != staff:
        log.warning("收到有效的綁定指令，但群組 %s 不是設定指定的後台群組，不予回應。", msg.chat_id)
        await leave(context, msg.chat_id)
        return True
    if msg.chat.type != ChatType.SUPERGROUP or not msg.is_topic_message or msg.message_thread_id is None:
        log.warning("收到有效的綁定指令，但不是在話題裡（群組 %s），不予回應。", msg.chat_id)
        return True

    here = Target(msg.chat_id, msg.message_thread_id)
    if rt.target is not None and not by_code:
        # 已經綁定：業主要換話題得先解除綁定，免得在別的話題打錯指令就把機器人搬走。
        # （開發者重發的新綁定碼代表明確要搬，不受這個限制。）
        if rt.target == here:
            await tell_topic(context, rt, texts.ALREADY_BOUND_HERE, reply_to=msg.message_id)
        else:
            log.warning("業主想把已綁定的機器人綁到別的話題（群組 %s），需要先解除綁定。", msg.chat_id)
            await tell_topic(context, rt, texts.bind_elsewhere_refused(context.bot.username))
        return True

    # 先確認真的能在那個話題發言，成功了才把綁定存下來；發不出去（例如話題已關閉）就當作沒發生過，
    # 綁定碼還能再用。先暫時把位置指過去，出口閘門才會放行這一則確認訊息。
    previous, rt.target = rt.target, here
    try:
        await context.bot.send_message(
            msg.chat_id,
            texts.bound(context.bot.username),
            message_thread_id=msg.message_thread_id,
            reply_parameters=ReplyParameters(message_id=msg.message_id, allow_sending_without_reply=True),
        )
    except TelegramError as e:
        rt.target = previous
        log.error("收到有效的綁定指令，但無法在那個話題發言（%s），沒有綁定。", _brief(e))
        return True

    root = msg.reply_to_message
    topic_name = root.forum_topic_created.name if root is not None and root.forum_topic_created else None
    rt.db.set_binding(
        chat_id=msg.chat_id,
        thread_id=msg.message_thread_id,
        chat_title=msg.chat.title,
        topic_name=topic_name,
        bound_by=msg.from_user.id if msg.from_user else None,
        # 還沒用過的綁定碼在這裡一併作廢：綁定之後，就不能再有人拿它把機器人搬走
        code_hash=config.code_hash(expected) if pending else "",
        now=int(rt.clock()),
    )
    rt.last_inbound = None
    mirror_moved(rt)
    write_state(rt, context.bot)
    log.info(
        "已綁定：群組「%s」（%s）的話題「%s」（%s），由%s綁定。",
        msg.chat.title, msg.chat_id, topic_name or "?", msg.message_thread_id, "業主" if by_owner else "綁定碼",
    )
    return True


async def unbind(context: Ctx, rt: Runtime, msg: Message) -> None:
    """業主在綁定的話題裡輸入 /unbind：解除綁定。之後對話的副本沒有地方送；客戶與員工之間照常中轉。"""
    if not _is_owner(rt, msg):
        await tell_topic(context, rt, texts.UNBIND_OWNER_ONLY, reply_to=msg.message_id)
        return
    # 先在話題裡說一聲（這時還綁著，出口閘門才會放行），再真的解除
    if await tell_topic(context, rt, texts.unbound(context.bot.username), reply_to=msg.message_id) is None:
        return
    rt.db.clear_binding()
    rt.target = None
    rt.last_inbound = None
    write_state(rt, context.bot)
    log.warning("業主 %s 已解除綁定。重新綁定之前，對話的副本沒有地方送。", msg.from_user.id)


# ============================== 管理機器人轉交的綁定 ==============================
#
# 業主在管理機器人選好話題（或按「解除綁定」）時，管理機器人把要求寫成 bots/<代號>/bind_request.json。
# 這裡定時看那個檔案，有新的就排進處理佇列，和收到的訊息一則接一則處理，不會在轉訊息的途中改了綁定。
# 綁定的規矩和話題裡的 /bind 一樣：先在那個話題發得出確認訊息才算數。
# 還沒被加進後台群組時，要求留著，被加進去的那一刻（或隔一陣子）再試。


class BindSignal:
    """排進處理佇列的通知：去看一下管理機器人轉交的綁定要求。"""


def _id(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_request(raw: object) -> dict | None:
    """檢查要求檔的內容；看不懂就回傳 None。"""
    if not isinstance(raw, dict):
        return None
    nonce, by = str(raw.get("nonce") or ""), _id(raw.get("by"))
    if raw.get("action") == "unbind":
        return {"action": "unbind", "nonce": nonce, "by": by}
    chat_id, thread_id = _id(raw.get("chat_id")), _id(raw.get("thread_id"))
    if raw.get("action") != "bind" or chat_id is None or chat_id >= 0 or thread_id is None or thread_id <= 0:
        return None

    def text(key: str) -> str | None:
        value = raw.get(key)
        return value if isinstance(value, str) else None

    return {
        "action": "bind",
        "nonce": nonce,
        "by": by,
        "chat_id": chat_id,
        "thread_id": thread_id,
        "chat_title": text("chat_title"),
        "topic_name": text("topic_name"),
    }


def request_due(rt: Runtime) -> bool:
    """要不要去處理要求檔：檔案是新的（或換過），或在等被加進群組、到了該再試的時候。"""
    if not rt.cfg.request_path:
        return False
    try:
        info = Path(rt.cfg.request_path).stat()
    except OSError:
        rt.request_stamp, rt.request_chat = None, None
        return False
    stamp = (info.st_mtime_ns, info.st_ino)
    if stamp != rt.request_stamp:
        rt.request_stamp = stamp
        return True
    if rt.request_chat is not None and rt.clock() >= rt.request_retry_at:
        rt.request_retry_at = rt.clock() + REQUEST_RETRY_SECONDS
        return True
    return False


def _not_in_group(error: TelegramError) -> bool:
    """發不出去是因為機器人還不在那個群組（還沒被加進去，或被移出了）。"""
    return isinstance(error, Forbidden) or "chat not found" in str(error).lower()


def _request_failure(error: TelegramError) -> str:
    text = str(error).lower()
    if "topic_closed" in text:
        return texts.REQUEST_TOPIC_CLOSED
    if "thread not found" in text or "topic_deleted" in text or "topic not found" in text:
        return texts.REQUEST_TOPIC_MISSING
    return f"Telegram 回應：{error}"


async def apply_request(context: Ctx, rt: Runtime) -> None:
    """套用管理機器人轉交的綁定要求（綁到指定的話題，或解除綁定）。處理完就刪掉要求檔。"""
    if not rt.cfg.request_path:
        return
    path = Path(rt.cfg.request_path)
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        rt.request_chat = None
        return
    except OSError:
        content = ""
    try:
        request = parse_request(json.loads(content))
    except ValueError:
        request = None

    def finish(status: str, reason: str = "") -> None:
        # 只刪掉剛才處理的那一份：處理途中管理機器人又寫了新的要求，就留給下一輪
        try:
            if path.read_text(encoding="utf-8") == content:
                path.unlink(missing_ok=True)
        except OSError:
            pass
        rt.request_chat = None
        rt.request_note = {"nonce": request["nonce"] if request else "", "status": status, "reason": reason, "at": int(rt.clock())}
        write_state(rt, context.bot)

    if request is None:
        log.error("看不懂管理機器人轉交的綁定要求，已丟棄。")
        finish("failed", texts.REQUEST_UNREADABLE)
        return

    if request["action"] == "unbind":
        if rt.target is not None:
            await tell_topic(context, rt, texts.unbound_by_manager(context.bot.username))
            rt.db.clear_binding()
            rt.target = None
            rt.last_inbound = None
            log.warning("依業主在管理機器人的要求解除綁定。重新綁定之前，對話的副本沒有地方送。")
        finish("done")
        return

    chat_id, thread_id = request["chat_id"], request["thread_id"]
    staff = rt.staff_chat()
    if staff is not None and chat_id != staff:
        log.error("管理機器人要我綁到群組 %s，但那不是鎖定的後台群組，沒有照做。", chat_id)
        finish("failed", texts.REQUEST_WRONG_GROUP)
        return
    here = Target(chat_id, thread_id)
    if rt.target == here:
        finish("done")
        return

    # 和話題裡的 /bind 一樣：先暫時把位置指過去，出口閘門才會放行確認訊息；發不出去就當作沒發生過
    previous, pending = rt.target, rt.bind_pending()
    rt.target = here
    try:
        await context.bot.send_message(chat_id, texts.bound(context.bot.username), message_thread_id=thread_id)
    except TelegramError as e:
        rt.target = previous
        if _not_in_group(e):
            log.warning("管理機器人要我綁到群組 %s 的話題，但我還不在那個群組；等被加進去再綁定。", chat_id)
            rt.request_chat = chat_id
            rt.request_retry_at = rt.clock() + REQUEST_RETRY_SECONDS
            rt.request_note = {"nonce": request["nonce"], "status": "waiting", "reason": texts.REQUEST_NOT_MEMBER, "at": int(rt.clock())}
            write_state(rt, context.bot)
            return
        log.error("管理機器人要我綁到的話題發不出訊息（%s），沒有綁定。", _brief(e))
        finish("failed", _request_failure(e))
        return

    if previous is not None:
        # 搬走之前在原本的話題說一聲，看的人才知道之後的副本不會再出現在那裡（說不出去也照樣搬）
        rt.target = previous
        await tell_topic(context, rt, texts.moved_away(context.bot.username))
        rt.target = here
    rt.db.set_binding(
        chat_id=chat_id,
        thread_id=thread_id,
        chat_title=request["chat_title"],
        topic_name=request["topic_name"],
        bound_by=request["by"],
        # 和業主在話題裡綁定一樣：還沒用過的綁定碼一併作廢
        code_hash=config.code_hash(rt.cfg.bind_code) if pending else "",
        now=int(rt.clock()),
    )
    rt.last_inbound = None
    mirror_moved(rt)
    log.info(
        "已依業主在管理機器人的選擇綁定：群組「%s」（%s）的話題「%s」（%s）。",
        request["chat_title"] or "?", chat_id, request["topic_name"] or "?", thread_id,
    )
    finish("done")


async def on_bind_signal(update: object, context: Ctx) -> None:
    await apply_request(context, _rt(context))


async def request_watch(app: Application, interval: float = REQUEST_SCAN_SECONDS) -> None:
    """定時看有沒有新的綁定要求；有就排進處理佇列（不在這裡直接處理，免得和正在處理的訊息同時改綁定）。"""
    rt: Runtime = app.bot_data["rt"]
    while True:
        try:
            if request_due(rt):
                await app.update_queue.put(BindSignal())
        except Exception:
            log.exception("查看綁定要求時出錯")
        await asyncio.sleep(interval)


# ============================== 後台群組（監督群組）：只看不回 ==============================


async def in_bound_topic(context: Ctx, rt: Runtime, msg: Message) -> bool:
    """這則群組訊息是不是在綁定的話題裡。順便處理「誤入其他群組」：直接退出，不發言。"""
    target = rt.target
    if target is None or msg.chat_id != target.chat_id:
        if rt.is_foreign(msg.chat_id):
            await leave(context, msg.chat_id)
        return False
    return bool(msg.is_topic_message) and msg.message_thread_id == target.thread_id


def _from_other_bot(msg: Message) -> bool:
    """其他機器人或自動轉發的訊息不處理。

    以群組名義（匿名管理員）或以頻道名義發言的人，Telegram 會把發言者標成特殊的機器人帳號，這兩種不算。
    """
    if msg.is_automatic_forward:
        return True
    sender = msg.from_user
    if sender is None or not sender.is_bot:
        return False
    return sender.id not in (ChatID.ANONYMOUS_ADMIN, ChatID.FAKE_CHANNEL)


async def on_group_message(update: Update, context: Ctx) -> None:
    """群組裡只處理綁定、解除綁定與業主插話（/say，預設關閉）。

    綁定的話題只看不回：在那裡說的話一律不送給員工；只有業主下了 /say 指令、而且插話有開啟，才會送給那一位客戶。
    """
    rt, msg = _rt(context), update.effective_message
    if msg is None or await try_bind(context, rt, msg):
        return
    if not await in_bound_topic(context, rt, msg):
        return
    if _from_other_bot(msg) or filters.StatusUpdate.ALL.check_update(update):
        return
    command = parse_command(msg)
    if command is None or command[1] not in ("", context.bot.username.lower()):
        return
    if command[0] == "unbind":
        await unbind(context, rt, msg)
    elif command[0] == "say":
        await owner_reply(context, rt, msg, command[2])


async def owner_reply(context: Ctx, rt: Runtime, msg: Message, content: str) -> None:
    """業主插話：在監督群組裡對某位客戶的副本（或他的小卡）回覆「/say 要說的話」，機器人用自己的名義送給那位客戶。

    預設關閉（共用設定 OWNER_REPLY_ENABLED），關閉時出口閘門本身也會擋下。只有業主名單（OWNER_IDS）裡的人能用，
    其他人照舊不回應。員工看不到這一則：不轉給員工，也不在員工的私訊留下任何痕跡。
    圖片等附有說明的訊息，送出去的說明會拿掉開頭的 /say。
    """
    if not _is_owner(rt, msg):
        return
    if not rt.cfg.owner_reply_enabled:
        await tell_topic(context, rt, texts.OWNER_REPLY_OFF, reply_to=msg.message_id)
        return
    replied = msg.reply_to_message
    entry = rt.db.find_mirror_entry(msg.chat_id, replied.message_id) if replied is not None else None
    content = content.strip()
    if entry is None or not content:
        await tell_topic(context, rt, texts.OWNER_REPLY_HOW, reply_to=msg.message_id)
        return
    user_id, me = entry["user_id"], context.bot.id
    # 客戶那邊顯示成「回覆他的哪一則」：回覆的是他的某一則就引用那一則，否則引用他最近的一則
    if entry["kind"] == IN and entry["source_chat"] == user_id:
        quote = entry["source_id"]
    else:
        quote = rt.db.latest_user_message(user_id, me)
    if quote is None:
        await tell_topic(context, rt, texts.OWNER_REPLY_HOW, reply_to=msg.message_id)
        return
    reply = ReplyParameters(message_id=quote, allow_sending_without_reply=True)
    try:
        if msg.text is not None:
            await context.bot.send_message(user_id, content, reply_parameters=reply)
        else:
            await context.bot.copy_message(
                chat_id=user_id, from_chat_id=msg.chat_id, message_id=msg.message_id, caption=content, reply_parameters=reply
            )
    except TelegramError as e:
        log.error("業主插話沒有送給客戶 %s：%s", user_id, _brief(e))
        text = texts.OWNER_REPLY_FORBIDDEN if isinstance(e, Forbidden) else texts.owner_reply_failed(str(e))
        await tell_topic(context, rt, text, reply_to=msg.message_id)
        return
    record(rt, msg, user_id, OUT, NEW, delivered=True, text=content)
    log.info("業主 %s 插話，送給客戶 %s。", msg.from_user.id, user_id)
    await tell_topic(context, rt, texts.owner_reply_sent(_describe(rt, user_id)), reply_to=msg.message_id)


# ============================== 下行：員工 → 客戶 ==============================


async def on_employee_message(update: Update, context: Ctx) -> None:
    rt, msg = _rt(context), update.effective_message
    if filters.StatusUpdate.ALL.check_update(update):
        return
    command = parse_command(msg)
    if command is not None:
        await on_employee_command(context, rt, msg, *command)  # 以 / 開頭的訊息一律不送給客戶
        return
    await relay_out(context, rt, msg)


async def copy_to_user(context: Ctx, rt: Runtime, msg: Message, user_id: int, quote_id: int | None):
    """把員工的這一則複製給客戶；quote_id 是要引用的、客戶原本那一則（沒有就不引用）。

    一律用「複製」：轉發會顯示員工的名稱與帳號，出口閘門也不允許。

    引用時先要求「一定要引用得到」。那一則若已經被客戶刪除，Telegram 會明確回覆找不到——Telegram 不會主動通知刪除，
    這是機器人能得知「訊息被刪了」的少數時機，趁這時在對話紀錄標註。接著改成不強求引用再送一次，員工的訊息照常送達。
    """

    async def send(reply: ReplyParameters | None):
        return await context.bot.copy_message(
            chat_id=user_id, from_chat_id=msg.chat_id, message_id=msg.message_id, reply_parameters=reply
        )

    if quote_id is None or known_deleted(rt, user_id, quote_id):
        return await send(None)  # 沒有可引用的，或先前已經發現那一則被刪了
    try:
        return await send(ReplyParameters(message_id=quote_id, allow_sending_without_reply=False))
    except BadRequest as e:
        reason = str(e).lower()
        if "repl" not in reason:
            raise  # 和引用無關（例如這種訊息不能複製）：照一般的失敗處理，不重送
        if "not found" in reason:
            record_deletion(rt, user_id, user_id, quote_id, IN, VIA_REPLY)  # 私訊的對話編號就是客戶的編號
        else:
            # 只有 Telegram 明說「找不到」才標註，其餘說法寧可不標，免得把沒刪的訊息記成已刪除
            log.warning("引用不到客戶 %s 原本的訊息，但 Telegram 說的不是「找不到」（%s），沒有標註為已刪除。", user_id, _brief(e))
        return await send(ReplyParameters(message_id=quote_id, allow_sending_without_reply=True))


def _forget_old_albums(rt: Runtime, now: float) -> None:
    for group_id in [g for g, (_, seen) in rt.albums.items() if now - seen >= ALBUM_TTL_SECONDS]:
        del rt.albums[group_id]


async def relay_out(context: Ctx, rt: Runtime, msg: Message) -> None:
    """員工回覆了某位客戶：把這則複製給那位客戶。

    要對客戶的訊息、他的小卡，或自己先前回給他的訊息按「回覆」才會送出；沒有回覆對象就提醒員工怎麼回。
    """
    now, me = rt.clock(), context.bot.id
    replied = msg.reply_to_message
    row = rt.db.find_mapping(msg.chat_id, replied.message_id) if replied is not None else None
    user_id = quote_id = None
    if row is not None:
        user_id = row["user_id"]
        # 回覆的是客戶的訊息才引用它（小卡、註記、自己先前的回覆都不引用）。
        # 換過機器人的話，舊編號在新的對話裡指的是別則訊息，不能拿來引用
        if row["direction"] == IN and row["bot_id"] == me:
            quote_id = row["user_message_id"]
    elif msg.media_group_id:
        album = rt.albums.get(msg.media_group_id)
        if album is not None and now - album[1] < ALBUM_TTL_SECONDS:
            if album[0] is None:
                return  # 同一組相簿沒有回覆對象，第一張的時候已經提醒過了
            user_id = album[0]
    # 監督群組的副本要引用的：客戶的那一則（就算客戶已經刪了，副本還在）；沒有就回覆客戶的小卡
    mirror_quote = (user_id, quote_id) if quote_id else None
    if user_id is None:
        if msg.media_group_id:
            _forget_old_albums(rt, now)
            rt.albums[msg.media_group_id] = (None, now)
        await tell_employee(context, rt, texts.HOW_TO_REPLY, reply_to=msg.message_id)
        return

    try:
        copied = await copy_to_user(context, rt, msg, user_id, quote_id)
    except TelegramError as e:
        log.error("員工的訊息沒有送達客戶 %s：%s", user_id, _brief(e))
        if isinstance(e, Forbidden):
            text = texts.OUT_FORBIDDEN
        elif isinstance(e, NetworkError) and not isinstance(e, BadRequest):
            text = texts.OUT_UNCERTAIN  # 連線逾時：請求可能已經送達，叫員工重傳會變成重複
        else:
            text = texts.out_failed(str(e))
        await tell_employee(context, rt, text, reply_to=msg.message_id)
        return

    # 編號為 0 代表 Telegram 排了程還沒真正送出，沒有編號可以對應（之後修改就無法同步）
    rt.db.add_mapping(msg.chat_id, msg.message_id, user_id, copied.message_id or None, OUT, int(now), me)
    record(rt, msg, user_id, OUT, NEW, delivered=True)
    queue_mirror(rt, OUT, user_id, source=(msg.chat_id, msg.message_id), quote=mirror_quote)
    if msg.media_group_id:
        _forget_old_albums(rt, now)
        rt.albums[msg.media_group_id] = (user_id, now)
    await react(context, rt, msg, texts.REACTION_SENT)


async def on_employee_edit(update: Update, context: Ctx) -> None:
    """員工修改了已經送給客戶的訊息：同步修改客戶那邊那一則的文字或圖說。"""
    rt, msg = _rt(context), update.effective_message
    if msg is None:
        return
    row = rt.db.find_mapping(msg.chat_id, msg.message_id)
    if row is None or row["direction"] != OUT or not row["user_message_id"] or row["bot_id"] != context.bot.id:
        return
    try:
        if msg.text is not None:
            await context.bot.edit_message_text(
                msg.text,
                chat_id=row["user_id"],
                message_id=row["user_message_id"],
                entities=msg.entities,
                link_preview_options=msg.link_preview_options,
            )
        else:
            await context.bot.edit_message_caption(
                chat_id=row["user_id"],
                message_id=row["user_message_id"],
                caption=msg.caption,
                caption_entities=msg.caption_entities,
            )
    except TelegramError as e:
        if isinstance(e, BadRequest) and "not modified" in str(e).lower():
            return  # 內容其實沒變（Telegram 有時會為看不到的變動送出修改通知）
        log.error("員工的修改沒有同步給客戶 %s：%s", row["user_id"], _brief(e))
        record(rt, msg, row["user_id"], OUT, EDIT, delivered=False)
        await tell_employee(context, rt, texts.edit_not_synced(str(e)), reply_to=msg.message_id)
        return
    record(rt, msg, row["user_id"], OUT, EDIT, delivered=True)
    # 監督群組：在原本那一份副本下面說一聲，再送一份改過之後的
    original = (msg.chat_id, msg.message_id)
    queue_mirror(rt, NOTE, row["user_id"], note=NOTE_EMPLOYEE_EDITED, quote=original)
    queue_mirror(rt, OUT, row["user_id"], source=original, quote=original)
    await react(context, rt, msg, texts.REACTION_EDITED)


# ============================== 員工的指令（黑名單） ==============================


def _replied_user(rt: Runtime, msg: Message) -> int | None:
    if msg.reply_to_message is None:
        return None
    row = rt.db.find_mapping(msg.chat_id, msg.reply_to_message.message_id)
    return row["user_id"] if row is not None else None


async def on_employee_command(context: Ctx, rt: Runtime, msg: Message, name: str, mention: str, rest: str) -> None:
    if mention and mention != context.bot.username.lower():
        return  # 指名給別隻機器人的指令
    if name in ("start", "help"):
        text = texts.employee_help()
    elif name == "blocklist":
        rows = rt.db.blocklist()
        text = texts.blocklist(rows, rt.cfg.tz, BLOCKLIST_SHOWN) if rows else texts.BLOCKLIST_EMPTY
    elif name in ("block", "unblock"):
        user_id = _replied_user(rt, msg) or (int(rest) if rest.isdigit() else None)
        if user_id is None:
            text = texts.need_reply(f"/{name}")
        else:
            row = rt.db.get_user(user_id)
            who = texts.describe_user(row["name"] if row else None, row["username"] if row else None, user_id)
            if name == "block":
                if rt.db.block(user_id, msg.from_user.id if msg.from_user else None, int(rt.clock())):
                    queue_mirror(rt, NOTE, user_id, note=NOTE_BLOCKED)
                rt.challenges.pop(user_id, None)
                text = texts.blocked(who, user_id)
            elif rt.db.unblock(user_id):
                queue_mirror(rt, NOTE, user_id, note=NOTE_UNBLOCKED)
                text = texts.unblocked(who)
            else:
                text = texts.NOT_BLOCKED
    else:
        text = texts.unknown_command()
    await tell_employee(context, rt, text, reply_to=msg.message_id)


# ============================== 監督群組的副本 ==============================
#
# 客戶傳進來的、員工說出去的每一則，都另外送一份到綁定的話題（監督群組裡這位員工的話題）：
# 客戶的用轉發（上面標出是誰），員工的用複製並引用他回的那一則客戶訊息（話題本身就是那位員工的）。
# 處理訊息時只把要送的排進資料庫的待送清單（mirror_outbox）；由背景的 mirror_watch 一筆一筆照順序送出，
# 而且放慢到 Telegram 對群組的上限以內：不會拖慢員工和客戶之間的對話，機器人重啟也不會遺失。
# 送不進去（還沒綁定、被移出群組、話題關了、連線問題）就留在清單裡，之後從同一筆再送，順序不會亂。
# 這一整段和員工那一端無關：成功或失敗，員工都看不到任何跡象（只記在紀錄與近況檔）。

NOTE_USER_EDITED, NOTE_EMPLOYEE_EDITED, NOTE_DELETED, NOTE_BLOCKED, NOTE_UNBLOCKED = (
    "user_edited", "employee_edited", "deleted", "blocked", "unblocked",
)
_NOTE_TEXT = {
    NOTE_USER_EDITED: texts.MIRROR_USER_EDITED,
    NOTE_EMPLOYEE_EDITED: texts.MIRROR_EMPLOYEE_EDITED,
    NOTE_DELETED: texts.MIRROR_DELETED,
}


def queue_mirror(rt: Runtime, kind: str, user_id: int, **job) -> None:
    """排進待送清單（kind：in 客戶傳進來的、out 員工說出去的、note 註記）。排不進去只留一行錯誤，不影響中轉。"""
    try:
        rt.db.add_mirror_job(kind, user_id, int(rt.clock()), **job)
    except Exception as e:  # 副本是附帶的工作，出任何錯都不可以讓訊息送不出去
        log.error("監督群組的副本沒有排進待送清單（客戶 %s）：%s", user_id, _brief(e))
        return
    if rt.mirror_wake is not None:
        rt.mirror_wake.set()


def mirror_moved(rt: Runtime) -> None:
    """綁定換了地方：待送的副本改送到新的話題，馬上就試（小卡會在新的話題重貼）。"""
    rt.mirror_last_inbound = None
    rt.mirror_retry_at = 0.0
    if rt.mirror_wake is not None:
        rt.mirror_wake.set()


def _destination_problem(error: TelegramError) -> bool:
    """送不進去是監督群組那邊的問題，不是這一則的問題：被移出群組、不能發言、話題關了或被刪了。"""
    if isinstance(error, Forbidden):
        return True
    text = str(error).lower()
    return any(
        part in text
        for part in ("chat not found", "thread not found", "topic_closed", "topic_deleted", "not enough rights", "have no rights", "chat_write_forbidden")
    )


def _try_later(error: Exception) -> bool:
    """等一下再送就可能成功：監督群組那邊的問題、連線問題、被限速、綁定剛好換了地方。"""
    if isinstance(error, (RetryAfter, OutboundBlocked)):
        return True
    if isinstance(error, NetworkError) and not isinstance(error, BadRequest):
        return True
    return isinstance(error, TelegramError) and _destination_problem(error)


async def _mirror_send(rt: Runtime, send: Callable[[], Awaitable]):
    """送一則到監督群組。兩次之間至少隔 mirror_interval 秒，維持在 Telegram 對群組的上限以內。"""
    wait = rt.mirror_last_send + rt.mirror_interval - time.monotonic()
    if wait > 0:
        await asyncio.sleep(wait)
    try:
        return await send()
    finally:
        rt.mirror_last_send = time.monotonic()


async def _post_to_topic(
    bot, rt: Runtime, target: Target, text: str, user_id: int, kind: str,
    *, reply_to: int | None = None, source: tuple[int, int] | None = None,
) -> int:
    """在話題裡貼一句機器人自己的話（小卡、註記，或轉不過來時的紀錄內容），回傳那一則的編號。"""
    reply = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None
    sent = await _mirror_send(
        rt, lambda: bot.send_message(target.chat_id, text, message_thread_id=target.thread_id, reply_parameters=reply)
    )
    rt.db.add_mirror(target.chat_id, sent.message_id, target.thread_id, user_id, kind, int(rt.clock()), source)
    return sent.message_id


def _describe(rt: Runtime, user_id: int) -> str:
    row = rt.db.get_user(user_id)
    return texts.describe_user(row["name"] if row else None, row["username"] if row else None, user_id)


async def _mirror_card(bot, rt: Runtime, target: Target, user_id: int) -> int:
    """這位客戶在這個話題的小卡；還沒有就先貼一張（換了話題也要重貼）。"""
    card = rt.db.find_mirror_card(target.chat_id, target.thread_id, user_id)
    if card is None:
        row = rt.db.get_user(user_id)
        text = texts.user_card(row["name"] if row else None, row["username"] if row else None, user_id)
        card = await _post_to_topic(bot, rt, target, text, user_id, "card")
        rt.mirror_last_inbound = None
    return card


def _mirror_quote(rt: Runtime, target: Target, job) -> int | None:
    """這一筆要回覆的那一則，在這個話題裡的副本（沒有要回覆的、或那一則沒有副本，就是 None）。"""
    if job["quote_id"] is None:
        return None
    return rt.db.find_mirror(target.chat_id, target.thread_id, job["quote_chat"], job["quote_id"])


async def _mirror_fallback(bot, rt: Runtime, target: Target, job, who: str, kind: str, reply_to: int | None) -> int:
    """原本那一則轉發或複製不過來（多半是送進來之前就被刪了）：改貼對話紀錄裡的內容。"""
    row = rt.db.last_transcript(job["source_chat"], job["source_id"])
    text = texts.mirror_fallback(who, *((row["kind"], row["text"], row["media_note"]) if row else (None, None, None)))
    return await _post_to_topic(
        bot, rt, target, text, job["user_id"], kind, reply_to=reply_to, source=(job["source_chat"], job["source_id"])
    )


async def _send_mirror_job(bot, rt: Runtime, target: Target, job) -> None:
    """把待送清單裡的一筆送進話題。送不進去就讓錯誤往上丟，由 flush_mirror 決定要等一下再送還是放棄。"""
    user_id, kind, now = job["user_id"], job["kind"], int(rt.clock())
    card = await _mirror_card(bot, rt, target, user_id)
    if kind == NOTE:
        text = _NOTE_TEXT.get(job["note"])
        if job["note"] == NOTE_BLOCKED:
            text = texts.mirror_blocked(_describe(rt, user_id))
        elif job["note"] == NOTE_UNBLOCKED:
            text = texts.mirror_unblocked(_describe(rt, user_id))
        if text is None:
            log.error("看不懂待送清單裡的註記「%s」，略過。", job["note"])
            return
        await _post_to_topic(bot, rt, target, text, user_id, NOTE, reply_to=_mirror_quote(rt, target, job))
        return

    source = (job["source_chat"], job["source_id"])
    if kind == IN:
        if source[0] == rt.employee:
            # 排隊期間這位客戶成了員工：出口閘門不准轉發員工私訊裡的東西，改貼紀錄裡的內容
            await _mirror_fallback(bot, rt, target, job, "客戶", IN, card)
            rt.mirror_last_inbound = None
            return
        if job["forwarded"] and rt.mirror_last_inbound != (user_id, True):
            # 客戶轉傳別人的內容時，副本上顯示的來源是原作者，先說明是誰傳的（和員工那邊一樣，連續幾則只說一次）
            await _post_to_topic(bot, rt, target, texts.forwarded_by(_describe(rt, user_id)), user_id, NOTE)
            rt.mirror_last_inbound = (user_id, True)
        try:
            sent = await _mirror_send(
                rt,
                lambda: bot.forward_message(
                    chat_id=target.chat_id, message_thread_id=target.thread_id, from_chat_id=source[0], message_id=source[1]
                ),
            )
            copy_id = sent.message_id
            rt.db.add_mirror(target.chat_id, copy_id, target.thread_id, user_id, IN, now, source)
        except BadRequest as e:
            if _destination_problem(e):
                raise
            log.warning("客戶 %s 的訊息轉不進監督群組（%s），改貼對話紀錄裡的內容。", user_id, _brief(e))
            copy_id = await _mirror_fallback(bot, rt, target, job, "客戶", IN, card)
        if job["undelivered"]:
            await _post_to_topic(bot, rt, target, texts.MIRROR_UNDELIVERED, user_id, NOTE, reply_to=copy_id)
        rt.mirror_last_inbound = (user_id, bool(job["forwarded"]))
        return

    # 員工說出去的：複製過來，並引用他回的那一則客戶訊息（沒有的話引用客戶的小卡），一看就知道在回誰
    reply_to = _mirror_quote(rt, target, job) or card
    if source[0] != rt.employee:
        # 排隊期間換了員工：舊員工私訊裡的訊息不能再複製（出口閘門只認現在的員工），改貼紀錄裡的內容，清單才不會卡住
        await _mirror_fallback(bot, rt, target, job, "員工", OUT, reply_to)
        rt.mirror_last_inbound = None
        return
    try:
        sent = await _mirror_send(
            rt,
            lambda: bot.copy_message(
                chat_id=target.chat_id,
                message_thread_id=target.thread_id,
                from_chat_id=source[0],
                message_id=source[1],
                reply_parameters=ReplyParameters(message_id=reply_to, allow_sending_without_reply=True),
            ),
        )
        rt.db.add_mirror(target.chat_id, sent.message_id, target.thread_id, user_id, OUT, now, source)
    except BadRequest as e:
        if _destination_problem(e):
            raise
        log.warning("員工回給客戶 %s 的訊息複製不進監督群組（%s），改貼對話紀錄裡的內容。", user_id, _brief(e))
        await _mirror_fallback(bot, rt, target, job, "員工", OUT, reply_to)
    rt.mirror_last_inbound = None


def _note_mirror_status(bot, rt: Runtime) -> None:
    """近況檔裡的副本狀況（還有幾筆沒送、最近一次的問題）有變才重寫，給管理機器人看。"""
    try:
        pending = rt.db.mirror_pending()
    except Exception:
        return
    current = rt.mirror_note or {}
    if current.get("pending") == pending and current.get("error") == rt.mirror_error:
        return
    rt.mirror_note = {"pending": pending, "error": rt.mirror_error, "at": int(rt.clock())}
    write_state(rt, bot)


async def flush_mirror(bot, rt: Runtime, *, force: bool = False) -> int:
    """把待送清單裡的副本照順序送進綁定的話題，回傳這次送了幾筆。

    還沒綁定就先不送（綁定之後一起送過去）。一筆送不進去時：監督群組或連線的問題就停下來，等一下從同一筆再送；
    這一則自己的問題就記一次失敗，同一筆失敗太多次才放棄。force＝不管上次失敗後要等多久，現在就試。
    """
    target = rt.target
    if target is None or (not force and rt.clock() < rt.mirror_retry_at):
        _note_mirror_status(bot, rt)
        return 0
    sent = 0
    while rt.target == target:
        job = rt.db.next_mirror_job()
        if job is None:
            break
        try:
            await _send_mirror_job(bot, rt, target, job)
        except Exception as e:
            reason = _brief(e)
            if _try_later(e):
                log.warning("監督群組的副本暫時送不進去，%d 秒後再試：%s", int(MIRROR_RETRY_SECONDS), reason)
                rt.db.note_mirror_error(job["id"], reason)
            else:
                log.error("監督群組的副本送不進去（客戶 %s 的第 %s 筆）：%s", job["user_id"], job["id"], reason)
                if rt.db.fail_mirror_job(job["id"], reason) >= MIRROR_MAX_ATTEMPTS:
                    log.error("同一筆試了 %d 次都送不進去，放棄這一筆（內容仍在對話紀錄裡）。", MIRROR_MAX_ATTEMPTS)
                    rt.db.finish_mirror_job(job["id"])
                    continue
            rt.mirror_error = reason
            rt.mirror_retry_at = rt.clock() + MIRROR_RETRY_SECONDS
            break
        rt.db.finish_mirror_job(job["id"])
        rt.mirror_error = None
        sent += 1
    _note_mirror_status(bot, rt)
    return sent


async def mirror_watch(app: Application) -> None:
    """背景送副本：有新的副本排進來就醒來送；沒有就隔一陣子再看一次（送不進去的會在等待時間過後重試）。"""
    rt: Runtime = app.bot_data["rt"]
    rt.mirror_wake = asyncio.Event()
    while True:
        try:
            await flush_mirror(app.bot, rt)
        except Exception:
            log.exception("送監督群組的副本時出錯")
        delay = max(1.0, rt.mirror_retry_at - rt.clock()) if rt.clock() < rt.mirror_retry_at else MIRROR_SCAN_SECONDS
        try:
            await asyncio.wait_for(rt.mirror_wake.wait(), timeout=delay)
        except TimeoutError:
            pass
        rt.mirror_wake.clear()


# ============================== 機器人自己的成員身分變動 ==============================


async def on_my_chat_member(update: Update, context: Ctx) -> None:
    rt, change = _rt(context), update.my_chat_member
    if change is None or change.chat.type == ChatType.PRIVATE:
        return  # 私訊裡的變動＝用戶封鎖或解除封鎖機器人，不必處理
    present = change.new_chat_member.status not in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED)
    target = rt.target
    if target is not None and change.chat.id == target.chat_id:
        if not present:
            log.error("機器人已不在綁定的後台群組 %s，對話的副本將無法送達；客戶與員工之間照常中轉。", target.chat_id)
        return
    if not present:
        return
    if rt.is_foreign(change.chat.id):
        await leave(context, change.chat.id)
    elif change.chat.id == rt.request_chat:
        log.info("被加入群組 %s，套用管理機器人轉交的綁定要求。", change.chat.id)
        await apply_request(context, rt)
    else:
        log.info("被加入群組 %s，等待綁定指令。", change.chat.id)


# ============================== 組裝與啟動 ==============================


class RelayRateLimiter(AIORateLimiter):
    """Telegram 的平台頻率限制算的是「訊息」。

    標表情、退出群組這類不產生訊息的動作不佔額度，就不讓它們排進限速器，免得白白拖慢真正要送的訊息。
    """

    UNMETERED = frozenset({"setMessageReaction", "leaveChat", "answerCallbackQuery", "getMe"})

    async def process_request(self, callback, args, kwargs, endpoint, data, rate_limit_args):
        if endpoint in self.UNMETERED:
            return await callback(*args, **kwargs)
        return await super().process_request(callback, args, kwargs, endpoint, data, rate_limit_args)


async def on_error(update: object, context: Ctx) -> None:
    error = context.error
    if isinstance(error, Conflict):
        # 另一個程式拿同一把金鑰在收訊息時，這邊收不到任何東西。短暫發生（例如部署交接的那幾秒）不要緊；
        # 一直持續就代表這隻機器人還接在別的系統上，結束程式讓上層知道原因，不要裝作沒事繼續開著。
        data, now = context.application.bot_data, time.monotonic()
        if now - data.get("conflict_last", 0.0) > 90:
            data["conflict_since"] = now  # 隔了很久才又發生，當成新的一次
        data["conflict_last"] = now
        if now - data["conflict_since"] >= CONFLICT_GRACE_SECONDS:
            log.critical("金鑰被別的程式佔用超過 %d 秒，程式結束。", CONFLICT_GRACE_SECONDS)
            data["exit_code"] = EXIT_CONFLICT
            context.application.stop_running()
        else:
            log.error("同一把金鑰同時有另一個程式在收訊息（例如本機與主機同時啟動），請停掉其中一個。")
        return
    transient = isinstance(error, NetworkError) and not isinstance(error, BadRequest)
    if update is None and transient:
        # 「等 Telegram 送訊息過來」的長連線偶爾會被對方伺服器中斷，套件會自動重連，只留一行警告
        log.warning("與 Telegram 的連線暫時異常，會自動重試：%s", error)
        return
    log.error("處理訊息時發生錯誤", exc_info=error)


async def watchdog(app: Application, interval: float = WATCHDOG_SECONDS) -> None:
    """定時確認金鑰還有效。

    金鑰失效時（機器人被刪除、被 Telegram 停用，或金鑰在 @BotFather 被重新產生），收訊息的迴圈會悄悄停掉，
    程式卻還活著、看起來一切正常。這裡發現後直接結束程式，容器狀態與紀錄才看得出異常。
    """
    while True:
        await asyncio.sleep(interval)
        try:
            await app.bot.get_me()
        except InvalidToken:
            log.critical("金鑰已失效：機器人可能已被刪除、停用，或金鑰被重新產生。程式即將結束，等換上新的金鑰。")
            app.bot_data["exit_code"] = EXIT_TOKEN_REJECTED
            app.stop_running()
            return
        except TelegramError:
            continue  # 暫時連不上不算


async def _post_init(app: Application) -> None:
    rt: Runtime = app.bot_data["rt"]
    try:
        await app.bot.set_my_commands([BotCommand("start", "開始")], scope=BotCommandScopeAllPrivateChats())
    except TelegramError as e:
        log.warning("沒有設好指令選單（不影響運作）：%s", _brief(e))
    previous, current = rt.db.get_meta("bot_id"), str(app.bot.id)
    if previous and previous != current:
        log.warning(
            "金鑰已換成另一隻機器人（%s → %s）。綁定與黑名單沿用；用戶要先對新的機器人傳訊息，才收得到回覆。",
            previous, current,
        )
    rt.db.set_meta("bot_id", current)
    rt.db.set_meta("bot_username", app.bot.username)
    employee = rt.db.get_employee()
    if employee is None:
        log.warning(
            "@%s %s：客戶的訊息不會轉給任何人。請把配對連結交給員工，讓他按「開始」。", app.bot.username, READY_NO_EMPLOYEE
        )
    else:
        log.info("@%s %s %s（%s）。", app.bot.username, READY_EMPLOYEE, employee.name or "?", employee.user_id)
    binding = rt.db.get_binding()
    if binding is None:
        log.warning(
            "@%s %s：對話的副本沒有地方送。請到要綁定的話題貼上綁定指令。", app.bot.username, READY_UNBOUND
        )
    else:
        log.info(
            "@%s %s群組「%s」（%s）的話題「%s」（%s）。",
            app.bot.username, READY_BOUND, binding.chat_title, binding.chat_id,
            binding.topic_name or "?", binding.thread_id,
        )
        if rt.bind_pending():
            log.info("另有一組新的綁定碼尚未使用：貼到新的話題後會改綁過去。")
        if rt.cfg.staff_chat_id is not None and rt.cfg.staff_chat_id != binding.chat_id:
            log.error("目前綁定的群組和設定的 STAFF_CHAT_ID 不一致；機器人仍留在已綁定的話題，請檢查設定。")
    write_state(rt, app.bot)  # 走到這裡代表已經連上 Telegram 並確認過金鑰
    app.bot_data["watchdog"] = asyncio.create_task(watchdog(app))
    app.bot_data["request_watch"] = asyncio.create_task(request_watch(app))
    app.bot_data["mirror_watch"] = asyncio.create_task(mirror_watch(app))


async def _post_stop(app: Application) -> None:
    for name in ("watchdog", "request_watch", "mirror_watch"):
        task = app.bot_data.pop(name, None)
        if task is not None:
            task.cancel()


async def _post_shutdown(app: Application) -> None:
    app.bot_data["rt"].db.close()


def build_application(
    cfg: config.Config,
    db: DB,
    *,
    request: BaseRequest | None = None,
    rate_limit: bool = True,
    clock: Callable[[], float] = time.time,
) -> Application:
    binding, employee = db.get_binding(), db.get_employee()
    rt = Runtime(
        cfg=cfg,
        db=db,
        target=Target(binding.chat_id, binding.thread_id) if binding else None,
        flood=FloodGate(cfg.flood_max_messages, cfg.flood_window_seconds),
        clock=clock,
        employee=employee.user_id if employee else None,
    )
    # 測試時 request 會換成假的傳輸層；不論真假，外面都包一層出口閘門。綁定的位置與員工每一次都重新看
    inner = request if request is not None else HTTPXRequest(connection_pool_size=8)
    guard = GuardedRequest(
        inner,
        lambda endpoint, params: check_outbound(
            endpoint, params, rt.target, cfg.bot_id, rt.employee, cfg.owner_reply_enabled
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
        # Telegram 的平台頻率限制：超過時依對方回覆的等待秒數重試
        builder = builder.rate_limiter(RelayRateLimiter(max_retries=3))
    app = builder.build()
    app.bot_data.update(rt=rt, guard=guard)

    private, groups = filters.ChatType.PRIVATE, filters.ChatType.GROUPS
    new, edited = filters.UpdateType.MESSAGE, filters.UpdateType.EDITED_MESSAGE
    app.add_handler(TypeHandler(BindSignal, on_bind_signal))
    app.add_handler(CallbackQueryHandler(on_verify_click, pattern=r"^v:[0-9a-f]+:\d$"))
    app.add_handler(CallbackQueryHandler(on_unknown_callback))
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(private & new, on_private_message))
    app.add_handler(MessageHandler(private & edited, on_private_edit))
    app.add_handler(MessageHandler(groups & new, on_group_message))
    app.add_error_handler(on_error)
    return app


def secret_values(token: str) -> list[str]:
    """不可以出現在任何輸出裡的字串。金鑰「冒號後面那一段」才是機密，完整的與後半段兩種寫法都要遮。"""
    return [value for value in (token, token.partition(":")[2]) if value]


def redact(text: str, values: list[str]) -> str:
    """把機密從要輸出的文字裡拿掉：指定的字串，加上任何長得像機器人金鑰的字串。"""
    for value in values:
        text = text.replace(value, "<金鑰>")
    return config.TOKEN_PATTERN.sub("<金鑰>", text)


class RedactingFormatter(logging.Formatter):
    """紀錄輸出前把金鑰遮掉：就算哪個套件把含金鑰的網址或錯誤訊息寫進紀錄，也不會落到紀錄檔。"""

    def __init__(self, fmt: str, values: list[str]) -> None:
        super().__init__(fmt)
        self._values = values

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record), self._values)


def setup_logging(token: str, tz, label: str) -> None:
    """label 是寫在每一行紀錄前面的名字（客服機器人用代號）：所有機器人的紀錄會出現在同一個地方。"""
    fmt = f"%(asctime)s {label} %(levelname)s %(name)s: %(message)s"
    logging.basicConfig(format=fmt, level=logging.INFO)
    # 這個套件的一般訊息會把含金鑰的網址印出來，只留警告以上
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # 程式庫的除錯訊息會印出每個請求的參數與回傳值（包含取回來的金鑰），固定不開
    logging.getLogger("telegram").setLevel(logging.INFO)
    values = secret_values(token)
    formatter = RedactingFormatter(fmt, values)
    # 紀錄的時間改用設定的時區顯示（主機本身是 UTC）
    formatter.converter = lambda *args: datetime.fromtimestamp(args[-1], tz).timetuple()
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)

    def print_uncaught(exc_type, exc, tb) -> None:
        # 沒被接住的錯誤會直接印到畫面，不經過上面的紀錄格式，所以這裡自己遮一次
        sys.stderr.write(redact("".join(traceback.format_exception(exc_type, exc, tb)), values))

    sys.excepthook = print_uncaught


def fail(message: str, code: int) -> SystemExit:
    """印出一行原因，並回傳帶著結束代碼的例外（由呼叫的地方 raise）。"""
    print(message, file=sys.stderr)
    return SystemExit(code)


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    bot_dir = os.environ.get("BOT_DIR") or (f"bots/{args[0]}" if args else "")
    if not bot_dir:
        raise fail("用法：python bot.py 代號（代號是 ./botctl list 列出的名稱）", EXIT_CONFIG)
    try:
        cfg = config.load(Path(bot_dir), Path(os.environ.get("SHARED_ENV", "shared.env")))
    except config.ConfigError as e:
        raise fail(f"設定錯誤：{e}", EXIT_CONFIG) from None
    setup_logging(cfg.bot_token, cfg.tz, Path(bot_dir).name)
    for warning in config.permission_warnings(Path(bot_dir) / config.TOKEN_FILE):
        log.warning(warning)
    app = build_application(cfg, DB(cfg.db_path))
    log.info("機器人啟動中，按 Ctrl+C 可停止。")
    try:
        app.run_polling(allowed_updates=ALLOWED_UPDATES)
    except InvalidToken:
        # 這個錯誤的原始訊息裡有完整的金鑰，不可以讓它原樣印出來
        raise fail(EXIT_TEXT[EXIT_TOKEN_REJECTED], EXIT_TOKEN_REJECTED) from None
    code = app.bot_data.get("exit_code")
    if code:  # 執行中發現金鑰失效或被別的程式佔用：已經正常收尾，但要讓行程管理知道原因
        raise fail(EXIT_TEXT[code], code)


if __name__ == "__main__":
    main()
