"""唯讀查詢工具測試：每個查詢都跑得動、結果正確，而且真的改不了資料。"""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

import os
from unittest import mock

import query
from db import DB, IN, NOTE, OUT, AuditLog

TZ = ZoneInfo("Asia/Taipei")
GROUP = -100_1111111111
DAY1 = 1_760_000_000  # 2025-10-09 16:53:20（台北時間）


class QueryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = str(self.root / "bots" / "agent-a" / "data" / "relay.db")
        db = DB(self.path)
        db.set_binding(GROUP, 7, "雙向管理客服系統", "客服 A", 900, "h", DAY1)
        db.set_meta("bot_id", "4242")
        db.set_meta("bot_username", "relay_test_bot")
        db.see_user(100, "小明", "ming", DAY1)
        db.mark_verified(100, DAY1 + 5)
        db.see_user(200, "小華", None, DAY1 + 10)
        db.see_user(300, "小美", "mei", DAY1 + 20)
        db.mark_verified(300, DAY1 + 25)
        db.block(300, 900, DAY1 + 30)
        # 小明：來訊 → 員工回覆 → 又來訊（等待回覆中）
        db.add_mapping(GROUP, 50, 100, None, NOTE, DAY1, 4242)
        db.add_mapping(GROUP, 51, 100, 7, IN, DAY1 + 60, 4242)
        db.add_mapping(GROUP, 52, 100, 8, OUT, DAY1 + 120, 4242)
        db.add_mapping(GROUP, 53, 100, 9, IN, DAY1 + 180, 4242)
        # 小美：來訊後被封鎖，不算待回覆
        db.add_mapping(GROUP, 54, 300, 3, IN, DAY1 + 200, 4242)
        db.close()

    def ask(self, name: str, *args: str) -> tuple[list[str], list[list]]:
        conn = query.connect(self.path)
        self.addCleanup(conn.close)
        return query.run(conn, query.QUERIES[name][2], list(args), TZ)

    def test_pending_mirror_copies_and_why_they_are_stuck(self):
        headers, rows = self.ask("待送副本")
        self.assertEqual(headers, ["待送筆數", "最早排進來的時間", "最多失敗次數", "最前面那一筆的問題"])
        self.assertEqual(rows[0][0], 0)
        db = DB(self.path)
        first = db.add_mirror_job("in", 100, DAY1, source=(100, 7))
        db.add_mirror_job("out", 100, DAY1 + 60, source=(800, 9))
        db.note_mirror_error(first, "Forbidden: bot was kicked from the supergroup chat")
        db.close()
        (row,) = self.ask("待送副本")[1]
        self.assertEqual((row[0], row[2]), (2, 0))
        self.assertIn("kicked", row[3])

    def test_who_the_employee_is_and_who_used_to_be(self):
        self.assertEqual(self.ask("員工")[1], [], "還沒配發")
        db = DB(self.path)
        db.assign_employee(800, "員工小李", "li_staff", "a1", DAY1)
        db.assign_employee(801, "員工小王", None, "a2", DAY1 + 3600)
        db.close()
        headers, rows = self.ask("員工")
        self.assertEqual(headers, ["員工ID", "名稱", "帳號", "配發時間"])
        self.assertEqual([row[:3] for row in rows], [[801, "員工小王", ""]], "沒有帳號顯示成空白")
        _, former = self.ask("以前的員工")
        self.assertEqual([row[:2] for row in former], [[800, "員工小李"]])

    def test_binding_status(self):
        headers, rows = self.ask("綁定狀態")
        self.assertEqual(headers, ["監督群組", "群組ID", "話題", "話題編號", "綁定者ID", "綁定時間"])
        self.assertEqual(rows, [["雙向管理客服系統", GROUP, "客服 A", 7, 900, "2025-10-09 16:53:20"]])

    def test_which_bot_uses_this_database(self):
        self.assertEqual(self.ask("機器人")[1], [["bot_id", "4242"], ["bot_username", "relay_test_bot"]])

    def test_recent_users_show_verification_and_block_state(self):
        _, rows = self.ask("最近客戶")
        self.assertEqual([row[0] for row in rows], [300, 200, 100])
        self.assertEqual(rows[0][-2:], ["是", "是"])
        self.assertEqual(rows[1][-2:], ["否", "否"])
        self.assertEqual(rows[1][2], "", "沒有帳號的顯示為空白")

    def test_waiting_users_are_those_whose_last_message_has_no_reply_yet(self):
        _, rows = self.ask("待回覆客戶")
        self.assertEqual([row[0] for row in rows], [100], "被封鎖的小美不列入")
        self.assertEqual(rows[0][3:], ["2025-10-09 16:56:20", "2025-10-09 16:55:20"])

    def test_daily_volume_counts_both_directions(self):
        headers, rows = self.ask("每日訊息量")
        self.assertEqual(headers, ["日期", "客戶來訊", "員工回覆", "客戶數"])
        self.assertEqual(rows, [["2025-10-09", 3, 1, 2]])

    def test_blocklist_and_unverified_users(self):
        self.assertEqual([row[0] for row in self.ask("黑名單")[1]], [300])
        self.assertEqual([row[0] for row in self.ask("未驗證客戶")[1]], [200])

    def test_one_user_and_their_relay_history(self):
        _, rows = self.ask("查客戶", "100")
        self.assertEqual(rows[0][:3], [100, "小明", "ming"])
        _, history = self.ask("客戶訊息紀錄", "100")
        self.assertEqual([row[0] for row in history], ["客戶來訊", "員工回覆", "客戶來訊", "機器人註記"])

    def test_conversation_content_and_noticed_deletions(self):
        db = DB(self.path)
        ming = dict(user_id=100, chat_id=100, sender_id=100, sender_name="小明", kind="文字", media_note=None, delivered=True)
        db.add_transcript(direction=IN, event="new", message_id=7, text="明天見", now=DAY1 + 60, **ming)
        db.add_transcript(direction=IN, event="edit", message_id=7, text="後天見", now=DAY1 + 90, **ming)
        db.add_transcript(  # 員工在自己的私訊裡回覆（員工的編號 800）
            user_id=100, direction=OUT, event="new", chat_id=800, message_id=52, sender_id=800, sender_name="客服甲",
            kind="文字", text="好的", media_note=None, delivered=True, now=DAY1 + 120,
        )
        db.add_transcript(  # 業主從監督群組插話
            user_id=100, direction=OUT, event="new", chat_id=GROUP, message_id=60, sender_id=297, sender_name="業主",
            kind="文字", text="我是主管", media_note=None, delivered=True, now=DAY1 + 150,
        )
        db.add_deletion(chat_id=100, message_id=7, user_id=100, direction=IN, via="reply", now=DAY1 + 180)
        db.close()

        headers, rows = self.ask("客戶對話內容", "100")
        self.assertEqual(headers, ["時間", "誰說的", "事件", "種類", "內容", "媒體註記", "已送達"])
        self.assertEqual([(row[1], row[2], row[4]) for row in rows], [
            ("客戶", "發現已刪除", "後天見"), ("業主插話 業主", "", "我是主管"), ("員工 客服甲", "", "好的"),
            ("客戶", "修改", "後天見"), ("客戶", "", "明天見"),
        ])
        headers, daily = self.ask("每日對話則數")
        self.assertEqual(headers, ["日期", "筆數", "新訊息", "修改", "發現已刪除", "未送達"])
        self.assertEqual(daily, [["2025-10-09", 5, 3, 1, 1, 0]])
        _, deleted = self.ask("已刪除的訊息")
        self.assertEqual(deleted, [["2025-10-09 16:56:20", 100, "小明", "客戶", "文字", "後天見", "2025-10-09 16:54:50"]])

    def test_every_listed_query_runs(self):
        for name, (_, params, _) in query.QUERIES.items():
            with self.subTest(name):
                self.ask(name, *["100"] * len(params))

    def test_the_database_cannot_be_changed_through_this_tool(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaisesRegex(SystemExit, "查詢失敗"):
            query.main(["--db", self.path, "--sql", "DELETE FROM users"])
        check = DB(self.path)
        self.addCleanup(check.close)
        self.assertIsNotNone(check.get_user(100))

    def test_main_prints_a_table_and_explains_mistakes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(query.main(["--db", self.path, "黑名單"]), 0)
            self.assertEqual(query.main([]), 0)
        self.assertIn("小美", out.getvalue())
        self.assertIn("（共 1 筆）", out.getvalue())
        self.assertIn("客服機器人的資料", out.getvalue())
        self.assertIn("管理機器人的資料", out.getvalue())
        with self.assertRaisesRegex(SystemExit, "沒有「不存在」這個查詢"):
            query.main(["--db", self.path, "不存在"])
        with self.assertRaisesRegex(SystemExit, "需要參數：客戶ID"):
            query.main(["--db", self.path, "查客戶"])
        with self.assertRaisesRegex(SystemExit, "找不到資料庫檔案"):
            query.main(["--db", str(self.root / "沒有.db"), "黑名單"])

    def test_manager_queries_show_who_did_what(self):
        manager_dir = self.root / "manager"
        audit = AuditLog(str(manager_dir / "data" / "manager.db"))
        audit.record("import_paste", actor_id=297, slot="agent-b", bot_id=2, detail="@b_bot", now=DAY1)
        audit.record("alert_failed", actor_id=None, slot="agent-b", bot_id=2, detail="@b_bot：金鑰被 Telegram 拒絕", now=DAY1 + 60)
        audit.record("disable", actor_id=297, slot="agent-c", bot_id=3, detail="@c_bot", now=DAY1 + 120)
        audit.close()

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"MANAGER_DIR": str(manager_dir)}), contextlib.redirect_stdout(out):
            self.assertEqual(query.main(["--manager", "操作紀錄"]), 0)
            self.assertEqual(query.main(["--manager", "機器人操作紀錄", "agent-b"]), 0)
        text = out.getvalue()
        self.assertIn("2025-10-09 16:53:20  297     貼上金鑰匯入", text)
        self.assertIn("系統    偵測到金鑰失效", text)
        self.assertIn("（共 3 筆）", text)
        self.assertIn("（共 2 筆）", text)
        with mock.patch.dict(os.environ, {"MANAGER_DIR": str(manager_dir)}), self.assertRaisesRegex(SystemExit, "沒有「綁定狀態」這個查詢"):
            query.main(["--manager", "綁定狀態"])

    def test_which_database_is_chosen(self):
        bots = self.root / "bots"
        expected = str(bots / "agent-a" / "data" / "relay.db")
        self.assertEqual(query.resolve_db_path(["--db", "x.db", "黑名單"], {}, bots), "x.db")
        self.assertEqual(query.resolve_db_path(["--bot", "agent-a", "黑名單"], {}, bots), expected)
        self.assertEqual(query.resolve_db_path(["黑名單"], {"BOT_DIR": "/app/slot"}, bots), "/app/slot/data/relay.db")
        self.assertEqual(query.resolve_db_path(["黑名單"], {}, bots), expected, "本機只有一隻時不必指定")

        (bots / "agent-b").mkdir()
        with self.assertRaisesRegex(SystemExit, "請用 --bot 代號.*agent-a、agent-b"):
            query.resolve_db_path(["黑名單"], {}, bots)
        args = ["--bot", "agent-a", "查客戶", "100"]
        query.resolve_db_path(args, {}, bots)
        self.assertEqual(args, ["查客戶", "100"], "選項被取走後，剩下的才是查詢名稱與參數")


if __name__ == "__main__":
    unittest.main()
