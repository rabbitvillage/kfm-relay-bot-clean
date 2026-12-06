"""風險規則檢查：業主與後台群組真實的 Telegram 編號，不可以出現在會進版本控管的檔案裡。

本機的共用設定 shared.env（不進版本控管）填的是真的編號：OWNER_IDS（業主名單）與 STAFF_CHAT_ID（鎖定的後台群組）。
寫測試資料或文件時很容易順手把它們抄進去（2026-10-09 提交前就在測試資料裡發現過一次），
而機密掃描（test_no_secrets_in_repo.py）認的是金鑰的樣子，認不出這種純數字。
所以這裡直接拿本機 shared.env 裡的實際值，去比對所有會被提交的檔案。

- 本機沒有 shared.env（剛複製下來的專案、部署後的映像）就略過：沒有實際值可以比。
- 另外開的工作區（git worktree）裡不會有 shared.env，所以連原始資料夾的那一份也讀。
- 群組編號另一種常見的寫法是去掉開頭的 -100（例如訊息連結裡的），那也是同一個群組，一併比對。
- 少於 5 位數的值不比對：真實的編號沒有這麼短，而這麼短的數字到處都是。
- 失敗時只說哪個檔案的第幾行、是哪一項設定，**不印出那個值**。

執行方式：.venv/bin/python -m unittest discover -s meta-tests
（deploy.sh 每次部署前也會自動跑一次。）
"""
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = ("OWNER_IDS", "STAFF_CHAT_ID")
SHORTEST = 5


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def files_that_would_be_committed() -> list[Path]:
    """已追蹤的檔案，加上還沒追蹤但也沒被忽略的檔案（也就是 git add 之後會進去的全部）。"""
    result = git("ls-files", "--cached", "--others", "--exclude-standard", "-z")
    return [ROOT / name for name in result.stdout.split("\0") if name]


def shared_env_files() -> list[Path]:
    """本機的共用設定檔：這個資料夾的，加上原始資料夾的（在另外開的工作區裡，兩者不是同一個資料夾）。

    另開的一套（instances/<名稱>/shared.env）也算：它們填的是另一位業主、另一個後台群組的真實編號。
    """
    folders = [ROOT]
    common = git("rev-parse", "--git-common-dir").stdout.strip()  # 原始資料夾的 .git；不在工作區裡時就是自己的
    if common:
        folders.append((ROOT / common).resolve().parent)
    found = []
    for folder in folders:
        for path in [folder / "shared.env", *sorted(folder.glob("instances/*/shared.env"))]:
            path = path.resolve()
            if path.is_file() and path not in found:
                found.append(path)
    return found


def real_values(text: str) -> dict[str, set[str]]:
    """共用設定的內容 → 每一項設定裡不可以外流的數字。"""
    values: dict[str, set[str]] = {name: set() for name in SETTINGS}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or key not in values:
            continue
        numbers = re.findall(r"\d+", value)
        if key == "STAFF_CHAT_ID":
            numbers += [number[3:] for number in numbers if number.startswith("100")]
        values[key].update(number for number in numbers if len(number) >= SHORTEST)
    return values


def find_leaks(files: list[Path], values: dict[str, set[str]], root: Path) -> list[str]:
    """哪些檔案的哪一行寫了這些值。回傳的文字裡只有位置與設定名稱，沒有值本身。"""
    patterns = {
        # 前後不可以再接數字：比對的是「整個編號」，不是剛好包含這幾個數字的更長的數字
        name: re.compile("|".join(rf"(?<!\d){re.escape(number)}(?!\d)" for number in sorted(numbers)))
        for name, numbers in values.items()
        if numbers
    }
    leaks = []
    for path in files:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        for number, line in enumerate(lines, start=1):
            leaks += [f"{path.relative_to(root)} 第 {number} 行：{name}" for name, pattern in patterns.items() if pattern.search(line)]
    return leaks


def scan_repo() -> tuple[int, int, list[str]] | None:
    """回傳（比對了幾個值, 掃了幾個檔案, 找到的位置）；本機沒有實際值可以比的時候回傳 None。

    實際值只在這個函式裡出現，不交給呼叫的測試：測試失敗時，不論用什麼方式顯示，都不會把它們印出來。
    """
    values: dict[str, set[str]] = {name: set() for name in SETTINGS}
    for path in shared_env_files():
        for name, numbers in real_values(path.read_text(encoding="utf-8")).items():
            values[name] |= numbers
    count = sum(len(numbers) for numbers in values.values())
    if not count:
        return None
    files = files_that_would_be_committed()
    return count, len(files), find_leaks(files, values, ROOT)


@unittest.skipUnless((ROOT / ".git").exists(), "不在版本控管倉庫內（例如部署後的映像），略過")
class NoRealIdsInRepoTest(unittest.TestCase):
    def test_the_real_ids_in_the_local_settings_are_not_in_any_file_that_would_be_committed(self):
        result = scan_repo()
        if result is None:
            self.skipTest("本機沒有 shared.env，或裡面沒有填 OWNER_IDS、STAFF_CHAT_ID：沒有實際值可以比對")
        _, scanned, leaks = result
        self.assertGreater(scanned, 5, "沒有掃到檔案，檢查本身可能壞了")
        if leaks:
            self.fail(
                "以下位置寫了本機 shared.env 裡真實的 Telegram 編號，請換成假的再提交（這裡刻意不顯示那個值）：\n"
                + "\n".join(leaks)
            )

    def test_the_local_settings_file_itself_is_never_committed(self):
        self.assertEqual(git("check-ignore", "-q", "shared.env").returncode, 0, "shared.env 沒有被版本控管忽略")
        self.assertEqual(git("check-ignore", "-q", "instances/b/shared.env").returncode, 0, "另一套的 shared.env 沒有被忽略")


class SettingsFilesTest(unittest.TestCase):
    def test_another_instances_settings_are_compared_too(self):
        # 另開的一套填的是另一位業主、另一個後台群組的真實編號，一樣不可以寫進會提交的檔案
        global ROOT
        saved = ROOT
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "instances" / "b").mkdir(parents=True)
            for path in (root / "shared.env", root / "instances" / "b" / "shared.env"):
                path.write_text("OWNER_IDS=\n", encoding="utf-8")
            ROOT = root
            try:
                found = shared_env_files()
            finally:
                ROOT = saved
        self.assertEqual(found, [root / "shared.env", root / "instances" / "b" / "shared.env"])


class ScannerTest(unittest.TestCase):
    """用假的編號確認這項檢查真的抓得到，而且不會把值說出來。編號在執行時才組出來，免得這個檔案自己被掃到。"""

    OWNER, OTHER_OWNER, GROUP = "6" + "12345678", "7" + "87654321", "22" + "33445566"

    def values(self) -> dict[str, set[str]]:
        return real_values(f"# 註解\nOWNER_IDS={self.OWNER}，{self.OTHER_OWNER}\nSTAFF_CHAT_ID=-100{self.GROUP}\nMAX_BOTS=20\n")

    def test_every_number_in_the_two_settings_counts_and_nothing_else(self):
        values = self.values()
        self.assertEqual(values["OWNER_IDS"], {self.OWNER, self.OTHER_OWNER}, "全形逗號分隔的也要認得")
        self.assertEqual(values["STAFF_CHAT_ID"], {"100" + self.GROUP, self.GROUP}, "去掉 -100 的寫法也是同一個群組")
        self.assertEqual(real_values("OWNER_IDS=\nSTAFF_CHAT_ID=\n"), {"OWNER_IDS": set(), "STAFF_CHAT_ID": set()})
        self.assertEqual(real_values("OWNER_IDS=297\n")["OWNER_IDS"], set(), "太短的數字不比對")

    def test_it_points_at_the_line_without_repeating_the_value(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "tests").mkdir()
            (root / "tests" / "test_x.py").write_text(f"import os\nOWNER = {self.OTHER_OWNER}\n", encoding="utf-8")
            (root / "notes.md").write_text(f"連結 https://t.me/c/{self.GROUP}/7\n群組 -100{self.GROUP}\n", encoding="utf-8")
            (root / "clean.py").write_text(f"N = 9{self.OWNER}\nM = {self.OWNER}1\nOWNER = 297\n", encoding="utf-8")
            (root / "image.png").write_bytes(b"\x89PNG\xff\xfe")
            files = sorted(path for path in root.rglob("*") if path.is_file())
            leaks = find_leaks(files, self.values(), root)
        self.assertEqual(
            leaks,
            ["notes.md 第 1 行：STAFF_CHAT_ID", "notes.md 第 2 行：STAFF_CHAT_ID", "tests/test_x.py 第 2 行：OWNER_IDS"],
            "更長的數字裡剛好包含這幾個數字不算；讀不懂的檔案略過",
        )
        for value in (self.OWNER, self.OTHER_OWNER, self.GROUP):
            self.assertNotIn(value, "\n".join(leaks))


if __name__ == "__main__":
    unittest.main()
