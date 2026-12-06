"""整體流程測試共用的基底：建立一隻用假傳輸層的機器人，並提供「客戶說話」「員工說話」等模擬操作。

監督版裡員工在自己和機器人的私訊裡收發；後台群組（監督群組）裡綁定的話題只收副本、只看不回。
每個測試結束時都會檢查一次最重要的性質（在測試這一側重新寫的規則，不是呼叫出口閘門自己的函式，所以兩邊可以互相印證）：
- 轉發的來源只能是客戶的私訊，去處只能是員工的私訊或綁定過的話題。員工的訊息從不被轉發（轉發會露出員工的帳號）。
- 複製的來源只能是員工的私訊，去處只能是客戶的私訊或綁定過的話題。後台群組裡的內容只有業主插話開啟時，才會送到客戶的私訊，
  而且給客戶的文字也只有那時候才會帶引用；從來不會送到員工的私訊。
- 機器人在後台群組只在綁定過的話題出現。
"""
from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path

from telegram import Update

from bot import build_application, flush_mirror
from db import DB
from tests.fakes import (
    AGENT,
    ASSIGN_CODE,
    BIND_CODE,
    BOT,
    EMPLOYEE,
    STAFF_CHAT,
    TOPIC,
    FakeRequest,
    click,
    group_message,
    make_cfg,
    user_message,
)

# 會在某個對話裡產生新訊息、因此在群組裡必須指定話題的動作
POSTING = ("sendMessage", "forwardMessage", "copyMessage")


class RelayTestCase(unittest.IsolatedAsyncioTestCase):
    CFG: dict = {}  # 各測試類別可以覆蓋的設定
    BOUND = True  # 測試開始前是否先綁定話題（監督版裡是「對話的副本送到哪裡」）
    ASSIGNED = True  # 測試開始前是否先配發給員工

    async def asyncSetUp(self):
        for name in ("bot", "guard"):  # 預期中的警告不要洗版；要檢查紀錄的測試會用 assertLogs
            logging.getLogger(name).setLevel(logging.CRITICAL + 1)
        self.now = 1_760_000_000.0
        self.req = FakeRequest()
        self.db = DB(":memory:")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.assign_file = Path(folder.name) / "assign_code"  # 配對碼放的位置（真的機器人是 bots/<代號>/assign_code）
        self.allowed: set[tuple[int, int]] = set()  # 測試中機器人被綁定過的（群組, 話題）
        self.employees: set[int] = set()  # 測試中當過員工的人
        self.errors: list[BaseException] = []
        self.guards: list = []  # 測試中啟動過的每一隻機器人的出口閘門
        self.app = await self.start(self.db)
        if self.BOUND:
            await self.bind()
        if self.ASSIGNED:
            await self.assign()
        self.req.calls.clear()

    async def start(self, db: DB, **cfg):
        """啟動一隻機器人（可以對同一個資料庫再啟動一次，模擬重啟）。"""
        settings = {"assign_path": str(self.assign_file), **self.CFG, **cfg}
        app = build_application(make_cfg(**settings), db, request=self.req, rate_limit=False, clock=lambda: self.now)

        async def capture(update, context):
            self.errors.append(context.error)

        app.add_error_handler(capture)
        await app.initialize()
        self.addAsyncCleanup(app.shutdown)
        self.rt = app.bot_data["rt"]
        self.rt.mirror_interval = 0  # 副本之間不必真的等（真的機器人會放慢到群組的上限以內）
        self.guards.append(app.bot_data["guard"])
        return app

    async def asyncTearDown(self):
        self.assert_confined()
        self.db.close()

    # ---------- 模擬操作 ----------

    async def feed(self, update: dict, app=None) -> None:
        self.req.calls.clear()
        app = app or self.app
        await app.process_update(Update.de_json(update, app.bot))
        self.assertEqual(self.errors, [], "處理過程不應該出錯")

    async def bind(self, *, chat: dict = STAFF_CHAT, topic: int = TOPIC, code: str = BIND_CODE, app=None) -> None:
        """在話題裡貼上綁定指令，並確認真的綁定成功。"""
        await self.feed(group_message(AGENT, f"/bind@{BOT['username']} {code}", chat=chat, topic=topic), app)
        binding = self.db.get_binding()
        self.assertIsNotNone(binding, "綁定應該成功")
        self.assertEqual((binding.chat_id, binding.thread_id), (chat["id"], topic))
        self.allowed.add((chat["id"], topic))

    async def assign(self, employee: dict = EMPLOYEE, *, code: str = ASSIGN_CODE, app=None) -> None:
        """放好配對碼，讓員工用配對連結按「開始」，並確認真的配發成功。"""
        self.assign_file.write_text(code, encoding="utf-8")
        await self.feed(user_message(employee, f"/start {code}"), app)
        self.assertEqual((app or self.app).bot_data["rt"].employee, employee["id"], "配發應該成功")
        self.assertFalse(self.assign_file.exists(), "用過的配對碼要刪掉")
        self.employees.add(employee["id"])

    async def user_says(self, user: dict, text: str | None = "你好", **content) -> int:
        """客戶私訊機器人，回傳那一則訊息的編號。"""
        update = user_message(user, text, **content)
        await self.feed(update)
        return update["message"]["message_id"]

    async def employee_says(self, text: str | None = "收到", *, sender: dict = EMPLOYEE, **kwargs) -> int:
        """員工在自己和機器人的私訊裡發言（reply_to＝回覆哪一則），回傳那一則訊息的編號。"""
        update = user_message(sender, text, **kwargs)
        await self.feed(update)
        return update["message"]["message_id"]

    async def agent_says(self, text: str | None = "收到", *, sender: dict = AGENT, **kwargs) -> int:
        """有人在群組發言（預設在綁定的話題裡），回傳那一則訊息的編號。"""
        update = group_message(sender, text, **kwargs)
        await self.feed(update)
        return update["message"]["message_id"]

    async def press(self, user: dict, data: str) -> None:
        await self.feed(click(user, data))

    async def flush(self) -> int:
        """把待送清單裡的副本送進監督群組（真的機器人由背景的 mirror_watch 做），回傳送了幾筆。"""
        self.req.calls.clear()
        return await flush_mirror(self.app.bot, self.rt, force=True)

    async def user_arrives(self, user: dict, text: str = "你好") -> int:
        """客戶傳一則訊息並成功轉給員工，回傳員工私訊裡那一則的編號。"""
        await self.user_says(user, text)
        return self.only("forwardMessage")["_message_id"]

    # ---------- 檢查工具 ----------

    def names(self) -> list[str]:
        return [name for name, _ in self.req.calls]

    def sent(self, api: str) -> list[dict]:
        return [params for name, params in self.req.calls if name == api]

    def only(self, api: str) -> dict:
        calls = self.sent(api)
        self.assertEqual(len(calls), 1, f"預期剛好一次 {api}，實際：{self.names()}")
        return calls[0]

    def said_in_topic(self) -> list[str]:
        """這一步機器人在群組裡說了哪些話。"""
        return [p["text"] for p in self.sent("sendMessage") if int(p["chat_id"]) < 0]

    def said_to(self, user: dict) -> list[str]:
        """這一步機器人私訊這個人（客戶或員工）說了哪些話。"""
        return [p["text"] for p in self.sent("sendMessage") if int(p["chat_id"]) == user["id"]]

    def assert_silent(self) -> None:
        self.assertEqual(self.names(), [], "機器人不應該有任何動作")

    def all_actions(self) -> list[str]:
        """整個測試到目前為止機器人做過的所有動作（啟動時查自己身分的那一次不算）。"""
        return [name for name, _ in self.req.log if name != "getMe"]

    def assert_confined(self) -> None:
        """整個測試期間：轉發與複製各只有一個方向；對群組做的每一件事都只落在綁定過的話題。"""
        for guard in self.guards:
            # 處理流程在送不出去時只會記錄與提示，所以被閘門擋下的請求要另外檢查：有任何一筆都代表程式寫錯
            self.assertEqual(guard.blocked, [], "有請求被出口閘門擋下")
        allowed_chats = {chat_id for chat_id, _ in self.allowed}
        for api, params in self.req.log:
            if "chat_id" not in params or api == "leaveChat":
                continue
            chat_id = int(params["chat_id"])
            topic = (chat_id, int(params.get("message_thread_id") or 0))
            if api == "forwardMessage":
                source = int(params["from_chat_id"])
                self.assertTrue(chat_id in self.employees or topic in self.allowed, "轉發只能送到員工的私訊或綁定的話題")
                self.assertGreater(source, 0, "只能轉發客戶私訊裡的訊息")
                self.assertNotIn(source, self.employees, "員工的訊息不可以被轉發，會露出員工的帳號")
                continue
            interjecting = bool(self.CFG.get("owner_reply_enabled"))
            if api == "copyMessage" and int(params["from_chat_id"]) < 0:
                self.assertTrue(interjecting, "監督群組裡的內容只有業主插話開啟時才可以送給客戶")
                self.assertIn(int(params["from_chat_id"]), allowed_chats)
                self.assertGreater(chat_id, 0)
                self.assertNotIn(chat_id, self.employees, "插話不可以送給員工")
                continue
            if api == "sendMessage" and chat_id > 0 and chat_id not in self.employees and "reply_parameters" in params:
                self.assertTrue(interjecting, "給客戶的文字帶引用，只可能是業主插話")
            if api == "copyMessage":
                self.assertIn(int(params["from_chat_id"]), self.employees, "複製的只能是員工私訊裡的訊息")
                if chat_id > 0:
                    self.assertNotIn(chat_id, self.employees)
                else:
                    self.assertIn(topic, self.allowed, "副本只能送到綁定的話題")
                continue
            if chat_id > 0:
                continue
            if api in POSTING:
                place = (chat_id, int(params.get("message_thread_id") or 0))
                self.assertIn(place, self.allowed, f"{api} 發到了綁定話題以外的地方：{place}")
            else:
                self.assertIn(chat_id, allowed_chats, f"{api} 動到了綁定群組以外的群組：{chat_id}")
