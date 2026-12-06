"""行程管理測試：新的機器人會被開起來、移除的會停、金鑰換了會重啟、當掉會重開但不會狂重試。

不會真的啟動任何程式：啟動的動作換成假的，時間也用假的時鐘往前撥。
"""
import io
import itertools
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import bot
import botctl
import config
import supervisor
from supervisor import DISABLED, FAILED, RUNNING, STARTING, STOPPED, WAITING, Supervisor

_pids = itertools.count(5000)


def token(n: int, secret: str = "A") -> str:
    return f"{10_000_000 + n}:" + secret * 35  # 執行時才組出來的假金鑰（冒號前面是機器人的編號）


def me(n: int, username: str) -> dict:
    return {"id": 10_000_000 + n, "is_bot": True, "first_name": username, "username": username}


class FakeProcess:
    """一個假的程式：測試可以讓它自己結束，也可以讓它對「請結束」沒反應。"""

    def __init__(self, test: "SupervisorTestCase", argv: list[str], env: dict) -> None:
        self.pid = test.same_pid or next(_pids)
        self.argv, self.env = argv, env
        self.name = Path(env["BOT_DIR"]).name
        self.returncode: int | None = None
        self.terminated = self.killed = False
        self.hangs = False  # True＝收到「請結束」也不結束
        self._test = test

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        if not self.terminated:
            self._test.events.append(f"請 {self.name} 結束")
        self.terminated = True
        if not self.hangs and self.returncode is None:
            self.returncode = 0
            self._test.events.append(f"{self.name} 已結束")

    def kill(self) -> None:
        self.killed, self.returncode = True, -9
        self._test.events.append(f"強制結束 {self.name}")

    def wait(self, timeout: float | None = None) -> int | None:
        return self.returncode

    def exit(self, code: int) -> None:
        self.returncode = code


class SupervisorTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.bots = Path(folder.name) / "bots"
        patcher = mock.patch.dict(
            os.environ,
            {
                "BOTS_DIR": str(self.bots),
                "MANAGER_DIR": str(Path(folder.name) / "manager"),
                "ARCHIVE_DIR": str(Path(folder.name) / "archive"),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        logger = __import__("logging").getLogger("supervisor")
        logger.setLevel(100)  # 預期中的警告不要洗版
        self.now = 1000.0
        self.events: list[str] = []
        self.started: list[FakeProcess] = []
        self.broken: set[str] = set()  # 這些代號一啟動就出錯（模擬系統層的問題）
        self.same_pid: int | None = None  # 設了之後，每個新開的程式都拿到這個程式編號（全新的容器裡就是這樣）
        self.sup = self.new_supervisor()

    def new_supervisor(self) -> Supervisor:
        """一個全新的行程管理：容器換掉或重啟之後就是這樣，資料夾裡的檔案還在，記憶體裡的東西都沒了。"""
        return Supervisor(
            launcher=self.launch,
            clock=lambda: self.now,
            wall_clock=lambda: 1_760_000_000 + self.now,
            sleep=self.sleep,
        )

    def launch(self, argv, env, cwd) -> FakeProcess:
        name = Path(env["BOT_DIR"]).name
        if name in self.broken:
            raise OSError(12, "Cannot allocate memory")
        process = FakeProcess(self, argv, env)
        self.started.append(process)
        self.events.append(f"啟動 {name}")
        return process

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def add(self, name: str, n: int) -> None:
        botctl.provision(token(n), me(n, f"{name.replace('-', '_')}_bot"), name)

    def process_of(self, name: str) -> FakeProcess:
        return self.sup.children[name].process

    def ready(self, name: str, binding: dict | None = None) -> None:
        """模擬機器人連上 Telegram 之後寫出近況檔：和真的機器人一樣，把啟動時拿到的記號原樣寫回去。"""
        process = self.process_of(name)
        state = {
            "pid": process.pid,
            "launch": process.env.get(config.LAUNCH_ENV),
            "username": f"{name}_bot",
            "binding": binding,
        }
        (self.bots / name / "state.json").write_text(json.dumps(state), encoding="utf-8")

    def status(self, name: str) -> dict:
        return json.loads((self.bots / name / "status.json").read_text(encoding="utf-8"))

    def starts_of(self, name: str) -> int:
        return self.events.count(f"啟動 {name}")


class ReconcileTest(SupervisorTestCase):
    def test_a_new_bot_is_started_with_its_own_folder(self):
        self.add("agent-a", 1)
        self.sup.step()
        process = self.process_of("agent-a")
        self.assertEqual(process.env["BOT_DIR"], str(self.bots / "agent-a"))
        self.assertTrue(process.argv[-1].endswith("bot.py"))
        self.assertEqual(self.status("agent-a")["state"], STARTING, "程式開了，但還沒連上 Telegram")

        self.ready("agent-a")
        self.sup.step()
        status = self.status("agent-a")
        self.assertEqual((status["state"], status["pid"]), (RUNNING, process.pid))
        self.sup.step()
        self.assertEqual(self.starts_of("agent-a"), 1, "已經在跑的不會再開一次")

    def test_a_bot_added_later_is_picked_up_without_touching_the_others(self):
        self.add("agent-a", 1)
        self.sup.step()
        self.add("agent-b", 2)  # 業主透過管理機器人新增了一隻
        self.sup.step()
        self.assertEqual((self.starts_of("agent-a"), self.starts_of("agent-b")), (1, 1))
        self.assertFalse(self.process_of("agent-a").terminated)

    def test_a_stale_ready_marker_from_an_earlier_run_does_not_count(self):
        self.add("agent-a", 1)
        (self.bots / "agent-a" / "state.json").write_text('{"pid": 4321}', encoding="utf-8")
        self.sup.step()
        self.assertEqual(self.status("agent-a")["state"], STARTING)

    def test_a_marker_left_by_the_previous_container_does_not_count_even_with_the_same_process_number(self):
        # 全新的容器裡，第一個子程式的程式編號每次都一樣（主機上實測都是 7）；
        # 近況檔在容器換掉之後還留著，所以上一個容器寫的那一份，程式編號會和這一次的剛好相同。
        self.same_pid = 7
        self.add("agent-a", 1)
        self.sup.step()
        self.ready("agent-a")
        self.sup.step()
        self.assertEqual(self.status("agent-a")["state"], RUNNING)
        left_behind = json.loads((self.bots / "agent-a" / "state.json").read_text(encoding="utf-8"))

        self.sup = self.new_supervisor()  # 容器換掉了：檔案都還在，新開的程式拿到同一個程式編號
        self.sup.step()
        process = self.process_of("agent-a")
        self.assertEqual(left_behind["pid"], process.pid, "要測的就是程式編號相同的情況")
        self.assertEqual(self.status("agent-a")["state"], STARTING, "這一次還沒連上，上一個容器留下的近況檔不算數")
        self.assertFalse(supervisor.status_report(["agent-a"])[1], "部署時「等機器人都回來」的檢查不可以在這時候就通過")
        out = io.StringIO()
        with redirect_stdout(out):
            supervisor.main(["--running"])
        self.assertEqual(out.getvalue().strip(), "", "也不可以被列進「上線中」的清單")

        self.ready("agent-a")  # 這一次真的連上了
        self.sup.step()
        self.assertEqual(self.status("agent-a")["state"], RUNNING)
        self.assertTrue(supervisor.status_report(["agent-a"])[1])

    def test_a_bot_that_never_connects_after_a_container_restart_is_never_reported_as_running(self):
        self.same_pid = 7
        self.add("agent-a", 1)
        self.sup.step()
        self.ready("agent-a")
        self.sup.step()

        self.sup = self.new_supervisor()
        seen = set()
        for code in (1, 1, bot.EXIT_CONFLICT):  # 新版一直連不上：當掉、再當掉，最後回報金鑰被別的程式佔用
            self.sup.step()
            seen.add(self.status("agent-a")["state"])
            self.process_of("agent-a").exit(code)
            self.sup.step()
            seen.add(self.status("agent-a")["state"])
            self.now += 5
        self.assertEqual(seen, {STARTING, WAITING, FAILED})
        self.assertEqual(self.starts_of("agent-a"), 4)

    def test_a_marker_left_by_an_earlier_start_in_the_same_container_does_not_count_either(self):
        # 程式編號在同一個容器裡用久了也會繞回來重複，所以這裡同樣不靠它
        self.same_pid = 7
        self.add("agent-a", 1)
        self.sup.step()
        self.ready("agent-a")
        self.sup.step()
        self.process_of("agent-a").exit(1)  # 連上之後當掉了
        self.sup.step()
        self.now += 1
        self.sup.step()  # 重開
        self.assertEqual(self.starts_of("agent-a"), 2)
        self.assertEqual(self.status("agent-a")["state"], STARTING, "上一次啟動寫的近況檔不算數")

    def test_a_marker_written_by_the_version_before_this_fix_does_not_count(self):
        # 舊版的近況檔沒有啟動記號，只有程式編號；換上這一版的那一次部署，主機上留著的就是這種
        self.same_pid = 7
        self.add("agent-a", 1)
        (self.bots / "agent-a" / "state.json").write_text('{"pid": 7, "at": 1760000000, "binding": null}', encoding="utf-8")
        self.sup.step()
        self.assertEqual(self.status("agent-a")["state"], STARTING)

    def test_every_start_gets_a_marker_of_its_own(self):
        self.add("agent-a", 1)
        self.add("agent-b", 2)
        self.sup.step()
        self.process_of("agent-a").exit(1)
        self.sup.step()
        self.now += 1
        self.sup.step()
        markers = [process.env[supervisor.LAUNCH_ENV] for process in self.started]
        self.assertEqual(len(markers), 3)
        self.assertEqual(len(set(markers)), 3, "每一次啟動的記號都要不一樣，不同機器人之間也是")
        self.assertTrue(all(markers))

    def test_a_disabled_bot_is_stopped_gracefully_and_comes_back_when_enabled(self):
        self.add("agent-a", 1)
        self.sup.step()
        process = self.process_of("agent-a")

        botctl.set_disabled("agent-a", True)
        self.sup.step()
        self.assertTrue(process.terminated)
        self.assertFalse(process.killed, "要讓它把手上的訊息處理完，不是強制結束")
        self.assertEqual(self.status("agent-a")["state"], STOPPED)
        self.assertEqual(supervisor.health("agent-a")["state"], DISABLED)
        self.sup.step()
        self.assertEqual(self.starts_of("agent-a"), 1)

        botctl.set_disabled("agent-a", False)
        self.sup.step()
        self.assertEqual(self.starts_of("agent-a"), 2)

    def test_a_changed_token_restarts_the_bot_and_never_runs_two_at_once(self):
        self.add("agent-a", 1)
        self.sup.step()
        botctl.provision(token(1, "B"), me(1, "agent_a_bot"), "agent-a", replace=True)
        self.sup.step()
        self.assertEqual(self.events, ["啟動 agent-a", "請 agent-a 結束", "agent-a 已結束", "啟動 agent-a"])
        self.assertEqual(len([p for p in self.started if p.returncode is None]), 1)

    def test_a_changed_token_is_noticed_even_when_the_file_time_did_not_move(self):
        # Linux 的檔案時間只精確到幾毫秒：緊接著換金鑰時，新舊兩個金鑰檔的修改時間會一模一樣
        self.add("agent-a", 1)
        self.sup.step()
        path = self.bots / "agent-a" / "token"
        before = path.stat()
        botctl.provision(token(1, "B"), me(1, "agent_a_bot"), "agent-a", replace=True)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        self.sup.step()
        self.assertEqual(self.starts_of("agent-a"), 2, "修改時間沒變，也要看得出金鑰換過了")

    def test_a_bot_that_ignores_the_stop_request_is_killed_after_the_deadline(self):
        self.add("agent-a", 1)
        self.sup.step()
        self.process_of("agent-a").hangs = True
        botctl.set_disabled("agent-a", True)
        before = self.now
        self.sup.step()
        self.assertIn("強制結束 agent-a", self.events)
        self.assertGreaterEqual(self.now - before, supervisor.STOP_TIMEOUT_SECONDS)

    def test_folders_that_are_not_bots_are_ignored(self):
        self.add("agent-a", 1)
        for junk in (".removed", ".staging-x", "no-token", "Bad_Name"):
            (self.bots / junk).mkdir()
        (self.bots / "Bad_Name" / "token").write_text(token(9), encoding="utf-8")
        self.sup.step()
        self.assertEqual(self.events, ["啟動 agent-a"])


class CrashTest(SupervisorTestCase):
    def setUp(self):
        super().setUp()
        self.add("agent-a", 1)
        self.sup.step()

    def crash(self, code: int = 1) -> None:
        self.process_of("agent-a").exit(code)
        self.sup.step()

    def test_a_crashed_bot_is_restarted_after_a_growing_delay(self):
        delays = []
        for _ in range(8):
            self.crash()
            self.assertEqual(self.status("agent-a")["state"], WAITING)
            started = self.starts_of("agent-a")
            waited = 0.0
            while self.starts_of("agent-a") == started:
                self.now += 0.5
                waited += 0.5
                self.sup.step()
            delays.append(waited)
        self.assertEqual(delays, [1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 60.0, 60.0])

    def test_the_delay_resets_once_the_bot_has_been_stable(self):
        self.crash()
        self.now += 1
        self.sup.step()
        self.now += supervisor.STABLE_SECONDS
        self.crash()
        self.assertEqual(self.sup.children["agent-a"].next_start - self.now, 1.0)

    def test_ending_without_being_asked_counts_as_a_crash_even_with_code_zero(self):
        self.crash(0)
        self.assertEqual(self.status("agent-a")["state"], WAITING)
        self.now += 1
        self.sup.step()
        self.assertEqual(self.starts_of("agent-a"), 2)

    def test_a_rejected_token_is_not_retried_in_a_loop(self):
        for code in (bot.EXIT_TOKEN_REJECTED, bot.EXIT_CONFIG, bot.EXIT_CONFLICT):
            with self.subTest(code=code):
                starts = self.starts_of("agent-a")
                self.crash(code)
                status = self.status("agent-a")
                self.assertEqual((status["state"], status["last_exit"]), (FAILED, code))
                self.assertEqual(status["reason"], supervisor.NO_RETRY_REASONS[code])
                self.now += 300
                self.sup.step()
                self.assertEqual(self.starts_of("agent-a"), starts, "金鑰沒換之前，重啟也沒用")
                self.now += supervisor.RETRY_FAILED_SECONDS
                self.sup.step()
                self.assertEqual(self.starts_of("agent-a"), starts + 1, "隔很久才再試一次")

    def test_a_new_token_is_tried_right_away_after_a_rejection(self):
        self.crash(bot.EXIT_TOKEN_REJECTED)
        botctl.provision(token(1, "N"), me(1, "agent_a_bot"), "agent-a", replace=True)
        self.sup.step()
        self.assertEqual(self.starts_of("agent-a"), 2)

    def test_one_bot_that_cannot_start_does_not_hold_back_the_others(self):
        self.add("agent-b", 2)
        self.broken.add("agent-b")
        self.sup.step()
        self.assertEqual(self.status("agent-b")["state"], WAITING)
        self.assertIn("啟動不了", self.status("agent-b")["reason"])
        self.add("agent-c", 3)
        self.sup.step()
        self.assertEqual(self.starts_of("agent-c"), 1)
        self.assertIsNone(self.process_of("agent-a").returncode)


class ShutdownTest(SupervisorTestCase):
    def test_everyone_is_asked_to_stop_at_once_and_nothing_is_started_afterwards(self):
        for index, name in enumerate(("agent-a", "agent-b", "agent-c"), start=1):
            self.add(name, index)
        self.sup.step()
        for name in ("agent-a", "agent-b", "agent-c"):
            self.process_of(name).hangs = True  # 都不馬上結束，才看得出「先全部通知，再一起等」
        self.events.clear()
        self.sup.shutdown()
        self.assertEqual(self.events[:3], ["請 agent-a 結束", "請 agent-b 結束", "請 agent-c 結束"])
        self.assertFalse(any(e.startswith("啟動") for e in self.events))
        self.assertEqual(self.status("agent-b")["state"], STOPPED)

    def test_the_total_wait_is_bounded_even_if_several_bots_hang(self):
        for index, name in enumerate(("agent-a", "agent-b"), start=1):
            self.add(name, index)
        self.sup.step()
        for name in ("agent-a", "agent-b"):
            self.process_of(name).hangs = True
        before = self.now
        self.sup.shutdown()
        self.assertLessEqual(self.now - before, supervisor.STOP_TIMEOUT_SECONDS + 1)
        self.assertEqual([p.killed for p in self.started], [True, True])

    def test_run_always_shuts_the_bots_down_on_the_way_out(self):
        self.add("agent-a", 1)
        self.sup.stop_requested.set()  # 一開始就收到停止訊號
        with mock.patch.object(supervisor.signal, "signal") as handlers, mock.patch.object(self.sup, "shutdown") as shutdown:
            self.sup.run()
        shutdown.assert_called_once()
        self.assertEqual(
            {call.args[0] for call in handlers.call_args_list}, {supervisor.signal.SIGTERM, supervisor.signal.SIGINT}
        )

    def test_the_archiver_is_called_now_and_then_and_its_errors_do_not_stop_anything(self):
        calls = []

        def archiver(now):
            calls.append(now)
            raise RuntimeError("磁碟滿了")

        self.sup.archiver = archiver
        self.sup.archive_if_due()
        self.sup.archive_if_due()
        self.assertEqual(calls, [1_760_000_000 + self.now], "隔一段時間才看一次，而且出錯不會往外丟")
        self.now += supervisor.ARCHIVE_CHECK_SECONDS
        self.sup.archive_if_due()
        self.assertEqual(len(calls), 2)


class ReportTest(SupervisorTestCase):
    def test_status_says_who_is_up_and_fails_until_everyone_required_is(self):
        self.add("agent-a", 1)
        self.add("agent-b", 2)
        self.sup.step()
        self.ready("agent-a")
        self.sup.step()

        report, healthy = supervisor.status_report()
        self.assertFalse(healthy, "agent-b 還在啟動中")
        self.assertIn("agent-a　運行中", report)
        self.assertIn("agent-b　啟動中", report)
        self.assertTrue(supervisor.status_report(["agent-a"])[1], "只要求 agent-a 的話就算通過")
        self.assertFalse(supervisor.status_report(["agent-a", "ghost"])[1])

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(supervisor.main(["--running"]), 0)
            self.assertEqual(supervisor.main(["--status", "--require", "agent-a"]), 0)
            self.assertEqual(supervisor.main(["--status"]), 1)
        self.assertEqual(out.getvalue().splitlines()[0], "agent-a")

    def test_while_a_bot_is_coming_back_its_last_reported_account_and_topic_are_still_shown(self):
        # 管理機器人的畫面也讀這裡：機器人重啟的那幾秒（或起不來的時候），不可以把已經綁定的說成「尚未綁定話題」
        topic = {"chat_id": -1001, "thread_id": 7, "chat_title": "後台群組", "topic_name": "客服 A", "bound_at": 1}
        self.add("agent-a", 1)
        self.sup.step()
        self.ready("agent-a", binding=topic)
        self.sup.step()

        self.sup = self.new_supervisor()  # 容器重啟：這一次還沒連上
        self.sup.step()
        info = supervisor.health("agent-a")
        self.assertEqual(info["state"], STARTING, "狀態照實說還在啟動")
        self.assertEqual((info["username"], info["binding"]), ("agent-a_bot", topic), "帳號與話題沿用它上一次回報的")
        self.assertIn("agent-a　啟動中　已綁定話題", supervisor.status_report()[0])

        self.add("agent-b", 2)  # 從來沒有連上過的：沒有近況檔，照實顯示還沒綁定
        self.sup.step()
        info = supervisor.health("agent-b")
        self.assertEqual((info["state"], info["username"], info["binding"]), (STARTING, None, None))

    def test_the_answer_to_a_bind_request_is_passed_on_to_the_manager(self):
        # 管理機器人靠這一項知道它轉交的綁定要求處理得怎樣了（例如還在等被加進後台群組）
        self.add("agent-a", 1)
        self.assertIsNone(supervisor.health("agent-a")["request"])
        note = {"nonce": "n1", "status": "waiting", "reason": "還不在後台群組裡", "at": 1}
        (self.bots / "agent-a" / "state.json").write_text(json.dumps({"pid": 7, "request": note}), encoding="utf-8")
        self.assertEqual(supervisor.health("agent-a")["request"], note)

    def test_disabled_bots_are_listed_but_do_not_fail_the_check(self):
        self.add("agent-a", 1)
        self.add("agent-b", 2)
        botctl.set_disabled("agent-b", True)
        self.sup.step()
        self.ready("agent-a")
        self.sup.step()
        report, healthy = supervisor.status_report()
        self.assertTrue(healthy)
        self.assertIn("agent-b　已停用", report)

    def test_plan_checks_every_config_without_starting_anything(self):
        self.add("agent-a", 1)
        shared = self.bots.parent / "shared.env"
        shared.write_text("STAFF_CHAT_ID=-1001\nOWNER_IDS=297\n", encoding="utf-8")
        report, ok = supervisor.plan_report(shared)
        self.assertTrue(ok)
        self.assertIn("agent-a　設定正常（鎖定後台群組：-1001、業主 1 位）", report)

        shared.write_text("OWNER_IDS=not-a-number\n", encoding="utf-8")
        report, ok = supervisor.plan_report(shared)
        self.assertFalse(ok)
        self.assertIn("設定有問題", report)
        self.assertEqual(self.started, [], "只檢查，不啟動")

    def test_nothing_written_by_the_supervisor_contains_a_token(self):
        self.add("agent-a", 1)
        self.sup.step()
        self.process_of("agent-a").exit(bot.EXIT_TOKEN_REJECTED)
        self.sup.step()
        text = (self.bots / "agent-a" / "status.json").read_text(encoding="utf-8")
        self.assertNotRegex(text, config.TOKEN_PATTERN)

    def test_it_agrees_with_the_bot_about_exit_codes_and_file_names(self):
        self.assertEqual(
            set(supervisor.NO_RETRY_REASONS), {bot.EXIT_CONFLICT, bot.EXIT_TOKEN_REJECTED, bot.EXIT_CONFIG}
        )
        self.assertEqual(supervisor.STATE_FILE, config.STATE_FILE)
        self.assertEqual(supervisor.LAUNCH_ENV, config.LAUNCH_ENV)

    def test_its_log_lines_use_the_configured_timezone_like_the_bots_do(self):
        with mock.patch.object(supervisor.archive, "setup_logging") as setup, mock.patch.object(Supervisor, "run"):
            self.assertEqual(supervisor.main([]), 0)
        setup.assert_called_once_with("supervisor")


class RealProcessTest(unittest.TestCase):
    """用真的程式與真的停止訊號跑一小段（不連網），確認上面那些用假程式測的行為在真的作業系統上成立。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.bots = self.root / "bots"
        self.env = dict(
            os.environ,
            BOTS_DIR=str(self.bots),
            MANAGER_DIR=str(self.root / "manager"),
            ARCHIVE_DIR=str(self.root / "archive"),
            SHARED_ENV=str(self.root / "shared.env"),
        )
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        __import__("logging").getLogger("supervisor").setLevel(100)

    def wait_until(self, condition, seconds: float = 15.0) -> None:
        deadline = time.monotonic() + seconds
        while not condition():
            if time.monotonic() > deadline:
                self.fail("等太久了")
            time.sleep(0.05)

    def test_real_children_receive_the_stop_request_and_finish_on_their_own(self):
        botctl.provision(token(1), me(1, "agent_a_bot"), "agent-a")
        ready = self.root / "ready"
        script = (
            "import pathlib, signal, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            f"pathlib.Path({str(ready)!r}).write_text('ok')\n"
            "time.sleep(60)\n"
        )
        sup = Supervisor(launcher=lambda argv, env, cwd: subprocess.Popen([sys.executable, "-c", script], env=env))
        sup.step()
        process = sup.children["agent-a"].process
        self.addCleanup(lambda: process.poll() is None and process.kill())
        self.wait_until(ready.exists)

        started = time.monotonic()
        sup.shutdown()
        self.assertEqual(process.returncode, 0, "是自己正常結束的，不是被強制結束")
        self.assertLess(time.monotonic() - started, 5)

    def test_a_real_child_is_handed_the_marker_and_only_its_own_report_counts(self):
        botctl.provision(token(1), me(1, "agent_a_bot"), "agent-a")
        state_file = self.bots / "agent-a" / "state.json"
        status_file = self.bots / "agent-a" / "status.json"
        go = self.root / "go"
        # 假裝是機器人：等測試放行（代表「連上 Telegram 了」）才寫近況檔，把啟動時拿到的記號原樣寫回去
        script = (
            "import json, os, pathlib, signal, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            f"while not pathlib.Path({str(go)!r}).exists():\n"
            "    time.sleep(0.02)\n"
            "state = pathlib.Path(os.environ['BOT_DIR']) / 'state.json'\n"
            f"report = {{'pid': os.getpid(), 'launch': os.environ.get({config.LAUNCH_ENV!r})}}\n"
            "state.with_name('state.json.tmp').write_text(json.dumps(report))\n"
            "os.replace(state.with_name('state.json.tmp'), state)\n"
            "time.sleep(60)\n"
        )
        sup = Supervisor(launcher=lambda argv, env, cwd: subprocess.Popen([sys.executable, "-c", script], env=env))
        sup.step()
        process = sup.children["agent-a"].process
        self.addCleanup(lambda: process.poll() is None and process.kill())

        # 一份「上一次留下來」的近況檔，程式編號和現在這個真的程式一模一樣
        state_file.write_text(json.dumps({"pid": process.pid, "launch": "上一次的記號"}), encoding="utf-8")
        sup.step()
        self.assertEqual(json.loads(status_file.read_text(encoding="utf-8"))["state"], STARTING)

        go.write_text("ok", encoding="utf-8")
        self.wait_until(lambda: supervisor.read_json(state_file).get("launch") not in (None, "上一次的記號"))
        sup.step()
        self.assertEqual(json.loads(status_file.read_text(encoding="utf-8"))["state"], RUNNING)
        sup.shutdown()
        self.assertEqual(process.returncode, 0)

    def test_the_supervisor_program_handles_a_failing_bot_and_stops_promptly_when_told(self):
        # 放一隻金鑰檔內容壞掉的機器人：真的 bot.py 會因為設定錯誤馬上結束（不會連網）
        (self.bots / "agent-a").mkdir(parents=True)
        (self.bots / "agent-a" / "token").write_text("這不是金鑰\n", encoding="utf-8")
        root = Path(supervisor.__file__).resolve().parent
        process = subprocess.Popen(
            [sys.executable, "-B", str(root / "supervisor.py")],
            env=self.env, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.addCleanup(lambda: process.poll() is None and process.kill())
        status_file = self.bots / "agent-a" / "status.json"
        self.wait_until(lambda: status_file.exists() and json.loads(status_file.read_text(encoding="utf-8"))["state"] == FAILED)
        status = json.loads(status_file.read_text(encoding="utf-8"))
        self.assertEqual((status["last_exit"], status["reason"]), (bot.EXIT_CONFIG, "設定錯誤"))

        process.send_signal(signal.SIGTERM)  # 容器停止時送來的就是這個訊號
        output, _ = process.communicate(timeout=15)
        self.assertEqual(process.returncode, 0)
        self.assertIn("行程管理結束", output)
        self.assertIn("設定錯誤", output, "機器人自己印出的原因也要留在紀錄裡")


if __name__ == "__main__":
    unittest.main()
