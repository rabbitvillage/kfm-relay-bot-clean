"""管理工具：加入一隻機器人（注入金鑰）、列出、檢查、重發綁定碼、移除。

用法：
    ./botctl add [代號]            加入一隻機器人（會請你貼上金鑰，輸入時不顯示）；代號省略時用機器人的帳號
    ./botctl add 代號 --replace    替已有的代號換一把金鑰（話題綁定與黑名單沿用）
    ./botctl list                 列出所有機器人
    ./botctl show 代號             重新顯示綁定指令
    ./botctl rebind 代號           重發一組綁定碼（要把機器人改綁到別的話題時用）
    ./botctl check [代號…]         檢查金鑰檔是否齊全、格式與權限是否正確（部署前會自動跑）
    ./botctl remove 代號           停用一個代號：金鑰與綁定碼移到 bots/.removed/，資料庫留在原處
    ./botctl manager [--replace]  放入管理機器人（只給業主用的那一隻）的金鑰
    ./botctl claim                產生業主的認領連結（一次性；第一個用它按「開始」的人成為業主）
    ./botctl --instance 名稱 指令…  對另開的一套（例如 b）做上面的事：它的金鑰與設定放在 instances/<名稱>/；
                                  --instance 要寫在指令前面。省略＝第一套（專案資料夾的 bots/、manager/）

上線之後，業主可以自己在 Telegram 對管理機器人下指令來新增、換金鑰、停用機器人；
這個工具留給開發者使用。兩邊寫檔案的是同一段程式（provision）。

金鑰只會被寫進 bots/<代號>/token，不會出現在畫面、指令參數或版本控管裡。
也可以用管線餵入，例如：  pbpaste | ./botctl add 代號

這個工具只用 Python 內建的函式庫，不需要先安裝任何套件。
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import secrets
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,29}")  # 代號會變成容器名稱，所以只收這些字元
TOKEN_PATTERN = re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,}")  # 要和 config.py 的一致（測試會檢查）
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # 去掉容易看錯的 0/O、1/I/L
TOKEN_FILE, CODE_FILE, INFO_FILE, DATA_DIR = "token", "bind_code", "bot.json", "data"
CLAIM_FILE = "claim_code"  # 放在 manager/：業主的認領碼（要和 config.CLAIM_CODE_FILE 一致，測試會檢查）
DISABLED_FILE = "disabled"  # 有這個檔案＝這隻機器人被停用了（金鑰與資料都還在，拿掉記號就恢復）
REMOVED_DIR = ".removed"
RESERVED_NAMES = frozenset({"manager"})  # 行程管理把這個名字留給管理機器人
INSTANCES_DIR = "instances"  # 另開的一套（例如第二套）：instances/<名稱>/ 底下有自己的 bots/、manager/、shared.env，不進版本控管
# 套的名稱會變成映像、容器與主機資料夾名稱的一部分（例如 b → 容器 kfm-b-relay、主機的 /srv/kfm-b-relay-bot），
# 要和 deploy.sh 的檢查一致（測試會檢查）。relay、manager 保留不用：會和第一套的容器名稱混淆。
INSTANCE_PATTERN = re.compile(r"[a-z][a-z0-9]{0,9}")
RESERVED_INSTANCES = frozenset({"relay", "manager"})
# 訊息裡提示的指令。對另一套操作時（use_instance）會加上 --instance 名稱，照著打才會作用在同一套
COMMAND, DEPLOY_COMMAND = "./botctl", "./deploy.sh"


class CtlError(Exception):
    """操作無法完成；訊息會直接顯示給操作的人看。"""


def bots_dir() -> Path:
    return Path(os.environ.get("BOTS_DIR") or ROOT / "bots")


def manager_dir() -> Path:
    return Path(os.environ.get("MANAGER_DIR") or ROOT / "manager")


def shown(path: Path) -> str:
    """訊息裡顯示的位置：在專案資料夾底下的就寫相對位置。"""
    try:
        return str(path.resolve().relative_to(ROOT.resolve()))
    except ValueError:
        return str(path)


def use_instance(name: str) -> Path:
    """之後的操作都改到另開的那一套：instances/<名稱>/ 底下的 bots/ 與 manager/。回傳那一套的資料夾。"""
    global COMMAND, DEPLOY_COMMAND
    if not INSTANCE_PATTERN.fullmatch(name) or name in RESERVED_INSTANCES:
        raise CtlError("套的名稱只能用小寫英文開頭、接小寫英文或數字，最長 10 個字（relay、manager 保留不用），例如 b。")
    base = ROOT / INSTANCES_DIR / name
    for folder in (base.parent, base):
        folder.mkdir(mode=0o700, exist_ok=True)
        os.chmod(folder, 0o700)
    os.environ["BOTS_DIR"] = str(base / "bots")
    os.environ["MANAGER_DIR"] = str(base / "manager")
    COMMAND, DEPLOY_COMMAND = f"./botctl --instance {name}", f"./deploy.sh --instance {name}"
    return base


# ---------- 讀寫檔案 ----------


def write_secret(path: Path, content: str) -> None:
    """寫入機密檔：一建立就是只有自己能讀寫（600），先寫暫存檔再改名，不會留下寫到一半的檔案。"""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    if path.parent.parent == bots_dir():
        os.chmod(bots_dir(), 0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def slot_names(include_disabled: bool = True) -> list[str]:
    """系統裡有哪些客服機器人（代號）。include_disabled=False 時只列出沒被停用的。"""
    root = bots_dir()
    if not root.is_dir():
        return []
    return sorted(
        p.name
        for p in root.iterdir()
        if p.is_dir()
        and NAME_PATTERN.fullmatch(p.name)
        and (p / TOKEN_FILE).exists()
        and (include_disabled or not (p / DISABLED_FILE).exists())
    )


def is_disabled(name: str) -> bool:
    return (bots_dir() / name / DISABLED_FILE).exists()


def set_disabled(name: str, disabled: bool) -> None:
    """停用或重新啟用一隻機器人。只是放上或拿掉一個記號，金鑰、綁定與資料都不動。"""
    marker = bots_dir() / name / DISABLED_FILE
    if disabled:
        write_secret(marker, str(int(time.time())))
    else:
        marker.unlink(missing_ok=True)


def load_info(name: str) -> dict:
    try:
        return json.loads((bots_dir() / name / INFO_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def token_bot_id(name: str) -> str:
    """金鑰冒號前面那一段就是機器人的編號（不是機密）。"""
    try:
        return (bots_dir() / name / TOKEN_FILE).read_text(encoding="utf-8").split(":", 1)[0].strip()
    except OSError:
        return ""


def check_name(name: str) -> None:
    if not NAME_PATTERN.fullmatch(name):
        raise CtlError("代號只能用小寫英文、數字與連字號，開頭不能是連字號，最長 30 個字，例如 agent-a。")
    if name in RESERVED_NAMES:
        raise CtlError(f"{name} 是保留給系統用的名字，請換一個代號。")


def find_slot(bot_id: int) -> str | None:
    """這隻機器人（以編號認）目前掛在哪個代號下；不在系統裡就回傳 None。"""
    for name in slot_names():
        if token_bot_id(name) == str(bot_id):
            return name
    return None


def manager_bot_id() -> str:
    try:
        return (manager_dir() / TOKEN_FILE).read_text(encoding="utf-8").split(":", 1)[0].strip()
    except OSError:
        return ""


def name_from_username(username: str) -> str:
    """沒指定代號時，用機器人的帳號當代號（轉成代號允許的字元）。"""
    name = re.sub(r"[^a-z0-9-]+", "-", username.lower()).strip("-")[:30].strip("-")
    check_name(name)
    return name


def new_code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(12))
    return "-".join(raw[i : i + 4] for i in range(0, 12, 4))


# ---------- 金鑰 ----------


def read_token(stdin=None) -> str:
    """從隱藏輸入或管線讀金鑰。不接受寫在指令參數裡：那樣會留在指令歷史與行程清單。"""
    stdin = sys.stdin if stdin is None else stdin
    if stdin.isatty():
        token = getpass.getpass("請貼上機器人金鑰（輸入時不會顯示），再按 Enter：")
    else:
        token = stdin.readline()
    token = token.strip()
    if not TOKEN_PATTERN.fullmatch(token):
        raise CtlError("這不是有效的機器人金鑰格式（應該像 123456789:AAxx…，向 @BotFather 申請）。沒有存檔。")
    return token


def fetch_me(token: str, timeout: float = 15) -> dict:
    """向 Telegram 查這把金鑰是哪一隻機器人。錯誤訊息一律不帶網址，因為網址裡有金鑰。"""
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=timeout) as response:
            body = json.load(response)
    except urllib.error.HTTPError as e:
        if e.code in (401, 404):
            raise CtlError("Telegram 不認得這把金鑰（可能貼錯，或已在 @BotFather 重新產生過）。沒有存檔。") from None
        raise CtlError(f"Telegram 回應錯誤（{e.code}），請稍後再試。沒有存檔。") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise CtlError("連不到 Telegram，請檢查網路後再試。沒有存檔。") from None
    if not body.get("ok") or not body.get("result", {}).get("is_bot"):
        raise CtlError("Telegram 不認得這把金鑰。沒有存檔。")
    return body["result"]


def fetch_webhook_url(token: str, timeout: float = 15) -> str:
    """這隻機器人目前有沒有接在別的系統上（設了網路回呼）。有就回傳對方的網域，沒有或查不到就回傳空字串。

    機器人一啟動就會把網路回呼取消掉、改由這個系統收訊息，所以匯入前要先讓操作的人知道。
    """
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getWebhookInfo", timeout=timeout) as response:
            url = json.load(response).get("result", {}).get("url") or ""
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return ""
    return urllib.parse.urlsplit(url).hostname or ("（不明）" if url else "")


# ---------- 各個指令 ----------


def bind_steps(username: str, code: str) -> str:
    return (
        "部署之後，請在 Telegram 做兩件事：\n"
        f"  1. 把 @{username} 加進後台群組（不必設為管理員）。\n"
        "  2. 到要綁定的話題裡（不是「一般」），貼上這一行：\n"
        "\n"
        f"     /bind@{username} {code}\n"
        "\n"
        "機器人回覆「已綁定」就完成。綁定碼只能用一次。"
    )


def provision(
    token: str, me: dict, name: str | None = None, *, replace: bool = False, extra: dict | None = None
) -> dict:
    """把一隻客服機器人放進系統：寫入金鑰檔、基本資料與綁定碼。

    管理工具（開發者）與管理機器人（業主）共用這一段，所以規則只有一份。
    token 是金鑰，me 是用這把金鑰向 Telegram 查到的身分；name 省略時用機器人的帳號當代號。
    replace=True 代表替已有的代號換金鑰（話題綁定與黑名單沿用）。
    extra 是要一併記在基本資料裡的欄位（例如由誰、用哪種方式加入）；不可以放金鑰。
    回傳 name（代號）、username、display（名稱）、code（綁定碼）、replaced、old（換金鑰前的基本資料）。
    """
    username, display = me.get("username") or "?", me.get("first_name") or ""
    if not TOKEN_PATTERN.fullmatch(token) or token.split(":", 1)[0] != str(me.get("id")):
        raise CtlError("金鑰和查到的機器人對不起來。沒有存檔。")
    if not me.get("is_bot"):
        raise CtlError("這把金鑰不是機器人的金鑰。沒有存檔。")
    if str(me["id"]) == manager_bot_id():
        raise CtlError("這是管理機器人自己的金鑰，不能當成客服機器人加入。沒有存檔。")
    if name is None:
        name = find_slot(me["id"]) if replace else name_from_username(username)
        if name is None:
            raise CtlError("換金鑰要指定代號。沒有存檔。")
    check_name(name)
    slot = bots_dir() / name
    exists = (slot / TOKEN_FILE).exists()
    old = load_info(name)
    if exists and not replace:
        raise CtlError(f"代號 {name} 已經存在（@{old.get('username', '?')}）。要換金鑰請用換金鑰的功能。沒有存檔。")
    if replace and not exists:
        raise CtlError(f"代號 {name} 不存在，不能換金鑰。沒有存檔。")
    other = find_slot(me["id"])
    if other is not None and other != name:
        raise CtlError(f"這隻機器人（@{username}）已經加在代號 {other}。同一把金鑰同時只能給一個程式用。沒有存檔。")

    # 先寫基本資料與綁定碼，最後才寫金鑰：行程管理看到金鑰檔就會啟動機器人，那時其他檔案都已經就緒
    slot.parent.mkdir(mode=0o700, exist_ok=True)
    slot.mkdir(mode=0o700, exist_ok=True)
    info = dict(old) if exists else {}
    info.update({"id": me["id"], "username": username, "name": display})
    info.setdefault("added_at", int(time.time()))
    info.update(extra or {})
    if exists:
        info["token_changed_at"] = int(time.time())
    write_secret(slot / INFO_FILE, json.dumps(info, ensure_ascii=False, indent=1))
    if not (slot / CODE_FILE).exists():
        write_secret(slot / CODE_FILE, new_code())
    write_secret(slot / TOKEN_FILE, token)
    code = (slot / CODE_FILE).read_text(encoding="utf-8").strip()
    return {"name": name, "username": username, "display": display, "code": code, "replaced": exists, "old": old}


def cmd_add(
    name: str | None,
    replace: bool,
    *,
    token_reader: Callable[[], str] = read_token,
    me_fetcher: Callable[[str], dict] = fetch_me,
) -> str:
    if replace and name is None:
        raise CtlError(f"換金鑰要指定代號，例如 {COMMAND} add agent-a --replace。")
    if name is not None:
        # 有指定代號就先檢查，免得貼完金鑰才發現代號有問題
        check_name(name)
        exists = (bots_dir() / name / TOKEN_FILE).exists()
        if exists and not replace:
            current = load_info(name).get("username", "?")
            raise CtlError(f"代號 {name} 已經存在（@{current}）。要換金鑰請加上 --replace。")
        if replace and not exists:
            raise CtlError(f"代號 {name} 不存在，不能換金鑰。要新增請拿掉 --replace。")

    token = token_reader()
    me = me_fetcher(token)
    result = provision(token, me, name, replace=replace, extra={"source": "botctl"})
    name, username, display, code, old = (result[key] for key in ("name", "username", "display", "code", "old"))

    where = shown(bots_dir() / name / TOKEN_FILE)
    if result["replaced"]:
        lines = [
            f"✅ 已換金鑰：{name}　@{old.get('username', '?')} → @{username}（{display}）",
            f"   金鑰存在 {where}（權限 600，不進版本控管）。",
            "   話題綁定與黑名單沿用，不必重新綁定。",
            "   注意：主機上已經有這個代號時，部署不會覆蓋主機上的金鑰；正式環境請由業主在管理機器人裡換金鑰。",
        ]
        if old.get("id") != me["id"]:
            lines += [
                f"   請把 @{username} 加進後台群組。",
                f"   客戶要先對 @{username} 傳訊息，才收得到員工的回覆。",
            ]
        lines += ["", "若這個代號還沒綁定過話題：", bind_steps(username, code)]
    else:
        lines = [
            f"✅ 已加入：{name} → @{username}（{display}）",
            f"   金鑰存在 {where}（權限 600，不進版本控管）。",
            "",
            bind_steps(username, code),
        ]
    if me.get("can_join_groups") is False:
        lines += ["", "⚠️ 這隻機器人被設定成不能加入群組。請到 @BotFather 開啟 Allow Groups，否則加不進後台群組。"]
    if me.get("has_topics_enabled"):
        lines += ["", "⚠️ 這隻機器人開啟了「私訊話題模式」，本模板尚未支援，請到 @BotFather 關閉。"]
    return "\n".join(lines)


def cmd_manager(
    replace: bool,
    *,
    token_reader: Callable[[], str] = read_token,
    me_fetcher: Callable[[str], dict] = fetch_me,
) -> str:
    """放入管理機器人的金鑰。管理機器人只給業主用，不面對用戶。"""
    token_path = manager_dir() / TOKEN_FILE
    if token_path.exists() and not replace:
        raise CtlError("已經有管理機器人的金鑰了。要換一把請加上 --replace。")
    token = token_reader()
    me = me_fetcher(token)
    username = me.get("username") or "?"
    if find_slot(me["id"]) is not None:
        raise CtlError(f"@{username} 已經是客服機器人（代號 {find_slot(me['id'])}），不能同時當管理機器人。沒有存檔。")
    manager_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    info = {"id": me["id"], "username": username, "name": me.get("first_name") or "", "added_at": int(time.time())}
    write_secret(manager_dir() / INFO_FILE, json.dumps(info, ensure_ascii=False, indent=1))
    write_secret(token_path, token)
    lines = [
        f"✅ 管理機器人：@{username}（{info['name']}）",
        f"   金鑰存在 {shown(token_path)}（權限 600，不進版本控管）。部署（{DEPLOY_COMMAND}）後生效。",
        "   業主要先對它按一次「開始」，它才能主動通知業主。",
    ]
    if not me.get("can_manage_bots"):
        lines += [
            "",
            "ℹ️ 這隻機器人還沒開啟「代管模式」，所以業主只能用「貼上金鑰」新增機器人。",
            "   要讓業主能「一鍵建立」：到 @BotFather 的小程式，在這隻機器人的設定裡開啟 Bot Management Mode。",
        ]
    return "\n".join(lines)


def cmd_claim() -> str:
    """產生業主的認領連結。給還不知道 Telegram 數字 ID 的業主用：他點開連結按「開始」，就成為業主。

    認領碼寫在 manager/claim_code（權限 600，不進版本控管），部署時送上主機。只能用一次；
    重新執行會換一組新的，還沒用過的舊連結跟著作廢。
    """
    if not (manager_dir() / TOKEN_FILE).exists():
        raise CtlError(f"還沒有管理機器人的金鑰。請先執行 {COMMAND} manager 放入。")
    try:
        username = json.loads((manager_dir() / INFO_FILE).read_text(encoding="utf-8")).get("username") or ""
    except (OSError, ValueError, AttributeError):
        username = ""
    if not username or username == "?":
        raise CtlError(f"找不到管理機器人的帳號（{shown(manager_dir() / INFO_FILE)}）。請用 {COMMAND} manager --replace 重新放入一次金鑰。")
    code = new_code()
    write_secret(manager_dir() / CLAIM_FILE, code)
    return "\n".join(
        [
            "✅ 業主的認領連結（一次性；請只私下交給業主本人，不要貼在群組或任何文件裡）：",
            "",
            f"   https://t.me/{username}?start={code.replace('-', '')}",
            "",
            f"部署（{DEPLOY_COMMAND}）之後才有效。業主點開後按「開始」就成為業主，管理機器人會接著帶他走開通步驟。",
            f"用過一次就失效；要再發一條（例如給第二位業主），重新執行 {COMMAND} claim。",
            "重新執行時，還沒有人用過的舊連結會跟著作廢。",
        ]
    )


def cmd_list(names_only: bool = False) -> str:
    names = slot_names()
    if names_only:
        return "\n".join(names)
    lines = []
    if (manager_dir() / TOKEN_FILE).exists():
        try:
            info = json.loads((manager_dir() / INFO_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = {}
        lines.append(f"管理機器人：@{info.get('username', '?')}（{info.get('name', '')}）")
    if not names:
        lines.append(f"目前沒有任何客服機器人。用 {COMMAND} add 代號 加入第一隻。")
        return "\n".join(lines)
    lines.append(f"共 {len(names)} 隻客服機器人（這是本機的清單；業主在主機上新增的不會出現在這裡）：")
    for name in names:
        info = load_info(name)
        lines.append(f"  {name}　@{info.get('username', '?')}（{info.get('name', '')}）")
    lines.append("話題綁定狀態存在各自的資料庫，請用查詢工具「綁定狀態」查看。")
    return "\n".join(lines)


def _require(name: str) -> Path:
    check_name(name)
    slot = bots_dir() / name
    if not (slot / TOKEN_FILE).exists():
        raise CtlError(f"沒有 {name} 這個代號。用 {COMMAND} list 看目前有哪些。")
    return slot


def cmd_show(name: str) -> str:
    slot = _require(name)
    if not (slot / CODE_FILE).exists():
        raise CtlError(f"{name} 沒有綁定碼。用 {COMMAND} rebind {name} 產生一組。")
    return bind_steps(load_info(name).get("username", "?"), (slot / CODE_FILE).read_text(encoding="utf-8").strip())


def cmd_rebind(name: str) -> str:
    slot = _require(name)
    code = new_code()
    write_secret(slot / CODE_FILE, code)
    return (
        f"已替 {name} 產生新的綁定碼，舊的作廢。\n"
        "重新部署之前，機器人仍留在原本的話題。\n\n" + bind_steps(load_info(name).get("username", "?"), code)
    )


def cmd_check(names: list[str]) -> str:
    """部署前的檢查：金鑰檔在不在、格式對不對、權限會不會太寬。不連網，也不印出金鑰。"""
    names = names or slot_names()
    problems, lines = [], []
    manager_token = manager_dir() / TOKEN_FILE
    if manager_token.exists():
        mode = stat.S_IMODE(manager_token.stat().st_mode)
        if not TOKEN_PATTERN.fullmatch(manager_token.read_text(encoding="utf-8").strip()):
            problems.append("管理機器人：金鑰檔的內容不是有效的金鑰格式")
        elif mode & 0o077:
            problems.append(f"管理機器人：金鑰檔權限是 {mode:o}，其他使用者讀得到，請改成 600")
        else:
            lines.append("  管理機器人　金鑰檔正常")
    if not names and not manager_token.exists():
        raise CtlError(f"本機沒有任何金鑰可以部署。先用 {COMMAND} add 代號 或 {COMMAND} manager 加入。")
    for name in names:
        check_name(name)
        token_path = bots_dir() / name / TOKEN_FILE
        if not token_path.exists():
            problems.append(f"{name}：找不到金鑰檔")
            continue
        if not TOKEN_PATTERN.fullmatch(token_path.read_text(encoding="utf-8").strip()):
            problems.append(f"{name}：金鑰檔的內容不是有效的金鑰格式")
            continue
        mode = stat.S_IMODE(token_path.stat().st_mode)
        if mode & 0o077:
            problems.append(f"{name}：金鑰檔權限是 {mode:o}，其他使用者讀得到，請改成 600")
            continue
        if not (bots_dir() / name / CODE_FILE).exists():
            problems.append(f"{name}：沒有綁定碼，請執行 {COMMAND} rebind {name}")
            continue
        lines.append(f"  {name}　@{load_info(name).get('username', '?')}　金鑰檔正常")
    if problems:
        raise CtlError("以下金鑰檔有問題，已停止：\n  " + "\n  ".join(problems))
    return "\n".join([f"檢查通過，共 {len(lines)} 隻："] + lines)


def cmd_remove(name: str) -> str:
    """停用一個代號。金鑰與綁定碼不刪除，而是移到 bots/.removed/，萬一移錯還能搬回來。"""
    slot = _require(name)
    target = bots_dir() / REMOVED_DIR / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}"
    target.parent.mkdir(mode=0o700, exist_ok=True)
    target.mkdir(mode=0o700)
    for filename in (TOKEN_FILE, CODE_FILE, INFO_FILE):
        if (slot / filename).exists():
            os.replace(slot / filename, target / filename)
    lines = [
        f"已停用 {name}。金鑰與綁定碼移到 {shown(target)}/，沒有刪除。",
        "確定不再需要時，請到 @BotFather 讓這把金鑰失效，再自行刪除那個資料夾。",
    ]
    if (slot / DATA_DIR).exists():
        lines.append(f"資料庫留在 {shown(slot / DATA_DIR)}/。")
    else:
        try:
            slot.rmdir()  # 只會移除已經空了的資料夾
        except OSError:
            pass
    lines.append("主機上已經在跑的容器不會自動停止，請在部署時另外處理。")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if any(TOKEN_PATTERN.fullmatch(arg) for arg in args):
        print("不要把金鑰寫在指令裡（會留在指令歷史）。請只打 ./botctl add 代號，再依提示貼上金鑰。", file=sys.stderr)
        return 2

    parser = argparse.ArgumentParser(prog="botctl", description="管理中轉機器人：注入金鑰、列出、檢查、重發綁定碼、移除。")
    parser.add_argument(
        "--instance", metavar="名稱", help="對另開的一套（例如 b）操作：金鑰與設定放在 instances/<名稱>/；省略＝第一套"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add", help="加入一隻機器人，或替已有的代號換金鑰")
    add.add_argument("name", nargs="?", help="代號，例如 agent-a；省略時用機器人的帳號")
    add.add_argument("--replace", action="store_true", help="替已有的代號換一把金鑰")
    listing = sub.add_parser("list", help="列出所有機器人")
    listing.add_argument("--names", action="store_true", help="只印代號，一行一個（給部署腳本用）")
    sub.add_parser("check", help="部署前檢查金鑰檔").add_argument("names", nargs="*", help="代號；省略＝全部")
    manager = sub.add_parser("manager", help="放入管理機器人的金鑰")
    manager.add_argument("--replace", action="store_true", help="換一把管理機器人的金鑰")
    sub.add_parser("claim", help="產生業主的認領連結（一次性）")
    for command, text in (("show", "重新顯示綁定指令"), ("rebind", "重發一組綁定碼"), ("remove", "停用一個代號")):
        sub.add_parser(command, help=text).add_argument("name", help="代號")
    options = parser.parse_args(args)

    try:
        if options.instance is not None:  # 空字串也要擋下來，不可以當成第一套
            use_instance(options.instance)
        if options.command == "add":
            print(cmd_add(options.name, options.replace))
        elif options.command == "list":
            print(cmd_list(options.names))
        elif options.command == "check":
            print(cmd_check(options.names))
        elif options.command == "manager":
            print(cmd_manager(options.replace))
        elif options.command == "claim":
            print(cmd_claim())
        elif options.command == "show":
            print(cmd_show(options.name))
        elif options.command == "rebind":
            print(cmd_rebind(options.name))
        else:
            print(cmd_remove(options.name))
    except CtlError as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
