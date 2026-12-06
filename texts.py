"""機器人會說的每一句話，集中在這裡方便修改。

給客戶看的文案要如實說明：訊息會由客服人員閱讀，不要寫「完全匿名」或「絕對安全」。
給員工看的文案（員工和機器人的私訊）不可以提到業主、管理員、群組、話題、副本或任何監督的事：
員工不知道對話另有一份送到業主的監督群組（tests/test_employee.py 會檢查）。
歡迎詞可以在共用設定檔 shared.env 用 WELCOME_TEXT 覆蓋，其餘文字要改就改這個檔案。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

# ---------- 給客戶看的（私訊） ----------

DEFAULT_WELCOME = "您好，這裡是客服。\n請直接在這裡留言，您的訊息會由客服人員閱讀，並透過這個機器人回覆您。"
NOT_READY = "客服系統尚未開通，您的訊息沒有送出。請稍後再試。"
RELAY_FAILED = "這則訊息沒有送達客服，請稍後再傳一次。若持續發生，請改用文字或圖片。"

VERIFY_OK = "✅ 驗證完成，請直接留言。"
VERIFY_OK_SENT = "✅ 驗證完成，您剛才的訊息已送出。"
VERIFY_EXPIRED = "這個驗證已失效，請重新傳一則訊息。"
VERIFY_ALREADY = "您已完成驗證。"


def slow_down(window_seconds: int) -> str:
    return f"您傳得太快了，剛才的訊息沒有送出。請等 {window_seconds} 秒後再傳。"


def verify_prompt(emoji: str) -> str:
    return f"為了防止濫用，請先完成驗證：點選下方的「{emoji}」。"


def verify_retry(emoji: str) -> str:
    return f"不對喔，請再試一次：點選下方的「{emoji}」。"


def verify_locked(minutes: int) -> str:
    return f"嘗試次數過多，請 {minutes} 分鐘後再試。"


def verify_dropped(count: int) -> str:
    return f"驗證前較早的 {count} 則訊息沒有保留，需要的話請重新傳送。"


# ---------- 給員工看的（員工和機器人的私訊） ----------
# 這一段的每一句話都不可以提到業主、管理員、群組、話題、副本或任何監督的事（tests/test_employee.py 會檢查）。

REACTION_SENT = "👌"  # 標在員工的訊息上：已送達客戶
REACTION_EDITED = "✍"  # 標在員工的訊息上：修改已同步給客戶

USER_EDITED = "✏️ 客戶修改了這則訊息，新的內容在下一則。"
HOW_TO_REPLY = "這則沒有送出：要回覆客戶，請對他的訊息（或他的小卡）按「回覆」再輸入。"
OUT_FORBIDDEN = "⚠️ 沒有送達：客戶已封鎖機器人、帳號已停用，或還沒對這個機器人傳過訊息。"
OUT_UNCERTAIN = "⚠️ 不確定有沒有送達（連線逾時）。請先向客戶確認，再決定要不要重傳，以免重複。"
NOT_BLOCKED = "這位客戶不在黑名單內。"
BLOCKLIST_EMPTY = "黑名單是空的。"


def employee_help() -> str:
    return (
        "使用方式：\n"
        "• 回覆客戶：對客戶的訊息（或他的小卡）按「回覆」再輸入內容。送達後我會在你的訊息上標 👌。\n"
        "• 沒按「回覆」的訊息不會送出去。\n"
        "• 修改已經送出的文字或圖說，客戶那邊會跟著改，改好了我會標 ✍。\n"
        "• /block：對客戶的訊息按「回覆」再輸入，封鎖他。\n"
        "• /unblock：對他的訊息按「回覆」再輸入，或輸入 /unblock 客戶ID，解除封鎖。\n"
        "• /blocklist：列出黑名單。\n"
        "• 以 / 開頭的訊息一律不會送給客戶。"
    )


def employee_welcome() -> str:
    """配對成功時，員工第一次看到的話。"""
    return "✅ 設定完成：客戶傳給這個機器人的訊息，會轉到這裡給你。\n\n" + employee_help()


def unknown_command() -> str:
    return "看不懂這個指令，沒有送給客戶。\n\n" + employee_help()


def forwarded_by(who: str) -> str:
    """客戶把別人的訊息轉傳過來時，Telegram 顯示的來源是原作者，所以先貼一行說明是誰傳的。"""
    return f"↪️ 下一則是 {who} 轉傳過來的內容，上面顯示的來源不是他本人。"


def describe_user(name: str | None, username: str | None, user_id: int) -> str:
    """把一位客戶寫成一行，例如「小明（@ming，ID 100）」。"""
    account = f"@{username}，" if username else ""
    return f"{name or '（沒有名稱）'}（{account}ID {user_id}）"


def user_card(name: str | None, username: str | None, user_id: int) -> str:
    """客戶第一次出現時，貼在員工私訊裡的身分說明。"""
    account = f"@{username}" if username else "（未設定）"
    return f"🆕 新客戶\n名稱：{name or '（沒有名稱）'}\n帳號：{account}\nID：{user_id}"


def out_failed(reason: str) -> str:
    return f"⚠️ 沒有送達。Telegram 回應：{reason}"


def edit_not_synced(reason: str) -> str:
    return f"⚠️ 這次修改沒有同步給客戶。Telegram 回應：{reason}"


def need_reply(command: str) -> str:
    return f"請對那位客戶的訊息按「回覆」，再輸入 {command}。"


def blocked(who: str, user_id: int) -> str:
    return (
        f"🚫 已封鎖 {who}。他的訊息不會再轉進來。\n"
        f"解除：對他的任一則訊息回覆 /unblock，或輸入 /unblock {user_id}。"
    )


def unblocked(who: str) -> str:
    return f"已解除封鎖 {who}。"


def blocklist(rows: Sequence, tz: ZoneInfo, limit: int) -> str:
    """rows 是資料庫的黑名單資料列（新的在前）。"""
    lines = [f"黑名單（共 {len(rows)} 位）："]
    for row in rows[:limit]:
        when = datetime.fromtimestamp(row["blocked_at"], tz).strftime("%Y-%m-%d %H:%M")
        lines.append(f"• {describe_user(row['name'], row['username'], row['user_id'])}，{when} 封鎖")
    if len(rows) > limit:
        lines.append(f"（只列出最近 {limit} 位，完整名單請用查詢工具）")
    return "\n".join(lines)


# ---------- 給業主與管理員看的（監督群組裡綁定的話題） ----------

ALREADY_BOUND_HERE = "我已經綁定在這個話題了。"
UNBIND_OWNER_ONLY = "只有業主可以解除綁定。"

# 管理機器人轉交的綁定要求沒有成功時，回報給管理機器人的原因（業主會看到）
REQUEST_UNREADABLE = "看不懂綁定要求"
REQUEST_WRONG_GROUP = "那個群組不是鎖定的後台群組"
REQUEST_NOT_MEMBER = "還不在後台群組裡"
REQUEST_TOPIC_CLOSED = "那個話題已關閉"
REQUEST_TOPIC_MISSING = "找不到那個話題（可能已被刪除）"


def moved_away(bot_username: str) -> str:
    """業主在管理機器人把它改綁到別的話題：搬走前貼在原本的話題。"""
    return f"ℹ️ 業主已把 @{bot_username} 改綁到別的話題。之後的對話副本會送到那裡，不會再出現在這裡。"


def unbound_by_manager(bot_username: str) -> str:
    return (
        f"🔓 業主在管理機器人解除了 @{bot_username} 的綁定。"
        "從現在起，對話的副本不會再送到這裡；員工與客戶之間的對話照常進行。"
    )


def bound(bot_username: str) -> str:
    return (
        "✅ 已綁定這個話題。\n"
        f"之後 @{bot_username} 的員工和客戶之間的每一則訊息，都會另外送一份到這裡。\n"
        "這裡只看不回：在這個話題說的話，不會送給員工，也不會送給客戶。"
    )


def bind_elsewhere_refused(bot_username: str) -> str:
    """業主在別的話題下了綁定指令；機器人只能在綁定的話題裡回應，所以提示貼在這裡。"""
    return (
        "ℹ️ 剛才有業主想把我綁到別的話題，我沒有照做：我目前綁定在這裡。\n"
        f"要換話題，請先在這裡輸入 /unbind@{bot_username}，再到新的話題輸入 /bind@{bot_username}。"
    )


def unbound(bot_username: str) -> str:
    return (
        "🔓 已解除綁定。從現在起，對話的副本不會再送到這裡；員工與客戶之間的對話照常進行。\n"
        f"要重新綁定，請到要綁定的話題輸入 /bind@{bot_username}。"
    )


# 監督群組裡、副本旁邊的註記（客戶的訊息用轉發，員工的用複製；這些是機器人自己補充的說明）

MIRROR_USER_EDITED = "✏️ 客戶修改了這則訊息，新的內容在下一則。"
MIRROR_EMPLOYEE_EDITED = "✏️ 員工修改了這則訊息，新的內容在下一則（客戶那邊也已經跟著改）。"
MIRROR_UNDELIVERED = "⚠️ 上面這則沒有轉給員工（員工可能封鎖了機器人，或當時連線有問題）。"
MIRROR_DELETED = "🗑 系統發現客戶已經刪除了這則（內容仍保存在對話紀錄裡）。"


def mirror_blocked(who: str) -> str:
    return f"🚫 員工封鎖了 {who}：他之後的訊息不會再轉給員工，也不會出現在這裡。"


def mirror_unblocked(who: str) -> str:
    return f"員工解除了 {who} 的封鎖。"


# 業主插話（預設關閉；共用設定 OWNER_REPLY_ENABLED）

OWNER_REPLY_OFF = (
    "ℹ️ 插話功能沒有開啟，這一則沒有送給客戶。"
    "要開啟，請在共用設定把 OWNER_REPLY_ENABLED 改成 1 再重新部署。"
)
OWNER_REPLY_HOW = "要插話：對那位客戶的訊息（或他的小卡）按「回覆」，輸入 /say 再接要對他說的話。這一則沒有送出。"
OWNER_REPLY_FORBIDDEN = "⚠️ 沒有送給客戶：客戶已封鎖機器人，或帳號已停用。"


def owner_reply_sent(who: str) -> str:
    return f"✅ 已用機器人的名義送給 {who}。員工看不到這一則。"


def owner_reply_failed(reason: str) -> str:
    return f"⚠️ 沒有送給客戶。Telegram 回應：{reason}"


def mirror_fallback(who: str, kind: str | None, text: str | None, media_note: str | None) -> str:
    """原本那一則沒辦法直接轉過來（多半是送進來之前就被刪了，或排隊期間換了員工）：改貼對話紀錄裡的內容。

    who 是「客戶」或「員工」。
    """
    if kind is None:
        return f"📝 {who}的這一則沒辦法直接轉過來（例如已經被刪除），對話紀錄裡也沒有它的內容。"
    detail = "" if kind == "文字" else f"〔{kind}{'：' + media_note if media_note else ''}〕"
    body = (text or "")[:3000]
    return f"📝 {who}的這一則沒辦法直接轉過來（例如已經被刪除），以下是對話紀錄裡的內容：\n{detail}{body}"


# ---------- 給業主看的（管理機器人的私訊） ----------
# 這裡的任何一句話都不可以帶出金鑰。

BTN_ADD = "➕ 新增機器人"
BTN_BOTS = "📋 機器人清單"
BTN_LOG = "🧾 操作紀錄"
BTN_HELP = "📖 使用說明"
BTN_MENU = "⬅️ 主選單"
BTN_BACK_LIST = "⬅️ 返回清單"
BTN_CANCEL = "取消"
BTN_CONFIRM = "✅ 確認"
BTN_CREATE = "⚡ 一鍵建立新的機器人"
BTN_PASTE = "🔑 貼上已有的金鑰"
BTN_COPY_BIND = "📋 複製綁定指令"
BTN_REPLACE = "🔁 換金鑰（貼上新的）"
BTN_REGEN = "♻️ 重新產生金鑰"
BTN_DISABLE = "⏹ 停用"
BTN_ENABLE = "▶️ 重新啟用"
BTN_SETUP = "🚀 開通步驟"
BTN_TOPICS = "🧵 話題"
BTN_NEW_TOPIC = "➕ 新增話題"
BTN_NEW_TOPIC_CUSTOM = "✏️ 新建話題（自己取名）"
BTN_BOTFATHER = "🧰 打開 @BotFather 小程式"
BTN_JOIN_STAFF = "📥 把我加進監督群組"
BTN_RECHECK = "🔄 再檢查一次"
BTN_BIND = "📌 綁定話題"
BTN_REBIND = "📌 換話題"
BTN_UNBIND = "⛓ 解除綁定"
BTN_ASSIGN = "👤 配發給員工"
BTN_REASSIGN = "🔁 換員工"
BTN_COPY_LINK = "📋 複製配發連結"
BTN_BACK_BOT = "⬅️ 返回這隻機器人"


def setup_button(missing: int) -> str:
    return f"{BTN_SETUP}（還差 {missing} 步）"


def add_to_group_button(username: str) -> str:
    return f"📥 把 @{username} 加進監督群組"


def new_topic_button(name: str) -> str:
    return f"🆕 新建話題「{name}」"

MANAGER_MENU = "這裡是客服機器人的管理後台。\n請選擇要做的事："
ASK_TOKEN = (
    "請把金鑰貼給我。\n\n"
    "金鑰是 @BotFather 給的一長串，樣子像 123456789:AAxxxxxxxx…\n"
    "我收到後會立刻刪除你貼的那則訊息，再請你確認是哪一隻機器人。"
)
NOT_A_TOKEN = "這看起來不是金鑰。金鑰的樣子像 123456789:AAxxxxxxxx…\n請重新貼一次，或按取消。"
TOKEN_NOT_DELETED = "⚠️ 我沒能刪掉你貼的那則訊息，請自己把它刪除。"
TOKEN_IS_MINE = (
    "這是我自己（管理機器人）的金鑰，不能當成客服機器人加入。\n"
    "這把金鑰剛才出現在對話裡了，建議請開發者到 @BotFather 重新產生一把再換上。"
)
PENDING_EXPIRED = "這個確認已經過期，金鑰我已經丟掉了。請重新操作一次。"
CANCELLED = "已取消。"
STARTING = "⏳ 已寫入，正在啟動…"
NO_BOTS = "目前沒有任何客服機器人。"
NO_LOG = "還沒有任何操作紀錄。"
GONE = "找不到這隻機器人，它可能已經被移除了。"
MANAGED_TOKEN_FAILED = "機器人建立了，但我取不到它的金鑰。請稍後到「新增機器人」再試一次，或改用貼上金鑰。"
REGEN_FAILED = "Telegram 沒有讓我重新產生金鑰（這隻機器人可能不是由我代管的）。原本的金鑰沒有變動，機器人已恢復運作。"
MANAGER_HELP = (
    "📖 使用說明\n\n"
    "【開通】\n"
    "第一次使用時按「🚀 開通步驟」：開啟一鍵建立、把我加進監督群組。監督群組只放你和你指定的管理員，員工不要加進來。\n\n"
    "【新增機器人】\n"
    "• 一鍵建立（有開啟時才會出現）：按下按鈕，在跳出的視窗確認名稱與帳號，其餘我來處理。\n"
    "• 貼上金鑰：到 @BotFather 用 /newbot 建立機器人，把它給的金鑰貼給我。我會立刻刪掉那則訊息，確認後讓它上線。\n\n"
    "【配發給員工】\n"
    "到「機器人清單」點那一隻 →「👤 配發給員工」，把我給你的連結私下交給員工。員工點開、按「開始」就配好了："
    "客戶的訊息會轉到員工的私訊，員工在那裡回覆。我會在監督群組替他開一個話題，並通知你。\n"
    "要換人：點那一隻 →「🔁 換員工」，把新的連結交給新員工；他按「開始」的那一刻起才換人。\n\n"
    "【監督群組】\n"
    "每一則對話（客戶傳進來的、員工說出去的）都會另外送一份到那位員工的話題。員工看不到，也不知道。"
    "在話題裡說的話不會送給任何人。業主插話預設關閉；開啟之後，對客戶的副本回覆「/say 要說的話」，"
    "我就用機器人的名義送給那位客戶（員工看不到）。\n\n"
    "【話題】\n"
    "按「🧵 話題」可以看監督群組的話題，或建立新的話題。也可以在「機器人清單」點那一隻，自己指定副本送到哪個話題。\n\n"
    "【機器人被停用時】\n"
    "我發現某一隻無法運作時會通知你。到「機器人清單」點那一隻，換上另一隻機器人的金鑰；"
    "話題、員工與黑名單會沿用，但客戶要重新對新的機器人傳訊息。\n\n"
    "【金鑰的規則】\n"
    "• 金鑰只貼給我，不要貼在群組或其他地方。\n"
    "• 金鑰若可能外流：到 @BotFather 重新產生，再到「機器人清單」換上新的。\n"
    "• 每一個動作都會留下操作紀錄（不含金鑰）。"
)


def add_menu(can_create: bool) -> str:
    lines = ["要怎麼新增機器人？", ""]
    if can_create:
        lines.append("• 一鍵建立：Telegram 會跳出建立機器人的視窗，名稱與帳號可以修改；確認後我自動讓它上線，不用複製金鑰。")
    lines.append("• 貼上金鑰：先到 @BotFather 用 /newbot 建立機器人，再把它給的金鑰貼給我。")
    if not can_create:
        lines += ["", "（「一鍵建立」尚未開啟。按「🚀 開通步驟」看怎麼開，只要做一次，之後就不必再到 @BotFather 建立機器人。）"]
    return "\n".join(lines)


def ask_token_for(display: str, username: str) -> str:
    return (
        f"請貼上要給「{display}」（@{username}）換上的金鑰。\n\n"
        "可以是同一隻機器人重新產生的金鑰，也可以是另一隻機器人的金鑰（原本這隻被停用時，換一隻頂上）。\n"
        "我收到後會立刻刪除你貼的那則訊息。"
    )


def token_rejected(reason: str) -> str:
    return f"這把金鑰沒有通過檢查：{reason}"


def bot_label(display: str, username: str) -> str:
    return f"「{display}」（@{username}）" if display else f"@{username}"


def confirm_import(display: str, username: str) -> str:
    return f"這把金鑰是 {bot_label(display, username)}。\n要把它加入系統嗎？"


def confirm_refresh(display: str, username: str) -> str:
    return f"{bot_label(display, username)} 已經在系統裡。\n要更新它的金鑰嗎？（話題綁定與黑名單不變，機器人會重啟幾秒）"


def confirm_swap(old_display: str, old_username: str, display: str, username: str) -> str:
    return (
        f"要把 {bot_label(old_display, old_username)} 換成 {bot_label(display, username)} 嗎？\n\n"
        "• 話題綁定與黑名單沿用，不必重新綁定。\n"
        f"• 請把 @{username} 加進監督群組。\n"
        f"• 客戶要先對 @{username} 傳訊息，才收得到員工的回覆。\n"
        f"• 原本的 @{old_username} 不再由這個系統使用。"
    )


def used_elsewhere(username: str, host: str) -> str:
    return (
        f"⚠️ @{username} 目前還接在別的系統上（{host}）。\n"
        "加入這裡之後，那個系統就收不到它的訊息了。確定要搬過來再按確認。"
    )


def cannot_join_groups(username: str) -> str:
    return f"⚠️ @{username} 被設定成不能加入群組。請到 @BotFather 開啟 Allow Groups，否則加不進監督群組。"


def in_other_slot(username: str, other_display: str) -> str:
    return f"@{username} 已經在系統裡了（{other_display}），不能再拿來換給別隻。"


def limit_reached(max_bots: int) -> str:
    return f"客服機器人的數量已達上限（{max_bots} 隻）。要再新增，請先停用不用的，或請開發者調高上限。"


def bind_steps(username: str) -> str:
    return (
        "綁定話題（對話的副本送到哪裡）：\n"
        f"1. 把 @{username} 加進監督群組。\n"
        "2. 到要綁定的話題（不是「一般」）輸入：\n"
        f"   /bind@{username}\n"
        "   請用本人帳號輸入，不要用匿名管理員身分。\n"
        "3. 機器人回覆「已綁定」就完成。"
    )


def start_result(state: str | None, reason: str) -> str:
    """寫入之後，行程管理有沒有把它開起來。state 是 None 代表等了一陣子還沒看到結果。"""
    if state == "running":
        return "已上線。"
    if state == "failed":
        return f"但是啟動失敗：{reason}。請確認金鑰沒有貼錯。"
    return "正在啟動中，稍後可以到「機器人清單」確認狀態。"


def imported(display: str, username: str, state: str | None, reason: str) -> str:
    return (
        f"✅ 已加入 {bot_label(display, username)}。{start_result(state, reason)}\n\n"
        f"下一步：按「{BTN_ASSIGN}」產生連結，交給要用它的員工。\n\n{bind_steps(username)}"
    )


def refreshed(display: str, username: str, state: str | None, reason: str) -> str:
    return f"✅ 已更新 {bot_label(display, username)} 的金鑰。{start_result(state, reason)}"


def swapped(display: str, username: str, state: str | None, reason: str) -> str:
    return (
        f"✅ 已換成 {bot_label(display, username)}。{start_result(state, reason)}\n\n"
        f"話題綁定沿用，不必重新綁定；請記得把 @{username} 加進監督群組。"
    )


STATE_ICON = {
    "running": "🟢 運行中",
    "starting": "🟡 啟動中",
    "waiting": "🟡 重新啟動中",
    "failed": "🔴 無法運作",
    "stopped": "⚪ 尚未啟動",
    "disabled": "⏹ 已停用",
}


def state_text(state: str, reason: str) -> str:
    text = STATE_ICON.get(state, state)
    return f"{text}（{reason}）" if reason and state != "running" else text


def binding_text(binding: Mapping | None) -> str:
    if binding is None:
        return "尚未綁定話題"
    return f"話題：{binding['chat_title'] or '?'} › {binding['topic_name'] or binding['thread_id']}"


def employee_text(employee: Mapping | None) -> str:
    if not employee:
        return "員工：尚未配發"
    return "員工：" + describe_owner(employee.get("name"), employee.get("username"))


def mirror_text(mirror: Mapping | None) -> str | None:
    """副本還有沒送完的、或最近送不進去時才說；一切正常就不說。"""
    if not mirror or not (mirror.get("pending") or mirror.get("error")):
        return None
    text = f"副本：還有 {mirror.get('pending') or 0} 則沒送進監督群組"
    return text + (f"（最近的問題：{mirror['error']}）" if mirror.get("error") else "")


def bots_list(rows: Sequence[Mapping], max_bots: int) -> str:
    """rows 的每一項有 display、username、state、reason、binding、employee。"""
    lines = [f"📋 機器人清單（{len(rows)}／{max_bots}）", ""]
    for row in rows:
        lines.append(f"• {bot_label(row['display'], row['username'])}")
        lines.append(f"   {state_text(row['state'], row['reason'])}｜{employee_text(row.get('employee'))}｜{binding_text(row['binding'])}")
    lines += ["", "點下面的按鈕看單一機器人的詳細資料與操作。"]
    return "\n".join(lines)


def bot_detail(row: Mapping, tz: ZoneInfo, self_service: bool = False) -> str:
    """self_service：監督群組已經設定好，綁定、換話題都可以直接在管理機器人操作。"""
    source = {"managed": "一鍵建立", "paste": "貼上金鑰", "botctl": "開發者加入"}.get(row["source"], "開發者加入")
    lines = [
        f"🤖 {bot_label(row['display'], row['username'])}",
        f"狀態：{state_text(row['state'], row['reason'])}",
        employee_text(row.get("employee")),
        binding_text(row["binding"]),
        f"加入方式：{source}",
    ]
    backlog = mirror_text(row.get("mirror"))
    if backlog:
        lines.append(backlog)
    if row["added_at"]:
        lines.append(f"加入時間：{datetime.fromtimestamp(row['added_at'], tz).strftime('%Y-%m-%d %H:%M')}")
    if self_service:
        request = row.get("request") or {}
        if request.get("status") == "waiting":
            lines += ["", f"⏳ 綁定還在等它被加進監督群組：按「{add_to_group_button(row['username'])}」。"]
        elif row["binding"] is None and not row.get("employee"):
            lines += ["", f"按「{BTN_ASSIGN}」交給員工；員工配好時，我會替他在監督群組開話題。"]
        elif row["binding"] is None:
            lines += ["", f"按「{BTN_BIND}」替它選一個話題，對話的副本就會送到那裡。"]
    elif row["binding"] is None:
        lines += ["", bind_steps(row["username"])]
    else:
        lines += ["", f"要換話題：先在綁定的話題輸入 /unbind@{row['username']}，再到新的話題輸入 /bind@{row['username']}。"]
    return "\n".join(lines)


def imported_ready(display: str, username: str, state: str | None, reason: str) -> str:
    """監督群組已經設定好時，新增完成的說法；下面緊接著這隻機器人的詳細資料（下一步是配發給員工）。"""
    return f"✅ 已加入 {bot_label(display, username)}。{start_result(state, reason)}"


def confirm_disable(display: str, username: str) -> str:
    return (
        f"要停用 {bot_label(display, username)} 嗎？\n\n"
        "• 它會在幾秒內下線，客戶傳給它的訊息暫時不會被處理。\n"
        "• 金鑰、話題綁定、黑名單與紀錄都保留，沒有刪除。\n"
        "• 之後在清單裡按「重新啟用」就會恢復，停用期間的訊息（24 小時內）會補收。"
    )


def disabled(display: str, username: str) -> str:
    return f"⏹ 已停用 {bot_label(display, username)}。它的資料都保留著，隨時可以在清單裡重新啟用。"


def enabled(display: str, username: str) -> str:
    return f"▶️ 已重新啟用 {bot_label(display, username)}，幾秒內會上線。"


def confirm_regen(display: str, username: str) -> str:
    return (
        f"要替 {bot_label(display, username)} 重新產生金鑰嗎？\n\n"
        "舊的金鑰會立刻失效，新的由我自動換上，機器人會重啟幾秒。懷疑金鑰外流時使用。"
    )


def action_failed(reason: str) -> str:
    return f"沒有完成：{reason}"


def alert_failed(display: str, username: str, reason: str) -> str:
    return (
        f"⚠️ {bot_label(display, username)} 無法運作：{reason}。\n"
        "它可能被 Telegram 停用或刪除，或金鑰被重新產生了。\n"
        "請到「機器人清單」點它，換上一把可用的金鑰。"
    )


def auto_refreshed(display: str, username: str) -> str:
    return f"ℹ️ {bot_label(display, username)} 的金鑰在 Telegram 端更新了，我已經自動換上新的。"


def audit_lines(rows: Sequence, actions: Mapping[str, str], tz: ZoneInfo) -> str:
    """rows 是操作紀錄的資料列（新的在前）。"""
    lines = ["🧾 最近的操作紀錄", ""]
    for row in rows:
        when = datetime.fromtimestamp(row["at"], tz).strftime("%m-%d %H:%M")
        who = f"業主 {row['actor_id']}" if row["actor_id"] else "系統"
        lines.append(f"{when}　{who}　{actions.get(row['action'], row['action'])}　{row['detail'] or ''}".rstrip())
    return "\n".join(lines)


# ---------- 開通步驟（管理機器人的私訊） ----------

CLAIMED = (
    "✅ 你已經成為這套客服系統的業主。\n"
    "先照下面的步驟完成開通；之後新增客服機器人、建立話題、綁定，都在這裡跟我說就好。"
)
SETUP_DONE = "🎉 開通完成！接下來按「➕ 新增機器人」建立第一隻客服機器人，再「👤 配發給員工」。"
SETUP_HINT_BOTFATHER = (
    "   做法（只要做一次）：\n"
    "   ① 按下方「🧰 打開 @BotFather 小程式」。\n"
    "   ② 在小程式裡選我（@{username}），進入我的設定。\n"
    "   ③ 找到「Bot Management Mode」，把它打開。\n"
    "   ④ 回到這裡按「🔄 再檢查一次」。\n"
    "   ※ 要用當初在 @BotFather 建立我的那個帳號操作，其他帳號看不到這個設定。"
)
SETUP_HINT_JOIN = "   按下方「📥 把我加進監督群組」，選監督群組，再按確認。"
STAFF_PROBLEMS = {
    "no_topics": "   監督群組「{title}」還沒開啟「話題」：到群組設定裡打開「話題」，再按「🔄 再檢查一次」。",
    "not_admin": "   我在「{title}」還不是管理員：請再按一次「📥 把我加進監督群組」，選同一個群組並確認。",
    "no_manage_topics": (
        "   我在「{title}」沒有「管理話題」權限：請再按一次「📥 把我加進監督群組」選同一個群組"
        "（Telegram 會把權限補上），或到群組的管理員設定替我打開「管理話題」。"
    ),
    "not_member": "   我不在「{title}」裡：請再按一次「📥 把我加進監督群組」。",
    "unknown": "   暫時查不到「{title}」的狀態，請稍後按「🔄 再檢查一次」。",
}
TOPIC_STEP_PROBLEMS = frozenset({"no_topics"})  # 屬於第 2 步（群組本身）的問題；其餘屬於第 3 步（我的身分與權限）


def _mark(done: bool) -> str:
    return "✅" if done else "⬜"


def setup_missing(can_create: bool, staff: Mapping | None) -> int:
    """開通步驟還差幾步（0＝都完成了）。"""
    problems = set(staff["problems"]) if staff else set()
    group_ok = staff is not None and not problems & (TOPIC_STEP_PROBLEMS | {"not_member", "unknown"})
    return (not can_create) + (not group_ok) + (not (staff is not None and staff["ready"]))


def setup_steps(can_create: bool, manager_username: str, staff: Mapping | None) -> str:
    """開通的三個步驟與目前的進度。staff 是監督群組的設定進度（還沒加進任何群組＝None）。"""
    problems = list(staff["problems"]) if staff else []
    title = (staff.get("title") or "監督群組") if staff else ""
    ready = staff is not None and staff["ready"]
    group_ok = staff is not None and not set(problems) & (TOPIC_STEP_PROBLEMS | {"not_member", "unknown"})
    lines = ["🚀 開通步驟", ""]
    if staff is not None:
        lines += [f"監督群組：「{title}」", ""]
    lines.append(f"{_mark(can_create)} 1. 開啟「一鍵建立」（代管模式）")
    if not can_create:
        lines.append(SETUP_HINT_BOTFATHER.format(username=manager_username))
    lines.append(f"{_mark(group_ok)} 2. 建立監督群組，在群組設定裡開啟「話題」（只放你和你指定的管理員，員工不要加進來）")
    for problem in problems:
        if problem in TOPIC_STEP_PROBLEMS:
            lines.append(STAFF_PROBLEMS[problem].format(title=title))
    lines.append(f"{_mark(ready)} 3. 把我加進監督群組，並給我「管理話題」權限")
    if staff is None:
        lines.append(SETUP_HINT_JOIN)
    for problem in problems:
        if problem not in TOPIC_STEP_PROBLEMS:
            lines.append(STAFF_PROBLEMS.get(problem, STAFF_PROBLEMS["unknown"]).format(title=title))
    if can_create and ready:
        lines += ["", SETUP_DONE]
    return "\n".join(lines)


def describe_owner(name: str | None, username: str | None) -> str:
    return f"{name or '（沒有名稱）'}" + (f"（@{username}）" if username else "")


def new_owner_joined(who: str) -> str:
    return f"ℹ️ {who} 用認領連結成為業主了。"


def staff_already(title: str) -> str:
    return f"我已經有監督群組「{title}」了，不能再加入其他群組；剛才那個群組我已經退出。"


def staff_ready_notice(title: str) -> str:
    return f"✅ 監督群組「{title}」設定好了。\n接下來可以按「➕ 新增機器人」，或到「🧵 話題」建立話題。"


def staff_problem_notice(title: str) -> str:
    return f"⚠️ 監督群組「{title}」的設定有變動，建立話題與綁定暫時不能用。請按「🚀 開通步驟」看還缺什麼。"


def staff_lost(title: str) -> str:
    return (
        f"⚠️ 我已經不在監督群組「{title}」裡了（可能被移出）。\n"
        "客服機器人照常運作；建立話題、在這裡綁定，要等我回去。請按「🚀 開通步驟」重新把我加進去。"
    )


# ---------- 話題（管理機器人的私訊） ----------

TOPICS_NEED_SETUP = "要先完成開通步驟（把我加進監督群組、開啟話題），才能在這裡建立話題與綁定。"
ASK_TOPIC_NAME = "請輸入新話題的名稱（最多 128 個字），或按取消。"
TOPIC_NAME_BAD = "話題名稱要 1 到 128 個字，請重新輸入，或按取消。"
TOPICS_EMPTY = "還沒有話題。按「➕ 新增話題」建立一個。"
TOPICS_NOTE = "只列出我建立的、或我加入之後才建立的話題。"
BINDING = "⏳ 正在綁定…"
UNBINDING = "⏳ 正在解除綁定…"


def topics_list(title: str, topics: Sequence[Mapping], bound: Mapping[int, Sequence[str]]) -> str:
    """bound：話題編號 -> 綁在那裡的機器人（顯示用的名稱）。"""
    lines = [f"🧵 話題（監督群組「{title}」）", ""]
    if not topics:
        lines.append(TOPICS_EMPTY)
    for topic in topics:
        who = "、".join(bound.get(topic["thread_id"], [])) or "沒有機器人"
        closed = "（已關閉）" if topic["closed"] else ""
        lines.append(f"• {topic['name']}{closed}　— {who}")
    lines += ["", TOPICS_NOTE]
    return "\n".join(lines)


def topic_created(name: str) -> str:
    return f"✅ 已在監督群組建立話題「{name}」。"


def topic_failed(reason: str) -> str:
    return f"沒有建立話題：{reason}"


def bind_pick(label: str, has_topics: bool) -> str:
    text = f"要把 {label} 綁到哪個話題？\n綁定之後，這隻機器人的員工和客戶之間的每一則訊息，都會另外送一份到那個話題。"
    if not has_topics:
        text += "\n\n目前還沒有話題，可以直接新建一個。"
    return text


def bind_done(label: str, topic: str) -> str:
    return f"✅ {label} 已綁定到話題「{topic}」。\n之後的對話副本會送到那裡（只看不回）。"


def bind_waiting(label: str, username: str) -> str:
    return (
        f"還差一步：{label} 還不在監督群組裡。\n"
        f"請按下面的「{add_to_group_button(username)}」，選監督群組並確認。加進去之後它會自動綁定，我會再通知你。"
    )


def bind_later(label: str) -> str:
    return f"已經把綁定交給 {label}，它一上線就會套用；綁好時我會通知你。"


def bind_failed(label: str, reason: str) -> str:
    return f"{label} 沒有綁定成功：{reason}。"


def confirm_unbind(label: str, topic: str) -> str:
    return (
        f"要解除 {label} 和話題「{topic}」的綁定嗎？\n\n"
        "解除之後，對話的副本沒有地方送（會先排著，重新綁定後再送過去）；員工和客戶之間照常。"
    )


def unbind_done(label: str) -> str:
    return f"🔓 已解除 {label} 的綁定。要重新綁定，按「{BTN_BIND}」。"


def unbind_later(label: str) -> str:
    return f"已經把「解除綁定」交給 {label}，它一上線就會套用。"


# ---------- 配發給員工（管理機器人的私訊） ----------


def describe_employee(employee: Mapping) -> str:
    return describe_owner(employee.get("name"), employee.get("username")) + f"（ID {employee.get('user_id')}）"


def assign_link(label: str, link: str, current: str | None) -> str:
    """配發（current 是 None）或換員工（current 是目前的員工）的連結與說明。"""
    head = f"👤 把 {label} 配發給員工" if current is None else f"🔁 替 {label} 換員工（目前是 {current}）"
    lines = [
        head,
        "",
        "把下面這條連結私下交給員工（例如你們之間的私訊）：",
        link,
        "",
        "• 員工點開、按「開始」，就成為這隻機器人的員工：客戶的訊息會轉到他的私訊，他在那裡回覆。",
        "• 連結只能用一次；再產生一條新的，這一條就作廢。不要貼在群組裡。",
        "• 員工看不到監督群組，機器人也不會跟他提起。",
    ]
    if current is None:
        lines.append("• 員工配好時我會通知你；還沒綁定話題的話，我會在監督群組替他開一個話題。")
    else:
        lines += [
            "• 新員工按「開始」的那一刻起才換人；之後舊員工傳給機器人的訊息不會轉給任何人。",
            "• 監督群組會替新員工開一個新話題，舊的話題留著。",
            "• 要立刻停掉舊員工：先把這隻機器人「⏹ 停用」，新員工按過「開始」後再「▶️ 重新啟用」，配對就會完成。",
        ]
    return "\n".join(lines)


def employee_topic_name(name: str | None, bot_username: str) -> str:
    """替新員工在監督群組開的話題名稱，例如「員工小李（@kf_A_bot）」。"""
    return f"{name or '員工'}（@{bot_username}）"[:128]


def employee_assigned(label: str, who: str, replaced: bool, where: str) -> str:
    head = f"🔁 {label} 換成新員工 {who}。舊員工之後傳的訊息不會轉給任何人。" if replaced else f"✅ {label} 已配發給 {who}。"
    return f"{head}\n{where}"


def employee_topic_opened(topic: str) -> str:
    return f"我在監督群組替他開了話題「{topic}」，之後的對話副本會送到那裡。"


EMPLOYEE_TOPIC_SAME = "對話的副本照舊送到原本綁定的話題。"
EMPLOYEE_TOPIC_NOT_READY = "監督群組還沒設定好：副本會先排著，等監督群組設定好、綁定話題之後再送過去。"
EMPLOYEE_TOPIC_FAILED = "我沒能在監督群組替他開話題（Telegram 拒絕了）；副本會先排著，請到「機器人清單」點它，自己選一個話題。"


def staff_joined(who: str, title: str) -> str:
    return (
        f"👀 有人加入了監督群組「{title}」：{who}。\n"
        "如果他不是你指定的管理員，請把他移出去：在群組裡的人看得到所有對話的副本。"
    )


def staff_joined_employee(who: str, title: str, label: str) -> str:
    return (
        f"⚠️ {label} 的員工 {who} 加入了監督群組「{title}」！\n"
        "他現在看得到所有對話的副本，也就知道有人在看。請立刻把他移出去。"
    )


def staff_joined_bot(who: str, title: str) -> str:
    return f"👀 有一個不屬於這套系統的機器人加入了監督群組「{title}」：{who}。不認得的話請把它移出去。"

