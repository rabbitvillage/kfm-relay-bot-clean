"""三項防護的測試：首次驗證、黑名單、頻率限制；另外檢查遇到 Telegram 平台頻率限制時會等待後重試。

注意兩種「頻率限制」不同：FloodGate 是我們對用戶的限制；429 是 Telegram 對機器人的限制。
"""
import re
import unittest
import warnings
from unittest import mock

from telegram import Update

import texts
from bot import (
    VERIFY_CHOICES,
    VERIFY_HOLD_LIMIT,
    VERIFY_LOCK_SECONDS,
    VERIFY_REPROMPT_SECONDS,
    FloodGate,
    build_application,
)
from db import DB
from tests.fakes import ALICE, BOB, EMPLOYEE, OTHER_BOT, FakeRequest, make_cfg, user_message
from tests.harness import RelayTestCase


def read_challenge(prompt: dict) -> tuple[str, list[str]]:
    """從一則驗證題找出：正確按鈕、其他按鈕（都是按下去會送出的資料）。"""
    wanted = re.search("「(.+?)」", prompt["text"]).group(1)
    buttons = [button for row in prompt["reply_markup"]["inline_keyboard"] for button in row]
    right = [b["callback_data"] for b in buttons if b["text"] == wanted]
    wrong = [b["callback_data"] for b in buttons if b["text"] != wanted]
    assert len(buttons) == VERIFY_CHOICES and len(right) == 1, buttons
    return right[0], wrong


class VerificationTest(RelayTestCase):
    CFG = {"verify_enabled": True, "flood_max_messages": 100}  # 頻率限制另外測，這裡放寬

    def challenge(self, user: dict = ALICE) -> tuple[str, list[str]]:
        """機器人剛發出（或剛改寫）的那一則驗證題。"""
        prompts = [p for p in self.sent("sendMessage") + self.sent("editMessageText") if "reply_markup" in p]
        self.assertEqual(int(prompts[-1]["chat_id"]), user["id"])
        return read_challenge(prompts[-1])

    async def test_first_message_is_held_and_a_challenge_is_sent(self):
        await self.user_says(ALICE, "你好")
        self.assertEqual(self.names(), ["sendMessage"])
        self.assertEqual(self.sent("forwardMessage"), [], "通過驗證之前不可以轉給客服")
        self.challenge()

    async def test_correct_answer_releases_the_held_messages_in_order(self):
        first = await self.user_says(ALICE, "第一則")
        right, _ = self.challenge()
        second = await self.user_says(ALICE, "第二則")
        self.assert_silent()  # 題目剛發過，不重複發

        await self.press(ALICE, right)

        self.assertTrue(self.db.is_verified(ALICE["id"]))
        self.assertEqual([p["message_id"] for p in self.sent("forwardMessage")], [first, second])
        self.assertEqual(self.only("editMessageText")["text"], texts.VERIFY_OK_SENT)
        self.assertNotIn("reply_markup", self.only("editMessageText"), "通過後按鈕要拿掉")

        await self.user_says(ALICE, "第三則")
        self.assertEqual(self.names(), ["forwardMessage"], "通過之後直接轉發")

    async def test_start_gets_welcome_with_the_challenge_and_is_not_held(self):
        await self.user_says(ALICE, "/start")
        prompt = self.only("sendMessage")
        self.assertTrue(prompt["text"].startswith(texts.DEFAULT_WELCOME))
        right, _ = self.challenge()

        await self.press(ALICE, right)
        self.assertEqual(self.sent("forwardMessage"), [])
        self.assertEqual(self.only("editMessageText")["text"], texts.VERIFY_OK)

    async def test_wrong_answers_give_a_new_challenge_then_a_temporary_lock(self):
        await self.user_says(ALICE, "你好")
        for _ in range(2):
            _, wrong = self.challenge()
            await self.press(ALICE, wrong[0])
            self.assertIn("再試一次", self.only("editMessageText")["text"])
        _, wrong = self.challenge()
        await self.press(ALICE, wrong[0])
        self.assertEqual(self.only("editMessageText")["text"], texts.verify_locked(VERIFY_LOCK_SECONDS // 60))
        self.assertFalse(self.db.is_verified(ALICE["id"]))

        await self.user_says(ALICE, "讓我進去")
        self.assertEqual(self.said_to(ALICE), [texts.verify_locked(10)])

        self.now += VERIFY_LOCK_SECONDS + 1
        await self.user_says(ALICE, "我回來了")
        right, _ = self.challenge()
        await self.press(ALICE, right)
        self.assertTrue(self.db.is_verified(ALICE["id"]))
        self.assertEqual(len(self.sent("forwardMessage")), 1, "鎖定前暫留的訊息已放掉，只補送鎖定後這一則")

    async def test_only_the_latest_messages_are_held_and_the_user_is_told(self):
        ids = [await self.user_says(ALICE, f"第 {i} 則") for i in range(VERIFY_HOLD_LIMIT + 2)]
        self.now += VERIFY_REPROMPT_SECONDS
        ids.append(await self.user_says(ALICE, "還在嗎"))  # 過了一段時間還沒驗證，題目會重發
        right, _ = self.challenge()

        await self.press(ALICE, right)
        self.assertEqual([p["message_id"] for p in self.sent("forwardMessage")], ids[-VERIFY_HOLD_LIMIT:])
        self.assertIn(texts.verify_dropped(3), self.only("editMessageText")["text"])

    async def test_a_whole_album_sent_first_is_held_and_released(self):
        photo = [{"file_id": "p", "file_unique_id": "u", "width": 1, "height": 1}]
        ids = [await self.user_says(ALICE, None, photo=photo, media_group_id="first-album") for _ in range(10)]
        right, _ = read_challenge(next(p for _, p in self.req.log if "reply_markup" in p))

        await self.press(ALICE, right)
        self.assertEqual([p["message_id"] for p in self.sent("forwardMessage")], ids)
        self.assertEqual(self.only("editMessageText")["text"], texts.VERIFY_OK_SENT)

    async def test_held_forwarded_content_is_still_labelled_when_released(self):
        origin = {"type": "hidden_user", "date": 1, "sender_user_name": "某個第三人"}
        await self.user_says(ALICE, "別人說的話", forward_origin=origin)
        right, _ = self.challenge()
        await self.press(ALICE, right)
        self.assertIn(texts.forwarded_by("小明（@ming，ID 100）"), self.said_to(EMPLOYEE))

    async def test_button_of_an_old_challenge_is_rejected(self):
        await self.user_says(ALICE, "你好")
        right, wrong = self.challenge()
        await self.press(ALICE, wrong[0])  # 答錯後已換新題，舊題的按鈕全部失效
        await self.press(ALICE, right)
        answer = self.only("answerCallbackQuery")
        self.assertEqual(answer["text"], texts.VERIFY_EXPIRED)
        self.assertFalse(self.db.is_verified(ALICE["id"]))

    async def test_passing_once_is_remembered_across_restarts(self):
        await self.user_says(ALICE, "你好")
        right, _ = self.challenge()
        await self.press(ALICE, right)

        self.app = await self.start(self.db)
        await self.user_says(ALICE, "重啟後")
        self.assertEqual(self.names(), ["forwardMessage"])

    async def test_each_user_has_their_own_challenge(self):
        await self.user_says(ALICE, "你好")
        alice_right, _ = self.challenge()
        await self.user_says(BOB, "你好")
        await self.press(BOB, alice_right)  # 拿別人的題目來按
        self.assertFalse(self.db.is_verified(BOB["id"]))


class VerificationNoEmployeeTest(RelayTestCase):
    CFG = {"verify_enabled": True}
    ASSIGNED = False

    async def test_held_messages_are_not_lost_silently_when_there_is_no_employee_yet(self):
        await self.user_says(ALICE, "你好")
        right, _ = read_challenge(self.only("sendMessage"))

        await self.press(ALICE, right)
        self.assertEqual(self.said_to(ALICE), [texts.NOT_READY])
        self.assertEqual(self.only("editMessageText")["text"], texts.VERIFY_OK)


class BlocklistTest(RelayTestCase):
    """黑名單：員工在自己和機器人的私訊裡，對客戶的訊息回覆 /block。"""

    async def test_blocking_by_reply_stops_relaying_and_the_bot_stays_silent(self):
        forwarded = await self.user_arrives(ALICE)

        await self.employee_says("/block", reply_to=forwarded)
        self.assertEqual(self.said_to(EMPLOYEE), [texts.blocked("小明（@ming，ID 100）", ALICE["id"])])
        self.assertTrue(self.db.is_blocked(ALICE["id"]))
        self.assertEqual(self.db.blocklist()[0]["blocked_by"], EMPLOYEE["id"])

        await self.user_says(ALICE, "為什麼不理我")
        self.assert_silent()
        await self.user_says(ALICE, "/start")
        self.assert_silent()

    async def test_other_users_are_not_affected(self):
        forwarded = await self.user_arrives(ALICE)
        await self.employee_says("/block", reply_to=forwarded)
        await self.user_says(BOB, "我沒事吧")
        self.assertEqual(len(self.sent("forwardMessage")), 1)

    async def test_unblock_by_reply_or_by_id(self):
        forwarded = await self.user_arrives(ALICE)
        await self.employee_says("/block", reply_to=forwarded)

        await self.employee_says("/unblock", reply_to=forwarded)
        self.assertEqual(self.said_to(EMPLOYEE), [texts.unblocked("小明（@ming，ID 100）")])
        await self.user_says(ALICE, "我回來了")
        self.assertEqual(self.names(), ["forwardMessage"])

        await self.employee_says(f"/block {ALICE['id']}")
        self.assertTrue(self.db.is_blocked(ALICE["id"]))
        await self.employee_says(f"/unblock {ALICE['id']}")
        self.assertFalse(self.db.is_blocked(ALICE["id"]))
        await self.employee_says(f"/unblock {ALICE['id']}")
        self.assertEqual(self.said_to(EMPLOYEE), [texts.NOT_BLOCKED])

    async def test_blocklist_command_lists_blocked_users(self):
        await self.employee_says("/blocklist")
        self.assertEqual(self.said_to(EMPLOYEE), [texts.BLOCKLIST_EMPTY])

        forwarded = await self.user_arrives(ALICE)
        await self.employee_says("/block", reply_to=forwarded)
        await self.employee_says("/blocklist")
        listing = self.said_to(EMPLOYEE)[0]
        self.assertIn("共 1 位", listing)
        self.assertIn("小明（@ming，ID 100）", listing)

    async def test_block_needs_a_target(self):
        await self.employee_says("/block")
        self.assertEqual(self.said_to(EMPLOYEE), [texts.need_reply("/block")])
        await self.employee_says("/block", reply_to=424242)  # 回覆的不是任何客戶的訊息
        self.assertEqual(self.said_to(EMPLOYEE), [texts.need_reply("/block")])

    async def test_command_addressed_to_another_bot_is_ignored(self):
        forwarded = await self.user_arrives(ALICE)
        await self.employee_says(f"/block@{OTHER_BOT['username']}", reply_to=forwarded)
        self.assert_silent()
        self.assertFalse(self.db.is_blocked(ALICE["id"]))


class BlockedVerificationTest(RelayTestCase):
    CFG = {"verify_enabled": True}

    async def test_blocked_user_cannot_get_in_through_verification(self):
        await self.user_says(ALICE, "你好")
        right, _ = read_challenge(self.only("sendMessage"))
        await self.employee_says(f"/block {ALICE['id']}")

        await self.press(ALICE, right)
        self.assertEqual(self.names(), ["answerCallbackQuery"])
        self.assertFalse(self.db.is_verified(ALICE["id"]))


class AntiFloodTest(RelayTestCase):
    CFG = {"flood_max_messages": 3, "flood_window_seconds": 60}

    async def test_messages_over_the_limit_are_not_forwarded_and_the_user_is_told_once(self):
        for i in range(3):
            await self.user_says(ALICE, f"第 {i} 則")
            self.assertEqual(len(self.sent("forwardMessage")), 1)

        await self.user_says(ALICE, "第 4 則")
        self.assertEqual(self.names(), ["sendMessage"])
        self.assertEqual(self.said_to(ALICE), [texts.slow_down(60)])
        await self.user_says(ALICE, "第 5 則")
        self.assert_silent()  # 同一段時間內只提示一次

        self.now += 60
        await self.user_says(ALICE, "過一分鐘了")
        self.assertEqual(self.names(), ["forwardMessage"])

    async def test_an_album_counts_as_one_message(self):
        photo = [{"file_id": "p", "file_unique_id": "u", "width": 1, "height": 1}]
        for _ in range(10):
            await self.user_says(ALICE, None, photo=photo, media_group_id="album-9")
            self.assertEqual(len(self.sent("forwardMessage")), 1)
        for i in range(2):
            await self.user_says(ALICE, f"相簿之後第 {i} 則")
            self.assertEqual(len(self.sent("forwardMessage")), 1)
        await self.user_says(ALICE, "第 4 則（相簿算 1 則）")
        self.assertEqual(self.said_to(ALICE), [texts.slow_down(60)])

    async def test_an_album_is_refused_whole_when_over_the_limit(self):
        photo = [{"file_id": "p", "file_unique_id": "u", "width": 1, "height": 1}]
        for i in range(3):
            await self.user_says(ALICE, f"第 {i} 則")
        for _ in range(3):
            await self.user_says(ALICE, None, photo=photo, media_group_id="album-late")
            self.assertEqual(self.sent("forwardMessage"), [])

    async def test_limit_is_counted_per_user(self):
        for i in range(3):
            await self.user_says(ALICE, f"第 {i} 則")
        await self.user_says(BOB, "我才剛來")
        self.assertEqual(len(self.sent("forwardMessage")), 1)

    def test_idle_users_are_forgotten(self):
        gate = FloodGate(max_messages=3, window_seconds=60)
        for user_id in range(499):
            gate.allow(user_id, now=0.0)
        gate.should_notify(1, now=0.0)
        gate.allow(1000, now=120.0)  # 第 500 次呼叫時順手清理
        self.assertEqual(list(gate._seen), [1000])
        self.assertEqual(gate._notified, {})


class PlatformRateLimitTest(unittest.IsolatedAsyncioTestCase):
    """Telegram 對機器人的平台頻率限制：收到 429 要依對方給的秒數等待後重試。"""

    async def test_retry_after_is_honoured(self):
        req = FakeRequest()
        db = DB(":memory:")
        self.addCleanup(db.close)
        app = build_application(make_cfg(), db, request=req, rate_limit=True)  # 還沒配發給員工：客戶來訊只會收到私訊提示
        await app.initialize()
        self.addAsyncCleanup(app.shutdown)
        attempts = []

        def flaky(params):
            attempts.append(params)
            if len(attempts) == 1:
                return (429, "Too Many Requests: retry after 7", {"retry_after": 7})
            return None

        req.errors["sendMessage"] = flaky
        with (
            mock.patch("telegram.ext._aioratelimiter.asyncio.sleep", new=mock.AsyncMock()) as sleep,
            self.assertLogs("telegram.ext.AIORateLimiter", level="INFO"),
            warnings.catch_warnings(),
        ):
            warnings.simplefilter("ignore")  # 程式庫內部的棄用警告，和本專案無關
            await app.process_update(Update.de_json(user_message(BOB, "你好"), app.bot))

        self.assertEqual(len(attempts), 2, "第一次被限流，等待後重試成功")
        self.assertGreaterEqual(sleep.await_args.args[0], 7)
        self.assertEqual((attempts[1]["chat_id"], attempts[1]["text"]), (BOB["id"], texts.NOT_READY))
