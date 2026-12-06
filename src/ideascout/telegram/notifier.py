import json
from time import sleep

import httpx

from .format import MAX_MESSAGE_LENGTH

RETRY_DELAYS = (2, 4, 8)


class TelegramError(Exception):
    pass


class TelegramConflict(TelegramError):
    pass


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str, *, proxy: str = ""):
        if not token.strip():
            raise TelegramError("请配置 TELEGRAM_BOT_TOKEN")
        self.chat_id = chat_id
        self._client = httpx.Client(
            base_url=f"https://api.telegram.org/bot{token}/",
            timeout=15,
            proxy=proxy or None,
            trust_env=False,
        )

    def close(self) -> None:
        self._client.close()

    def _request(
        self, endpoint: str, *, method: str = "POST", timeout: float = 15, **kwargs
    ):
        for delay in (*RETRY_DELAYS, None):
            wait = delay
            try:
                response = self._client.request(
                    method, endpoint, timeout=timeout, **kwargs
                )
            except httpx.TransportError as exc:
                problem = f"Telegram 网络请求失败：{type(exc).__name__}"
            else:
                try:
                    body = response.json()
                except ValueError:
                    body = None
                if not isinstance(body, dict):
                    body = {}
                status = response.status_code
                if 200 <= status < 300 and body.get("ok") is True and "result" in body:
                    return body["result"]
                code = body.get("error_code", status)
                code = code if isinstance(code, int) else status
                if code == 409:
                    raise TelegramConflict(
                        "Telegram 409：请先 deleteWebhook 并确认只有一个轮询进程"
                    )
                if code >= 400:
                    problem = f"Telegram 返回 HTTP {code}"
                    if code not in (408, 429) and code < 500:
                        raise TelegramError(problem)
                    parameters = body.get("parameters")
                    if code == 429 and isinstance(parameters, dict):
                        retry_after = parameters.get("retry_after")
                        if (
                            delay is not None
                            and isinstance(retry_after, int)
                            and retry_after > 0
                        ):
                            wait = max(delay, retry_after)
                else:
                    problem = "Telegram 返回无效响应"
            if wait is None:
                raise TelegramError(problem)
            sleep(wait)
        raise AssertionError("重试循环已结束")

    def health(self) -> dict:
        bot = self._request("getMe", method="GET")
        chat = self._request("getChat", method="GET", params={"chat_id": self.chat_id})
        if not isinstance(bot, dict) or not isinstance(chat, dict):
            raise TelegramError("Telegram 返回无效的 bot 或聊天信息")
        return {"ok": True}

    @staticmethod
    def _validate_text(text: str) -> None:
        if not 1 <= len(text) <= MAX_MESSAGE_LENGTH:
            raise TelegramError("Telegram 消息长度须在 1 到 4096 字符之间")

    def send_html(self, text: str, keyboard: dict | None = None) -> int:
        self._validate_text(text)
        body = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML"}
        if keyboard is not None:
            body["reply_markup"] = keyboard
        try:
            result = self._request("sendMessage", json=body)
            if isinstance(result, dict) and type(result.get("message_id")) is int:
                return result["message_id"]
            raise TelegramError("Telegram 未返回 message_id")
        finally:
            sleep(0.3)

    def edit_markup(self, message_id: int, keyboard: dict | None) -> None:
        self._request(
            "editMessageReplyMarkup",
            json={
                "chat_id": self.chat_id,
                "message_id": message_id,
                "reply_markup": keyboard
                if keyboard is not None
                else {"inline_keyboard": []},
            },
        )

    def edit_text(self, message_id: int, text: str) -> None:
        self._validate_text(text)
        self._request(
            "editMessageText",
            json={
                "chat_id": self.chat_id,
                "message_id": message_id,
                "text": text,
                "parse_mode": "HTML",
            },
        )

    def answer_callback(self, callback_id: str, text: str) -> None:
        self._request(
            "answerCallbackQuery", json={"callback_query_id": callback_id, "text": text}
        )

    def get_updates(self, offset: int) -> list[dict]:
        result = self._request(
            "getUpdates",
            method="GET",
            timeout=40,
            params={
                "timeout": 30,
                "offset": offset,
                "allowed_updates": json.dumps(["callback_query"]),
            },
        )
        if isinstance(result, list):
            return result
        raise TelegramError("Telegram 未返回更新列表")
