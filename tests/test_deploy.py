"""部署腳本的演練：把 deploy.sh 送到主機執行的那一段，拿到本機用假的 docker 指令跑一遍。

不連主機、不啟動任何容器。演練的是「主機那一端」的每一個決定：金鑰以誰為準、什麼情況不動線上的容器、
新版起不來怎麼換回去、連線在途中斷了會怎樣。名稱都是監督版的（kfm-…），不會碰到同一台主機上的客服中轉原版。
真正的容器行為（映像建不建得起來、機器人連不連得上）要到主機上才知道；真的連線中斷時主機怎麼對待還在跑的程序也是。

主機的 bash 版本沒有確認過，所以這一批要在新舊兩個版本都通過。macOS 內建的是 3.2，在指令前面加上 PATH="/bin:$PATH" 就會用它：
    PATH="/bin:$PATH" .venv/bin/python -m unittest tests.test_deploy
（2026-10-09 就有兩處只在 3.2 出錯：寫不出去的那一行會留在緩衝區，混進之後寫的內容。）
"""
import contextlib
import fcntl
import io
import json
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import threading
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

import botctl
from db import DB

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy.sh"
IMAGE, RELAY, MANAGER = "kfm-relay-bot", "kfm-relay", "kfm-manager"
LATEST, PREV = f"{IMAGE}:latest", f"{IMAGE}:prev"
CHANGES_CONTAINERS = ("stop ", "rm ", "run -d", "start ", "rename ", "update ", "tag ")  # 會動到線上的 docker 指令
# 主機上留下的「最近一次換容器的過程」，頭尾各有一行時間
STARTED = r"^（開始換容器：\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC）$"
ENDED = r"^（主機端的腳本到這裡結束，結束代碼 (\S+)：\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC）$"
WATCHDOG_SECONDS = 120  # 腳本卡住時讓測試失敗、不要一直等下去；只是保險，不拿來判斷結果


def image_id(version: str) -> str:
    return f"sha256:{version}"  # 假的映像編號，樣子和真的一樣有前綴


def token(n: int, secret: str = "A") -> str:
    return f"{10_000_000 + n}:" + secret * 35  # 執行時才組出來的假金鑰


def me(n: int, username: str) -> dict:
    return {"id": 10_000_000 + n, "is_bot": True, "first_name": username, "username": username}


@unittest.skipUnless(DEPLOY.exists(), "映像裡沒有部署腳本，略過")
class DeployRehearsal(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.host = Path(folder.name) / "host"  # 假裝是主機上的 /srv/kfm-relay-bot
        self.host.mkdir()
        self.state_file = Path(folder.name) / "docker.json"
        # 一台部署過幾次的主機：現役的映像是 v2，上一版是 v1
        self.write_state({
            "images": {LATEST: image_id("v2"), PREV: image_id("v1")}, "store": [image_id("v1"), image_id("v2")],
            "containers": {}, "scenario": {},
        })

        self.fakebin = fakebin = Path(folder.name) / "bin"
        fakebin.mkdir()
        scripts = {
            "docker": f'#!/bin/sh\nexec "{os.sys.executable}" -B "{ROOT / "tests" / "fake_docker.py"}" "$@"\n',
            "free": '#!/bin/sh\nprintf "               total  used  free  shared  buff/cache  available\\nMem:  7947  600  300  1  7000  7000\\n"\n',
            "chown": "#!/bin/sh\nexit 0\n",  # 本機沒有那個使用者編號，也不需要真的改擁有者
            "sleep": "#!/bin/sh\nexit 0\n",  # 演練時不必真的等
            # 「等機器人回來」只查 3 輪：假的容器狀態不會隨時間改變，查滿 45 輪只是多花時間
            "seq": '#!/bin/sh\nprintf "1\\n2\\n3\\n"\n',
        }
        for name, body in scripts.items():
            (fakebin / name).write_text(body, encoding="utf-8")
            (fakebin / name).chmod(0o755)
        self.env = dict(
            os.environ,
            PATH=f"{fakebin}:{os.environ['PATH']}",
            FAKE_DOCKER_STATE=str(self.state_file),
            IMAGE=IMAGE, RELAY_NAME=RELAY, MANAGER_NAME=MANAGER, REMOTE_DIR=str(self.host), RUN_UID="10003",
        )
        text = DEPLOY.read_text(encoding="utf-8")
        self.script = re.search(r"<<'REMOTE'\n(.*)\nREMOTE\n", text, re.S).group(1)

    # ---------- 佈置「主機」 ----------

    def state(self) -> dict:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def write_state(self, state: dict) -> None:
        self.state_file.write_text(json.dumps(state), encoding="utf-8")

    def scenario(self, **settings) -> None:
        state = self.state()
        state["scenario"].update(settings)
        self.write_state(state)

    def container(self, name: str, *, running: bool = True, image: str = PREV, **labels) -> None:
        """佈置一個原本就在主機上的容器。它用的是「當時」那個名稱指向的映像，之後名稱改指別的也不會變。"""
        state = self.state()
        state["containers"][name] = {
            "image": image, "image_id": state["images"][image], "labels": {"app": IMAGE, **labels}, "mounts": [],
            "program": [], "restart": "unless-stopped", "running": running, "restart_count": 0,
            "output": [f"（{name} 的紀錄：用映像 {state['images'][image]} 啟動）"],
        }
        self.write_state(state)

    def online(self, version: str = "v2") -> None:
        """佈置一台這一套的兩個容器都在跑的主機，兩個用的都是現役的映像。"""
        self.assertEqual(self.tagged(LATEST), version)
        self.put_slot("bots", "agent-a", 1)
        self.put_manager("manager")
        self.container(RELAY, role="relay", image=LATEST)
        self.container(MANAGER, role="manager", image=LATEST)
        self.scenario(ready=["agent-a"])

    def build(self, version: str) -> None:
        """模擬第 2 步（上傳程式並建置映像）：只讓 :latest 指向新建好的映像，不動 :prev。

        第 2 步是本機組好指令交給 ssh 的，這裡演練不到；它「不可以動 :prev」由 meta-tests/structure 檢查。
        """
        state = self.state()
        state["images"][LATEST] = image_id(version)
        if image_id(version) not in state["store"]:
            state["store"].append(image_id(version))
        self.write_state(state)

    def tagged(self, name: str) -> str | None:
        """某個名稱（:latest 或 :prev）現在指向哪一版。"""
        value = self.state()["images"].get(name)
        return value.removeprefix("sha256:") if value else None

    def running_versions(self) -> dict[str, str]:
        """線上每個運行中的容器實際在用哪一版映像。"""
        return {
            name: container["image_id"].removeprefix("sha256:")
            for name, container in self.state()["containers"].items() if container["running"]
        }

    def kept_images(self) -> list[str]:
        """主機上還留著哪些版本的映像（有沒有名稱都算）。"""
        return sorted(value.removeprefix("sha256:") for value in self.state()["store"])

    def saved_log(self, name: str) -> str:
        return (self.host / "logs" / name).read_text(encoding="utf-8")

    def put_slot(self, where: str, name: str, n: int, secret: str = "A") -> None:
        """在主機的 bots/ 或暫存區 incoming/bots/ 放一隻機器人。"""
        folder = self.host / where
        folder.mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(os.environ, {"BOTS_DIR": str(folder), "MANAGER_DIR": str(self.host / "no-manager")}):
            botctl.provision(token(n, secret), me(n, f"{name.replace('-', '_')}_bot"), name)

    def put_manager(self, where: str = "incoming/manager", secret: str = "M") -> None:
        botctl.write_secret(self.host / where / "token", token(99, secret))

    def put_database(self, slot: str) -> None:
        db = DB(str(self.host / "bots" / slot / "data" / "relay.db"))
        db.set_binding(-1001, 7, "後台群組", "客服 A", 297, "hash", 1)
        db.close()

    def run_remote(self, script: str | None = None) -> subprocess.CompletedProcess:
        script = self.script if script is None else script
        done = subprocess.run(["bash", "-s"], input=script, env=self.env, capture_output=True, text=True)
        self.output = done.stdout + done.stderr
        return done

    def deploy_interrupted(
        self, at: str, *, hang_up: bool = True, send: int | None = None, meanwhile: Callable[[], None] | None = None
    ) -> int:
        """跑主機端的腳本；它跑到以 at 開頭的 docker 指令時，讓接收輸出的那一端結束（就像連線中斷），再讓它繼續。

        回傳腳本的結束代碼。真的連線中斷時，主機上的連線程序會把「接收腳本輸出」的那一頭關掉，這裡做的是同一件事。
        什麼時候算「跑到了」「全部結束了」都靠管線通知，不靠等待的秒數，也不看程式編號：
        假的 docker 跑到指定的指令時通知這邊，並停在那裡等放行；腳本與它開出來的所有程序都握著 alive 的另一頭，
        全部結束，這邊才會讀到結尾（主機上的紀錄檔這時候也一定寫完了）。
        hang_up=False 是連線還在，輸出照常接收（存在 self.output）；send 是這時候另外送給整組程序的訊號；
        meanwhile 是腳本停在那個指令的期間要做的事（例如再部署一次）。
        """
        self.scenario(pause_at=at)
        screen, screen_w = os.pipe()  # 腳本的輸出；screen 這一頭就是「連線的那一端」
        reached, reached_w = os.pipe()
        go_on_r, go_on = os.pipe()
        alive, alive_w = os.pipe()
        # 交給腳本的三頭換到 50 號以後：個位數的編號腳本自己會用（9 號握著「一次只能有一個在換容器」的鎖）
        low = (reached_w, go_on_r, alive_w)
        reached_w, go_on_r, alive_w = (fcntl.fcntl(fd, fcntl.F_DUPFD, 50) for fd in low)
        for fd in low:
            os.close(fd)
        self.remote = proc = subprocess.Popen(
            ["bash", "-s"], stdin=subprocess.PIPE, stdout=screen_w, stderr=screen_w,
            env=dict(self.env, FAKE_DOCKER_MEETING=f"{reached_w},{go_on_r}"),
            pass_fds=(reached_w, go_on_r, alive_w), start_new_session=True,
            # 跑測試的程式若是本來就不理會掛斷訊號（例如用 nohup 啟動），腳本會跟著不理會，掛斷那一項就白測了
            preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
        )
        for fd in (screen_w, reached_w, go_on_r, alive_w):
            os.close(fd)
        mine = {screen, reached, go_on, alive}

        def feed() -> None:  # 和真的連線一樣，整段腳本一開始就全部送過去
            with contextlib.suppress(OSError):
                proc.stdin.write(self.script.encode("utf-8"))
                proc.stdin.close()

        feeder = threading.Thread(target=feed, daemon=True)
        feeder.start()
        try:
            ready, _, _ = select.select([reached, alive], [], [], WATCHDOG_SECONDS)
            self.assertIn(reached, ready, f"腳本沒有跑到「docker {at}」：不是先結束了，就是卡住了")
            os.read(reached, 1)
            if hang_up:
                os.close(screen)
                mine.discard(screen)
            if send is not None:
                os.killpg(proc.pid, send)
            if meanwhile is not None:
                meanwhile()
            os.write(go_on, b"1")
            seen = b""
            while screen in mine:  # 連線還在：把輸出讀到結尾
                self.assertTrue(select.select([screen], [], [], WATCHDOG_SECONDS)[0], "主機端的腳本一直沒有結束")
                chunk = os.read(screen, 65536)
                if not chunk:
                    break
                seen += chunk
            self.assertTrue(select.select([alive], [], [], WATCHDOG_SECONDS)[0], "主機端的腳本一直沒有結束")
            self.output = seen.decode("utf-8", "replace")
            return proc.wait()
        finally:
            if proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            for fd in mine:
                os.close(fd)
            feeder.join()

    def deploy_log(self) -> str:
        """主機上留下的、最近一次換容器的過程。"""
        return self.saved_log("deploy.log")

    def recorded_exit_code(self) -> str:
        """過程的最後一行記下的結束代碼。"""
        last = self.deploy_log().splitlines()[-1]
        self.assertRegex(last, ENDED)
        return re.match(ENDED, last).group(1)

    def kill_the_output_keeper(self) -> None:
        """把「轉送輸出的那個 python」強制結束（腳本這時候停在某個 docker 指令上，所以它一定還在）。"""
        found = subprocess.run(["pgrep", "-g", str(self.remote.pid), "-f", r"outputs\.remove"], capture_output=True, text=True)
        pids = [int(pid) for pid in found.stdout.split()]
        self.assertEqual(len(pids), 1, f"應該剛好找到一個轉送輸出的程式：{found.stdout!r} {found.stderr!r}")
        os.kill(pids[0], signal.SIGKILL)

    def run_this_end(self, code: int) -> subprocess.CompletedProcess:
        """本機這一端「送出腳本、接住結束代碼」那幾行，照 deploy.sh 原樣跑一遍；ssh 換成只把腳本讀完、回報指定代碼的假指令。"""
        text = DEPLOY.read_text(encoding="utf-8")
        tail = text[text.index("\nset +e\nssh ") :]
        script = self.host.parent / "this-end.sh"
        script.write_text("set -euo pipefail\nHOST=fake-host.invalid\nIMAGE=x RELAY_NAME=x MANAGER_NAME=x REMOTE_DIR=/somewhere RUN_UID=1\n" + tail, encoding="utf-8")
        (self.fakebin / "ssh").write_text(f'#!/bin/sh\ncat > "{self.host.parent}/sent.sh"\nexit {code}\n', encoding="utf-8")
        (self.fakebin / "ssh").chmod(0o755)
        return subprocess.run(["bash", str(script)], env=self.env, capture_output=True, text=True)

    def assert_the_host_kept_what_was_shown(self, shown: str) -> None:
        lines = self.deploy_log().splitlines(keepends=True)
        self.assertRegex(lines[0], STARTED)
        self.assertRegex(lines[-1], ENDED)
        self.assertEqual("".join(lines[1:-1]), shown[shown.index("==> 5/5 換上新的容器") :], "要和畫面上看到的一字不差")

    def deploy(self, expect: int = 0) -> str:
        done = self.run_remote()
        self.assertEqual(done.returncode, expect, self.output)
        return self.output

    def host_token(self, slot: str) -> str:
        return (self.host / "bots" / slot / "token").read_text(encoding="utf-8").strip()

    # ---------- 第一次放上去 ----------

    def test_a_fresh_host_gets_both_containers_with_the_right_mounts(self):
        self.put_slot("incoming/bots", "agent-a", 1)
        self.put_manager()
        (self.host / "incoming" / "shared.env").write_text("OWNER_IDS=297\n", encoding="utf-8")
        self.scenario(ready=["agent-a"])

        output = self.deploy()

        containers = self.state()["containers"]
        self.assertEqual(sorted(containers), [MANAGER, RELAY])
        relay, manager = containers[RELAY], containers[MANAGER]
        self.assertEqual((relay["program"], relay["labels"]["role"]), (["python", "supervisor.py"], "relay"))
        self.assertEqual((manager["program"], manager["labels"]["role"]), (["python", "manager.py"], "manager"))
        self.assertEqual(relay["restart"], "unless-stopped")
        relay_mounts = "\n".join(relay["mounts"])
        self.assertIn(f"{self.host}/bots:/app/bots", relay_mounts)
        self.assertNotIn("manager", relay_mounts, "客服機器人的容器不可以讀得到管理機器人的金鑰")
        self.assertIn(f"{self.host}/manager:/app/manager", "\n".join(manager["mounts"]))
        self.assertIn(f"{self.host}/shared.env:/app/shared.env:ro", relay["mounts"])

        self.assertEqual(self.host_token("agent-a"), token(1))
        self.assertEqual((self.host / "manager" / "token").read_text(encoding="utf-8").strip(), token(99, "M"))
        self.assertEqual(stat.S_IMODE((self.host / "bots" / "agent-a" / "token").stat().st_mode), 0o600)
        self.assertFalse((self.host / "incoming").exists(), "暫存區用完要清掉，金鑰不能留在那裡")
        self.assertIn("agent-a：新加入", output)
        self.assertNotRegex(output, r"\d{6,12}:[A-Za-z0-9_-]{30,}", "部署的輸出不可以出現金鑰")

    def test_without_a_manager_token_only_the_relay_container_runs(self):
        self.put_slot("bots", "agent-a", 1)
        output = self.deploy()
        self.assertEqual(sorted(self.state()["containers"]), [RELAY])
        self.assertIn("主機上沒有管理機器人的金鑰", output)

    # ---------- 誰說了算 ----------

    def test_a_token_already_on_the_host_is_never_overwritten(self):
        self.put_slot("bots", "agent-a", 1, "H")  # 業主在 Telegram 裡換過的金鑰
        self.put_slot("incoming/bots", "agent-a", 1, "L")  # 開發者電腦上的舊金鑰
        self.put_slot("incoming/bots", "agent-b", 2)
        output = self.deploy()
        self.assertEqual(self.host_token("agent-a"), token(1, "H"))
        self.assertEqual(self.host_token("agent-b"), token(2))
        self.assertIn("agent-a：主機上已經有了，沿用主機上的金鑰（沒有覆蓋）", output)
        self.assertFalse((self.host / "incoming").exists())

    def test_a_bot_missing_its_identity_file_on_the_host_gets_one_but_keeps_its_token(self):
        self.put_slot("bots", "agent-a", 1, "H")
        (self.host / "bots" / "agent-a" / "bot.json").unlink()  # 主機上缺了基本資料檔（名稱、帳號）
        self.put_slot("incoming/bots", "agent-a", 1, "L")
        self.deploy()
        self.assertEqual(self.host_token("agent-a"), token(1, "H"))
        self.assertIn("agent_a_bot", (self.host / "bots" / "agent-a" / "bot.json").read_text(encoding="utf-8"))

    def test_shared_settings_and_manager_token_follow_the_developers_copy_when_present(self):
        (self.host / "shared.env").write_text("OWNER_IDS=1\n", encoding="utf-8")
        self.put_manager("manager", "O")
        self.put_slot("bots", "agent-a", 1)

        self.deploy()  # 本機沒有上傳任何東西：沿用主機上的
        self.assertEqual((self.host / "shared.env").read_text(encoding="utf-8"), "OWNER_IDS=1\n")
        self.assertEqual((self.host / "manager" / "token").read_text(encoding="utf-8").strip(), token(99, "O"))

        (self.host / "incoming").mkdir()
        (self.host / "incoming" / "shared.env").write_text("OWNER_IDS=297\n", encoding="utf-8")
        self.put_manager("incoming/manager", "N")
        self.deploy()
        self.assertEqual((self.host / "shared.env").read_text(encoding="utf-8"), "OWNER_IDS=297\n")
        self.assertEqual((self.host / "manager" / "token").read_text(encoding="utf-8").strip(), token(99, "N"))

    # ---------- 什麼情況不動線上的容器 ----------

    def test_failing_tests_inside_the_image_leave_everything_as_it_was(self):
        self.online("v2")
        self.build("v3")
        self.scenario(tests_fail=True)
        output = self.deploy(expect=1)
        self.assertIn("映像內測試失敗", output)
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"})
        self.assertFalse(any(line.startswith(CHANGES_CONTAINERS) for line in self.state()["log"]))
        self.assertEqual(self.tagged(PREV), "v1", "被關卡擋下的部署不可以動上一版")

    def test_settings_the_new_version_cannot_read_leave_everything_as_it_was(self):
        self.online("v2")
        self.build("v3")
        (self.host / "shared.env").write_text("OWNER_IDS=不是數字\n", encoding="utf-8")
        output = self.deploy(expect=1)
        self.assertIn("新版讀不懂主機上的設定", output)
        self.assertIn("OWNER_IDS", output)
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"})
        self.assertFalse(any(line.startswith(CHANGES_CONTAINERS) for line in self.state()["log"]))

    # ---------- 再次部署 ----------

    def test_a_redeploy_backs_up_the_databases_and_stops_the_old_one_before_starting_the_new_one(self):
        self.online("v2")
        self.put_database("agent-a")
        self.build("v3")
        self.deploy()
        backups = list((self.host / "bots" / "agent-a" / "data" / "backups").glob("relay-*.db"))
        self.assertEqual(len(backups), 1, "換之前要先備份資料庫")
        log = self.state()["log"]
        stopped = log.index(f"stop -t 60 {RELAY}")
        started = next(i for i, line in enumerate(log) if line.startswith("run -d") and "role=relay" in line)
        self.assertLess(stopped, started, "舊的一定要先停，新的才能開：同一把金鑰不能有兩個程式同時收訊息")
        self.assertEqual(self.running_versions(), {RELAY: "v3", MANAGER: "v3"})

    def test_a_database_that_cannot_be_backed_up_halts_the_deploy_before_anything_is_stopped(self):
        # 備份是更換前的保險：做不成就不換。
        # 靠的是「指令失敗就停」在換容器那一步裡仍然有效；那一步包成函式之後，呼叫的寫法不對它就會悄悄失效。
        self.online("v2")
        self.build("v3")
        broken = self.host / "bots" / "agent-a" / "data" / "relay.db"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_bytes(b"this is not a database")
        self.deploy(expect=1)
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"})
        self.assertFalse(any(line.startswith(CHANGES_CONTAINERS) for line in self.state()["log"]), "舊的沒有停，也沒有新的容器")
        self.assertEqual(self.tagged(PREV), "v1")
        self.assertEqual(self.recorded_exit_code(), "1", "過程裡沒有「部署失敗」那一行時，也要看得出不是成功")

    def test_a_redeploy_waits_for_the_bots_that_were_running_before(self):
        for index, slot in enumerate(("agent-a", "agent-b"), start=1):
            self.put_slot("bots", slot, index)
        self.put_manager("manager")
        self.container(RELAY, role="relay", image=f"{IMAGE}:latest")
        self.container(MANAGER, role="manager", image=f"{IMAGE}:latest")
        self.scenario(ready=["agent-a", "agent-b"])

        output = self.deploy()
        self.assertIn("原本在跑的客服機器人：agent-a agent-b", output)
        self.assertTrue(any("--require agent-a agent-b" in line for line in self.state()["log"]))
        self.assertEqual({c["image"] for c in self.state()["containers"].values()}, {image_id("v2")}, "新容器是用映像編號啟動的，不是用名稱")

    def test_a_redeploy_that_does_not_come_up_goes_back_to_the_previous_image(self):
        self.online("v2")
        self.deploy()

        self.build("v3")
        self.scenario(relay_crashes=True)  # 這一版一啟動就反覆重啟
        output = self.deploy(expect=1)
        containers = self.state()["containers"]
        self.assertEqual(sorted(containers), [MANAGER, RELAY])
        self.assertEqual({c["image"] for c in containers.values()}, {image_id("v2")}, "換回時用的是記下的編號，不是名稱")
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"}, "換回的是更換前線上在跑的那一版")
        self.assertIn("已用上一版的映像重新啟動", output)
        self.assertIn("部署失敗，線上已換回上一版", output)

    def test_a_brand_new_manager_that_is_not_ready_yet_does_not_fail_the_deploy(self):
        self.put_slot("bots", "agent-a", 1)
        self.put_manager()
        self.container(RELAY, role="relay", image=f"{IMAGE}:latest")
        self.scenario(ready=["agent-a"], manager_ready=False)
        output = self.deploy()
        self.assertEqual(sorted(self.state()["containers"]), [MANAGER, RELAY])
        self.assertIn("管理機器人還沒連上 Telegram", output)

    def test_a_manager_that_was_running_must_come_back(self):
        self.online("v2")
        self.build("v3")
        self.scenario(manager_ready=False)
        output = self.deploy(expect=1)
        self.assertIn("部署失敗", output)
        self.assertEqual({c["image"] for c in self.state()["containers"].values()}, {image_id("v2")})
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"})

    # ---------- 上一版（:prev）到底是哪一個映像 ----------

    def test_prev_is_what_was_really_online_not_the_image_a_gate_rejected(self):
        # 2026-10-09 實際發生過：第一次被映像內測試擋下，重試後 :prev 指向的是沒通過測試的那個映像
        self.online("v2")
        self.build("v3")
        self.scenario(tests_fail=True)
        self.deploy(expect=1)
        self.assertEqual((self.tagged(LATEST), self.tagged(PREV)), ("v3", "v1"), "被擋下的這一次不動上一版")
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"}, "線上沒有被更動")

        self.build("v4")  # 修好之後重試
        self.scenario(tests_fail=False)
        output = self.deploy()
        self.assertEqual(self.tagged(PREV), "v2", "上一版＝更換前線上實際在跑的那一版，不是被擋下的 v3")
        self.assertEqual(self.running_versions(), {RELAY: "v4", MANAGER: "v4"})
        self.assertEqual(self.kept_images(), ["v2", "v4"], "沒有名稱也沒在用的（v1、被擋下的 v3）才清掉")
        self.assertIn("線上在跑的映像（v2）已標成上一版（:prev）；這次要換上的是 v4", output)

    def test_a_retry_that_does_not_come_up_goes_back_to_what_was_online_not_to_the_rejected_image(self):
        self.online("v2")
        self.build("v3")
        self.scenario(tests_fail=True)
        self.deploy(expect=1)

        self.build("v4")
        self.scenario(tests_fail=False, relay_crashes=True)  # 這次過了關卡，但新容器起不來
        output = self.deploy(expect=1)
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"}, "自動換回啟動的不可以是沒通過關卡的 v3")
        self.assertEqual(self.tagged(PREV), "v2")
        self.assertIn("已用上一版的映像重新啟動", output)

    def test_prev_is_only_tagged_after_both_gates_and_before_anything_is_stopped(self):
        self.online("v2")
        self.build("v3")
        self.deploy()
        log = self.state()["log"]
        tagged = log.index(f"tag {image_id('v2')} {PREV}")
        gates = [i for i, line in enumerate(log) if line.startswith("run --rm")]
        self.assertEqual(len(gates), 2, "兩道關卡：映像內測試、用新映像讀一次主機上的資料")
        self.assertLess(max(gates), tagged)
        self.assertLess(tagged, min(i for i, line in enumerate(log) if line.startswith("stop ")))
        self.assertEqual(len([line for line in log if line.startswith("tag ")]), 1)

    def test_a_deploy_that_only_changes_settings_leaves_prev_alone(self):
        # 程式沒有變動時，建置出來的就是線上在跑的那個映像。這時候要是照樣把它標成上一版，
        # 真正的上一版（v1）就沒有名稱了，會在最後清除舊映像時被清掉。
        self.online("v2")
        (self.host / "incoming").mkdir()
        (self.host / "incoming" / "shared.env").write_text("OWNER_IDS=297\n", encoding="utf-8")
        output = self.deploy()
        self.assertEqual((self.tagged(LATEST), self.tagged(PREV)), ("v2", "v1"))
        self.assertEqual(self.kept_images(), ["v1", "v2"], "真正的上一版還在，沒有被清掉")
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"})
        self.assertFalse(any(line.startswith("tag ") for line in self.state()["log"]))
        self.assertIn("這次的映像和線上在跑的相同（v2），上一版（:prev）維持原狀", output)

    def test_when_the_image_did_not_change_a_failed_deploy_restarts_that_same_image(self):
        # 映像沒有變，問題就不在映像；退到更舊的 v1 反而要冒「舊程式讀新資料」的風險，所以用同一個映像啟動回去
        self.online("v2")
        self.scenario(manager_ready=False)
        output = self.deploy(expect=1)
        containers = self.state()["containers"]
        self.assertEqual({c["image"] for c in containers.values()}, {image_id("v2")}, "用的是記下來的編號，不是 :latest 這個名稱")
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"})
        self.assertEqual(self.tagged(PREV), "v1", "上一版還是原本那一個")
        self.assertIn("這次的映像和更換前相同，已用同一個映像重新啟動", output)
        self.assertIn("部署失敗，線上已用和更換前相同的映像重新啟動", output)
        self.assertNotIn("線上已換回上一版", output)

    def test_after_a_rollback_the_next_deploy_still_knows_what_is_online(self):
        self.online("v2")
        self.build("v3")
        self.scenario(relay_crashes=True)
        self.deploy(expect=1)  # 換回之後：線上跑的是 :prev（v2），:latest 指著沒起來的 v3
        self.assertEqual((self.tagged(LATEST), self.tagged(PREV)), ("v3", "v2"))
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"})

        self.build("v4")
        self.scenario(relay_crashes=False)
        self.deploy()
        self.assertEqual((self.tagged(LATEST), self.tagged(PREV)), ("v4", "v2"), "上一版仍然是線上跑過的 v2，不是沒起來的 v3")
        self.assertEqual(self.running_versions(), {RELAY: "v4", MANAGER: "v4"})
        self.assertEqual(self.kept_images(), ["v2", "v4"])

    def test_with_only_the_manager_online_its_image_is_the_previous_one(self):
        self.put_slot("bots", "agent-a", 1)
        self.put_manager("manager")
        self.container(MANAGER, role="manager", image=LATEST)
        self.build("v3")
        self.scenario(ready=["agent-a"])
        self.deploy()
        self.assertEqual(self.tagged(PREV), "v2")

    def test_with_nothing_online_before_a_failed_deploy_does_not_start_some_old_image(self):
        # 主機上留著一個很久以前的 :prev，但更換前線上根本沒有容器：它不是「上一版」，不可以被自動啟動
        self.put_slot("bots", "agent-a", 1)
        self.build("v3")
        self.scenario(relay_crashes=True)
        output = self.deploy(expect=1)
        self.assertEqual(self.state()["containers"], {})
        self.assertEqual(self.tagged(PREV), "v1")
        self.assertIn("更換前線上沒有這一套的容器，上一版（:prev）維持原狀", output)
        self.assertIn("部署失敗，更換前線上沒有這一套的容器，沒有上一版可以換回", output)
        self.assertNotIn("線上已換回上一版", output)

    def test_if_prev_cannot_be_tagged_nothing_online_is_touched(self):
        self.online("v2")
        self.build("v3")
        self.scenario(tag_fails=True)
        output = self.deploy(expect=1)
        self.assertIn("已停止部署；線上的容器沒有被更動", output)
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"})
        self.assertFalse(any(line.startswith(("stop ", "rm ", "run -d")) for line in self.state()["log"]))

    # ---------- 新的容器連建都建不起來 ----------

    def test_a_container_that_cannot_even_be_created_is_rolled_back_too(self):
        self.online("v2")
        self.build("v3")
        self.scenario(run_fails=[image_id("v3")])
        output = self.deploy(expect=1)
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"}, "不可以停在舊容器已移除、新的又沒有的狀態")
        self.assertIn("已用上一版的映像重新啟動", output)
        self.assertFalse(any("--status" in line for line in self.state()["log"]), "容器沒建起來就不必等了")

    def test_when_the_previous_image_cannot_be_started_either_the_script_says_so(self):
        self.online("v2")
        self.scenario(run_fails=[image_id("v2")])
        output = self.deploy(expect=1)
        self.assertEqual(self.running_versions(), {})
        self.assertIn("部署失敗，更換前的那一版也啟動不了", output)
        self.assertNotIn("已換回", output)
        self.assertNotIn("重新啟動。", output)

    def test_a_manager_that_cannot_be_created_rolls_both_containers_back(self):
        self.online("v2")
        self.build("v3")
        self.scenario(manager_run_fails=[image_id("v3")])  # 客服機器人的容器建好了，管理機器人的建不起來
        output = self.deploy(expect=1)
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"}, "兩個容器要一起換回，不可以一新一舊")
        self.assertIn("已用上一版的映像重新啟動", output)
        self.assertIn(f"用映像 {image_id('v3')} 啟動", self.saved_log("relay.failed.log"))

    def test_a_half_created_container_left_by_a_failed_start_does_not_block_the_rollback(self):
        # 真的 docker 在「建立好了、啟動失敗」時會留下一個沒在跑的容器，名稱也被它佔住
        self.online("v2")
        self.build("v3")
        self.scenario(run_fails=[image_id("v3")], failed_run_leaves_container=True)
        output = self.deploy(expect=1)
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"})
        self.assertIn("已用上一版的映像重新啟動", output)
        self.assertFalse((self.host / "logs" / "relay.failed.log").exists(), "沒有啟動過的容器沒有紀錄，不留空檔案")
        self.assertIn(f"用映像 {image_id('v2')} 啟動", self.saved_log("relay.previous.log"))

    def test_after_a_rollback_that_also_failed_the_next_deploy_recovers_and_keeps_the_saved_log(self):
        self.online("v2")
        self.build("v3")
        self.scenario(run_fails=[image_id("v3"), image_id("v2")], failed_run_leaves_container=True)
        output = self.deploy(expect=1)
        self.assertIn("部署失敗，更換前的那一版也啟動不了", output)
        self.assertEqual(self.running_versions(), {})
        self.assertEqual(list(self.state()["containers"]), [RELAY], "只剩換回時建到一半的那一個")

        self.build("v4")
        self.scenario(run_fails=[])
        self.deploy()
        self.assertEqual(self.running_versions(), {RELAY: "v4", MANAGER: "v4"})
        self.assertEqual(self.tagged(PREV), "v2", "上一版仍然是最後一個在線上跑過的 v2")
        text = self.saved_log("relay.previous.log")
        self.assertIn(f"用映像 {image_id('v2')} 啟動", text, "建到一半的容器沒有紀錄，不可以拿空的蓋掉先前存的")
        self.assertIn("已正常結束", text)

    # ---------- 換下來的紀錄 ----------

    def test_the_previous_logs_are_saved_after_the_stop_and_before_the_removal(self):
        self.online("v2")
        self.build("v3")
        self.deploy()
        log = self.state()["log"]
        for name, file in ((RELAY, "relay.previous.log"), (MANAGER, "manager.previous.log")):
            with self.subTest(name):
                stopped, saved, removed = log.index(f"stop -t 60 {name}"), log.index(f"logs {name}"), log.index(f"rm {name}")
                self.assertLess(stopped, saved, "還沒停止就存，存不到它結束時寫的那幾行")
                self.assertLess(saved, removed, "移除之後就讀不到了")
                text = self.saved_log(file)
                self.assertIn(f"用映像 {image_id('v2')} 啟動", text, "存的是被換下來那一版的紀錄")
                self.assertIn("已正常結束", text, "要看得到它是怎麼結束的")
        saved = sorted(p.name for p in (self.host / "logs").iterdir())
        self.assertEqual(saved, ["deploy.lock", "deploy.log", "manager.previous.log", "relay.previous.log"])

    def test_a_new_version_that_did_not_come_up_keeps_its_own_log(self):
        self.online("v2")
        self.build("v3")
        self.scenario(relay_crashes=True)
        self.deploy(expect=1)
        self.assertIn(f"用映像 {image_id('v2')} 啟動", self.saved_log("relay.previous.log"), "上一版的紀錄沒有被蓋掉")
        self.assertIn(f"用映像 {image_id('v3')} 啟動", self.saved_log("relay.failed.log"))
        self.assertIn(f"用映像 {image_id('v3')} 啟動", self.saved_log("manager.failed.log"))

    def test_a_container_that_does_not_exist_does_not_wipe_the_log_saved_earlier(self):
        self.put_slot("bots", "agent-a", 1)
        (self.host / "logs").mkdir()
        (self.host / "logs" / "relay.previous.log").write_text("上一次存下來的紀錄\n", encoding="utf-8")
        self.deploy()
        self.assertEqual(self.saved_log("relay.previous.log"), "上一次存下來的紀錄\n")
        kept = sorted(p.name for p in (self.host / "logs").iterdir())
        self.assertEqual(kept, ["deploy.lock", "deploy.log", "relay.previous.log"], "不留下暫存檔")

    # ---------- 上一次留下來的狀態 ----------

    def test_status_left_by_the_previous_containers_is_cleared_before_the_new_ones_start(self):
        # 行程管理若是被強制結束的，狀態檔會停在「運行中」；新的行程管理還沒重寫之前，檢查不可以讀到它
        self.online("v2")
        folder = self.host / "bots" / "agent-a"
        (folder / "status.json").write_text('{"state": "running", "pid": 7}', encoding="utf-8")
        (folder / "state.json").write_text('{"pid": 7, "username": "agent_a_bot", "binding": null}', encoding="utf-8")
        botctl.write_secret(self.host / "manager" / "state.json", '{"username": "manager_bot", "owners": 1}')
        self.build("v3")
        self.deploy()
        self.assertFalse((folder / "status.json").exists())
        self.assertFalse((self.host / "manager" / "state.json").exists())
        self.assertTrue((folder / "state.json").exists(), "機器人上一次回報的帳號與話題留著給畫面用；算不算上線由啟動記號決定")

    def test_status_that_cannot_be_cleared_does_not_stop_the_deploy_between_the_old_and_the_new_containers(self):
        # 這一步排在「舊容器已經移除、新的還沒啟動」之間：它失敗時腳本若就此停下，線上會沒有任何容器，也不會換回
        self.online("v2")
        (self.host / "bots" / "agent-a" / "status.json").mkdir()  # 不是檔案，刪不掉
        self.build("v3")
        output = self.deploy()
        self.assertEqual(self.running_versions(), {RELAY: "v3", MANAGER: "v3"})
        self.assertIn("上一次留下的狀態檔清不掉", output)

    def test_a_failed_cleanup_of_old_images_does_not_make_a_good_deploy_look_failed(self):
        self.online("v2")
        self.build("v3")
        self.scenario(prune_fails=True)
        output = self.deploy()
        self.assertEqual(self.running_versions(), {RELAY: "v3", MANAGER: "v3"})
        self.assertIn("清除舊映像沒有成功", output)
        self.assertIn("---- 客服機器人 ----", output, "最後的狀態摘要照樣要印出來")

    # ---------- 連線在更換容器的途中斷了 ----------
    # 主機端的腳本是經由沒有終端機的連線執行的：連線一斷，它下一次輸出就沒有人接收。
    # 2026-10-09 修正前它會當場被中止，停在哪裡算哪裡；現在一旦開始換容器就要跑完，過程留在主機的 logs/deploy.log。

    def test_a_new_version_that_does_not_come_up_is_rolled_back_even_if_the_connection_is_gone(self):
        self.online("v2")
        self.build("v3")
        self.scenario(relay_crashes=True)
        code = self.deploy_interrupted(at="run -d")  # 舊容器已經移除、正要建立新容器的那一刻
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"}, "沒有人看著也要換回，不可以把起不來的新版留在線上")
        self.assertEqual(code, 1)
        log = self.deploy_log()
        for line in ("==> 5/5 換上新的容器", "---- 新版沒有正常起來，以下是它的紀錄 ----", "已用上一版的映像重新啟動。", "部署失敗，線上已換回上一版"):
            with self.subTest(line):
                self.assertIn(line, log, "事後要查得到發生了什麼")
        self.assertEqual(self.recorded_exit_code(), "1")
        self.assertIn(f"用映像 {image_id('v3')} 啟動", self.saved_log("relay.failed.log"))

    def test_a_good_deploy_finishes_and_keeps_its_story_on_the_host_even_if_the_connection_is_gone(self):
        self.online("v2")
        self.build("v3")
        # 連線斷了之後，錯誤輸出那一邊同樣沒有人接收：docker 只是印一行警告，也不可以因此被當成失敗
        self.scenario(warns=True)
        code = self.deploy_interrupted(at="stop -t 60")  # 正要停掉舊容器的那一刻
        self.assertEqual(self.running_versions(), {RELAY: "v3", MANAGER: "v3"})
        self.assertEqual(code, 0, "容器都換好了，結束代碼也要是成功")
        self.assertEqual(self.tagged(PREV), "v2")
        lines = self.deploy_log().splitlines()
        self.assertRegex(lines[0], STARTED)
        self.assertEqual(self.recorded_exit_code(), "0")
        self.assertEqual(lines.count("==> 5/5 換上新的容器"), 1)
        self.assertIn("線上在跑的映像（v2）已標成上一版（:prev）；這次要換上的是 v3。", lines)
        self.assertEqual(lines[lines.index("---- 客服機器人 ----") + 1], "agent-a　運行中", "最後的狀態摘要也要留下來")
        self.assertEqual(lines.count("WARNING: Your kernel does not support swap limit capabilities."), 2, "兩個容器各一行警告")

    def test_a_hangup_signal_does_not_stop_the_replacement_either(self):
        # 連線若帶著終端機，中斷時主機端整組程序收到的是「掛斷」訊號。平常的部署沒有終端機，這是多一層保險
        self.online("v2")
        self.build("v3")
        self.scenario(relay_crashes=True)
        code = self.deploy_interrupted(at="run -d", hang_up=False, send=signal.SIGHUP)
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"})
        self.assertEqual(code, 1)
        self.assertIn("部署失敗，線上已換回上一版", self.output, "連線還在的話，之後的輸出照樣送得回來")
        self.assert_the_host_kept_what_was_shown(self.output)

    def test_a_connection_lost_before_the_replacement_starts_leaves_everything_as_it_was(self):
        # 保護只從開始換容器起算：連線若在關卡那裡就斷了，腳本要停下來，不可以在沒有人看著的情況下開始換
        self.online("v2")
        self.build("v3")
        (self.host / "logs").mkdir()
        (self.host / "logs" / "deploy.log").write_text("上一次換容器的過程\n", encoding="utf-8")
        code = self.deploy_interrupted(at="run --rm")  # 第一道關卡（映像內測試）
        self.assertNotEqual(code, 0)
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"})
        self.assertFalse(any(line.startswith(CHANGES_CONTAINERS) for line in self.state()["log"]))
        self.assertEqual(self.deploy_log(), "上一次換容器的過程\n", "沒有開始換，就不動上一次留下的過程")

    def test_a_script_that_did_not_arrive_completely_never_starts_replacing_containers(self):
        # bash 是邊讀邊執行的。換容器那一步整段包成一個函式，要整段讀完才會開始：腳本只送到一半時，那一步一行都不會執行
        self.online("v2")
        self.build("v3")
        cuts = {
            "舊容器剛移除": lambda: self.script.index("stop_new previous\n") + len("stop_new previous\n"),
            "正要啟動新容器": lambda: self.script.index('run_relay "${new_image}" || started=""'),
            "整段都到了、只差最後呼叫的那一行": lambda: self.script.rindex("\nreplace_containers"),
        }
        for where, cut in cuts.items():
            with self.subTest(where):
                self.run_remote(self.script[: cut()])
                self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"}, self.output)
                self.assertFalse(any(line.startswith(CHANGES_CONTAINERS) for line in self.state()["log"]), self.output)
                self.assertFalse((self.host / "logs" / "deploy.log").exists())

    def test_a_second_deploy_is_turned_away_before_it_changes_anything_while_the_first_is_still_at_it(self):
        # 斷線之後主機那一端還在跑；這時候又部署一次的話，兩邊會同時換同一組容器、互相把對方的停掉
        self.online("v2")
        self.build("v3")
        second = {}

        def deploy_again() -> None:
            (self.host / "incoming").mkdir()
            (self.host / "incoming" / "shared.env").write_text("OWNER_IDS=297\n", encoding="utf-8")
            before = len(self.state()["log"])
            second["output"] = self.deploy(expect=1)
            second["commands"] = self.state()["log"][before:]

        code = self.deploy_interrupted(at="stop -t 60", meanwhile=deploy_again)
        self.assertIn("主機上另一次部署還沒結束", second["output"])
        self.assertEqual(second["commands"], [], "被擋下的那一次連一個 docker 指令都不可以下")
        self.assertFalse((self.host / "shared.env").exists(), "也不可以換掉設定")
        self.assertTrue((self.host / "incoming" / "shared.env").exists(), "剛上傳的留在暫存區")
        self.assertEqual(code, 0)
        self.assertEqual(self.running_versions(), {RELAY: "v3", MANAGER: "v3"}, "第一次照樣跑完")
        lines = self.deploy_log().splitlines()
        self.assertRegex(lines[0], STARTED)
        self.assertEqual(lines.count("==> 5/5 換上新的容器"), 1, "被擋下的那一次不可以動到還在跑的那一次的過程")
        self.assertIn("線上在跑的映像（v2）已標成上一版（:prev）；這次要換上的是 v3。", lines)
        self.assertEqual(self.recorded_exit_code(), "0")

        # 第一次結束，鎖就自動放開：不必人工清除任何東西，下一次部署照常，暫存區留著的設定也在這時候採用
        self.build("v4")
        self.assertIn("共用設定：採用這次上傳的。", self.deploy())
        self.assertEqual(self.running_versions(), {RELAY: "v4", MANAGER: "v4"})

    def test_if_the_lock_itself_does_not_work_the_deploy_stops_before_changing_anything(self):
        # 鎖「出錯」和「被別人握著」是兩回事；出錯時不可以當成沒事繼續做
        self.online("v2")
        self.build("v3")
        (self.host / "incoming").mkdir()
        (self.host / "incoming" / "shared.env").write_text("OWNER_IDS=297\n", encoding="utf-8")
        real = shutil.which("python3", path=os.environ["PATH"])
        shim = f'#!/bin/sh\ncase "$*" in *fcntl.flock*) echo "flock: not supported here" >&2; exit 1 ;; esac\nexec "{real}" "$@"\n'
        (self.fakebin / "python3").write_text(shim, encoding="utf-8")
        (self.fakebin / "python3").chmod(0o755)
        output = self.deploy(expect=1)
        self.assertIn("logs/deploy.lock 鎖不了", output)
        self.assertNotIn("另一次部署還沒結束", output)
        self.assertEqual(self.state().get("log", []), [])
        self.assertFalse((self.host / "shared.env").exists())
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"})

    # ---------- 這次要換上的映像，一開始就認編號 ----------
    # 新容器若是用 :latest 這個名稱啟動，換容器途中有人又建置了一次（斷線後改了程式馬上重新部署就會這樣），
    # 裝上線的會是後來建的、還沒過關卡的映像。所以一開始就記下編號，之後都用編號。

    def test_a_build_that_lands_during_the_replacement_does_not_change_what_goes_online(self):
        self.online("v2")
        self.build("v3")
        code = self.deploy_interrupted(at="stop -t 60", hang_up=False, meanwhile=lambda: self.build("v4"))
        self.assertEqual(code, 0, self.output)
        self.assertEqual(self.running_versions(), {RELAY: "v3", MANAGER: "v3"}, "裝上線的要是通過關卡的 v3，不是後來建的 v4")
        self.assertIn("這次要換上的是 v3。", self.output)
        self.assertEqual((self.tagged(LATEST), self.tagged(PREV)), ("v4", "v2"))

        # 後來建的那一個，要等它自己過了關卡才上線
        self.deploy()
        self.assertEqual(self.running_versions(), {RELAY: "v4", MANAGER: "v4"})
        self.assertEqual(self.tagged(PREV), "v3", "上一版＝更換前線上實際在跑的 v3")
        self.assertEqual(self.kept_images(), ["v3", "v4"])

    def test_the_gates_and_the_new_containers_use_the_image_recorded_at_the_start(self):
        self.online("v2")
        self.build("v3")
        code = self.deploy_interrupted(at="run --rm", hang_up=False, meanwhile=lambda: self.build("v4"))  # 第一道關卡正要開始
        self.assertEqual(code, 0, self.output)
        self.assertEqual(self.running_versions(), {RELAY: "v3", MANAGER: "v3"})
        log = self.state()["log"]
        gates = [line for line in log if line.startswith("run --rm")]
        started = [line for line in log if line.startswith("run -d")]
        self.assertEqual((len(gates), len(started)), (2, 2))
        for line in gates + started:
            with self.subTest(line[:40]):
                self.assertIn(f" {image_id('v3')} python ", line, "關卡測的、裝上線的，都要是一開始記下的那個映像編號")
                self.assertNotIn(":latest", line)

    def test_restarting_the_same_image_does_not_pick_up_a_later_build(self):
        # 只改設定的部署（映像沒變）起不來時，是用同一個映像重新啟動；:latest 這時候若已經被後來的建置指到別處，不可以跟著跑
        self.online("v2")
        self.scenario(manager_ready=False)
        code = self.deploy_interrupted(at="run -d", hang_up=False, meanwhile=lambda: self.build("v9"))
        self.assertEqual(code, 1, self.output)
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"}, "重新啟動的要是更換前在跑的 v2，不是後來建的 v9")
        self.assertIn("這次的映像和更換前相同，已用同一個映像重新啟動。", self.output)

    def test_the_rollback_starts_what_was_online_even_if_prev_is_moved_meanwhile(self):
        # 換回時啟動的是更換前記下的編號；這段期間 :prev 這個名稱就算被改指別處（例如有人手動標過），也不受影響
        self.online("v2")
        self.build("v3")
        self.scenario(relay_crashes=True)

        def move_prev() -> None:
            state = self.state()
            state["images"][PREV] = image_id("v1")
            self.write_state(state)

        code = self.deploy_interrupted(at="run -d", hang_up=False, meanwhile=move_prev)
        self.assertEqual(code, 1, self.output)
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"}, "換回的是更換前線上在跑的 v2，不是名稱後來指到的 v1")
        self.assertIn("已用上一版的映像重新啟動。", self.output)

    # ---------- 轉送輸出的程式中途不在了 ----------
    # 換容器那一步的輸出都經過它。它被外力結束時（例如主機記憶體不足），腳本不可以因為「輸出沒有人接收」而停在半路。

    def test_the_replacement_still_rolls_back_when_the_output_keeper_is_killed_and_the_connection_is_gone(self):
        self.online("v2")
        self.build("v3")
        self.scenario(relay_crashes=True)
        code = self.deploy_interrupted(at="run -d", meanwhile=self.kill_the_output_keeper)
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"})
        self.assertEqual(code, 1)
        log = self.deploy_log()
        self.assertIn("注意：負責把輸出送回來的程式中途結束了", log)
        self.assertIn("部署失敗，線上已換回上一版", log, "之後的過程照樣留在主機上")
        self.assertEqual(self.recorded_exit_code(), "1")

    def test_when_the_output_keeper_is_killed_the_screen_says_so_and_the_deploy_still_finishes(self):
        self.online("v2")
        self.build("v3")
        code = self.deploy_interrupted(at="stop -t 60", hang_up=False, meanwhile=self.kill_the_output_keeper)
        self.assertEqual(self.running_versions(), {RELAY: "v3", MANAGER: "v3"})
        self.assertEqual(code, 0)
        self.assertIn("注意：負責把輸出送回來的程式中途結束了，之後的輸出只留在主機的 logs/deploy.log。", self.output)
        self.assertNotIn("---- 客服機器人 ----", self.output, "之後的輸出畫面上看不到")
        self.assertIn("---- 客服機器人 ----", self.deploy_log(), "但是主機上有")
        self.assertEqual(self.recorded_exit_code(), "0")

    # ---------- 換容器的過程留在主機上 ----------

    def test_what_shows_on_screen_during_the_replacement_is_also_kept_on_the_host(self):
        self.online("v2")
        self.build("v3")
        self.scenario(warns=True)  # 錯誤輸出那一邊的訊息也要留下來，而且先後順序和畫面上一樣
        shown = self.deploy()
        self.assertIn("WARNING: Your kernel does not support swap limit capabilities.", shown)
        self.assert_the_host_kept_what_was_shown(shown)

        self.build("v4")
        self.scenario(relay_crashes=True)  # 換回的那條路會印出新版的紀錄與錯誤訊息，也要一樣
        self.assert_the_host_kept_what_was_shown(self.deploy(expect=1))
        self.assertEqual(self.deploy_log().count("==> 5/5 換上新的容器"), 1, "只留最近一次")

    def test_a_deploy_stopped_at_a_gate_does_not_touch_the_story_of_the_last_replacement(self):
        self.online("v2")
        self.build("v3")
        self.deploy()
        before = self.deploy_log()
        self.build("v4")
        self.scenario(tests_fail=True)
        self.deploy(expect=1)
        self.assertEqual(self.deploy_log(), before)

    def test_if_the_story_cannot_be_kept_nothing_online_is_touched(self):
        self.online("v2")
        self.build("v3")
        (self.host / "logs" / "deploy.log").mkdir(parents=True)  # 不是檔案，寫不進去
        output = self.deploy(expect=1)
        self.assertIn("主機上寫不了 logs/deploy.log", output)
        self.assertIn("已停止部署；線上的容器沒有被更動", output)
        self.assertEqual(self.running_versions(), {RELAY: "v2", MANAGER: "v2"})
        self.assertFalse(any(line.startswith(CHANGES_CONTAINERS) for line in self.state()["log"]))

    # ---------- 認領碼與另開的一套 ----------

    def test_the_claim_code_is_put_in_place_and_kept_private(self):
        self.put_slot("bots", "agent-a", 1)
        self.put_manager()
        claim = self.host / "incoming" / "manager" / "claim_code"
        claim.write_text("ABCD-EFGH-JKMN\n", encoding="utf-8")
        claim.chmod(0o644)  # 不論送來時的權限是什麼，放好之後都要只有自己讀得到
        self.scenario(ready=["agent-a"])
        output = self.deploy()
        placed = self.host / "manager" / "claim_code"
        self.assertEqual(placed.read_text(encoding="utf-8").strip(), "ABCD-EFGH-JKMN")
        self.assertEqual(stat.S_IMODE(placed.stat().st_mode), 0o600)
        self.assertFalse((self.host / "incoming").exists(), "暫存區用完要清掉")
        self.assertNotIn("ABCD", output, "認領碼不可以印在畫面上")

    def test_deploying_another_instance_never_touches_the_first_ones_containers_images_or_folder(self):
        self.online()  # 第一套：兩個容器都在跑，用的是 v2；上一版是 v1
        b_image, b_relay, b_manager = "kfm-b-relay-bot", "kfm-b-relay", "kfm-b-manager"
        state = self.state()
        state["store"].append(image_id("a-old"))  # 第一套留著的、沒有名稱的舊映像：不是這一套的，不可以被清掉
        state["images"][f"{b_image}:latest"] = image_id("b1")
        state["image_apps"] = {**{image_id(v): IMAGE for v in ("v1", "v2", "a-old")}, image_id("b1"): b_image}
        self.write_state(state)
        before = self.state()["containers"]
        first_folder = sorted(str(path.relative_to(self.host)) for path in self.host.rglob("*"))

        host_b = self.host.parent / "host-b"  # 假裝是主機上的 /srv/kfm-b-relay-bot
        host_b.mkdir()
        self.env.update(IMAGE=b_image, RELAY_NAME=b_relay, MANAGER_NAME=b_manager, REMOTE_DIR=str(host_b))
        botctl.write_secret(host_b / "incoming" / "manager" / "token", token(98, "B"))
        botctl.write_secret(host_b / "incoming" / "manager" / "claim_code", "ABCD-EFGH-JKMN")
        (host_b / "incoming" / "shared.env").write_text("OWNER_IDS=\n", encoding="utf-8")

        output = self.deploy()

        after = self.state()
        for name, container in before.items():
            self.assertEqual(after["containers"][name], container, f"第一套的 {name} 不可以被動到")
        new = {name: c for name, c in after["containers"].items() if name not in before}
        self.assertEqual(sorted(new), [b_manager, b_relay])
        self.assertEqual({c["labels"]["app"] for c in new.values()}, {b_image})
        self.assertTrue(all(m.startswith(str(host_b)) for c in new.values() for m in c["mounts"]), "只能掛這一套的主機資料夾")
        first_names = re.compile(r"(?<![\w-])(kfm-relay|kfm-manager|kfm-relay-bot)(?![\w-])")
        touched = [line for line in after["log"] if line.startswith(CHANGES_CONTAINERS) and first_names.search(line)]
        self.assertEqual(touched, [], "部署另一套時，不可以對第一套的容器或映像下任何會改變它們的指令")
        self.assertIn(image_id("a-old"), after["store"], "清舊映像只能清這一套的")
        self.assertEqual((self.tagged(LATEST), self.tagged(PREV)), ("v2", "v1"))
        self.assertEqual(sorted(str(path.relative_to(self.host)) for path in self.host.rglob("*")), first_folder)
        self.assertEqual((host_b / "manager" / "claim_code").read_text(encoding="utf-8").strip(), "ABCD-EFGH-JKMN")
        self.assertIn("更換前線上沒有這一套的容器", output)

    # ---------- 本機這一端 ----------

    def test_this_end_hands_back_the_exit_code_and_explains_a_lost_connection(self):
        for code in (0, 1, 141, 255):
            with self.subTest(code=code):
                done = self.run_this_end(code)
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)
                explained = "和主機的連線沒有正常結束" in done.stdout
                self.assertEqual(explained, code == 255, "只有連線本身出問題（255）才需要多說明")
        self.assertIn("  ssh fake-host.invalid cat /somewhere/logs/deploy.log", done.stdout)
        sent = (self.host.parent / "sent.sh").read_text(encoding="utf-8")
        self.assertEqual(sent, self.script + "\n", "送出去的就是演練的這一段")



@unittest.skipUnless(DEPLOY.exists(), "映像裡沒有部署腳本，略過")
class LocalSideRehearsal(unittest.TestCase):
    """部署腳本「本機這一端」的演練：在一份暫時的專案副本裡跑 deploy.sh，ssh 換成只記錄、不連線的假指令。

    看的是兩套各自送出了什麼：建置在哪個主機資料夾、映像叫什麼名字、上傳了哪些設定與金鑰、交給主機端的名稱。
    本機的測試那兩步換成一定通過的假 Python（真的測試由這一份副本外面的人跑），也不碰真的 .venv。
    """

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.project = project = Path(folder.name) / "project"
        project.mkdir()
        files = re.search(r"^FILES=\(([^)]*)\)", DEPLOY.read_text(encoding="utf-8"), re.M).group(1).split()
        for name in [*files, "deploy.sh"]:
            source = ROOT / name
            if source.is_dir():
                shutil.copytree(source, project / name, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy2(source, project / name)
        fake_python = project / ".venv" / "bin" / "python"
        fake_python.parent.mkdir(parents=True)
        fake_python.write_text("#!/bin/sh\nprintf 'Ran 1 test in 0.001s\\n\\nOK\\n'\n", encoding="utf-8")
        fake_python.chmod(0o755)
        self.fakebin = Path(folder.name) / "bin"
        self.fakebin.mkdir()
        self.calls = Path(folder.name) / "ssh"
        self.calls.mkdir()
        ssh = self.fakebin / "ssh"
        ssh.write_text(
            '#!/bin/sh\nn=$(ls "$FAKE_SSH_CALLS" | grep -c args)\n'
            'printf "%s\\n" "$*" > "$FAKE_SSH_CALLS/$n.args"\ncat > "$FAKE_SSH_CALLS/$n.stdin"\nexit 0\n',
            encoding="utf-8",
        )
        ssh.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k not in ("BOTS_DIR", "MANAGER_DIR", "SHARED_ENV")}
        self.env = dict(env, PATH=f"{self.fakebin}:{os.environ['PATH']}", FAKE_SSH_CALLS=str(self.calls))

        # 第一套：專案資料夾的 shared.env、manager/、bots/
        with mock.patch.dict(os.environ, {"BOTS_DIR": str(project / "bots"), "MANAGER_DIR": str(project / "manager")}):
            botctl.provision(token(1), me(1, "agent_a_bot"), "agent-a")
        botctl.write_secret(project / "manager" / "token", token(99, "M"))
        botctl.write_secret(project / "manager" / "bot.json", json.dumps({"id": 10_000_099, "username": "first_manager_bot"}))
        (project / "shared.env").write_text("OWNER_IDS=297\n", encoding="utf-8")
        # 另開的一套 b：instances/b/ 底下同樣三樣，外加認領碼
        b = project / "instances" / "b"
        botctl.write_secret(b / "manager" / "token", token(98, "B"))
        botctl.write_secret(b / "manager" / "bot.json", json.dumps({"id": 10_000_098, "username": "second_manager_bot"}))
        botctl.write_secret(b / "manager" / "claim_code", "ABCD-EFGH-JKMN")
        (b / "shared.env").write_text("OWNER_IDS=\n", encoding="utf-8")

    def run_deploy(self, *args: str) -> subprocess.CompletedProcess:
        # 標準輸入接空的：只看狀態的那一次連線不送任何東西，假的 ssh 讀標準輸入時才不會一直等
        return subprocess.run(
            ["bash", str(self.project / "deploy.sh"), *args], env=self.env, capture_output=True, text=True,
            stdin=subprocess.DEVNULL, timeout=WATCHDOG_SECONDS,
        )

    def sent(self) -> list[tuple[str, bytes]]:
        """每一次連線：（交給 ssh 的參數, 送過去的內容），依先後排好。"""
        count = len(list(self.calls.glob("*.args")))
        return [
            ((self.calls / f"{n}.args").read_text(encoding="utf-8"), (self.calls / f"{n}.stdin").read_bytes())
            for n in range(count)
        ]

    @staticmethod
    def names_in(archive: bytes, compressed: bool = False) -> set[str]:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz" if compressed else "r:") as tar:
            return {member.name for member in tar.getmembers() if member.isfile()}

    @staticmethod
    def member(archive: bytes, name: str) -> str:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
            return tar.extractfile(name).read().decode("utf-8").strip()

    def test_without_an_instance_everything_is_exactly_as_before(self):
        done = self.run_deploy()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        (build, code), (upload, keys), (remote, _) = self.sent()
        self.assertIn("mkdir -p '/srv/kfm-relay-bot'", build)
        self.assertIn("--label 'app=kfm-relay-bot' --tag 'kfm-relay-bot:latest'", build)
        built = self.names_in(code, compressed=True)
        self.assertIn("bot.py", built)
        self.assertFalse({name for name in built if name.startswith(("bots/", "manager/", "instances/")) or name == "shared.env"},
                         "金鑰與設定永遠不進映像")
        self.assertIn("mkdir -p '/srv/kfm-relay-bot/incoming'", upload)
        self.assertEqual(self.names_in(keys), {"shared.env", "manager/token", "manager/bot.json",
                                              "bots/agent-a/token", "bots/agent-a/bind_code", "bots/agent-a/bot.json"})
        self.assertEqual(self.member(keys, "manager/token"), token(99, "M"))
        self.assertIn("IMAGE=kfm-relay-bot RELAY_NAME=kfm-relay MANAGER_NAME=kfm-manager "
                      "REMOTE_DIR=/srv/kfm-relay-bot", remote)

    def test_another_instance_sends_only_its_own_keys_and_uses_its_own_names(self):
        done = self.run_deploy("--instance", "b")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        (build, _), (upload, keys), (remote, _) = self.sent()
        self.assertIn("mkdir -p '/srv/kfm-b-relay-bot'", build)
        self.assertIn("--label 'app=kfm-b-relay-bot' --tag 'kfm-b-relay-bot:latest'", build)
        self.assertIn("mkdir -p '/srv/kfm-b-relay-bot/incoming'", upload)
        self.assertEqual(self.names_in(keys), {"shared.env", "manager/token", "manager/bot.json", "manager/claim_code"},
                         "只送這一套的設定與金鑰，第一套的一樣都不可以混進來")
        self.assertEqual(self.member(keys, "manager/token"), token(98, "B"))
        self.assertEqual(self.member(keys, "manager/claim_code"), "ABCD-EFGH-JKMN")
        self.assertEqual(self.member(keys, "shared.env"), "OWNER_IDS=")
        self.assertIn("IMAGE=kfm-b-relay-bot RELAY_NAME=kfm-b-relay MANAGER_NAME=kfm-b-manager "
                      "REMOTE_DIR=/srv/kfm-b-relay-bot", remote)
        self.assertIn("這次部署的是另開的一套：b", done.stdout)
        self.assertNotRegex(done.stdout + done.stderr, r"\d{6,12}:[A-Za-z0-9_-]{30,}", "畫面上不可以出現金鑰")

    def test_status_of_another_instance_only_looks_at_its_own_containers(self):
        done = self.run_deploy("--instance", "b", "--status")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        [(command, _)] = self.sent()
        self.assertIn("label=app=kfm-b-relay-bot", command)
        self.assertIn("docker exec 'kfm-b-relay' python supervisor.py --status", command)
        self.assertIn("docker exec 'kfm-b-manager' python manager.py --status", command)
        self.assertNotIn("'kfm-relay'", command)

    def test_nothing_sent_to_the_host_ever_names_the_original_product(self):
        # 監督版和客服中轉原版在同一台主機上：3號案的映像、容器與資料夾都是 kf- 開頭（例如 kf-relay、
        # /srv/kf-relay-bot），監督版的是 kfm- 開頭。送到主機的任何一個字都不可以指到 3號案的東西。
        original = re.compile(r"kf-")
        for args in ([], ["--instance", "b"], ["--status"], ["--instance", "b", "--status"]):
            with self.subTest(args=args):
                for old in self.calls.iterdir():
                    old.unlink()
                done = self.run_deploy(*args)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                sent = self.sent()
                self.assertTrue(sent)
                for command, content in sent:
                    self.assertNotRegex(command, original)
                    if "bash -s" in command:  # 送到主機執行的那一段腳本（另外兩次送的是程式與金鑰的壓縮檔，不是指令）
                        self.assertNotRegex(content.decode("utf-8"), original)

    def test_bad_arguments_stop_before_anything_is_sent(self):
        for args in (["--instance", "B"], ["--instance", "relay"], ["--instance", "b-c"], ["--instance"],
                     ["--instance", "c"], ["--bogus"], ["agent-a"]):
            with self.subTest(args=args):
                done = self.run_deploy(*args)
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertEqual(self.sent(), [], "參數不對就不可以連線主機")
        self.assertIn("先用 ./botctl --instance c manager", self.run_deploy("--instance", "c").stdout,
                      "還沒放管理機器人的那一套要說怎麼開始")


if __name__ == "__main__":
    unittest.main()
