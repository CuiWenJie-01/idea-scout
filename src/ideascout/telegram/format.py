import re
from collections import Counter
from datetime import date
from html import escape
from urllib.parse import urlsplit

CATEGORY_LABELS = {
    "pain_point": "需求痛点",
    "white_space": "空白机会",
    "algorithm": "算法",
    "ai": "AI",
}
ACTIONS = {"like": "👍 感兴趣", "skip": "👎 跳过", "later": "⏰ 稍后看"}
MAX_MESSAGE_LENGTH = 4096
MAX_CLUSTER_ID = 2**63 - 1


def _text(value: object, limit: int) -> str:
    text = str(value) if value is not None else ""
    return escape(text if len(text) <= limit else text[: limit - 1] + "…")


def _distribution(counts: dict[str, int]) -> str:
    return " · ".join(
        f"{_text(platform, 12)} {int(count)}"
        for platform, count in sorted(counts.items())
    )


def render_summary(stats: dict, cards: list[dict]) -> str:
    counts = Counter(
        platform for card in cards for platform in card.get("platforms", [])
    )
    distribution = f" ({_distribution(counts)})" if counts else ""
    top = " · ".join(
        f"{_text(card['title'], 25)} ({int(card['total_score'])})" for card in cards[:8]
    )
    lines = [
        f"<b>📡 idea-scout 日报</b> · {_text(stats.get('date') or date.today().isoformat(), 10)}",
        f"信号 <b>{int(stats.get('signals', 0))}</b> 条 · 机会卡 <b>{len(cards)}</b> 张{distribution}",
    ]
    if cards:
        lines.extend(
            [f"Top: {top}", "点击下方卡片按钮反馈:👍 感兴趣 / 👎 跳过 / ⏰ 稍后"]
        )
    return "\n".join(lines)


def render_card(card: dict, rank: int) -> str:
    categories = card.get("category") or []
    category = (
        CATEGORY_LABELS.get(categories[0], "产品机会") if categories else "产品机会"
    )
    counts = card.get("platform_counts") or dict.fromkeys(card.get("platforms", []), 0)
    distribution = _distribution(counts)
    evidence = f"📊 证据:{int(card.get('signal_count', 0))} 条"
    if distribution:
        evidence += f" · {distribution}"
    lines = [
        (
            f"<b>#{rank} · {category}</b>  「{_text(card['title'], 40)}」  "
            f"<b>{int(card['total_score'])} 分</b>"
        ),
        _text(card.get("one_liner"), 150),
        (
            f"👤 {_text(card.get('target_user'), 80)}   ✅ 可做 {_text(card.get('solo_feasibility'), 2)}/5"
            f"   🕳 空白 {_text(card.get('whitespace'), 2)}/5"
            f"   💰 商业 {_text(card.get('monetization'), 2)}/5"
        ),
        evidence,
        f"💡 商业化:{_text(card.get('monetization_hypothesis'), 160)}",
    ]
    links = []
    for url in dict.fromkeys(card.get("evidence_urls", [])):
        if (
            not isinstance(url, str)
            or len(url) > 1024
            or any(ord(char) <= 32 for char in url)
        ):
            continue
        try:
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                continue
        except ValueError:
            continue
        link = f'<a href="{escape(url)}">原帖{len(links) + 1}</a>'
        link_line = "🔗 " + " ".join([*links, link])
        if len("\n".join([*lines, link_line])) <= MAX_MESSAGE_LENGTH:
            links.append(link)
        if len(links) == 2:
            break
    if links:
        lines.insert(-1, "🔗 " + " ".join(links))
    return "\n".join(lines)


def build_keyboard(cluster_id: int) -> dict:
    if type(cluster_id) is not int or not 1 <= cluster_id <= MAX_CLUSTER_ID:
        raise ValueError("聚类 ID 无效")
    return {
        "inline_keyboard": [
            [
                {"text": label, "callback_data": f"fb:{cluster_id}:{action}"}
                for action, label in ACTIONS.items()
            ]
        ]
    }


def parse_callback(data: str) -> tuple[int, str] | None:
    if not isinstance(data, str) or len(data) > 64:
        return None
    match = re.fullmatch(r"fb:([1-9][0-9]{0,18}):(like|skip|later)", data)
    if match and (cluster_id := int(match[1])) <= MAX_CLUSTER_ID:
        return cluster_id, match[2]
    return None
