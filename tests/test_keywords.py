from collections import Counter
from datetime import date, timedelta

from ideascout.config import Settings
from ideascout.keywords import KEYWORD_LIBRARY, build_daily_plan, plan_params

TODAY = date(2026, 12, 6)


def test_budget_ratio_order_and_parameters():
    plan = build_daily_plan(10, ["xhs", "dy", "ks"], [], TODAY)
    assert len(plan) == 10
    assert len({query.keyword for query in plan}) == 10
    assert [query.platform for query in plan] == ["dy"] * 5 + ["xhs"] * 5
    assert [query.category for query in plan[:4]] == list(KEYWORD_LIBRARY)[:4]
    assert sorted(Counter(query.category for query in plan).values()) == [2, 2, 2, 2, 2]
    assert plan_params("dy") == {"count": 30, "max_comments": 10}
    assert plan_params("xhs") == {"count": 20, "max_comments": 10}


def test_four_default_platforms_share_sixteen_queries():
    platforms = ["dy", "wb", "zhihu", "tieba"]
    assert Settings.model_fields["platforms"].default == ",".join(platforms)
    budget = Settings.model_fields["daily_query_budget"].default
    assert budget == 16
    plan = build_daily_plan(budget, platforms, [], TODAY)
    assert [query.platform for query in plan] == [
        platform for platform in platforms for _ in range(4)
    ]
    for platform in platforms:
        categories = [
            query.category for query in plan if query.platform == platform
        ]
        assert len(categories) == 4
        assert len(set(categories)) == 4
    assert {query.category for query in plan} == set(KEYWORD_LIBRARY)
    for platform in ("wb", "zhihu", "tieba"):
        assert plan_params(platform) == {"count": 15, "max_comments": 10}


def test_smaller_budget_covers_all_when_possible_and_rotates_remainder():
    platforms = ["wb", "zhihu", "dy", "tieba", "wb"]
    assert [query.platform for query in build_daily_plan(4, platforms, [], TODAY)] == [
        "dy",
        "wb",
        "zhihu",
        "tieba",
    ]
    extras = [
        query.platform
        for offset in range(4)
        for query in build_daily_plan(1, platforms, [], TODAY + timedelta(days=offset))
    ]
    assert set(extras) == {"dy", "wb", "zhihu", "tieba"}
    assert Counter(
        query.platform
        for query in build_daily_plan(6, ["wb", "zhihu", "tieba"], [], TODAY)
    ) == {
        "wb": 2,
        "zhihu": 2,
        "tieba": 2,
    }


def test_default_budget_can_fill_consecutive_weeks_without_reusing_keywords_too_often():
    platforms = ["dy", "wb", "zhihu", "tieba"]
    history = []
    for offset in range(21):
        day = TODAY + timedelta(days=offset)
        plan = build_daily_plan(16, platforms, history, day)
        assert Counter(query.platform for query in plan) == dict.fromkeys(platforms, 4)
        history.extend(
            {"date": day.isoformat(), "keyword": query.keyword} for query in plan
        )
        start = (day - timedelta(days=6)).isoformat()
        usage = Counter(row["keyword"] for row in history if row["date"] >= start)
        assert max(usage.values()) <= 2


def test_next_day_uses_older_words():
    plan = build_daily_plan(10, ["dy", "xhs"], [], TODAY)
    history = [{"date": TODAY.isoformat(), "keyword": query.keyword} for query in plan]
    next_plan = build_daily_plan(10, ["dy", "xhs"], history, TODAY + timedelta(days=1))
    assert not {query.keyword for query in plan} & {
        query.keyword for query in next_plan
    }


def test_seven_day_boundary_and_exhaustion():
    words = [word for values in KEYWORD_LIBRARY.values() for word in values]
    history = [
        {"date": (TODAY - timedelta(days=days)).isoformat(), "keyword": word}
        for word in words
        for days in (1, 6)
    ]
    assert build_daily_plan(10, ["dy", "xhs"], history, TODAY) == []
    assert (
        len(build_daily_plan(10, ["dy", "xhs"], history, TODAY + timedelta(days=1)))
        == 10
    )


def test_single_supported_platform_and_empty_budget():
    plan = build_daily_plan(3, ["wb", "ks"], [], TODAY)
    assert [query.platform for query in plan] == ["wb"] * 3
    assert build_daily_plan(1, ["bili"], [], TODAY) == []
    assert build_daily_plan(0, ["dy", "xhs"], [], TODAY) == []
