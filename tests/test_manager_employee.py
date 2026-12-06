"""管理機器人的配發與換員工測試：配發連結、員工配好時替他開話題並通知業主、有人加入監督群組時通知業主。

客服機器人換成假的：員工按了配對連結之後，它在近況檔回報 employee（測試用 self.reported 模擬）；
綁定要求照做（和 test_manager_setup.py 的 BindFromManagerTest 一樣）。客服機器人怎麼比對配對碼，在 test_employee.py 測。
"""
import json
import logging
import stat
from unittest import mock

import botctl
import config
import manager
import texts
from tests.fakes import ALICE, EMPLOYEE, EMPLOYEE2, OWNER, OWNER2, STAFF_CHAT, service_message
from tests.test_manager import ME_B, ME_C, OWNERS, SLOT_B, SLOT_C, TOKEN_C, ManagerTestCase
from tests.test_manager_setup import GROUP, StaffGroupCase

LABEL_B = texts.bot_label("客服B", "demo_kf_B_bot")


def reported_employee(user: dict, at: int = 1) -> dict:
    """客服機器人在近況檔回報的員工（bot.py 的 write_state）。"""
    return {"user_id": user["id"], "name": user["first_name"], "username": user.get("username"), "assigned_at": at}


def who(user: dict) -> str:
    return texts.describe_employee(reported_employee(user))


class AssignLinkTest(ManagerTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.add_bot()

    def code_file(self):
        return self.bots / SLOT_B / config.ASSIGN_CODE_FILE

    def link_code(self) -> str:
        """畫面上那條連結裡的配對碼。"""
        link = self.button(texts.BTN_COPY_LINK)["copy_text"]["text"]
        self.assertTrue(link.startswith("https://t.me/demo_kf_B_bot?start="), link)
        return link.rpartition("=")[2]

    async def test_the_owner_gets_a_one_time_link_for_the_employee(self):
        await self.press(OWNER, f"m:bot:{SLOT_B}")
        await self.press_button(texts.BTN_ASSIGN)

        code = self.code_file().read_text(encoding="utf-8").strip()
        self.assertEqual(stat.S_IMODE(self.code_file().stat().st_mode), 0o600)
        self.assertEqual(self.link_code(), code.replace("-", ""), "連結裡就是寫給客服機器人的那組碼")
        self.assertEqual(config.normalize_code(self.link_code()), config.normalize_code(code))
        link = f"https://t.me/demo_kf_B_bot?start={code.replace('-', '')}"
        self.assertEqual(self.screen()["text"], texts.assign_link(LABEL_B, link, None))
        self.assertIn(texts.BTN_BACK_BOT, self.labels())
        self.assertEqual(self.audit_actions()[-1], "assign_link")
        # 配對碼只出現在業主的私訊：不進紀錄，也不進操作紀錄
        for line in self.records.lines:
            self.assertNotIn(config.normalize_code(code), config.normalize_code(line))
        self.assertNotIn(code, "\n".join(self.audit.conn.iterdump()))

    async def test_a_new_link_makes_the_previous_one_useless(self):
        await self.press(OWNER, f"m:as:{SLOT_B}")
        first = self.link_code()
        await self.press(OWNER, f"m:as:{SLOT_B}")
        second = self.link_code()
        self.assertNotEqual(first, second)
        self.assertEqual(config.normalize_code(self.code_file().read_text(encoding="utf-8")), second)

    async def test_with_an_employee_the_button_replaces_him_and_says_who_he_is(self):
        self.reported[SLOT_B] = {"employee": reported_employee(EMPLOYEE)}
        await self.press(OWNER, f"m:bot:{SLOT_B}")
        self.assertIn("員工：員工小李（@li_staff）", self.screen()["text"])
        self.assertNotIn(texts.BTN_ASSIGN, self.labels())
        await self.press_button(texts.BTN_REASSIGN)
        self.assertTrue(self.screen()["text"].startswith(texts.assign_link(LABEL_B, "x", who(EMPLOYEE)).splitlines()[0]))
        self.assertIn("舊員工", self.screen()["text"])
        self.assertTrue(self.code_file().exists())

    async def test_a_disabled_bot_can_still_get_a_link(self):
        botctl.set_disabled(SLOT_B, True)
        await self.press(OWNER, f"m:bot:{SLOT_B}")
        await self.press_button(texts.BTN_ASSIGN)
        self.assertTrue(self.code_file().exists())

    async def test_a_bot_that_no_longer_exists_gets_no_link(self):
        await self.press(OWNER, "m:as:ghost")
        self.assertEqual(self.screen()["text"], texts.GONE)

    async def test_only_owners_can_ask_for_a_link(self):
        self.req.log.clear()
        await self.press(ALICE, f"m:as:{SLOT_B}")
        self.assertFalse(self.code_file().exists())
        self.assertEqual(self.req.log, [], "不是業主的人不回應")


class EmployeeArrivesCase(StaffGroupCase):
    """監督群組已經設定好；假的客服機器人照做綁定要求。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.requests: list[dict] = []
        await self.join()
        await self.add_bot()
        self.req.calls.clear()

    def health(self, name: str) -> dict:
        path = self.bots / name / config.REQUEST_FILE
        if path.exists():
            request = json.loads(path.read_text(encoding="utf-8"))
            self.requests.append(request)
            path.unlink()
            keys = ("chat_id", "thread_id", "chat_title", "topic_name")
            self.bindings[name] = {key: request[key] for key in keys}
            self.reported.setdefault(name, {})["request"] = {"nonce": request["nonce"], "status": "done", "reason": "", "at": 1}
        return super().health(name)

    def assign(self, user: dict, slot: str = SLOT_B) -> None:
        """員工用配對連結按了「開始」，客服機器人在近況檔回報。"""
        self.reported.setdefault(slot, {})["employee"] = reported_employee(user)

    def topics_created(self) -> list[dict]:
        return [p for name, p in self.req.calls if name == "createForumTopic"]

    def told_everyone(self) -> list[str]:
        """每一位業主都收到的訊息（照順序）。"""
        mine, theirs = self.told(OWNER), self.told(OWNER2)
        self.assertEqual(mine, theirs, "每一位業主都要知道")
        return mine


class EmployeeArrivesTest(EmployeeArrivesCase):
    async def test_a_new_employee_gets_a_topic_and_every_owner_is_told(self):
        await manager.check_employees(self.app)  # 第一次看：還沒有員工
        self.assertEqual(self.req.calls, [])

        self.assign(EMPLOYEE)
        await manager.check_employees(self.app)
        created = self.topics_created()
        name = texts.employee_topic_name("員工小李", "demo_kf_B_bot")
        self.assertEqual([(int(p["chat_id"]), p["name"]) for p in created], [(GROUP, name)])
        self.assertEqual(name, "員工小李（@demo_kf_B_bot）")
        where = texts.employee_topic_opened(name)
        self.assertEqual(self.told_everyone(), [texts.employee_assigned(LABEL_B, who(EMPLOYEE), False, where)])
        self.assertEqual(self.audit_actions()[-3:], ["employee_assigned", "create_topic", "bind_request"])
        self.assertEqual([t["name"] for t in self.store.topics(GROUP)], [name])

        # 綁定要求交給客服機器人；它套用之後，定時查看通知每一位業主
        self.req.calls.clear()
        await manager.check_requests(self.app)
        self.assertEqual(self.requests[-1]["thread_id"], created[0]["_thread_id"])
        self.assertIsNone(self.requests[-1]["by"], "是系統自己發的要求")
        self.assertEqual(self.told_everyone(), [texts.bind_done(LABEL_B, name)])
        self.assertEqual(self.hub.watching, {})

        self.req.calls.clear()
        await manager.check_employees(self.app)
        await manager.check_requests(self.app)
        self.assertEqual(self.req.calls, [], "同一位員工不會再通知一次")

    async def test_a_replacement_gets_a_new_topic_and_the_old_one_stays(self):
        await manager.check_employees(self.app)
        self.assign(EMPLOYEE)
        await manager.check_employees(self.app)
        await manager.check_requests(self.app)
        old = self.bindings[SLOT_B]["thread_id"]
        self.req.calls.clear()

        self.assign(EMPLOYEE2)
        await manager.check_employees(self.app)
        name = texts.employee_topic_name("員工小王", "demo_kf_B_bot")
        self.assertEqual([p["name"] for p in self.topics_created()], [name])
        self.assertEqual(self.told_everyone(), [texts.employee_assigned(LABEL_B, who(EMPLOYEE2), True, texts.employee_topic_opened(name))])
        await manager.check_requests(self.app)
        self.assertNotEqual(self.bindings[SLOT_B]["thread_id"], old, "副本改送到新員工的話題")
        self.assertEqual(len(self.store.topics(GROUP)), 2, "舊員工的話題留著")

    async def test_a_first_employee_of_a_bot_already_bound_keeps_its_topic(self):
        await manager.check_employees(self.app)
        self.bindings[SLOT_B] = {"chat_id": GROUP, "thread_id": 55, "chat_title": "x", "topic_name": "售後"}
        self.assign(EMPLOYEE)
        await manager.check_employees(self.app)
        self.assertEqual(self.topics_created(), [])
        self.assertEqual(self.told_everyone(), [texts.employee_assigned(LABEL_B, who(EMPLOYEE), False, texts.EMPLOYEE_TOPIC_SAME)])

    async def test_an_employee_assigned_before_anyone_watched_is_only_remembered(self):
        """管理機器人開始看之前就配好、也綁好話題的（例如換新版之後第一次啟動）：不重複通知。"""
        self.bindings[SLOT_B] = {"chat_id": GROUP, "thread_id": 55, "chat_title": "x", "topic_name": "售後"}
        self.assign(EMPLOYEE)
        await manager.check_employees(self.app)
        self.assertEqual(self.req.calls, [])
        self.assertEqual(self.store.known_employee(SLOT_B), (True, EMPLOYEE["id"]))

    async def test_an_employee_assigned_before_anyone_watched_but_not_bound_gets_a_topic(self):
        self.assign(EMPLOYEE)
        await manager.check_employees(self.app)
        self.assertEqual(len(self.topics_created()), 1)

    async def test_a_bot_restarting_is_not_a_new_employee(self):
        await manager.check_employees(self.app)
        self.assign(EMPLOYEE)
        await manager.check_employees(self.app)
        await manager.check_requests(self.app)
        self.req.calls.clear()
        del self.reported[SLOT_B]["employee"]  # 重啟中：近況檔暫時沒有
        await manager.check_employees(self.app)
        self.assign(EMPLOYEE)
        await manager.check_employees(self.app)
        self.assertEqual(self.req.calls, [])

    async def test_a_topic_telegram_refuses_is_reported(self):
        await manager.check_employees(self.app)
        self.req.errors["createForumTopic"] = "Bad Request: not enough rights to create a topic"
        self.assign(EMPLOYEE)
        with self.assertLogs("manager", level=logging.ERROR):
            await manager.check_employees(self.app)
        self.assertEqual(self.told_everyone(), [texts.employee_assigned(LABEL_B, who(EMPLOYEE), False, texts.EMPLOYEE_TOPIC_FAILED)])
        self.assertEqual(self.requests, [])
        self.assertEqual(self.hub.watching, {})

    async def test_each_bot_is_watched_on_its_own(self):
        await self.add_bot(TOKEN_C)
        await manager.check_employees(self.app)
        self.req.calls.clear()
        self.assign(EMPLOYEE2, SLOT_C)
        await manager.check_employees(self.app)
        self.assertEqual([p["name"] for p in self.topics_created()], [texts.employee_topic_name("員工小王", ME_C["username"])])
        self.assertEqual(self.store.known_employee(SLOT_B), (True, None))

    async def test_the_watch_loop_checks_employees(self):
        await manager.check_employees(self.app)
        self.assign(EMPLOYEE)
        sleeps = 0

        async def stop_after_one_round(seconds):
            nonlocal sleeps
            sleeps += 1
            if sleeps > 1:
                raise RuntimeError("stop")

        with self.assertRaises(RuntimeError):
            with mock.patch.object(manager.asyncio, "sleep", stop_after_one_round):
                await manager.watch(self.app, interval=0)
        self.assertEqual(len(self.topics_created()), 1)


class EmployeeBeforeSetupTest(ManagerTestCase):
    async def test_without_a_ready_supervision_group_the_copies_wait(self):
        await self.add_bot()
        await manager.check_employees(self.app)
        self.req.calls.clear()
        self.reported[SLOT_B] = {"employee": reported_employee(EMPLOYEE)}
        await manager.check_employees(self.app)
        self.assertNotIn("createForumTopic", self.names())
        text = texts.employee_assigned(LABEL_B, who(EMPLOYEE), False, texts.EMPLOYEE_TOPIC_NOT_READY)
        self.assertEqual(sorted(p["chat_id"] for name, p in self.req.calls if name == "sendMessage" and p["text"] == text), sorted(OWNERS))


class StaffJoinTest(EmployeeArrivesCase):
    async def joined(self, *members: dict, by: dict = OWNER) -> None:
        self.req.calls.clear()
        await self.feed(service_message(STAFF_CHAT, by, new_chat_members=[{"is_bot": False, **m} for m in members]))

    async def test_anyone_joining_is_reported_to_every_owner(self):
        stranger = {"id": 505, "first_name": "陌生人", "username": "stranger"}
        await self.joined(stranger)
        self.assertEqual(self.told_everyone(), [texts.staff_joined(who(stranger), "雙向管理客服系統")])
        self.assertEqual(self.audit_actions()[-1], "staff_joined")
        self.assertNotIn("sendMessage", [n for n, p in self.req.calls if p.get("chat_id") == GROUP], "在群組裡不發言")

    async def test_an_employee_joining_is_a_loud_warning(self):
        self.assign(EMPLOYEE)
        await self.joined(EMPLOYEE)
        self.assertEqual(self.told_everyone(), [texts.staff_joined_employee(who(EMPLOYEE), "雙向管理客服系統", LABEL_B)])
        self.assertIn("（員工）", self.audit.recent(1)[0]["detail"])

    async def test_owners_and_our_own_bots_are_not_reported(self):
        await self.joined(OWNER2, {**ME_B, "is_bot": True})
        self.assertEqual(self.req.calls, [])

    async def test_an_unknown_bot_is_reported(self):
        other = {"id": 606, "first_name": "別的機器人", "username": "other_bot", "is_bot": True}
        await self.feed(service_message(STAFF_CHAT, OWNER, new_chat_members=[other]))
        self.assertEqual(self.told_everyone(), [texts.staff_joined_bot(who(other), "雙向管理客服系統")])

    async def test_several_people_at_once_are_each_reported(self):
        await self.joined({"id": 505, "first_name": "甲"}, {"id": 506, "first_name": "乙"})
        self.assertEqual(len(self.told_everyone()), 2)


class StaffJoinBeforeSetupTest(StaffGroupCase):
    async def test_nothing_is_said_before_the_group_is_ready(self):
        self.req.admin_rights = {}
        await self.join()  # 加進來了，但還沒有管理話題的權限
        self.req.calls.clear()
        await self.feed(service_message(STAFF_CHAT, OWNER, new_chat_members=[{"id": 505, "first_name": "甲", "is_bot": False}]))
        self.assertEqual(self.told(), [])
