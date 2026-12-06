"""綁定與限定測試：機器人在後台只能在綁定的話題說話。監督版裡綁定的話題是「對話的副本送到哪裡」，只看不回。

涵蓋：用一次性的綁定碼綁定、碼不對或貼錯地方一律不回應、綁定後不理會其他話題、誤入其他群組直接退出、
改綁要有新的綁定碼；綁定怎麼變，客戶與員工之間的中轉都照常進行。
"""
import logging
import tempfile
from pathlib import Path

import texts
from db import DB
from tests.fakes import (
    AGENT,
    ALICE,
    ANONYMOUS_ADMIN,
    BIND_CODE,
    BOT,
    EMPLOYEE,
    NEW_BIND_CODE,
    OTHER_BOT,
    OTHER_CHAT,
    OTHER_TOPIC,
    OWNER,
    PLAIN_GROUP,
    STAFF_CHAT,
    TOPIC,
    TOPIC_NAME,
    group_message,
    my_chat_member,
)
from tests.harness import RelayTestCase

GROUP = STAFF_CHAT["id"]
BIND = f"/bind@{BOT['username']} {BIND_CODE}"


class BindingTest(RelayTestCase):
    BOUND = False
    ASSIGNED = False  # 這裡只看群組裡的事；配發給員工時機器人會私訊員工，不要混進「完全沒有動作」的檢查

    async def test_pasting_the_code_in_a_topic_binds_and_confirms_there(self):
        await self.bind()

        binding = self.db.get_binding()
        self.assertEqual((binding.chat_title, binding.topic_name, binding.bound_by), ("雙向管理客服系統", TOPIC_NAME, AGENT["id"]))
        self.assertEqual(self.names(), ["sendMessage"], "綁定不需要查群組或自己的身分")
        confirm = self.only("sendMessage")
        self.assertEqual((confirm["chat_id"], confirm["message_thread_id"]), (GROUP, TOPIC))
        self.assertEqual(confirm["text"], texts.bound(BOT["username"]))
        self.assertNotIn(BIND_CODE, confirm["text"])

    async def test_nothing_is_bound_when_the_bot_cannot_post_in_that_topic(self):
        # 例如話題已關閉：確認訊息發不出去，就當作沒發生過，綁定碼還能再用
        self.req.errors["sendMessage"] = "Bad Request: TOPIC_CLOSED"
        with self.assertLogs("bot", level=logging.ERROR):
            await self.feed(group_message(AGENT, BIND))
        self.assertIsNone(self.db.get_binding())
        self.assertIsNone(self.rt.target)

        self.req.errors.clear()
        await self.bind()

    async def test_code_ignores_case_hyphens_and_spaces(self):
        await self.bind(code="abcd efgh-jkmn")

    async def test_wrong_code_gets_no_response(self):
        with self.assertLogs("bot", level=logging.WARNING):
            await self.feed(group_message(AGENT, f"/bind@{BOT['username']} AAAA-BBBB-CCCC"))
        self.assert_silent()
        self.assertIsNone(self.db.get_binding())

    async def test_bind_without_naming_this_bot_is_ignored(self):
        # 同一個群組裡有好幾隻機器人，沒指名的指令每一隻都會收到，所以一律不認
        await self.feed(group_message(AGENT, f"/bind {BIND_CODE}"))
        self.assert_silent()
        await self.feed(group_message(AGENT, f"/bind@{OTHER_BOT['username']} {BIND_CODE}"))
        self.assert_silent()
        self.assertIsNone(self.db.get_binding())

    async def test_code_pasted_outside_a_topic_is_ignored_and_stays_valid(self):
        with self.assertLogs("bot", level=logging.WARNING) as logs:
            await self.feed(group_message(AGENT, BIND, topic=None))  # 貼在「一般」
            await self.feed(group_message(AGENT, BIND, chat=PLAIN_GROUP, topic=None))  # 沒有話題的群組
        self.assert_silent()
        self.assertIsNone(self.db.get_binding())
        self.assertNotIn("ABCD", "\n".join(logs.output), "綁定碼不可以寫進紀錄")

        await self.bind()  # 改貼到話題裡就成功

    async def test_code_can_only_be_used_once(self):
        await self.bind()
        await self.feed(group_message(AGENT, BIND, topic=OTHER_TOPIC))
        self.assert_silent()
        self.assertEqual(self.db.get_binding().thread_id, TOPIC)

    async def test_unbound_bot_says_nothing_in_any_group(self):
        await self.feed(group_message(AGENT, "有人在嗎"))
        await self.feed(group_message(AGENT, "/help"))
        await self.feed(group_message(AGENT, "哈囉", chat=OTHER_CHAT))
        await self.feed(my_chat_member(OTHER_CHAT, "member"))
        self.assertEqual(self.all_actions(), [], "綁定之前在任何群組都不發言，也還不能判斷該不該退出")

    async def test_binding_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "data" / "relay.db")
            self.db.close()  # 這個測試改用檔案資料庫，才能模擬重啟
            first = self.db = DB(path)
            await self.bind(app=await self.start(first))
            first.close()

            second = DB(path)
            self.addCleanup(second.close)
            self.db = second
            self.app = await self.start(second)
            self.assertEqual((self.rt.target.chat_id, self.rt.target.thread_id), (GROUP, TOPIC))


class ConfinementTest(RelayTestCase):
    """綁定之後：只在綁定的話題說話。"""

    async def test_other_topics_and_general_are_ignored(self):
        forwarded = await self.user_arrives(ALICE)

        await self.agent_says("回覆", reply_to=forwarded, topic=OTHER_TOPIC)
        self.assert_silent()
        await self.agent_says("/help", topic=OTHER_TOPIC)
        self.assert_silent()
        await self.agent_says("回覆", reply_to=forwarded, topic=None)
        self.assert_silent()

    async def test_the_bound_topic_answers_no_commands_but_unbind(self):
        # 綁定的話題只看不回：連指令也不回應（只有業主的 /unbind 例外，見 OwnerUnbindTest）
        for text in ("/help", f"/help@{BOT['username']}", "/block", "/blocklist", f"/help@{OTHER_BOT['username']}"):
            with self.subTest(text):
                await self.agent_says(text)
                self.assert_silent()

    async def test_any_message_from_another_group_makes_the_bot_leave_without_a_word(self):
        with self.assertLogs("bot", level=logging.WARNING):
            await self.agent_says("嗨", chat=OTHER_CHAT)
        self.assertEqual(self.names(), ["leaveChat"])
        self.assertEqual(self.only("leaveChat")["chat_id"], OTHER_CHAT["id"])

    async def test_being_added_to_another_group_makes_the_bot_leave(self):
        with self.assertLogs("bot", level=logging.WARNING):
            await self.feed(my_chat_member(OTHER_CHAT, "administrator"))
        self.assertEqual(self.names(), ["leaveChat"])

    async def test_used_code_pasted_again_in_the_bound_topic_is_ignored(self):
        await self.feed(group_message(AGENT, BIND))
        self.assert_silent()

    async def test_losing_admin_rights_is_not_an_error(self):
        # 不是管理員一樣收得到回覆它的訊息，所以不必大驚小怪
        await self.feed(my_chat_member(STAFF_CHAT, "member", old_status="administrator"))
        self.assert_silent()

    async def test_being_removed_from_the_staff_group_is_logged(self):
        with self.assertLogs("bot", level=logging.ERROR) as logs:
            await self.feed(my_chat_member(STAFF_CHAT, "left", old_status="administrator"))
        self.assert_silent()
        self.assertIn("已不在綁定的後台群組", logs.output[0])

    async def test_user_blocking_the_bot_is_not_treated_as_a_group_event(self):
        await self.feed(my_chat_member({"id": ALICE["id"], "type": "private"}, "kicked", old_status="member", by=ALICE))
        self.assert_silent()


class RebindTest(RelayTestCase):
    """改綁：只有操作者重發的新綁定碼才能把機器人移到別的話題。"""

    async def test_new_code_moves_the_bot_and_old_place_is_abandoned(self):
        await self.user_arrives(ALICE)
        # 操作者重發綁定碼並重新部署（＝用新的設定重啟）
        self.app = await self.start(self.db, bind_code="PQRSTUVWXYZ2")
        self.assertEqual(self.rt.target.thread_id, TOPIC, "新碼還沒貼之前，仍留在原本的話題")

        await self.agent_says("嗨", chat=OTHER_CHAT, topic=3)
        self.assert_silent()  # 正在等改綁，先不退出：這個群組可能就是要改綁的地方

        await self.bind(chat=OTHER_CHAT, topic=3, code=NEW_BIND_CODE)
        self.assertEqual(self.only("sendMessage")["chat_id"], OTHER_CHAT["id"])

        # 客戶的訊息照樣轉給員工；小卡貼在員工那邊，和綁定在哪裡無關，不必重貼
        await self.user_says(ALICE, "還在嗎")
        self.assertEqual(self.names(), ["forwardMessage"])
        self.assertEqual(self.only("forwardMessage")["chat_id"], EMPLOYEE["id"])

        # 原本的群組變成「不是綁定對象」：收到訊息就退出
        with self.assertLogs("bot", level=logging.WARNING):
            await self.agent_says("還有人嗎")
        self.assertEqual(self.names(), ["leaveChat"])
        self.assertEqual(self.only("leaveChat")["chat_id"], GROUP)

    async def test_old_code_cannot_rebind(self):
        self.app = await self.start(self.db, bind_code="PQRSTUVWXYZ2")
        await self.feed(group_message(AGENT, BIND, topic=OTHER_TOPIC))
        self.assert_silent()
        self.assertEqual(self.db.get_binding().thread_id, TOPIC)


class PinnedStaffGroupTest(RelayTestCase):
    """共用設定鎖定了後台群組（STAFF_CHAT_ID）：就算拿到綁定碼，也只能綁在那個群組。"""

    CFG = {"staff_chat_id": STAFF_CHAT["id"]}
    BOUND = False

    async def test_code_is_refused_in_any_other_group_and_the_bot_leaves(self):
        with self.assertLogs("bot", level=logging.WARNING):
            await self.feed(group_message(AGENT, BIND, chat=OTHER_CHAT, topic=3))
        self.assertEqual(self.names(), ["leaveChat"])
        self.assertIsNone(self.db.get_binding())

    async def test_unbound_bot_already_leaves_other_groups(self):
        with self.assertLogs("bot", level=logging.WARNING):
            await self.feed(my_chat_member(OTHER_CHAT, "member"))
        self.assertEqual(self.names(), ["leaveChat"])
        await self.feed(my_chat_member(STAFF_CHAT, "member"))
        self.assert_silent()  # 指定的後台群組：留下來等綁定指令

    async def test_binding_works_in_the_pinned_group(self):
        await self.bind()


OWNER_BIND = f"/bind@{BOT['username']}"
OWNERS = {"owner_ids": frozenset({OWNER["id"]})}


class OwnerBindingTest(RelayTestCase):
    """業主在話題裡輸入 /bind@機器人帳號 就能綁定，不需要綁定碼。"""

    CFG = OWNERS
    BOUND = False
    ASSIGNED = False

    async def owner_binds(self, topic: int = TOPIC, chat: dict = STAFF_CHAT) -> None:
        await self.feed(group_message(OWNER, OWNER_BIND, chat=chat, topic=topic))
        binding = self.db.get_binding()
        if binding is not None:
            self.allowed.add((binding.chat_id, binding.thread_id))

    async def test_an_owner_binds_without_any_code(self):
        await self.owner_binds()
        binding = self.db.get_binding()
        self.assertEqual((binding.chat_id, binding.thread_id, binding.bound_by), (GROUP, TOPIC, OWNER["id"]))
        self.assertEqual(self.only("sendMessage")["text"], texts.bound(BOT["username"]))

    async def test_nobody_else_can_bind_without_a_code(self):
        with self.assertLogs("bot", level=logging.WARNING):
            await self.feed(group_message(AGENT, OWNER_BIND))
            # 業主用「匿名管理員」身分發言時，機器人認不出是他
            await self.feed(group_message(ANONYMOUS_ADMIN, OWNER_BIND, sender_chat=dict(STAFF_CHAT)))
        self.assertEqual(self.all_actions(), [])
        self.assertIsNone(self.db.get_binding())

    async def test_binding_by_an_owner_also_voids_the_unused_code(self):
        await self.owner_binds()
        self.assertFalse(self.rt.bind_pending(), "綁定之後，沒用過的綁定碼不能留著讓人把機器人搬走")
        with self.assertLogs("bot", level=logging.WARNING):
            await self.feed(group_message(AGENT, BIND, topic=OTHER_TOPIC))
        self.assertEqual(self.db.get_binding().thread_id, TOPIC)
        with self.assertLogs("bot", level=logging.WARNING):
            await self.agent_says("嗨", chat=OTHER_CHAT)
        self.assertEqual(self.names(), ["leaveChat"], "綁定後誤入其他群組要退出")

    async def test_an_owner_cannot_move_a_bound_bot_just_by_binding_somewhere_else(self):
        # 在別的話題打錯指令（例如選錯機器人）不應該把機器人搬走
        await self.owner_binds()
        with self.assertLogs("bot", level=logging.WARNING):
            await self.feed(group_message(OWNER, OWNER_BIND, topic=OTHER_TOPIC))
        self.assertEqual(self.db.get_binding().thread_id, TOPIC)
        hint = self.only("sendMessage")
        self.assertEqual(hint["message_thread_id"], TOPIC, "提示只能貼在目前綁定的話題")
        self.assertEqual(hint["text"], texts.bind_elsewhere_refused(BOT["username"]))

    async def test_binding_again_in_the_same_topic_just_says_so(self):
        await self.owner_binds()
        await self.feed(group_message(OWNER, OWNER_BIND))
        self.assertEqual(self.said_in_topic(), [texts.ALREADY_BOUND_HERE])


class OwnerPinnedGroupTest(RelayTestCase):
    CFG = {**OWNERS, "staff_chat_id": STAFF_CHAT["id"]}
    BOUND = False

    async def test_the_pinned_group_applies_to_owners_too(self):
        with self.assertLogs("bot", level=logging.WARNING):
            await self.feed(group_message(OWNER, OWNER_BIND, chat=OTHER_CHAT, topic=3))
        self.assertEqual(self.names(), ["leaveChat"])
        self.assertIsNone(self.db.get_binding())


class OwnerUnbindTest(RelayTestCase):
    """業主在綁定的話題裡輸入 /unbind 解除綁定；要換話題就先解除再綁定。"""

    CFG = OWNERS

    async def test_an_owner_unbinds_and_the_relay_goes_on(self):
        with self.assertLogs("bot", level=logging.WARNING):
            command = await self.agent_says(f"/unbind@{BOT['username']}", sender=OWNER)
        notice = self.only("sendMessage")
        self.assertEqual(notice["text"], texts.unbound(BOT["username"]))
        self.assertEqual(notice["reply_parameters"]["message_id"], command)
        self.assertIsNone(self.db.get_binding())
        self.assertIsNone(self.rt.target)

        await self.user_says(ALICE, "有人嗎")
        self.assertEqual(self.only("forwardMessage")["chat_id"], EMPLOYEE["id"], "解除綁定不影響客戶與員工之間的中轉")
        await self.agent_says("還在嗎")  # 已經不是綁定的話題了
        self.assert_silent()

    async def test_only_an_owner_can_unbind(self):
        await self.agent_says("/unbind")
        self.assertEqual(self.said_in_topic(), [texts.UNBIND_OWNER_ONLY])
        self.assertIsNotNone(self.db.get_binding())
        await self.agent_says(f"/unbind@{OTHER_BOT['username']}", sender=OWNER)  # 指名給別隻
        self.assert_silent()
        self.assertIsNotNone(self.db.get_binding())

    async def test_after_unbinding_the_old_code_is_dead_but_the_owner_can_bind_elsewhere(self):
        with self.assertLogs("bot", level=logging.WARNING):
            await self.agent_says("/unbind", sender=OWNER)
            await self.feed(group_message(AGENT, BIND, topic=OTHER_TOPIC))  # 當初那組綁定碼
        self.assert_silent()
        self.assertIsNone(self.db.get_binding(), "用過的綁定碼解除綁定後也不能再用")

        await self.feed(group_message(OWNER, OWNER_BIND, topic=OTHER_TOPIC))
        self.assertEqual(self.db.get_binding().thread_id, OTHER_TOPIC)
        self.allowed.add((GROUP, OTHER_TOPIC))
        self.assertEqual(self.said_in_topic(), [texts.bound(BOT["username"])])


class StateFileTest(RelayTestCase):
    """機器人把自己的近況寫成一個小檔案，行程管理與管理機器人靠它知道「真的上線了」與綁定在哪裡。"""

    CFG = OWNERS
    BOUND = False

    async def test_state_follows_startup_binding_and_unbinding(self):
        import json
        import os

        import bot

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            self.app = await self.start(self.db, state_path=str(path))
            self.assertFalse(path.exists(), "還沒連上 Telegram 之前不能宣稱上線")

            with self.assertLogs("bot", level=logging.WARNING):
                await bot._post_init(self.app)
            await bot._post_stop(self.app)
            state = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual((state["pid"], state["username"], state["binding"]), (os.getpid(), BOT["username"], None))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

            await self.feed(group_message(OWNER, OWNER_BIND))
            self.allowed.add((GROUP, TOPIC))
            binding = json.loads(path.read_text(encoding="utf-8"))["binding"]
            self.assertEqual((binding["chat_id"], binding["thread_id"], binding["topic_name"]), (GROUP, TOPIC, TOPIC_NAME))

            with self.assertLogs("bot", level=logging.WARNING):
                await self.agent_says("/unbind", sender=OWNER)
            self.assertIsNone(json.loads(path.read_text(encoding="utf-8"))["binding"])
            self.assertNotIn("TTTT", path.read_text(encoding="utf-8"), "近況檔裡不可以有金鑰")

    async def test_state_carries_the_marker_the_supervisor_handed_over_at_this_start(self):
        # 行程管理靠這個記號分辨「這一次啟動寫的」與「上一次留下來的」；程式編號在全新的容器裡會重複，不能用
        import json
        import os
        from unittest import mock

        import bot
        import config

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            self.app = await self.start(self.db, state_path=str(path))
            with mock.patch.dict(os.environ, {config.LAUNCH_ENV: "這一次的記號"}):
                with self.assertLogs("bot", level=logging.WARNING):
                    await bot._post_init(self.app)
                await bot._post_stop(self.app)
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["launch"], "這一次的記號")
                await self.feed(group_message(OWNER, OWNER_BIND))  # 之後每次重寫近況檔，記號都要還在
                self.allowed.add((GROUP, TOPIC))
                state = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual((state["launch"], state["binding"]["thread_id"]), ("這一次的記號", TOPIC))

            with mock.patch.dict(os.environ):
                os.environ.pop(config.LAUNCH_ENV, None)  # 不是由行程管理啟動的（例如開發時手動執行）：沒有記號
                bot.write_state(self.app.bot_data["rt"], self.app.bot)
                self.assertIsNone(json.loads(path.read_text(encoding="utf-8"))["launch"])
