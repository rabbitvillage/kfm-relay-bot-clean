"""出口閘門：機器人「能對外做什麼」的最後一道檢查。

機器人要送給 Telegram 的每一個請求，都會先經過這裡。這裡只認白名單，而且兩種機器人各有一套規則：

客服機器人（check_outbound）。監督版裡員工在自己和機器人的私訊裡收發：
- 客戶 → 員工：只能把客戶的訊息「轉發」到員工的私訊（員工要看得到是誰傳的）。
- 員工 → 客戶：只能把員工的訊息「複製」過去，不能「轉發」（轉發會顯示員工的名稱與帳號）。
- 副本：客戶的訊息可以「轉發」、員工的訊息可以「複製」到監督群組裡綁定的話題；只能送到那個話題。
- 對後台群組（監督群組）：只能在「綁定的群組＋綁定的話題」發言；那裡的任何內容都不會被送到員工的私訊。
- 業主插話（預設關閉）：開啟時，監督群組裡的訊息才可以複製給客戶，給客戶的文字也才可以帶引用
  （機器人自己對客戶說的話從不引用，帶引用的只可能是插話）。關閉時這兩種一律擋下。
- 其他群組：唯一能做的事是退出。

管理機器人（check_manager_outbound）：
- 只能私訊業主名單裡的人，也只能刪除他們私訊裡的訊息（用來刪掉業主貼上的金鑰）。
- 在後台群組裡不能發言：只能查群組資訊、查自己的權限；後台群組設定好之後，還可以建立話題。
- 被加進其他群組，唯一能做的事是退出。

處理流程就算寫錯，違規的請求也送不出去。
要放寬這裡的任何一條，請同時更新 meta-tests/risk/ 裡的白名單快照，確認是有意的。
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass

from telegram.error import TelegramError
from telegram.request import BaseRequest, RequestData

import config

log = logging.getLogger("guard")


@dataclass(frozen=True)
class Target:
    """綁定的位置：後台群組，以及其中的一個話題。"""

    chat_id: int
    thread_id: int


class OutboundBlocked(TelegramError):
    """請求被出口閘門擋下。

    繼承 TelegramError 是因為傳輸層丟出其他種類的例外時，程式庫會把它包成「網路錯誤」，
    看起來像暫時性的問題；被閘門擋下代表程式寫錯，不該被當成網路問題。
    """


# ---------- 客服機器人 ----------

# 不針對任何對話的動作
NO_CHAT = frozenset({"getMe", "getUpdates", "deleteWebhook", "setMyCommands", "answerCallbackQuery"})
# 只能對用戶私訊做的動作：修改機器人自己發給用戶的訊息
PRIVATE_ONLY = frozenset({"editMessageText", "editMessageCaption"})
# 針對某個對話、而且各有方向限制的動作（規則寫在 check_outbound 裡）
DIRECTED = frozenset({"sendMessage", "forwardMessage", "copyMessage", "setMessageReaction", "leaveChat"})
ALLOWED_ENDPOINTS = NO_CHAT | PRIVATE_ONLY | DIRECTED

# ---------- 管理機器人 ----------

# 不針對任何對話的動作。後四個是 Telegram 的代管功能，只對「由它代管的機器人」有效：
# 取得金鑰、重新產生金鑰、查看與設定「這隻機器人開放給誰用」。
MANAGER_NO_CHAT = frozenset(
    {
        "getMe",
        "getUpdates",
        "deleteWebhook",
        "setMyCommands",
        "answerCallbackQuery",
        "getManagedBotToken",
        "replaceManagedBotToken",
        "getManagedBotAccessSettings",
        "setManagedBotAccessSettings",
    }
)
# 只能在業主的私訊裡做的動作
MANAGER_OWNER_CHAT = frozenset({"sendMessage", "editMessageText", "deleteMessage"})
# 只能對後台群組做的動作：查群組資訊（有沒有開話題）、查自己的權限、建立話題（要等後台群組設定好）。都不會在群組裡發言
MANAGER_STAFF_CHAT = frozenset({"getChat", "getChatMember", "createForumTopic"})
MANAGER_ALLOWED_ENDPOINTS = MANAGER_NO_CHAT | MANAGER_OWNER_CHAT | MANAGER_STAFF_CHAT | {"leaveChat"}


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _check_common(endpoint: str, params: Mapping[str, object], allowed: Collection[str]) -> None:
    """兩種機器人都適用的規則。"""
    if endpoint not in allowed:
        raise OutboundBlocked(f"出口閘門擋下 {endpoint}：不在允許的動作清單內")
    if "inline_message_id" in params or "business_connection_id" in params:
        raise OutboundBlocked(f"出口閘門擋下 {endpoint}：不使用行內訊息或商業帳號連線")
    reply = params.get("reply_parameters")
    if isinstance(reply, Mapping) and "chat_id" in reply:
        raise OutboundBlocked(f"出口閘門擋下 {endpoint}：不可引用別的對話裡的訊息（會把那一則的作者顯示給收件人）")
    if endpoint == "deleteWebhook" and params.get("drop_pending_updates"):
        raise OutboundBlocked(f"出口閘門擋下 {endpoint}：不可丟棄還沒處理的訊息")


def check_outbound(
    endpoint: str,
    params: Mapping[str, object],
    target: Target | None,
    bot_id: int | None = None,
    employee_id: int | None = None,
    owner_reply: bool = False,
) -> None:
    """客服機器人的規則。允許就安靜返回；不允許就丟出 OutboundBlocked。

    endpoint 是 Telegram 的動作名稱（例如 sendMessage），params 是這次請求的參數，
    target 是目前綁定的位置（None 代表尚未綁定，此時不能對任何群組發言），
    bot_id 是機器人自己的編號（目前的規則用不到，保留給呼叫的地方一致），
    employee_id 是配發到的員工（None 代表還沒配發，此時沒有任何訊息可以轉發或複製），
    owner_reply 是業主插話開了沒（共用設定 OWNER_REPLY_ENABLED，預設關閉）。
    """

    def blocked(reason: str) -> OutboundBlocked:
        return OutboundBlocked(f"出口閘門擋下 {endpoint}：{reason}")

    _check_common(endpoint, params, ALLOWED_ENDPOINTS)
    if endpoint in NO_CHAT:
        if "chat_id" in params:
            raise blocked("這個動作不該指定對象")
        scope = params.get("scope")
        if endpoint == "setMyCommands" and isinstance(scope, Mapping) and "chat_id" in scope:
            raise blocked("指令選單只設定在用戶私訊，不針對個別對話")
        return

    chat_id = _as_int(params.get("chat_id"))
    if chat_id is None:
        raise blocked("沒有明確的數字對象")

    private = chat_id > 0  # 正數是私訊（客戶或員工），負數是群組或頻道
    to_employee = employee_id is not None and chat_id == employee_id
    in_staff_chat = target is not None and chat_id == target.chat_id
    in_topic = in_staff_chat and _as_int(params.get("message_thread_id")) == target.thread_id
    source = _as_int(params.get("from_chat_id"))
    to_user = private and not to_employee  # 客戶的私訊
    from_staff_chat = target is not None and source == target.chat_id  # 來源是監督群組

    if endpoint == "leaveChat":
        # 只能退出「不是綁定對象」的群組；程式寫錯也不會把自己踢出後台群組
        allowed = chat_id < 0 and not in_staff_chat
    elif endpoint == "forwardMessage":
        # 轉發的來源只能是客戶的私訊；去處是員工的私訊，或監督群組裡綁定的話題（副本）
        from_user = source is not None and source > 0 and source != employee_id
        allowed = from_user and (to_employee or in_topic)
    elif endpoint == "copyMessage":
        # 複製的來源只能是員工的私訊，去處是客戶的私訊，或監督群組裡綁定的話題（副本）；
        # 業主插話開啟時，監督群組裡的訊息也可以複製給客戶（從來不會給員工）
        from_employee = employee_id is not None and source == employee_id
        allowed = (from_employee and (to_user or in_topic)) or (owner_reply and from_staff_chat and to_user)
    elif endpoint == "sendMessage":
        # 給客戶的文字帶著引用，只可能是業主插話：插話關閉時擋下
        quoted = isinstance(params.get("reply_parameters"), Mapping)
        allowed = (private or in_topic) and (owner_reply or not (to_user and quoted))
    elif endpoint in PRIVATE_ONLY:
        allowed = private
    else:  # setMessageReaction：只在員工私訊裡員工的訊息上標「已送達」，不產生新訊息
        allowed = to_employee

    if not allowed:
        raise blocked(f"對象 {chat_id} 不在允許範圍內")


def check_manager_outbound(
    endpoint: str,
    params: Mapping[str, object],
    owner_ids: Collection[int],
    staff_chat_id: int | None = None,
    staff_ready: bool = False,
    bot_id: int | None = None,
) -> None:
    """管理機器人的規則：只跟業主名單裡的人私訊；對後台群組只查不說。

    staff_chat_id 是業主把它加進去的後台群組（None＝還沒有）；staff_ready 是那個群組設定好了沒（開了話題、
    它有管理話題的權限）；bot_id 是它自己的編號（有給的話，查成員身分只能查自己）。
    """

    def blocked(reason: str) -> OutboundBlocked:
        return OutboundBlocked(f"出口閘門擋下 {endpoint}：{reason}")

    _check_common(endpoint, params, MANAGER_ALLOWED_ENDPOINTS)
    # 管理機器人會經手別隻機器人的金鑰，所以多一條：它送出去的任何文字裡都不可以有金鑰
    if any(isinstance(value, str) and config.TOKEN_PATTERN.search(value) for value in params.values()):
        raise blocked("送出的內容裡有金鑰")
    if endpoint in MANAGER_NO_CHAT:
        if "chat_id" in params:
            raise blocked("這個動作不該指定對象")
        scope = params.get("scope")
        if endpoint == "setMyCommands" and isinstance(scope, Mapping) and "chat_id" in scope:
            if _as_int(scope["chat_id"]) not in owner_ids:
                raise blocked("指令選單只設定給業主")
        return

    chat_id = _as_int(params.get("chat_id"))
    if chat_id is None:
        raise blocked("沒有明確的數字對象")
    if endpoint == "leaveChat":
        # 程式寫錯也不會把自己踢出後台群組
        if chat_id >= 0 or chat_id == staff_chat_id:
            raise blocked(f"不可以退出對象 {chat_id}")
        return
    if endpoint in MANAGER_STAFF_CHAT:
        allowed = staff_chat_id is not None and chat_id == staff_chat_id
        if endpoint == "getChatMember":
            allowed = allowed and (bot_id is None or _as_int(params.get("user_id")) == bot_id)
        elif endpoint == "createForumTopic":
            allowed = allowed and staff_ready
        if not allowed:
            raise blocked(f"對象 {chat_id} 不是設定好的後台群組")
        return
    if chat_id not in owner_ids:
        raise blocked(f"對象 {chat_id} 不是業主")


class GuardedRequest(BaseRequest):
    """包在真正的傳輸層外面：每個請求送出前先過一次檢查。

    程式庫所有的請求最後都會呼叫傳輸層的 do_request，所以包這一層就不會有漏網之魚。
    check 是檢查用的函式，收到（動作名稱, 參數），不允許時丟出 OutboundBlocked；
    它在每次請求時才呼叫，所以綁定之類會在執行中改變的狀態，都是用當下的值判斷。
    """

    def __init__(self, inner: BaseRequest, check: Callable[[str, Mapping[str, object]], None]) -> None:
        self._inner = inner
        self._check = check
        # 被擋下的請求。正常運作時永遠是空的；有東西代表處理流程寫錯了（測試會檢查這一點，
        # 因為處理流程在送不出去時只會記錄並提示，不會讓錯誤往上冒）。
        self.blocked: list[str] = []

    async def initialize(self) -> None:
        await self._inner.initialize()

    async def shutdown(self) -> None:
        await self._inner.shutdown()

    @property
    def read_timeout(self) -> float | None:
        return self._inner.read_timeout

    async def do_request(
        self, url: str, method: str, request_data: RequestData | None = None, **kwargs
    ) -> tuple[int, bytes]:
        endpoint = url.rsplit("/", 1)[-1]
        try:
            if method != "POST":
                raise OutboundBlocked("出口閘門擋下一個下載檔案的請求：機器人不下載任何檔案")
            if request_data is not None and request_data.contains_files:
                raise OutboundBlocked(f"出口閘門擋下 {endpoint}：機器人不上傳任何檔案")
            self._check(endpoint, request_data.parameters if request_data else {})
        except OutboundBlocked as e:
            self.blocked.append(str(e))
            log.error("%s", e)
            raise
        return await self._inner.do_request(url=url, method=method, request_data=request_data, **kwargs)
