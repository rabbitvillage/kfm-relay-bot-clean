"""結構檢查：部署腳本、映像建置檔與程式之間，那些「必須一致卻分散在不同檔案」的地方。

這些不一致不會讓功能測試失敗，卻會讓部署出問題（而部署只能在主機上實測），所以在這裡先擋。

執行方式：.venv/bin/python -m unittest discover -s meta-tests
"""
import re
import unittest
from pathlib import Path

import botctl

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = (ROOT / "deploy.sh").read_text(encoding="utf-8")
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")
REMOTE = re.search(r"<<'REMOTE'\n(.*)\nREMOTE\n", DEPLOY, re.S).group(1)  # 送到主機執行的那一段


def deploy_value(name: str) -> str:
    match = re.search(rf'^{name}="?([^"\n]*)"?$', DEPLOY, re.M)
    assert match, f"deploy.sh 裡找不到 {name}"
    return match.group(1)


def deploy_files() -> set[str]:
    return set(re.search(r"^FILES=\(([^)]*)\)", DEPLOY, re.M).group(1).split())


def modules() -> set[str]:
    """專案最上層的程式模組。"""
    return {path.name for path in ROOT.glob("*.py")}


def run_block(function: str) -> str:
    """主機端啟動某個容器的那一段指令。"""
    return re.search(rf"^{function}\(\) \{{.*?^\}}", REMOTE, re.M | re.S).group(0)


class DeployMatchesProjectTest(unittest.TestCase):
    def test_every_module_is_uploaded_and_copied_into_the_image(self):
        self.assertGreaterEqual(len(modules()), 8)
        self.assertEqual(modules() - deploy_files(), set(), "有模組沒列在 deploy.sh 的 FILES，主機上會缺檔")
        copied = set(" ".join(re.findall(r"^COPY (.+)$", DOCKERFILE, re.M)).split())
        self.assertEqual(modules() - copied, set(), "有模組沒列在 Dockerfile 的 COPY，映像裡會缺檔")
        self.assertEqual({"Dockerfile", "requirements.txt", "tests"} - deploy_files(), set())

    def test_secrets_are_never_part_of_the_image(self):
        self.assertEqual(deploy_files() & {"bots", "bots/", "manager", "manager/", "shared.env", ".venv", "meta-tests"}, set())
        self.assertNotRegex(DOCKERFILE, r"COPY .*\b(bots|manager)(/| |$)")
        self.assertNotRegex(DOCKERFILE, r"COPY .*shared\.env(?!\.example)")
        self.assertNotRegex(DOCKERFILE, r"\b(ARG|ENV)\b.*TOKEN")

    def test_the_container_user_is_the_same_in_both_files(self):
        self.assertIn(f"useradd --uid {deploy_value('RUN_UID')} ", DOCKERFILE)

    def test_both_tools_accept_the_same_instance_names_and_keep_them_in_the_same_place(self):
        # 套的名稱會變成映像、容器與主機資料夾名稱的一部分。兩邊認的不一樣的話，管理工具放得進去，部署腳本卻不認（或反過來）
        self.assertIn(f'[[ "${{INSTANCE}}" =~ ^{botctl.INSTANCE_PATTERN.pattern}$ ]]', DEPLOY)
        reserved = set(re.findall(r'\[ "\$\{INSTANCE\}" = "(\w+)" \]', DEPLOY))
        self.assertEqual(reserved, set(botctl.RESERVED_INSTANCES))
        self.assertIn(f'LOCAL="{botctl.INSTANCES_DIR}/${{INSTANCE}}"', DEPLOY)
        self.assertIn('CTL=(--instance "${INSTANCE}")', DEPLOY, "部署腳本叫管理工具時，要指同一套")

    def test_the_first_instance_keeps_its_names_and_places(self):
        # 不給 --instance 的部署用這幾個名稱：主機上第一套的容器、映像與資料夾都靠這些名字認。
        # 監督版的名稱一律 kfm- 開頭；同一台主機上的客服中轉原版是 kf- 開頭，兩者不可以重疊
        first = re.search(r'if \[ -z "\$\{INSTANCE\}" \]; then\n(.*?)\nelse\n', DEPLOY, re.S).group(1).split()
        self.assertEqual(first, ['IMAGE="kfm-relay-bot"', 'RELAY_NAME="kfm-relay"', 'MANAGER_NAME="kfm-manager"',
                                 'LOCAL="."', 'CTL=()'])
        self.assertEqual(deploy_value("REMOTE_DIR"), "/srv/${IMAGE}")
        other = re.search(r'\nelse\n(.*?)\nfi\n', DEPLOY[DEPLOY.index('if [ -z "${INSTANCE}" ]; then') :], re.S).group(1)
        for name in ("IMAGE", "RELAY_NAME", "MANAGER_NAME"):
            self.assertRegex(other, rf'\n  {name}="kfm-\$\{{INSTANCE\}}-', "另開的一套也要是監督版的名稱")

    def test_the_programs_find_their_folders_where_the_script_mounts_them(self):
        self.assertIn("BOTS_DIR=/app/bots", DOCKERFILE)
        self.assertIn("MANAGER_DIR=/app/manager", DOCKERFILE)
        self.assertIn(':/app/bots"', run_block("run_relay"))
        self.assertIn(':/app/manager"', run_block("run_manager"))
        self.assertIn(":/app/shared.env:ro", REMOTE)

    def test_the_relay_container_can_never_read_the_managers_token(self):
        # 處理用戶訊息的程式和管理機器人分開在兩個容器；前者不可以掛到管理機器人的資料夾
        self.assertNotIn("manager", run_block("run_relay").replace("supervisor.py", ""))
        self.assertIn("python supervisor.py", run_block("run_relay"))
        self.assertIn("python manager.py", run_block("run_manager"))

    def test_the_daily_archive_lands_on_the_host_and_never_in_version_control(self):
        # 容器的檔案系統是唯讀的：打包檔要寫到掛進來的主機資料夾，否則每天都會寫入失敗
        self.assertIn("ARCHIVE_DIR=/app/archive", DOCKERFILE)
        self.assertIn(':/app/archive"', run_block("run_relay"))
        self.assertNotIn("archive", run_block("run_manager"), "管理機器人用不到對話紀錄，不要掛給它")
        self.assertRegex(REMOTE, r"mkdir -p [^\n]*\barchive\b")
        self.assertRegex(REMOTE, r"chown -R [^\n]*\barchive\b")
        self.assertIn("archive/", (ROOT / ".gitignore").read_text(encoding="utf-8").split())
        self.assertNotIn("archive", deploy_files() - {"archive.py"})

    def test_both_containers_keep_the_hardening_flags(self):
        harden = re.search(r"^harden=\((.*)\)$", REMOTE, re.M).group(1)
        for flag in ("--read-only", "--cap-drop ALL", "--security-opt no-new-privileges", "--restart unless-stopped", "--stop-timeout 60"):
            with self.subTest(flag):
                self.assertIn(flag, harden)
        for function in ("run_relay", "run_manager"):
            self.assertIn('"${harden[@]}"', run_block(function))
            self.assertIn("--memory", run_block(function))

    def test_containers_are_stopped_gracefully_not_killed(self):
        # 強制移除會丟掉機器人已經收下、還沒處理完的用戶訊息
        self.assertNotRegex(DEPLOY, r"docker rm (-f|--force)")
        self.assertNotRegex(DEPLOY, r"docker kill")
        self.assertIn("docker stop -t 60", DEPLOY)

    def test_host_tokens_are_only_added_never_overwritten(self):
        # 業主會在 Telegram 裡自己新增、換金鑰；部署不可以拿開發者電腦上的舊金鑰蓋回去
        block = re.search(r"for dir in incoming/bots/\*/; do.*?^  done", REMOTE, re.M | re.S).group(0)
        self.assertRegex(block, r'if \[ -f "bots/\$\{slot\}/token" \]; then\s+echo')
        self.assertNotIn("mv -f incoming/bots", REMOTE)

    def test_the_stop_deadline_leaves_room_for_the_supervisor(self):
        import supervisor

        self.assertLess(supervisor.STOP_TIMEOUT_SECONDS, 60, "行程管理等機器人收尾的時間要比容器的停止期限短")


class TestsLayoutTest(unittest.TestCase):
    def test_every_test_file_actually_contains_tests(self):
        files = sorted((ROOT / "tests").glob("test_*.py"))
        self.assertGreaterEqual(len(files), 10)
        empty = [path.name for path in files if not re.search(r"^\s+(async )?def test_", path.read_text(encoding="utf-8"), re.M)]
        self.assertEqual(empty, [])

    def test_checks_about_the_project_itself_live_in_meta_tests_not_in_tests(self):
        # 掃描版本控管內容的檢查屬於「測試本體檢查」，不可以混在功能測試裡（映像內沒有版本控管，會整批略過）
        offenders = [
            path.name
            for path in (ROOT / "tests").glob("*.py")
            if re.search(r"git\W+ls-files|check-ignore", path.read_text(encoding="utf-8"))
        ]
        self.assertEqual(offenders, [])
        for folder in ("risk", "naming", "structure"):
            with self.subTest(folder):
                self.assertTrue(list((ROOT / "meta-tests" / folder).glob("test_*.py")), f"meta-tests/{folder} 是空的")


if __name__ == "__main__":
    unittest.main()
