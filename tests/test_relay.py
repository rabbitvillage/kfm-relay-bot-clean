"""中轉流程測試：客戶 → 員工私訊（上行）、員工 → 客戶（下行）、修改同步、送不出去時的提示。

監督版裡員工在自己和機器人的私訊裡收發。Telegram 換成假的，不會真的連網。
這裡關掉首次驗證，只看中轉本身；三項防護在 test_protection.py，配發給員工在 test_employee.py。
"""
import logging

from telegram.error import TimedOut

import texts
from db import IN, NOTE, OUT
from tests.fakes import ALICE, BOB, BOT, EMPLOYEE, OTHER_BOT, user_edit
from tests.harness import RelayTestCase

STAFF = EMPLOYEE["id"]  # 員工和機器人的私訊（私訊的對話編號就是員工的編號）
PHOTO = [{"file_id": "p", "file_unique_id": "u", "width": 1, "height": 1}]


class UpstreamTest(RelayTestCase):
    """上行：客戶私訊機器人 → 員工的私訊。"""

    async def test_first_message_posts_a_card_then_forwards_to_the_employee(self):
        message_id = await self.user_says(ALICE, "請問還有貨嗎")

        self.assertEqual(self.names(), ["sendMessage", "forwardMessage"])
        card = self.only("sendMessage")
        self.assertEqual(card["chat_id"], STAFF)
        self.assertNotIn("message_thread_id", card)
        for expected in ("新客戶", "小明", "@ming", "100"):
            self.assertIn(expected, card["text"])
        forward = self.only("forwardMessage")
        self.assertEqual(forward["chat_id"], STAFF)
        self.assertEqual((forward["from_chat_id"], forward["message_id"]), (ALICE["id"], message_id))
        self.assertEqual(self.said_to(ALICE), [], "轉過去就好，不必每則都回客戶")
        self.assertEqual(self.said_in_topic(), [], "副本由背景排隊送（見 test_mirror.py），處理訊息時不直接送進話題")

        row = self.db.find_mapping(STAFF, forward["_message_id"])
        self.assertEqual((row["user_id"], row["user_message_id"], row["direction"]), (ALICE["id"], message_id, IN))
        self.assertEqual(self.db.find_mapping(STAFF, card["_message_id"])["direction"], NOTE)

    async def test_card_is_posted_only_once_per_user(self):
        await self.user_says(ALICE, "第一則")
        await self.user_says(ALICE, "第二則")
        self.assertEqual(self.names(), ["forwardMessage"])

    async def test_any_kind_of_content_is_forwarded_as_is(self):
        await self.user_says(ALICE, None, photo=PHOTO)
        self.assertEqual(len(self.sent("forwardMessage")), 1)
        await self.user_says(ALICE, None, sticker={
            "file_id": "s", "file_unique_id": "u", "width": 1, "height": 1,
            "is_animated": False, "is_video": False, "type": "regular",
        })
        self.assertEqual(self.names(), ["forwardMessage"])

    async def test_start_shows_welcome_and_is_not_forwarded(self):
        await self.user_says(ALICE, "/start")
        self.assertEqual(self.said_to(ALICE), [texts.DEFAULT_WELCOME])
        self.assertEqual(self.sent("forwardMessage"), [])

    async def test_user_is_told_when_the_message_could_not_reach_the_employee(self):
        self.req.errors["forwardMessage"] = (403, "Forbidden: bot was blocked by the user")  # 員工封鎖了機器人
        await self.user_says(ALICE, "有人嗎")
        self.assertEqual(self.said_to(ALICE), [texts.RELAY_FAILED])

        self.req.errors.clear()
        await self.user_says(ALICE, "再試一次")
        self.assertEqual(self.names(), ["forwardMessage"], "小卡已經貼過，恢復後直接轉發")

    async def test_user_edit_adds_a_note_and_forwards_the_new_version(self):
        message_id = await self.user_says(ALICE, "我要退火")
        first_copy = self.only("forwardMessage")["_message_id"]

        await self.feed(user_edit(ALICE, message_id, "我要退貨"))
        note = self.only("sendMessage")
        self.assertEqual((note["chat_id"], note["text"]), (STAFF, texts.USER_EDITED))
        self.assertEqual(note["reply_parameters"]["message_id"], first_copy)
        again = self.only("forwardMessage")
        self.assertEqual(again["message_id"], message_id)

        # 員工回覆新的那一則，一樣送得到這位客戶
        await self.employee_says("好的", reply_to=again["_message_id"])
        self.assertEqual(self.only("copyMessage")["chat_id"], ALICE["id"])

    async def test_edit_of_a_message_that_was_never_forwarded_is_ignored(self):
        await self.feed(user_edit(ALICE, 31337, "改了一則沒轉過去的"))
        self.assert_silent()

    async def test_content_forwarded_by_the_user_is_labelled_with_who_actually_sent_it(self):
        # 客戶把別人的訊息轉傳過來時，Telegram 顯示的來源是那個「別人」，員工會看不出是哪位客戶傳的
        origin = {"type": "hidden_user", "date": 1, "sender_user_name": "某個第三人"}
        await self.user_arrives(ALICE)

        await self.user_says(ALICE, "別人說的話", forward_origin=origin)
        self.assertEqual(self.names(), ["sendMessage", "forwardMessage"])
        self.assertEqual(self.said_to(EMPLOYEE), [texts.forwarded_by("小明（@ming，ID 100）")])
        note_id = self.only("sendMessage")["_message_id"]

        await self.user_says(ALICE, "還有這則", forward_origin=origin)
        self.assertEqual(self.names(), ["forwardMessage"], "同一人連續轉傳，只說明一次")

        await self.user_arrives(BOB)
        await self.user_says(ALICE, "再一則", forward_origin=origin)
        self.assertEqual(self.names(), ["sendMessage", "forwardMessage"], "中間隔了別的客戶，要再說明一次")

        await self.employee_says("收到", reply_to=note_id)
        self.assertEqual(self.only("copyMessage")["chat_id"], ALICE["id"], "回覆說明那一則也送得到這位客戶")


class DownstreamTest(RelayTestCase):
    """下行：員工在私訊裡回覆 → 客戶。"""

    async def test_reply_is_copied_to_that_user_and_marked_as_delivered(self):
        user_message_id = await self.user_says(ALICE, "請問還有貨嗎")
        forwarded = self.only("forwardMessage")["_message_id"]

        reply_id = await self.employee_says("有的，今天可以出貨", reply_to=forwarded)

        self.assertEqual(self.names(), ["copyMessage", "setMessageReaction"])
        copy = self.only("copyMessage")
        self.assertEqual((copy["chat_id"], copy["from_chat_id"], copy["message_id"]), (ALICE["id"], STAFF, reply_id))
        # 客戶那邊會顯示成「回覆他原本那一則」
        self.assertEqual(copy["reply_parameters"]["message_id"], user_message_id)
        # 先要求「一定要引用得到」：客戶若已刪除原本那一則，Telegram 才會告訴我們（之後會再不強求地重送一次）
        self.assertFalse(copy["reply_parameters"]["allow_sending_without_reply"])
        mark = self.only("setMessageReaction")
        self.assertEqual((mark["chat_id"], mark["message_id"]), (STAFF, reply_id))
        self.assertEqual(mark["reaction"][0]["emoji"], texts.REACTION_SENT)
        self.assertEqual(self.said_in_topic(), [])

        row = self.db.find_mapping(STAFF, reply_id)
        self.assertEqual((row["user_id"], row["user_message_id"], row["direction"]), (ALICE["id"], copy["_message_id"], OUT))

    async def test_each_reply_goes_to_the_user_whose_message_was_replied_to(self):
        alice_msg = await self.user_arrives(ALICE, "我是小明")
        bob_msg = await self.user_arrives(BOB, "我是小華")

        await self.employee_says("給小華", reply_to=bob_msg)
        self.assertEqual(self.only("copyMessage")["chat_id"], BOB["id"])
        await self.employee_says("給小明", reply_to=alice_msg)
        self.assertEqual(self.only("copyMessage")["chat_id"], ALICE["id"])

    async def test_reply_to_the_card_reaches_the_user(self):
        await self.user_says(ALICE)
        card_id = self.only("sendMessage")["_message_id"]

        await self.employee_says("您好", reply_to=card_id)
        copy = self.only("copyMessage")
        self.assertEqual(copy["chat_id"], ALICE["id"])
        self.assertNotIn("reply_parameters", copy, "小卡在客戶那邊沒有對應的訊息，不帶回覆對象")

    async def test_replying_to_an_own_earlier_reply_goes_to_the_same_user(self):
        # 私訊裡沒有同事，回覆自己先前回給客戶的那一則，就是接著跟同一位客戶說
        forwarded = await self.user_arrives(ALICE)
        first = await self.employee_says("明天出貨", reply_to=forwarded)

        await self.employee_says("下午三點前會到", reply_to=first, reply_from=EMPLOYEE)
        copy = self.only("copyMessage")
        self.assertEqual(copy["chat_id"], ALICE["id"])
        self.assertNotIn("reply_parameters", copy)

    async def test_a_message_that_replies_to_nobody_is_not_sent_and_the_employee_is_told_how(self):
        await self.user_arrives(ALICE)

        message_id = await self.employee_says("這位客人昨天也來問過")  # 沒按回覆
        self.assertEqual(self.sent("copyMessage"), [])
        hint = self.only("sendMessage")
        self.assertEqual((hint["chat_id"], hint["text"]), (STAFF, texts.HOW_TO_REPLY))
        self.assertEqual(hint["reply_parameters"]["message_id"], message_id)

        await self.employee_says("同意", reply_to=987654)  # 回覆的是機器人的提示訊息之類，查不到客戶
        self.assertEqual(self.sent("copyMessage"), [])
        self.assertEqual(self.said_to(EMPLOYEE), [texts.HOW_TO_REPLY])

    async def test_text_or_caption_starting_with_slash_is_never_sent_to_the_user(self):
        forwarded = await self.user_arrives(ALICE)
        await self.employee_says("/blokc", reply_to=forwarded)
        self.assertEqual(self.sent("copyMessage"), [])
        self.assertEqual(self.said_to(EMPLOYEE), [texts.unknown_command()])

        await self.employee_says(None, reply_to=forwarded, photo=PHOTO, caption="/blokc 附圖")
        self.assertEqual(self.sent("copyMessage"), [], "附圖的指令也不可以送給客戶")

    async def test_a_command_addressed_to_another_bot_is_ignored(self):
        await self.employee_says(f"/help@{OTHER_BOT['username']}")
        self.assert_silent()
        await self.employee_says(f"/help@{BOT['username']}")
        self.assertEqual(self.said_to(EMPLOYEE), [texts.employee_help()])

    async def test_every_item_of_an_album_reply_is_sent(self):
        forwarded = await self.user_arrives(ALICE)

        await self.employee_says(None, reply_to=forwarded, photo=PHOTO, media_group_id="album-1")
        self.assertEqual(self.only("copyMessage")["chat_id"], ALICE["id"])
        # 就算後面幾張沒有帶回覆對象，也沿用同一組相簿的對象
        await self.employee_says(None, photo=PHOTO, media_group_id="album-1")
        self.assertEqual(self.only("copyMessage")["chat_id"], ALICE["id"])

        self.now += 61  # 過了有效時間，同一個相簿編號不再沿用
        await self.employee_says(None, photo=PHOTO, media_group_id="album-1")
        self.assertEqual(self.sent("copyMessage"), [])

    async def test_an_album_that_replies_to_nobody_gets_one_hint_not_ten(self):
        for _ in range(3):
            await self.employee_says(None, photo=PHOTO, media_group_id="album-2")
            self.assertEqual(self.sent("copyMessage"), [])
        self.assertEqual([name for name, params in self.req.log if name == "sendMessage" and params.get("text") == texts.HOW_TO_REPLY], ["sendMessage"])

    async def test_the_employee_is_told_when_the_user_cannot_be_reached(self):
        forwarded = await self.user_arrives(ALICE)
        self.req.errors["copyMessage"] = (403, "Forbidden: bot was blocked by the user")

        reply_id = await self.employee_says("還在嗎", reply_to=forwarded)

        notice = self.only("sendMessage")
        self.assertEqual((notice["chat_id"], notice["text"]), (STAFF, texts.OUT_FORBIDDEN))
        self.assertEqual(notice["reply_parameters"]["message_id"], reply_id)
        self.assertEqual(self.sent("setMessageReaction"), [], "沒送達就不能標成已送達")
        self.assertIsNone(self.db.find_mapping(STAFF, reply_id))

    async def test_the_employee_is_told_when_delivery_is_uncertain(self):
        # 連線逾時不代表沒送到；如果說「沒有送達」，員工重傳就可能變成重複
        forwarded = await self.user_arrives(ALICE)
        self.req.errors["copyMessage"] = TimedOut()
        await self.employee_says("您好", reply_to=forwarded)
        self.assertEqual(self.said_to(EMPLOYEE), [texts.OUT_UNCERTAIN])
        self.assertEqual(self.sent("setMessageReaction"), [])

    async def test_the_employee_sees_the_reason_when_a_message_cannot_be_copied(self):
        forwarded = await self.user_arrives(ALICE)
        self.req.errors["copyMessage"] = "Bad Request: message can't be copied"
        await self.employee_says("（一則無法複製的訊息）", reply_to=forwarded)
        self.assertEqual(self.said_to(EMPLOYEE), [texts.out_failed("Message can't be copied")])

    async def test_a_failed_delivery_mark_does_not_break_the_relay(self):
        forwarded = await self.user_arrives(ALICE)
        self.req.errors["setMessageReaction"] = "Bad Request: REACTION_INVALID"

        with self.assertLogs("bot", level=logging.WARNING) as logs:
            reply_id = await self.employee_says("收到", reply_to=forwarded)
        self.assertEqual(len(self.sent("copyMessage")), 1)
        self.assertIsNotNone(self.db.find_mapping(STAFF, reply_id))
        self.assertEqual(self.said_to(EMPLOYEE), [])
        self.assertIn("表情回應", logs.output[0])

    async def test_copy_without_an_id_yet_still_routes_but_cannot_be_edited_later(self):
        forwarded = await self.user_arrives(ALICE)
        self.req.copy_message_id = 0  # Telegram 排了程、還沒真正送出

        reply_id = await self.employee_says("稍後送達", reply_to=forwarded)
        self.assertIsNone(self.db.find_mapping(STAFF, reply_id)["user_message_id"])
        await self.feed(user_edit(EMPLOYEE, reply_id, "改一下", reply_to=forwarded))
        self.assert_silent()


class EditSyncTest(RelayTestCase):
    """員工修改已送出的訊息，客戶那邊那一則要跟著改。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.forwarded = await self.user_arrives(ALICE)

    async def test_edited_text_is_synced_to_the_users_copy(self):
        reply_id = await self.employee_says("明天出或", reply_to=self.forwarded)
        copy_id = self.only("copyMessage")["_message_id"]

        await self.feed(user_edit(EMPLOYEE, reply_id, "明天出貨", reply_to=self.forwarded))

        edit = self.only("editMessageText")
        self.assertEqual((edit["chat_id"], edit["message_id"], edit["text"]), (ALICE["id"], copy_id, "明天出貨"))
        self.assertEqual(self.only("setMessageReaction")["reaction"][0]["emoji"], texts.REACTION_EDITED)

    async def test_edited_caption_is_synced(self):
        reply_id = await self.employee_says(None, reply_to=self.forwarded, photo=PHOTO, caption="商品找")
        copy_id = self.only("copyMessage")["_message_id"]

        await self.feed(user_edit(EMPLOYEE, reply_id, None, reply_to=self.forwarded, photo=PHOTO, caption="商品照"))

        edit = self.only("editMessageCaption")
        self.assertEqual((edit["chat_id"], edit["message_id"], edit["caption"]), (ALICE["id"], copy_id, "商品照"))

    async def test_edit_of_a_message_that_was_never_sent_is_ignored(self):
        unsent = await self.employee_says("沒按回覆的一則")
        await self.feed(user_edit(EMPLOYEE, unsent, "沒按回覆的一則（修正）"))
        self.assert_silent()

    async def test_nothing_is_said_when_the_content_did_not_actually_change(self):
        reply_id = await self.employee_says("好的", reply_to=self.forwarded)
        self.req.errors["editMessageText"] = "Bad Request: message is not modified"
        await self.feed(user_edit(EMPLOYEE, reply_id, "好的", reply_to=self.forwarded))
        self.assertEqual(self.names(), ["editMessageText"])

    async def test_the_employee_is_told_when_an_edit_could_not_be_synced(self):
        reply_id = await self.employee_says("好的", reply_to=self.forwarded)
        self.req.errors["editMessageText"] = "Bad Request: message can't be edited"
        await self.feed(user_edit(EMPLOYEE, reply_id, "好的，馬上處理", reply_to=self.forwarded))
        self.assertEqual(self.said_to(EMPLOYEE), [texts.edit_not_synced("Message can't be edited")])
        self.assertEqual(self.sent("setMessageReaction"), [])


class TokenSwapTest(RelayTestCase):
    """換過金鑰（換成另一隻機器人）之後，舊的對應紀錄只用來認客戶。"""

    OLD_BOT = 1

    async def test_old_records_still_route_but_are_not_quoted_or_edited(self):
        # 舊機器人時期留下的紀錄：一則客戶來訊、一則員工回覆
        self.db.see_user(ALICE["id"], "小明", "ming", 1)
        self.db.add_mapping(STAFF, 50, ALICE["id"], 777, IN, 1, self.OLD_BOT)
        self.db.add_mapping(STAFF, 51, ALICE["id"], 778, OUT, 1, self.OLD_BOT)

        await self.employee_says("換新機器人了，還在嗎", reply_to=50)
        copy = self.only("copyMessage")
        self.assertEqual(copy["chat_id"], ALICE["id"])
        self.assertNotIn("reply_parameters", copy, "舊編號在新機器人的對話裡指的是別則訊息，不能引用")

        await self.feed(user_edit(EMPLOYEE, 51, "改舊訊息", reply_to=50))
        self.assert_silent()


class TopicIsReadOnlyTest(RelayTestCase):
    """綁定的話題只看不回：在那裡說的話不會送給客戶，也不會送給員工。"""

    async def test_replying_in_the_topic_sends_nothing_anywhere(self):
        await self.user_arrives(ALICE)
        await self.agent_says("我來回這位客人", reply_to=555, reply_from=BOT)
        await self.agent_says("這位員工回得太慢")
        await self.agent_says("/block")
        await self.agent_says("/help")
        self.assert_silent()


class NoEmployeeYetTest(RelayTestCase):
    """還沒配發給員工時。"""

    ASSIGNED = False

    async def test_user_is_told_the_service_is_not_ready(self):
        await self.user_says(ALICE, "有人嗎")
        self.assertEqual(self.names(), ["sendMessage"])
        self.assertEqual(self.said_to(ALICE), [texts.NOT_READY])


class UnboundTest(RelayTestCase):
    """還沒綁定話題時，客戶與員工之間照常中轉。"""

    BOUND = False

    async def test_relay_works_without_a_bound_topic(self):
        forwarded = await self.user_arrives(ALICE)
        await self.employee_says("您好", reply_to=forwarded)
        self.assertEqual(self.only("copyMessage")["chat_id"], ALICE["id"])


class PrivacyTest(RelayTestCase):
    """資料最小化：訊息內容只落在對話紀錄那一張表，不進其他資料表，也不進程式的紀錄。"""

    async def test_message_content_is_only_stored_in_the_transcript_and_never_logged(self):
        secret = "我的卡號是四二四二"
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("bot").setLevel(logging.DEBUG)
            forwarded = await self.user_arrives(ALICE, secret)
            await self.employee_says(f"收到：{secret}", reply_to=forwarded)
            logging.getLogger("bot").info("（確保至少有一筆紀錄）")

        dump = [line for line in self.db.conn.iterdump() if secret in line]
        self.assertEqual(len(dump), 2, "客戶來訊與員工回覆各一筆")
        for line in dump:
            self.assertTrue(line.startswith('INSERT INTO "transcript"'), line)
        self.assertNotIn(secret, "\n".join(record.getMessage() for record in logs.records if record.name == "bot"))
