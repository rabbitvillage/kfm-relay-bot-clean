"""監督群組副本的測試：客戶傳進來的、員工說出去的每一則，都另外送一份到綁定的話題（監督群組裡這位員工的話題）。

處理訊息時只排進待送清單（不在那時候送，不拖慢對話）；由 flush（真的機器人是背景的 mirror_watch）照順序送進話題。
客戶的用轉發；員工的用複製，並引用他回的那一則客戶訊息。送不進去就留在清單裡，之後從同一筆再送。
"""
import asyncio
import json
import logging
import tempfile
from pathlib import Path

from telegram.error import TimedOut

import bot
import config
import texts
from db import DB
from tests.fakes import ALICE, BOB, EMPLOYEE, EMPLOYEE2, NEW_ASSIGN_CODE, NEW_BIND_CODE, OTHER_TOPIC, STAFF_CHAT, TOPIC, user_edit
from tests.harness import RelayTestCase

GROUP = STAFF_CHAT["id"]
STAFF = EMPLOYEE["id"]  # 員工和機器人的私訊
ALICE_IS = "小明（@ming，ID 100）"


def to_topic(error):
    """只有送進監督群組的請求會失敗；員工與客戶的私訊照常。"""
    return lambda params: error if int(params.get("chat_id") or 0) < 0 else None


class MirrorTest(RelayTestCase):
    async def test_a_user_message_gets_a_card_then_a_forward_in_the_topic(self):
        message_id = await self.user_says(ALICE, "請問還有貨嗎")
        self.assertEqual(self.said_in_topic(), [], "處理訊息時只排進清單，不在這時候送")
        self.assertEqual(self.sent("forwardMessage")[0]["chat_id"], STAFF)
        self.assertEqual(self.db.mirror_pending(), 1)

        self.assertEqual(await self.flush(), 1)
        self.assertEqual(self.names(), ["sendMessage", "forwardMessage"])
        card = self.only("sendMessage")
        self.assertEqual((card["chat_id"], card["message_thread_id"]), (GROUP, TOPIC))
        self.assertEqual(card["text"], texts.user_card("小明", "ming", ALICE["id"]))
        forward = self.only("forwardMessage")
        self.assertEqual(
            (forward["chat_id"], forward["message_thread_id"], forward["from_chat_id"], forward["message_id"]),
            (GROUP, TOPIC, ALICE["id"], message_id),
        )
        self.assertEqual(self.db.mirror_pending(), 0)

    async def test_the_card_is_posted_once_per_topic(self):
        await self.user_says(ALICE, "第一則")
        await self.user_says(ALICE, "第二則")
        await self.flush()
        self.assertEqual(self.names(), ["sendMessage", "forwardMessage", "forwardMessage"])
        await self.user_says(ALICE, "第三則")
        await self.flush()
        self.assertEqual(self.names(), ["forwardMessage"])

    async def test_an_employee_reply_is_copied_and_quotes_the_user_message(self):
        forwarded = await self.user_arrives(ALICE)
        await self.flush()
        user_copy = self.only("forwardMessage")["_message_id"]

        reply = await self.employee_says("有的，今天可以出貨", reply_to=forwarded)
        await self.flush()
        copy = self.only("copyMessage")
        self.assertEqual(
            (copy["chat_id"], copy["message_thread_id"], copy["from_chat_id"], copy["message_id"]), (GROUP, TOPIC, STAFF, reply)
        )
        self.assertEqual(copy["reply_parameters"]["message_id"], user_copy, "一看就知道在回哪一則")

    async def test_a_reply_without_a_quote_points_at_the_users_card(self):
        await self.user_says(ALICE)
        card_in_dm = self.sent("sendMessage")[0]["_message_id"]
        await self.flush()
        card_in_topic = self.only("sendMessage")["_message_id"]

        await self.employee_says("您好", reply_to=card_in_dm)
        await self.flush()
        self.assertEqual(self.only("copyMessage")["reply_parameters"]["message_id"], card_in_topic)

    async def test_several_users_in_one_topic_are_told_apart(self):
        alice_dm = await self.user_arrives(ALICE, "我是小明")
        bob_dm = await self.user_arrives(BOB, "我是小華")
        await self.employee_says("給小華", reply_to=bob_dm)
        await self.employee_says("給小明", reply_to=alice_dm)
        await self.flush()

        self.assertEqual(len([p for p in self.sent("sendMessage") if p["text"].startswith("🆕")]), 2, "每位客戶一張小卡")
        copies_of = {int(p["from_chat_id"]): p["_message_id"] for p in self.sent("forwardMessage")}
        to_bob, to_alice = self.sent("copyMessage")
        self.assertEqual(to_bob["reply_parameters"]["message_id"], copies_of[BOB["id"]])
        self.assertEqual(to_alice["reply_parameters"]["message_id"], copies_of[ALICE["id"]])

    async def test_content_the_user_forwarded_is_labelled_in_the_topic_too(self):
        origin = {"type": "hidden_user", "date": 1, "sender_user_name": "某個第三人"}
        await self.user_says(ALICE, "別人說的話", forward_origin=origin)
        await self.user_says(ALICE, "還有這則", forward_origin=origin)
        await self.flush()
        self.assertEqual(self.said_in_topic(), [texts.user_card("小明", "ming", ALICE["id"]), texts.forwarded_by(ALICE_IS)])
        self.assertEqual(len(self.sent("forwardMessage")), 2, "連續幾則轉傳只說明一次")

    async def test_a_user_edit_adds_a_note_under_the_old_copy_then_the_new_version(self):
        message_id = await self.user_says(ALICE, "我要退火")
        await self.flush()
        old_copy = self.only("forwardMessage")["_message_id"]

        await self.feed(user_edit(ALICE, message_id, "我要退貨"))
        await self.flush()
        self.assertEqual(self.names(), ["sendMessage", "forwardMessage"])
        note = self.only("sendMessage")
        self.assertEqual((note["text"], note["reply_parameters"]["message_id"]), (texts.MIRROR_USER_EDITED, old_copy))
        self.assertEqual(self.only("forwardMessage")["message_id"], message_id)

    async def test_an_employee_edit_adds_a_note_and_a_new_copy(self):
        forwarded = await self.user_arrives(ALICE)
        reply = await self.employee_says("明天出或", reply_to=forwarded)
        await self.flush()
        old_copy = self.only("copyMessage")["_message_id"]

        await self.feed(user_edit(EMPLOYEE, reply, "明天出貨", reply_to=forwarded))
        await self.flush()
        self.assertEqual(self.names(), ["sendMessage", "copyMessage"])
        note = self.only("sendMessage")
        self.assertEqual((note["text"], note["reply_parameters"]["message_id"]), (texts.MIRROR_EMPLOYEE_EDITED, old_copy))
        again = self.only("copyMessage")
        self.assertEqual((again["message_id"], again["reply_parameters"]["message_id"]), (reply, old_copy))

    async def test_an_edit_that_did_not_reach_the_user_is_not_mirrored(self):
        forwarded = await self.user_arrives(ALICE)
        reply = await self.employee_says("好的", reply_to=forwarded)
        await self.flush()
        self.req.errors["editMessageText"] = "Bad Request: message can't be edited"
        await self.feed(user_edit(EMPLOYEE, reply, "好的，馬上處理", reply_to=forwarded))
        self.assertEqual(self.db.mirror_pending(), 0, "業主看到的要和客戶看到的一樣")

    async def test_a_user_message_the_employee_never_got_still_shows_up_with_a_warning(self):
        self.req.errors["forwardMessage"] = lambda params: (
            (403, "Forbidden: bot was blocked by the user") if int(params["chat_id"]) == STAFF else None
        )
        await self.user_says(ALICE, "有人嗎")
        await self.flush()
        forward = self.only("forwardMessage")
        self.assertEqual(forward["chat_id"], GROUP)
        warning = self.sent("sendMessage")[-1]
        self.assertEqual((warning["text"], warning["reply_parameters"]["message_id"]), (texts.MIRROR_UNDELIVERED, forward["_message_id"]))

    async def test_only_real_conversation_is_mirrored(self):
        await self.user_arrives(ALICE)
        await self.flush()
        await self.employee_says("沒按回覆的一則")
        await self.employee_says("/help")
        await self.employee_says("/blocklist")
        await self.user_says(ALICE, "/start")
        self.assertEqual(self.db.mirror_pending(), 0, "沒送出的、指令、提示都不是和客戶的對話")

    async def test_blocking_and_unblocking_a_user_is_noted_in_the_topic(self):
        forwarded = await self.user_arrives(ALICE)
        await self.employee_says("/block", reply_to=forwarded)
        await self.employee_says("/block", reply_to=forwarded)  # 已經封鎖了：不重複記
        await self.user_says(ALICE, "為什麼不理我")  # 黑名單裡的人：不轉給員工，也不送副本
        await self.employee_says("/unblock", reply_to=forwarded)
        await self.flush()
        self.assertEqual(
            self.said_in_topic(),
            [texts.user_card("小明", "ming", ALICE["id"]), texts.mirror_blocked(ALICE_IS), texts.mirror_unblocked(ALICE_IS)],
        )
        self.assertEqual(len(self.sent("forwardMessage")), 1)

    async def test_a_deletion_noticed_while_replying_is_noted_under_the_copy(self):
        forwarded = await self.user_arrives(ALICE)
        await self.flush()
        user_copy = self.only("forwardMessage")["_message_id"]
        self.req.errors["copyMessage"] = lambda params: (
            "Bad Request: message to be replied not found"
            if params.get("reply_parameters") and not params["reply_parameters"].get("allow_sending_without_reply")
            else None
        )
        await self.employee_says("收到", reply_to=forwarded)
        await self.flush()
        note = self.only("sendMessage")
        self.assertEqual((note["text"], note["reply_parameters"]["message_id"]), (texts.MIRROR_DELETED, user_copy))
        self.assertEqual(self.only("copyMessage")["reply_parameters"]["message_id"], user_copy, "副本還在，照樣引用")

    async def test_a_message_deleted_before_it_could_be_copied_is_posted_from_the_transcript(self):
        forwarded = await self.user_arrives(ALICE, "我的訂單編號是 A123")
        self.req.errors["forwardMessage"] = to_topic("Bad Request: message to forward not found")
        with self.assertLogs("bot", level=logging.WARNING):
            await self.flush()
        fallback = self.said_in_topic()[-1]
        self.assertEqual(fallback, texts.mirror_fallback("客戶", "文字", "我的訂單編號是 A123", None))
        self.assertEqual(self.db.mirror_pending(), 0)
        fallback_id = self.sent("sendMessage")[-1]["_message_id"]

        self.req.errors.clear()
        await self.employee_says("收到", reply_to=forwarded)
        await self.flush()
        self.assertEqual(self.only("copyMessage")["reply_parameters"]["message_id"], fallback_id, "員工的回覆引用那一則的紀錄")

    async def test_while_the_topic_is_unavailable_copies_wait_and_keep_their_order(self):
        self.req.errors["sendMessage"] = to_topic("Bad Request: TOPIC_CLOSED")
        first = await self.user_says(ALICE, "第一則")
        second = await self.user_says(ALICE, "第二則")
        with self.assertLogs("bot", level=logging.WARNING):
            self.assertEqual(await self.flush(), 0)
        self.assertEqual(self.db.mirror_pending(), 2)
        self.assertEqual(self.said_to(EMPLOYEE), [], "員工那邊看不出任何異狀")

        # 等待時間還沒過：背景程式不會一直去敲（不加 force 的情況）
        self.req.calls.clear()
        self.assertEqual(await bot.flush_mirror(self.app.bot, self.rt), 0)
        self.assert_silent()

        self.req.errors.clear()
        self.now += bot.MIRROR_RETRY_SECONDS + 1
        self.assertEqual(await bot.flush_mirror(self.app.bot, self.rt), 2)
        self.assertEqual([p["message_id"] for p in self.sent("forwardMessage")], [first, second])

    async def test_a_network_hiccup_keeps_the_copy_for_later(self):
        self.req.errors["forwardMessage"] = to_topic(TimedOut())
        await self.user_says(ALICE, "你好")
        with self.assertLogs("bot", level=logging.WARNING):
            self.assertEqual(await self.flush(), 0)
        self.assertEqual(self.db.mirror_pending(), 1)
        self.req.errors.clear()
        self.assertEqual(await self.flush(), 1)
        self.assertEqual(len(self.sent("forwardMessage")), 1)
        self.assertEqual(self.sent("sendMessage"), [], "小卡上一次已經貼好了，不會重貼")

    async def test_a_copy_that_keeps_failing_by_itself_is_given_up_without_blocking_the_rest(self):
        bad = await self.user_says(ALICE, "這一則一直轉不過去")
        good = await self.user_says(ALICE, "這一則沒問題")

        def forward(params):
            if int(params["chat_id"]) < 0 and params["message_id"] == bad:
                return "Bad Request: MESSAGE_ID_INVALID"
            return None

        def send(params):
            if int(params["chat_id"]) < 0 and "沒辦法直接轉過來" in params.get("text", ""):
                return "Bad Request: MESSAGE_TOO_LONG"
            return None

        self.req.errors.update(forwardMessage=forward, sendMessage=send)
        with self.assertLogs("bot", level=logging.ERROR):
            for _ in range(bot.MIRROR_MAX_ATTEMPTS):
                self.assertEqual(await self.flush(), 0 if _ < bot.MIRROR_MAX_ATTEMPTS - 1 else 1)
        self.assertEqual(self.db.mirror_pending(), 0)
        self.assertEqual(self.sent("forwardMessage")[-1]["message_id"], good, "放棄那一筆之後，後面的照常送")

    async def test_a_reply_still_queued_when_the_employee_is_replaced_is_posted_from_the_transcript(self):
        forwarded = await self.user_arrives(ALICE)
        await self.employee_says("我是舊員工的回覆", reply_to=forwarded)
        with self.assertLogs("bot", level=logging.WARNING):
            await self.assign(EMPLOYEE2, code=NEW_ASSIGN_CODE)
        await self.flush()
        self.assertEqual(self.sent("copyMessage"), [], "舊員工的私訊不能再複製")
        self.assertIn(texts.mirror_fallback("員工", "文字", "我是舊員工的回覆", None), self.said_in_topic())
        self.assertEqual(self.db.mirror_pending(), 0, "清單不會卡住")

    async def test_nothing_is_lost_across_a_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "data" / "relay.db")
            self.db.close()
            first = self.db = DB(path)
            self.app = await self.start(first)
            await self.bind()  # 檔案資料庫是新的：重新綁定、配發
            await self.assign()
            await self.user_says(ALICE, "重啟前")
            await self.user_says(BOB, "重啟前")
            first.close()

            second = self.db = DB(path)
            self.addCleanup(second.close)
            self.app = await self.start(second)
            self.assertEqual(await self.flush(), 2)
            self.assertEqual(len(self.sent("forwardMessage")), 2)

    async def test_after_moving_to_another_topic_copies_go_there_with_a_fresh_card(self):
        await self.user_arrives(ALICE)
        await self.flush()
        self.app = await self.start(self.db, bind_code=config.normalize_code(NEW_BIND_CODE))
        await self.bind(topic=OTHER_TOPIC, code=NEW_BIND_CODE)
        await self.user_says(ALICE, "換話題之後")
        await self.flush()
        card, forward = self.sent("sendMessage")[0], self.only("forwardMessage")
        self.assertEqual((card["message_thread_id"], forward["message_thread_id"]), (OTHER_TOPIC, OTHER_TOPIC))
        self.assertEqual(card["text"], texts.user_card("小明", "ming", ALICE["id"]))

    async def test_the_state_file_reports_pending_copies_and_the_last_problem(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            self.app = await self.start(self.db, state_path=str(path))
            self.req.errors["sendMessage"] = to_topic((403, "Forbidden: bot was kicked from the supergroup chat"))
            await self.user_says(ALICE, "你好")
            with self.assertLogs("bot", level=logging.WARNING):
                await self.flush()
            mirror = json.loads(path.read_text(encoding="utf-8"))["mirror"]
            self.assertEqual(mirror["pending"], 1)
            self.assertIn("kicked", mirror["error"])

            self.req.errors.clear()
            await self.flush()
            mirror = json.loads(path.read_text(encoding="utf-8"))["mirror"]
            self.assertEqual((mirror["pending"], mirror["error"]), (0, None))

    async def test_copies_are_paced_below_the_group_limit(self):
        # Telegram 限制每隻機器人對同一個群組每分鐘約 20 則：送副本時兩則之間至少隔 mirror_interval 秒
        from unittest import mock

        self.rt.mirror_interval = bot.MIRROR_SEND_INTERVAL
        await self.user_says(ALICE, "第一則")
        await self.user_says(ALICE, "第二則")
        with mock.patch("bot.asyncio.sleep", new=mock.AsyncMock()) as sleep:
            self.assertEqual(await self.flush(), 2)
        waits = [call.args[0] for call in sleep.await_args_list]
        self.assertGreaterEqual(len(waits), 2, "小卡、第一則、第二則之間都要隔開")
        for wait in waits:
            self.assertGreater(wait, bot.MIRROR_SEND_INTERVAL - 0.5)
        self.assertGreaterEqual(60 / bot.MIRROR_SEND_INTERVAL, 1, "設定值本身要合理")
        self.assertLessEqual(60 / bot.MIRROR_SEND_INTERVAL, 20, "每分鐘不可以超過 20 則")

    async def test_the_background_sender_wakes_up_when_something_is_queued(self):
        task = asyncio.create_task(bot.mirror_watch(self.app))
        self.addCleanup(task.cancel)
        for _ in range(50):
            if self.rt.mirror_wake is not None:
                break
            await asyncio.sleep(0.01)
        await self.user_says(ALICE, "你好")
        for _ in range(100):
            if self.db.mirror_pending() == 0:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(self.db.mirror_pending(), 0, "排進來之後不必等定時，馬上就送")
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task


class NotBoundYetTest(RelayTestCase):
    BOUND = False

    async def test_copies_wait_until_a_topic_is_bound_then_go_there(self):
        await self.user_says(ALICE, "還沒綁定時傳的")
        self.assertEqual(await self.flush(), 0)
        self.assert_silent()
        self.assertEqual(self.db.mirror_pending(), 1)

        await self.bind()
        self.assertEqual(await self.flush(), 1)
        self.assertEqual(self.names(), ["sendMessage", "forwardMessage"])
        self.assertEqual(self.only("forwardMessage")["message_thread_id"], TOPIC)


class NothingLeaksToTheEmployeeTest(RelayTestCase):
    async def test_copies_and_their_trouble_never_reach_any_private_chat(self):
        forwarded = await self.user_arrives(ALICE)
        await self.employee_says("您好", reply_to=forwarded)
        self.req.errors.update(sendMessage=to_topic("Bad Request: TOPIC_CLOSED"), forwardMessage=to_topic("Bad Request: TOPIC_CLOSED"))
        with self.assertLogs("bot", level=logging.WARNING):
            await self.flush()
        self.req.errors.clear()
        await self.flush()
        self.assertTrue(self.req.calls, "這一次真的有送副本")
        for name, params in self.req.calls:
            self.assertLess(int(params["chat_id"]), 0, f"送副本的過程不可以碰任何私訊：{name}")
