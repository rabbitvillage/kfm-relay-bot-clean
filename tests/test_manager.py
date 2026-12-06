"""管理機器人測試：業主用指令新增、換金鑰、停用客服機器人；不是業主的人什麼都做不了。

Telegram、行程管理、「用金鑰查身分」都換成假的，不會真的連網，也不會真的啟動任何機器人。
每個測試結束時都會檢查：金鑰沒有出現在任何送出去的內容、紀錄或操作紀錄裡；機器人只跟業主說話。
"""
import json
import logging
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from telegram import Update

import botctl
import config
import guard
import manager
import supervisor
import texts
from db import AuditLog, ManagerStore
from tests.fakes import ALICE, BOT, OWNER, OWNER2, STAFF_CHAT, TZ, FakeRequest, click, managed_bot_update, my_chat_member, user_message

TOKEN_B = "22222222:" + "B" * 35  # 執行時才組出來的假金鑰
TOKEN_B2 = "22222222:" + "N" * 35  # 同一隻機器人重新產生的金鑰
TOKEN_C = "33333333:" + "C" * 35
MANAGER_ID = 44444444  # 管理機器人自己的編號
TOKEN_SELF = f"{MANAGER_ID}:" + "S" * 35
ME_B = {"id": 22222222, "is_bot": True, "first_name": "客服B", "username": "demo_kf_B_bot", "can_join_groups": True}
ME_C = {"id": 33333333, "is_bot": True, "first_name": "客服C", "username": "demo_kf_C_bot", "can_join_groups": True}
SLOT_B, SLOT_C = "demo-kf-b-bot", "demo-kf-c-bot"
OWNERS = frozenset({OWNER["id"], OWNER2["id"]})


class Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


class ManagerTestCase(unittest.IsolatedAsyncioTestCase):
    MAX_BOTS = 20

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.bots = Path(folder.name) / "bots"
        self.manager_dir = Path(folder.name) / "manager"
        patcher = mock.patch.dict(os.environ, {"BOTS_DIR": str(self.bots), "MANAGER_DIR": str(self.manager_dir)})
        patcher.start()
        self.addCleanup(patcher.stop)

        self.records = Records()
        root = logging.getLogger()
        self.saved_level = root.level
        root.setLevel(logging.DEBUG)
        root.addHandler(self.records)
        for name in ("manager", "guard", "bot"):
            logging.getLogger(name).setLevel(logging.DEBUG)
        # 和正式啟動時一樣：程式庫的除錯訊息固定不開（它會印出每個請求的回傳值，包含取回來的金鑰）
        logging.getLogger("telegram").setLevel(logging.INFO)

        self.now = 1_760_000_000.0
        self.req = FakeRequest()
        self.req.me["id"] = MANAGER_ID
        self.known = {TOKEN_B: ME_B, TOKEN_B2: ME_B, TOKEN_C: ME_C, TOKEN_SELF: dict(BOT, id=MANAGER_ID)}
        self.webhooks: dict[str, str] = {}
        self.failed: dict[str, tuple[str, int]] = {}  # 代號 ->（原因, 結束代碼）：行程管理回報無法運作
        self.slow: set[str] = set()  # 這些代號一直停在「啟動中」
        self.bindings: dict[str, dict] = {}
        self.reported: dict[str, dict] = {}  # 機器人自己回報的名稱與帳號
        self.audit = AuditLog(":memory:")
        self.store = ManagerStore(":memory:")
        cfg = config.ManagerConfig(
            bot_token=f"{MANAGER_ID}:" + "T" * 35, db_path=":memory:", tz=TZ, owner_ids=OWNERS, max_bots=self.MAX_BOTS
        )
        self.app = manager.build_application(
            cfg,
            self.audit,
            request=self.req,
            rate_limit=False,
            store=self.store,
            clock=lambda: self.now,
            fetch_me=self.fetch_me,
            fetch_webhook_url=lambda token: self.webhooks.get(token, ""),
            health=self.health,
            sleep=self.sleep,
            start_wait=5,
            stop_wait=5,
        )
        self.hub = self.app.bot_data["hub"]
        self.errors: list[BaseException] = []

        async def capture(update, context):
            self.errors.append(context.error)

        self.app.add_error_handler(capture)
        await self.app.initialize()
        self.addAsyncCleanup(self.app.shutdown)
        self.req.calls.clear()

    async def asyncTearDown(self):
        root = logging.getLogger()
        root.removeHandler(self.records)
        root.setLevel(self.saved_level)
        self.assert_nothing_leaked()
        self.audit.close()

    # ---------- 假的周邊 ----------

    def fetch_me(self, token: str) -> dict:
        if token not in self.known:
            raise botctl.CtlError("Telegram 不認得這把金鑰（可能貼錯，或已在 @BotFather 重新產生過）。沒有存檔。")
        return dict(self.known[token])

    def health(self, name: str) -> dict:
        """假的行程管理：金鑰檔一寫好就當作機器人開起來了（除非測試另外指定）。"""
        base = {"reason": "", "pid": None, "since": int(self.now), "last_exit": None, "username": None, "name": None, "binding": self.bindings.get(name)}
        base.update(self.reported.get(name, {}))
        if botctl.is_disabled(name):
            return dict(base, state=supervisor.DISABLED)
        if name in self.failed:
            reason, code = self.failed[name]
            return dict(base, state=supervisor.FAILED, reason=reason, last_exit=code, since=4_000_000_000)
        token_path = self.bots / name / "token"
        if not token_path.exists():
            return dict(base, state=supervisor.STOPPED)
        if name in self.slow:
            return dict(base, state=supervisor.STARTING)
        # 拿金鑰檔的記號當作程式編號：金鑰每重寫一次就會變。只看修改時間不行，Linux 上緊接的兩次寫入會得到同一個時間
        info = token_path.stat()
        return dict(base, state=supervisor.RUNNING, pid=hash((info.st_mtime_ns, info.st_ino)))

    async def sleep(self, seconds: float) -> None:
        self.now += seconds

    # ---------- 模擬操作 ----------

    async def feed(self, update: dict) -> None:
        self.req.calls.clear()
        await self.app.process_update(Update.de_json(update, self.app.bot))
        self.assertEqual(self.errors, [], "處理過程不應該出錯")

    async def says(self, user: dict, text: str) -> int:
        update = user_message(user, text)
        await self.feed(update)
        return update["message"]["message_id"]

    async def press(self, user: dict, data: str) -> None:
        await self.feed(click(user, data))

    async def press_button(self, label: str, user: dict = OWNER) -> None:
        """按下機器人最新一則訊息上、文字是 label 的那顆按鈕。"""
        await self.press(user, self.button(label)["callback_data"])

    async def add_bot(self, token: str = TOKEN_B) -> None:
        """業主貼上金鑰並確認，完成一次匯入。"""
        await self.says(OWNER, token)
        await self.press_button(texts.BTN_CONFIRM)

    # ---------- 檢查工具 ----------

    def names(self) -> list[str]:
        return [name for name, _ in self.req.calls]

    def screen(self) -> dict:
        """機器人這一步最後顯示的那一則（新發的或改寫的）。"""
        shown = [p for name, p in self.req.calls if name in ("sendMessage", "editMessageText")]
        self.assertTrue(shown, f"預期機器人有顯示東西，實際：{self.names()}")
        return shown[-1]

    def buttons(self) -> list[dict]:
        return [b for row in self.screen().get("reply_markup", {}).get("inline_keyboard", []) for b in row]

    def button(self, label: str) -> dict:
        matches = [b for b in self.buttons() if b["text"] == label]
        self.assertEqual(len(matches), 1, f"找不到按鈕「{label}」：{[b['text'] for b in self.buttons()]}")
        return matches[0]

    def labels(self) -> list[str]:
        return [b["text"] for b in self.buttons()]

    def token_of(self, slot: str) -> str:
        return (self.bots / slot / "token").read_text(encoding="utf-8").strip()

    def audit_actions(self) -> list[str]:
        return [row["action"] for row in reversed(self.audit.recent(50))]

    def assert_nothing_leaked(self) -> None:
        """金鑰不可以出現在送出去的任何內容、紀錄、操作紀錄；機器人只能對業主說話。"""
        self.assertEqual(self.app.bot_data["guard"].blocked, [], "有請求被出口閘門擋下")
        owners = OWNERS | self.hub.claimed
        for api, params in self.req.log:
            self.assertNotRegex(json.dumps(params, ensure_ascii=False, default=str), config.TOKEN_PATTERN, f"{api} 送出了金鑰")
            if "chat_id" in params and api != "leaveChat":
                if api in guard.MANAGER_STAFF_CHAT:  # 對後台群組只查不說（是不是那個群組由出口閘門把關）
                    self.assertLess(int(params["chat_id"]), 0, f"{api} 的對象不是群組")
                else:
                    self.assertIn(int(params["chat_id"]), owners, f"{api} 的對象不是業主")
        for line in self.records.lines:
            self.assertNotRegex(line, config.TOKEN_PATTERN, "紀錄裡出現了金鑰")
        self.assertNotRegex("\n".join(self.audit.conn.iterdump()), config.TOKEN_PATTERN, "操作紀錄裡出現了金鑰")


class StrangerTest(ManagerTestCase):
    async def test_anyone_who_is_not_an_owner_gets_no_response_at_all(self):
        await self.says(ALICE, "/start")
        await self.says(ALICE, TOKEN_B)  # 連貼金鑰也不理：既不刪訊息，也不查身分
        await self.press(ALICE, "m:bots")
        await self.press(ALICE, f"m:off_ok:{SLOT_B}")
        await self.feed(managed_bot_update(ALICE, ME_B))
        self.assertEqual(self.req.log, [("getMe", {})], "除了啟動時查自己的身分，不應該有任何動作")
        self.assertEqual(botctl.slot_names(), [])
        self.assertTrue(any("不是業主的人" in line for line in self.records.lines))

    async def test_an_owner_writing_from_a_group_is_not_treated_as_an_owner(self):
        update = user_message(OWNER, "/bots")
        update["message"]["chat"] = dict(STAFF_CHAT)
        await self.feed(update)
        self.assertEqual(self.names(), [])

    async def test_it_leaves_any_group_it_is_added_to(self):
        await self.feed(my_chat_member(STAFF_CHAT, "member"))
        self.assertEqual(self.names(), ["leaveChat"])


class MenuTest(ManagerTestCase):
    async def test_start_shows_the_menu(self):
        await self.says(OWNER, "/start")
        self.assertEqual(self.screen()["text"], texts.MANAGER_MENU)
        # 還沒開通（代管模式沒開、沒有後台群組）：最上面多一顆開通步驟，還差三步
        self.assertEqual(self.labels(), [texts.setup_button(3), texts.BTN_ADD, texts.BTN_BOTS, texts.BTN_LOG, texts.BTN_HELP])

    async def test_buttons_rewrite_the_same_message_instead_of_sending_more(self):
        await self.says(OWNER, "/menu")
        await self.press_button(texts.BTN_HELP)
        self.assertEqual(self.names(), ["answerCallbackQuery", "editMessageText"])
        self.assertEqual(self.screen()["text"], texts.MANAGER_HELP)

    async def test_every_command_leads_somewhere(self):
        for command, expected in (("/bots", texts.NO_BOTS), ("/log", texts.NO_LOG), ("/help", texts.MANAGER_HELP), ("/cancel", texts.CANCELLED)):
            with self.subTest(command):
                await self.says(OWNER, command)
                self.assertEqual(self.screen()["text"], expected)
        await self.says(OWNER, "隨便說一句")
        self.assertEqual(self.screen()["text"], texts.MANAGER_MENU)

    async def test_one_click_creation_is_offered_only_when_the_mode_is_on(self):
        await self.says(OWNER, "/add")
        self.assertEqual(self.labels(), [texts.BTN_SETUP, texts.BTN_PASTE, texts.BTN_MENU], "沒開時指向開通步驟，教業主怎麼開")
        self.assertIn("尚未開啟", self.screen()["text"])

        self.req.me["can_manage_bots"] = True  # 在 @BotFather 開啟之後，不必重啟就會出現
        await self.says(OWNER, "/add")
        create = self.button(texts.BTN_CREATE)
        self.assertEqual(create["url"], f"https://t.me/newbot/{BOT['username']}/relay_A_bot?name=%E5%AE%A2%E6%9C%8DA")

    def test_suggested_username_follows_the_managers_and_skips_taken_ones(self):
        self.assertEqual(manager.suggest_identity("demo_kf_LD_bot", {"demo_kf_a_bot", "demo_kf_ld_bot"}), ("demo_kf_B_bot", "客服B"))
        self.assertEqual(manager.suggest_identity("demo_kf_LD_bot", {"demo_kf_ld_bot"}), ("demo_kf_A_bot", "客服A"))
        username, _ = manager.suggest_identity("x" * 28 + "_bot", set())
        self.assertLessEqual(len(username), 32)
        self.assertEqual(manager.suggest_identity("a" * 27 + "_b_bot", set())[0], "a" * 26 + "_A_bot")

    def test_a_manager_without_underscores_lends_its_whole_head(self):
        # 第二套的管理機器人 @kfdemobot：以前會算出 kf_A_bot，這種短帳號在 Telegram 上多半早就被別人用掉
        self.assertEqual(manager.suggest_identity("kfdemobot", {"kfdemobot"}), ("kfdemo_A_bot", "客服A"))
        self.assertEqual(manager.suggest_identity("HelperBot", set()), ("Helper_A_bot", "客服A"))
        self.assertEqual(manager.suggest_identity("kfdemo_bot", set()), ("kfdemo_A_bot", "客服A"))

    def test_names_already_in_use_are_skipped_even_when_the_username_was_changed(self):
        # 業主把第一隻改成 @kf_qabot、名稱還是「客服A」：下一次要預填 B，不能再給一次「客服A」
        self.assertEqual(manager.suggest_identity("kfdemobot", {"kfdemobot", "kf_qabot"}, {"客服A"}), ("kfdemo_B_bot", "客服B"))
        self.assertEqual(manager.suggest_identity("kfdemobot", set(), {"客服 a", "客服B"}), ("kfdemo_C_bot", "客服C"), "不分大小寫、不看空白")
        letters = "ABCDEFGHJKMNPQRSTUVWXYZ"
        username, name = manager.suggest_identity("kfdemobot", set(), {f"客服{c}" for c in letters})
        self.assertRegex(username, r"^kfdemo_[0-9a-f]{4}_bot$")
        self.assertEqual(name, "客服")
        username, _ = manager.suggest_identity("x" * 28 + "_bot", set(), {f"客服{c}" for c in letters})
        self.assertLessEqual(len(username), 32)

    async def test_one_click_creation_skips_a_name_an_existing_bot_already_has(self):
        self.known[TOKEN_B] = dict(ME_B, first_name="客服A", username="kf_qabot")
        await self.says(OWNER, "/add")
        await self.press_button(texts.BTN_PASTE)
        await self.add_bot()
        self.req.me.update(can_manage_bots=True, username="kfdemobot")
        await self.says(OWNER, "/add")
        create = self.button(texts.BTN_CREATE)
        self.assertEqual(create["url"], "https://t.me/newbot/kfdemobot/kfdemo_B_bot?name=%E5%AE%A2%E6%9C%8DB")


class PasteTokenTest(ManagerTestCase):
    async def test_the_pasted_message_is_deleted_first_and_nothing_is_saved_before_confirming(self):
        await self.says(OWNER, "/add")
        await self.press_button(texts.BTN_PASTE)
        self.assertEqual(self.screen()["text"], texts.ASK_TOKEN)

        message_id = await self.says(OWNER, TOKEN_B)
        api, params = self.req.calls[0]
        self.assertEqual((api, params["chat_id"], params["message_id"]), ("deleteMessage", OWNER["id"], message_id))
        self.assertEqual(self.screen()["text"], texts.confirm_import("客服B", "demo_kf_B_bot"))
        self.assertEqual(self.labels(), [texts.BTN_CONFIRM, texts.BTN_CANCEL])
        self.assertEqual(botctl.slot_names(), [], "還沒確認，什麼都不寫")

    async def test_confirming_brings_the_bot_online_and_tells_the_owner_how_to_bind(self):
        await self.add_bot()

        self.assertEqual(botctl.slot_names(), [SLOT_B])
        self.assertEqual(self.token_of(SLOT_B), TOKEN_B)
        self.assertEqual(stat.S_IMODE((self.bots / SLOT_B / "token").stat().st_mode), 0o600)
        info = botctl.load_info(SLOT_B)
        self.assertEqual((info["source"], info["added_by"]), ("paste", OWNER["id"]))
        self.assertEqual(self.screen()["text"], texts.imported("客服B", "demo_kf_B_bot", "running", ""))
        self.assertEqual(self.button(texts.BTN_COPY_BIND)["copy_text"], {"text": "/bind@demo_kf_B_bot"})
        row = self.audit.recent(1)[0]
        self.assertEqual((row["action"], row["actor_id"], row["slot"], row["detail"]), ("import_paste", OWNER["id"], SLOT_B, "@demo_kf_B_bot"))
        self.assertEqual(self.hub.pending, {})

    async def test_a_token_is_deleted_and_handled_even_without_pressing_anything_first(self):
        # 業主直接把 @BotFather 的整段訊息轉貼過來
        message_id = await self.says(OWNER, f"Use this token to access the HTTP API:\n{TOKEN_B}\nKeep your token secure")
        self.assertEqual(self.req.calls[0][0], "deleteMessage")
        self.assertEqual(self.req.calls[0][1]["message_id"], message_id)
        self.assertEqual(self.screen()["text"], texts.confirm_import("客服B", "demo_kf_B_bot"))

    async def test_the_owner_is_told_if_the_message_could_not_be_deleted(self):
        self.req.errors["deleteMessage"] = "Bad Request: message can't be deleted"
        await self.says(OWNER, TOKEN_B)
        self.assertTrue(self.screen()["text"].startswith(texts.TOKEN_NOT_DELETED))

    async def test_cancel_throws_the_token_away(self):
        await self.says(OWNER, TOKEN_B)
        confirm = self.button(texts.BTN_CONFIRM)["callback_data"]
        await self.press_button(texts.BTN_CANCEL)
        self.assertEqual(self.screen()["text"], texts.CANCELLED)
        await self.press(OWNER, confirm)  # 取消之後再按舊的確認鈕
        self.assertEqual(self.screen()["text"], texts.PENDING_EXPIRED)
        self.assertEqual(botctl.slot_names(), [])

    async def test_an_unconfirmed_token_expires(self):
        await self.says(OWNER, TOKEN_B)
        self.now += manager.PENDING_SECONDS + 1
        await self.press_button(texts.BTN_CONFIRM)
        self.assertEqual(self.screen()["text"], texts.PENDING_EXPIRED)
        self.assertEqual(botctl.slot_names(), [])
        self.assertEqual(self.hub.pending, {})

    async def test_one_owner_cannot_confirm_what_another_owner_pasted(self):
        await self.says(OWNER, TOKEN_B)
        confirm = self.button(texts.BTN_CONFIRM)["callback_data"]
        await self.press(OWNER2, confirm)
        self.assertEqual(self.screen()["text"], texts.PENDING_EXPIRED)
        self.assertEqual(botctl.slot_names(), [])

    async def test_a_token_telegram_does_not_recognise_is_refused(self):
        await self.says(OWNER, "55555555:" + "X" * 35)
        self.assertEqual(self.names()[0], "deleteMessage")
        self.assertIn("不認得這把金鑰", self.screen()["text"])
        self.assertEqual(self.hub.pending, {})

    async def test_text_that_is_not_a_token_gets_a_hint_while_waiting_for_one(self):
        await self.press(OWNER, "m:paste")
        await self.says(OWNER, "我的金鑰是 12345")
        self.assertEqual(self.screen()["text"], texts.NOT_A_TOKEN)
        self.assertNotIn("deleteMessage", self.names())

    async def test_the_managers_own_token_cannot_be_imported(self):
        await self.says(OWNER, TOKEN_SELF)
        self.assertEqual(self.screen()["text"], texts.TOKEN_IS_MINE)
        self.assertEqual(self.hub.pending, {})

    async def test_warnings_are_shown_before_confirming(self):
        self.webhooks[TOKEN_B] = "other-system.example"
        self.known[TOKEN_B] = dict(ME_B, can_join_groups=False)
        await self.says(OWNER, TOKEN_B)
        text = self.screen()["text"]
        self.assertIn(texts.used_elsewhere("demo_kf_B_bot", "other-system.example"), text)
        self.assertIn(texts.cannot_join_groups("demo_kf_B_bot"), text)

    async def test_the_owner_is_told_when_the_bot_does_not_come_up(self):
        self.failed[SLOT_B] = ("金鑰同時被別的程式使用", 76)
        await self.add_bot()
        self.assertEqual(self.screen()["text"], texts.imported("客服B", "demo_kf_B_bot", "failed", "金鑰同時被別的程式使用"))

    async def test_a_slow_start_is_reported_honestly(self):
        self.slow.add(SLOT_B)
        await self.add_bot()
        self.assertIn("正在啟動中", self.screen()["text"])
        self.assertNotIn("已上線", self.screen()["text"])


class LimitTest(ManagerTestCase):
    MAX_BOTS = 1

    async def test_no_more_bots_than_the_limit(self):
        await self.add_bot(TOKEN_B)
        await self.says(OWNER, TOKEN_C)
        self.assertEqual(self.screen()["text"], texts.limit_reached(1))
        await self.feed(managed_bot_update(OWNER, ME_C))
        self.assertEqual(self.screen()["text"], texts.limit_reached(1))
        self.assertNotIn("getManagedBotToken", self.names())
        self.assertEqual(botctl.slot_names(), [SLOT_B])


class ReplaceTokenTest(ManagerTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.add_bot(TOKEN_B)

    async def test_pasting_a_token_of_a_bot_already_here_offers_to_update_it(self):
        await self.says(OWNER, TOKEN_B2)
        self.assertEqual(self.screen()["text"], texts.confirm_refresh("客服B", "demo_kf_B_bot"))
        await self.press_button(texts.BTN_CONFIRM)
        self.assertEqual(self.token_of(SLOT_B), TOKEN_B2)
        self.assertEqual(self.screen()["text"], texts.refreshed("客服B", "demo_kf_B_bot", "running", ""))
        self.assertEqual(self.audit_actions(), ["import_paste", "replace_token"])
        self.assertEqual(botctl.slot_names(), [SLOT_B], "還是同一個代號，沒有多出一隻")

    async def test_another_bot_can_take_over_the_slot_keeping_its_folder(self):
        # 原本那隻被停用了：換一隻頂上，綁定與黑名單（都在同一個資料夾裡）沿用
        (self.bots / SLOT_B / "data").mkdir()
        (self.bots / SLOT_B / "data" / "relay.db").write_text("綁定與黑名單", encoding="utf-8")
        await self.press(OWNER, f"m:bot:{SLOT_B}")
        await self.press_button(texts.BTN_REPLACE)
        self.assertEqual(self.screen()["text"], texts.ask_token_for("客服B", "demo_kf_B_bot"))

        await self.says(OWNER, TOKEN_C)
        self.assertEqual(self.screen()["text"], texts.confirm_swap("客服B", "demo_kf_B_bot", "客服C", "demo_kf_C_bot"))
        await self.press_button(texts.BTN_CONFIRM)

        self.assertEqual(botctl.slot_names(), [SLOT_B])
        self.assertEqual(self.token_of(SLOT_B), TOKEN_C)
        self.assertEqual(botctl.load_info(SLOT_B)["username"], "demo_kf_C_bot")
        self.assertTrue((self.bots / SLOT_B / "data" / "relay.db").exists())
        self.assertEqual(self.screen()["text"], texts.swapped("客服C", "demo_kf_C_bot", "running", ""))
        self.assertEqual(self.audit.recent(1)[0]["detail"], "@demo_kf_C_bot（取代 @demo_kf_B_bot）")

    async def test_a_bot_already_in_another_slot_cannot_be_used_as_a_replacement(self):
        await self.add_bot(TOKEN_C)
        await self.press(OWNER, f"m:rep:{SLOT_B}")
        await self.says(OWNER, TOKEN_C)
        self.assertEqual(self.screen()["text"], texts.in_other_slot("demo_kf_C_bot", "「客服C」（@demo_kf_C_bot）"))
        self.assertEqual(self.token_of(SLOT_B), TOKEN_B)


class ListAndDisableTest(ManagerTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.add_bot(TOKEN_B)
        await self.add_bot(TOKEN_C)

    async def test_the_list_shows_state_and_binding_of_every_bot(self):
        self.bindings[SLOT_B] = {"chat_title": "雙向管理客服系統", "topic_name": "客服 B", "thread_id": 9}
        self.failed[SLOT_C] = ("金鑰被 Telegram 拒絕", 77)
        await self.says(OWNER, "/bots")
        text = self.screen()["text"]
        self.assertIn("機器人清單（2／20）", text)
        self.assertIn("🟢 運行中｜員工：尚未配發｜話題：雙向管理客服系統 › 客服 B", text)
        self.assertIn("🔴 無法運作（金鑰被 Telegram 拒絕）｜員工：尚未配發｜尚未綁定話題", text)
        self.assertEqual(self.labels(), ["客服B", "客服C", texts.BTN_ADD, texts.BTN_MENU])

    async def test_a_bot_without_an_identity_file_is_shown_by_what_it_reports_itself(self):
        # 第一版放上主機的機器人沒有基本資料檔
        (self.bots / SLOT_B / "bot.json").unlink()
        self.reported[SLOT_B] = {"username": "demo_kf_B_bot", "name": "客服B"}
        await self.says(OWNER, "/bots")
        self.assertIn("「客服B」（@demo_kf_B_bot）", self.screen()["text"])
        self.assertIn("客服B", self.labels())

    async def test_detail_offers_the_right_actions(self):
        await self.press(OWNER, f"m:bot:{SLOT_B}")
        self.assertEqual(self.labels(), [texts.BTN_COPY_BIND, texts.BTN_ASSIGN, texts.BTN_REPLACE, texts.BTN_DISABLE, texts.BTN_BACK_LIST])
        self.assertIn("加入方式：貼上金鑰", self.screen()["text"])
        self.assertIn("/bind@demo_kf_B_bot", self.screen()["text"])

    async def test_disable_asks_first_then_can_be_undone(self):
        await self.press(OWNER, f"m:bot:{SLOT_B}")
        await self.press_button(texts.BTN_DISABLE)
        self.assertEqual(self.screen()["text"], texts.confirm_disable("客服B", "demo_kf_B_bot"))
        self.assertFalse(botctl.is_disabled(SLOT_B), "還沒確認")

        await self.press_button(texts.BTN_CONFIRM)
        self.assertTrue(botctl.is_disabled(SLOT_B))
        self.assertEqual(botctl.slot_names(include_disabled=False), [SLOT_C], "行程管理不會再開它")
        self.assertEqual(self.token_of(SLOT_B), TOKEN_B, "金鑰還在，沒有刪除")
        self.assertEqual(self.screen()["text"], texts.disabled("客服B", "demo_kf_B_bot"))

        await self.press(OWNER, f"m:bot:{SLOT_B}")
        self.assertIn("⏹ 已停用", self.screen()["text"])
        # 停用時也能產生配發連結：換員工時先停用、新員工按過「開始」再重新啟用
        self.assertEqual(self.labels(), [texts.BTN_COPY_BIND, texts.BTN_ASSIGN, texts.BTN_ENABLE, texts.BTN_BACK_LIST])
        await self.press_button(texts.BTN_ENABLE)
        self.assertFalse(botctl.is_disabled(SLOT_B))
        self.assertEqual(self.audit_actions()[-2:], ["disable", "enable"])

    async def test_a_button_for_a_bot_that_no_longer_exists_says_so(self):
        await self.press(OWNER, "m:off_ok:ghost")
        self.assertEqual(self.screen()["text"], texts.GONE)

    async def test_the_log_lists_what_was_done_and_by_whom(self):
        await self.says(OWNER, "/log")
        text = self.screen()["text"]
        self.assertEqual(text.count("貼上金鑰匯入"), 2)
        self.assertIn(f"業主 {OWNER['id']}", text)
        self.assertIn("@demo_kf_C_bot", text)


class ManagedBotTest(ManagerTestCase):
    """Telegram 的代管功能：業主一鍵建立，系統自己取得金鑰。"""

    async def create(self, creator: dict = OWNER, me: dict = ME_B, token: str = TOKEN_B) -> None:
        self.req.managed_tokens[me["id"]] = token
        await self.feed(managed_bot_update(creator, me))

    async def test_a_bot_created_by_an_owner_is_brought_online_automatically(self):
        self.req.access_restricted = True  # 新機器人若只開放給指定的人，用戶就用不了，要改成對所有人開放
        await self.create()

        self.assertEqual(self.names()[:3], ["getManagedBotToken", "getManagedBotAccessSettings", "setManagedBotAccessSettings"])
        opened = dict(self.req.calls[2][1])
        self.assertEqual((opened["user_id"], opened["is_access_restricted"]), (ME_B["id"], False))
        self.assertEqual(self.token_of(SLOT_B), TOKEN_B)
        info = botctl.load_info(SLOT_B)
        self.assertEqual((info["source"], info["added_by"]), ("managed", OWNER["id"]))
        message = self.screen()
        self.assertEqual(message["chat_id"], OWNER["id"])
        self.assertEqual(message["text"], texts.imported("客服B", "demo_kf_B_bot", "running", ""))
        self.assertEqual(self.audit_actions(), ["import_managed"])

    async def test_a_bot_created_by_anyone_else_is_ignored_and_its_token_never_fetched(self):
        # 建立用的連結任何人都打得開
        await self.create(creator=ALICE)
        self.assertEqual(self.names(), [])
        self.assertEqual(botctl.slot_names(), [])

    async def test_a_repeated_notice_changes_nothing(self):
        await self.create()
        await self.create()
        self.assertEqual(self.names(), ["getManagedBotToken"])
        self.assertEqual(self.audit_actions(), ["import_managed"])

    async def test_a_token_changed_on_telegrams_side_is_picked_up(self):
        await self.create()
        await self.create(token=TOKEN_B2)  # 例如業主在 @BotFather 重新產生了金鑰
        self.assertEqual(self.token_of(SLOT_B), TOKEN_B2)
        self.assertEqual(self.audit_actions(), ["import_managed", "token_refreshed"])
        told = sorted(p["chat_id"] for p in self.req.calls if p[0] == "sendMessage" for p in [p[1]])
        self.assertEqual(told, sorted(OWNERS), "每一位業主都要知道")
        self.assertEqual(self.screen()["text"], texts.auto_refreshed("客服B", "demo_kf_B_bot"))

    async def test_regenerating_stops_the_bot_before_the_old_token_dies(self):
        await self.create()
        await self.press(OWNER, f"m:bot:{SLOT_B}")
        self.assertIn(texts.BTN_REGEN, self.labels())
        await self.press_button(texts.BTN_REGEN)
        self.assertEqual(self.screen()["text"], texts.confirm_regen("客服B", "demo_kf_B_bot"))

        seen = []
        original = self.req.do_request

        async def spy(url, method, request_data=None, *args, **kwargs):
            if url.endswith("/replaceManagedBotToken"):
                seen.append(botctl.is_disabled(SLOT_B))
            return await original(url, method, request_data, *args, **kwargs)

        with mock.patch.object(self.req, "do_request", side_effect=spy):
            await self.press_button(texts.BTN_CONFIRM)
        self.assertEqual(seen, [True], "重新產生的那一刻，機器人必須已經被要求停下來")
        self.assertFalse(botctl.is_disabled(SLOT_B), "換好之後要恢復")
        self.assertEqual(self.token_of(SLOT_B), f"{ME_B['id']}:" + "R" * 35)
        self.assertEqual(self.audit_actions()[-1], "regenerate_token")
        self.assertEqual(self.screen()["text"], texts.refreshed("客服B", "demo_kf_B_bot", "running", ""))

    async def test_a_failed_regeneration_leaves_the_bot_running_as_before(self):
        await self.create()
        self.req.errors["replaceManagedBotToken"] = "Bad Request: BOT_NOT_MANAGED"
        await self.press(OWNER, f"m:regen_ok:{SLOT_B}")
        self.assertFalse(botctl.is_disabled(SLOT_B))
        self.assertEqual(self.token_of(SLOT_B), TOKEN_B)
        self.assertEqual(self.screen()["text"], texts.action_failed(texts.REGEN_FAILED))

    async def test_pasted_bots_are_not_offered_regeneration(self):
        await self.add_bot(TOKEN_C)
        await self.press(OWNER, f"m:bot:{SLOT_C}")
        self.assertNotIn(texts.BTN_REGEN, self.labels())


class WatchTest(ManagerTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.add_bot(TOKEN_B)
        self.req.calls.clear()

    async def check(self) -> None:
        self.req.calls.clear()
        await manager.check_bots(self.app)

    async def test_owners_are_told_once_when_a_bot_stops_working(self):
        await self.check()
        self.assertEqual(self.names(), [], "一切正常時不打擾業主")

        self.failed[SLOT_B] = ("金鑰被 Telegram 拒絕", 77)
        await self.check()
        alerts = [p for name, p in self.req.calls if name == "sendMessage"]
        self.assertEqual(sorted(p["chat_id"] for p in alerts), sorted(OWNERS))
        self.assertEqual(alerts[0]["text"], texts.alert_failed("客服B", "demo_kf_B_bot", "金鑰被 Telegram 拒絕"))
        self.assertEqual(self.audit_actions()[-1], "alert_failed")

        await self.check()
        self.assertEqual(self.names(), [], "同一次故障只通知一次")

        del self.failed[SLOT_B]
        await self.check()
        self.failed[SLOT_B] = ("金鑰被 Telegram 拒絕", 77)
        await self.check()
        self.assertEqual(len(self.names()), len(OWNERS), "恢復之後又壞掉，要再通知")

    async def test_a_disabled_bot_raises_no_alarm(self):
        self.failed[SLOT_B] = ("金鑰被 Telegram 拒絕", 77)
        botctl.set_disabled(SLOT_B, True)
        await self.check()
        self.assertEqual(self.names(), [])

    async def test_a_managed_bot_gets_its_new_token_fetched_before_anyone_is_alarmed(self):
        self.req.managed_tokens[ME_C["id"]] = TOKEN_C
        await self.feed(managed_bot_update(OWNER, ME_C))
        self.failed[SLOT_C] = ("金鑰被 Telegram 拒絕", 77)
        self.req.managed_tokens[ME_C["id"]] = "33333333:" + "Q" * 35  # 金鑰其實只是在 Telegram 端換過

        await self.check()
        self.assertEqual(self.token_of(SLOT_C), "33333333:" + "Q" * 35)
        self.assertNotIn("alert_failed", self.audit_actions())
        self.assertEqual(self.screen()["text"], texts.auto_refreshed("客服C", "demo_kf_C_bot"))


class StartupTest(ManagerTestCase):
    async def test_startup_sets_the_owners_command_menu_and_marks_itself_ready(self):
        self.req.errors["setMyCommands"] = lambda params: "Bad Request: chat not found" if params["scope"]["chat_id"] == OWNER2["id"] else None
        await manager._post_init(self.app)
        await manager._post_stop(self.app)

        scopes = [p["scope"] for name, p in self.req.calls if name == "setMyCommands"]
        self.assertEqual(scopes, [{"type": "chat", "chat_id": owner} for owner in sorted(OWNERS)])
        state = json.loads((self.manager_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual((state["username"], state["owners"], state["can_manage_bots"]), (BOT["username"], 2, False))
        self.assertTrue(any("已就緒" in line for line in self.records.lines))
        self.assertTrue(any("還沒按過開始" in line for line in self.records.lines), "業主還沒按開始不影響啟動")

    def test_status_reports_whether_it_has_connected(self):
        with self.assertRaises(SystemExit) as caught, mock.patch("sys.stderr"):
            manager.main(["--status"])
        self.assertEqual(caught.exception.code, 1)
        botctl.write_secret(self.manager_dir / "state.json", json.dumps({"username": "x_bot", "owners": 1}))
        with mock.patch("builtins.print") as printed:
            manager.main(["--status"])
        self.assertIn("已就緒", printed.call_args.args[0])

    def test_production_wiring_uses_the_managers_own_guard_rules(self):
        from guard import GuardedRequest

        cfg = self.hub.cfg
        audit = AuditLog(":memory:")
        self.addCleanup(audit.close)
        app = manager.build_application(cfg, audit)
        self.assertIsInstance(app.bot.request, GuardedRequest)
        self.assertIn("managed_bot", manager.ALLOWED_UPDATES)
        with self.assertRaises(Exception):
            app.bot.request._check("sendMessage", {"chat_id": ALICE["id"], "text": "hi"})
        app.bot.request._check("sendMessage", {"chat_id": OWNER["id"], "text": "hi"})


if __name__ == "__main__":
    unittest.main()
