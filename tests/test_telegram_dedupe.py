from contextlib import closing
from unittest.mock import Mock

import pytest

from ideascout import store
from ideascout.config import Settings
from ideascout.digest.dedupe import classify_publish
from ideascout.pipeline import _candidate_from_card, _deliver


def _candidate(new_ids, *, need_id=1, core_ids=(1, 2), **extra):
    return {
        "need_id": need_id,
        "need_statement": "抖音新号创作者需要突破冷启动",
        "core_signal_ids": list(core_ids),
        "core_signal_count": len(core_ids),
        "new_count": len(new_ids),
        "verdict": "watch",
        "primary_domain": "other",
        "theme": "creator_growth",
        **extra,
    }


def test_publish_decision_matrix():
    settings = Settings(_env_file=None)
    published = [{"card_id": 1, "need_id": 1, "signal_ids": [1, 2], "title": "旧起号卡"}]
    updates = []
    evidence = {1, 2}

    same_no_new = classify_publish(
        _candidate([]), published, updates, evidence, settings
    )
    assert same_no_new["kind"] == "internal"

    same_with_new = classify_publish(
        _candidate([3, 4], core_ids=(1, 2, 3, 4)),
        published,
        updates,
        evidence,
        settings,
    )
    assert same_with_new["kind"] == "progress"
    assert same_with_new["new_count"] == 2

    different_new = classify_publish(
        _candidate([3, 4], need_id=2, core_ids=(3, 4)),
        published,
        updates,
        evidence,
        settings,
    )
    assert different_new["kind"] == "new"

    different_old = classify_publish(
        _candidate([], need_id=2, core_ids=(1, 2)),
        published,
        updates,
        evidence,
        settings,
    )
    assert different_old["kind"] == "internal"

    one_new = classify_publish(
        _candidate([3], need_id=3, core_ids=(1, 2, 3)),
        published,
        updates,
        evidence,
        settings,
    )
    assert one_new["kind"] == "internal"


@pytest.mark.parametrize("min_new", [0, 1, 2])
def test_new_card_requires_two_unpublished_core_signals(min_new):
    settings = Settings(_env_file=None, digest_min_new_signals=min_new)
    published = [{"card_id": 1, "need_id": 1, "signal_ids": [1]}]

    one_new = _candidate([2], need_id=2)
    assert classify_publish(one_new, published, [], {1}, settings)["kind"] == "internal"

    two_new = _candidate([2, 3], need_id=2, core_ids=(1, 2, 3))
    assert classify_publish(two_new, published, [], {1}, settings)["kind"] == "new"

    progress = classify_publish(_candidate([2]), published, [], {1}, settings)
    assert progress["kind"] == "progress"
    assert progress["new_count"] == 1

    no_new_progress = classify_publish(_candidate([]), published, [], {1, 2}, settings)
    assert no_new_progress["kind"] == "internal"


def _make_opportunity(conn, title, score, signal_ids):
    need_id = store.upsert_need(
        conn,
        {
            "primary_domain": "other",
            "theme": "creator_growth",
            "audience": "抖音新号创作者",
            "job": "突破冷启动",
            "scenario": "新号发布后没有播放",
            "need_statement": "抖音新号创作者需要突破冷启动",
            "core_signal_count": len(signal_ids),
        },
    )
    cluster_id = store.upsert_cluster_for_need(
        conn, need_id, ["pain_point", "other"], len(signal_ids), len(signal_ids), 0, 1, None, None
    )
    return store.upsert_opportunity(
        conn,
        {
            "cluster_id": cluster_id,
            "need_id": need_id,
            "title": title,
            "one_liner": "旧卡描述",
            "total_score": score,
            "verdict": "watch",
            "signal_count": len(signal_ids),
            "core_signal_count": len(signal_ids),
            "core_signal_ids": signal_ids,
            "primary_domain": "other",
            "theme": "creator_growth",
            "need_statement": "抖音新号创作者需要突破冷启动",
            "platforms": ["dy"],
        },
    )


def test_repost_aliases_are_counted_once_and_reuse_published_evidence():
    with closing(store.init_db(":memory:")) as conn:
        signal_ids = []
        posts = [
            ("dy", "不会拼音，平时用手机打字很麻烦。"),
            ("xhs", " 不会拼音，平时用手机打字很麻烦。 "),
            ("dy", "不会拼音，平时用手机打字很麻烦。"),
            ("dy", "想用方言输入中文，拼音不熟。"),
        ]
        for index, (platform, content) in enumerate(posts):
            raw_id = store.insert_raw_item(
                conn,
                {
                    "id": index,
                    "platform": platform,
                    "item_type": "post",
                    "content": content,
                    "fetched_at": "2000-01-01" if index == 0 else None,
                },
            )
            signal_ids.append(store.upsert_signal(conn, raw_id, {"relevant": True}))
        old, copy, second_copy, distinct = signal_ids
        card_id = _make_opportunity(conn, "免拼音输入", 60, signal_ids[1:])
        row = conn.execute(
            "SELECT need_id FROM opportunities WHERE id=?", (card_id,)
        ).fetchone()
        card = store.opportunity_by_need(conn, row["need_id"])
        store.replace_need_evidence(
            conn, card["need_id"], [{"signal_id": signal_id} for signal_id in signal_ids[1:]]
        )
        settings = Settings(_env_file=None)
        before = _candidate_from_card(conn, card, [], [], set(), settings)
        assert before["kind"] == "new"
        assert before["core_signal_ids"] == [copy, distinct]
        assert before["core_signal_count"] == before["new_count"] == 2

        conn.execute(
            "INSERT INTO published_evidence(signal_id,first_sent_at) VALUES (?,?)",
            (old, store.utc_now()),
        )
        after = _candidate_from_card(conn, card, [], [], {old}, settings)
        assert after["kind"] == "internal"
        assert after["core_signal_count"] == 2
        assert after["new_signal_ids"] == [distinct]

        assert store.strip_old_raw_texts(conn, "2001-01-01") == 1
        cleared = _candidate_from_card(conn, card, [], [], {old}, settings)
        assert cleared["kind"] == "internal"
        assert cleared["core_signal_count"] == 2
        assert cleared["new_signal_ids"] == [distinct]

        store.record_published_card(conn, 1, card_id, core_signals=cleared["core_signals"])
        snapshot = store.published_cards(conn)[0]
        assert snapshot["core_signal_ids"] == [copy, distinct]
        assert snapshot["novel_signal_ids"] == [distinct]
        assert second_copy not in store.published_evidence_ids(conn)


def test_same_account_near_duplicates_count_once_and_match_published_posts():
    with closing(store.init_db(":memory:")) as conn:
        signals = []
        posts = [
            ("account-a", "老人更新抖音后找不到这一个发现入口！"),
            ("account-a", "老人更新抖音后找不到哪一个发现入口？"),
            ("account-b", "老人更新抖音后找不到那一个发现入口。"),
        ]
        for index, (author_id, content) in enumerate(posts):
            raw_id = store.insert_raw_item(
                conn,
                {
                    "id": index,
                    "platform": "dy",
                    "item_type": "post",
                    "content": content,
                    "author_name": "同名用户",
                    "raw": {"author": {"uid": author_id}},
                },
            )
            signals.append(store.upsert_signal(conn, raw_id, {"relevant": True}))
        original, near_copy, independent = signals
        card_id = _make_opportunity(conn, "发现页引导", 60, signals)
        need_id = conn.execute(
            "SELECT need_id FROM opportunities WHERE id=?", (card_id,)
        ).fetchone()["need_id"]
        card = store.opportunity_by_need(conn, need_id)
        store.replace_need_evidence(
            conn, need_id, [{"signal_id": signal_id} for signal_id in signals]
        )
        settings = Settings(_env_file=None)

        candidate = _candidate_from_card(conn, card, [], [], set(), settings)
        assert candidate["core_signal_ids"] == [original, independent]
        assert candidate["new_signal_ids"] == [original, independent]
        assert candidate["kind"] == "new"

        conn.execute(
            "INSERT INTO published_evidence(signal_id,first_sent_at) VALUES (?,?)",
            (original, store.utc_now()),
        )
        store.replace_need_evidence(
            conn, need_id, [{"signal_id": near_copy}, {"signal_id": independent}]
        )
        candidate = _candidate_from_card(conn, card, [], [], {original}, settings)
        assert candidate["core_signal_ids"] == [near_copy, independent]
        assert candidate["new_signal_ids"] == [independent]
        assert candidate["kind"] == "internal"


def test_deliver_persists_card_progress_and_evidence(tmp_path):
    with closing(store.init_db(str(tmp_path / "test.db"))) as conn:
        signal_ids = []
        for suffix in ("1", "2"):
            raw_id = store.insert_raw_item(
                conn,
                {"platform": "dy", "item_type": "post", "id": suffix},
            )
            signal_ids.append(
                store.upsert_signal(
                    conn,
                    raw_id,
                    {
                        "relevant": True,
                        "problem": "新号没流量",
                        "severity": 4,
                        "tags": ["起号", "流量"],
                        "primary_domain": "other",
                        "theme": "creator_growth",
                        "status": "analyzed",
                    },
                )
            )
        card_id = _make_opportunity(conn, "抖音新号冷启动", 67, signal_ids)
        run_id = store.start_run(conn)
        card = {
            "id": card_id,
            "cluster_id": conn.execute(
                "SELECT cluster_id FROM opportunities WHERE id=?", (card_id,)
            ).fetchone()[0],
            "need_id": conn.execute(
                "SELECT need_id FROM opportunities WHERE id=?", (card_id,)
            ).fetchone()[0],
            "title": "抖音新号冷启动",
            "one_liner": "帮新号突破冷启动",
            "total_score": 67,
            "verdict": "watch",
            "primary_domain": "other",
            "theme": "creator_growth",
            "core_signal_count": 2,
            "context_signal_count": 0,
            "platforms": ["dy"],
            "platform_counts": {"dy": 2},
            "evidence_urls": [],
            "solo_feasibility": 4,
            "whitespace": 3,
            "monetization": 3,
            "monetization_hypothesis": "订阅",
            "kind": "new",
            "new_count": 2,
        }
        progress = [
            {
                "need_id": card["need_id"],
                "kind": "progress",
                "title": "抖音新号冷启动",
                "new_count": 2,
                "score": 67,
                "old_score": 64,
                "summary": "新增证据",
                "evidence_ids": signal_ids,
                "new_evidence_ids": [signal_ids[1]],
            }
        ]
        notifier = Mock()
        notifier.send_html.side_effect = [100, 101, 102]
        stats = {"run_id": run_id, "errors": [], "date": "2026-12-06"}
        _deliver(conn, notifier, stats, [card], progress)
        assert store.digest_sent(conn, run_id)
        assert conn.execute("SELECT COUNT(*) FROM published_cards").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM published_updates").fetchone()[0] == 1
        assert store.published_evidence_ids(conn) == set(signal_ids)
