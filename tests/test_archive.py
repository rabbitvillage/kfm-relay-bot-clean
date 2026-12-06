"""每日打包測試：前一天的對話收成一個 .tar 檔、依時區劃分一天、停機幾天會補、過期的舊檔會刪。"""
import io
import json
import logging
import os
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import archive
import botctl
import config
from db import DB, EDIT, IN, NEW, OUT

TZ = ZoneInfo("Asia/Taipei")


def at(day: str, clock: str) -> int:
    return int(datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=TZ).timestamp())


class ArchiveTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.shared = self.root / "shared.env"
        self.shared.write_text("TIMEZONE=Asia/Taipei\n", encoding="utf-8")
        env = {
            "BOTS_DIR": str(self.root / "bots"),
            "ARCHIVE_DIR": str(self.root / "archive"),
            "SHARED_ENV": str(self.shared),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("TIMEZONE", "ARCHIVE_KEEP_DAYS"):
            os.environ.pop(name, None)
        __import__("logging").getLogger("archive").setLevel(100)

    def slot(self, name: str, n: int = 1) -> DB:
        folder = self.root / "bots" / name
        botctl.write_secret(folder / botctl.TOKEN_FILE, f"{10_000_000 + n}:" + "A" * 35)  # 假金鑰
        db = DB(str(folder / config.DB_FILE))
        self.addCleanup(db.close)
        return db

    def say(
        self, db: DB, when: int, text: str | None, *, direction=IN, event=NEW, message_id=1, kind="文字", note=None,
        delivered=True, owner=False,
    ):
        """記一筆對話。員工的回覆在員工的私訊（編號 900）；owner＝業主從監督群組插話。"""
        staff = direction == OUT
        db.add_transcript(
            user_id=100, direction=direction, event=event, chat_id=(-1001 if owner else 900) if staff else 100,
            message_id=message_id, sender_id=(297 if owner else 900) if staff else 100,
            sender_name=("業主" if owner else "員工甲") if staff else "小明",
            kind=kind, text=text, media_note=note, delivered=delivered, now=when,
        )

    def members(self, path: Path) -> dict[str, str]:
        with tarfile.open(path) as tar:
            return {m.name: tar.extractfile(m).read().decode("utf-8") for m in tar.getmembers()}


class BuildTest(ArchiveTestCase):
    def test_one_day_becomes_one_tar_with_a_readable_and_a_machine_file_per_bot(self):
        a, b = self.slot("agent-a", 1), self.slot("agent-b", 2)
        a.see_user(100, "小明", "ming", at("2026-10-08", "09:00:00"))
        self.say(a, at("2026-10-07", "23:59:59"), "前一天的")
        self.say(a, at("2026-10-08", "00:00:00"), "剛過午夜")
        self.say(a, at("2026-10-08", "09:15:02"), "收到\n馬上處理", direction=OUT, message_id=2)
        self.say(a, at("2026-10-08", "09:16:00"), "改一下", event=EDIT)
        self.say(a, at("2026-10-08", "09:17:00"), "收據", kind="圖片", message_id=3, delivered=False)
        self.say(a, at("2026-10-09", "00:00:00"), "隔天的")
        botctl.set_disabled("agent-b", True)  # 停用中的機器人也要打包
        self.say(b, at("2026-10-08", "12:00:00"), "另一隻的")
        self.slot("agent-c", 3)  # 這一天沒有對話

        path = archive.build(date(2026, 10, 8), TZ, now=at("2026-10-09", "00:05:00"))
        self.assertEqual(path.name, "transcripts-2026-10-08.tar")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        files = self.members(path)
        prefix = "transcripts-2026-10-08/"
        self.assertEqual(
            sorted(files), [prefix + n for n in ("agent-a.jsonl", "agent-a.txt", "agent-b.jsonl", "agent-b.txt", "manifest.json")]
        )
        manifest = json.loads(files[prefix + "manifest.json"])
        self.assertEqual(manifest["messages"], {"agent-a": 4, "agent-b": 1, "agent-c": 0})
        self.assertEqual((manifest["total"], manifest["timezone"]), (5, "Asia/Taipei"))
        self.assertIn("刪除", manifest["note"])

        rows = [json.loads(line) for line in files[prefix + "agent-a.jsonl"].splitlines()]
        self.assertEqual([row["text"] for row in rows], ["剛過午夜", "收到\n馬上處理", "改一下", "收據"])
        self.assertEqual(rows[0]["user_username"], "ming")
        text = files[prefix + "agent-a.txt"]
        self.assertIn("===== 客戶 小明　@ming　ID 100 =====", text)
        self.assertIn("[00:00:00] 客戶：剛過午夜", text)
        self.assertIn("[09:15:02] 員工 員工甲（ID 900）：收到\n    馬上處理", text)
        self.assertIn("[09:16:00] 客戶〔修改了第 1 則，以下是修改後的內容〕：改一下", text)
        self.assertIn("[09:17:00] 客戶〔圖片〕〔沒有轉給員工〕：收據", text)
        self.assertNotIn("前一天的", text)
        self.assertNotIn("隔天的", text)

    def test_an_owner_interjection_is_labelled_as_such(self):
        a = self.slot("agent-a")
        a.see_user(100, "小明", "ming", at("2026-10-08", "09:00:00"))
        self.say(a, at("2026-10-08", "10:00:00"), "我是主管，這件事我來處理", direction=OUT, message_id=7, owner=True)
        text = self.members(archive.build(date(2026, 10, 8), TZ))["transcripts-2026-10-08/agent-a.txt"]
        self.assertIn("[10:00:00] 業主插話 業主（ID 297）：我是主管，這件事我來處理", text)

    def test_a_noticed_deletion_is_written_on_the_day_it_was_noticed_with_the_deleted_content(self):
        a = self.slot("agent-a")
        a.see_user(100, "小明", "ming", at("2026-10-07", "09:00:00"))
        self.say(a, at("2026-10-07", "21:30:00"), "我的卡號是四二四二", message_id=5, delivered=False)
        a.add_deletion(chat_id=100, message_id=5, user_id=100, direction=IN, via="reply", now=at("2026-10-08", "10:00:00"))

        files = self.members(archive.build(date(2026, 10, 8), TZ))
        self.assertIn(
            "[10:00:00] 客戶〔已刪除：第 5 則，最後確定還在的時間 2026-10-07 21:30:00；"
            "發現方式：員工回覆這一則時，Telegram 回覆找不到它；以下是被刪掉的內容〕：我的卡號是四二四二",
            files["transcripts-2026-10-08/agent-a.txt"],
        )
        row = json.loads(files["transcripts-2026-10-08/agent-a.jsonl"])
        self.assertEqual((row["event"], row["via"], row["last_seen"]), ("delete", "reply", at("2026-10-07", "21:30:00")))
        manifest = json.loads(files["transcripts-2026-10-08/manifest.json"])
        self.assertEqual((manifest["total"], manifest["marked_deleted"]), (1, 1))
        # 前一天的檔案裡，那一則只是一般的來訊：打包好的舊檔不回頭改
        before = self.members(archive.build(date(2026, 10, 7), TZ))
        self.assertNotIn("已刪除", before["transcripts-2026-10-07/agent-a.txt"])
        self.assertEqual(json.loads(before["transcripts-2026-10-07/manifest.json"])["marked_deleted"], 0)

    def test_a_database_that_has_not_gained_the_newer_columns_yet_can_still_be_packed(self):
        db = self.slot("agent-a")
        self.say(db, at("2026-10-08", "10:00:00"), "你好")
        db.conn.execute("ALTER TABLE transcript DROP COLUMN via")
        db.conn.execute("ALTER TABLE transcript DROP COLUMN last_seen")
        files = self.members(archive.build(date(2026, 10, 8), TZ))
        row = json.loads(files["transcripts-2026-10-08/agent-a.jsonl"])
        self.assertEqual((row["text"], row["via"], row["last_seen"]), ("你好", None, None))

    def test_a_database_from_before_this_feature_counts_as_empty(self):
        db = self.slot("agent-a")
        db.conn.execute("DROP TABLE transcript")
        files = self.members(archive.build(date(2026, 10, 8), TZ))
        self.assertEqual(list(files), ["transcripts-2026-10-08/manifest.json"])

    def test_the_token_is_never_read_and_the_database_is_not_changed(self):
        db = self.slot("agent-a")
        self.say(db, at("2026-10-08", "10:00:00"), "你好")
        before = list(db.conn.iterdump())
        files = self.members(archive.build(date(2026, 10, 8), TZ))
        self.assertEqual(list(db.conn.iterdump()), before)
        self.assertNotRegex("".join(files.values()), config.TOKEN_PATTERN)

    def test_names_match_the_rest_of_the_project(self):
        import db

        self.assertEqual(archive.DB_FILE, config.DB_FILE)
        self.assertEqual(archive.VIA_TEXT, db.VIA_TEXT)


class RunDueTest(ArchiveTestCase):
    def names(self) -> list[str]:
        return sorted(p.name for p in (self.root / "archive").iterdir())

    def test_first_run_packs_only_yesterday_and_does_nothing_more_the_same_day(self):
        self.slot("agent-a")
        now = at("2026-10-09", "00:03:00")
        self.assertEqual([p.name for p in archive.run_due(now)], ["transcripts-2026-10-08.tar"])
        self.assertEqual(archive.run_due(now + 3600), [])
        self.assertEqual(self.names(), ["transcripts-2026-10-08.tar"])

    def test_days_missed_while_the_host_was_down_are_caught_up(self):
        self.slot("agent-a")
        archive.run_due(at("2026-10-09", "00:03:00"))
        built = archive.run_due(at("2026-10-12", "08:00:00"))
        self.assertEqual([p.name for p in built], [f"transcripts-2026-10-{d:02d}.tar" for d in (9, 10, 11)])

    def test_files_older_than_the_keep_days_are_deleted_and_nothing_else_is_touched(self):
        self.slot("agent-a")
        folder = self.root / "archive"
        folder.mkdir()
        for name in ("transcripts-2026-09-08.tar", "transcripts-2026-09-09.tar", "notes.txt", "transcripts-old.tar"):
            (folder / name).write_text("x", encoding="utf-8")
        archive.run_due(at("2026-10-09", "00:03:00"))  # 保留 30 天：9 月 9 日剛好第 30 天，留著
        self.assertEqual(
            self.names(),
            ["notes.txt", "transcripts-2026-09-09.tar"]
            + [f"transcripts-2026-{m:02d}-{d:02d}.tar" for m, d in [(9, x) for x in range(10, 31)] + [(10, x) for x in range(1, 9)]]
            + ["transcripts-old.tar"],
        )

    def test_keep_days_can_be_changed_or_turned_off_in_the_shared_settings(self):
        self.slot("agent-a")
        folder = self.root / "archive"
        folder.mkdir()
        (folder / "transcripts-2026-01-01.tar").write_text("x", encoding="utf-8")
        (folder / "transcripts-2026-10-07.tar").write_text("x", encoding="utf-8")
        self.shared.write_text("TIMEZONE=Asia/Taipei\nARCHIVE_KEEP_DAYS=0\n", encoding="utf-8")
        archive.run_due(at("2026-10-09", "00:03:00"))
        self.assertEqual(self.names(), [f"transcripts-2026-{n}.tar" for n in ("01-01", "10-07", "10-08")])
        self.shared.write_text("TIMEZONE=Asia/Taipei\nARCHIVE_KEEP_DAYS=1\n", encoding="utf-8")
        archive.run_due(at("2026-10-09", "00:04:00"))
        self.assertEqual(self.names(), ["transcripts-2026-10-08.tar"])

    def test_the_day_follows_the_configured_timezone(self):
        self.slot("agent-a")
        self.shared.write_text("TIMEZONE=UTC\n", encoding="utf-8")
        built = archive.run_due(at("2026-10-09", "00:03:00"))  # 台北已經 9 日，UTC 還在 8 日
        self.assertEqual([p.name for p in built], ["transcripts-2026-10-07.tar"])

    def test_command_line(self):
        self.slot("agent-a")
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(archive.main(["--day", "2026-10-01"]), 0)
            self.assertEqual(archive.main(["--day", "2999-01-01"]), 1)
            self.assertEqual(archive.main(["--day"]), 1)
            self.assertEqual(archive.main(["--list"]), 0)
            self.assertEqual(archive.main(["--what"]), 1)
        self.assertIn("共 1 個打包檔", out.getvalue())


class LoggingTest(ArchiveTestCase):
    """行程管理與每日打包的紀錄時間：用共用設定的時區，和各機器人的紀錄一致（主機本身是世界標準時間）。"""

    def line_at_a_fixed_moment(self, label: str) -> str:
        """設定好紀錄格式之後，一筆發生在 2025-10-09 08:53:20（世界標準時間）的紀錄會印成什麼樣子。"""
        root = logging.getLogger()
        saved = (root.handlers[:], root.level)
        stream = io.StringIO()
        root.handlers[:] = [logging.StreamHandler(stream)]
        try:
            archive.setup_logging(label)
            record = logging.LogRecord("supervisor", logging.INFO, __file__, 1, "行程管理啟動", (), None)
            record.created, record.msecs = 1_760_000_000, 0
            root.handle(record)
        finally:
            root.handlers[:], root.level = saved
        return stream.getvalue().strip()

    def test_log_times_follow_the_timezone_in_the_shared_settings(self):
        # 拿兩個不同的時區各試一次：不論執行測試的電腦或主機在哪個時區，都不可能兩個剛好都對
        for zone, expected in (("Asia/Taipei", "2025-10-09 16:53:20"), ("Europe/Amsterdam", "2025-10-09 10:53:20")):
            with self.subTest(zone=zone):
                self.shared.write_text(f"TIMEZONE={zone}\n", encoding="utf-8")
                self.assertEqual(self.line_at_a_fixed_moment("supervisor"), f"{expected},000 supervisor INFO: 行程管理啟動")

    def test_an_unknown_timezone_falls_back_to_the_default_instead_of_stopping_the_program(self):
        self.shared.write_text("TIMEZONE=Mars/Olympus\n", encoding="utf-8")
        self.assertEqual(self.line_at_a_fixed_moment("archive"), "2025-10-09 16:53:20,000 archive INFO: 行程管理啟動")

    def test_settings_that_cannot_be_read_as_text_fall_back_to_the_defaults_too(self):
        # 行程管理一啟動就會讀這個檔案來決定紀錄的時區：讀不懂只能退回預設值，不可以讓整個容器起不來
        self.shared.write_bytes(b"TIMEZONE=Europe/Amsterdam\n\xff\xfe WELCOME_TEXT=\x80\n")
        tz, keep_days = archive.read_settings()
        self.assertEqual((tz.key, keep_days), (archive.DEFAULT_TIMEZONE, archive.DEFAULT_KEEP_DAYS))
        self.assertEqual(self.line_at_a_fixed_moment("supervisor"), "2025-10-09 16:53:20,000 supervisor INFO: 行程管理啟動")


if __name__ == "__main__":
    unittest.main()
