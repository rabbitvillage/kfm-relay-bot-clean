"""唯讀查詢工具：只能看資料，不會改到任何資料。

用法：
    python query.py                          列出所有可用的查詢
    python query.py --bot 代號 綁定狀態         查某一隻機器人（本機只有一隻時可以省略 --bot）
    python query.py --bot 代號 查客戶 123456789  需要參數的查詢，參數接在名稱後面
    python query.py --bot 代號 --sql "SELECT ..."  自訂查詢語法
    python query.py --db 路徑 綁定狀態          直接指定資料庫檔案
    python query.py --manager 操作紀錄          查管理機器人的資料庫（業主做過哪些操作）

每個查詢的用途、怎麼解讀、什麼情況不能拿結果做決定，寫在 Docs/custom-queries/README.md。
資料庫裡沒有金鑰。訊息的內容只在對話紀錄那一張表（文字與媒體的註記），其餘只有編號與時間。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import dotenv_values

import botctl
import config
from db import AUDIT_ACTIONS

_YES_NO = "CASE WHEN {} IS NULL THEN '否' ELSE '是' END"
_DIRECTION = "CASE direction WHEN 'in' THEN '客戶來訊' WHEN 'out' THEN '員工回覆' ELSE '機器人註記' END"

# 名稱 -> （說明, 需要的參數, 查詢語法）
# 欄位名稱以「時間」結尾的會自動轉成當地時間；:offset 是時區差，:p1 是第一個參數。
QUERIES: dict[str, tuple[str, list[str], str]] = {
    "員工": (
        "這隻機器人現在配發給哪位員工；沒有資料列＝還沒配發，客戶的訊息不會轉給任何人",
        [],
        "SELECT user_id AS 員工ID, name AS 名稱, username AS 帳號, assigned_at AS 配發時間 FROM employee",
    ),
    "以前的員工": (
        "以前配發過、後來換掉的員工（他們之後傳來的訊息不轉給任何人），最近換掉的在上面",
        [],
        "SELECT user_id AS 員工ID, name AS 名稱, username AS 帳號, assigned_at AS 配發時間, replaced_at AS 換掉時間"
        " FROM former_employees ORDER BY replaced_at DESC, user_id DESC",
    ),
    "待送副本": (
        "還沒送進監督群組的副本：幾筆、最早那一筆是什麼時候排進來的、最近一次送不進去的原因",
        [],
        "SELECT COUNT(*) AS 待送筆數, MIN(created_at) AS 最早排進來的時間, MAX(attempts) AS 最多失敗次數,"
        " (SELECT last_error FROM mirror_outbox WHERE last_error IS NOT NULL ORDER BY id LIMIT 1) AS 最前面那一筆的問題"
        " FROM mirror_outbox",
    ),
    "綁定狀態": (
        "這隻機器人綁在哪個監督群組的哪個話題；沒有資料列＝尚未綁定",
        [],
        "SELECT chat_title AS 監督群組, chat_id AS 群組ID, topic_name AS 話題, thread_id AS 話題編號,"
        " bound_by AS 綁定者ID, bound_at AS 綁定時間 FROM binding",
    ),
    "機器人": (
        "資料庫上次是由哪一隻機器人在使用（換金鑰後會變）",
        [],
        "SELECT key AS 項目, value AS 內容 FROM meta WHERE key IN ('bot_id', 'bot_username') ORDER BY key",
    ),
    "最近客戶": (
        "最近 20 位第一次來訊的客戶",
        [],
        "SELECT user_id AS 客戶ID, name AS 名稱, username AS 帳號, first_seen AS 首次來訊時間,"
        f" {_YES_NO.format('verified_at')} AS 已驗證, {_YES_NO.format('blocked_at')} AS 黑名單"
        " FROM users ORDER BY first_seen DESC, user_id DESC LIMIT 20",
    ),
    "待回覆客戶": (
        "最後一則是客戶來訊、之後員工還沒回覆的客戶，等最久的在上面",
        [],
        "SELECT m.user_id AS 客戶ID, u.name AS 名稱, u.username AS 帳號,"
        " MAX(CASE WHEN m.direction = 'in' THEN m.created_at END) AS 最後來訊時間,"
        " MAX(CASE WHEN m.direction = 'out' THEN m.created_at END) AS 最後回覆時間"
        " FROM message_mapping m LEFT JOIN users u ON u.user_id = m.user_id"
        " WHERE m.direction IN ('in', 'out') AND (u.blocked_at IS NULL)"
        " GROUP BY m.user_id"
        " HAVING MAX(CASE WHEN m.direction = 'in' THEN m.created_at END)"
        " > COALESCE(MAX(CASE WHEN m.direction = 'out' THEN m.created_at END), 0)"
        " ORDER BY 4 LIMIT 100",
    ),
    "每日訊息量": (
        "最近 30 天每天的來訊則數、回覆則數與客戶數",
        [],
        "SELECT date(created_at, 'unixepoch', :offset) AS 日期,"
        " SUM(direction = 'in') AS 客戶來訊, SUM(direction = 'out') AS 員工回覆,"
        " COUNT(DISTINCT user_id) AS 客戶數"
        " FROM message_mapping WHERE direction IN ('in', 'out') GROUP BY 1 ORDER BY 1 DESC LIMIT 30",
    ),
    "黑名單": (
        "目前被封鎖的客戶，新的在上面",
        [],
        "SELECT user_id AS 客戶ID, name AS 名稱, username AS 帳號, blocked_at AS 封鎖時間, blocked_by AS 封鎖者ID"
        " FROM users WHERE blocked_at IS NOT NULL ORDER BY blocked_at DESC, user_id DESC",
    ),
    "未驗證客戶": (
        "來過訊但還沒通過首次驗證的客戶（最近 50 位）",
        [],
        "SELECT user_id AS 客戶ID, name AS 名稱, username AS 帳號, first_seen AS 首次來訊時間"
        " FROM users WHERE verified_at IS NULL ORDER BY first_seen DESC, user_id DESC LIMIT 50",
    ),
    "查客戶": (
        "一位客戶的狀態：何時第一次來訊、是否通過驗證、是否在黑名單",
        ["客戶ID"],
        "SELECT user_id AS 客戶ID, name AS 名稱, username AS 帳號, first_seen AS 首次來訊時間,"
        " verified_at AS 驗證時間, blocked_at AS 封鎖時間, blocked_by AS 封鎖者ID"
        " FROM users WHERE user_id = :p1",
    ),
    "客戶訊息紀錄": (
        "一位客戶最近 50 筆中轉紀錄（只有方向、編號與時間，沒有內容）",
        ["客戶ID"],
        f"SELECT {_DIRECTION} AS 方向, staff_message_id AS 員工私訊編號, user_message_id AS 客戶端訊息編號,"
        " created_at AS 時間 FROM message_mapping WHERE user_id = :p1"
        " ORDER BY created_at DESC, staff_message_id DESC LIMIT 50",
    ),
    "客戶對話內容": (
        "一位客戶最近 50 筆對話紀錄的內容（修改、發現已刪除都會多一筆；媒體只有註記）",
        ["客戶ID"],
        "SELECT at AS 時間, CASE WHEN direction = 'in' THEN '客戶' WHEN chat_id < 0 THEN '業主插話 ' || COALESCE(sender_name, '')"
        " ELSE '員工 ' || COALESCE(sender_name, '') END AS 誰說的,"
        " CASE event WHEN 'edit' THEN '修改' WHEN 'delete' THEN '發現已刪除' ELSE '' END AS 事件,"
        " kind AS 種類, COALESCE(text, '') AS 內容,"
        " COALESCE(media_note, '') AS 媒體註記, CASE delivered WHEN 1 THEN '是' ELSE '否' END AS 已送達"
        " FROM transcript WHERE user_id = :p1 ORDER BY id DESC LIMIT 50",
    ),
    "每日對話則數": (
        "最近 30 天每天記下了幾筆對話紀錄（用來核對每日打包檔裡的則數）",
        [],
        "SELECT date(at, 'unixepoch', :offset) AS 日期, COUNT(*) AS 筆數, SUM(event = 'new') AS 新訊息,"
        " SUM(event = 'edit') AS 修改, SUM(event = 'delete') AS 發現已刪除,"
        " SUM(delivered = 0 AND event != 'delete') AS 未送達 FROM transcript GROUP BY 1 ORDER BY 1 DESC LIMIT 30",
    ),
    "已刪除的訊息": (
        "系統發現已經被刪除的訊息（最近 50 筆）：被刪掉的內容、最後確定還在的時間、發現的時間",
        [],
        "SELECT t.at AS 發現時間, t.user_id AS 客戶ID, u.name AS 名稱,"
        " CASE t.direction WHEN 'in' THEN '客戶' ELSE '員工 ' || COALESCE(t.sender_name, '') END AS 誰說的,"
        " t.kind AS 種類, COALESCE(t.text, '') AS 被刪掉的內容, t.last_seen AS 最後確定還在的時間"
        " FROM transcript t LEFT JOIN users u ON u.user_id = t.user_id WHERE t.event = 'delete'"
        " ORDER BY t.id DESC LIMIT 50",
    ),
}


_ACTION = "CASE action " + " ".join(f"WHEN '{key}' THEN '{text}'" for key, text in AUDIT_ACTIONS.items()) + " ELSE action END"
_AUDIT_COLUMNS = (
    f"at AS 時間, COALESCE(CAST(actor_id AS TEXT), '系統') AS 操作者, {_ACTION} AS 動作, slot AS 代號, detail AS 說明"
)

# 管理機器人資料庫的查詢（用 --manager 選用）
MANAGER_QUERIES: dict[str, tuple[str, list[str], str]] = {
    "操作紀錄": (
        "最近 50 筆操作：誰在什麼時候對哪一隻機器人做了什麼",
        [],
        f"SELECT {_AUDIT_COLUMNS} FROM audit ORDER BY id DESC LIMIT 50",
    ),
    "機器人操作紀錄": (
        "某一隻機器人被做過的所有操作（最近 100 筆）",
        ["代號"],
        f"SELECT {_AUDIT_COLUMNS} FROM audit WHERE slot = :p1 ORDER BY id DESC LIMIT 100",
    ),
}


def connect(path: str) -> sqlite3.Connection:
    """以唯讀方式開啟資料庫：就算查詢語法寫錯成刪除或修改，也會被資料庫拒絕。"""
    if not Path(path).is_file():
        raise SystemExit(f"找不到資料庫檔案：{path}（這隻機器人可能還沒啟動過）")
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only = ON")
    return conn


def run(conn: sqlite3.Connection, sql: str, args: list[str], tz: ZoneInfo) -> tuple[list[str], list[list]]:
    hours = datetime.now(tz).utcoffset().total_seconds() / 3600
    params = {"offset": f"{hours:+g} hours"}
    params.update({f"p{i}": value for i, value in enumerate(args, start=1)})
    cursor = conn.execute(sql, params)
    headers = [column[0] for column in cursor.description or []]
    rows = []
    for row in cursor:
        values = []
        for header, value in zip(headers, row):
            if header.endswith("時間") and isinstance(value, int):
                value = datetime.fromtimestamp(value, tz).strftime("%Y-%m-%d %H:%M:%S")
            values.append("" if value is None else value)
        rows.append(values)
    return headers, rows


def _width(text: str) -> int:
    """中文字在終端機佔兩格，對齊時要算進去。"""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def format_table(headers: list[str], rows: list[list]) -> str:
    cells = [[str(value) for value in row] for row in rows]
    widths = [max([_width(h)] + [_width(row[i]) for row in cells]) for i, h in enumerate(headers)]

    def line(values: list[str]) -> str:
        return "  ".join(v + " " * (w - _width(v)) for v, w in zip(values, widths)).rstrip()

    out = [line(headers), "  ".join("-" * w for w in widths)]
    out += [line(row) for row in cells]
    out.append(f"（共 {len(cells)} 筆）")
    return "\n".join(out)


def usage() -> str:
    lines = []
    for title, queries in (("客服機器人的資料（用 --bot 代號 指定哪一隻）：", QUERIES), ("管理機器人的資料（加上 --manager）：", MANAGER_QUERIES)):
        lines += [title, ""]
        for name, (description, params, _) in queries.items():
            label = " ".join([name] + [f"<{p}>" for p in params])
            lines.append(f"  {label + ' ' * max(1, 26 - _width(label))}{description}")
        lines.append("")
    lines += [
        "用法：python query.py [--bot 代號] 查詢名稱 [參數]",
        "　　　python query.py --manager 查詢名稱 [參數]",
        '自訂：python query.py [--bot 代號 | --manager] --sql "SELECT ..."',
    ]
    return "\n".join(lines)


def _take_option(args: list[str], option: str, meaning: str) -> str | None:
    if option not in args:
        return None
    i = args.index(option)
    if i + 1 >= len(args):
        raise SystemExit(f"{option} 後面要接{meaning}")
    value = args[i + 1]
    del args[i : i + 2]
    return value


def resolve_db_path(args: list[str], environ=os.environ, bots_dir: Path = Path("bots")) -> str:
    """決定要查哪一個資料庫：--db ＞ --bot ＞ 容器內的 BOT_DIR ＞ 本機唯一的一隻。"""
    db_path = _take_option(args, "--db", "資料庫檔案路徑")
    bot = _take_option(args, "--bot", "機器人代號")
    if db_path:
        return db_path
    if bot:
        return str(bots_dir / bot / config.DB_FILE)
    if environ.get("BOT_DIR"):
        return str(Path(environ["BOT_DIR"]) / config.DB_FILE)
    names = sorted(p.name for p in bots_dir.iterdir() if p.is_dir()) if bots_dir.is_dir() else []
    if len(names) == 1:
        return str(bots_dir / names[0] / config.DB_FILE)
    raise SystemExit(f"請用 --bot 代號 指定要查哪一隻機器人。目前有：{'、'.join(names) or '（沒有）'}")


def main(argv: list[str]) -> int:
    args = list(argv)
    if not args:
        print(usage())
        return 0
    queries = QUERIES
    if "--manager" in args:
        args.remove("--manager")
        queries = MANAGER_QUERIES
        db_path = _take_option(args, "--db", "資料庫檔案路徑") or str(botctl.manager_dir() / config.MANAGER_DB_FILE)
    else:
        db_path = resolve_db_path(args)
    if not args:
        print(usage())
        return 0

    if args[0] == "--sql":
        if len(args) < 2:
            raise SystemExit('--sql 後面要接查詢語法，例如 --sql "SELECT COUNT(*) FROM users"')
        sql, sql_args = args[1], args[2:]
    else:
        if args[0] not in queries:
            raise SystemExit(f"沒有「{args[0]}」這個查詢。\n\n{usage()}")
        _, params, sql = queries[args[0]]
        sql_args = args[1:]
        if len(sql_args) != len(params):
            raise SystemExit(f"「{args[0]}」需要參數：{'、'.join(params) or '（不需要參數）'}")

    shared = dotenv_values(os.environ.get("SHARED_ENV", "shared.env"))
    tz = ZoneInfo((os.environ.get("TIMEZONE") or shared.get("TIMEZONE") or "").strip() or "Asia/Taipei")
    conn = connect(db_path)
    try:
        headers, rows = run(conn, sql, sql_args, tz)
    except sqlite3.Error as e:
        raise SystemExit(f"查詢失敗：{e}") from None
    finally:
        conn.close()
    print(format_table(headers, rows))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
