import pytest

from ideascout.telegram.format import (
    build_keyboard,
    parse_callback,
    render_card,
    render_summary,
)


def test_telegram_html_escapes_text_and_links():
    card = {
        "title": "对账 <A> & B",
        "total_score": 82,
        "category": ["pain_point"],
        "one_liner": "<b>不应渲染</b>",
        "target_user": "散户 > 团队",
        "solo_feasibility": 4,
        "whitespace": 3,
        "monetization": 3,
        "signal_count": 5,
        "platforms": ["dy", "xhs"],
        "platform_counts": {"dy": 2, "xhs": 3},
        "monetization_hypothesis": "订阅 & 买断",
        "evidence_urls": ['https://test.local/?a="b"&c=1', "javascript:alert(1)"],
    }
    summary = render_summary({"date": "2026-12-06", "signals": 42}, [card])
    assert "对账 &lt;A&gt; &amp; B" in summary
    assert "dy 1 · xhs 1" in summary
    html = render_card(card, 1)
    assert "dy 2 · xhs 3" in html
    assert "&lt;b&gt;不应渲染&lt;/b&gt;" in html
    assert 'href="https://test.local/?a=&quot;b&quot;&amp;c=1"' in html
    assert "javascript:" not in html
    assert len(render_card({**card, "one_liner": "<" * 5000}, 1)) <= 4096


def test_keyboard_round_trip():
    (buttons,) = build_keyboard(12)["inline_keyboard"]
    assert [button["callback_data"] for button in buttons] == [
        "fb:12:like",
        "fb:12:skip",
        "fb:12:later",
    ]
    assert [parse_callback(button["callback_data"]) for button in buttons] == [
        (12, "like"),
        (12, "skip"),
        (12, "later"),
    ]
    assert all(len(button["callback_data"].encode()) <= 64 for button in buttons)


@pytest.mark.parametrize(
    "data",
    [
        "fb:0:like",
        "other:12:like",
        "fb:12:delete",
        "fb:１２:later",
        "fb:-1:skip",
        "fb:9999999999999999999:skip",
        "fb:1:skip\n",
    ],
)
def test_invalid_callbacks(data):
    assert parse_callback(data) is None
