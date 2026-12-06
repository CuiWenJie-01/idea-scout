import logging
import sqlite3
from time import sleep

from .. import store
from .format import parse_callback
from .notifier import TelegramConflict, TelegramError, TelegramNotifier

LOG = logging.getLogger(__name__)
OFFSET_KEY = "telegram_offset"


class FeedbackPoller:
    def __init__(
        self,
        token: str,
        conn: sqlite3.Connection,
        chat_id: str | None = None,
        *,
        proxy: str = "",
    ):
        self.conn = conn
        self.chat_id = chat_id
        self.notifier = TelegramNotifier(token, chat_id or "", proxy=proxy)

    def close(self) -> None:
        self.notifier.close()

    def _handle_update(self, update: dict) -> None:
        if not isinstance(update, dict) or type(update.get("update_id")) is not int:
            return
        update_id = update["update_id"]
        callback = update.get("callback_query")
        callback = callback if isinstance(callback, dict) else {}
        callback_id = callback.get("id")
        message = callback.get("message")
        message = message if isinstance(message, dict) else {}
        message_id = message.get("message_id")
        chat = message.get("chat")
        chat = chat if isinstance(chat, dict) else {}
        chat_id = str(chat.get("id", ""))
        parsed = (
            parse_callback(callback.get("data", ""))
            if isinstance(callback_id, str)
            else None
        )
        if self.chat_id and self.chat_id not in (chat_id, f"@{chat.get('username')}"):
            parsed = None

        self.conn.execute("BEGIN IMMEDIATE")
        with self.conn:
            if update_id < int(store.get_kv(self.conn, OFFSET_KEY, "0")):
                return
            if parsed:
                cluster_id, action = parsed
                row = self.conn.execute(
                    "SELECT need_id FROM clusters WHERE id=?", (cluster_id,)
                ).fetchone()
                store.add_feedback(
                    self.conn,
                    cluster_id,
                    action,
                    message_id,
                    need_id=row["need_id"] if row else None,
                )
            store.set_kv(self.conn, OFFSET_KEY, str(update_id + 1))

        if isinstance(callback_id, str):
            try:
                self.notifier.answer_callback(
                    callback_id, "已记录 👍" if parsed else "已忽略"
                )
            except TelegramError as exc:
                LOG.warning("Telegram 按钮应答失败：%s", exc)
        if parsed and type(message_id) is int and chat_id:
            try:
                self.notifier.chat_id = chat_id
                self.notifier.edit_markup(message_id, None)
            except TelegramError as exc:
                LOG.warning("Telegram 按钮移除失败：%s", exc)

    def poll_once(self) -> None:
        offset = int(store.get_kv(self.conn, OFFSET_KEY, "0"))
        for update in self.notifier.get_updates(offset):
            self._handle_update(update)

    def run_forever(self) -> None:
        delay = 2
        while True:
            try:
                self.poll_once()
                delay = 2
            except TelegramConflict:
                raise
            except TelegramError as exc:
                LOG.warning("Telegram 轮询失败：%s", exc)
                sleep(delay)
                delay = min(delay * 2, 60)
