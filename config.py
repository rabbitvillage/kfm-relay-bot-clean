"""讀取一隻機器人啟動需要的東西，並在啟動時就把明顯的錯誤擋下來。

每隻客服機器人一個資料夾（bots/<代號>/）：

    token      金鑰檔。每隻機器人唯一不同的輸入，由 botctl 或管理機器人寫入，不進版本控管。
    bind_code  一次性的綁定碼，由 botctl 產生。
    data/      這隻機器人的資料庫。

管理機器人（只給業主用的那一隻）另有一個資料夾（manager/）：token 與 data/。
另外三個由管理機器人寫的小檔案（都沒有機密）：

    bots/staff.json             鎖定的後台群組。共用設定沒填 STAFF_CHAT_ID 時，客服機器人以它為準。
    bots/<代號>/bind_request.json  業主在管理機器人選好的綁定（或解除綁定），客服機器人套用後刪掉。
    manager/claim_code          開發者產生的一次性認領碼（這個是機密）：第一個用它按「開始」的人成為業主。

其餘設定來自共用設定檔 shared.env，全部有預設值，可以不建這個檔案。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values

import texts

TOKEN_PATTERN = re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,}")
TOKEN_FILE = "token"
BIND_CODE_FILE = "bind_code"
STATE_FILE = "state.json"  # 機器人自己寫的近況：連上了沒、綁定在哪裡（管理機器人與行程管理會讀）
LAUNCH_ENV = "LAUNCH_ID"  # 行程管理每次啟動機器人時，用這個環境變數交給它一個記號；機器人原樣寫進近況檔
DB_FILE = "data/relay.db"
MANAGER_DB_FILE = "data/manager.db"
STAFF_FILE = "staff.json"  # 放在 bots/ 底下：管理機器人設定好的後台群組
REQUEST_FILE = "bind_request.json"  # 放在 bots/<代號>/：管理機器人轉交的綁定要求
ASSIGN_CODE_FILE = "assign_code"  # 放在 bots/<代號>/：配發給員工用的一次性配對碼
CLAIM_CODE_FILE = "claim_code"  # 放在 manager/：業主的一次性認領碼

_TRUE = {"1", "true", "yes", "on", "是", "開"}
_FALSE = {"0", "false", "no", "off", "否", "關"}
_SETTINGS = frozenset(
    {
        "UPDATE_MODE",
        "TIMEZONE",
        "WELCOME_TEXT",
        "VERIFY_ENABLED",
        "FLOOD_MAX_MESSAGES",
        "FLOOD_WINDOW_SECONDS",
        "STAFF_CHAT_ID",
        "OWNER_IDS",
        "MAX_BOTS",
        "ARCHIVE_KEEP_DAYS",
        "OWNER_REPLY_ENABLED",
    }
)


class ConfigError(Exception):
    """設定有誤；訊息會直接顯示給部署的人看。"""


@dataclass(frozen=True)
class Config:
    """一隻客服機器人的設定。"""

    # 這兩項是機密：repr=False 讓它們不會隨著除錯輸出或錯誤訊息被印出來
    bot_token: str = field(repr=False)
    bind_code: str = field(repr=False)  # 已正規化；空字串＝沒有可用的綁定碼
    db_path: str
    tz: ZoneInfo
    welcome_text: str
    verify_enabled: bool
    flood_max_messages: int  # 單一用戶在一段時間內最多轉入幾則
    flood_window_seconds: int
    staff_chat_id: int | None = None  # 共用設定有填＝只准綁定到這個後台群組；沒填＝看 staff_file
    owner_ids: frozenset[int] = frozenset()  # 業主：可以在話題裡直接綁定、解除綁定的人
    state_path: str | None = None  # 近況檔的位置；None＝不寫（測試時）
    staff_file: str | None = None  # 管理機器人寫的後台群組鎖定檔；None＝不看
    request_path: str | None = None  # 管理機器人轉交綁定要求的位置；None＝不看
    assign_path: str | None = None  # 配發給員工的一次性配對碼放在哪裡；None＝不看（沒有人能成為員工）
    owner_reply_enabled: bool = False  # 業主插話：業主能不能從監督群組回覆客戶（預設關閉）

    @property
    def bot_id(self) -> int:
        """金鑰冒號前面那一段就是機器人的編號（不是機密）。"""
        return int(self.bot_token.partition(":")[0])


@dataclass(frozen=True)
class ManagerConfig:
    """管理機器人的設定。"""

    bot_token: str = field(repr=False)
    db_path: str
    tz: ZoneInfo
    owner_ids: frozenset[int]  # 共用設定的業主名單；空集合而且沒有人認領＝管理機器人不會回應任何人
    max_bots: int  # 業主最多可以放幾隻客服機器人
    staff_chat_id: int | None = None  # 共用設定有填＝管理機器人只接受這個後台群組

    @property
    def bot_id(self) -> int:
        return int(self.bot_token.partition(":")[0])


def normalize_code(raw: str) -> str:
    """綁定碼只比對英數字：忽略大小寫、連字號與空白。"""
    return re.sub(r"[^A-Z0-9]", "", raw.upper())


def code_hash(code: str) -> str:
    return hashlib.sha256(normalize_code(code).encode()).hexdigest()


def read_token(path: Path) -> str:
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise ConfigError(f"找不到金鑰檔 {path}。") from None
    except OSError as e:
        raise ConfigError(f"讀不到金鑰檔 {path}：{e.strerror}") from None
    if not TOKEN_PATTERN.fullmatch(token):
        raise ConfigError(f"金鑰檔 {path} 的內容不是有效的機器人金鑰格式。")
    return token


def permission_warnings(path: Path) -> list[str]:
    """金鑰檔若能被其他使用者讀取，回傳提醒文字。"""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return []
    if mode & 0o077:
        return [f"金鑰檔 {path} 的權限是 {mode:o}，其他使用者讀得到；建議改成 600。"]
    return []


def _int(values: Mapping[str, str], name: str, default: int, minimum: int, maximum: int) -> int:
    raw = values.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} 必須是整數，目前是「{raw}」") from None
    if not minimum <= value <= maximum:
        raise ConfigError(f"{name} 必須介於 {minimum} 到 {maximum} 之間")
    return value


def _bool(values: Mapping[str, str], name: str, default: bool) -> bool:
    raw = values.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ConfigError(f"{name} 只能填 1（開）或 0（關），目前是「{raw}」")


def _owner_ids(values: Mapping[str, str]) -> frozenset[int]:
    ids = set()
    for part in values.get("OWNER_IDS", "").replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit():
            raise ConfigError(f"OWNER_IDS 只能填 Telegram 數字 ID（用逗號分隔），目前有「{part}」")
        ids.add(int(part))
    return frozenset(ids)


def _timezone(values: Mapping[str, str]) -> ZoneInfo:
    name = values.get("TIMEZONE", "").strip() or "Asia/Taipei"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"TIMEZONE「{name}」不是有效的時區名稱，例如 Asia/Taipei。") from None


def _shared_values(shared_env: Path | None, environ: Mapping[str, str] | None) -> dict[str, str]:
    """共用設定檔的內容；同名的環境變數會蓋過檔案裡的值。金鑰不在這裡，只從金鑰檔讀。"""
    values: dict[str, str] = {}
    if shared_env is not None and shared_env.exists():
        values.update({k: v for k, v in dotenv_values(shared_env).items() if v is not None})
    for key, value in (os.environ if environ is None else environ).items():
        if key in _SETTINGS:
            values[key] = value
    mode = values.get("UPDATE_MODE", "").strip().lower() or "polling"
    if mode != "polling":
        raise ConfigError(f"UPDATE_MODE 目前只支援 polling（長輪詢），不支援「{mode}」。")
    return values


def _staff_chat_id(values: Mapping[str, str]) -> int | None:
    raw_chat = values.get("STAFF_CHAT_ID", "").strip()
    if not raw_chat:
        return None
    try:
        staff_chat_id = int(raw_chat)
    except ValueError:
        raise ConfigError(f"STAFF_CHAT_ID 必須是群組的數字 ID，目前是「{raw_chat}」") from None
    if staff_chat_id >= 0:
        raise ConfigError("STAFF_CHAT_ID 必須是負數（群組的 ID 以 -100 開頭）。")
    return staff_chat_id


def read_staff_lock(path: str | Path) -> int | None:
    """管理機器人寫的後台群組鎖定檔裡的群組編號；沒有檔案或看不懂就回傳 None（當作還沒鎖定）。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    chat_id = data.get("chat_id") if isinstance(data, dict) else None
    if isinstance(chat_id, bool) or not isinstance(chat_id, int) or chat_id >= 0:
        return None
    return chat_id


def load(bot_dir: Path, shared_env: Path | None = None, environ: Mapping[str, str] | None = None) -> Config:
    """讀一隻客服機器人的設定。bot_dir 是它的資料夾；shared_env 是共用設定檔（可以不存在）。"""
    values = _shared_values(shared_env, environ)

    code_path = bot_dir / BIND_CODE_FILE
    bind_code = normalize_code(code_path.read_text(encoding="utf-8")) if code_path.exists() else ""

    # 設定檔裡的歡迎詞用 \n 表示換行
    welcome = values.get("WELCOME_TEXT", "").strip().replace("\\n", "\n") or texts.DEFAULT_WELCOME

    return Config(
        bot_token=read_token(bot_dir / TOKEN_FILE),
        bind_code=bind_code,
        db_path=str(bot_dir / DB_FILE),
        tz=_timezone(values),
        welcome_text=welcome,
        verify_enabled=_bool(values, "VERIFY_ENABLED", True),
        flood_max_messages=_int(values, "FLOOD_MAX_MESSAGES", 10, 1, 1000),
        flood_window_seconds=_int(values, "FLOOD_WINDOW_SECONDS", 60, 5, 3600),
        owner_reply_enabled=_bool(values, "OWNER_REPLY_ENABLED", False),
        staff_chat_id=_staff_chat_id(values),
        owner_ids=_owner_ids(values),
        state_path=str(bot_dir / STATE_FILE),
        staff_file=str(bot_dir.parent / STAFF_FILE),
        request_path=str(bot_dir / REQUEST_FILE),
        assign_path=str(bot_dir / ASSIGN_CODE_FILE),
    )


def load_manager(
    manager_dir: Path, shared_env: Path | None = None, environ: Mapping[str, str] | None = None
) -> ManagerConfig:
    """讀管理機器人的設定。manager_dir 是它的資料夾（裡面有 token 與 data/）。"""
    values = _shared_values(shared_env, environ)
    return ManagerConfig(
        bot_token=read_token(manager_dir / TOKEN_FILE),
        db_path=str(manager_dir / MANAGER_DB_FILE),
        tz=_timezone(values),
        owner_ids=_owner_ids(values),
        max_bots=_int(values, "MAX_BOTS", 20, 1, 200),
        staff_chat_id=_staff_chat_id(values),
    )
