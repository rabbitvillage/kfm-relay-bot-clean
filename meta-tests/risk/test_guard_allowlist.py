"""風險規則檢查：出口閘門的白名單不可以被悄悄放寬。

guard.py 列出機器人可以對 Telegram 做的所有動作。這裡保存一份快照：有人修改白名單時這個檢查會失敗，
必須同時更新這裡的快照，等於逼自己再確認一次「真的要讓機器人多一種能力嗎」。

執行方式：.venv/bin/python -m unittest discover -s meta-tests
"""
import re
import unittest
from pathlib import Path

import guard

ROOT = Path(__file__).resolve().parents[2]

SNAPSHOT = {
    # 客服機器人。監督版 2026-10-20 拿掉 getChatMember：綁定不再查自己是不是管理員（監督群組只收副本，不必讀群組裡的訊息）
    "NO_CHAT": {"getMe", "getUpdates", "deleteWebhook", "setMyCommands", "answerCallbackQuery"},
    "PRIVATE_ONLY": {"editMessageText", "editMessageCaption"},
    "DIRECTED": {"sendMessage", "forwardMessage", "copyMessage", "setMessageReaction", "leaveChat"},
    # 管理機器人（只跟業主私訊）
    "MANAGER_NO_CHAT": {
        "getMe",
        "getUpdates",
        "deleteWebhook",
        "setMyCommands",
        "answerCallbackQuery",
        "getManagedBotToken",
        "replaceManagedBotToken",
        "getManagedBotAccessSettings",
        "setManagedBotAccessSettings",
    },
    "MANAGER_OWNER_CHAT": {"sendMessage", "editMessageText", "deleteMessage"},
    # 管理機器人對後台群組：只查不說。建立話題是 2026-10-19 使用者要求「業主透過管理機器人新增話題」才開的，
    # 而且只能在業主加它進去、已經設定好的那一個後台群組（規則在 guard.check_manager_outbound）
    "MANAGER_STAFF_CHAT": {"getChat", "getChatMember", "createForumTopic"},
}
# 就算將來要擴充，這些能力也不該出現在這個系統的任何機器人身上
NEVER = {
    "banChatMember",
    "restrictChatMember",
    "promoteChatMember",
    "deleteMessages",
    "forwardMessages",
    "copyMessages",
    "pinChatMessage",
    "exportChatInviteLink",
    "createChatInviteLink",
    "setChatTitle",
    "setChatPhoto",
    "deleteForumTopic",
    "editForumTopic",
    "closeForumTopic",
    "getFile",
    "logOut",
    "close",
}


def camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.capitalize() for part in rest)


class GuardAllowlistTest(unittest.TestCase):
    def test_allowlist_matches_the_reviewed_snapshot(self):
        for name, expected in SNAPSHOT.items():
            with self.subTest(name):
                self.assertEqual(set(getattr(guard, name)), expected, f"guard.{name} 變了：確認是有意的，再更新這裡的快照")
        relay = SNAPSHOT["NO_CHAT"] | SNAPSHOT["PRIVATE_ONLY"] | SNAPSHOT["DIRECTED"]
        self.assertEqual(set(guard.ALLOWED_ENDPOINTS), relay)
        manager = SNAPSHOT["MANAGER_NO_CHAT"] | SNAPSHOT["MANAGER_OWNER_CHAT"] | SNAPSHOT["MANAGER_STAFF_CHAT"] | {"leaveChat"}
        self.assertEqual(set(guard.MANAGER_ALLOWED_ENDPOINTS), manager)

    def test_dangerous_actions_are_never_allowed(self):
        self.assertEqual((set(guard.ALLOWED_ENDPOINTS) | set(guard.MANAGER_ALLOWED_ENDPOINTS)) & NEVER, set())

    def test_only_the_manager_may_delete_messages_and_touch_other_bots_tokens(self):
        # 客服機器人面對所有用戶；刪訊息、建立話題與代管功能只給「只跟業主說話」的管理機器人
        manager_only = {"deleteMessage", "createForumTopic"} | {name for name in guard.MANAGER_ALLOWED_ENDPOINTS if "ManagedBot" in name}
        self.assertEqual(set(guard.ALLOWED_ENDPOINTS) & manager_only, set())
        self.assertEqual(manager_only - set(guard.MANAGER_ALLOWED_ENDPOINTS), set())

    def test_every_action_the_bots_use_is_on_their_allowlist(self):
        # 程式裡每一個對 Telegram 的呼叫，都必須是那隻機器人白名單裡的動作；否則那段程式永遠會被擋下
        for filename, allowed, minimum in (
            ("bot.py", guard.ALLOWED_ENDPOINTS, 8),
            ("manager.py", guard.MANAGER_ALLOWED_ENDPOINTS, 6),
        ):
            with self.subTest(filename):
                source = (ROOT / filename).read_text(encoding="utf-8")
                used = {camel(name) for name in re.findall(r"\bbot\.([a-z][a-z_]+)\(", source)}
                used |= {"answerCallbackQuery"} if re.search(r"\bquery\.answer\(", source) else set()
                used |= {"editMessageText"} if re.search(r"\bquery\.edit_message_text\(", source) else set()
                self.assertGreaterEqual(len(used), minimum, "沒有掃到呼叫，檢查本身可能壞了")
                self.assertEqual(used - set(allowed), set())


if __name__ == "__main__":
    unittest.main()
