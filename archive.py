"""每日打包對話紀錄：把所有客服機器人前一天的對話，收成一個 .tar 檔放在主機上。

    python archive.py                    補齊還沒打包的日子（到昨天為止），並清掉超過保留天數的舊檔
    python archive.py --day 2026-10-08   重新打包指定的一天（會蓋掉那一天原本的檔案）
    python archive.py --list             列出目前有哪些打包檔

平常不必手動執行：行程管理（supervisor.py）每隔幾分鐘會呼叫一次 run_due()。

打包檔的位置由環境變數 ARCHIVE_DIR 決定（容器內是 /app/archive，對應主機的 archive/ 資料夾）。
檔名是 transcripts-日期.tar，裡面每隻機器人兩個檔案：
    <代號>.txt     給人讀的版本，依客戶分段
    <代號>.jsonl   給程式讀的版本，一行一則
另有一個 manifest.json 記錄這一天的範圍與每隻機器人的則數。

「一天」依共用設定的 TIMEZONE 劃分。訊息在哪一天被修改，那一次修改就記在哪一天的檔案裡；
發現某一則已經被刪除也一樣，記在「發現的那一天」，並附上被刪掉的內容（已經打包好的舊檔不會回頭改）。
Telegram 不會通知機器人「訊息被刪除」，所以只有系統自己發現的才標得出來（詳見 manifest.json 的說明）。

這個檔案只用 Python 內建的函式庫，不讀金鑰，資料庫一律以唯讀方式開啟。
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import sqlite3
import sys
import tarfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import botctl

ROOT = Path(__file__).resolve().parent
DB_FILE = "data/relay.db"  # 和 config.DB_FILE 一致（測試會檢查）
NAME_PATTERN = re.compile(r"transcripts-(\d{4}-\d{2}-\d{2})\.tar")
DEFAULT_KEEP_DAYS = 30
DEFAULT_TIMEZONE = "Asia/Taipei"

DELETED_NOTE = (
    "Telegram 不會通知機器人「訊息被刪除」，所以「已刪除」只有在系統自己發現時才標得出來："
    "目前是員工回覆某一則客戶訊息、而那一則已經被客戶刪除的時候。沒有被發現的刪除不會有標記；"
    "不論有沒有標記，被刪掉的訊息在收到當下的內容都保留在這份紀錄裡。"
    "「已刪除」記在發現的那一天，時間是發現的時間，不是刪除的時間。"
    "修改過的訊息會多一筆「修改」，原本的內容也留著。"
)

# 和 db.VIA_TEXT 一致（測試會檢查）。這個檔案不匯入 db.py，行程管理才不必載入多餘的東西。
VIA_TEXT = {
    "reply": "員工回覆這一則時，Telegram 回覆找不到它",
}

log = logging.getLogger("archive")


def archive_dir() -> Path:
    return Path(os.environ.get("ARCHIVE_DIR") or ROOT / "archive")


def archive_path(day: date) -> Path:
    return archive_dir() / f"transcripts-{day.isoformat()}.tar"


def read_settings(shared_env: Path | None = None, environ=None) -> tuple[ZoneInfo, int]:
    """回傳（時區, 打包檔保留幾天）。同名的環境變數會蓋過共用設定檔；保留天數填 0＝不自動刪除。"""
    environ = os.environ if environ is None else environ
    shared_env = Path(environ.get("SHARED_ENV", "shared.env")) if shared_env is None else shared_env
    values: dict[str, str] = {}
    try:
        for line in shared_env.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and not key.lstrip().startswith("#"):
                values[key.strip()] = value.strip()
    except (OSError, ValueError):  # 檔案不在、讀不到，或內容不是 UTF-8：都用預設值
        pass
    for key in ("TIMEZONE", "ARCHIVE_KEEP_DAYS"):
        if key in environ:
            values[key] = environ[key]
    try:
        tz = ZoneInfo(values.get("TIMEZONE") or DEFAULT_TIMEZONE)
    except Exception:
        tz = ZoneInfo(DEFAULT_TIMEZONE)
    try:
        keep_days = max(0, int(values.get("ARCHIVE_KEEP_DAYS") or DEFAULT_KEEP_DAYS))
    except ValueError:
        keep_days = DEFAULT_KEEP_DAYS
    return tz, keep_days


def setup_logging(label: str) -> None:
    """設定紀錄的格式。label 是寫在每一行前面的名字（行程管理也用這個函式，它的紀錄和各機器人的出現在同一個地方）。

    時間用共用設定的時區顯示，和各機器人的紀錄（bot.setup_logging）一致；主機本身是世界標準時間，
    不轉的話同一份紀錄裡會有兩種時間。
    """
    fmt = f"%(asctime)s {label} %(levelname)s: %(message)s"
    logging.basicConfig(format=fmt, level=logging.INFO)
    tz, _ = read_settings()
    formatter = logging.Formatter(fmt)
    formatter.converter = lambda *args: datetime.fromtimestamp(args[-1], tz).timetuple()
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)


def day_bounds(day: date, tz: ZoneInfo) -> tuple[int, int]:
    """這一天從幾點到幾點（Unix 秒數，含頭不含尾）。"""
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    following = day + timedelta(days=1)
    end = datetime(following.year, following.month, following.day, tzinfo=tz)
    return int(start.timestamp()), int(end.timestamp())


def read_rows(db_path: Path, start: int, end: int) -> list[dict]:
    """某一隻機器人在這段時間內的對話紀錄。資料庫不存在、或還是沒有對話紀錄的舊版，都當作沒有資料。"""
    if not db_path.is_file():
        return []
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'transcript'").fetchone() is None:
            return []
        # 這兩個欄位是後來才加的；機器人用新版啟動時會自動補上，還沒補上之前當作空值
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(transcript)")}
        extra = ", ".join(f"t.{name}" if name in columns else f"NULL AS {name}" for name in ("via", "last_seen"))
        rows = conn.execute(
            "SELECT t.id, t.at, t.user_id, u.name AS user_name, u.username AS user_username, t.direction, t.event,"
            f" t.chat_id, t.message_id, t.sender_id, t.sender_name, t.kind, t.text, t.media_note, t.delivered, {extra}"
            " FROM transcript t LEFT JOIN users u ON u.user_id = t.user_id"
            " WHERE t.at >= ? AND t.at < ? ORDER BY t.id",
            (start, end),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _who(row: dict) -> str:
    parts = [row["user_name"] or "（沒有名稱）"]
    if row["user_username"]:
        parts.append(f"@{row['user_username']}")
    return f"{'　'.join(parts)}　ID {row['user_id']}"


def render_text(slot: str, day: date, rows: list[dict], tz: ZoneInfo) -> str:
    """給人讀的版本：依客戶分段，每段依時間排列。"""
    lines = [f"客服機器人 {slot}　{day.isoformat()} 的對話紀錄（{tz.key}），共 {len(rows)} 則", ""]
    by_user: dict[int, list[dict]] = {}
    for row in rows:
        by_user.setdefault(row["user_id"], []).append(row)
    for user_rows in by_user.values():
        lines.append(f"===== 客戶 {_who(user_rows[0])} =====")
        for row in user_rows:
            clock = datetime.fromtimestamp(row["at"], tz).strftime("%H:%M:%S")
            if row["direction"] == "in":
                speaker = "客戶"
            elif row["chat_id"] < 0:  # 從監督群組送出去的：業主插話
                speaker = f"業主插話 {row['sender_name'] or '（沒有名稱）'}（ID {row['sender_id']}）"
            else:
                speaker = f"員工 {row['sender_name'] or '（沒有名稱）'}（ID {row['sender_id']}）"
            marks = []
            if row["event"] == "edit":
                marks.append(f"修改了第 {row['message_id']} 則，以下是修改後的內容")
            if row["event"] == "delete":
                seen = (
                    datetime.fromtimestamp(row["last_seen"], tz).strftime("%Y-%m-%d %H:%M:%S") if row["last_seen"] else "不明"
                )
                how = VIA_TEXT.get(row["via"], row["via"] or "不明")
                marks.append(f"已刪除：第 {row['message_id']} 則，最後確定還在的時間 {seen}；發現方式：{how}；以下是被刪掉的內容")
            if row["kind"] != "文字":
                marks.append(row["kind"] + (f"：{row['media_note']}" if row["media_note"] else ""))
            elif row["media_note"]:
                marks.append(row["media_note"])
            if not row["delivered"] and row["event"] != "delete":
                marks.append("沒有轉給員工" if row["direction"] == "in" else "沒有送達客戶")
            head = f"[{clock}] {speaker}" + "".join(f"〔{mark}〕" for mark in marks)
            body = (row["text"] or "").replace("\n", "\n    ")
            lines.append(f"{head}：{body}" if body else head)
        lines.append("")
    if not rows:
        lines.append("這一天沒有對話。")
    return "\n".join(lines) + "\n"


def _add(tar: tarfile.TarFile, name: str, content: str, mtime: int) -> None:
    data = content.encode("utf-8")
    info = tarfile.TarInfo(name)
    info.size, info.mtime, info.mode = len(data), mtime, 0o600
    tar.addfile(info, io.BytesIO(data))


def build(day: date, tz: ZoneInfo, now: float | None = None) -> Path:
    """打包某一天。先寫暫存檔再改名，不會留下寫到一半的打包檔。回傳打包檔的位置。"""
    now = int(time.time() if now is None else now)
    start, end = day_bounds(day, tz)
    folder = archive_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    prefix = f"transcripts-{day.isoformat()}"
    counts: dict[str, int] = {}
    deleted = 0
    path = archive_path(day)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f, tarfile.open(fileobj=f, mode="w") as tar:
            for slot in botctl.slot_names():  # 停用中的機器人也算：它停用之前的對話一樣要留
                rows = read_rows(botctl.bots_dir() / slot / DB_FILE, start, end)
                counts[slot] = len(rows)
                deleted += sum(row["event"] == "delete" for row in rows)
                if not rows:
                    continue
                _add(tar, f"{prefix}/{slot}.txt", render_text(slot, day, rows, tz), now)
                jsonl = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
                _add(tar, f"{prefix}/{slot}.jsonl", jsonl, now)
            manifest = {
                "day": day.isoformat(),
                "timezone": tz.key,
                "from": start,
                "until": end,
                "built_at": now,
                "messages": counts,
                "total": sum(counts.values()),
                "marked_deleted": deleted,  # 這一天發現、並標註為已刪除的則數（已包含在上面的數字裡）
                "note": DELETED_NOTE,
            }
            _add(tar, f"{prefix}/manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", now)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    log.info("已打包 %s 的對話紀錄：%d 則，%s", day.isoformat(), sum(counts.values()), path.name)
    return path


def existing() -> dict[date, Path]:
    """目前有哪些打包檔：日期 -> 檔案。只認檔名完全符合格式的，其他檔案一律不碰。"""
    folder = archive_dir()
    found = {}
    if folder.is_dir():
        for path in folder.iterdir():
            match = NAME_PATTERN.fullmatch(path.name)
            if match and path.is_file():
                try:
                    found[date.fromisoformat(match.group(1))] = path
                except ValueError:
                    continue
    return found


def prune(today: date, keep_days: int) -> list[Path]:
    """刪掉超過保留天數的打包檔（一個一個刪，只刪檔名符合格式的）。keep_days 為 0＝不刪。"""
    if keep_days <= 0:
        return []
    removed = []
    for day, path in sorted(existing().items()):
        if (today - day).days > keep_days:
            path.unlink(missing_ok=True)
            removed.append(path)
            log.info("打包檔 %s 已超過 %d 天，已刪除。", path.name, keep_days)
    return removed


def run_due(now: float | None = None, shared_env: Path | None = None) -> list[Path]:
    """補齊到昨天為止還沒打包的日子，再清掉過期的舊檔。回傳這次新做出來的打包檔。

    第一次執行只打包昨天；之後若中間停機了幾天，會從上次打包的隔天補起（最多補到保留天數的範圍）。
    """
    now = time.time() if now is None else now
    tz, keep_days = read_settings(shared_env)
    today = datetime.fromtimestamp(now, tz).date()
    yesterday = today - timedelta(days=1)
    done = existing()
    first = max(done) + timedelta(days=1) if done else yesterday
    if keep_days > 0:
        first = max(first, today - timedelta(days=keep_days))
    built = []
    day = first
    while day <= yesterday:
        if day not in done:
            built.append(build(day, tz, now))
        day += timedelta(days=1)
    prune(today, keep_days)
    return built


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    setup_logging("archive")
    if "--list" in args:
        found = existing()
        for day, path in sorted(found.items()):
            print(f"{day.isoformat()}　{path.stat().st_size} 位元組　{path}")
        print(f"（共 {len(found)} 個打包檔，位置：{archive_dir()}）")
        return 0
    if "--day" in args:
        index = args.index("--day")
        try:
            day = date.fromisoformat(args[index + 1])
        except (IndexError, ValueError):
            print("--day 後面要接日期，例如 --day 2026-10-08", file=sys.stderr)
            return 1
        tz, _ = read_settings()
        if day >= datetime.now(tz).date():
            print("只能打包已經過完的日子（今天還沒結束）。", file=sys.stderr)
            return 1
        print(build(day, tz))
        return 0
    if args:
        print("用法：python archive.py [--day 日期 | --list]", file=sys.stderr)
        return 1
    built = run_due()
    print(f"這次新打包了 {len(built)} 個檔案。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
