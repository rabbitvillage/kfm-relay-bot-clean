"""測試共用的假物件：假的 Telegram 傳輸層，與各種模擬出來的更新。

所有測試都不會真的連到 Telegram。
"""
from __future__ import annotations

import itertools
import json
import time
from zoneinfo import ZoneInfo

from telegram.request import BaseRequest

import config
import texts

TZ = ZoneInfo("Asia/Taipei")
_ids = itertools.count(1000)

BOT = {
    "id": 4242,
    "is_bot": True,
    "first_name": "客服A",
    "username": "relay_test_bot",
    "can_join_groups": True,
    "can_read_all_group_messages": False,  # 隱私模式開啟，和實際申請到的機器人一樣
    "supports_inline_queries": False,
}
OTHER_BOT = {"id": 4343, "is_bot": True, "first_name": "客服B", "username": "relay_other_bot"}
# 客服以群組名義（匿名管理員）或以頻道名義發言時，Telegram 把發言者標成這兩個特殊帳號
ANONYMOUS_ADMIN = {"id": 1087968824, "is_bot": True, "first_name": "Group", "username": "GroupAnonymousBot"}
CHANNEL_SENDER = {"id": 136817688, "is_bot": True, "first_name": "Channel", "username": "Channel_Bot"}

OWNER = {"id": 297, "first_name": "業主", "username": "boss"}  # 業主名單裡的人
OWNER2 = {"id": 298, "first_name": "合夥人"}
ALICE = {"id": 100, "first_name": "小明", "username": "ming"}
BOB = {"id": 200, "first_name": "小華"}
AGENT = {"id": 900, "first_name": "客服甲", "username": "agent_jia"}
AGENT2 = {"id": 901, "first_name": "客服乙"}
EMPLOYEE = {"id": 800, "first_name": "員工小李", "username": "li_staff"}  # 配發到這隻機器人的員工
EMPLOYEE2 = {"id": 801, "first_name": "員工小王"}  # 換人之後的新員工

STAFF_CHAT = {"id": -100_1111111111, "type": "supergroup", "title": "雙向管理客服系統", "is_forum": True}
OTHER_CHAT = {"id": -100_2222222222, "type": "supergroup", "title": "別的群組", "is_forum": True}
PLAIN_GROUP = {"id": -100_3333333333, "type": "supergroup", "title": "沒有話題的群組"}
TOPIC = 7  # 綁定的話題
OTHER_TOPIC = 9  # 同一個群組裡，別隻機器人負責的話題
TOPIC_NAME = "客服 A"
BIND_CODE = "ABCD-EFGH-JKMN"
NEW_BIND_CODE = "PQRS-TUVW-XYZ2"
ASSIGN_CODE = "MNPQ-RSTU-VWXY"  # 配發給員工的配對碼
NEW_ASSIGN_CODE = "HJKM-NPQR-STUV"

_ADMIN_RIGHTS = dict.fromkeys(
    (
        "can_be_edited",
        "is_anonymous",
        "can_manage_chat",
        "can_delete_messages",
        "can_manage_video_chats",
        "can_restrict_members",
        "can_promote_members",
        "can_change_info",
        "can_invite_users",
        "can_post_stories",
        "can_edit_stories",
        "can_delete_stories",
    ),
    False,
)


def now() -> int:
    return int(time.time())


def make_cfg(**overrides) -> config.Config:
    values = dict(
        bot_token="4242:" + "T" * 35,
        bind_code=config.normalize_code(BIND_CODE),
        db_path=":memory:",
        tz=TZ,
        welcome_text=texts.DEFAULT_WELCOME,
        verify_enabled=False,  # 多數測試在看中轉本身；驗證另外測
        flood_max_messages=10,
        flood_window_seconds=60,
    )
    values.update(overrides)
    return config.Config(**values)


def member(status: str, user: dict = BOT) -> dict:
    """一筆群組成員資料（機器人自己在群組裡的身分）。"""
    data = {"status": status, "user": user}
    if status == "administrator":
        data.update(_ADMIN_RIGHTS)
    if status == "kicked":
        data["until_date"] = 0
    return data


class FakeRequest(BaseRequest):
    """攔下機器人要送給 Telegram 的每一個請求並記錄下來。

    errors 可以指定某個動作要回報的錯誤：
      文字＝每次都以 400 失敗；
      （狀態碼, 說明）或（狀態碼, 說明, 附加參數）＝指定的錯誤；
      例外物件＝連線層的錯誤（例如逾時），直接丟出；
      函式＝依這次請求的參數決定（回傳上述任一種，或回傳 None 表示成功）。
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []  # 目前這一步送出的請求：（動作名稱, 參數）
        self.log: list[tuple[str, dict]] = []  # 整個測試送出的所有請求，不會清空
        self.errors: dict = {}
        self.bot_is_admin = True
        self.copy_message_id: int | None = None  # 設成 0 可模擬「Telegram 還沒真正送出，沒有編號」
        self.me = dict(BOT)  # 這隻機器人自己的資料；測試可以改（例如開啟代管模式）
        self.managed_tokens: dict[int, str] = {}  # 代管功能：機器人編號 -> 目前的金鑰
        self.access_restricted = False  # 代管功能：新機器人是不是只開放給指定的人
        self.admin_rights: dict = {}  # 查成員身分時，管理員多帶的權限（例如 can_manage_topics）
        self.chats: dict[int, dict] = {}  # 查群組資訊時認得的群組；不在這裡的一律回「找不到」

    async def initialize(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass

    @property
    def read_timeout(self) -> float:
        return 1.0

    async def do_request(self, url, method, request_data=None, *args, **kwargs) -> tuple[int, bytes]:
        api = url.rsplit("/", 1)[-1]
        params = dict(request_data.parameters) if request_data else {}
        self.calls.append((api, params))
        self.log.append((api, params))

        error = self.errors.get(api)
        if callable(error):
            error = error(params)
        if isinstance(error, Exception):
            raise error
        if error:
            code, description, extra = (400, error, None) if isinstance(error, str) else (*error, None)[:3]
            body = {"ok": False, "error_code": code, "description": description}
            if extra:
                body["parameters"] = extra
            return code, json.dumps(body).encode()

        chat_id = int(params.get("chat_id") or 0)
        chat = {"id": chat_id, "type": "private" if chat_id > 0 else "supergroup"}
        if api == "getMe":
            result = self.me
        elif api == "getManagedBotToken":
            result = self.managed_tokens[int(params["user_id"])]
        elif api == "replaceManagedBotToken":
            bot_id = int(params["user_id"])
            result = self.managed_tokens[bot_id] = f"{bot_id}:" + "R" * 35  # 重新產生的金鑰
        elif api == "getManagedBotAccessSettings":
            result = {"is_access_restricted": self.access_restricted}
        elif api in ("sendMessage", "editMessageText", "editMessageCaption", "forwardMessage"):
            message_id = params.get("message_id") if api.startswith("edit") else next(_ids)
            result = {"message_id": message_id, "date": now(), "chat": chat, "text": params.get("text", "")}
            if "message_thread_id" in params:
                result.update(message_thread_id=params["message_thread_id"], is_topic_message=True)
            if api == "forwardMessage":
                # 用戶可以隱藏轉發來源，所以不能靠這個欄位認人，要靠對應表
                result["forward_origin"] = {"type": "hidden_user", "date": now(), "sender_user_name": "某用戶"}
            params["_message_id"] = message_id  # 方便測試核對「送出去的那一則」的編號
        elif api == "copyMessage":
            message_id = next(_ids) if self.copy_message_id is None else self.copy_message_id
            result = {"message_id": message_id}
            params["_message_id"] = message_id
        elif api == "getChatMember":
            result = member("administrator" if self.bot_is_admin else "member", self.me)
            if self.bot_is_admin:
                result.update(self.admin_rights)
        elif api == "getChat":
            if chat_id not in self.chats:
                return 400, json.dumps({"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}).encode()
            result = full_chat(self.chats[chat_id])
        elif api == "createForumTopic":
            thread_id = next(_ids)
            result = {"message_thread_id": thread_id, "name": params["name"], "icon_color": 7322096}
            params["_thread_id"] = thread_id
        else:
            result = True
        return 200, json.dumps({"ok": True, "result": result}).encode()


def full_chat(chat: dict) -> dict:
    """查群組資訊（getChat）的回傳值：一般的群組資料，加上 Telegram 規定一定要有的幾個欄位。"""
    gifts = dict.fromkeys(("unlimited_gifts", "limited_gifts", "unique_gifts", "premium_subscription", "gifts_from_channels"), False)
    return {"is_forum": False, **chat, "accent_color_id": 0, "max_reaction_count": 11, "accepted_gift_types": gifts}


def _with_text(message: dict, text: str | None) -> dict:
    if text is not None:
        message["text"] = text
        if text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    return message


def user_message(
    user: dict,
    text: str | None = None,
    *,
    message_id: int | None = None,
    reply_to: int | None = None,
    reply_from: dict | None = None,
    **content,
) -> dict:
    """模擬有人私訊機器人（客戶或員工）：文字、指令，或其他內容（例如 photo=...）。

    reply_to 是被回覆那一則的編號（員工回覆客戶時用）；reply_from 是那一則的作者，預設是機器人自己。
    """
    chat = {"id": user["id"], "type": "private"}
    message = {
        "message_id": message_id or next(_ids),
        "date": now(),
        "chat": chat,
        "from": {"is_bot": False, **user},
        **content,
    }
    if reply_to is not None:
        message["reply_to_message"] = {"message_id": reply_to, "date": now(), "chat": dict(chat), "from": {"is_bot": False, **(reply_from or BOT)}}
    return {"update_id": next(_ids), "message": _with_text(message, text)}


def user_edit(user: dict, message_id: int, text: str | None, **content) -> dict:
    """模擬有人修改了先前私訊機器人的訊息。"""
    update = user_message(user, text, message_id=message_id, **content)
    update["message"]["edit_date"] = now()
    return {"update_id": update["update_id"], "edited_message": update["message"]}


def group_message(
    sender: dict,
    text: str | None = None,
    *,
    chat: dict = STAFF_CHAT,
    topic: int | None = TOPIC,
    reply_to: int | None = None,
    reply_from: dict | None = None,
    message_id: int | None = None,
    **content,
) -> dict:
    """模擬有人在群組發言。topic=None 代表不在任何話題裡（「一般」或沒有話題的群組）。

    reply_to 是被回覆那一則的編號；reply_from 是那一則的作者（要模擬「回覆機器人的訊息」時填 BOT）。
    """
    message = {
        "message_id": message_id or next(_ids),
        "date": now(),
        "chat": dict(chat),
        "from": {"is_bot": False, **sender},
        **content,
    }
    if topic is not None:
        message.update(message_thread_id=topic, is_topic_message=True)
    if reply_to is not None:
        message["reply_to_message"] = {"message_id": reply_to, "date": now(), "chat": dict(chat)}
        if reply_from is not None:
            message["reply_to_message"]["from"] = dict(reply_from)
    elif topic is not None:
        # 實際行為（官方文件沒寫）：話題裡沒有回覆任何訊息的發言，會帶著「建立話題」那一則當回覆對象
        message["reply_to_message"] = {
            "message_id": topic,
            "date": now(),
            "chat": dict(chat),
            "forum_topic_created": {"name": TOPIC_NAME, "icon_color": 7322096},
        }
    return {"update_id": next(_ids), "message": _with_text(message, text)}


def group_edit(sender: dict, message_id: int, text: str | None = None, **kwargs) -> dict:
    """模擬有人修改了先前在群組發過的訊息。"""
    update = group_message(sender, text, message_id=message_id, **kwargs)
    update["message"]["edit_date"] = now()
    return {"update_id": update["update_id"], "edited_message": update["message"]}


def click(user: dict, data: str, message_id: int = 500) -> dict:
    """模擬用戶按下機器人訊息上的按鈕。"""
    return {
        "update_id": next(_ids),
        "callback_query": {
            "id": str(next(_ids)),
            "from": {"is_bot": False, **user},
            "chat_instance": "test",
            "data": data,
            "message": {
                "message_id": message_id,
                "date": now(),
                "chat": {"id": user["id"], "type": "private"},
                "text": "驗證題",
            },
        },
    }


def my_chat_member(chat: dict, status: str, old_status: str = "left", by: dict = AGENT) -> dict:
    """模擬機器人自己在某個對話裡的身分改變（被加入、被設為管理員、被移除…）。"""
    return {
        "update_id": next(_ids),
        "my_chat_member": {
            "chat": dict(chat),
            "from": {"is_bot": False, **by},
            "date": now(),
            "old_chat_member": member(old_status),
            "new_chat_member": member(status),
        },
    }


def managed_bot_update(creator: dict, bot: dict) -> dict:
    """模擬 Telegram 的通知：有人透過管理機器人建立了新的機器人，或代管中的機器人有變動。"""
    return {
        "update_id": next(_ids),
        "managed_bot": {"user": {"is_bot": False, **creator}, "bot": {"is_bot": True, **bot}},
    }


def service_message(chat: dict, sender: dict, *, topic: int | None = None, **content) -> dict:
    """模擬群組裡的系統訊息，例如有人建立話題（forum_topic_created=...）或群組升級成超級群組（migrate_to_chat_id=...）。"""
    message = {"message_id": topic or next(_ids), "date": now(), "chat": dict(chat), "from": {"is_bot": False, **sender}, **content}
    if topic is not None:
        message.update(message_thread_id=topic, is_topic_message=True)
    return {"update_id": next(_ids), "message": message}
