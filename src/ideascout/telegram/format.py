import re
from collections import Counter
from datetime import date
from html import escape
from urllib.parse import urlsplit

from ..analyze.taxonomy import THEME_LABELS, category_badge

ACTIONS = {"like": "👍 感兴趣", "skip": "👎 跳过", "later": "⏰ 稍后看"}
MAX_MESSAGE_LENGTH = 4096
MAX_CLUSTER_ID = 2**63 - 1
KIND_LABELS = {
    "new": "🆕 新机会",
    "progress": "📈 旧机会进展",
    "refinement": "🔀 细分自旧卡",
}


def _text(value: object, limit: int) -> str:
    text = str(value) if value is not None else ""
    return escape(text if len(text) <= limit else text[: limit - 1] + "…")


def _distribution(counts: dict[str, int]) -> str:
    return " · ".join(
        f"{_text(platform, 12)} {int(count)}"
        for platform, count in sorted(counts.items())
    )


def render_summary(
    stats: dict,
    cards: list[dict],
    progress: list[dict] | None = None,
) -> str:
    progress = progress or []
    counts = Counter(
        platform for card in cards for platform in card.get("platforms", [])
    )
    distribution = f" ({_distribution(counts)})" if counts else ""
    category_counts = Counter(
        card.get("primary_domain") or "other" for card in cards
    )
    category_text = (
        f"（🧮 算法 {category_counts.get('algorithm', 0)} · "
        f"🤖 AI {category_counts.get('ai', 0)} · "
        f"🧰 其他 {category_counts.get('other', 0)}）"
        if cards
        else ""
    )
    lines = [
        f"<b>📡 idea-scout 日报</b> · {_text(stats.get('date') or date.today().isoformat(), 10)}",
        f"信号 <b>{int(stats.get('signals', 0))}</b> 条 · 新机会 <b>{len(cards)}</b> 张{category_text}{distribution}",
    ]
    if cards:
        top = " · ".join(
            f"{_text(card['title'], 25)} ({int(card['total_score'])})"
            for card in cards[:8]
        )
        lines.append(f"Top: {top}")
    if progress:
        lines.append(
            "📈 旧机会进展 "
            + str(len(progress))
            + " 条："
            + " · ".join(
                f"{_text(item.get('title'), 20)}（+{int(item.get('new_count') or 0)} 条证据）"
                for item in progress[:5]
            )
        )
    if cards:
        lines.append("点击下方卡片按钮反馈:👍 感兴趣 / 👎 跳过 / ⏰ 稍后")
    return "\n".join(lines)


def render_card(card: dict, rank: int) -> str:
    badge = category_badge(
        card.get("primary_domain") or "other",
        card.get("algorithm_subtype") or "",
        card.get("ai_form") or "",
    )
    kind = KIND_LABELS.get(card.get("kind") or "new", "")
    counts = card.get("platform_counts") or dict.fromkeys(
        card.get("platforms", []), 0
    )
    distribution = _distribution(counts)
    core_count = int(
        card.get("core_signal_count")
        if card.get("core_signal_count") is not None
        else card.get("signal_count", 0)
    )
    context_count = int(card.get("context_signal_count") or 0)
    evidence = f"📊 核心证据:{core_count} 条"
    if distribution:
        evidence += f" · {distribution}"
    if context_count:
        evidence += f"（相关背景 {context_count} 条）"
    theme = THEME_LABELS.get(card.get("theme") or "other", "")
    lines = [
        (
            f"<b>#{rank} · {badge}</b>  「{_text(card['title'], 40)}」  "
            f"<b>{int(card['total_score'])} 分</b>  {kind}"
        ),
        _text(card.get("one_liner"), 150),
        (
            f"👤 {_text(card.get('target_user'), 80)}   ✅ 可做 {_text(card.get('solo_feasibility'), 2)}/5"
            f"   🕳 空白 {_text(card.get('whitespace'), 2)}/5"
            f"   💰 商业 {_text(card.get('monetization'), 2)}/5"
        ),
        evidence,
        f"🏷 {_text(theme, 30)}",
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


def render_progress(progress: list[dict]) -> str:
    lines = ["<b>📈 旧机会进展</b>"]
    for item in progress:
        title = _text(item.get("title"), 30)
        if item.get("kind") == "refinement":
            prefix = "🔀 细分"
        else:
            prefix = "📈 进展"
        new_count = int(item.get("new_count") or 0)
        old_score = item.get("old_score")
        score = item.get("score")
        delta = ""
        if old_score is not None and score is not None:
            delta = f"，评分 {int(old_score)}→{int(score)}"
        lines.append(f"· {prefix}「{title}」：新增 {new_count} 条证据{delta}")
        if item.get("summary"):
            lines.append(f"  {_text(item['summary'], 120)}")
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
