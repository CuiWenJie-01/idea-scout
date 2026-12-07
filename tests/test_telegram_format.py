import pytest

from ideascout.telegram.format import (
    MAX_MESSAGE_LENGTH,
    build_keyboard,
    parse_callback,
    render_card,
    render_progress,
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
    html = render_card({**card, "kind": "new"}, 1)
    assert html.splitlines()[0] == (
        "1 · 🧰 其他 <b>「对账 &lt;A&gt; &amp; B」</b> <b>82 分</b>"
    )
    assert "\n\n&lt;b&gt;不应渲染&lt;/b&gt;\n\n" in html
    assert "dy 2 · xhs 3" in html
    assert 'href="https://test.local/?a=&quot;b&quot;&amp;c=1"' in html
    assert "javascript:" not in html
    assert len(render_card({**card, "one_liner": "<" * 5000}, 1)) <= 4096


def test_telegram_digest_layout_lists_all_cards_in_order():
    cards = [{"title": f"机会 {rank}", "total_score": 80} for rank in range(1, 9)]
    progress = [
        {"title": "日报工具", "new_count": 2, "summary": "新增用户反馈"},
        {"title": "对账工具", "new_count": 1},
    ]
    summary = render_summary({"date": "2026-12-06", "signals": 42}, cards, progress)
    assert summary.startswith(
        "━━━━━━━━━━━━━━\n<b>📡 idea-scout 日报</b>\n2026-12-06\n\n"
    )
    assert "新机会 <b>8</b> 张" in summary
    preview = summary.split("<b>本期速览</b>\n")[1].split("\n\n")[0]
    assert preview.splitlines() == [
        f"{rank}. 机会 {rank} · 80 分" for rank in range(1, 9)
    ]
    assert "\n\n📈 旧机会进展 <b>2</b> 条" in summary
    progress_text = render_progress(progress)
    assert progress_text.startswith("<b>📈 旧机会进展</b>")
    assert "新增用户反馈\n\n📈 进展 <b>对账工具</b>" in progress_text


def test_telegram_summary_stays_within_message_limit():
    cards = [{"title": "<" * 25, "total_score": 80}] * 100
    summary = render_summary({}, cards, [{"title": "进展"}])
    assert len(summary) <= MAX_MESSAGE_LENGTH
    assert "其余标题见下方卡片\n\n📈 旧机会进展 <b>1</b> 条" in summary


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
