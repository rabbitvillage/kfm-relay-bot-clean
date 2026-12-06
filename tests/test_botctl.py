"""管理工具測試：金鑰注入要安全（不落在畫面、參數、版本控管），而且每一步的說明要對。

不會真的連到 Telegram：查詢機器人身分的那一步換成假的。
"""
import contextlib
import io
import os
import stat
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import botctl

TOKEN_A = "11111111:" + "A" * 35  # 執行時才組出來的假金鑰
TOKEN_B = "22222222:" + "B" * 35
ME_A = {"id": 11111111, "is_bot": True, "first_name": "客服A", "username": "demo_kf_A_bot", "can_join_groups": True}
ME_B = {"id": 22222222, "is_bot": True, "first_name": "客服B", "username": "demo_kf_B_bot", "can_join_groups": True}
KNOWN = {TOKEN_A: ME_A, TOKEN_B: ME_B}


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class BotctlTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.bots = Path(folder.name) / "bots"
        self.manager = Path(folder.name) / "manager"
        patcher = mock.patch.dict(os.environ, {"BOTS_DIR": str(self.bots), "MANAGER_DIR": str(self.manager)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def add(self, name: str | None, token: str = TOKEN_A, replace: bool = False) -> str:
        return botctl.cmd_add(name, replace, token_reader=lambda: token, me_fetcher=KNOWN.__getitem__)

    def code(self, name: str) -> str:
        return (self.bots / name / "bind_code").read_text(encoding="utf-8").strip()


class AddTest(BotctlTestCase):
    def test_adding_stores_the_token_privately_and_prints_the_bind_line(self):
        output = self.add("agent-a")

        token_path = self.bots / "agent-a" / "token"
        self.assertEqual(token_path.read_text(encoding="utf-8").strip(), TOKEN_A)
        self.assertEqual(mode_of(token_path), 0o600)
        self.assertEqual(mode_of(self.bots / "agent-a" / "bind_code"), 0o600)
        self.assertEqual(mode_of(self.bots / "agent-a"), 0o700)
        self.assertEqual(mode_of(self.bots), 0o700)
        self.assertEqual(list((self.bots / "agent-a").glob("*.tmp")), [], "不可以留下暫存檔")

        self.assertIn("@demo_kf_A_bot（客服A）", output)
        self.assertIn(f"/bind@demo_kf_A_bot {self.code('agent-a')}", output)
        self.assertRegex(self.code("agent-a"), r"^[A-HJKMNP-Z2-9]{4}-[A-HJKMNP-Z2-9]{4}-[A-HJKMNP-Z2-9]{4}$")
        self.assertNotIn(TOKEN_A, output)
        self.assertNotIn("A" * 35, output)

    def test_name_can_be_left_out_so_the_token_is_the_only_input(self):
        output = self.add(None)
        self.assertTrue((self.bots / "demo-kf-a-bot" / "token").exists())
        self.assertIn("已加入：demo-kf-a-bot", output)

    def test_existing_name_is_refused_before_the_token_is_even_asked_for(self):
        self.add("agent-a")
        reader = mock.Mock()
        with self.assertRaisesRegex(botctl.CtlError, "已經存在.*--replace"):
            botctl.cmd_add("agent-a", False, token_reader=reader, me_fetcher=KNOWN.__getitem__)
        reader.assert_not_called()
        self.assertEqual((self.bots / "agent-a" / "token").read_text(encoding="utf-8").strip(), TOKEN_A)

    def test_replacing_keeps_the_bind_code_and_explains_what_carries_over(self):
        self.add("agent-a")
        code = self.code("agent-a")

        output = self.add("agent-a", TOKEN_B, replace=True)

        self.assertEqual((self.bots / "agent-a" / "token").read_text(encoding="utf-8").strip(), TOKEN_B)
        self.assertEqual(self.code("agent-a"), code)
        self.assertIn("@demo_kf_A_bot → @demo_kf_B_bot", output)
        self.assertIn("話題綁定與黑名單沿用", output)
        self.assertIn("客戶要先對 @demo_kf_B_bot 傳訊息", output)
        self.assertNotIn("B" * 35, output)

    def test_replace_needs_an_existing_name(self):
        with self.assertRaisesRegex(botctl.CtlError, "不存在"):
            self.add("agent-a", replace=True)
        with self.assertRaisesRegex(botctl.CtlError, "要指定代號"):
            self.add(None, replace=True)

    def test_the_same_bot_cannot_be_added_under_two_names(self):
        self.add("agent-a")
        with self.assertRaisesRegex(botctl.CtlError, "已經加在代號 agent-a"):
            self.add("agent-b", TOKEN_A)
        self.assertFalse((self.bots / "agent-b").exists(), "被拒絕時不可以留下任何檔案")

    def test_names_are_restricted_to_what_a_container_name_allows(self):
        for bad in ("Agent-A", "-a", "客服A", "a b", "a/b", "../x", "a" * 31, ""):
            with self.subTest(bad), self.assertRaises(botctl.CtlError):
                self.add(bad)
        self.assertFalse(self.bots.exists())

    def test_warnings_for_bots_that_cannot_work_with_this_template(self):
        no_groups = dict(ME_A, can_join_groups=False, has_topics_enabled=True)
        output = botctl.cmd_add("agent-a", False, token_reader=lambda: TOKEN_A, me_fetcher=lambda token: no_groups)
        self.assertIn("不能加入群組", output)
        self.assertIn("私訊話題模式", output)


class TokenInputTest(BotctlTestCase):
    def test_token_is_read_from_a_pipe(self):
        self.assertEqual(botctl.read_token(io.StringIO(f"  {TOKEN_A}\n")), TOKEN_A)

    def test_token_typed_at_the_keyboard_is_not_echoed(self):
        terminal = mock.Mock()
        terminal.isatty.return_value = True
        with mock.patch.object(botctl.getpass, "getpass", return_value=TOKEN_A) as hidden:
            self.assertEqual(botctl.read_token(terminal), TOKEN_A)
        hidden.assert_called_once()

    def test_malformed_input_is_rejected_without_being_repeated(self):
        with self.assertRaises(botctl.CtlError) as caught:
            botctl.read_token(io.StringIO("hunter2-not-a-token\n"))
        self.assertNotIn("hunter2", str(caught.exception))

    def test_token_on_the_command_line_is_refused_and_not_echoed(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
            status = botctl.main(["add", "agent-a", TOKEN_A])
        self.assertEqual(status, 2)
        self.assertIn("不要把金鑰寫在指令裡", stderr.getvalue())
        self.assertNotIn("A" * 35, stderr.getvalue())
        self.assertFalse(self.bots.exists())

    def test_errors_from_telegram_never_carry_the_address_with_the_token(self):
        address = f"https://api.telegram.org/bot{TOKEN_A}/getMe"
        cases = (
            (urllib.error.HTTPError(address, 401, "Unauthorized", {}, io.BytesIO()), "不認得這把金鑰"),
            (urllib.error.HTTPError(address, 502, "Bad Gateway", {}, io.BytesIO()), "回應錯誤（502）"),
            (urllib.error.URLError(f"cannot reach https://api.telegram.org/bot{TOKEN_A}/getMe"), "連不到 Telegram"),
            (TimeoutError(), "連不到 Telegram"),
        )
        for error, expected in cases:
            with self.subTest(expected), mock.patch.object(botctl.urllib.request, "urlopen", side_effect=error):
                with self.assertRaises(botctl.CtlError) as caught:
                    botctl.fetch_me(TOKEN_A)
            self.assertIn(expected, str(caught.exception))
            self.assertNotIn("A" * 35, str(caught.exception))
            self.assertIsNone(caught.exception.__cause__)
            self.assertTrue(caught.exception.__suppress_context__)
            if isinstance(error, urllib.error.HTTPError):
                error.close()

    def test_a_valid_token_returns_the_bots_identity(self):
        response = mock.MagicMock()
        response.__enter__.return_value = io.StringIO('{"ok": true, "result": {"id": 11111111, "is_bot": true, "username": "x_bot"}}')
        with mock.patch.object(botctl.urllib.request, "urlopen", return_value=response) as urlopen:
            self.assertEqual(botctl.fetch_me(TOKEN_A)["username"], "x_bot")
        self.assertTrue(urlopen.call_args.args[0].endswith("/getMe"))


class OtherCommandsTest(BotctlTestCase):
    def test_list_shows_bots_without_secrets(self):
        self.assertIn("目前沒有任何客服機器人", botctl.cmd_list())
        self.add("agent-a")
        self.add("agent-b", TOKEN_B)
        listing = botctl.cmd_list()
        self.assertIn("agent-a　@demo_kf_A_bot（客服A）", listing)
        self.assertIn("agent-b　@demo_kf_B_bot（客服B）", listing)
        self.assertNotIn("AAAA", listing)
        self.assertEqual(botctl.cmd_list(names_only=True), "agent-a\nagent-b")

    def test_show_repeats_the_bind_line(self):
        self.add("agent-a")
        self.assertIn(f"/bind@demo_kf_A_bot {self.code('agent-a')}", botctl.cmd_show("agent-a"))
        with self.assertRaisesRegex(botctl.CtlError, "沒有 agent-x 這個代號"):
            botctl.cmd_show("agent-x")

    def test_rebind_issues_a_new_code(self):
        self.add("agent-a")
        old = self.code("agent-a")
        output = botctl.cmd_rebind("agent-a")
        self.assertNotEqual(self.code("agent-a"), old)
        self.assertIn(self.code("agent-a"), output)
        self.assertNotIn(old, output)
        self.assertEqual(mode_of(self.bots / "agent-a" / "bind_code"), 0o600)

    def test_check_passes_for_healthy_slots_and_names_every_problem(self):
        with self.assertRaisesRegex(botctl.CtlError, "本機沒有任何金鑰可以部署"):
            botctl.cmd_check([])
        self.add("agent-a")
        self.add("agent-b", TOKEN_B)
        self.assertIn("檢查通過，共 2 隻", botctl.cmd_check([]))

        os.chmod(self.bots / "agent-a" / "token", 0o644)
        (self.bots / "agent-b" / "token").write_text("壞掉了\n", encoding="utf-8")
        with self.assertRaises(botctl.CtlError) as caught:
            botctl.cmd_check(["agent-a", "agent-b", "agent-c"])
        message = str(caught.exception)
        self.assertIn("agent-a：金鑰檔權限是 644", message)
        self.assertIn("agent-b：金鑰檔的內容不是有效的金鑰格式", message)
        self.assertIn("agent-c：找不到金鑰檔", message)
        self.assertNotIn("壞掉了", message)

    def test_remove_moves_the_secrets_aside_and_keeps_the_database(self):
        self.add("agent-a")
        data = self.bots / "agent-a" / "data"
        data.mkdir()
        (data / "relay.db").write_text("資料", encoding="utf-8")

        output = botctl.cmd_remove("agent-a")

        self.assertEqual(botctl.slot_names(), [])
        self.assertTrue((data / "relay.db").exists(), "資料庫不可以被動到")
        moved = list((self.bots / ".removed").iterdir())
        self.assertEqual(len(moved), 1)
        self.assertEqual((moved[0] / "token").read_text(encoding="utf-8").strip(), TOKEN_A, "金鑰是搬走，不是刪除")
        self.assertEqual(mode_of(moved[0]), 0o700)
        self.assertIn(".removed/", output)
        self.assertNotIn("A" * 35, output)

        self.add("agent-a")  # 同一個代號之後還能再加回來

    def test_main_reports_problems_briefly(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(botctl.main(["show", "nobody"]), 1)
            self.assertEqual(botctl.main(["list"]), 0)
        self.assertIn("✗ 沒有 nobody 這個代號", stderr.getvalue())
        self.assertIn("目前沒有任何客服機器人", stdout.getvalue())


TOKEN_M = "33333333:" + "M" * 35
ME_M = {"id": 33333333, "is_bot": True, "first_name": "客服頭子", "username": "demo_kf_LD_bot", "can_manage_bots": False}


class ManagerTokenTest(BotctlTestCase):
    def put(self, me: dict = ME_M, replace: bool = False) -> str:
        return botctl.cmd_manager(replace, token_reader=lambda: TOKEN_M, me_fetcher=lambda token: me)

    def test_manager_token_is_stored_privately_in_its_own_folder(self):
        output = self.put()
        self.assertEqual((self.manager / "token").read_text(encoding="utf-8").strip(), TOKEN_M)
        self.assertEqual(mode_of(self.manager / "token"), 0o600)
        self.assertEqual(mode_of(self.manager), 0o700)
        self.assertIn("@demo_kf_LD_bot（客服頭子）", output)
        self.assertNotIn("M" * 35, output)
        self.assertEqual(botctl.slot_names(), [], "管理機器人不是客服機器人，不會出現在代號清單裡")
        self.assertIn("管理機器人：@demo_kf_LD_bot", botctl.cmd_list())
        self.assertIn("管理機器人　金鑰檔正常", botctl.cmd_check([]))

    def test_it_says_when_one_click_creation_is_not_available_yet(self):
        self.assertIn("Bot Management Mode", self.put())
        self.assertNotIn("Bot Management Mode", self.put(dict(ME_M, can_manage_bots=True), replace=True))

    def test_a_claim_link_needs_the_manager_first(self):
        with self.assertRaisesRegex(botctl.CtlError, "botctl manager"):
            botctl.cmd_claim()

    def test_a_claim_link_is_one_time_and_only_shown_in_the_terminal(self):
        self.put()
        output = botctl.cmd_claim()
        code = (self.manager / "claim_code").read_text(encoding="utf-8").strip()
        self.assertEqual(mode_of(self.manager / "claim_code"), 0o600)
        self.assertIn(f"https://t.me/demo_kf_LD_bot?start={code.replace('-', '')}", output)
        self.assertRegex(code, r"^[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4}$")
        botctl.cmd_claim()
        self.assertNotEqual((self.manager / "claim_code").read_text(encoding="utf-8").strip(), code, "重新產生就換一組，舊的作廢")

    def test_replacing_needs_to_be_asked_for(self):
        self.put()
        with self.assertRaisesRegex(botctl.CtlError, "已經有管理機器人的金鑰"):
            self.put()

    def test_one_bot_cannot_be_both_manager_and_relay_bot(self):
        self.put()
        with self.assertRaisesRegex(botctl.CtlError, "管理機器人自己的金鑰"):
            botctl.provision(TOKEN_M, ME_M)
        self.add("agent-a")
        with self.assertRaisesRegex(botctl.CtlError, "已經是客服機器人"):
            botctl.cmd_manager(True, token_reader=lambda: TOKEN_A, me_fetcher=KNOWN.__getitem__)

    def test_the_name_manager_is_reserved(self):
        with self.assertRaisesRegex(botctl.CtlError, "保留給系統用"):
            self.add("manager")


class InstanceTest(unittest.TestCase):
    """另開的一套（--instance 名稱）：它的金鑰與設定放在 instances/<名稱>/，和第一套完全分開。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for patcher in (
            mock.patch.object(botctl, "ROOT", self.root),
            mock.patch.object(botctl, "COMMAND", botctl.COMMAND),
            mock.patch.object(botctl, "DEPLOY_COMMAND", botctl.DEPLOY_COMMAND),
            mock.patch.dict(os.environ),  # 結束時還原：use_instance 會改 BOTS_DIR、MANAGER_DIR
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("BOTS_DIR", None)
        os.environ.pop("MANAGER_DIR", None)
        self.base = self.root / "instances" / "b"

    def put_manager(self) -> str:
        return botctl.cmd_manager(False, token_reader=lambda: TOKEN_M, me_fetcher=lambda token: dict(ME_M, can_manage_bots=True))

    def run_main(self, *args: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = botctl.main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_without_an_instance_the_first_set_keeps_using_the_project_folders(self):
        self.assertEqual((botctl.bots_dir(), botctl.manager_dir()), (self.root / "bots", self.root / "manager"))
        self.assertEqual((botctl.COMMAND, botctl.DEPLOY_COMMAND), ("./botctl", "./deploy.sh"))

    def test_an_instance_keeps_its_keys_in_its_own_folder_and_says_so(self):
        botctl.use_instance("b")
        output = self.put_manager()
        token_path = self.base / "manager" / "token"
        self.assertEqual(token_path.read_text(encoding="utf-8").strip(), TOKEN_M)
        self.assertEqual(mode_of(token_path), 0o600)
        self.assertEqual((mode_of(self.root / "instances"), mode_of(self.base)), (0o700, 0o700))
        self.assertIn("instances/b/manager/token", output)
        self.assertIn("./deploy.sh --instance b", output, "要提示部署的是同一套")
        self.assertFalse((self.root / "manager").exists(), "第一套的資料夾不可以被動到")
        self.assertNotIn("M" * 35, output)

    def test_a_claim_link_for_an_instance_lands_in_that_instance(self):
        botctl.use_instance("b")
        self.put_manager()
        output = botctl.cmd_claim()
        code_path = self.base / "manager" / "claim_code"
        self.assertEqual(mode_of(code_path), 0o600)
        code = code_path.read_text(encoding="utf-8").strip()
        self.assertIn(f"https://t.me/demo_kf_LD_bot?start={code.replace('-', '')}", output)
        self.assertIn("./botctl --instance b claim", output)
        self.assertIn("./deploy.sh --instance b", output)

    def test_the_instance_goes_before_the_command(self):
        code, out, err = self.run_main("--instance", "b", "list")
        self.assertEqual(code, 0, err)
        self.assertIn("./botctl --instance b add 代號", out, "照著提示打，才會作用在同一套")
        self.assertEqual(os.environ["BOTS_DIR"], str(self.base / "bots"))
        self.assertEqual(os.environ["MANAGER_DIR"], str(self.base / "manager"))

    def test_names_that_would_clash_or_break_container_names_are_refused(self):
        for name in ("", "B", "1b", "b-c", "b_c", "b c", "relay", "manager", "abcdefghijk", "../x"):
            with self.subTest(name=name):
                code, out, err = self.run_main("--instance", name, "list")
                self.assertEqual(code, 1)
                self.assertIn("套的名稱只能用", err)
        self.assertFalse((self.root / "instances").exists(), "不合格的名稱不可以建出任何資料夾")
        for name in ("b", "c2", "shop"):
            with self.subTest(name=name):
                self.assertEqual(self.run_main("--instance", name, "list")[0], 0)


class ProvisionTest(BotctlTestCase):
    """管理工具與管理機器人共用的那一段匯入流程。"""

    def test_the_token_file_is_written_last_so_a_half_made_slot_never_starts(self):
        written = []
        real = botctl.write_secret
        with mock.patch.object(botctl, "write_secret", side_effect=lambda path, content: (written.append(path.name), real(path, content))):
            botctl.provision(TOKEN_A, ME_A)
        self.assertEqual(written, ["bot.json", "bind_code", "token"])

    def test_extra_facts_are_kept_and_survive_a_token_change(self):
        botctl.provision(TOKEN_A, ME_A, extra={"source": "managed", "added_by": 297})
        result = botctl.provision(TOKEN_B, ME_B, "demo-kf-a-bot", replace=True, extra={"changed_by": 1})
        info = botctl.load_info("demo-kf-a-bot")
        self.assertEqual((info["source"], info["added_by"], info["changed_by"]), ("managed", 297, 1))
        self.assertEqual((info["id"], info["username"]), (22222222, "demo_kf_B_bot"))
        self.assertIn("token_changed_at", info)
        self.assertEqual(result["old"]["username"], "demo_kf_A_bot")
        self.assertEqual(mode_of(self.bots / "demo-kf-a-bot" / "bot.json"), 0o600)

    def test_replace_without_a_name_finds_the_slot_of_the_same_bot(self):
        botctl.provision(TOKEN_A, ME_A, "agent-a")
        newer = "11111111:" + "Z" * 35  # 同一隻機器人重新產生的金鑰
        result = botctl.provision(newer, ME_A, replace=True)
        self.assertEqual(result["name"], "agent-a")
        self.assertEqual((self.bots / "agent-a" / "token").read_text(encoding="utf-8").strip(), newer)
        self.assertEqual(botctl.find_slot(11111111), "agent-a")
        self.assertIsNone(botctl.find_slot(999))

    def test_token_and_identity_must_belong_together(self):
        with self.assertRaisesRegex(botctl.CtlError, "對不起來"):
            botctl.provision(TOKEN_A, ME_B)
        self.assertFalse(self.bots.exists())


if __name__ == "__main__":
    unittest.main()
