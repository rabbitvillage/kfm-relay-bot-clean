"""行程管理：在同一個容器裡，替每一隻客服機器人各開一個獨立的程式，並看著它們。

業主在 Telegram 對管理機器人下指令新增機器人時，管理機器人只是把金鑰寫進 bots/<代號>/；
這個程式每隔幾秒比對「該有哪些機器人」與「現在開著哪些」：多的啟動、少的停止、金鑰換了就重啟、當掉就重開。
每一隻機器人仍然是各自獨立的程式，一隻出問題不會拖累別隻。

    python supervisor.py                         啟動（客服機器人那個容器的主程式）
    python supervisor.py --status                列出每一隻的狀態；全部上線時結束代碼為 0，否則為 1
    python supervisor.py --status --require a b  只要求指定的代號上線（部署時用來確認原本在跑的都回來了）
    python supervisor.py --running               只印出目前上線中的代號，一行一個
    python supervisor.py --plan                  只檢查不啟動：會開哪些機器人、它們的設定讀不讀得懂（不連網）

另外每隔幾分鐘順便看一次：昨天的對話紀錄打包了沒（archive.py），沒有就打包。

這個檔案執行時只用 Python 內建的函式庫，而且從頭到尾不讀金鑰的內容，只看金鑰檔在不在、有沒有換過。
管理機器人不歸它管：管理機器人在另一個容器，客服機器人的程式讀不到它的金鑰。
"""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import archive
import botctl

ROOT = Path(__file__).resolve().parent
STATUS_FILE = "status.json"  # 這個程式寫的：某一隻的程式現在是什麼狀況
STATE_FILE = "state.json"  # 機器人自己寫的：連上 Telegram 了、綁定在哪裡（和 config.STATE_FILE 一致）
# 每次啟動機器人時，用這個環境變數交給它一個只用一次的記號；它連上 Telegram 之後要原樣寫進近況檔
# （和 config.LAUNCH_ENV 一致，測試會檢查）
LAUNCH_ENV = "LAUNCH_ID"

SCAN_SECONDS = 2.0  # 多久比對一次
STABLE_SECONDS = 60.0  # 連續運行這麼久，就當它是穩定的，重啟的等待時間歸零
BACKOFF_SECONDS = (1.0, 2.0, 5.0, 10.0, 30.0, 60.0)  # 連續當掉時，重啟前要等多久（逐次拉長）
RETRY_FAILED_SECONDS = 600.0  # 重啟也沒用的情況：隔這麼久才再試一次（或金鑰檔一更新就試）
STOP_TIMEOUT_SECONDS = 50.0  # 請機器人正常結束時最多等多久（要比容器的停止期限 60 秒短）
ARCHIVE_CHECK_SECONDS = 300.0  # 多久看一次有沒有該打包的對話紀錄

# 和 bot.py 的 EXIT_CONFLICT、EXIT_TOKEN_REJECTED、EXIT_CONFIG 一致（測試會檢查）
NO_RETRY_REASONS = {
    76: "金鑰同時被別的程式使用（這隻機器人還接在別的系統上）",
    77: "金鑰被 Telegram 拒絕",
    78: "設定錯誤",
}

# 金鑰檔的記號：（修改時間, 檔案編號）。兩者任一不同就代表金鑰換過了。
# 只看修改時間不夠：Linux 的檔案時間只精確到幾毫秒，緊接著寫兩次會得到同一個時間。
# 金鑰一律是「先寫暫存檔再改名」（botctl.write_secret），所以每換一次，檔案編號一定不同。
Stamp = tuple[int, int]

STARTING, RUNNING, WAITING, FAILED, STOPPED, DISABLED = "starting", "running", "waiting", "failed", "stopped", "disabled"
STATE_TEXT = {
    STARTING: "啟動中",
    RUNNING: "運行中",
    WAITING: "等待重啟",
    FAILED: "無法運作",
    STOPPED: "尚未啟動",
    DISABLED: "已停用",
}

log = logging.getLogger("supervisor")


@dataclass
class Child:
    name: str
    process: subprocess.Popen | None = None
    token_stamp: Stamp = (0, 0)  # 啟動時金鑰檔的記號；之後不一樣就代表金鑰換過了
    launch: str = ""  # 這一次啟動交給機器人的記號；近況檔裡寫著同一個，才是這一次啟動的程式寫的
    started_at: float = 0.0
    crashes: int = 0  # 連續異常結束的次數
    next_start: float = 0.0  # 最快什麼時候可以再啟動
    state: str = STOPPED
    reason: str = ""
    last_exit: int | None = None
    written: str = ""  # 上次寫進狀態檔的內容，沒變就不重寫


def slot_dir(name: str) -> Path:
    return botctl.bots_dir() / name


def desired() -> dict[str, Stamp]:
    """現在應該開著的機器人：代號 -> 金鑰檔的記號。被停用的不算。"""
    wanted = {}
    for name in botctl.slot_names(include_disabled=False):
        try:
            info = (slot_dir(name) / botctl.TOKEN_FILE).stat()
        except OSError:
            continue  # 剛好在這一瞬間被移走
        wanted[name] = (info.st_mtime_ns, info.st_ino)
    return wanted


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class Supervisor:
    def __init__(
        self,
        launcher: Callable[..., subprocess.Popen] = subprocess.Popen,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        archiver: Callable[[float], object] | None = archive.run_due,
    ) -> None:
        self.launcher = launcher
        self.clock = clock
        self.wall_clock = wall_clock
        self.sleep = sleep
        self.archiver = archiver  # 參數是現在的時間；None＝不打包
        self.next_archive = 0.0
        self.children: dict[str, Child] = {}
        self.stop_requested = threading.Event()

    # ---------- 一次比對 ----------

    def step(self) -> None:
        now = self.clock()
        wanted = desired()
        for name in [n for n in self.children if n not in wanted]:
            child = self.children.pop(name)
            if child.process is not None:
                log.info("%s 已經不在清單裡（被停用或移除），停止它。", name)
                self._stop(child)
            self._write_status(child)
        for name, stamp in wanted.items():
            child = self.children.setdefault(name, Child(name))
            try:
                self._reconcile(child, stamp, now)
            except Exception:  # 一隻出錯不能影響別隻，也不能讓整個容器倒下；記下來，下一輪再試
                log.exception("處理 %s 時出錯", name)

    def _reconcile(self, child: Child, stamp: Stamp, now: float) -> None:
        if child.process is not None and child.process.poll() is not None:
            self._exited(child, child.process.returncode, now)
        changed = stamp != child.token_stamp
        if child.process is not None and changed:
            log.info("%s 的金鑰換過了，重新啟動。", child.name)
            self._stop(child)  # 一定等舊的程式真的結束才開新的：同一把金鑰不能有兩個程式同時收訊息
            child.crashes, child.next_start = 0, now
        if child.process is None and (now >= child.next_start or (changed and child.state == FAILED)):
            self._start(child, stamp, now)
        if child.process is not None:
            # 程式開著不代表上線了：要等它連上 Telegram、把這一次啟動的記號寫進近況檔才算。
            # 不能比程式編號：近況檔在容器換掉之後還留著，而全新容器裡的程式編號每次都從同一個數字開始，
            # 上一次留下的近況檔會剛好對上，機器人還沒連上（甚至連不上）就被當成上線了。
            ready = read_json(slot_dir(child.name) / STATE_FILE).get("launch") == child.launch
            child.state = RUNNING if ready else STARTING
        self._write_status(child)

    def _start(self, child: Child, stamp: Stamp, now: float) -> None:
        child.launch = uuid.uuid4().hex  # 每次啟動都換一個，上一次留下的近況檔就不可能對得上
        env = dict(os.environ, BOTS_DIR=str(botctl.bots_dir()), BOT_DIR=str(slot_dir(child.name)))
        env[LAUNCH_ENV] = child.launch
        child.token_stamp, child.started_at = stamp, now
        try:
            child.process = self.launcher([sys.executable, str(ROOT / "bot.py")], env=env, cwd=str(ROOT))
        except OSError as e:
            log.error("%s 啟動不了：%s", child.name, e)
            self._schedule_restart(child, now, f"啟動不了：{e.strerror or e}")
            return
        child.state, child.reason = STARTING, ""
        log.info("%s 已啟動（程式編號 %s）。", child.name, child.process.pid)

    def _exited(self, child: Child, code: int, now: float) -> None:
        child.process, child.last_exit = None, code
        if code in NO_RETRY_REASONS:
            child.state, child.reason = FAILED, NO_RETRY_REASONS[code]
            child.next_start = now + RETRY_FAILED_SECONDS
            log.error("%s 結束了：%s。等金鑰檔更新，或 %d 分鐘後再試。", child.name, child.reason, RETRY_FAILED_SECONDS // 60)
            return
        if now - child.started_at >= STABLE_SECONDS:
            child.crashes = 0
        # 沒有人叫它停卻自己結束了（就算結束代碼是 0）一律當成異常，稍後重開
        self._schedule_restart(child, now, f"程式結束（代碼 {code}）")

    def _schedule_restart(self, child: Child, now: float, reason: str) -> None:
        delay = BACKOFF_SECONDS[min(child.crashes, len(BACKOFF_SECONDS) - 1)]
        child.crashes += 1
        child.process = None
        child.state, child.reason, child.next_start = WAITING, reason, now + delay
        log.warning("%s %s，%g 秒後重新啟動（連續第 %d 次）。", child.name, reason, delay, child.crashes)

    def _stop(self, child: Child, timeout: float = STOP_TIMEOUT_SECONDS) -> None:
        """請一個程式正常結束（讓機器人把手上的訊息處理完），等不到才強制結束。"""
        process, child.process = child.process, None
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
        deadline = self.clock() + timeout
        while process.poll() is None and self.clock() < deadline:
            self.sleep(0.1)
        if process.poll() is None:
            log.warning("%s 等了 %g 秒還沒結束，強制結束。", child.name, timeout)
            process.kill()
            process.wait()
        child.state, child.reason, child.last_exit = STOPPED, "", process.returncode

    def _write_status(self, child: Child) -> None:
        status = {
            "state": child.state,
            "reason": child.reason,
            "pid": child.process.pid if child.process is not None else None,
            "restarts": child.crashes,
            "last_exit": child.last_exit,
        }
        content = json.dumps(status, ensure_ascii=False, sort_keys=True)
        if content == child.written or not slot_dir(child.name).is_dir():
            return  # 沒變就不重寫；資料夾已經被移走時，也不要為了寫狀態檔又把它建回來
        status["since"] = int(self.wall_clock())
        try:
            botctl.write_secret(slot_dir(child.name) / STATUS_FILE, json.dumps(status, ensure_ascii=False))
            child.written = content
        except OSError as e:
            log.error("寫不了 %s 的狀態檔：%s", child.name, e)

    # ---------- 每日打包對話紀錄 ----------

    def archive_if_due(self) -> None:
        """每隔一段時間看一次有沒有該打包的日子。打包出錯只記錄，不影響機器人。"""
        now = self.clock()
        if self.archiver is None or now < self.next_archive:
            return
        self.next_archive = now + ARCHIVE_CHECK_SECONDS
        try:
            self.archiver(self.wall_clock())
        except Exception:
            log.exception("打包對話紀錄時出錯，%g 秒後再試", ARCHIVE_CHECK_SECONDS)

    # ---------- 啟動與收尾 ----------

    def shutdown(self) -> None:
        """全部一起請它們正常結束，總共最多等 STOP_TIMEOUT_SECONDS。"""
        running = [child for child in self.children.values() if child.process is not None]
        log.info("收到停止訊號，請 %d 個程式正常結束。", len(running))
        for child in running:
            child.process.terminate()
        deadline = self.clock() + STOP_TIMEOUT_SECONDS
        for child in running:
            self._stop(child, timeout=max(0.0, deadline - self.clock()))
            self._write_status(child)

    def run(self) -> None:
        # 這個程式是容器裡的第一個程式：沒有自己接住停止訊號的話，訊號會被忽略，
        # 整個容器要等到期限才被強制結束，機器人手上的訊息就丟了。
        signal.signal(signal.SIGTERM, lambda *_: self.stop_requested.set())
        signal.signal(signal.SIGINT, lambda *_: self.stop_requested.set())
        log.info("行程管理啟動，每 %g 秒比對一次。", SCAN_SECONDS)
        try:
            while not self.stop_requested.is_set():
                try:
                    self.step()
                except Exception:
                    log.exception("這一輪比對出錯")
                self.archive_if_due()
                self.stop_requested.wait(SCAN_SECONDS)
        finally:
            self.shutdown()
            log.info("行程管理結束。")


# ---------- 查看狀態（給部署腳本、管理機器人、查詢指令用） ----------


def health(name: str) -> dict:
    """某一隻機器人現在的狀況：行程管理記的狀態，加上機器人自己回報的帳號與綁定。

    回傳 state（見 STATE_TEXT）、reason、pid、since、last_exit、username、name、binding、request、employee、mirror。
    帳號與綁定是機器人「最後一次回報」的，它重啟中或起不來的時候也照樣顯示（綁定存在資料庫裡，不會因為重啟而改變）；
    這一次啟動連上了沒，只看 state。request 是管理機器人轉交的綁定要求處理得怎樣了（沒有就是 None）；
    employee 是配發到的員工（還沒配發就是 None）；mirror 是監督群組的副本還有幾筆沒送、最近的問題（還沒送過就是 None）。
    """
    status = read_json(slot_dir(name) / STATUS_FILE)
    state = read_json(slot_dir(name) / STATE_FILE)
    result = {
        "state": status.get("state", STOPPED),
        "reason": status.get("reason", ""),
        "pid": status.get("pid"),
        "since": status.get("since"),
        "last_exit": status.get("last_exit"),
        "username": state.get("username"),
        "name": state.get("name"),
        "binding": state.get("binding"),
        "request": state.get("request"),
        "employee": state.get("employee"),
        "mirror": state.get("mirror"),
    }
    if botctl.is_disabled(name):
        result.update(state=DISABLED, reason="")
    return result


def status_report(require: list[str] | None = None, now: float | None = None) -> tuple[str, bool]:
    """回傳（給人看的狀態表, 要求的那些是不是都上線了）。require 省略＝所有沒被停用的。"""
    now = time.time() if now is None else now
    names = botctl.slot_names()
    required = set(botctl.slot_names(include_disabled=False) if require is None else require)
    lines, healthy = [], True
    for name in names:
        info = health(name)
        if name in required and info["state"] != RUNNING:
            healthy = False
        if info["state"] == RUNNING and info["since"]:
            detail = f"已 {int(now - info['since'])} 秒"
        else:
            detail = info["reason"]
        bound = "已綁定話題" if info["binding"] else "尚未綁定話題"
        employee = "已配發給員工" if info["employee"] else "尚未配發給員工"
        pending = (info["mirror"] or {}).get("pending") or 0
        backlog = f"待送副本 {pending} 則" if pending else ""
        parts = (name, STATE_TEXT.get(info["state"], info["state"]), detail, bound, employee, backlog)
        lines.append("　".join(part for part in parts if part))
    for name in sorted(required - set(names)):
        healthy = False
        lines.append(f"{name}　找不到這個代號")
    if not names:
        lines.append("目前沒有任何客服機器人。")
    return "\n".join(lines), healthy


def plan_report(shared_env: Path) -> tuple[str, bool]:
    """不啟動，只確認每一隻的設定讀得懂。用來在換掉舊容器之前，先確定新版看得懂主機上的資料。"""
    import config  # 只有這個檢查需要讀設定；平常的行程管理不需要它

    lines, ok = [], True
    for name in botctl.slot_names(include_disabled=False):
        try:
            cfg = config.load(slot_dir(name), shared_env)
            lines.append(f"{name}　設定正常（鎖定後台群組：{cfg.staff_chat_id or '未設定'}、業主 {len(cfg.owner_ids)} 位）")
        except config.ConfigError as e:
            ok = False
            lines.append(f"{name}　設定有問題：{e}")
    if (botctl.manager_dir() / botctl.TOKEN_FILE).exists():
        try:
            cfg = config.load_manager(botctl.manager_dir(), shared_env)
            lines.append(f"管理機器人　設定正常（業主 {len(cfg.owner_ids)} 位、機器人上限 {cfg.max_bots}）")
        except config.ConfigError as e:
            ok = False
            lines.append(f"管理機器人　設定有問題：{e}")
    if not lines:
        lines.append("沒有任何機器人可以啟動。")
    return "\n".join(lines), ok


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if "--running" in args:
        print("\n".join(name for name in botctl.slot_names() if health(name)["state"] == RUNNING))
        return 0
    if "--status" in args:
        require = args[args.index("--require") + 1 :] if "--require" in args else None
        report, healthy = status_report(require)
        print(report)
        return 0 if healthy else 1
    if "--plan" in args:
        report, ok = plan_report(Path(os.environ.get("SHARED_ENV", "shared.env")))
        print(report)
        return 0 if ok else 1
    archive.setup_logging("supervisor")
    Supervisor().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
