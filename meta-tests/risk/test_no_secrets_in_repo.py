"""風險規則檢查：會進版本控管的檔案裡不可以出現機密。

這不是功能測試，所以放在 meta-tests/，不和 tests/ 混在一起。
執行方式：.venv/bin/python -m unittest discover -s meta-tests
（deploy.sh 每次部署前也會自動跑一次。）
"""
import re
import subprocess
import unittest
from pathlib import Path

import config

ROOT = Path(__file__).resolve().parents[2]

# 名稱 -> 樣式。只要會被提交的檔案裡出現符合的內容就算違規。
# 金鑰的樣式直接沿用程式認金鑰的那一條，兩邊不會各說各話。
PATTERNS = {
    "Telegram 機器人金鑰": re.compile(config.TOKEN_PATTERN.pattern),  # 夾在網址裡的也要抓得到
    "私鑰區塊": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "已填值的金鑰設定": re.compile(r"^(BOT_TOKEN|TOKEN)=\S+", re.M),
}
# 這些位置會放真正的金鑰、綁定碼或用戶資料，必須被版本控管忽略
MUST_BE_IGNORED = [
    "bots/agent-a/token",
    "bots/agent-a/bind_code",
    "bots/agent-a/bot.json",
    "bots/agent-a/data/relay.db",
    "bots/.removed/agent-a-20260101-000000/token",
    "bots/agent-a/status.json",
    "bots/agent-a/state.json",
    "manager/token",
    "manager/bot.json",
    "manager/state.json",
    "manager/data/manager.db",
    "manager/claim_code",
    "shared.env",
    # 另開的一套：同樣的東西放在 instances/<名稱>/ 底下
    "instances/b/shared.env",
    "instances/b/manager/token",
    "instances/b/manager/claim_code",
    "instances/b/manager/data/manager.db",
    "instances/b/bots/agent-a/token",
    "instances/b/bots/agent-a/bind_code",
    "instances/b/bots/staff.json",
    "data/relay.db",
]


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def files_that_would_be_committed() -> list[Path]:
    """已追蹤的檔案，加上還沒追蹤但也沒被忽略的檔案（也就是 git add 之後會進去的全部）。"""
    result = git("ls-files", "--cached", "--others", "--exclude-standard", "-z")
    return [ROOT / name for name in result.stdout.split("\0") if name]


@unittest.skipUnless((ROOT / ".git").exists(), "不在版本控管倉庫內（例如部署後的映像），略過")
class NoSecretsInRepoTest(unittest.TestCase):
    def test_files_that_would_be_committed_contain_no_secrets(self):
        files = files_that_would_be_committed()
        self.assertGreater(len(files), 5, "沒有掃到檔案，檢查本身可能壞了")
        found = []
        for path in files:
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
                continue
            for label, pattern in PATTERNS.items():
                if pattern.search(text):
                    found.append(f"{path.relative_to(ROOT)}：{label}")
        self.assertEqual(found, [], "以下檔案含有機密，不可提交")

    def test_places_holding_real_secrets_are_ignored(self):
        for name in MUST_BE_IGNORED:
            with self.subTest(name=name):
                self.assertEqual(git("check-ignore", "-q", name).returncode, 0, f"{name} 沒有被版本控管忽略")

    def test_nothing_under_bots_or_manager_is_tracked(self):
        self.assertEqual(git("ls-files", "bots", "manager").stdout.strip(), "", "bots/ 與 manager/ 底下不可以有任何檔案進版本控管")

    def test_the_manager_module_is_not_swallowed_by_the_ignore_rule(self):
        # 忽略的是 manager/ 資料夾，程式本身（manager.py）要進版本控管
        self.assertNotEqual(git("check-ignore", "-q", "manager.py").returncode, 0)

    def test_the_scanner_really_detects_a_token(self):
        # 在執行時才組出一段假金鑰，確認樣式抓得到（直接寫在檔案裡會被自己掃到）
        fake = "12345678" + ":" + "A" * 35
        self.assertRegex(f'TOKEN = "{fake}"', PATTERNS["Telegram 機器人金鑰"])
        self.assertRegex(f"https://api.telegram.org/bot{fake}/getMe", PATTERNS["Telegram 機器人金鑰"])
        self.assertRegex("BOT_TOKEN=" + fake, PATTERNS["已填值的金鑰設定"])
        self.assertNotRegex("BOT_TOKEN=\nSTAFF_CHAT_ID=-1001", PATTERNS["已填值的金鑰設定"])
        self.assertNotRegex('bot_token="4242:" + "T" * 35', PATTERNS["Telegram 機器人金鑰"])


if __name__ == "__main__":
    unittest.main()
