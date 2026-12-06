from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from ideascout import store


@pytest.fixture
def conn(tmp_path):
    with closing(store.init_db(str(tmp_path / "test.db"))) as connection:
        yield connection


def test_init_idempotent_and_fingerprints(conn, tmp_path):
    assert (
        conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
        == "5"
    )
    item = {
        "platform": "dy",
        "id": "123",
        "item_type": "post",
        "title": "记账软件体验",
        "metrics": {"likes": 7},
        "author": {"name": "测试"},
        "raw": {"value": 1},
    }
    first = store.insert_raw_item(conn, item)
    assert first is not None
    with closing(store.init_db(str(tmp_path / "test.db"))) as reopened:
        assert store.insert_raw_item(reopened, {**item, "title": "重复标题"}) is None
        assert store.insert_raw_item(reopened, {**item, "platform": "xhs"}) is not None
        rows = store.raw_items_since(reopened, "2000")
    assert [row["title"] for row in rows] == ["记账软件体验"] * 2
    assert rows[0]["fingerprint"] == sha256(b"dy:123").hexdigest()
    assert rows[0]["fingerprint"] != rows[1]["fingerprint"]
    assert rows[0]["post_text_fingerprint"] == rows[1]["post_text_fingerprint"]
    assert rows[0]["post_text_fingerprint"] == sha256("记账软件体验".encode()).hexdigest()
    assert rows[0]["author_name"] == "测试"
    assert rows[0]["metrics"] == {"likes": 7}


def test_v5_backfills_retained_posts_without_changing_publication_ledger(tmp_path, monkeypatch):
    path = str(tmp_path / "schema-v4.db")
    with monkeypatch.context() as patch:
        patch.setattr(store, "_migrate_v5", lambda _: None)
        with closing(store.init_db(path)) as legacy:
            legacy.executemany(
                """
                INSERT INTO raw_items(fingerprint,platform,platform_item_id,item_type,
                                      title,content,fetched_at)
                VALUES (?, 'dy', ?, ?, ?, ?, '2026-11-30')
                """,
                [
                    ("legacy-post", "1", "post", "Cafe\u0301", "  每月对账\t很慢 "),
                    ("legacy-comment", "2", "comment", "Cafe\u0301", "  每月对账\t很慢 "),
                    ("legacy-cleared", "3", "post", "", ""),
                ],
            )
            published = {store.upsert_signal(legacy, raw_id, {}) for raw_id in (1, 2, 3)}
            legacy.executemany(
                "INSERT INTO published_evidence(signal_id,first_sent_at) VALUES (?, '2026-11-30')",
                [(signal_id,) for signal_id in published],
            )
    with closing(store.init_db(path)) as migrated:
        rows = store.raw_items_since(migrated, "2026")
        expected = sha256("Café 每月对账 很慢".encode()).hexdigest()
        assert [row["post_text_fingerprint"] for row in rows] == [expected, "", ""]
        assert store.published_evidence_ids(migrated) == published
        assert store.published_post_fingerprints(migrated) == {expected}
        store.strip_old_raw_texts(migrated, "2026-12-01")
    with closing(store.init_db(path)) as reopened:
        assert store.published_post_fingerprints(reopened) == {expected}


def test_signals_clusters_and_opportunity_history(conn):
    raw_id = store.insert_raw_item(
        conn, {"platform": "xhs", "id": "1", "item_type": "comment"}
    )
    signal_id = store.upsert_signal(conn, raw_id, {"status": "failed"})
    assert store.pending_signals(conn)[0]["id"] == signal_id
    assert (
        store.upsert_signal(
            conn,
            raw_id,
            {
                "relevant": True,
                "tags": ["记账", "多账户"],
                "status": "analyzed",
            },
        )
        == signal_id
    )
    assert not store.pending_signals(conn)
    assert store.signals_without_cluster(conn)[0]["source_kind"] == "comment"
    cluster_id = store.upsert_cluster(
        conn, "多账户|记账", ["pain_point"], 1, 1, "2026", "2026"
    )
    assert not store.clusters_needing_score(conn)
    assert (
        store.upsert_cluster(
            conn,
            "多账户|记账",
            ["pain_point"],
            2,
            1,
            "2026",
            "2027",
        )
        == cluster_id
    )
    assert store.clusters_needing_score(conn)[0]["id"] == cluster_id
    store.update_signal_cluster(conn, signal_id, cluster_id)
    assert not store.signals_without_cluster(conn)
    payload = {
        "cluster_id": cluster_id,
        "title": "同步",
        "signal_count": 2,
        "total_score": 81,
    }
    first = store.upsert_opportunity(conn, payload)
    second = store.upsert_opportunity(conn, {**payload, "total_score": 72})
    assert first != second
    assert not store.clusters_needing_score(conn)
    assert store.latest_opportunities(conn) == [
        store.opportunity_by_cluster(conn, cluster_id)
    ]
    assert store.latest_opportunities(conn)[0]["total_score"] == 72


def test_digest_run_and_feedback(conn):
    run_id = store.start_run(conn)
    store.finish_run(conn, run_id, "success", {"signals": 2})
    assert not store.digest_sent(conn, run_id)
    store.record_digest(conn, run_id, [101], [2])
    store.record_digest(conn, run_id, [102], [3])
    assert store.digest_sent(conn, run_id)
    assert [row[0] for row in conn.execute("SELECT message_ids_json FROM digests")] == [
        "[101]"
    ]
    store.add_feedback(conn, 2, "like", 101)
    assert store.feedback_summary(conn) == {"like": 1, "skip": 0, "later": 0}


def test_cleanup_retains_fingerprint_and_runs_vacuum_periodically(conn, tmp_path):
    old = (datetime.now(UTC) - timedelta(days=400)).isoformat()
    item = {
        "platform": "dy",
        "id": "x",
        "item_type": "post",
        "title": "原文",
        "content": "内容",
        "metrics": {"likes": 1},
        "raw": {"large": "field"},
        "fetched_at": old,
    }
    raw_id = store.insert_raw_item(conn, item)
    store.upsert_signal(conn, raw_id, {"relevant": True})
    run_id = store.start_run(conn)
    store.record_digest(conn, run_id, [], [])
    conn.execute("UPDATE runs SET started_at = ?", (old,))
    conn.execute("UPDATE digests SET sent_at = ?", (old,))
    cid = store.upsert_cluster(conn, "a|b", [], 1, 1, old, old)
    store.upsert_opportunity(
        conn, {"cluster_id": cid, "title": "旧卡", "created_at": old}
    )
    assert store.cleanup(conn) == {
        "stripped": 1,
        "runs_deleted": 1,
        "digests_deleted": 1,
        "opportunities_deleted": 1,
        "vacuumed": True,
    }
    row = store.raw_items_since(conn, old)[0]
    assert row["id"] == raw_id
    assert (row["title"], row["content"], row["raw"], row["metrics"]) == (
        "",
        "",
        {},
        {},
    )
    assert row["post_text_fingerprint"] == sha256("原文 内容".encode()).hexdigest()
    assert store.insert_raw_item(conn, item) is None
    assert store.signals_without_cluster(conn)[0]["raw_item_id"] == raw_id
    assert store.cleanup(conn)["vacuumed"] is False
    store.set_kv(conn, "last_vacuum_at", old)
    assert store.cleanup(conn)["vacuumed"] is True
    assert store.db_size_mb(str(tmp_path / "test.db")) > 0
