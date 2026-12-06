"""對話紀錄測試：客戶與員工的每一則訊息都記下內容；媒體只記註記；修改會多一筆，原本的留著；
發現訊息已被刪除時會多一筆「已刪除」。"""
import logging

import config
import texts

from db import EDIT, IN, NEW, OUT
from tests.fakes import ALICE, BOB, EMPLOYEE, user_edit
from tests.harness import RelayTestCase

STAFF = EMPLOYEE["id"]  # 員工和機器人的私訊


class TranscriptCase(RelayTestCase):
    def rows(self) -> list[dict]:
        return [dict(row) for row in self.db.conn.execute("SELECT * FROM transcript ORDER BY id")]


class TranscriptTest(TranscriptCase):
    async def test_both_directions_are_recorded_with_who_said_it(self):
        user_message_id = await self.user_says(ALICE, "想問營業時間")
        forwarded = self.only("forwardMessage")["_message_id"]
        staff_message_id = await self.employee_says("早上九點到晚上六點", reply_to=forwarded)

        first, second = self.rows()
        self.assertEqual(
            (first["direction"], first["event"], first["user_id"], first["chat_id"], first["message_id"]),
            (IN, NEW, ALICE["id"], ALICE["id"], user_message_id),
        )
        self.assertEqual((first["kind"], first["text"], first["delivered"]), ("文字", "想問營業時間", 1))
        self.assertEqual(
            (second["direction"], second["event"], second["user_id"], second["chat_id"], second["message_id"]),
            (OUT, NEW, ALICE["id"], STAFF, staff_message_id),
        )
        self.assertEqual((second["sender_id"], second["sender_name"]), (EMPLOYEE["id"], EMPLOYEE["first_name"]))
        self.assertEqual((second["text"], second["delivered"]), ("早上九點到晚上六點", 1))

    async def test_media_keeps_a_note_and_the_caption_but_nothing_is_downloaded(self):
        await self.user_says(ALICE, None, photo=[{"file_id": "p", "file_unique_id": "u", "width": 9, "height": 9}], caption="收據")
        await self.user_says(
            ALICE, None, document={"file_id": "d", "file_unique_id": "u", "file_name": "合約.pdf", "mime_type": "application/pdf", "file_size": 1234}
        )
        await self.user_says(ALICE, None, voice={"file_id": "v", "file_unique_id": "u", "duration": 7})
        photo, document, voice = self.rows()
        self.assertEqual((photo["kind"], photo["text"], photo["media_note"]), ("圖片", "收據", None))
        self.assertEqual((document["kind"], document["text"]), ("檔案", None))
        self.assertEqual(document["media_note"], "合約.pdf；application/pdf；1234 位元組")
        self.assertEqual((voice["kind"], voice["media_note"]), ("語音", "7 秒"))
        self.assertNotIn("getFile", self.all_actions())

    async def test_a_user_edit_adds_a_row_and_keeps_the_original(self):
        message_id = await self.user_says(ALICE, "明天見")
        await self.feed(user_edit(ALICE, message_id, "後天見"))
        original, edited = self.rows()
        self.assertEqual((original["event"], original["text"]), (NEW, "明天見"))
        self.assertEqual((edited["event"], edited["text"], edited["message_id"], edited["delivered"]), (EDIT, "後天見", message_id, 1))

    async def test_an_employee_edit_adds_a_row_and_says_whether_it_reached_the_user(self):
        forwarded = await self.user_arrives(ALICE)
        reply = await self.employee_says("三點", reply_to=forwarded)
        await self.feed(user_edit(EMPLOYEE, reply, "四點", reply_to=forwarded))
        self.req.errors["editMessageText"] = "Bad Request: message can't be edited"
        await self.feed(user_edit(EMPLOYEE, reply, "五點", reply_to=forwarded))
        rows = [row for row in self.rows() if row["direction"] == OUT]
        self.assertEqual([(row["event"], row["text"], row["delivered"]) for row in rows], [(NEW, "三點", 1), (EDIT, "四點", 1), (EDIT, "五點", 0)])

    async def test_unsent_messages_and_commands_are_not_recorded(self):
        forwarded = await self.user_arrives(ALICE)
        await self.employee_says("這位我來處理")  # 沒有回覆任何客戶的訊息：沒有送出
        await self.employee_says("/block", reply_to=forwarded)
        await self.user_says(ALICE, "/start")
        await self.user_says(ALICE, "還在嗎")  # 已經在黑名單：不記
        self.assertEqual(len(self.rows()), 1)

    async def test_something_that_looks_like_a_bot_token_is_masked_before_it_is_stored(self):
        fake = "12345678:" + "Z" * 35  # 執行時才組出來的假金鑰
        self.assertRegex(fake, config.TOKEN_PATTERN)
        await self.user_says(ALICE, f"我的金鑰是 {fake} 幫我看")
        self.assertEqual(self.rows()[0]["text"], "我的金鑰是 <金鑰> 幫我看")

    async def test_a_failure_to_record_never_stops_the_relay(self):
        self.db.conn.execute("DROP TABLE transcript")
        message_id = await self.user_says(BOB, "有人嗎")
        self.only("forwardMessage")
        await self.feed(user_edit(BOB, message_id, "有人在嗎"))
        self.only("forwardMessage")


class HeldUntilVerifiedTest(TranscriptCase):
    CFG = {"verify_enabled": True}

    async def test_a_message_waiting_for_verification_is_recorded_as_not_delivered_yet(self):
        await self.user_says(ALICE, "第一次來")
        (row,) = self.rows()
        self.assertEqual((row["text"], row["delivered"]), ("第一次來", 0))
        challenge = self.rt.challenges[ALICE["id"]]
        await self.press(ALICE, f"v:{challenge.nonce}:{challenge.answer}")
        self.assertEqual(self.rows()[0]["delivered"], 1, "通過驗證、補送給員工之後改記為已送達")


NOT_FOUND = "Bad Request: message to be replied not found"


def strict_only(error: str):
    """只有「一定要引用得到」的那一次請求會失敗：模擬被引用的那一則已經不在了。"""

    def decide(params: dict):
        reply = params.get("reply_parameters")
        return error if reply and not reply.get("allow_sending_without_reply") else None

    return decide


class DeletionNoticedTest(TranscriptCase):
    """Telegram 不會通知刪除；員工回覆一則已被客戶刪掉的訊息時，是機器人發現這件事的時機。"""

    async def test_replying_to_a_message_the_user_deleted_still_delivers_and_marks_it_deleted(self):
        user_message_id = await self.user_says(ALICE, "我的卡號是四二四二")
        forwarded = self.only("forwardMessage")["_message_id"]
        self.now += 600
        self.req.errors["copyMessage"] = strict_only(NOT_FOUND)

        await self.employee_says("收到", reply_to=forwarded)

        strict, lenient = self.sent("copyMessage")
        self.assertFalse(strict["reply_parameters"]["allow_sending_without_reply"])
        self.assertTrue(lenient["reply_parameters"]["allow_sending_without_reply"])
        self.assertEqual(self.said_to(EMPLOYEE), [], "員工不必多做任何事，也不會被打擾")
        self.assertEqual(len(self.sent("setMessageReaction")), 1, "員工的訊息照常送達並標上回條")
        original, deleted, reply = self.rows()
        self.assertEqual(
            (deleted["event"], deleted["direction"], deleted["chat_id"], deleted["message_id"]),
            ("delete", IN, ALICE["id"], user_message_id),
        )
        self.assertEqual(
            (deleted["text"], deleted["via"], deleted["last_seen"], deleted["at"]),
            ("我的卡號是四二四二", "reply", original["at"], original["at"] + 600),
        )
        self.assertEqual((reply["direction"], reply["event"], reply["delivered"]), (OUT, NEW, 1))

        # 之後再回覆同一則：已經知道它被刪了，不再引用，也不重複標註
        self.req.errors.pop("copyMessage")
        await self.employee_says("還有別的問題嗎", reply_to=forwarded)
        self.assertNotIn("reply_parameters", self.only("copyMessage"))
        self.assertEqual([row["event"] for row in self.rows()].count("delete"), 1)

    async def test_other_wordings_about_the_quoted_message_resend_but_mark_nothing(self):
        # 只有 Telegram 明說「找不到」才標註；其他說法寧可不標，免得把沒刪的訊息記成已刪除
        forwarded = await self.user_arrives(ALICE)
        self.req.errors["copyMessage"] = strict_only("Bad Request: REPLY_MESSAGE_ID_INVALID")
        with self.assertLogs("bot", level=logging.WARNING) as logs:
            await self.employee_says("收到", reply_to=forwarded)
        self.assertEqual(len(self.sent("copyMessage")), 2, "不強求引用再送一次，訊息照常送達")
        self.assertEqual(len(self.sent("setMessageReaction")), 1)
        self.assertEqual([row["event"] for row in self.rows()], [NEW, NEW])
        self.assertIn("沒有標註為已刪除", logs.output[0])

    async def test_failures_unrelated_to_the_quoted_message_are_not_retried(self):
        forwarded = await self.user_arrives(ALICE)
        self.req.errors["copyMessage"] = "Bad Request: message can't be copied"
        await self.employee_says("你好", reply_to=forwarded)
        self.assertEqual(len(self.sent("copyMessage")), 1)
        self.assertEqual(self.said_to(EMPLOYEE), [texts.out_failed("Message can't be copied")])
        self.assertEqual([row["event"] for row in self.rows()], [NEW])

    async def test_the_employee_is_still_told_when_the_resend_fails_too(self):
        forwarded = await self.user_arrives(ALICE)
        self.req.errors["copyMessage"] = NOT_FOUND  # 兩次都失敗（不該發生，但不可以讓員工以為送出去了）
        await self.employee_says("收到", reply_to=forwarded)
        self.assertEqual(self.said_to(EMPLOYEE), [texts.out_failed("Message to be replied not found")])
        self.assertEqual(self.sent("setMessageReaction"), [])

    async def test_a_deleted_message_from_before_the_transcript_existed_is_still_noted(self):
        forwarded = await self.user_arrives(ALICE)
        self.db.conn.execute("DELETE FROM transcript")
        self.req.errors["copyMessage"] = strict_only(NOT_FOUND)
        await self.employee_says("收到", reply_to=forwarded)
        deleted, _ = self.rows()
        self.assertEqual((deleted["event"], deleted["kind"], deleted["text"]), ("delete", "（沒有紀錄）", None))

    async def test_noticing_a_deletion_never_blocks_the_reply_even_if_recording_fails(self):
        forwarded = await self.user_arrives(ALICE)
        self.db.conn.execute("DROP TABLE transcript")
        self.req.errors["copyMessage"] = strict_only(NOT_FOUND)
        await self.employee_says("收到", reply_to=forwarded)
        self.assertEqual(len(self.sent("copyMessage")), 2)
        self.assertEqual(len(self.sent("setMessageReaction")), 1)

