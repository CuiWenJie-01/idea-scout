"""组合选卡：类别配额 + 主题/算法子类/Agent 上限 + 多样性。"""

from __future__ import annotations

from collections import Counter

from ..analyze.taxonomy import normalize_text, text_similarity


def parse_quotas(raw: str) -> dict[str, int]:
    quotas = {"algorithm": 2, "ai": 2, "other": 4}
    for item in (raw or "").split(","):
        key, _, value = item.partition(":")
        key = key.strip()
        if key in quotas and value.strip().isdigit():
            quotas[key] = int(value.strip())
    return quotas


def _rank_score(card: dict) -> float:
    return (
        float(card.get("total_score") or 0)
        + min(5.0, 2.0 * float(card.get("new_count") or 0))
        + (3.0 if card.get("verdict") == "promising" else 0.0)
    )


def _similarity(left: dict, right: dict) -> float:
    score = 0.0
    if left.get("theme") and left.get("theme") == right.get("theme"):
        score += 0.45
    score += 0.35 * text_similarity(
        left.get("need_statement") or left.get("title") or "",
        right.get("need_statement") or right.get("title") or "",
    )
    left_ids = set(left.get("core_signal_ids") or [])
    right_ids = set(right.get("core_signal_ids") or [])
    if left_ids and right_ids:
        union = left_ids | right_ids
        score += 0.20 * (len(left_ids & right_ids) / len(union))
    return score


def _same_digest_need(left: dict, right: dict) -> bool:
    if left.get("need_id") and left["need_id"] == right.get("need_id"):
        return True
    left_statement = normalize_text(left.get("need_statement") or "")
    right_statement = normalize_text(right.get("need_statement") or "")
    if left_statement and left_statement == right_statement:
        return True
    if (
        not left.get("theme")
        or left["theme"] != right.get("theme")
        or left.get("primary_domain") == right.get("primary_domain")
    ):
        return False
    return (
        text_similarity(left_statement, right_statement) >= 0.65
        and text_similarity(
            left.get("need_audience") or left.get("target_user") or "",
            right.get("need_audience") or right.get("target_user") or "",
        ) >= 0.55
        and text_similarity(left.get("title") or "", right.get("title") or "") >= 0.65
    )


def _spread(cards: list[dict]) -> list[dict]:
    """避免同主题连续超过 2 张；只做稳定交换，不改变大类配额。"""
    result = list(cards)
    for index in range(2, len(result)):
        if (
            result[index].get("theme")
            == result[index - 1].get("theme")
            == result[index - 2].get("theme")
        ):
            for swap in range(index + 1, len(result)):
                if result[swap].get("theme") != result[index].get("theme"):
                    result[index], result[swap] = result[swap], result[index]
                    break
    return result


def select_digest(candidates: list[dict], settings) -> dict:
    top_n = int(getattr(settings, "digest_top_n", 8))
    quotas = parse_quotas(
        getattr(settings, "digest_category_quotas", "algorithm:2,ai:2,other:4")
    )
    category_max = int(getattr(settings, "digest_category_max", 3))
    theme_max = int(getattr(settings, "digest_theme_max", 2))
    subtype_max = int(getattr(settings, "digest_algo_subtype_max", 1))
    agent_max = int(getattr(settings, "digest_agent_max", 1))
    progress_max = int(getattr(settings, "digest_progress_max", 3))

    new_cards = [card for card in candidates if card.get("kind") == "new"]
    progress_all = [
        card for card in candidates if card.get("kind") == "progress"
    ]
    refinements = [
        card for card in candidates if card.get("kind") == "refinement"
    ]

    def allowed(card: dict) -> bool:
        return card.get("verdict") != "drop" and card.get("core_signal_count", 0) >= 2

    new_cards = [card for card in new_cards if allowed(card)]
    buckets: dict[str, list[dict]] = {"algorithm": [], "ai": [], "other": []}
    for card in new_cards:
        domain = card.get("primary_domain") or "other"
        buckets.setdefault(domain, []).append(card)
    for bucket in buckets.values():
        bucket.sort(key=_rank_score, reverse=True)

    selected: list[dict] = []
    selected_ids: set[int] = set()
    duplicate_ids: set[int] = set()
    theme_counts: Counter[str] = Counter()
    subtype_counts: Counter[str] = Counter()
    agent_count = 0
    category_counts: Counter[str] = Counter()

    def constraints_ok(card: dict, *, allow_over_quota: bool = False) -> bool:
        domain = card.get("primary_domain") or "other"
        if allow_over_quota:
            limit = (
                max(category_max, quotas.get("other", 4))
                if domain == "other"
                else category_max
            )
        else:
            limit = quotas.get(domain, 0)
        if category_counts[domain] >= limit:
            return False
        theme = card.get("theme") or "other"
        if theme_counts[theme] >= theme_max:
            return False
        if domain == "algorithm":
            subtype = card.get("algorithm_subtype") or "other"
            if subtype_counts[subtype] >= subtype_max:
                return False
        return not (
            domain == "ai"
            and card.get("ai_form") == "agent"
            and agent_count >= agent_max
        )

    def add(card: dict, *, allow_over_quota: bool = False) -> bool:
        nonlocal agent_count
        card_id = int(card.get("id") or card.get("opportunity_id") or 0)
        if card_id and card_id in selected_ids:
            return False
        if not constraints_ok(card, allow_over_quota=allow_over_quota):
            return False
        if any(
            _same_digest_need(card, old) or _similarity(card, old) >= 0.90
            for old in selected
        ):
            duplicate_ids.add(card_id)
            return False
        selected.append(card)
        if card_id:
            selected_ids.add(card_id)
        domain = card.get("primary_domain") or "other"
        category_counts[domain] += 1
        theme_counts[card.get("theme") or "other"] += 1
        if domain == "algorithm":
            subtype_counts[card.get("algorithm_subtype") or "other"] += 1
        if domain == "ai" and card.get("ai_form") == "agent":
            agent_count += 1
        return True

    # 第一轮：每个类别先保底 1 张。
    for domain in ("algorithm", "ai", "other"):
        if quotas.get(domain, 0) > 0:
            for card in buckets.get(domain, []):
                if add(card):
                    break
        if len(selected) >= top_n:
            break

    # 第二轮：按配额轮转补足。
    while len(selected) < top_n:
        progressed = False
        for domain in ("algorithm", "ai", "other"):
            if category_counts[domain] >= quotas.get(domain, 0):
                continue
            for card in buckets.get(domain, []):
                if add(card):
                    progressed = True
                    break
            if len(selected) >= top_n:
                break
        if not progressed:
            break

    # 第三轮：还有空位时，允许其他类补位，但受单类上限约束。
    if len(selected) < top_n:
        remaining = [
            card
            for bucket in buckets.values()
            for card in bucket
            if int(card.get("id") or card.get("opportunity_id") or 0)
            not in selected_ids
        ]
        remaining.sort(key=_rank_score, reverse=True)
        for card in remaining:
            if len(selected) >= top_n:
                break
            domain = card.get("primary_domain") or "other"
            max_for_domain = (
                max(category_max, quotas.get("other", 4))
                if domain == "other"
                else category_max
            )
            if category_counts[domain] >= max_for_domain:
                continue
            add(card, allow_over_quota=True)

    selected = _spread(selected[:top_n])
    progress = sorted(
        progress_all,
        key=lambda card: (
            -int(card.get("new_count") or 0),
            -float(card.get("total_score") or 0),
        ),
    )[:progress_max]
    refinements = refinements[:1]

    return {
        "cards": selected,
        "progress": progress + refinements,
        "stats": {
            "selected_cards": len(selected),
            "digest_duplicates_filtered": len(duplicate_ids),
            "category_counts": dict(category_counts),
            "theme_counts": dict(theme_counts),
            "new_candidates": len(new_cards),
            "progress_candidates": len(progress_all),
            "refinement_candidates": len(refinements),
            "category_quotas": quotas,
        },
    }
