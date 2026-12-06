"""客服機器人套用管理機器人轉交的綁定要求（bots/<代號>/bind_request.json）。

業主在管理機器人選好話題後，管理機器人只寫下要求；客服機器人自己套用，規矩和話題裡的 /bind 一樣：
先在那個話題發得出確認訊息才算數。還沒被加進後台群組時要求留著，被加進去就套用。
"""
import json
import logging
import tempfile
from pathlib import Path

import config
import texts
from bot import BindSignal, request_due
from tests.fakes import AGENT, ALICE, BIND_CODE, BOT, EMPLOYEE, OTHER_CHAT, OTHER_TOPIC, OWNER, STAFF_CHAT, TOPIC, my_chat_member
from tests.harness import RelayTestCase

GROUP = STAFF_CHAT["id"]


class RequestCase(RelayTestCase):
    BOUND = False

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        slot = Path(folder.name) / "bots" / "agent-x"
        slot.mkdir(parents=True)
        self.request_path, self.state_path = slot / config.REQUEST_FILE, slot / config.STATE_FILE
        self.staff_file = slot.parent / config.STAFF_FILE
        self.CFG = {
            **self.CFG,
            "request_path": str(self.request_path),
            "staff_file": str(self.staff_file),
            "state_path": str(self.state_path),
        }
        await super().asyncSetUp()

    def ask(self, **request) -> None:
        data = {
            "action": "bind",
            "chat_id": GROUP,
            "thread_id": TOPIC,
            "chat_title": STAFF_CHAT["title"],
            "topic_name": "售後",
            "by": OWNER["id"],
            "nonce": "n1",
            **request,
        }
        self.request_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    async def signal(self) -> None:
        self.req.calls.clear()
        await self.app.process_update(BindSignal())
        self.assertEqual(self.errors, [], "處理過程不應該出錯")

    def note(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))["request"]


class BindRequestTest(RequestCase):
    async def test_a_request_binds_once_the_confirmation_is_posted_in_that_topic(self):
        self.ask()
        await self.signal()
        self.allowed.add((GROUP, TOPIC))

        self.assertEqual(self.names(), ["sendMessage"])
        confirm = self.only("sendMessage")
        self.assertEqual((confirm["chat_id"], confirm["message_thread_id"]), (GROUP, TOPIC))
        self.assertEqual(confirm["text"], texts.bound(BOT["username"]))
        binding = self.db.get_binding()
        self.assertEqual((binding.chat_id, binding.thread_id, binding.topic_name, binding.bound_by), (GROUP, TOPIC, "售後", OWNER["id"]))
        self.assertFalse(self.request_path.exists(), "處理完就刪掉")
        self.assertEqual((self.note()["nonce"], self.note()["status"]), ("n1", "done"))

        self.assertEqual((self.rt.target.chat_id, self.rt.target.thread_id), (GROUP, TOPIC), "之後對話的副本就送到那個話題")

    async def test_not_in_the_group_yet_keeps_the_request_until_it_is_added(self):
        self.req.errors["sendMessage"] = (403, "Forbidden: bot is not a member of the supergroup chat")
        self.ask()
        with self.assertLogs("bot", level=logging.WARNING):
            await self.signal()
        self.assertIsNone(self.db.get_binding())
        self.assertIsNone(self.rt.target)
        self.assertTrue(self.request_path.exists(), "要求留著")
        self.assertEqual((self.note()["status"], self.note()["reason"]), ("waiting", texts.REQUEST_NOT_MEMBER))

        self.req.errors.clear()
        await self.feed(my_chat_member(STAFF_CHAT, "member", by=OWNER))  # 業主按了「加進後台群組」
        self.allowed.add((GROUP, TOPIC))
        self.assertEqual(self.db.get_binding().thread_id, TOPIC)
        self.assertEqual(self.note()["status"], "done")

    async def test_a_closed_topic_fails_and_the_request_is_dropped(self):
        self.req.errors["sendMessage"] = "Bad Request: TOPIC_CLOSED"
        self.ask()
        self.allowed.add((GROUP, TOPIC))  # 業主指定的話題：去那裡試發確認訊息是對的，只是發不出去
        with self.assertLogs("bot", level=logging.ERROR):
            await self.signal()
        self.assertIsNone(self.db.get_binding())
        self.assertFalse(self.request_path.exists())
        self.assertEqual((self.note()["status"], self.note()["reason"]), ("failed", texts.REQUEST_TOPIC_CLOSED))

    async def test_a_request_for_another_group_is_refused_when_a_group_is_locked(self):
        self.staff_file.write_text(json.dumps({"chat_id": GROUP}), encoding="utf-8")
        self.ask(chat_id=OTHER_CHAT["id"], thread_id=3)
        with self.assertLogs("bot", level=logging.ERROR):
            await self.signal()
        self.assert_silent()
        self.assertIsNone(self.db.get_binding())
        self.assertEqual((self.note()["status"], self.note()["reason"]), ("failed", texts.REQUEST_WRONG_GROUP))

    async def test_an_unreadable_request_is_dropped(self):
        self.request_path.write_text("不是 JSON", encoding="utf-8")
        with self.assertLogs("bot", level=logging.ERROR):
            await self.signal()
        self.assert_silent()
        self.assertFalse(self.request_path.exists())
        self.assertEqual(self.note()["status"], "failed")
        for broken in ({"action": "bind", "chat_id": 5, "thread_id": 1}, {"action": "bind", "chat_id": GROUP, "thread_id": 0}, {"action": "move"}):
            with self.subTest(broken):
                self.request_path.write_text(json.dumps(broken), encoding="utf-8")
                with self.assertLogs("bot", level=logging.ERROR):
                    await self.signal()
                self.assertIsNone(self.db.get_binding())

    async def test_a_request_also_voids_an_unused_bind_code(self):
        self.assertTrue(self.rt.bind_pending())
        self.ask()
        await self.signal()
        self.allowed.add((GROUP, TOPIC))
        self.assertTrue(self.db.code_was_used(config.code_hash(BIND_CODE)), "綁定之後，舊的綁定碼不能再把它搬走")

    async def test_a_newer_request_written_while_working_is_kept_for_the_next_round(self):
        self.ask()
        original = self.req.do_request

        async def manager_writes_again(url, method, request_data=None, *args, **kwargs):
            if url.endswith("/sendMessage"):
                self.ask(thread_id=OTHER_TOPIC, nonce="n2")  # 業主剛好又選了另一個話題
            return await original(url, method, request_data, *args, **kwargs)

        self.req.do_request = manager_writes_again
        await self.signal()
        self.req.do_request = original
        self.allowed.add((GROUP, TOPIC))
        self.assertEqual(self.db.get_binding().thread_id, TOPIC)
        self.assertEqual(json.loads(self.request_path.read_text(encoding="utf-8"))["nonce"], "n2", "新的要求不可以被刪掉")

        await self.signal()
        self.allowed.add((GROUP, OTHER_TOPIC))
        self.assertEqual(self.db.get_binding().thread_id, OTHER_TOPIC)
        self.assertFalse(self.request_path.exists())

    async def test_a_request_for_the_topic_it_is_already_in_changes_nothing(self):
        self.ask()
        await self.signal()
        self.allowed.add((GROUP, TOPIC))
        self.ask(nonce="n2")
        await self.signal()
        self.assert_silent()
        self.assertEqual(self.note()["nonce"], "n2")


class MoveAndUnbindRequestTest(RequestCase):
    BOUND = True  # 一開始已經用綁定碼綁在 TOPIC

    async def test_moving_tells_the_old_topic_and_confirms_in_the_new_one(self):
        self.ask(thread_id=OTHER_TOPIC, topic_name="VIP")
        await self.signal()
        self.allowed.add((GROUP, OTHER_TOPIC))

        posted = [(p["message_thread_id"], p["text"]) for p in self.sent("sendMessage")]
        self.assertEqual(posted, [(OTHER_TOPIC, texts.bound(BOT["username"])), (TOPIC, texts.moved_away(BOT["username"]))])
        self.assertEqual(self.db.get_binding().thread_id, OTHER_TOPIC)
        self.assertEqual(self.rt.target.thread_id, OTHER_TOPIC)

    async def test_a_failed_move_leaves_it_where_it_was(self):
        self.req.errors["sendMessage"] = "Bad Request: message thread not found"
        self.ask(thread_id=OTHER_TOPIC)
        self.allowed.add((GROUP, OTHER_TOPIC))  # 業主指定的話題：試發是對的，只是發不出去
        with self.assertLogs("bot", level=logging.ERROR):
            await self.signal()
        self.assertEqual(self.db.get_binding().thread_id, TOPIC)
        self.assertEqual(self.rt.target.thread_id, TOPIC)
        self.assertEqual(self.note()["reason"], texts.REQUEST_TOPIC_MISSING)

    async def test_an_unbind_request_says_so_in_the_topic_and_unbinds(self):
        self.ask(action="unbind")
        with self.assertLogs("bot", level=logging.WARNING):
            await self.signal()
        self.assertEqual([p["text"] for p in self.sent("sendMessage")], [texts.unbound_by_manager(BOT["username"])])
        self.assertIsNone(self.db.get_binding())
        self.assertIsNone(self.rt.target)
        await self.user_says(ALICE)
        self.assertEqual(self.only("forwardMessage")["chat_id"], EMPLOYEE["id"], "解除綁定不影響客戶與員工之間的中轉")


class StaffLockFileTest(RequestCase):
    async def test_the_lock_written_by_the_manager_keeps_it_out_of_other_groups(self):
        self.staff_file.write_text(json.dumps({"chat_id": GROUP, "title": "後台"}), encoding="utf-8")
        with self.assertLogs("bot", level=logging.WARNING):
            await self.feed(my_chat_member(OTHER_CHAT, "member", by=AGENT))
        self.assertEqual(self.names(), ["leaveChat"])
        await self.feed(my_chat_member(STAFF_CHAT, "member", by=AGENT))
        self.assert_silent()

    async def test_shared_settings_win_over_the_lock_file(self):
        self.staff_file.write_text(json.dumps({"chat_id": OTHER_CHAT["id"]}), encoding="utf-8")
        self.app = await self.start(self.db, staff_chat_id=GROUP)
        self.assertEqual(self.rt.staff_chat(), GROUP)


class RequestWatchTest(RequestCase):
    async def test_a_new_or_rewritten_request_is_noticed_once(self):
        self.assertFalse(request_due(self.rt))
        self.ask()
        self.assertTrue(request_due(self.rt))
        self.assertFalse(request_due(self.rt), "同一份要求不重複排進佇列")
        self.ask(nonce="n2")
        import os

        os.utime(self.request_path, ns=(1, 1))  # 確保記號一定不同（主機的檔案時間不夠精細）
        self.assertTrue(request_due(self.rt))

    async def test_a_waiting_request_is_retried_after_a_while(self):
        self.req.errors["sendMessage"] = (403, "Forbidden: bot is not a member of the supergroup chat")
        self.ask()
        self.allowed.add((GROUP, TOPIC))  # 業主指定的話題
        request_due(self.rt)
        with self.assertLogs("bot", level=logging.WARNING):
            await self.signal()
        self.assertFalse(request_due(self.rt))
        self.now += 61
        self.assertTrue(request_due(self.rt))
        self.assertFalse(request_due(self.rt), "排進去之後，下一次重試又要再等一陣子")
