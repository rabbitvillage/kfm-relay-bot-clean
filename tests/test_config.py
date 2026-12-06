"""設定讀取測試：金鑰檔、綁定碼、共用設定，以及明顯的設定錯誤要在啟動時就擋下。"""
import os
import tempfile
import unittest
from pathlib import Path

import botctl
import config
import texts

TOKEN = "12345678:" + "A" * 35  # 執行時才組出來的假金鑰（直接寫在檔案裡會被機密掃描抓到）


class ConfigTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.bot_dir = self.root / "bots" / "agent-a"
        self.bot_dir.mkdir(parents=True)
        self.shared = self.root / "shared.env"

    def write_token(self, content: str = TOKEN, mode: int = 0o600) -> None:
        path = self.bot_dir / "token"
        path.write_text(content + "\n", encoding="utf-8")
        os.chmod(path, mode)

    def load(self, **environ) -> config.Config:
        return config.load(self.bot_dir, self.shared, environ)

    def test_a_token_file_is_all_that_is_needed(self):
        self.write_token()
        cfg = self.load()
        self.assertEqual(cfg.bot_token, TOKEN)
        self.assertEqual(cfg.bot_id, 12345678)
        self.assertEqual(cfg.bind_code, "")
        self.assertEqual(cfg.db_path, str(self.bot_dir / "data" / "relay.db"))
        self.assertEqual(cfg.welcome_text, texts.DEFAULT_WELCOME)
        self.assertEqual((cfg.verify_enabled, cfg.flood_max_messages, cfg.flood_window_seconds), (True, 10, 60))
        self.assertIsNone(cfg.staff_chat_id)
        self.assertEqual(str(cfg.tz), "Asia/Taipei")
        self.assertFalse(cfg.owner_reply_enabled, "業主插話預設關閉")
        self.assertEqual(cfg.assign_path, str(self.bot_dir / "assign_code"))

    def test_missing_or_malformed_token_is_reported_without_echoing_it(self):
        with self.assertRaisesRegex(config.ConfigError, "找不到金鑰檔"):
            self.load()
        self.write_token("這不是金鑰 hunter2")
        with self.assertRaises(config.ConfigError) as caught:
            self.load()
        self.assertIn("不是有效的機器人金鑰格式", str(caught.exception))
        self.assertNotIn("hunter2", str(caught.exception))

    def test_token_is_never_taken_from_the_environment(self):
        with self.assertRaisesRegex(config.ConfigError, "找不到金鑰檔"):
            self.load(BOT_TOKEN=TOKEN)

    def test_secrets_do_not_show_up_when_the_config_is_printed(self):
        self.write_token()
        (self.bot_dir / "bind_code").write_text("ABCD-EFGH-JKMN\n", encoding="utf-8")
        shown = repr(self.load())
        self.assertNotIn(TOKEN, shown)
        self.assertNotIn("A" * 35, shown)
        self.assertNotIn("ABCDEFGHJKMN", shown)

    def test_bind_code_is_normalised(self):
        self.write_token()
        (self.bot_dir / "bind_code").write_text(" abcd-efgh-jkmn \n", encoding="utf-8")
        self.assertEqual(self.load().bind_code, "ABCDEFGHJKMN")
        self.assertEqual(config.code_hash("abcd efgh jkmn"), config.code_hash("ABCD-EFGH-JKMN"))
        self.assertNotEqual(config.code_hash("ABCD-EFGH-JKMN"), config.code_hash("ABCD-EFGH-JKMP"))

    def test_shared_settings_are_read_from_the_file(self):
        self.write_token()
        self.shared.write_text(
            "WELCOME_TEXT=歡迎光臨\\n請留言\n"
            "VERIFY_ENABLED=0\n"
            "FLOOD_MAX_MESSAGES=5\n"
            "FLOOD_WINDOW_SECONDS=30\n"
            "TIMEZONE=Europe/Amsterdam\n"
            "STAFF_CHAT_ID=-100" "1234567890\n"
            "OWNER_REPLY_ENABLED=1\n"
            "UPDATE_MODE=polling\n",
            encoding="utf-8",
        )
        cfg = self.load()
        self.assertEqual(cfg.welcome_text, "歡迎光臨\n請留言")
        self.assertEqual((cfg.verify_enabled, cfg.flood_max_messages, cfg.flood_window_seconds), (False, 5, 30))
        self.assertEqual(str(cfg.tz), "Europe/Amsterdam")
        self.assertEqual(cfg.staff_chat_id, -100_1234567890)
        self.assertTrue(cfg.owner_reply_enabled)

    def test_environment_overrides_the_file_for_known_settings_only(self):
        self.write_token()
        self.shared.write_text("FLOOD_MAX_MESSAGES=5\n", encoding="utf-8")
        cfg = self.load(FLOOD_MAX_MESSAGES="7", SOMETHING_ELSE="x")
        self.assertEqual(cfg.flood_max_messages, 7)

    def test_obviously_wrong_settings_are_rejected_at_startup(self):
        self.write_token()
        for setting, value, expected in (
            ("UPDATE_MODE", "webhook", "只支援 polling"),
            ("FLOOD_MAX_MESSAGES", "很多", "必須是整數"),
            ("FLOOD_MAX_MESSAGES", "0", "必須介於"),
            ("FLOOD_WINDOW_SECONDS", "1", "必須介於"),
            ("VERIFY_ENABLED", "maybe", "只能填"),
            ("OWNER_REPLY_ENABLED", "要", "只能填"),
            ("TIMEZONE", "Mars/Olympus", "不是有效的時區"),
            ("STAFF_CHAT_ID", "一二三", "數字 ID"),
            ("STAFF_CHAT_ID", "12345", "必須是負數"),
        ):
            with self.subTest(setting=setting, value=value), self.assertRaisesRegex(config.ConfigError, expected):
                self.load(**{setting: value})

    def test_loose_token_file_permissions_are_pointed_out(self):
        self.write_token(mode=0o644)
        self.assertIn("644", config.permission_warnings(self.bot_dir / "token")[0])
        self.write_token(mode=0o600)
        self.assertEqual(config.permission_warnings(self.bot_dir / "token"), [])
        self.assertEqual(config.permission_warnings(self.bot_dir / "不存在"), [])

    def test_the_tool_and_the_bot_agree_on_what_a_token_looks_like(self):
        self.assertEqual(config.TOKEN_PATTERN.pattern, botctl.TOKEN_PATTERN.pattern)

    def test_the_tool_and_the_bots_agree_on_where_the_claim_code_lives(self):
        self.assertEqual(config.CLAIM_CODE_FILE, botctl.CLAIM_FILE)

    def test_the_files_written_by_the_manager_are_found_next_to_the_bot(self):
        self.write_token()
        cfg = self.load()
        self.assertEqual(cfg.request_path, str(self.bot_dir / "bind_request.json"))
        self.assertEqual(cfg.staff_file, str(self.root / "bots" / "staff.json"))
        self.assertIsNone(cfg.staff_chat_id, "共用設定沒填就是沒填；鎖定檔由機器人執行時再看")

    def test_the_staff_lock_file_is_read_carefully(self):
        lock = self.root / "bots" / "staff.json"
        self.assertIsNone(config.read_staff_lock(lock), "沒有檔案＝還沒鎖定")
        for content, expected in (
            ('{"chat_id": -100' '1234567890, "title": "後台"}', -100_1234567890),
            ('{"chat_id": 5}', None),
            ('{"chat_id": true}', None),
            ('{"chat_id": "-100"}', None),
            ("[1, 2]", None),
            ("不是 JSON", None),
        ):
            with self.subTest(content):
                lock.write_text(content, encoding="utf-8")
                self.assertEqual(config.read_staff_lock(lock), expected)

    def test_the_manager_also_reads_the_pinned_staff_group(self):
        manager_dir = self.root / "manager"
        manager_dir.mkdir()
        (manager_dir / "token").write_text(TOKEN + "\n", encoding="utf-8")
        self.shared.write_text("STAFF_CHAT_ID=-100" "9876543210\n", encoding="utf-8")
        self.assertEqual(config.load_manager(manager_dir, self.shared, {}).staff_chat_id, -100_9876543210)
        self.assertEqual((config.TOKEN_FILE, config.BIND_CODE_FILE), (botctl.TOKEN_FILE, botctl.CODE_FILE))


if __name__ == "__main__":
    unittest.main()
