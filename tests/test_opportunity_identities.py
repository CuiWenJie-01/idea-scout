from contextlib import closing
from datetime import date

from ideascout import store
from ideascout.analyze.cluster import rebuild_clusters
from ideascout.config import Settings
from ideascout.pipeline import _daily_cards


def _signal(conn, problem, tags):
    raw_id = store.insert_raw_item(
        conn,
        {"platform": "dy", "item_type": "post", "id": problem},
    )
    return store.upsert_signal(
        conn,
        raw_id,
        {"relevant": True, "problem": problem, "tags": tags},
    )


def _score(conn, cid, title):
    count = conn.execute(
        "SELECT signal_count FROM clusters WHERE id = ?", (cid,)
    ).fetchone()[0]
    return store.upsert_opportunity(
        conn,
        {
            "cluster_id": cid,
            "title": title,
            "signal_count": count,
            "total_score": 80,
        },
    )


def _memberships(conn):
    return {row["id"]: row["cluster_id"] for row in store.analyzed_signals(conn)}


def test_stable_opportunity_id_survives_cluster_anchor_change_and_new_title():
    with closing(store.init_db(":memory:")) as conn:
        first = _signal(conn, "手机卡顿需要管理缓存", ["手机清理", "缓存管理"])
        sent_signal = _signal(conn, "清理手机应用缓存", ["手机清理", "缓存清理"])
        _signal(conn, "手机缓存占用空间", ["手机清理", "缓存清理"])
        rebuild_clusters(conn)
        old = _memberships(conn)[sent_signal]
        before = _score(conn, old, "抖音缓存清理助手")
        store.record_published_card(conn, store.start_run(conn), before)
        identity = store.published_cards(conn)[0]["opportunity_identity_id"]
        assert identity is not None

        conn.execute(
            "INSERT INTO tag_map VALUES ('缓存管理','缓存清理',?)", (store.utc_now(),)
        )
        rebuild_clusters(conn)
        group = _memberships(conn)[first]
        assert _memberships(conn)[sent_signal] == group
        assert group != old
        after = _score(conn, group, "移动设备存储释放方案")
        assert [
            tuple(row)
            for row in conn.execute(
                "SELECT card_id,identity_id FROM card_identities ORDER BY card_id"
            )
        ] == [(before, identity), (after, identity)]
        assert not _daily_cards(conn, Settings(_env_file=None), date.today())


def test_migrated_published_identity_does_not_hide_need_split_from_old_cluster(
    tmp_path,
):
    path = str(tmp_path / "test.db")
    with closing(store.init_db(path)) as conn:
        common = ["抖音运营", "流量推荐"]
        diagnostic = [
            _signal(conn, problem, [*common, "限流检测"])
            for problem in ("账号被暗限流，希望自查", "需要诊断暗限流的原因")
        ]
        startup = [
            _signal(conn, problem, [*common, "新号起号"])
            for problem in ("新号不能起量，求起号方法", "新账号冷启动难")
        ]
        mixed = store.upsert_cluster(
            conn, f"overlap:{diagnostic[0]}", [], 4, 1, None, None
        )
        for sid in diagnostic + startup:
            store.update_signal_cluster(conn, sid, mixed)
        prior = _score(conn, mixed, "抖音限流及起号工具")
        store.record_published_card(conn, store.start_run(conn), prior)
        conn.execute("UPDATE meta SET value='2' WHERE key='schema_version'")

    with closing(store.init_db(path)) as conn:
        rebuild_clusters(conn)
        groups = _memberships(conn)
        assert groups[diagnostic[0]] == groups[diagnostic[1]] == mixed
        assert groups[startup[0]] == groups[startup[1]] != mixed
        old_reassessment = _score(conn, mixed, "抖音分发异常诊断")
        separate = _score(conn, groups[startup[0]], "短视频账号冷启动")
        history = store.published_cards(conn)[0]
        assert history[
            "opportunity_identity_id"
        ] in store.active_opportunity_identities(conn, mixed)
        assert history[
            "opportunity_identity_id"
        ] not in store.active_opportunity_identities(conn, groups[startup[0]])
        assert {
            card["id"]
            for card in _daily_cards(conn, Settings(_env_file=None), date.today())
        } == {separate}
        assert old_reassessment != prior
