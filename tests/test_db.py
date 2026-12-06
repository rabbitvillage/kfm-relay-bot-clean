"""資料庫測試：配發給員工、綁定、用戶（客戶）狀態、黑名單、訊息對應表。"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from db import AUDIT_ACTIONS, DB, IN, NOTE, OUT, AuditLog

GROUP, TOPIC = -100_1111111111, 7


class DBTest(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.addCleanup(self.db.close)

    def bind(self, chat_id: int = GROUP, thread_id: int = TOPIC, code_hash: str = "h1") -> None:
        self.db.set_binding(chat_id, thread_id, "後台群組", "客服 A", 900, code_hash, 1000)

    # ---------- 綁定 ----------

    def test_binding_is_a_single_record_that_can_be_replaced(self):
        self.assertIsNone(self.db.get_binding())
        self.bind()
        self.bind(thread_id=9, code_hash="h2")
        binding = self.db.get_binding()
        self.assertEqual((binding.chat_id, binding.thread_id, binding.code_hash), (GROUP, 9, "h2"))
        self.assertEqual((binding.chat_title, binding.topic_name, binding.bound_by, binding.bound_at), ("後台群組", "客服 A", 900, 1000))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM binding").fetchone()[0], 1)

    def test_binding_must_point_at_a_group(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.bind(chat_id=1234)  # 正數是用戶私訊，不能當後台
        self.assertIsNone(self.db.get_binding(), "失敗的綁定不能留下半套資料")

    def test_rebinding_keeps_the_cards_because_they_live_in_the_employees_chat(self):
        self.db.see_user(100, "小明", "ming", 1)
        self.db.set_card(100, 55)
        self.bind()
        self.bind(thread_id=9, code_hash="h2")
        self.db.clear_binding()
        self.assertFalse(self.db.needs_card(100), "小卡貼在員工私訊，和綁定在哪裡無關")

    def test_a_bind_code_stays_used_even_after_unbinding(self):
        self.assertFalse(self.db.code_was_used("h1"))
        self.bind(code_hash="h1")
        self.assertTrue(self.db.code_was_used("h1"))

        self.db.clear_binding()
        self.assertIsNone(self.db.get_binding())
        self.assertTrue(self.db.code_was_used("h1"), "解除綁定之後，同一組碼也不能再用")
        self.assertFalse(self.db.code_was_used("h2"))

    def test_a_binding_made_before_this_rule_still_counts_its_code_as_used(self):
        # 第一版的資料庫只把用過的碼記在綁定那一列
        self.bind(code_hash="old")
        self.db.conn.execute("DELETE FROM meta WHERE key = 'used_code_hash'")
        self.assertTrue(self.db.code_was_used("old"))

    def test_binding_without_a_code_records_no_used_code(self):
        self.bind(code_hash="")
        self.assertEqual(self.db.get_meta("used_code_hash"), "")

    # ---------- 員工 ----------

    def test_an_assign_code_makes_someone_the_employee_only_once(self):
        self.assertIsNone(self.db.get_employee())
        self.assertTrue(self.db.assign_employee(800, "員工小李", "li_staff", "a1", 1000))
        employee = self.db.get_employee()
        self.assertEqual((employee.user_id, employee.name, employee.username, employee.assigned_at), (800, "員工小李", "li_staff", 1000))
        self.assertFalse(self.db.assign_employee(801, "員工小王", None, "a1", 2000), "同一組配對碼只能用一次")
        self.assertEqual(self.db.get_employee().user_id, 800)

    def test_a_new_employee_replaces_the_old_one_and_every_user_gets_a_new_card(self):
        self.db.assign_employee(800, "員工小李", "li_staff", "a1", 1000)
        self.db.see_user(100, "小明", "ming", 1)
        self.db.set_card(100, 55)
        self.assertTrue(self.db.assign_employee(801, "員工小王", None, "a2", 2000))
        self.assertEqual(self.db.get_employee().user_id, 801)
        self.assertTrue(self.db.is_former_employee(800))
        self.assertFalse(self.db.is_former_employee(801))
        self.assertTrue(self.db.needs_card(100), "新員工那邊沒有看過這位客戶")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM employee").fetchone()[0], 1)

        self.assertTrue(self.db.assign_employee(800, "員工小李", "li_staff", "a3", 3000), "以前的員工可以再被配發回來")
        self.assertFalse(self.db.is_former_employee(800))
        self.assertTrue(self.db.is_former_employee(801))

    def test_the_employee_table_only_takes_a_person(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.assign_employee(-1001, "群組", None, "a1", 1000)
        self.assertIsNone(self.db.get_employee(), "失敗的配發不能留下半套資料")
        self.assertTrue(self.db.assign_employee(800, "員工小李", None, "a1", 1000), "失敗那一次沒有把碼用掉")

    # ---------- 用戶與黑名單 ----------

    def test_seeing_a_user_again_updates_the_name_but_keeps_their_state(self):
        self.db.see_user(100, "小明", "ming", 10)
        self.db.mark_verified(100, 20)
        self.db.block(100, 900, 30)
        self.db.see_user(100, "王小明", None, 99)
        row = self.db.get_user(100)
        self.assertEqual((row["name"], row["username"], row["first_seen"]), ("王小明", None, 10))
        self.assertTrue(self.db.is_verified(100))
        self.assertTrue(self.db.is_blocked(100))

    def test_unknown_user_is_neither_verified_nor_blocked_and_needs_a_card(self):
        self.assertFalse(self.db.is_verified(1))
        self.assertFalse(self.db.is_blocked(1))
        self.assertTrue(self.db.needs_card(1))
        self.assertIsNone(self.db.get_user(1))

    def test_block_and_unblock_report_whether_anything_changed(self):
        self.db.see_user(100, "小明", "ming", 1)
        self.assertTrue(self.db.block(100, 900, 50))
        self.assertFalse(self.db.block(100, 901, 60), "已經在黑名單內")
        self.assertEqual(self.db.blocklist()[0]["blocked_by"], 900, "保留第一次封鎖的紀錄")
        self.assertTrue(self.db.unblock(100))
        self.assertFalse(self.db.unblock(100))
        self.assertEqual(self.db.blocklist(), [])

    def test_blocking_by_id_works_for_a_user_never_seen_before(self):
        self.assertTrue(self.db.block(777, 900, 50))
        self.assertTrue(self.db.is_blocked(777))

    def test_blocklist_is_newest_first(self):
        for user_id, when in ((1, 10), (2, 30), (3, 20)):
            self.db.block(user_id, 900, when)
        self.assertEqual([row["user_id"] for row in self.db.blocklist()], [2, 3, 1])

    # ---------- 訊息對應表 ----------

    def test_mapping_records_which_user_a_topic_message_belongs_to(self):
        self.db.add_mapping(GROUP, 50, 100, 7, IN, 1, bot_id=4242)
        self.db.add_mapping(GROUP, 51, 100, None, NOTE, 1, bot_id=4242)
        self.db.add_mapping(GROUP, 52, 100, 8, OUT, 2, bot_id=4242)
        row = self.db.find_mapping(GROUP, 50)
        self.assertEqual((row["user_id"], row["user_message_id"], row["direction"], row["bot_id"]), (100, 7, IN, 4242))
        self.assertIsNone(self.db.find_mapping(GROUP, 999))
        self.assertIsNone(self.db.find_mapping(-100_2222222222, 50), "同一個編號在別的群組是另一則訊息")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.add_mapping(GROUP, 53, 100, 9, "sideways", 3)

    def test_latest_inbound_finds_the_newest_copy_of_a_users_message(self):
        self.db.add_mapping(GROUP, 50, 100, 7, IN, 1)
        self.db.add_mapping(GROUP, 60, 100, 7, IN, 5)  # 用戶修改後重新轉發的那一則
        self.db.add_mapping(GROUP, 61, 100, 7, OUT, 9)  # 方向不同的不算
        self.assertEqual(self.db.latest_inbound(100, 7)["staff_message_id"], 60)
        self.assertIsNone(self.db.latest_inbound(100, 8))
        self.assertIsNone(self.db.latest_inbound(200, 7))

    def test_only_the_transcript_table_has_a_column_for_message_content(self):
        tables = [row["name"] for row in self.db.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        self.assertGreaterEqual(len(tables), 5)
        holders = {
            table
            for table in tables
            for row in self.db.conn.execute(f"PRAGMA table_info({table})")
            if row["name"] in {"text", "content", "body", "caption", "message"}
        }
        self.assertEqual(holders, {"transcript"}, "訊息內容只能存在對話紀錄這一張表")

    # ---------- 對話紀錄：發現已刪除 ----------

    def say(self, message_id: int, text: str, now: int, event: str = "new") -> None:
        self.db.add_transcript(
            user_id=100, direction=IN, event=event, chat_id=100, message_id=message_id, sender_id=100,
            sender_name="小明", kind="文字", text=text, media_note=None, delivered=True, now=now,
        )

    def test_a_deletion_copies_the_last_known_content_and_is_recorded_once(self):
        self.say(7, "明天見", 10)
        self.say(7, "後天見", 20, event="edit")
        self.assertFalse(self.db.is_marked_deleted(100, 7))
        deletion = dict(chat_id=100, message_id=7, user_id=100, direction=IN, via="reply")
        self.assertTrue(self.db.add_deletion(**deletion, now=30))
        self.assertFalse(self.db.add_deletion(**deletion, now=40), "同一則只記一次")
        self.assertTrue(self.db.is_marked_deleted(100, 7))
        rows = [dict(row) for row in self.db.conn.execute("SELECT * FROM transcript ORDER BY id")]
        self.assertEqual([row["event"] for row in rows], ["new", "edit", "delete"])
        last = rows[-1]
        self.assertEqual((last["at"], last["text"], last["sender_name"], last["via"], last["last_seen"]), (30, "後天見", "小明", "reply", 20))

    def test_a_deletion_of_a_message_with_no_record_is_still_noted(self):
        self.assertTrue(self.db.add_deletion(chat_id=100, message_id=9, user_id=100, direction=IN, via="reply", now=30))
        row = self.db.conn.execute("SELECT * FROM transcript").fetchone()
        self.assertEqual((row["kind"], row["text"], row["last_seen"]), ("（沒有紀錄）", None, None))

    def test_only_known_ways_of_noticing_a_deletion_are_accepted(self):
        with self.assertRaises(ValueError):
            self.db.add_deletion(chat_id=100, message_id=7, user_id=100, direction=IN, via="guess", now=30)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM transcript").fetchone()[0], 0)

    # ---------- 其他 ----------

    def test_meta_values_can_be_read_and_overwritten(self):
        self.assertEqual(self.db.get_meta("bot_id", "無"), "無")
        self.db.set_meta("bot_id", "1")
        self.db.set_meta("bot_id", "2")
        self.assertEqual(self.db.get_meta("bot_id"), "2")

    def test_a_failed_transaction_changes_nothing(self):
        self.db.see_user(100, "小明", "ming", 1)
        with self.assertRaises(RuntimeError), self.db.tx() as conn:
            conn.execute("UPDATE users SET name = '改了'")
            raise RuntimeError("中途出錯")
        self.assertEqual(self.db.get_user(100)["name"], "小明")


class AuditLogTest(unittest.TestCase):
    def setUp(self):
        self.audit = AuditLog(":memory:")
        self.addCleanup(self.audit.close)

    def test_records_come_back_newest_first(self):
        self.audit.record("import_paste", actor_id=297, slot="agent-b", bot_id=2, detail="@b_bot", now=10)
        self.audit.record("disable", actor_id=297, slot="agent-b", bot_id=2, detail="@b_bot", now=20)
        self.audit.record("alert_failed", actor_id=None, slot="agent-b", bot_id=2, detail="@b_bot：金鑰被拒", now=30)
        rows = self.audit.recent(2)
        self.assertEqual([row["action"] for row in rows], ["alert_failed", "disable"])
        self.assertIsNone(rows[0]["actor_id"], "系統自動做的沒有操作者")

    def test_a_token_can_never_be_written_into_the_log(self):
        with self.assertRaisesRegex(ValueError, "不可以包含金鑰"):
            self.audit.record(
                "import_paste", actor_id=297, slot="agent-b", bot_id=2, detail="金鑰 12345678:" + "A" * 35, now=10
            )
        self.assertEqual(self.audit.recent(), [])

    def test_only_known_actions_are_accepted_and_each_has_a_readable_name(self):
        with self.assertRaises(ValueError):
            self.audit.record("something_else", actor_id=1, slot=None, bot_id=None, detail="", now=1)
        self.assertTrue(all(AUDIT_ACTIONS.values()))


class FileDBTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = str(Path(folder.name) / "data" / "relay.db")

    def test_data_survives_reopening_and_the_folder_is_created(self):
        first = DB(self.path)
        first.set_binding(GROUP, TOPIC, "後台群組", "客服 A", 900, "h1", 1000)
        first.block(100, 900, 5)
        first.add_mapping(GROUP, 50, 100, 7, IN, 1)
        first.close()

        second = DB(self.path)
        self.addCleanup(second.close)
        self.assertEqual(second.get_binding().thread_id, TOPIC)
        self.assertTrue(second.is_blocked(100))
        self.assertEqual(second.find_mapping(GROUP, 50)["user_id"], 100)

    def test_an_older_database_gains_the_newer_column_on_open(self):
        Path(self.path).parent.mkdir(parents=True)
        old = sqlite3.connect(self.path)
        old.execute(
            "CREATE TABLE message_mapping (staff_chat_id INTEGER NOT NULL, staff_message_id INTEGER NOT NULL,"
            " user_id INTEGER NOT NULL, user_message_id INTEGER, direction TEXT NOT NULL, created_at INTEGER NOT NULL,"
            " PRIMARY KEY (staff_chat_id, staff_message_id))"
        )
        old.execute("INSERT INTO message_mapping VALUES (?, 50, 100, 7, 'in', 1)", (GROUP,))
        old.commit()
        old.close()

        db = DB(self.path)
        self.addCleanup(db.close)
        self.assertIsNone(db.find_mapping(GROUP, 50)["bot_id"], "舊紀錄補上欄位後是空值")
        db.add_mapping(GROUP, 51, 100, 8, IN, 2, bot_id=4242)
        self.assertEqual(db.find_mapping(GROUP, 51)["bot_id"], 4242)


if __name__ == "__main__":
    unittest.main()
