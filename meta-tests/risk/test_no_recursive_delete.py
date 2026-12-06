"""風險規則檢查：專案裡的任何腳本都不可以做「強制遞迴刪除」。

要移除東西時，一律逐一處理已知的檔案，或搬到可以復原的位置（例如 botctl remove 搬到 bots/.removed/）。

執行方式：.venv/bin/python -m unittest discover -s meta-tests
"""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# 樣式在執行時才組出來，免得這個檔案自己被掃到
FORBIDDEN = {
    "指令列的強制遞迴刪除": re.compile(r"\brm\s+-(?:[a-zA-Z]*r[a-zA-Z]*f|[a-zA-Z]*f[a-zA-Z]*r)\b"),
    "程式裡的整個資料夾刪除": re.compile("shutil" + r"\." + "rmtree"),
}


def code_files() -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT, capture_output=True, text=True
    )
    names = [name for name in result.stdout.split("\0") if name]
    return [ROOT / n for n in names if n.endswith((".py", ".sh")) or n in ("Dockerfile", "botctl")]


@unittest.skipUnless((ROOT / ".git").exists(), "不在版本控管倉庫內，略過")
class NoRecursiveDeleteTest(unittest.TestCase):
    def test_no_script_deletes_recursively(self):
        files = [path for path in code_files() if path.resolve() != Path(__file__).resolve()]
        self.assertGreater(len(files), 5, "沒有掃到檔案，檢查本身可能壞了")
        found = [
            f"{path.relative_to(ROOT)}：{label}"
            for path in files
            for label, pattern in FORBIDDEN.items()
            if pattern.search(path.read_text(encoding="utf-8"))
        ]
        self.assertEqual(found, [])

    def test_the_patterns_really_detect_it(self):
        self.assertRegex("rm " + "-rf /tmp/x", FORBIDDEN["指令列的強制遞迴刪除"])
        self.assertRegex("rm " + "-fr x", FORBIDDEN["指令列的強制遞迴刪除"])
        self.assertNotRegex("docker rm name", FORBIDDEN["指令列的強制遞迴刪除"])
        self.assertNotRegex("docker rm -f name", FORBIDDEN["指令列的強制遞迴刪除"])


if __name__ == "__main__":
    unittest.main()
