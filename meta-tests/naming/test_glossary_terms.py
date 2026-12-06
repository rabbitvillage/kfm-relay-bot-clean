"""命名檢查：程式裡的命名要遵守專案詞彙表（Docs/glossary.md）。

詞彙表的規定：
- 「雙向機器人」（有雙向中轉功能的客服機器人）與「被雙向」（帳號被限制）是兩件事，程式碼要分開命名
  （例如 relay、account_limited），不可以拿「雙向」的拼音當變數名或檔名，以免混在一起。
- 同一個概念只用詞彙表選定的那個說法：對應表（Mapping）、驗證（Verification）、黑名單（Blocklist）、話題（Topic）。
- 監督版（2026-10-20 使用者決定，計畫 Q7）：給人看的文字用「客戶」「員工」「監督群組」；
  程式裡的英文名稱沿用 user（客戶）、employee（員工）、staff（後台群組，也就是監督群組）。
  所以中文的「客戶」可以出現在程式裡（文案），英文仍然不用 customer，免得同一個概念有兩個英文名字。

執行方式：.venv/bin/python -m unittest discover -s meta-tests
"""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# 樣式在執行時才組出來，免得這個檔案自己被掃到
PINYIN = re.compile("shuang" + "[ _-]?" + "xiang", re.I)
# 詞彙表沒有選用的同義詞 -> 應該改用的說法
SYNONYMS = {
    re.compile("black" + "list", re.I): "blocklist（黑名單）",
    re.compile("custom" + "er", re.I): "user（程式裡的客戶）",
    re.compile("capt" + "cha", re.I): "verification（驗證）",
}
# 主程式與資料庫必須真的用到詞彙表的英文術語
REQUIRED_TERMS = ("relay", "mapping", "blocklist", "staff", "topic", "verif", "flood")


def code_files() -> list[Path]:
    """會進版本控管的程式與設定檔（文件不算：詞彙表本身就得寫出那些不該用的詞）。"""
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT, capture_output=True, text=True
    )
    names = [name for name in result.stdout.split("\0") if name]
    keep = [n for n in names if n.endswith((".py", ".sh", ".example")) or n in ("Dockerfile", "botctl")]
    return [ROOT / n for n in keep if (ROOT / n).resolve() != Path(__file__).resolve()]


@unittest.skipUnless((ROOT / ".git").exists(), "不在版本控管倉庫內，略過")
class GlossaryNamingTest(unittest.TestCase):
    def setUp(self):
        self.files = code_files()
        self.assertGreater(len(self.files), 10, "沒有掃到檔案，檢查本身可能壞了")

    def test_pinyin_of_the_ambiguous_word_is_not_used_as_a_name(self):
        found = [str(p.relative_to(ROOT)) for p in self.files if PINYIN.search(p.name) or PINYIN.search(p.read_text(encoding="utf-8"))]
        self.assertEqual(found, [], "請依功能命名：中轉用 relay，帳號被限制用 account_limited")

    def test_only_the_glossary_wording_is_used_for_each_concept(self):
        found = []
        for path in self.files:
            text = path.read_text(encoding="utf-8")
            for pattern, preferred in SYNONYMS.items():
                if pattern.search(text):
                    found.append(f"{path.relative_to(ROOT)}：請改用 {preferred}")
        self.assertEqual(found, [])

    def test_core_modules_use_the_glossary_terms(self):
        source = "".join((ROOT / name).read_text(encoding="utf-8").lower() for name in ("bot.py", "db.py", "guard.py"))
        self.assertEqual([term for term in REQUIRED_TERMS if term not in source], [])

    def test_the_two_kinds_of_rate_limit_have_different_names(self):
        # 我們對用戶的限制叫 flood；Telegram 對機器人的平台限制叫 rate limit。兩者不可以共用名字。
        source = (ROOT / "bot.py").read_text(encoding="utf-8")
        self.assertIn("class FloodGate", source)
        self.assertIn("RateLimiter", source)
        self.assertNotRegex(source, r"class \w*RateLimit\w*Gate|class Flood\w*RateLimiter")


if __name__ == "__main__":
    unittest.main()
