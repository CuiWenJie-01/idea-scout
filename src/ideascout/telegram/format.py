import re
from collections import Counter
from datetime import date
from html import escape
from urllib.parse import urlsplit

from ..analyze.taxonomy import THEME_LABELS, category_badge

ACTIONS = {"like": "👍 感兴趣", "skip": "👎 跳过", "later": "⏰ 稍后看"}
MAX_MESSAGE_LENGTH = 4096
MAX_CLUSTER_ID = 2**63 - 1
DIGEST_DIVIDER = "━━━━━━━━━━━━━━"
KIND_LABELS = {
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
    category_counts = Counter(card.get("primary_domain") or "other" for card in cards)
    lines = [
        DIGEST_DIVIDER,
        "<b>📡 idea-scout 日报</b>",
        _text(stats.get("date") or date.today().isoformat(), 10),
        "",
        f"信号 <b>{int(stats.get('signals', 0))}</b> 条 · 新机会 <b>{len(cards)}</b> 张",
    ]
    if cards:
        lines.append(
            f"🧮 算法 {category_counts.get('algorithm', 0)} · "
            f"🤖 AI {category_counts.get('ai', 0)} · "
            f"🧰 其他 {category_counts.get('other', 0)}"
        )
    if counts:
        lines.append(f"来源 · {_distribution(counts)}")
    footer = ["", f"📈 旧机会进展 <b>{len(progress)}</b> 条"] if progress else []
    if cards:
        lines.extend(["", "<b>本期速览</b>"])
        remaining = MAX_MESSAGE_LENGTH - len("\n".join([*lines, *footer]))
        overflow = "其余标题见下方卡片"
        for rank, card in enumerate(cards, 1):
            line = f"{rank}. {_text(card['title'], 25)} · {int(card['total_score'])} 分"
            size = len(line) + 1
            reserve = len(overflow) + 1 if rank < len(cards) else 0
            if size + reserve > remaining:
                lines.append(overflow)
                break
            lines.append(line)
            remaining -= size
    return "\n".join([*lines, *footer])


def render_card(card: dict, rank: int) -> str:
    badge = category_badge(
        card.get("primary_domain") or "other",
        card.get("algorithm_subtype") or "",
        card.get("ai_form") or "",
    )
    heading = (
        f"{rank} · {badge} <b>「{_text(card['title'], 40)}」</b> "
        f"<b>{int(card['total_score'])} 分</b>"
    )
    if kind := KIND_LABELS.get(card.get("kind")):
        heading = f"{heading} · {kind}"
    counts = card.get("platform_counts") or dict.fromkeys(card.get("platforms", []), 0)
    distribution = _distribution(counts)
    core_count = int(
        card.get("core_signal_count")
        if card.get("core_signal_count") is not None
        else card.get("signal_count", 0)
    )
    context_count = int(card.get("context_signal_count") or 0)
    evidence = f"📊 核心证据 {core_count} 条"
    if distribution:
        evidence += f" · {distribution}"
    if context_count:
        evidence += f"（相关背景 {context_count} 条）"
    theme = THEME_LABELS.get(card.get("theme") or "other", "")
    lines = [heading]
    if one_liner := _text(card.get("one_liner"), 150):
        lines.extend(["", one_liner])
    lines.append("")
    if target_user := _text(card.get("target_user"), 80):
        lines.append(f"👤 <b>目标用户</b> {target_user}")
    lines.extend(
        [
            (
                f"✅ 可做 {_text(card.get('solo_feasibility'), 2)}/5"
                f" · 🕳 空白 {_text(card.get('whitespace'), 2)}/5"
                f" · 💰 商业 {_text(card.get('monetization'), 2)}/5"
            ),
            "",
            evidence,
        ]
    )
    if theme:
        lines.append(f"🏷 {_text(theme, 30)}")
    closing = []
    if monetization := _text(card.get("monetization_hypothesis"), 160):
        closing = ["", f"💡 <b>商业化</b> {monetization}"]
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
        link_line = "🔗 " + " · ".join([*links, link])
        if len("\n".join([*lines, link_line, *closing])) <= MAX_MESSAGE_LENGTH:
            links.append(link)
        if len(links) == 2:
            break
    if links:
        lines.append("🔗 " + " · ".join(links))
    return "\n".join([*lines, *closing])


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
            delta = f" · 评分 {int(old_score)} → {int(score)}"
        lines.extend(
            ["", f"{prefix} <b>{title}</b>", f"新增 {new_count} 条证据{delta}"]
        )
        if item.get("summary"):
            lines.append(_text(item["summary"], 120))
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
