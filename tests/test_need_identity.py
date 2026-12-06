from contextlib import closing

import pytest

from ideascout import store
from ideascout.analyze.cluster import rebuild_needs


def _add(
    conn, suffix, tags, job="自动汇总流水", domain="other", theme="productivity", *, content=""
):
    raw_id = store.insert_raw_item(
        conn,
        {
            "platform": "dy",
            "item_type": "post",
            "id": suffix,
            "content": content,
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


def test_need_id_survives_recluster_and_new_evidence():
    with closing(store.init_db(":memory:")) as conn:
        ids = [
            _add(conn, f"a{index}", ["自动对账", "多账户"])
            for index in range(3)
        ]
        first = rebuild_needs(conn)
        need = store.active_needs(conn)[0]
        assert first["needs_active"] == 1
        assert need["core_signal_count"] == 3

        fourth = _add(conn, "a4", ["自动对账", "多账户", "银行卡"])
        second = rebuild_needs(conn)
        after = store.active_needs(conn)[0]
        assert second["needs_active"] == 1
        assert after["id"] == need["id"]
        assert after["core_signal_count"] == 4
        assert {row["signal_id"] for row in store.need_evidence(conn, need["id"])} == {
            *ids,
            fourth,
        }


@pytest.mark.parametrize("added_count", [0, 3])
def test_incompatible_group_records_split_at_any_evidence_match_ratio(added_count):
    with closing(store.init_db(":memory:")) as conn:
        old_tags = ["自动对账", "多账户"]
        old_ids = [_add(conn, f"older-{index}", old_tags) for index in range(5)]
        rebuild_needs(conn)
        parent = store.active_needs(conn)[0]

        new_tags = ["图像识别", "模型精度"]
        conn.executemany(
            """UPDATE signals SET primary_domain='algorithm', theme='data',
                   job='提升图像识别精度', need_statement='创作者需要提升图像识别精度',
                   tags_json='["图像识别", "模型精度"]', categories_json='["algorithm"]'
               WHERE id=?""",
            [(signal_id,) for signal_id in old_ids[:2]],
        )
        added_ids = [
            _add(conn, f"added-{index}", new_tags, "提升图像识别精度", "algorithm", "data")
            for index in range(added_count)
        ]

        result = rebuild_needs(conn)
        assert result["needs_split"] == 1
        assert result["needs_active"] == 2
        inherited, child = store.active_needs(conn)
        assert inherited["id"] == parent["id"]
        assert child["parent_need_id"] == parent["id"]
        assert child["relation"] == "split"
        assert {row["signal_id"] for row in store.need_evidence(conn, child["id"])} == {
            *old_ids[:2], *added_ids,
        }
        assert rebuild_needs(conn)["needs_split"] == 0
        rows = conn.execute(
            "SELECT child_need_id,parent_need_id,relation FROM need_lineage"
        ).fetchall()
        assert [tuple(row) for row in rows] == [(child["id"], parent["id"], "split")]


def test_need_id_can_follow_profile_with_no_evidence_overlap():
    with closing(store.init_db(":memory:")) as conn:
        tags = ["自动对账", "多账户"]
        for index in range(2):
            _add(conn, f"old-{index}", tags, "自动汇总多账户流水")
        rebuild_needs(conn)
        original = store.active_needs(conn)[0]
        conn.execute("UPDATE signals SET is_relevant=0")
        new_ids = [
            _add(conn, f"new-{index}", tags, "自动汇总多账户流水明细")
            for index in range(2)
        ]
        assert rebuild_needs(conn)["needs_new"] == 0
        assert [need["id"] for need in store.active_needs(conn)] == [original["id"]]
        assert {row["signal_id"] for row in store.need_evidence(conn, original["id"])} == {
            *new_ids,
        }


def test_repeated_post_text_cannot_form_a_need_without_independent_evidence():
    with closing(store.init_db(":memory:")) as conn:
        tags = ["自动对账", "多账户"]
        first = _add(conn, "first", tags, content="月底需要对账，账户太多。")
        repost = _add(conn, "repost", tags, content="月底需要对账，账户太多。")
        assert rebuild_needs(conn)["needs_active"] == 0

        distinct = _add(conn, "independent", tags, content="几个银行卡的流水现在只能手动导入。")
        assert rebuild_needs(conn)["needs_active"] == 1
        need = store.active_needs(conn)[0]
        assert need["core_signal_count"] == 2
        core_ids = {row["signal_id"] for row in store.need_evidence(conn, need["id"])}
        assert len(core_ids & {first, repost}) == 1
        assert distinct in core_ids


def test_need_lineage_is_persisted():
    with closing(store.init_db(":memory:")) as conn:
        parent = store.upsert_need(
            conn,
            {
                "primary_domain": "ai",
                "theme": "ai_agent",
                "audience": "企业",
                "job": "落地 Agent",
                "scenario": "业务流程",
                "need_statement": "企业需要把 Agent 落到业务流程",
            },
        )
        child = store.upsert_need(
            conn,
            {
                "primary_domain": "ai",
                "theme": "ai_agent",
                "audience": "个人开发者",
                "job": "选型 Agent",
                "scenario": "多工具订阅",
                "need_statement": "个人开发者需要选型和管理 Agent",
            },
        )
        store.add_need_lineage(conn, child, parent, "split")
        rows = conn.execute(
            "SELECT child_need_id,parent_need_id,relation FROM need_lineage"
        ).fetchall()
        assert [tuple(row) for row in rows] == [(child, parent, "split")]
        store.archive_need(conn, parent)
        assert store.need_by_id(conn, parent)["status"] == "archived"
