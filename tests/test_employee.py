"""配發給員工的測試：配對連結、換員工、員工不被當成客戶，以及「員工那一端不露出任何監督的痕跡」。

配對連結是 https://t.me/<機器人帳號>?start=<配對碼>：點開按「開始」，Telegram 會送出 /start <配對碼>。
配對碼放在 bots/<代號>/assign_code，只能用一次。
"""
import json
import logging
import tempfile
from pathlib import Path
from zoneinfo import ZoneInfo

import bot
import texts
from db import DB
from tests.fakes import (
    ALICE,
    ASSIGN_CODE,
    BOB,
    EMPLOYEE,
    EMPLOYEE2,
    NEW_ASSIGN_CODE,
    user_edit,
    user_message,
)
from tests.harness import RelayTestCase

PHOTO = [{"file_id": "p", "file_unique_id": "u", "width": 1, "height": 1}]
# 員工看得到的任何一句話都不可以有這些字：員工不知道對話另有一份送到業主的監督群組
GIVEAWAYS = ("業主", "管理員", "管理機器人", "監督", "群組", "話題", "副本", "後台", "主管", "老闆", "另存", "轉存", "備份")


class AssignTest(RelayTestCase):
    ASSIGNED = False

    async def test_the_first_person_with_the_link_becomes_the_employee_and_is_welcomed(self):
        await self.assign()
        self.assertEqual(self.said_to(EMPLOYEE), [texts.employee_welcome()])
        employee = self.db.get_employee()
        self.assertEqual((employee.user_id, employee.name, employee.username), (EMPLOYEE["id"], "員工小李", "li_staff"))
        self.assertEqual(self.sent("forwardMessage"), [], "配對用的 /start 不是客戶的訊息，不轉給任何人")

        forwarded = await self.user_arrives(ALICE)
        self.assertEqual(self.only("forwardMessage")["chat_id"], EMPLOYEE["id"])
        await self.employee_says("您好", reply_to=forwarded)
        self.assertEqual(self.only("copyMessage")["chat_id"], ALICE["id"])

    async def test_a_wrong_code_or_no_code_file_is_just_an_ordinary_start(self):
        await self.user_says(BOB, f"/start {ASSIGN_CODE}")  # 還沒放配對碼
        self.assertEqual(self.said_to(BOB), [texts.DEFAULT_WELCOME])
        self.assign_file.write_text(ASSIGN_CODE, encoding="utf-8")
        await self.user_says(BOB, "/start AAAA-BBBB-CCCC")
        self.assertEqual(self.said_to(BOB), [texts.DEFAULT_WELCOME])
        self.assertIsNone(self.rt.employee)
        self.assertTrue(self.assign_file.exists(), "碼不對不可以把配對碼用掉")

    async def test_the_code_ignores_case_and_hyphens(self):
        self.assign_file.write_text(ASSIGN_CODE, encoding="utf-8")
        await self.user_says(EMPLOYEE, "/start mnpqrstuvwxy")
        self.assertEqual(self.rt.employee, EMPLOYEE["id"])

    async def test_a_code_works_only_once(self):
        await self.assign()
        self.assign_file.write_text(ASSIGN_CODE, encoding="utf-8")  # 同一組碼又被放回去（例如重新部署）
        with self.assertLogs("bot", level=logging.WARNING):
            await self.user_says(BOB, f"/start {ASSIGN_CODE}")
        self.assertEqual(self.rt.employee, EMPLOYEE["id"], "用過的碼不能把機器人搶走")
        self.assertEqual(self.said_to(BOB), [texts.DEFAULT_WELCOME])

    async def test_the_code_is_never_written_to_the_log(self):
        with self.assertLogs("bot", level=logging.INFO) as logs:
            await self.assign()
            bot.log.info("（確保至少有一筆紀錄）")
        self.assertNotIn("MNPQ", "\n".join(logs.output))

    async def test_the_employee_is_known_after_a_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "data" / "relay.db")
            self.db.close()  # 這個測試改用檔案資料庫，才能模擬重啟
            first = self.db = DB(path)
            self.app = await self.start(first)
            await self.assign()
            first.close()

            second = self.db = DB(path)
            self.addCleanup(second.close)
            self.app = await self.start(second)
            await self.user_says(ALICE, "重啟後還在嗎")
            self.assertEqual(self.only("forwardMessage")["chat_id"], EMPLOYEE["id"])


class EmployeeIsNotAUserTest(RelayTestCase):
    CFG = {"verify_enabled": True}

    async def test_the_employee_is_never_asked_to_verify_or_forwarded_to_himself(self):
        await self.employee_says("今天上班了")
        self.assertEqual(self.sent("forwardMessage"), [])
        self.assertEqual(self.said_to(EMPLOYEE), [texts.HOW_TO_REPLY])
        self.assertNotIn("reply_markup", self.only("sendMessage"), "員工不必做首次驗證")

    async def test_the_employee_start_command_shows_how_to_use_the_bot(self):
        await self.employee_says("/start")
        self.assertEqual(self.said_to(EMPLOYEE), [texts.employee_help()])


class HandOverTest(RelayTestCase):
    """換員工：新的配對碼交給新員工，他按「開始」的那一刻起，客戶的訊息改轉給他。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.old_forward = await self.user_arrives(ALICE, "我要退貨")
        with self.assertLogs("bot", level=logging.WARNING):
            await self.assign(EMPLOYEE2, code=NEW_ASSIGN_CODE)

    async def test_users_now_reach_the_new_employee_with_a_fresh_card(self):
        await self.user_says(ALICE, "還在嗎")
        self.assertEqual(self.names(), ["sendMessage", "forwardMessage"])
        self.assertEqual(self.only("sendMessage")["chat_id"], EMPLOYEE2["id"], "新員工那邊沒有看過這位客戶，要重貼小卡")
        self.assertEqual(self.only("forwardMessage")["chat_id"], EMPLOYEE2["id"])

    async def test_the_old_employee_is_silently_ignored(self):
        await self.employee_says("我還能回嗎", reply_to=self.old_forward)
        self.assert_silent()
        await self.employee_says("/blocklist")
        self.assert_silent()
        await self.feed(user_edit(EMPLOYEE, 424242, "改一則舊訊息"))
        self.assert_silent()
        self.assertTrue(self.db.is_former_employee(EMPLOYEE["id"]))

    async def test_the_new_employee_cannot_reply_through_messages_he_never_got(self):
        # 舊的那一則在舊員工的私訊裡；新員工的私訊沒有這個編號的訊息，查不到是哪位客戶
        await self.employee_says("您好", sender=EMPLOYEE2, reply_to=self.old_forward)
        self.assertEqual(self.sent("copyMessage"), [])
        self.assertEqual(self.said_to(EMPLOYEE2), [texts.HOW_TO_REPLY])

    async def test_a_former_employee_can_be_assigned_again_with_another_code(self):
        await self.assign(EMPLOYEE, code="WXYZ-2345-6789")
        self.assertFalse(self.db.is_former_employee(EMPLOYEE["id"]))
        self.assertTrue(self.db.is_former_employee(EMPLOYEE2["id"]))
        await self.user_says(BOB, "你好")
        self.assertEqual(self.only("forwardMessage")["chat_id"], EMPLOYEE["id"])


class StateFileTest(RelayTestCase):
    ASSIGNED = False

    async def test_the_state_file_says_who_the_employee_is(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            self.app = await self.start(self.db, state_path=str(path))
            with self.assertLogs("bot", level=logging.WARNING) as logs:
                await bot._post_init(self.app)
            await bot._post_stop(self.app)
            self.assertIn(bot.READY_NO_EMPLOYEE, "\n".join(logs.output))
            self.assertIsNone(json.loads(path.read_text(encoding="utf-8"))["employee"])

            await self.assign()
            employee = json.loads(path.read_text(encoding="utf-8"))["employee"]
            self.assertEqual((employee["user_id"], employee["name"]), (EMPLOYEE["id"], "員工小李"))
            self.assertNotIn("MNPQ", path.read_text(encoding="utf-8"), "近況檔裡不可以有配對碼")


class NoTraceForTheEmployeeTest(RelayTestCase):
    """員工看得到的每一句話都不提業主、群組、話題或副本：員工不知道對話另有一份送到監督群組。"""

    def assert_no_giveaway(self, text: str) -> None:
        for word in GIVEAWAYS:
            self.assertNotIn(word, text, f"員工會看到這句話：{text!r}")

    def test_every_text_meant_for_the_employee(self):
        rows = [{"user_id": 100, "name": "小明", "username": "ming", "blocked_at": 1_760_000_000}]
        for text in (
            texts.employee_welcome(),
            texts.employee_help(),
            texts.unknown_command(),
            texts.HOW_TO_REPLY,
            texts.USER_EDITED,
            texts.OUT_FORBIDDEN,
            texts.OUT_UNCERTAIN,
            texts.NOT_BLOCKED,
            texts.BLOCKLIST_EMPTY,
            texts.user_card("小明", "ming", 100),
            texts.forwarded_by("小明（@ming，ID 100）"),
            texts.out_failed("Message can't be copied"),
            texts.edit_not_synced("Message can't be edited"),
            texts.need_reply("/block"),
            texts.blocked("小明（@ming，ID 100）", 100),
            texts.unblocked("小明（@ming，ID 100）"),
            texts.blocklist(rows, ZoneInfo("Asia/Taipei"), 50),
        ):
            with self.subTest(text=text[:20]):
                self.assert_no_giveaway(text)

    async def test_nothing_said_to_the_employee_during_a_busy_day_gives_it_away(self):
        origin = {"type": "hidden_user", "date": 1, "sender_user_name": "某個第三人"}
        forwarded = await self.user_arrives(ALICE)
        await self.user_says(ALICE, "別人說的話", forward_origin=origin)
        message_id = await self.user_says(BOB, "我要退貨")
        await self.feed(user_edit(BOB, message_id, "我要換貨"))
        await self.employee_says("沒按回覆")
        await self.employee_says("/help")
        await self.employee_says("/whatever")
        await self.employee_says("/block")
        await self.employee_says("/blocklist")
        await self.employee_says(None, photo=PHOTO, media_group_id="album-x")
        self.req.errors["copyMessage"] = (403, "Forbidden: bot was blocked by the user")
        await self.employee_says("還在嗎", reply_to=forwarded)
        self.req.errors["copyMessage"] = "Bad Request: message can't be copied"
        await self.employee_says("再試一次", reply_to=forwarded)
        self.req.errors.clear()
        reply_id = await self.employee_says("好的", reply_to=forwarded)
        self.req.errors["editMessageText"] = "Bad Request: message can't be edited"
        await self.feed(user_edit(EMPLOYEE, reply_id, "好的，馬上處理", reply_to=forwarded))

        said = [params["text"] for name, params in self.req.log if name == "sendMessage" and int(params["chat_id"]) == EMPLOYEE["id"]]
        self.assertGreaterEqual(len(said), 10, "這一天員工應該收到不少提示，檢查本身才有意義")
        for text in said:
            with self.subTest(text=text[:20]):
                self.assert_no_giveaway(text)

    async def test_the_command_menu_is_the_same_for_everyone(self):
        await bot._post_init(self.app)
        await bot._post_stop(self.app)
        (menu,) = self.sent("setMyCommands")
        self.assertEqual(menu["scope"], {"type": "all_private_chats"}, "員工沒有自己專屬的選單，看不出和客戶有什麼不同")
        self.assertEqual([c["command"] for c in menu["commands"]], ["start"])


class OnlyTheEmployeeChatIsUsedTest(RelayTestCase):
    async def test_a_user_cannot_use_the_employee_commands(self):
        forwarded = await self.user_arrives(ALICE)
        await self.user_says(BOB, "/block")  # 客戶打的指令只是一般訊息，轉給員工
        self.assertEqual(self.only("forwardMessage")["chat_id"], EMPLOYEE["id"])
        self.assertFalse(self.db.is_blocked(ALICE["id"]))
        await self.feed(user_message(BOB, "/blocklist", reply_to=forwarded))
        self.assertEqual(self.sent("copyMessage"), [], "客戶回覆任何東西都不會被送給別的客戶")
