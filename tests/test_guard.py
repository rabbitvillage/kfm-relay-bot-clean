"""出口閘門測試：逐條確認哪些請求放行、哪些擋下。

這是幾個承諾的最後一道防線（監督版：員工在自己和機器人的私訊裡收發，對話的副本送進監督群組裡綁定的話題）：
- 轉發的來源只能是客戶的私訊，去處只能是員工的私訊或綁定的話題；員工的訊息絕不被轉發（轉發會露出員工的帳號）。
- 複製的來源只能是員工的私訊，去處只能是客戶的私訊或綁定的話題；後台群組裡的內容送不到客戶或員工那邊。
- 機器人在後台只在綁定的話題說話。
"""
import unittest

from telegram import Bot, InputFile
from telegram.error import NetworkError, TelegramError
from telegram.request import RequestData
from telegram.request._requestparameter import RequestParameter

from guard import (
    ALLOWED_ENDPOINTS,
    MANAGER_ALLOWED_ENDPOINTS,
    GuardedRequest,
    OutboundBlocked,
    Target,
    check_manager_outbound,
    check_outbound,
)
from tests.fakes import FakeRequest

GROUP, TOPIC, OTHER_GROUP, USER, ME = -100111, 7, -100222, 100, 4242
EMPLOYEE, OTHER_USER = 800, 200
TARGET = Target(GROUP, TOPIC)

ALLOWED = [
    ("查自己的身分", "getMe", {}),
    ("收更新", "getUpdates", {"timeout": 10}),
    ("取消網路回呼（不丟訊息）", "deleteWebhook", {}),
    ("設定私訊的指令選單", "setMyCommands", {"commands": [], "scope": {"type": "all_private_chats"}}),
    ("回應按鈕點擊", "answerCallbackQuery", {"callback_query_id": "1"}),
    ("私訊客戶", "sendMessage", {"chat_id": USER, "text": "您好"}),
    ("私訊員工", "sendMessage", {"chat_id": EMPLOYEE, "text": "🆕 新客戶"}),
    ("回覆員工的某一則", "sendMessage", {"chat_id": EMPLOYEE, "text": "這則沒有送出", "reply_parameters": {"message_id": 5}}),
    ("在綁定的話題發言", "sendMessage", {"chat_id": GROUP, "message_thread_id": TOPIC, "text": "已綁定"}),
    ("對象用字串表示也認得", "sendMessage", {"chat_id": str(GROUP), "message_thread_id": str(TOPIC), "text": "已綁定"}),
    ("在話題裡回覆某一則", "sendMessage", {"chat_id": GROUP, "message_thread_id": TOPIC, "text": "x", "reply_parameters": {"message_id": 5}}),
    ("把客戶的訊息轉發給員工", "forwardMessage", {"chat_id": EMPLOYEE, "from_chat_id": USER, "message_id": 1}),
    ("把員工的訊息複製給客戶", "copyMessage", {"chat_id": USER, "from_chat_id": EMPLOYEE, "message_id": 1}),
    ("副本：把客戶的訊息轉發進綁定的話題", "forwardMessage", {"chat_id": GROUP, "message_thread_id": TOPIC, "from_chat_id": USER, "message_id": 1}),
    ("副本：把員工的訊息複製進綁定的話題", "copyMessage", {"chat_id": GROUP, "message_thread_id": TOPIC, "from_chat_id": EMPLOYEE, "message_id": 1, "reply_parameters": {"message_id": 5}}),
    ("修改客戶那邊的文字", "editMessageText", {"chat_id": USER, "message_id": 5, "text": "x"}),
    ("修改客戶那邊的圖說", "editMessageCaption", {"chat_id": USER, "message_id": 5}),
    ("在員工的訊息上標表情", "setMessageReaction", {"chat_id": EMPLOYEE, "message_id": 5}),
    ("退出別的群組", "leaveChat", {"chat_id": OTHER_GROUP}),
]

BLOCKED = [
    ("發到綁定群組但沒指定話題（會落在「一般」）", "sendMessage", {"chat_id": GROUP, "text": "x"}),
    ("發到同群組的別的話題", "sendMessage", {"chat_id": GROUP, "message_thread_id": 9, "text": "x"}),
    ("發到別的群組", "sendMessage", {"chat_id": OTHER_GROUP, "message_thread_id": TOPIC, "text": "x"}),
    ("用帳號名稱指定對象", "sendMessage", {"chat_id": "@somechannel", "text": "x"}),
    ("沒有對象", "sendMessage", {"text": "x"}),
    ("對象不是數字", "sendMessage", {"chat_id": True, "text": "x"}),
    ("把員工的訊息轉發給客戶（會露出員工的帳號）", "forwardMessage", {"chat_id": USER, "from_chat_id": EMPLOYEE, "message_id": 1}),
    ("把客戶的訊息轉發給另一位客戶", "forwardMessage", {"chat_id": OTHER_USER, "from_chat_id": USER, "message_id": 1}),
    ("把員工的訊息轉發回員工自己", "forwardMessage", {"chat_id": EMPLOYEE, "from_chat_id": EMPLOYEE, "message_id": 1}),
    ("把後台群組的訊息轉發給員工", "forwardMessage", {"chat_id": EMPLOYEE, "from_chat_id": GROUP, "message_id": 1}),
    ("在群組裡互相轉發", "forwardMessage", {"chat_id": GROUP, "message_thread_id": TOPIC, "from_chat_id": GROUP, "message_id": 1}),
    ("把客戶的訊息轉發到同群組的別的話題", "forwardMessage", {"chat_id": GROUP, "message_thread_id": 9, "from_chat_id": USER, "message_id": 1}),
    ("把客戶的訊息轉發進群組但沒指定話題", "forwardMessage", {"chat_id": GROUP, "from_chat_id": USER, "message_id": 1}),
    ("把員工的訊息轉發進話題（員工的要用複製）", "forwardMessage", {"chat_id": GROUP, "message_thread_id": TOPIC, "from_chat_id": EMPLOYEE, "message_id": 1}),
    ("把後台群組的訊息複製給客戶（業主插話預設關閉）", "copyMessage", {"chat_id": USER, "from_chat_id": GROUP, "message_id": 1}),
    ("給客戶的文字帶引用（只可能是業主插話，預設關閉）", "sendMessage", {"chat_id": USER, "text": "我是主管", "reply_parameters": {"message_id": 5}}),
    ("把一位客戶的訊息複製給另一位客戶", "copyMessage", {"chat_id": OTHER_USER, "from_chat_id": USER, "message_id": 1}),
    ("把客戶的訊息複製給員工", "copyMessage", {"chat_id": EMPLOYEE, "from_chat_id": USER, "message_id": 1}),
    ("把員工的訊息複製給員工自己", "copyMessage", {"chat_id": EMPLOYEE, "from_chat_id": EMPLOYEE, "message_id": 1}),
    ("把客戶的訊息複製進話題（客戶的要用轉發）", "copyMessage", {"chat_id": GROUP, "message_thread_id": TOPIC, "from_chat_id": USER, "message_id": 1}),
    ("把員工的訊息複製到別的話題", "copyMessage", {"chat_id": GROUP, "message_thread_id": 9, "from_chat_id": EMPLOYEE, "message_id": 1}),
    ("把員工的訊息複製到別的群組", "copyMessage", {"chat_id": OTHER_GROUP, "message_thread_id": TOPIC, "from_chat_id": EMPLOYEE, "message_id": 1}),
    ("引用別的對話裡的訊息", "copyMessage", {"chat_id": USER, "from_chat_id": EMPLOYEE, "message_id": 1, "reply_parameters": {"message_id": 5, "chat_id": EMPLOYEE}}),
    ("修改群組裡的訊息", "editMessageText", {"chat_id": GROUP, "message_id": 5, "text": "x"}),
    ("修改行內訊息", "editMessageText", {"inline_message_id": "x", "text": "y"}),
    ("在別的群組標表情", "setMessageReaction", {"chat_id": OTHER_GROUP, "message_id": 5}),
    ("在綁定的群組標表情（那裡只看不回）", "setMessageReaction", {"chat_id": GROUP, "message_id": 5}),
    ("在客戶私訊標表情", "setMessageReaction", {"chat_id": USER, "message_id": 5}),
    ("查自己在群組的身分（不在清單內）", "getChatMember", {"chat_id": GROUP, "user_id": ME}),
    ("退出綁定的後台群組", "leaveChat", {"chat_id": GROUP}),
    ("對私訊做「退出」", "leaveChat", {"chat_id": USER}),
    ("丟棄還沒處理的客戶訊息", "deleteWebhook", {"drop_pending_updates": True}),
    ("替個別對話設定指令選單（員工會看出和客戶不一樣）", "setMyCommands", {"commands": [], "scope": {"type": "chat", "chat_id": EMPLOYEE}}),
    ("不該帶對象的動作帶了對象", "getMe", {"chat_id": USER}),
    ("透過商業帳號連線發訊息", "sendMessage", {"chat_id": USER, "business_connection_id": "b", "text": "x"}),
    ("刪除訊息（不在清單內）", "deleteMessage", {"chat_id": USER, "message_id": 5}),
    ("傳圖片（不在清單內）", "sendPhoto", {"chat_id": USER}),
    ("踢人（不在清單內）", "banChatMember", {"chat_id": GROUP, "user_id": 1}),
    ("置頂（不在清單內）", "pinChatMessage", {"chat_id": GROUP, "message_id": 1}),
    ("開新話題（不在清單內）", "createForumTopic", {"chat_id": GROUP, "name": "x"}),
    ("查群組資料（不在清單內）", "getChat", {"chat_id": GROUP}),
    ("取得檔案（不在清單內）", "getFile", {"file_id": "x"}),
    ("登出（不在清單內）", "logOut", {}),
]


def request_data(**params) -> RequestData:
    return RequestData([RequestParameter.from_input(key, value) for key, value in params.items()])


class CheckOutboundTest(unittest.TestCase):
    def test_allowed_requests_pass(self):
        for label, endpoint, params in ALLOWED:
            with self.subTest(label):
                check_outbound(endpoint, params, TARGET, ME, EMPLOYEE)

    def test_everything_else_is_blocked(self):
        for label, endpoint, params in BLOCKED:
            with self.subTest(label), self.assertRaises(OutboundBlocked):
                check_outbound(endpoint, params, TARGET, ME, EMPLOYEE)

    def test_before_binding_no_group_can_be_posted_to_but_the_relay_works(self):
        for endpoint, params in (
            ("sendMessage", {"chat_id": GROUP, "message_thread_id": TOPIC, "text": "x"}),
            ("forwardMessage", {"chat_id": GROUP, "message_thread_id": TOPIC, "from_chat_id": USER, "message_id": 1}),
            ("copyMessage", {"chat_id": GROUP, "message_thread_id": TOPIC, "from_chat_id": EMPLOYEE, "message_id": 1}),
        ):
            with self.subTest(endpoint), self.assertRaises(OutboundBlocked):
                check_outbound(endpoint, params, None, ME, EMPLOYEE)
        check_outbound("forwardMessage", {"chat_id": EMPLOYEE, "from_chat_id": USER, "message_id": 1}, None, ME, EMPLOYEE)
        check_outbound("copyMessage", {"chat_id": USER, "from_chat_id": EMPLOYEE, "message_id": 1}, None, ME, EMPLOYEE)
        check_outbound("leaveChat", {"chat_id": GROUP}, None, ME, EMPLOYEE)  # 還沒綁定時，任何群組都可以退出

    def test_without_an_employee_nothing_can_be_forwarded_or_copied(self):
        for endpoint, params in (
            ("forwardMessage", {"chat_id": EMPLOYEE, "from_chat_id": USER, "message_id": 1}),
            ("copyMessage", {"chat_id": USER, "from_chat_id": EMPLOYEE, "message_id": 1}),
            ("setMessageReaction", {"chat_id": EMPLOYEE, "message_id": 1}),
        ):
            with self.subTest(endpoint), self.assertRaises(OutboundBlocked):
                check_outbound(endpoint, params, TARGET, ME, None)
        check_outbound("sendMessage", {"chat_id": USER, "text": "尚未開通"}, TARGET, ME, None)

    def test_turning_on_owner_replies_opens_exactly_two_doors(self):
        on = dict(owner_reply=True)
        check_outbound("sendMessage", {"chat_id": USER, "text": "我是主管", "reply_parameters": {"message_id": 5}}, TARGET, ME, EMPLOYEE, **on)
        check_outbound("copyMessage", {"chat_id": USER, "from_chat_id": GROUP, "message_id": 1, "caption": "收據"}, TARGET, ME, EMPLOYEE, **on)
        for label, endpoint, params, target in (
            ("插話也不可以送給員工", "copyMessage", {"chat_id": EMPLOYEE, "from_chat_id": GROUP, "message_id": 1}, TARGET),
            ("別的群組的訊息不行", "copyMessage", {"chat_id": USER, "from_chat_id": OTHER_GROUP, "message_id": 1}, TARGET),
            ("還沒綁定就沒有監督群組", "copyMessage", {"chat_id": USER, "from_chat_id": GROUP, "message_id": 1}, None),
            ("轉發仍然不行（會露出業主的帳號）", "forwardMessage", {"chat_id": USER, "from_chat_id": GROUP, "message_id": 1}, TARGET),
        ):
            with self.subTest(label), self.assertRaises(OutboundBlocked):
                check_outbound(endpoint, params, target, ME, EMPLOYEE, **on)

    def test_a_former_employee_is_just_another_private_chat(self):
        # 換了員工之後，舊員工的私訊不能再收到客戶的訊息，他的訊息也不能被複製給客戶
        new_employee = 801
        with self.assertRaises(OutboundBlocked):
            check_outbound("forwardMessage", {"chat_id": EMPLOYEE, "from_chat_id": USER, "message_id": 1}, TARGET, ME, new_employee)
        with self.assertRaises(OutboundBlocked):
            check_outbound("copyMessage", {"chat_id": USER, "from_chat_id": EMPLOYEE, "message_id": 1}, TARGET, ME, new_employee)

    def test_every_listed_endpoint_has_an_allowed_example(self):
        # 清單裡每多一個動作，上面的 ALLOWED 就要有對應的例子，確保「放行的範圍」都被測過
        self.assertEqual({endpoint for _, endpoint, _ in ALLOWED}, set(ALLOWED_ENDPOINTS))

    def test_a_blocked_request_is_not_mistaken_for_a_network_problem(self):
        self.assertTrue(issubclass(OutboundBlocked, TelegramError))
        self.assertFalse(issubclass(OutboundBlocked, NetworkError))


OWNER_ID, OTHER_OWNER = 297, 298
OWNERS = frozenset({OWNER_ID, OTHER_OWNER})
A_TOKEN = "12345678:" + "A" * 35  # 執行時才組出來的假金鑰

MANAGER_ALLOWED = [
    ("查自己的身分", "getMe", {}),
    ("收更新", "getUpdates", {"timeout": 10}),
    ("取消網路回呼（不丟訊息）", "deleteWebhook", {}),
    ("替某位業主設定指令選單", "setMyCommands", {"commands": [], "scope": {"type": "chat", "chat_id": OWNER_ID}}),
    ("回應按鈕點擊", "answerCallbackQuery", {"callback_query_id": "1"}),
    ("取代管機器人的金鑰", "getManagedBotToken", {"user_id": 555}),
    ("重新產生代管機器人的金鑰", "replaceManagedBotToken", {"user_id": 555}),
    ("查代管機器人開放給誰", "getManagedBotAccessSettings", {"user_id": 555}),
    ("把代管機器人改成對所有人開放", "setManagedBotAccessSettings", {"user_id": 555, "is_access_restricted": False}),
    ("私訊業主", "sendMessage", {"chat_id": OWNER_ID, "text": "已上線"}),
    ("私訊另一位業主", "sendMessage", {"chat_id": str(OTHER_OWNER), "text": "已上線"}),
    ("改寫給業主的訊息", "editMessageText", {"chat_id": OWNER_ID, "message_id": 5, "text": "清單"}),
    ("刪掉業主貼的金鑰訊息", "deleteMessage", {"chat_id": OWNER_ID, "message_id": 5}),
    ("退出被加進去的群組", "leaveChat", {"chat_id": GROUP}),
]

MANAGER_BLOCKED = [
    ("私訊不是業主的人", "sendMessage", {"chat_id": USER, "text": "x"}),
    ("在群組發言", "sendMessage", {"chat_id": GROUP, "message_thread_id": TOPIC, "text": "x"}),
    ("刪除別人私訊裡的訊息", "deleteMessage", {"chat_id": USER, "message_id": 5}),
    ("刪除群組裡的訊息", "deleteMessage", {"chat_id": GROUP, "message_id": 5}),
    ("把金鑰說給業主聽", "sendMessage", {"chat_id": OWNER_ID, "text": f"金鑰是 {A_TOKEN}"}),
    ("把金鑰寫進改寫的訊息", "editMessageText", {"chat_id": OWNER_ID, "message_id": 5, "text": A_TOKEN}),
    ("替不是業主的人設定指令選單", "setMyCommands", {"commands": [], "scope": {"type": "chat", "chat_id": USER}}),
    ("丟棄還沒處理的訊息", "deleteWebhook", {"drop_pending_updates": True}),
    ("轉發（不在清單內）", "forwardMessage", {"chat_id": OWNER_ID, "from_chat_id": GROUP, "message_id": 1}),
    ("複製（不在清單內）", "copyMessage", {"chat_id": OWNER_ID, "from_chat_id": GROUP, "message_id": 1}),
    ("傳檔案（不在清單內）", "sendDocument", {"chat_id": OWNER_ID}),
    ("還沒有後台群組就查群組成員", "getChatMember", {"chat_id": GROUP, "user_id": 1}),
    ("還沒有後台群組就建立話題", "createForumTopic", {"chat_id": GROUP, "name": "客服B"}),
    ("對私訊做「退出」", "leaveChat", {"chat_id": OWNER_ID}),
    ("不該帶對象的動作帶了對象", "getManagedBotToken", {"user_id": 555, "chat_id": OWNER_ID}),
]


# 業主把管理機器人加進後台群組之後：只查不說，設定好了才能建立話題
STAFF = {"staff_chat_id": GROUP, "staff_ready": True, "bot_id": ME}
PENDING_STAFF = dict(STAFF, staff_ready=False)

MANAGER_STAFF_ALLOWED = [
    ("查後台群組的資訊（有沒有開話題）", "getChat", {"chat_id": GROUP}, STAFF),
    ("後台群組還沒設定好時也能查", "getChat", {"chat_id": GROUP}, PENDING_STAFF),
    ("查自己在後台群組的權限", "getChatMember", {"chat_id": GROUP, "user_id": ME}, PENDING_STAFF),
    ("在設定好的後台群組建立話題", "createForumTopic", {"chat_id": GROUP, "name": "客服B"}, STAFF),
    ("退出後台群組以外的群組", "leaveChat", {"chat_id": OTHER_GROUP}, STAFF),
]

MANAGER_STAFF_BLOCKED = [
    ("查別的群組", "getChat", {"chat_id": OTHER_GROUP}, STAFF),
    ("查別人在後台群組的身分", "getChatMember", {"chat_id": GROUP, "user_id": 1}, STAFF),
    ("後台群組還沒設定好就建立話題", "createForumTopic", {"chat_id": GROUP, "name": "客服B"}, PENDING_STAFF),
    ("在別的群組建立話題", "createForumTopic", {"chat_id": OTHER_GROUP, "name": "客服B"}, STAFF),
    ("在後台群組發言", "sendMessage", {"chat_id": GROUP, "message_thread_id": TOPIC, "text": "x"}, STAFF),
    ("改寫後台群組裡的訊息", "editMessageText", {"chat_id": GROUP, "message_id": 5, "text": "x"}, STAFF),
    ("退出後台群組", "leaveChat", {"chat_id": GROUP}, STAFF),
    ("話題名稱裡有金鑰", "createForumTopic", {"chat_id": GROUP, "name": A_TOKEN}, STAFF),
]


class ManagerGuardTest(unittest.TestCase):
    def test_allowed_requests_pass(self):
        for label, endpoint, params in MANAGER_ALLOWED:
            with self.subTest(label):
                check_manager_outbound(endpoint, params, OWNERS)

    def test_everything_else_is_blocked(self):
        for label, endpoint, params in MANAGER_BLOCKED:
            with self.subTest(label), self.assertRaises(OutboundBlocked):
                check_manager_outbound(endpoint, params, OWNERS)

    def test_with_no_owners_it_can_talk_to_nobody(self):
        with self.assertRaises(OutboundBlocked):
            check_manager_outbound("sendMessage", {"chat_id": OWNER_ID, "text": "x"}, frozenset())

    def test_the_staff_group_can_be_inspected_but_not_spoken_in(self):
        for label, endpoint, params, staff in MANAGER_STAFF_ALLOWED:
            with self.subTest(label):
                check_manager_outbound(endpoint, params, OWNERS, **staff)
        for label, endpoint, params, staff in MANAGER_STAFF_BLOCKED:
            with self.subTest(label), self.assertRaises(OutboundBlocked):
                check_manager_outbound(endpoint, params, OWNERS, **staff)

    def test_every_listed_endpoint_has_an_allowed_example(self):
        examples = {endpoint for _, endpoint, _ in MANAGER_ALLOWED} | {endpoint for _, endpoint, _, _ in MANAGER_STAFF_ALLOWED}
        self.assertEqual(examples, set(MANAGER_ALLOWED_ENDPOINTS))


class GuardedRequestTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.inner = FakeRequest()
        self.target = TARGET
        self.guard = GuardedRequest(
            self.inner, lambda endpoint, params: check_outbound(endpoint, params, self.target, ME, EMPLOYEE)
        )

    async def test_allowed_request_reaches_the_real_transport(self):
        await self.guard.do_request(
            url="https://api.telegram.org/botX/sendMessage", method="POST", request_data=request_data(chat_id=USER, text="hi")
        )
        self.assertEqual([name for name, _ in self.inner.calls], ["sendMessage"])
        self.assertEqual(self.guard.blocked, [])

    async def test_blocked_request_never_leaves_and_is_recorded(self):
        with self.assertLogs("guard", level="ERROR"), self.assertRaises(OutboundBlocked):
            await self.guard.do_request(
                url="https://api.telegram.org/botX/sendMessage",
                method="POST",
                request_data=request_data(chat_id=OTHER_GROUP, text="hi"),
            )
        self.assertEqual(self.inner.calls, [])
        self.assertEqual(len(self.guard.blocked), 1)

    async def test_the_target_is_looked_up_fresh_each_time(self):
        self.target = None
        send = dict(
            url="https://api.telegram.org/botX/sendMessage",
            method="POST",
            request_data=request_data(chat_id=GROUP, message_thread_id=TOPIC, text="hi"),
        )
        with self.assertLogs("guard", level="ERROR"), self.assertRaises(OutboundBlocked):
            await self.guard.do_request(**send)
        self.target = TARGET  # 綁定之後同一個請求就放行
        await self.guard.do_request(**send)
        self.assertEqual(len(self.inner.calls), 1)

    async def test_file_downloads_and_uploads_are_blocked(self):
        with self.assertLogs("guard", level="ERROR"):
            with self.assertRaises(OutboundBlocked):
                await self.guard.do_request(url="https://api.telegram.org/file/botX/photos/file_1.jpg", method="GET")
            with self.assertRaises(OutboundBlocked):
                await self.guard.do_request(
                    url="https://api.telegram.org/botX/sendMessage",
                    method="POST",
                    request_data=request_data(chat_id=USER, text="x", attachment=InputFile(b"data", filename="a.txt")),
                )
        self.assertEqual(self.inner.calls, [])

    async def test_the_library_sees_a_blocked_call_as_a_plain_error(self):
        # 走過程式庫完整的呼叫路徑：被擋下的請求要原樣冒出來，不可以被包成「網路錯誤」而自動重試
        bot = Bot("4242:" + "T" * 35, request=self.guard, get_updates_request=FakeRequest())
        await bot.initialize()
        self.addAsyncCleanup(bot.shutdown)
        with self.assertLogs("guard", level="ERROR"), self.assertRaises(OutboundBlocked) as caught:
            await bot.forward_message(chat_id=USER, from_chat_id=GROUP, message_id=1)
        self.assertNotIsInstance(caught.exception, NetworkError)
        self.assertEqual([name for name, _ in self.inner.calls], ["getMe"])
