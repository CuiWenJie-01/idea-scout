from contextlib import closing
from unittest.mock import Mock

import pytest

from ideascout import store
from ideascout.analyze import classify, cluster, score
from ideascout.analyze.taxonomy import normalize_domain_fields
from ideascout.llm import LLMError


def test_classification_v2_fields_and_fallback(monkeypatch):
    monkeypatch.setattr(classify, "sleep", lambda _: None)
    llm = Mock()
    llm.chat_json.side_effect = [
        {
            "relevant": True,
            "opportunity_type": "pain_point",
            "primary_domain": "algorithm",
            "algorithm_subtype": "llm",
            "secondary_domains": ["ai"],
            "theme": "developer_tools",
            "job": "降低大模型推理成本",
            "need_statement": "AI 开发者需要降低大模型推理成本",
            "tags": ["推理", "成本", "LLM"],
        },
        {"relevant": True, "severity": 7},
    ]
    item = {
        "platform": "zhihu",
        "item_type": "comment",
        "title": "{content}",
        "content": "大模型推理太贵了，希望有更好的压缩方案",
        "metrics": {"likes": 8},
    }
    result = classify.classify_item(llm, item)
    assert result["primary_domain"] == "algorithm"
    assert result["algorithm_subtype"] == "llm"
    assert result["secondary_domains"] == ["ai"]
    assert result["categories"] == ["pain_point", "algorithm", "ai"]
    prompt = llm.chat_json.call_args.args[0]
    assert "zhihu 平台的评论内容" in prompt
    assert "标题:{content}" in prompt
    assert llm.chat_json.call_args.kwargs == {"max_tokens": 1000}

    llm.chat_json.side_effect = [{"relevant": True, "severity": 6}] * 2
    with pytest.raises(LLMError, match="字段校验（severity）"):
        classify.classify_item(llm, item)


def test_classification_normalizes_invalid_enums_before_validation(caplog):
    llm = Mock()
    llm.chat_json.return_value = {
        "relevant": True,
        "primary_domain": "invalid-domain",
        "secondary_domains": ["ai", "invalid-domain"],
        "algorithm_subtype": "invalid-subtype",
        "ai_form": "invalid-form",
        "theme": "invalid-theme",
        "opportunity_type": "invalid-type",
        "secondary_types": ["white_space", False],
    }
    item = {"id": 42, "platform": "zhihu", "item_type": "post"}
    result = classify.classify_item(llm, item)
    llm.chat_json.assert_called_once()
    assert result["primary_domain"] == result["theme"] == "other"
    assert result["algorithm_subtype"] == result["ai_form"] == ""
    assert result["secondary_domains"] == ["ai"]
    assert result["secondary_types"] == ["white_space"]
    assert result["categories"] == ["white_space", "other", "ai"]
    assert "条目 42" in caplog.text
    for field in (
        "primary_domain", "secondary_domains", "algorithm_subtype", "ai_form",
        "theme", "opportunity_type", "secondary_types",
    ):
        assert field in caplog.text
    assert "invalid-domain" not in caplog.text

    llm.chat_json.return_value = {
        "relevant": True,
        "primary_domain": "algorithm",
        "algorithm_subtype": ["llm"],
        "secondary_domains": "ai",
    }
    result = classify.classify_item(llm, item)
    assert result["primary_domain"] == "algorithm"
    assert result["algorithm_subtype"] == "other"
    assert result["secondary_domains"] == []


def test_taxonomy_normalizes_illegal_domains_and_keeps_llm_algorithm():
    normalized = normalize_domain_fields(
        {
            "primary_domain": "algorithm",
            "secondary_domains": ["ai", "unknown"],
            "algorithm_subtype": "llm",
            "theme": "not-a-theme",
        }
    )
    assert normalized == {
        "primary_domain": "algorithm",
        "secondary_domains": ["ai"],
        "algorithm_subtype": "llm",
        "ai_form": "",
        "theme": "other",
    }
    fallback = normalize_domain_fields(
        {"primary_domain": "ai", "secondary_domains": [], "theme": "ai_agent"}
    )
    assert fallback["primary_domain"] == "ai"
    assert fallback["ai_form"] == "other"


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


def _add_signal(conn, suffix, *, tags, job, theme="productivity", domain="other"):
    raw_id = store.insert_raw_item(
        conn,
        {
            "platform": "dy",
            "item_type": "post",
            "id": suffix,
            "fetched_at": "2026-12-05T00:00:00+00:00",
        },
    )
    return store.upsert_signal(
        conn,
        raw_id,
        {
            "relevant": True,
            "categories": ["pain_point", domain],
            "opportunity_type": "pain_point",
            "primary_domain": domain,
            "theme": theme,
            "job": job,
            "target_user": "创作者",
            "scenario": "月底处理数据",
            "need_statement": f"创作者需要{job}",
            "tags": tags,
            "problem": job,
            "severity": 4,
            "status": "analyzed",
        },
    )


def test_need_clustering_keeps_same_need_stable_and_separates_jobs():
    with closing(store.init_db(":memory:")) as conn:
        for index in range(3):
            _add_signal(
                conn,
                f"a{index}",
                tags=["自动对账", "多账户"],
                job="自动汇总多账户流水",
            )
        for index in range(2):
            _add_signal(
                conn,
                f"b{index}",
                tags=["发票识别", "报销"],
                job="自动识别发票并报销",
            )
        first = cluster.rebuild_needs(conn)
        needs = store.active_needs(conn)
        assert first["needs_active"] == 2
        assert len(needs) == 2
        ids = {need["id"] for need in needs}
        memberships = {
            row["id"]: row["cluster_id"] for row in store.analyzed_signals(conn)
        }
        assert len(set(memberships.values())) == 2

        second = cluster.rebuild_needs(conn)
        assert second["needs_active"] == 2
        assert {need["id"] for need in store.active_needs(conn)} == ids
        assert {
            row["id"]: row["cluster_id"] for row in store.analyzed_signals(conn)
        } == memberships


def test_weighted_score_and_verdict_rules():
    llm = Mock()
    llm.chat_json.return_value = {
        "title": "多账户记账同步",
        "one_liner": "自动同步",
        "target_user": "多账户用户",
        "monetization_hypothesis": "订阅",
        "why_now": "接口开放",
        "risks": ["兼容"],
        "solution_form": "tool",
        **dict(zip(score.WEIGHTS, (5, 4, 3, 4, 3, 2))),
        "verdict": "promising",
        "reasoning": "重复出现",
    }
    need = {
        "need_id": 1,
        "cluster_id": 1,
        "need_statement": "多账户用户需要自动汇总流水",
        "audience": "多账户用户",
        "job": "自动汇总流水",
        "scenario": "月底对账",
        "primary_domain": "other",
        "secondary_domains": [],
        "algorithm_subtype": "",
        "ai_form": "",
        "theme": "productivity",
        "core_signal_count": 2,
        "context_signal_count": 0,
        "first_seen": "2026-12-05",
        "last_seen": "2026-12-06",
    }
    signal = {
        "id": 1,
        "problem": "账户无法同步",
        "severity": 4,
        "platform": "dy",
        "source_kind": "post",
        "pain_evidence": "手动对账太麻烦",
    }
    card = score.score_need(llm, need, [signal, {**signal, "id": 2}], score.WEIGHTS)
    assert card["total_score"] == 76
    assert card["verdict"] == "watch"
    assert card["primary_domain"] == "other"
    assert card["core_signal_count"] == 2
    major = {**signal, "is_major_app_complaint": True}
    drop = score.score_need(
        llm, need, [major, {**major, "id": 2}], score.WEIGHTS
    )
    assert (drop["solo_feasibility"], drop["verdict"], drop["total_score"]) == (
        1,
        "drop",
        68,
    )
    assert (
        score.compute_total_score(dict.fromkeys(score.WEIGHTS, 5), score.WEIGHTS) == 100
    )
