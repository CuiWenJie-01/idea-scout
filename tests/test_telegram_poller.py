import json
from contextlib import closing

import httpx
import pytest

from ideascout import store
from ideascout.telegram import notifier
from ideascout.telegram.notifier import TelegramConflict, TelegramNotifier
from ideascout.telegram.poller import FeedbackPoller


def replace_transport(notify, handler):
    notify.close()
    notify._client = httpx.Client(
        base_url="https://test.local/botfixture/",
        transport=httpx.MockTransport(handler),
    )


def test_send_edit_answer_and_retry(monkeypatch):
    events = []
    delays = []
    monkeypatch.setattr(notifier, "sleep", delays.append)

    def handle(request):
        endpoint = request.url.path.split("/")[-1]
        events.append((endpoint, json.loads(request.content)))
        if len(events) == 1:
            return httpx.Response(502)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 12}})

    client = TelegramNotifier("fixture", "118")
    replace_transport(client, handle)
    assert client.send_html("<b>测试</b>", {"inline_keyboard": []}) == 12
    client.edit_text(12, "<b>已完成</b>")
    client.edit_markup(12, None)
    client.answer_callback("cb", "收到")
    assert [event[0] for event in events] == [
        "sendMessage",
        "sendMessage",
        "editMessageText",
        "editMessageReplyMarkup",
        "answerCallbackQuery",
    ]
    assert events[1][1]["parse_mode"] == "HTML"
    assert events[3][1]["reply_markup"] == {"inline_keyboard": []}
    assert delays == [2, 0.3]


def test_poll_feedback_and_offset_survive_reopen(tmp_path):
    events = []
    offsets = []

    def update(update_id, data, chat_id=118):
        return {
            "update_id": update_id,
            "callback_query": {
                "id": f"cb{update_id}",
                "data": data,
                "message": {
                    "message_id": 12,
                    "chat": {"id": chat_id},
                },
            },
        }

    def handle(request):
        endpoint = request.url.path.split("/")[-1]
        if endpoint == "getUpdates":
            assert request.method == "GET"
            assert request.url.params["timeout"] == "30"
            assert request.extensions["timeout"]["read"] == 40
            assert json.loads(request.url.params["allowed_updates"]) == [
                "callback_query"
            ]
            offsets.append(request.url.params["offset"])
            result = [
                update(8, "fb:1:like"),
                update(9, "unknown"),
                update(10, "fb:1:later", 990),
            ]
        else:
            events.append((endpoint, json.loads(request.content)))
            result = True
        return httpx.Response(200, json={"ok": True, "result": result})

    path = str(tmp_path / "feedback.db")
    for _ in range(2):
        with (
            closing(store.init_db(path)) as conn,
            closing(FeedbackPoller("fixture", conn, "118")) as poller,
        ):
            replace_transport(poller.notifier, handle)
            poller.poll_once()
            assert store.get_kv(conn, "telegram_offset") == "11"
            assert store.feedback_summary(conn) == {"like": 1, "skip": 0, "later": 0}
    assert offsets == ["0", "11"]
    assert events == [
        ("answerCallbackQuery", {"callback_query_id": "cb8", "text": "已记录 👍"}),
        (
            "editMessageReplyMarkup",
            {
                "chat_id": "118",
                "message_id": 12,
                "reply_markup": {"inline_keyboard": []},
            },
        ),
        ("answerCallbackQuery", {"callback_query_id": "cb9", "text": "已忽略"}),
        ("answerCallbackQuery", {"callback_query_id": "cb10", "text": "已忽略"}),
    ]


def test_conflict_exits_poller():
    def handle(_):
        return httpx.Response(409, json={"ok": False, "error_code": 409})

    with (
        closing(store.init_db(":memory:")) as conn,
        closing(FeedbackPoller("fixture", conn)) as poller,
    ):
        replace_transport(poller.notifier, handle)
        with pytest.raises(TelegramConflict, match="deleteWebhook"):
            poller.run_forever()
