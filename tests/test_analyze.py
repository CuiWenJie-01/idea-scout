from contextlib import closing
from unittest.mock import Mock

import pytest

from ideascout import store
from ideascout.analyze import classify, cluster, score
from ideascout.llm import LLMError


def test_classification_validation_and_safe_literal_replacement(monkeypatch):
    monkeypatch.setattr(classify, "sleep", lambda _: None)
    llm = Mock()
    llm.chat_json.side_effect = [
        {"relevant": True, "categories": ["未知类别"], "severity": 7},
        {"relevant": True, "categories": ["ai"], "is_major_app_complaint": True},
    ]
    item = {
        "platform": "dy",
        "item_type": "comment",
        "title": "{content}",
        "content": "没有一个好用的 AI 行程规划工具",
        "metrics": {"likes": 8},
    }
    result = classify.classify_item(llm, item)
    assert result["categories"] == ["ai"]
    assert result["is_major_app_complaint"] is True
    prompt = llm.chat_json.call_args.args[0]
    assert "dy 平台的评论内容" in prompt
    assert "标题:{content}" in prompt
    assert '"relevant": true 或 false' in prompt
    assert llm.chat_json.call_args.kwargs == {"max_tokens": 800}
    llm.chat_json.side_effect = [{"relevant": True, "severity": 6}] * 2
    with pytest.raises(LLMError, match="字段校验"):
        classify.classify_item(llm, item)


def test_prefilter_and_irrelevant_defaults():
    llm = Mock()
    llm.chat_json.return_value = {"relevant": False, "severity": None, "tags": None}
    assert not classify.prefilter({"item_type": "post", "content": "太短"})
    assert not classify.prefilter(
        {"item_type": "post", "content": "快来扫码看看我们的新产品"}
    )
    assert not classify.prefilter(
        {"item_type": "comment", "content": "我一直很喜欢这个工具的样式"}
    )
    item = {
        "platform": "dy",
        "item_type": "comment",
        "content": "希望今天晚上饭菜能够更好吃",
    }
    assert classify.prefilter(item)
    assert classify.classify_item(llm, item)["relevant"] is False


def test_normalization_cache_failure_and_effective_tags():
    llm = Mock()
    llm.chat_json.return_value = {"canonical_choice": {"记账App": "记账"}}
    with closing(store.init_db(":memory:")) as conn:
        assert cluster.normalize_tags(llm, conn, {"记账App": 3}) == {"记账App": "记账"}
        assert cluster.normalize_tags(llm, conn, {"记账App": 7}) == {"记账App": "记账"}
        assert llm.chat_json.call_count == 1
        llm.chat_json.side_effect = LLMError("fixture")
        assert cluster.normalize_tags(llm, conn, {"多账户": 1}) == {"多账户": "多账户"}
    assert cluster.effective_tags(
        ["记账", "记账App", "抖音", "AI 工具", "账号平台"],
        {"记账App": "记账", "账号平台": "短视频运营"},
    ) == {"记账"}


def test_group_counts_use_all_members_and_exclude_single_tag():
    with closing(store.init_db(":memory:")) as conn:

        def add(platform, id_, day, tags):
            raw_id = store.insert_raw_item(
                conn,
                {
                    "platform": platform,
                    "id": id_,
                    "item_type": "post",
                    "fetched_at": day,
                },
            )
            store.upsert_signal(
                conn,
                raw_id,
                {
                    "relevant": True,
                    "tags": tags,
                    "categories": ["pain_point"],
                },
            )

        add("dy", "1", "2026-12-05", ["记账", "多账户", "银行卡"])
        add("dy", "2", "2026-12-05", ["记账"])
        initial = store.signals_without_cluster(conn)
        assigned = cluster.assign_clusters(conn, initial)
        assert cluster.assign_clusters(conn, initial) == {}
        add("xhs", "1", "2026-12-06", ["多账户", "记账", "月底对账"])
        assert (
            cluster.assign_clusters(conn, store.signals_without_cluster(conn))
            == assigned
        )
        group = store.clusters_needing_score(conn)[0]
        assert group["signal_count"] == group["platform_count"] == 2
        assert group["first_seen"] == "2026-12-05"
        assert group["last_seen"] == "2026-12-06"
        assert len(store.signals_without_cluster(conn)) == 1
        assert cluster.cluster_metrics(conn) == {
            "unclustered_signals": 1,
            "single_tag_signals": 1,
            "singleton_clusters": 0,
        }


def test_generic_terms_alone_do_not_connect_real_topics():
    with closing(store.init_db(":memory:")) as conn:
        for key, tags in (
            ("a", ["抖音", "短视频运营", "缓存清理", "手机卡顿"]),
            ("b", ["抖音", "短视频运营", "新号起号", "低播放"]),
            ("c", ["内容创作", "职业焦虑"]),
        ):
            raw_id = store.insert_raw_item(
                conn, {"platform": "dy", "id": key, "item_type": "post"}
            )
            store.upsert_signal(conn, raw_id, {"relevant": True, "tags": tags})
        cluster.rebuild_clusters(conn)
        assert store.clusters_needing_score(conn) == []
        assert cluster.cluster_metrics(conn) == {
            "singleton_clusters": 2,
            "single_tag_signals": 0,
            "unclustered_signals": 1,
        }


def test_bridge_does_not_merge_distinct_clusters_and_real_merge_keeps_history():
    with closing(store.init_db(":memory:")) as conn:
        first = ["缓存清理", "手机清理"]
        second = ["存储预警", "磁盘空间"]

        def append(key, tags):
            raw_id = store.insert_raw_item(
                conn, {"platform": "dy", "id": key, "item_type": "post"}
            )
            store.upsert_signal(conn, raw_id, {"relevant": True, "tags": tags})
            return raw_id

        append("a", [*first, "缓存大小"])
        append("b", first)
        append("c", second)
        append("d", [*second, "存储用量"])
        cluster.rebuild_clusters(conn)
        original, retired = store.clusters_needing_score(conn)
        store.upsert_opportunity(
            conn,
            {
                "cluster_id": retired["id"],
                "title": "存储用量提示",
                "signal_count": 2,
            },
        )
        store.add_feedback(conn, retired["id"], "like")
        bridge = append("e", [*first, *second])
        cluster.rebuild_clusters(conn)
        assert len(cluster.cluster_signals(conn, retired["id"])) == 2
        assert len(cluster.cluster_signals(conn, original["id"])) == 3

        conn.executemany(
            "INSERT INTO tag_map VALUES (?,?,?)",
            [
                (second[0], first[0], store.utc_now()),
                (second[1], first[1], store.utc_now()),
            ],
        )
        cluster.rebuild_clusters(conn)
        (joined,) = store.clusters_needing_score(conn)
        assert joined["id"] == original["id"] and joined["signal_count"] == 5
        assert cluster.rebuild_clusters(conn) == {}
        assert not store.digest_cards(conn, "", 8)
        assert (
            store.opportunity_by_cluster(conn, retired["id"])["title"] == "存储用量提示"
        )
        assert store.feedback_summary(conn)["like"] == 1
        old = conn.execute(
            "SELECT status, signal_count FROM clusters WHERE id = ?", (retired["id"],)
        ).fetchone()
        assert tuple(old) == ("archived", 0)

        conn.execute("DELETE FROM tag_map")
        store.upsert_signal(conn, bridge, {"tags": first})
        cluster.rebuild_clusters(conn)
        assert [row["id"] for row in store.clusters_needing_score(conn)] == [
            original["id"],
            retired["id"],
        ]
        assert not store.digest_cards(conn, "", 8)


def test_creator_diagnosis_startup_and_viewer_needs_do_not_merge():
    examples = [
        ("账号被暗限流，怎么自查", ["抖音运营", "限流检测"]),
        (
            "账号无违规不被推流，想自查恢复",
            ["抖音运营", "限流检测", "新号起号", "流量推荐"],
        ),
        ("新号没播放量，不知道怎么起号", ["抖音运营", "新号起号", "流量推荐"]),
        ("新账号起号时推荐流量太低", ["新号起号", "流量推荐", "推荐算法", "内容分发"]),
        ("抖音推荐不准，经常刷到不想看的内容", ["推荐算法", "内容分发", "流量推荐"]),
        ("推荐不智能，用户无法选想看的内容", ["推荐算法", "内容分发", "内容偏好"]),
        ("推荐系统侵犯隐私，造成信息茧房", ["推荐算法", "内容分发", "信息茧房"]),
    ]
    with closing(store.init_db(":memory:")) as conn:
        for key, (problem, tags) in enumerate(examples):
            raw_id = store.insert_raw_item(
                conn, {"platform": "dy", "id": str(key), "item_type": "post"}
            )
            store.upsert_signal(
                conn, raw_id, {"relevant": True, "tags": tags, "problem": problem}
            )
        cluster.rebuild_clusters(conn)
        groups = {}
        for row in store.analyzed_signals(conn):
            groups.setdefault(row["cluster_id"], []).append(row["id"])
        assert sorted(groups.values()) == [[1, 2], [3, 4], [5, 6], [7]]
        assert len(store.clusters_needing_score(conn)) == 3


def test_weighted_score_and_verdict_rules():
    llm = Mock()
    llm.chat_json.return_value = {
        "title": "多账户记账",
        "one_liner": "自动同步",
        "target_user": "多账户用户",
        "monetization_hypothesis": "订阅",
        "why_now": "接口开放",
        "risks": ["兼容"],
        **dict(zip(score.WEIGHTS, (5, 4, 3, 4, 3, 2))),
        "verdict": "promising",
        "reasoning": "重复出现",
    }
    group = {
        "id": 1,
        "cluster_key": "多账户|记账",
        "categories": ["pain_point"],
        "signal_count": 2,
        "first_seen": "2026-12-05",
        "last_seen": "2026-12-06",
    }
    signal = {"problem": "账户无法同步", "severity": 4, "platform": "dy"}
    card = score.score_cluster(llm, group, [signal, signal], score.WEIGHTS)
    assert card["total_score"] == 76
    assert card["verdict"] == "watch"
    major = {**signal, "is_major_app_complaint": True}
    drop = score.score_cluster(llm, group, [major, major], score.WEIGHTS)
    assert (drop["solo_feasibility"], drop["verdict"], drop["total_score"]) == (
        1,
        "drop",
        68,
    )
    group["signal_count"] = 3
    assert (
        score.score_cluster(llm, group, [signal] * 3, score.WEIGHTS)["verdict"]
        == "promising"
    )
    assert (
        score.compute_total_score(dict.fromkeys(score.WEIGHTS, 5), score.WEIGHTS) == 100
    )
