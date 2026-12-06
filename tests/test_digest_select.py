from ideascout.config import Settings
from ideascout.digest.select import select_digest


def card(
    card_id,
    domain,
    *,
    theme="other",
    subtype="",
    ai_form="",
    score=60,
    new_count=2,
):
    return {
        "id": card_id,
        "primary_domain": domain,
        "theme": theme,
        "algorithm_subtype": subtype,
        "ai_form": ai_form,
        "total_score": score,
        "new_count": new_count,
        "core_signal_count": 2,
        "verdict": "watch",
        "kind": "new",
        "need_statement": f"need {card_id}",
    }


def settings(**overrides):
    return Settings(_env_file=None, **overrides)


def test_category_quotas_and_cap():
    cards = [
        card(1, "algorithm", subtype="optimization", score=70),
        card(2, "algorithm", subtype="search", score=68),
        card(3, "algorithm", subtype="cv", score=66),
        card(4, "ai", theme="ai_agent", ai_form="agent", score=72),
        card(5, "ai", theme="ai_office", ai_form="copilot", score=69),
        card(6, "ai", theme="ai_customer_service", score=65),
        card(7, "other", theme="creator_growth", score=74),
        card(8, "other", theme="productivity", score=71),
        card(9, "other", theme="data", score=67),
        card(10, "other", theme="vertical_industry", score=64),
        card(11, "other", theme="security_privacy", score=62),
    ]
    result = select_digest(cards, settings())
    counts = result["stats"]["category_counts"]
    assert result["stats"]["selected_cards"] == 8
    assert counts == {"algorithm": 2, "ai": 2, "other": 4}


def test_subtype_theme_and_agent_caps():
    cards = [
        card(1, "algorithm", subtype="recommendation", score=80),
        card(2, "algorithm", subtype="recommendation", score=79),
        card(3, "algorithm", subtype="optimization", score=70),
        card(4, "ai", theme="ai_agent", ai_form="agent", score=75),
        card(5, "ai", theme="ai_agent", ai_form="agent", score=74),
        card(6, "other", theme="creator_growth", score=73),
        card(7, "other", theme="creator_growth", score=72),
        card(8, "other", theme="creator_growth", score=71),
    ]
    result = select_digest(cards, settings(digest_top_n=6))
    selected = result["cards"]
    assert sum(card.get("algorithm_subtype") == "recommendation" for card in selected) <= 1
    assert sum(card.get("theme") == "creator_growth" for card in selected) <= 2
    assert sum(card.get("ai_form") == "agent" for card in selected) <= 1


def test_shortage_does_not_fill_with_old_or_forced_cards():
    cards = [
        card(1, "ai", theme="ai_agent", ai_form="agent", score=70),
        card(2, "other", theme="creator_growth", score=68),
        card(3, "other", theme="productivity", score=66),
    ]
    result = select_digest(cards, settings())
    assert result["stats"]["selected_cards"] == 3
    assert result["stats"]["category_counts"] == {"ai": 1, "other": 2}


def test_cross_domain_duplicate_with_disjoint_core_evidence_is_selected_once():
    algorithm = {
        **card(1, "algorithm", theme="ai_education", subtype="nlp"),
        "need_id": 37,
        "title": "免拼音中文输入法",
        "need_audience": "拼音不熟练的中老年及方言用户",
        "need_statement": "不会拼音的中老年人在日常打字交流时，需要一种不依赖拼音也能顺畅输入中文的方式",
        "core_signal_ids": [11, 12],
    }
    other = {
        **card(2, "other", theme="ai_education"),
        "need_id": 36,
        "title": "无拼音中文输入助手",
        "need_audience": "不会拼音的成年人、中老年用户",
        "need_statement": "不会拼音的成年人在日常手机打字场景下需要无需掌握拼音也能顺畅输入中文",
        "core_signal_ids": [21, 22],
    }
    result = select_digest([algorithm, other], settings())
    assert [item["id"] for item in result["cards"]] == [1]
    assert result["stats"]["digest_duplicates_filtered"] == 1

    practice = {
        **other,
        "title": "拼音输入训练",
        "need_statement": "不会拼音的成年人在日常手机打字场景下需要学会拼音来顺畅输入中文",
    }
    result = select_digest([algorithm, practice], settings())
    assert [item["id"] for item in result["cards"]] == [1, 2]
    assert result["stats"]["digest_duplicates_filtered"] == 0


def test_spread_avoids_more_than_two_same_theme_in_a_row():
    cards = [
        card(index, "other", theme="creator_growth", score=70 - index)
        for index in range(1, 5)
    ] + [
        card(5, "ai", theme="ai_office", score=60),
    ]
    result = select_digest(cards, settings(digest_top_n=4))
    themes = [item["theme"] for item in result["cards"]]
    for index in range(2, len(themes)):
        assert not (themes[index] == themes[index - 1] == themes[index - 2])
