"""業主插話的測試：業主在監督群組裡對某位客戶的副本回覆「/say 要說的話」，機器人用自己的名義送給那位客戶。

預設關閉（共用設定 OWNER_REPLY_ENABLED）；關閉時出口閘門本身也擋。只有業主名單裡的人能用；員工看不到這一則。
"""
import logging

import texts
from db import OUT
from tests.fakes import (
    AGENT,
    ALICE,
    ANONYMOUS_ADMIN,
    BOB,
    EMPLOYEE,
    OTHER_BOT,
    OWNER,
    STAFF_CHAT,
    TOPIC,
)
from tests.harness import RelayTestCase

GROUP = STAFF_CHAT["id"]
OWNERS = frozenset({OWNER["id"]})
PHOTO = [{"file_id": "p", "file_unique_id": "u", "width": 1, "height": 1}]


class ReplyCase(RelayTestCase):
    async def user_in_topic(self, user: dict = ALICE, text: str = "我要退貨") -> tuple[int, int, int]:
        """客戶傳一則訊息、副本送進話題。回傳（客戶那邊的編號, 員工私訊裡的編號, 話題裡副本的編號）。"""
        message_id = await self.user_says(user, text)
        forwarded = self.sent("forwardMessage")[0]["_message_id"]
        await self.flush()
        copy = [p for p in self.sent("forwardMessage") if int(p["from_chat_id"]) == user["id"]][-1]["_message_id"]
        return message_id, forwarded, copy

    def transcript(self) -> list[dict]:
        return [dict(row) for row in self.db.conn.execute("SELECT * FROM transcript ORDER BY id")]


class OffByDefaultTest(ReplyCase):
    CFG = {"owner_ids": OWNERS}

    async def test_the_owner_is_told_it_is_off_and_nothing_reaches_the_user(self):
        _, _, copy = await self.user_in_topic()
        await self.agent_says("/say 我是主管", sender=OWNER, reply_to=copy)
        self.assertEqual(self.said_in_topic(), [texts.OWNER_REPLY_OFF])
        self.assertEqual(self.said_to(ALICE), [])
        self.assertEqual(self.sent("copyMessage"), [])

    async def test_anyone_else_gets_no_answer_at_all(self):
        _, _, copy = await self.user_in_topic()
        await self.agent_says("/say 我是主管", sender=AGENT, reply_to=copy)
        self.assert_silent()


class OwnerReplyTest(ReplyCase):
    CFG = {"owner_ids": OWNERS, "owner_reply_enabled": True}

    async def test_the_owner_replies_to_a_user_through_the_bot(self):
        message_id, _, copy = await self.user_in_topic()
        command = await self.agent_says("/say 我是主管，這件事我來處理", sender=OWNER, reply_to=copy)

        to_user = [p for p in self.sent("sendMessage") if int(p["chat_id"]) == ALICE["id"]]
        self.assertEqual(len(to_user), 1)
        self.assertEqual(to_user[0]["text"], "我是主管，這件事我來處理", "開頭的 /say 要拿掉")
        self.assertEqual(to_user[0]["reply_parameters"]["message_id"], message_id, "客戶那邊顯示成回覆他那一則")
        confirm = [p for p in self.sent("sendMessage") if int(p["chat_id"]) == GROUP]
        self.assertEqual(confirm[0]["text"], texts.owner_reply_sent("小明（@ming，ID 100）"))
        self.assertEqual(confirm[0]["reply_parameters"]["message_id"], command)

        row = self.transcript()[-1]
        self.assertEqual(
            (row["direction"], row["chat_id"], row["sender_id"], row["text"], row["delivered"]),
            (OUT, GROUP, OWNER["id"], "我是主管，這件事我來處理", 1),
        )

    async def test_the_employee_sees_nothing_of_it(self):
        _, _, copy = await self.user_in_topic()
        await self.agent_says("/say 我是主管", sender=OWNER, reply_to=copy)
        for name, params in self.req.calls:
            self.assertNotEqual(int(params.get("chat_id") or 0), EMPLOYEE["id"], f"員工那邊不可以有任何動作：{name}")
        self.assertEqual(self.db.mirror_pending(), 0, "插話本身就在話題裡，不必再送副本")

    async def test_replying_to_the_card_or_an_employee_copy_reaches_that_user(self):
        latest, forwarded, _ = await self.user_in_topic()
        card = next(p for p in self.req.log if p[0] == "sendMessage" and int(p[1]["chat_id"]) == GROUP and p[1]["text"].startswith("🆕"))
        await self.agent_says("/say 您好", sender=OWNER, reply_to=card[1]["_message_id"])
        (sent,) = [p for p in self.sent("sendMessage") if int(p["chat_id"]) == ALICE["id"]]
        self.assertEqual(sent["reply_parameters"]["message_id"], latest, "引用客戶最近的一則")

        await self.employee_says("我們查一下", reply_to=forwarded)
        await self.flush()
        employee_copy = self.only("copyMessage")["_message_id"]
        await self.agent_says("/say 我也在看", sender=OWNER, reply_to=employee_copy)
        self.assertEqual([p["text"] for p in self.sent("sendMessage") if int(p["chat_id"]) == ALICE["id"]], ["我也在看"])

    async def test_each_user_gets_only_what_was_meant_for_them(self):
        _, _, alice_copy = await self.user_in_topic(ALICE, "我是小明")
        _, _, bob_copy = await self.user_in_topic(BOB, "我是小華")
        await self.agent_says("/say 給小華", sender=OWNER, reply_to=bob_copy)
        self.assertEqual(self.said_to(BOB), ["給小華"])
        self.assertEqual(self.said_to(ALICE), [])

    async def test_a_photo_with_say_in_its_caption_is_copied_without_the_command(self):
        message_id, _, copy = await self.user_in_topic()
        command = await self.agent_says(None, sender=OWNER, reply_to=copy, photo=PHOTO, caption="/say 這是收據")
        sent = self.only("copyMessage")
        self.assertEqual(
            (sent["chat_id"], sent["from_chat_id"], sent["message_id"], sent["caption"]), (ALICE["id"], GROUP, command, "這是收據")
        )
        self.assertEqual(sent["reply_parameters"]["message_id"], message_id)

    async def test_without_a_target_or_without_words_nothing_is_sent(self):
        _, _, copy = await self.user_in_topic()
        await self.agent_says("/say 給誰？", sender=OWNER)  # 沒有回覆任何副本
        self.assertEqual(self.said_in_topic(), [texts.OWNER_REPLY_HOW])
        await self.agent_says("/say 給誰？", sender=OWNER, reply_to=987654)  # 回覆的不是機器人送的副本
        self.assertEqual(self.said_in_topic(), [texts.OWNER_REPLY_HOW])
        await self.agent_says("/say", sender=OWNER, reply_to=copy)  # 沒有要說的話
        self.assertEqual(self.said_in_topic(), [texts.OWNER_REPLY_HOW])
        self.assertEqual(self.said_to(ALICE), [])

    async def test_only_the_owner_list_can_interject(self):
        _, _, copy = await self.user_in_topic()
        await self.agent_says("/say 我是管理員", sender=AGENT, reply_to=copy)
        self.assert_silent()
        # 用「匿名管理員」身分發言時認不出是業主
        await self.agent_says("/say 我是誰", sender=ANONYMOUS_ADMIN, reply_to=copy, sender_chat=dict(STAFF_CHAT))
        self.assert_silent()

    async def test_ordinary_discussion_in_the_topic_is_never_sent(self):
        _, _, copy = await self.user_in_topic()
        for text in ("這位客人很急", "say 不是指令", "/sayhi 不是這個指令", f"/say@{OTHER_BOT['username']} 給別隻機器人的"):
            with self.subTest(text):
                await self.agent_says(text, sender=OWNER, reply_to=copy)
                self.assert_silent()
        await self.agent_says(None, sender=OWNER, reply_to=copy, photo=PHOTO, caption="沒有指令的圖片")
        self.assert_silent()

    async def test_the_owner_is_told_when_the_user_cannot_be_reached(self):
        _, _, copy = await self.user_in_topic()
        self.req.errors["sendMessage"] = lambda params: (
            (403, "Forbidden: bot was blocked by the user") if int(params["chat_id"]) == ALICE["id"] else None
        )
        with self.assertLogs("bot", level=logging.ERROR):
            await self.agent_says("/say 還在嗎", sender=OWNER, reply_to=copy)
        self.assertEqual(self.said_in_topic(), [texts.OWNER_REPLY_FORBIDDEN])
        self.assertNotIn("還在嗎", [row["text"] for row in self.transcript()], "沒送到就不記")

    async def test_only_works_in_the_bound_topic(self):
        _, _, copy = await self.user_in_topic()
        await self.agent_says("/say 在別的話題", sender=OWNER, reply_to=copy, topic=TOPIC + 100)
        self.assert_silent()
