"""啟動與收尾的測試：啟動時的紀錄、金鑰失效的偵測，以及「金鑰不會出現在任何輸出」這件事。"""
import contextlib
import io
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from telegram.error import Conflict, InvalidToken, NetworkError, TimedOut

import bot
import config
from tests.fakes import BOT, STAFF_CHAT, TOPIC, make_cfg
from tests.harness import RelayTestCase

TOKEN = "12345678:" + "S" * 35  # 執行時才組出來的假金鑰
SECRET_HALF = "S" * 35


class PostInitTest(RelayTestCase):
    BOUND = False

    async def post_init(self) -> None:
        self.req.calls.clear()
        await bot._post_init(self.app)
        await bot._post_stop(self.app)  # 把定時檢查停掉，免得留到測試結束之後

    async def test_only_the_private_chat_menu_is_set_and_the_bot_is_remembered(self):
        with self.assertLogs("bot", level=logging.WARNING) as logs:
            await self.post_init()
        menu = self.only("setMyCommands")
        self.assertEqual(menu["scope"], {"type": "all_private_chats"})
        self.assertEqual([c["command"] for c in menu["commands"]], ["start"])
        self.assertEqual(self.db.get_meta("bot_id"), str(BOT["id"]))
        self.assertEqual(self.db.get_meta("bot_username"), BOT["username"])
        self.assertIn(bot.READY_UNBOUND, logs.output[0])

    async def test_startup_log_says_where_the_bot_is_bound(self):
        await self.bind()
        with self.assertLogs("bot", level=logging.INFO) as logs:
            await self.post_init()
        line = next(text for text in logs.output if bot.READY_BOUND in text)
        self.assertIn(str(STAFF_CHAT["id"]), line)
        self.assertIn(str(TOPIC), line)

    async def test_a_failed_menu_setup_does_not_stop_the_bot(self):
        self.req.errors["setMyCommands"] = "Bad Request: something"
        with self.assertLogs("bot", level=logging.WARNING) as logs:
            await self.post_init()
        self.assertIn("指令選單", logs.output[0])
        self.assertEqual(self.db.get_meta("bot_id"), str(BOT["id"]))

    async def test_swapping_in_another_bot_is_announced(self):
        self.db.set_meta("bot_id", "1")
        with self.assertLogs("bot", level=logging.WARNING) as logs:
            await self.post_init()
        self.assertTrue(any("換成另一隻機器人" in text for text in logs.output))
        self.assertEqual(self.db.get_meta("bot_id"), str(BOT["id"]))

    async def test_a_pinned_group_that_disagrees_with_the_binding_is_reported(self):
        await self.bind()
        self.app = await self.start(self.db, staff_chat_id=-100_9999999999)
        with self.assertLogs("bot", level=logging.ERROR) as logs:
            await self.post_init()
        self.assertIn("STAFF_CHAT_ID 不一致", logs.output[0])
        self.assertFalse(self.rt.is_foreign(STAFF_CHAT["id"]), "已綁定的群組不會被當成該退出的地方")


class WatchdogTest(RelayTestCase):
    """金鑰失效時收訊息的迴圈會悄悄停掉，定時檢查要能發現並結束程式。"""

    BOUND = False

    async def test_a_rejected_token_stops_the_program(self):
        self.req.errors["getMe"] = (401, "Unauthorized")
        with mock.patch.object(type(self.app), "stop_running") as stop, self.assertLogs("bot", level=logging.CRITICAL) as logs:
            await bot.watchdog(self.app, interval=0)
        stop.assert_called_once()
        self.assertIn("金鑰已失效", logs.output[0])
        self.assertNotIn("TTTT", logs.output[0])

    async def test_network_trouble_does_not_stop_the_program(self):
        answers = iter([TimedOut(), (502, "Bad Gateway"), None, (401, "Unauthorized")])
        self.req.errors["getMe"] = lambda params: next(answers)
        with mock.patch.object(type(self.app), "stop_running") as stop, self.assertLogs("bot", level=logging.CRITICAL):
            await bot.watchdog(self.app, interval=0)
        stop.assert_called_once()  # 前三次（逾時、對方伺服器錯誤、正常）都沒有結束程式，第四次金鑰被拒才結束
        self.assertEqual([name for name, _ in self.req.log].count("getMe"), 5)  # 啟動時 1 次＋檢查 4 次


class ProductionWiringTest(unittest.TestCase):
    """不帶任何測試替身、照上線的方式組裝（不連網：只組裝，不啟動）。"""

    def test_the_real_transport_is_wrapped_by_the_guard_and_rate_limited(self):
        from db import DB
        from guard import GuardedRequest
        from telegram.request import HTTPXRequest

        db = DB(":memory:")
        self.addCleanup(db.close)
        app = bot.build_application(make_cfg(), db)

        self.assertIsInstance(app.bot.request, GuardedRequest)
        self.assertIs(app.bot.request, app.bot_data["guard"])
        self.assertIsInstance(app.bot.request._inner, HTTPXRequest)
        self.assertIsInstance(app.bot.rate_limiter, bot.RelayRateLimiter)
        self.assertFalse(app.update_processor.max_concurrent_updates > 1, "訊息要依序處理，順序才不會亂")
        self.assertEqual(
            sorted(bot.ALLOWED_UPDATES), ["callback_query", "edited_message", "message", "my_chat_member"]
        )


class ErrorHandlerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.context = mock.Mock()
        self.context.application.bot_data = {}

    async def handle(self, error: Exception, update: object = None) -> list[str]:
        self.context.error = error
        with self.assertLogs("bot", level=logging.WARNING) as logs:
            await bot.on_error(update, self.context)
        return logs.output

    async def test_two_programs_on_one_token_is_explained_plainly(self):
        output = await self.handle(Conflict("terminated by other getUpdates request"))
        self.assertIn("同一把金鑰同時有另一個程式", output[0])
        self.context.application.stop_running.assert_not_called()  # 短暫發生（例如部署交接）不要緊

    async def test_a_token_that_stays_in_use_elsewhere_ends_the_program_with_a_reason(self):
        # 業主匯入了一隻還接在別的系統上的機器人：這邊永遠收不到訊息，不能裝作沒事繼續開著
        conflict = Conflict("terminated by other getUpdates request")
        with mock.patch.object(bot.time, "monotonic", return_value=1000.0):
            await self.handle(conflict)
        with mock.patch.object(bot.time, "monotonic", return_value=1000.0 + bot.CONFLICT_GRACE_SECONDS):
            output = await self.handle(conflict)
        self.assertIn("佔用超過", output[0])
        self.context.application.stop_running.assert_called_once()
        self.assertEqual(self.context.application.bot_data["exit_code"], bot.EXIT_CONFLICT)

    async def test_an_old_conflict_does_not_count_against_a_new_one(self):
        conflict = Conflict("terminated by other getUpdates request")
        with mock.patch.object(bot.time, "monotonic", return_value=1000.0):
            await self.handle(conflict)
        with mock.patch.object(bot.time, "monotonic", return_value=9000.0):  # 很久以後又發生一次
            await self.handle(conflict)
        self.context.application.stop_running.assert_not_called()

    async def test_a_dropped_polling_connection_is_only_a_warning(self):
        output = await self.handle(NetworkError("Bad Gateway"))
        self.assertTrue(output[0].startswith("WARNING"))

    async def test_other_errors_are_logged_as_errors(self):
        output = await self.handle(ValueError("程式錯誤"), update=object())
        self.assertTrue(output[0].startswith("ERROR"))


class SecretsNeverPrintedTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.bot_dir = Path(folder.name) / "bots" / "agent-a"
        self.bot_dir.mkdir(parents=True)
        (self.bot_dir / "token").write_text(TOKEN + "\n", encoding="utf-8")
        os.chmod(self.bot_dir / "token", 0o600)
        self.cfg = config.load(self.bot_dir, None, {})

    def test_log_lines_and_tracebacks_have_the_token_removed(self):
        formatter = bot.RedactingFormatter("%(levelname)s %(message)s", bot.secret_values(self.cfg.bot_token))
        try:
            raise RuntimeError(f"連線失敗 https://api.telegram.org/bot{TOKEN}/getUpdates")
        except RuntimeError:
            record = logging.LogRecord("httpx", logging.ERROR, __file__, 1, "請求 %s 失敗", (f"bot{TOKEN}",), sys.exc_info())
        text = formatter.format(record)
        self.assertIn("<金鑰>", text)
        self.assertNotIn(SECRET_HALF, text)
        self.assertIn("RuntimeError", text, "錯誤本身還是要看得到")

    def test_setup_logging_covers_uncaught_errors_too(self):
        root = logging.getLogger()
        saved = (root.handlers[:], root.level, sys.excepthook, logging.getLogger("httpx").level)
        telegram_level = logging.getLogger("telegram").level
        stream = io.StringIO()
        root.handlers[:] = [logging.StreamHandler(stream)]
        try:
            bot.setup_logging(self.cfg.bot_token, self.cfg.tz, "agent-a")
            logging.getLogger("anything").error("網址 https://api.telegram.org/bot%s/sendMessage", TOKEN)
            self.assertNotIn(SECRET_HALF, stream.getvalue())
            self.assertIn(" agent-a ERROR anything: ", stream.getvalue(), "每一行紀錄都要帶上代號")
            self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)
            # 程式庫的除錯訊息會印出請求的回傳值（管理機器人取回來的金鑰就在裡面），必須固定關掉
            self.assertGreaterEqual(logging.getLogger("telegram").level, logging.INFO)
            other = "87654321:" + "Z" * 35  # 別隻機器人的金鑰（管理機器人會經手）
            logging.getLogger("telegram.Bot").error("finished with return value `%s`", other)
            self.assertNotIn("Z" * 35, stream.getvalue(), "任何長得像金鑰的字串都要被遮掉，不只是自己的")

            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                error = InvalidToken(f"The token `{TOKEN}` was rejected by the server.")
                sys.excepthook(type(error), error, None)
            self.assertIn("InvalidToken", stderr.getvalue())
            self.assertNotIn(SECRET_HALF, stderr.getvalue())
        finally:
            root.handlers[:], root.level, sys.excepthook = saved[0], saved[1], saved[2]
            logging.getLogger("httpx").setLevel(saved[3])
            logging.getLogger("telegram").setLevel(telegram_level)

    def test_the_supervisor_stamps_its_log_lines_in_the_same_timezone_as_the_bots(self):
        # 兩種紀錄出現在同一個容器的同一份紀錄裡：時區不一致的話，對照先後順序時會差好幾個小時
        import archive

        zone = "Europe/Amsterdam"  # 和這台電腦、主機（世界標準時間）、預設的台北時間都不同
        cfg = config.load(self.bot_dir, None, {"TIMEZONE": zone})
        root = logging.getLogger()
        saved = (root.handlers[:], root.level, sys.excepthook, logging.getLogger("httpx").level)
        telegram_level = logging.getLogger("telegram").level
        stamps = []
        try:
            for setup in (lambda: bot.setup_logging(cfg.bot_token, cfg.tz, "agent-a"), lambda: archive.setup_logging("supervisor")):
                stream = io.StringIO()
                root.handlers[:] = [logging.StreamHandler(stream)]
                with mock.patch.dict(os.environ, {"TIMEZONE": zone}):
                    setup()
                record = logging.LogRecord("anything", logging.INFO, __file__, 1, "同一個時間點", (), None)
                record.created, record.msecs = 1_760_000_000, 0  # 世界標準時間 2025-10-09 08:53:20
                root.handle(record)
                stamps.append(stream.getvalue()[:19])
        finally:
            root.handlers[:], root.level, sys.excepthook = saved[0], saved[1], saved[2]
            logging.getLogger("httpx").setLevel(saved[3])
            logging.getLogger("telegram").setLevel(telegram_level)
        self.assertEqual(stamps, ["2025-10-09 10:53:20", "2025-10-09 10:53:20"])

    def test_a_rejected_token_at_startup_exits_with_a_message_that_omits_it(self):
        # 程式庫在金鑰被拒時丟出的錯誤訊息裡帶著完整的金鑰
        app = mock.Mock()
        app.bot_data = {}
        app.run_polling.side_effect = InvalidToken(f"The token `{TOKEN}` was rejected by the server.")
        with (
            mock.patch.dict(os.environ, {"BOT_DIR": str(self.bot_dir), "SHARED_ENV": str(self.bot_dir / "none.env")}),
            mock.patch.object(bot, "setup_logging"),
            mock.patch.object(bot, "DB"),
            mock.patch.object(bot, "build_application", return_value=app),
            self.assertRaises(SystemExit) as caught,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            bot.main([])
        self.assertEqual(caught.exception.code, bot.EXIT_TOKEN_REJECTED, "行程管理靠這個代碼知道不必馬上重啟")
        self.assertIn("金鑰無效", stderr.getvalue())
        self.assertNotIn(SECRET_HALF, stderr.getvalue())
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__, "不可以連帶印出原本那個含金鑰的錯誤")

    def test_a_token_rejected_while_running_ends_with_the_same_exit_code(self):
        # 執行中才發現金鑰失效：定時檢查會讓程式正常收尾，但結束代碼要讓行程管理知道原因
        app = mock.Mock()
        app.bot_data = {"exit_code": bot.EXIT_TOKEN_REJECTED}
        with (
            mock.patch.dict(os.environ, {"BOT_DIR": str(self.bot_dir), "SHARED_ENV": str(self.bot_dir / "none.env")}),
            mock.patch.object(bot, "setup_logging"),
            mock.patch.object(bot, "DB"),
            mock.patch.object(bot, "build_application", return_value=app),
            self.assertRaises(SystemExit) as caught,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            bot.main([])
        self.assertEqual(caught.exception.code, bot.EXIT_TOKEN_REJECTED)

    def test_starting_without_naming_a_bot_explains_the_usage(self):
        with (
            mock.patch.dict(os.environ, {}, clear=False),
            self.assertRaises(SystemExit) as caught,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            os.environ.pop("BOT_DIR", None)
            bot.main([])
        self.assertEqual(caught.exception.code, bot.EXIT_CONFIG)
        self.assertIn("用法", stderr.getvalue())

    def test_a_config_error_is_shown_as_a_short_message(self):
        (self.bot_dir / "token").write_text("壞掉的內容\n", encoding="utf-8")
        with (
            mock.patch.dict(os.environ, {"BOT_DIR": str(self.bot_dir)}),
            self.assertRaises(SystemExit) as caught,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            bot.main([])
        self.assertEqual(caught.exception.code, bot.EXIT_CONFIG)
        self.assertIn("設定錯誤", stderr.getvalue())

    def test_test_config_does_not_reveal_secrets_when_printed(self):
        shown = repr(make_cfg())
        self.assertNotIn("TTTT", shown)
        self.assertNotIn("ABCDEFGH", shown)


if __name__ == "__main__":
    unittest.main()
