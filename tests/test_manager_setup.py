"""管理機器人的開通與自助功能測試：認領連結、開通步驟、後台群組、建立話題、從管理機器人綁定。

業主要能「只跟管理機器人說話」就完成開通：成為業主、開代管模式、把它加進後台群組、建立話題、替客服機器人綁定。
Telegram、行程管理、客服機器人都換成假的；客服機器人怎麼套用綁定要求，另外在 test_binding.py 測。
"""
import json
import logging
import stat

import botctl
import config
import manager
import texts
from tests.fakes import AGENT, ALICE, BOT, OTHER_CHAT, OWNER, OWNER2, STAFF_CHAT, managed_bot_update, my_chat_member, service_message
from tests.test_manager import ME_B, OWNERS, SLOT_B, TOKEN_B, ManagerTestCase

CAROL = {"id": 303, "first_name": "新業主", "username": "carol"}  # 還不是業主，要用認領連結加入
DAVE = {"id": 404, "first_name": "路人"}
CLAIM_CODE = "ABCD-EFGH-JKMN"
GROUP = STAFF_CHAT["id"]
TOPIC_RIGHTS = {"can_manage_topics": True}


class ClaimTest(ManagerTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        botctl.write_secret(self.manager_dir / config.CLAIM_CODE_FILE, CLAIM_CODE)

    async def test_the_claim_link_makes_the_first_person_an_owner(self):
        await self.says(CAROL, "/start ABCDEFGHJKMN")

        self.assertIn(CAROL["id"], self.hub.owners())
        welcome = [p for name, p in self.req.calls if name == "sendMessage" and p["chat_id"] == CAROL["id"]]
        self.assertTrue(welcome[-1]["text"].startswith(texts.CLAIMED), "接著帶他走開通步驟")
        self.assertIn(texts.BTN_JOIN_STAFF, [b["text"] for row in welcome[-1]["reply_markup"]["inline_keyboard"] for b in row])
        told = sorted(p["chat_id"] for name, p in self.req.calls if name == "sendMessage" and p["text"] == texts.new_owner_joined("新業主（@carol）"))
        self.assertEqual(told, sorted(OWNERS), "原本的業主都要知道多了一位業主")
        self.assertEqual(self.audit_actions(), ["claim_owner"])
        self.assertFalse((self.manager_dir / config.CLAIM_CODE_FILE).exists(), "用過的碼要刪掉")

        await self.says(CAROL, "/bots")
        self.assertEqual(self.screen()["text"], texts.NO_BOTS, "之後就和其他業主一樣")

    async def test_the_code_ignores_case_and_hyphens(self):
        await self.says(CAROL, "/start abcd-efgh-jkmn")
        self.assertIn(CAROL["id"], self.hub.owners())

    async def test_a_used_code_does_not_work_again_even_if_the_file_comes_back(self):
        await self.says(CAROL, "/start ABCDEFGHJKMN")
        # 下次部署時，本機那一份還會被送上來
        botctl.write_secret(self.manager_dir / config.CLAIM_CODE_FILE, CLAIM_CODE)
        self.req.log.clear()
        with self.assertLogs("manager", level=logging.WARNING):
            await self.says(DAVE, "/start ABCDEFGHJKMN")
        self.assertNotIn(DAVE["id"], self.hub.owners())
        self.assertEqual(self.req.log, [], "用過的碼和陌生人一樣，不回應")

    async def test_a_wrong_code_or_no_code_gets_no_response(self):
        self.req.log.clear()
        await self.says(DAVE, "/start AAAABBBBCCCC")
        await self.says(DAVE, "/start")
        await self.says(DAVE, "ABCDEFGHJKMN")  # 只貼碼不算，要經由連結按「開始」
        self.assertEqual(self.req.log, [])
        self.assertEqual(self.hub.owners(), OWNERS)

    async def test_without_a_claim_code_nobody_can_claim(self):
        (self.manager_dir / config.CLAIM_CODE_FILE).unlink()
        await self.says(CAROL, "/start ABCDEFGHJKMN")
        self.assertNotIn(CAROL["id"], self.hub.owners())

    async def test_claimed_owners_are_remembered_after_a_restart(self):
        await self.says(CAROL, "/start ABCDEFGHJKMN")
        again = manager.build_application(self.hub.cfg, self.audit, request=self.req, rate_limit=False, store=self.store)
        self.assertIn(CAROL["id"], again.bot_data["hub"].owners())

    async def test_a_claimed_owner_can_create_bots_with_one_click(self):
        await self.says(CAROL, "/start ABCDEFGHJKMN")
        self.req.managed_tokens[ME_B["id"]] = TOKEN_B
        await self.feed(managed_bot_update(CAROL, ME_B))
        self.assertEqual(botctl.slot_names(), [SLOT_B])


class SetupStepsTest(ManagerTestCase):
    async def test_the_steps_show_what_is_missing_and_how_to_fix_it(self):
        await self.says(OWNER, "/setup")
        self.assertEqual(self.screen()["text"], texts.setup_steps(False, BOT["username"], None))
        self.assertIn("Bot Management Mode", self.screen()["text"])
        self.assertEqual(self.button(texts.BTN_BOTFATHER)["url"], "https://t.me/BotFather?startapp")
        self.assertEqual(self.button(texts.BTN_JOIN_STAFF)["url"], f"https://t.me/{BOT['username']}?startgroup&admin=manage_topics")
        self.assertIn(texts.BTN_RECHECK, self.labels())

    async def test_turning_the_mode_on_is_seen_without_a_restart(self):
        await self.says(OWNER, "/setup")
        self.req.me["can_manage_bots"] = True  # 業主照著說明在 @BotFather 打開了
        await self.press_button(texts.BTN_RECHECK)
        self.assertNotIn(texts.BTN_BOTFATHER, self.labels())
        self.assertIn("✅ 1.", self.screen()["text"])

        await self.press_button(texts.BTN_MENU)
        self.assertEqual(self.labels()[0], texts.setup_button(2), "主選單也跟著少一步")

    async def test_the_add_screen_points_to_the_steps_while_the_mode_is_off(self):
        await self.says(OWNER, "/add")
        await self.press_button(texts.BTN_SETUP)
        self.assertTrue(self.screen()["text"].startswith("🚀 開通步驟"))


class StaffGroupCase(ManagerTestCase):
    """業主把管理機器人加進後台群組的各種情況。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.req.me["can_manage_bots"] = True
        self.req.chats[GROUP] = dict(STAFF_CHAT)
        self.req.admin_rights = dict(TOPIC_RIGHTS)

    async def join(self, chat: dict = STAFF_CHAT, status: str = "administrator", by: dict = OWNER, old_status: str = "left") -> None:
        await self.feed(my_chat_member(chat, status, old_status=old_status, by=by))

    def lock(self) -> int | None:
        return config.read_staff_lock(self.bots / config.STAFF_FILE)

    def told(self, user: dict = OWNER) -> list[str]:
        return [p["text"] for name, p in self.req.calls if name == "sendMessage" and p["chat_id"] == user["id"]]


class ConfiguredStaffTest(StaffGroupCase):
    """共用設定指定了後台群組：管理機器人一啟動就直接採用，不必等業主把它加進群組（它可能早就在裡面了）。

    2026-10-19 的情況：管理機器人在還沒有業主的時候就被加進新的後台群組，之後 Telegram 不會再通知一次；
    使用者也表示不可能請業主去動群組設定。群組由開發者寫在共用設定裡，所以直接採用。
    """

    def configure(self, chat_id: int = GROUP) -> None:
        self.hub.cfg = config.ManagerConfig(**{**self.hub.cfg.__dict__, "staff_chat_id": chat_id})

    async def test_the_configured_group_is_adopted_at_startup_without_anyone_adding_it(self):
        self.configure()
        await manager.adopt_configured_staff(self.app.bot, self.hub)

        self.assertTrue(self.hub.staff_ready())
        self.assertEqual(self.hub.staff_chat_id(), GROUP)
        self.assertEqual(self.lock(), GROUP, "客服機器人看得到鎖定的後台群組")
        self.assertIsNone(self.hub.staff["added_by"], "不是誰加進來的，是共用設定指定的")
        self.assertEqual(self.audit_actions(), ["staff_group_set"])
        self.assertIn(texts.staff_ready_notice(STAFF_CHAT["title"]), self.told(), "業主會收到「設定好了」")
        self.assertNotIn("sendMessage", [name for name, p in self.req.calls if int(p.get("chat_id") or 0) < 0], "在群組裡不發言")

        self.req.calls.clear()
        await manager.adopt_configured_staff(self.app.bot, self.hub)  # 重新啟動：已經設定好了，不再查、不再通知
        self.assertEqual(self.req.calls, [])

    async def test_a_configured_group_that_is_not_ready_yet_is_checked_again_at_the_next_start(self):
        self.configure()
        self.req.admin_rights = {}  # 是管理員，但還沒給「管理話題」權限
        await manager.adopt_configured_staff(self.app.bot, self.hub)
        self.assertFalse(self.hub.staff_ready())
        self.assertIn("no_manage_topics", self.hub.staff["problems"])
        self.assertNotIn(texts.staff_ready_notice(STAFF_CHAT["title"]), self.told())

        self.req.admin_rights = dict(TOPIC_RIGHTS)  # 補好權限之後重新啟動
        await manager.adopt_configured_staff(self.app.bot, self.hub)
        self.assertTrue(self.hub.staff_ready())

    async def test_without_a_configured_group_nothing_changes(self):
        await manager.adopt_configured_staff(self.app.bot, self.hub)
        self.assertIsNone(self.hub.staff)
        self.assertEqual(self.req.calls, [], "沒有指定的話，照舊等業主把它加進群組")

    async def test_the_configured_group_wins_over_one_remembered_from_before(self):
        await self.join()  # 先前業主把它加進了 GROUP
        self.assertEqual(self.hub.staff_chat_id(), GROUP)
        self.req.chats[OTHER_CHAT["id"]] = dict(OTHER_CHAT)
        self.configure(OTHER_CHAT["id"])  # 之後開發者在共用設定指定了另一個群組
        with self.assertLogs("manager", level=logging.WARNING):
            await manager.adopt_configured_staff(self.app.bot, self.hub)
        self.assertEqual(self.hub.staff_chat_id(), OTHER_CHAT["id"])
        self.assertTrue(self.hub.staff_ready())
        self.assertEqual(self.lock(), OTHER_CHAT["id"])

    async def test_the_group_is_adopted_on_a_real_start_too(self):
        self.configure()
        await manager._post_init(self.app)
        self.addAsyncCleanup(manager._post_stop, self.app)  # 啟動時另外開的背景工作要收掉
        self.assertTrue(self.hub.staff_ready())


class StaffGroupTest(StaffGroupCase):
    async def test_an_owner_adding_it_with_topic_rights_finishes_the_setup(self):
        await self.join()

        self.assertTrue(self.hub.staff_ready())
        self.assertEqual(self.lock(), GROUP, "客服機器人看得到鎖定的後台群組")
        self.assertEqual(stat.S_IMODE((self.bots / config.STAFF_FILE).stat().st_mode), 0o600)
        self.assertIn(texts.SETUP_DONE, self.told()[-1])
        self.assertEqual(self.audit_actions(), ["staff_group_set"])
        self.assertNotIn("sendMessage", [name for name, p in self.req.calls if int(p.get("chat_id") or 0) < 0], "在群組裡不發言")

        await self.says(OWNER, "/menu")
        self.assertIn(texts.BTN_TOPICS, self.labels())
        self.assertNotIn(texts.setup_button(1), self.labels())

    async def test_a_group_without_topics_is_explained_and_can_be_checked_again(self):
        self.req.chats[GROUP] = dict(STAFF_CHAT, is_forum=False)
        await self.join()
        self.assertFalse(self.hub.staff_ready())
        self.assertIn(texts.STAFF_PROBLEMS["no_topics"].format(title=STAFF_CHAT["title"]), self.told()[-1])
        self.assertIsNone(self.lock())

        self.req.chats[GROUP] = dict(STAFF_CHAT)  # 業主到群組設定開啟了話題
        await self.says(OWNER, "/setup")
        await self.press_button(texts.BTN_RECHECK)
        self.assertTrue(self.hub.staff_ready())
        self.assertIn(texts.SETUP_DONE, self.screen()["text"])

    async def test_missing_rights_are_explained(self):
        self.req.admin_rights = {}
        await self.join()
        self.assertEqual(self.hub.staff["problems"], ["no_manage_topics"])
        self.req.bot_is_admin = False
        await self.says(OWNER, "/setup")
        await self.press_button(texts.BTN_RECHECK)
        self.assertEqual(self.hub.staff["problems"], ["not_admin"])

    async def test_being_promoted_later_completes_the_setup_and_owners_are_told(self):
        self.req.bot_is_admin = False
        await self.join(status="member")
        self.assertFalse(self.hub.staff_ready())

        self.req.bot_is_admin = True
        await self.join(status="administrator", old_status="member", by=AGENT)  # 誰調整的都可以：這是同一個後台群組
        self.assertTrue(self.hub.staff_ready())
        for owner in (OWNER, OWNER2):
            self.assertIn(texts.staff_ready_notice(STAFF_CHAT["title"]), self.told(owner))

    async def test_a_group_added_by_someone_else_is_left_at_once(self):
        await self.join(by=ALICE)
        self.assertEqual(self.names(), ["leaveChat"])
        self.assertIsNone(self.hub.staff)

    async def test_once_ready_another_group_is_refused(self):
        await self.join()
        self.req.chats[OTHER_CHAT["id"]] = dict(OTHER_CHAT)
        await self.join(chat=OTHER_CHAT)
        self.assertEqual(self.names()[0], "leaveChat")
        self.assertEqual(int(self.req.calls[0][1]["chat_id"]), OTHER_CHAT["id"])
        self.assertEqual(self.told(), [texts.staff_already(STAFF_CHAT["title"])])
        self.assertEqual(self.hub.staff_chat_id(), GROUP)

    async def test_before_it_is_ready_a_newer_group_replaces_the_unfinished_one(self):
        self.req.chats[GROUP] = dict(STAFF_CHAT, is_forum=False)
        await self.join()
        self.req.chats[OTHER_CHAT["id"]] = dict(OTHER_CHAT)
        await self.join(chat=OTHER_CHAT)
        self.assertEqual(self.hub.staff_chat_id(), OTHER_CHAT["id"])
        self.assertTrue(self.hub.staff_ready())
        self.assertIn(("leaveChat", GROUP), [(name, int(p["chat_id"])) for name, p in self.req.calls if name == "leaveChat"])

    async def test_the_group_given_in_shared_settings_is_the_only_one_accepted(self):
        self.hub.cfg = config.ManagerConfig(**{**self.hub.cfg.__dict__, "staff_chat_id": OTHER_CHAT["id"]})
        await self.join()
        self.assertEqual(self.names(), ["leaveChat"])
        self.assertIsNone(self.hub.staff)

    async def test_being_removed_tells_every_owner(self):
        await self.join()
        await self.join(status="left", old_status="administrator", by=AGENT)
        self.assertFalse(self.hub.staff_ready())
        self.assertEqual(self.hub.staff["problems"], ["not_member"])
        for owner in (OWNER, OWNER2):
            self.assertIn(texts.staff_lost(STAFF_CHAT["title"]), self.told(owner))

    async def test_an_upgrade_to_a_supergroup_is_followed(self):
        basic = {"id": -4001, "type": "group", "title": "後台"}
        self.req.chats[basic["id"]] = dict(basic)
        await self.join(chat=basic)
        self.assertEqual(self.hub.staff["problems"], ["no_topics"])

        upgraded = dict(STAFF_CHAT, title="後台")
        self.req.chats[GROUP] = upgraded
        await self.feed(service_message(upgraded, OWNER, migrate_from_chat_id=basic["id"]))
        self.assertEqual(self.hub.staff_chat_id(), GROUP)
        self.assertTrue(self.hub.staff_ready())

    async def test_an_upgrade_found_while_checking_is_followed(self):
        old = -4002
        self.req.chats[old] = {"id": old, "type": "group", "title": "後台"}
        await self.join(chat=self.req.chats[old])
        upgraded = "Bad Request: group chat was upgraded to a supergroup chat"
        self.req.errors["getChat"] = lambda params: (400, upgraded, {"migrate_to_chat_id": GROUP}) if int(params["chat_id"]) == old else None
        await self.says(OWNER, "/setup")
        await self.press_button(texts.BTN_RECHECK)
        self.assertEqual(self.hub.staff_chat_id(), GROUP)
        self.assertTrue(self.hub.staff_ready())


class StaffGroupMessagesTest(StaffGroupCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.join()
        self.req.calls.clear()

    async def test_ordinary_messages_in_the_staff_group_are_ignored(self):
        await self.feed(service_message(STAFF_CHAT, AGENT, topic=7, text="客服之間的討論"))
        self.assertEqual(self.names(), [])
        self.assertEqual(self.store.topics(GROUP), [])

    async def test_topics_created_renamed_closed_and_reopened_in_the_group_are_tracked(self):
        await self.feed(service_message(STAFF_CHAT, AGENT, topic=55, forum_topic_created={"name": "售後", "icon_color": 7322096}))
        await self.feed(service_message(STAFF_CHAT, AGENT, topic=55, forum_topic_edited={"name": "售後服務"}))
        await self.feed(service_message(STAFF_CHAT, AGENT, topic=55, forum_topic_closed={}))
        topic = self.store.get_topic(GROUP, 55)
        self.assertEqual((topic["name"], topic["closed"]), ("售後服務", 1))
        await self.feed(service_message(STAFF_CHAT, AGENT, topic=55, forum_topic_reopened={}))
        self.assertEqual(self.store.get_topic(GROUP, 55)["closed"], 0)
        self.assertEqual(self.names(), [], "全程不發言")

    async def test_it_leaves_any_other_group_it_hears_from(self):
        await self.feed(service_message(OTHER_CHAT, ALICE, text="hi"))
        self.assertEqual(self.names(), ["leaveChat"])


class TopicTest(StaffGroupCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.join()

    async def test_creating_a_topic_from_the_menu(self):
        await self.says(OWNER, "/topics")
        self.assertIn(texts.TOPICS_EMPTY, self.screen()["text"])
        await self.press_button(texts.BTN_NEW_TOPIC)
        self.assertEqual(self.screen()["text"], texts.ASK_TOPIC_NAME)

        await self.says(OWNER, "  售後服務  ")
        created = [p for name, p in self.req.calls if name == "createForumTopic"]
        self.assertEqual([(int(p["chat_id"]), p["name"]) for p in created], [(GROUP, "售後服務")])
        self.assertEqual(self.screen()["text"], texts.topic_created("售後服務"))
        self.assertEqual([t["name"] for t in self.store.topics(GROUP)], ["售後服務"])
        self.assertEqual(self.audit_actions()[-1], "create_topic")

    async def test_a_name_that_is_too_long_is_asked_again(self):
        await self.says(OWNER, "/topics")
        await self.press_button(texts.BTN_NEW_TOPIC)
        await self.says(OWNER, "長" * 129)
        self.assertEqual(self.screen()["text"], texts.TOPIC_NAME_BAD)
        await self.says(OWNER, "短的名字")
        self.assertEqual(self.screen()["text"], texts.topic_created("短的名字"))

    async def test_a_failure_from_telegram_is_reported(self):
        self.req.errors["createForumTopic"] = "Bad Request: not enough rights to create a topic"
        await self.says(OWNER, "/topics")
        await self.press_button(texts.BTN_NEW_TOPIC)
        with self.assertLogs("manager", level=logging.ERROR):
            await self.says(OWNER, "售後")
        self.assertTrue(self.screen()["text"].startswith("沒有建立話題"))
        self.assertEqual(self.store.topics(GROUP), [])

    async def test_cancel_stops_waiting_for_a_name(self):
        await self.says(OWNER, "/topics")
        await self.press_button(texts.BTN_NEW_TOPIC)
        await self.press_button(texts.BTN_CANCEL)
        await self.says(OWNER, "售後")
        self.assertNotIn("createForumTopic", self.names())
        self.assertEqual(self.screen()["text"], texts.MANAGER_MENU)


class TopicsNeedSetupTest(ManagerTestCase):
    async def test_topics_wait_until_the_staff_group_is_ready(self):
        await self.says(OWNER, "/topics")
        self.assertEqual(self.screen()["text"], texts.TOPICS_NEED_SETUP)
        self.assertIn(texts.BTN_SETUP, self.labels())


class BindFromManagerTest(StaffGroupCase):
    """從管理機器人替客服機器人選話題。客服機器人換成假的：outcome 決定它怎麼回應綁定要求。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.outcome: object = "done"  # "done"＝照做；（狀態, 原因）＝回報那個狀態；None＝一直沒回應
        self.requests: list[dict] = []
        await self.join()
        self.store.add_topic(GROUP, 55, "售後", OWNER["id"], 1)

    def health(self, name: str) -> dict:
        path = self.bots / name / config.REQUEST_FILE
        if path.exists() and self.outcome is not None:
            request = json.loads(path.read_text(encoding="utf-8"))
            self.requests.append(request)
            status, reason = ("done", "") if self.outcome == "done" else self.outcome
            if status == "done":
                if request["action"] == "bind":
                    keys = ("chat_id", "thread_id", "chat_title", "topic_name")
                    self.bindings[name] = {key: request[key] for key in keys}
                else:
                    self.bindings.pop(name, None)
            if status != "waiting":
                path.unlink()
            self.reported[name] = {"request": {"nonce": request["nonce"], "status": status, "reason": reason, "at": 1}}
        return super().health(name)

    async def add_bot(self, token: str = TOKEN_B) -> None:
        """新增之後，從這隻機器人的頁面按「綁定話題」進到選話題的畫面。"""
        await super().add_bot(token)
        await self.press_button(texts.BTN_BIND)

    async def test_after_adding_a_bot_the_next_step_is_assigning_it(self):
        await ManagerTestCase.add_bot(self)
        self.assertTrue(self.screen()["text"].startswith(texts.imported_ready("客服B", "demo_kf_B_bot", "running", "")))
        self.assertIn(texts.BTN_ASSIGN, self.screen()["text"], "話題在員工配好時自動開，下一步是配發")
        self.assertEqual(self.labels()[0], texts.BTN_ASSIGN)
        self.assertIn(texts.BTN_BIND, self.labels(), "也可以自己先選話題")

    async def test_the_owner_can_pick_a_topic_from_the_bots_page(self):
        await self.add_bot()
        self.assertIn("🧵 售後", self.labels())
        self.assertIn(texts.new_topic_button("客服B"), self.labels())
        self.assertNotIn(texts.BTN_COPY_BIND, self.labels(), "開通之後不必再到話題輸入指令")

        await self.press_button("🧵 售後")
        self.assertEqual(self.requests[0]["action"], "bind")
        self.assertEqual(
            {key: self.requests[0][key] for key in ("chat_id", "thread_id", "topic_name", "by")},
            {"chat_id": GROUP, "thread_id": 55, "topic_name": "售後", "by": OWNER["id"]},
        )
        self.assertEqual(self.screen()["text"], texts.bind_done(texts.bot_label("客服B", "demo_kf_B_bot"), "售後"))
        self.assertEqual(self.audit_actions()[-1], "bind_request")

    async def test_a_bot_not_yet_in_the_group_gets_an_add_button_and_a_later_notice(self):
        await self.add_bot()
        self.outcome = ("waiting", texts.REQUEST_NOT_MEMBER)
        await self.press_button("🧵 售後")
        label = texts.bot_label("客服B", "demo_kf_B_bot")
        self.assertEqual(self.screen()["text"], texts.bind_waiting(label, "demo_kf_B_bot"))
        self.assertEqual(self.button(texts.add_to_group_button("demo_kf_B_bot"))["url"], "https://t.me/demo_kf_B_bot?startgroup")

        self.outcome = "done"  # 業主把它加進後台群組，它自己套用了
        self.req.calls.clear()
        await manager.check_requests(self.app)
        self.assertEqual(self.screen()["text"], texts.bind_done(label, "售後"))
        self.assertEqual(self.screen()["chat_id"], OWNER["id"])
        self.assertEqual(self.hub.watching, {})

    async def test_a_failed_bind_says_why(self):
        await self.add_bot()
        self.outcome = ("failed", texts.REQUEST_TOPIC_CLOSED)
        await self.press_button("🧵 售後")
        self.assertEqual(self.screen()["text"], texts.bind_failed(texts.bot_label("客服B", "demo_kf_B_bot"), texts.REQUEST_TOPIC_CLOSED))
        self.assertIn(texts.BTN_REBIND, self.labels())

    async def test_no_answer_yet_is_reported_honestly_and_followed_up(self):
        await self.add_bot()
        self.outcome = None
        await self.press_button("🧵 售後")
        self.assertEqual(self.screen()["text"], texts.bind_later(texts.bot_label("客服B", "demo_kf_B_bot")))
        self.assertIn(SLOT_B, self.hub.watching)

    async def test_a_new_topic_named_after_the_bot_is_created_and_bound(self):
        await self.add_bot()
        await self.press_button(texts.new_topic_button("客服B"))
        created = [p for name, p in self.req.calls if name == "createForumTopic"]
        self.assertEqual([p["name"] for p in created], ["客服B"])
        self.assertEqual(self.requests[0]["thread_id"], created[0]["_thread_id"])
        self.assertEqual(self.screen()["text"], texts.bind_done(texts.bot_label("客服B", "demo_kf_B_bot"), "客服B"))

    async def test_a_topic_with_a_name_of_the_owners_choice(self):
        await self.add_bot()
        await self.press_button(texts.BTN_NEW_TOPIC_CUSTOM)
        await self.says(OWNER, "VIP 專區")
        self.assertEqual(self.requests[0]["topic_name"], "VIP 專區")

    async def test_moving_and_unbinding_from_the_bots_page(self):
        await self.add_bot()
        await self.press_button("🧵 售後")
        await self.press(OWNER, f"m:bot:{SLOT_B}")
        self.assertIn(texts.BTN_REBIND, self.labels())
        self.assertIn(texts.add_to_group_button("demo_kf_B_bot"), self.labels())

        await self.press_button(texts.BTN_UNBIND)
        self.assertEqual(self.screen()["text"], texts.confirm_unbind(texts.bot_label("客服B", "demo_kf_B_bot"), "售後"))
        await self.press_button(texts.BTN_CONFIRM)
        self.assertEqual(self.requests[-1]["action"], "unbind")
        self.assertEqual(self.screen()["text"], texts.unbind_done(texts.bot_label("客服B", "demo_kf_B_bot")))
        self.assertEqual(self.audit_actions()[-1], "unbind_request")

    async def test_a_topic_that_is_gone_or_closed_shows_the_list_again(self):
        await self.add_bot()
        self.store.set_topic_closed(GROUP, 55, True)
        await self.press(OWNER, f"m:bt:{SLOT_B}:55")
        self.assertEqual(self.requests, [])
        self.assertNotIn("🧵 售後", self.labels(), "關閉的話題不列出來")
        await self.press(OWNER, f"m:bt:{SLOT_B}:999")
        self.assertEqual(self.requests, [])

    async def test_the_topics_list_shows_which_bot_is_where(self):
        await self.add_bot()
        await self.press_button("🧵 售後")
        await self.says(OWNER, "/topics")
        self.assertIn("• 售後　— 客服B", self.screen()["text"])
