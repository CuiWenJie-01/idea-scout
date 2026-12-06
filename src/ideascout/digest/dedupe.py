"""跨期判重：同一需求 × 新信息。

候选卡由 pipeline 组装，本模块只做决策，不写库。
"""

from __future__ import annotations

from ..analyze.taxonomy import text_similarity


def _card_overlap(candidate: dict, old: dict) -> float:
    core = set(candidate.get("core_signal_ids") or [])
    old_ids = set(old.get("signal_ids") or old.get("core_signal_ids") or [])
    if not core or not old_ids:
        return 0.0
    return len(core & old_ids) / len(core)


def classify_publish(
    candidate: dict,
    published_cards: list[dict],
    published_updates: list[dict],
    published_evidence: set[int],
    settings,
) -> dict:
    """返回 kind: new|progress|refinement|internal。"""
    core_ids = set(candidate.get("core_signal_ids") or [])
    new_ids = sorted(core_ids - published_evidence)
    new_count = len(new_ids)
    new_ratio = new_count / len(core_ids) if core_ids else 0.0
    min_new = int(getattr(settings, "digest_min_new_signals", 2))
    min_ratio = float(getattr(settings, "digest_min_new_ratio", 0.5))

    same_need = False
    best_old = None
    best_overlap = 0.0
    for old in published_cards + published_updates:
        old_need = old.get("need_id")
        if old_need and candidate.get("need_id") and int(old_need) == int(
            candidate["need_id"]
        ):
            same_need = True
        overlap = _card_overlap(candidate, old)
        if overlap > best_overlap:
            best_old, best_overlap = old, overlap
        # 旧卡没有 need_id 时，用需求画像 + 证据兜底。
        if not old_need and overlap >= 0.5:
            similarity = text_similarity(
                candidate.get("need_statement") or "",
                old.get("need_statement") or old.get("title") or "",
            )
            if similarity >= 0.55:
                same_need = True

    evidence = {
        "new_signal_ids": new_ids,
        "new_count": new_count,
        "new_ratio": new_ratio,
        "best_old_card": best_old,
    }
    if same_need:
        if new_count >= 1 and (new_count >= min_new or new_ratio >= min_ratio):
            return {
                **evidence,
                "kind": "progress",
                "reason": "同一需求出现新证据，发进展而不是新卡",
            }
        return {
            **evidence,
            "kind": "internal",
            "reason": "同一需求的新证据未达进展门槛，仅内部记录",
        }

    if new_count >= max(2, min_new):
        return {
            **evidence,
            "kind": "new",
            "reason": "不同需求且达到新证据门槛",
        }

    # 不同需求、无新证据：默认内部；只有旧卡很宽且新需求干净时，
    # 才允许一条细分候选（最终由 selection 限制最多 1 条）。
    if (
        new_count >= 1
        and best_old is not None
        and best_overlap >= 0.5
        and candidate.get("core_signal_count", 0) >= 3
        and candidate.get("verdict") == "promising"
    ):
        return {
            **evidence,
            "kind": "refinement",
            "reason": "旧卡拆分且新需求干净，允许一条带标签的细分",
        }
    return {
        **evidence,
        "kind": "internal",
        "reason": "不同需求但没有足够新证据，仅内部记录",
    }
