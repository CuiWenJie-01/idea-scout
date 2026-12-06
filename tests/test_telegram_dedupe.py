from contextlib import closing
from datetime import date, timedelta
from unittest.mock import Mock

from ideascout import store
from ideascout.config import Settings
from ideascout.pipeline import _daily_cards, _deliver
from ideascout.telegram.dedupe import CardIdentity
from ideascout.telegram.notifier import TelegramError


def _cluster(conn, key):
    return store.upsert_cluster(conn, key, ["pain_point"], 2, 1, None, None)


def _opportunity(conn, cluster_id, title, total_score):
    return store.upsert_opportunity(
        conn,
        {
            "cluster_id": cluster_id,
            "title": title,
            "total_score": total_score,
            "signal_count": 2,
        },
    )


def test_historical_cards_are_filtered_before_top_n(tmp_path):
    settings = Settings(_env_file=None, digest_top_n=2)
    today = date.today()
    path = str(tmp_path / "test.db")
    with closing(store.init_db(path)) as conn:
        old_run = store.start_run(conn)
        shadow = _cluster(conn, "shadow")
        computer = _cluster(conn, "computer")
        cache = _cluster(conn, "cache")
        old_ids = [
            _opportunity(conn, shadow, "抖音暗限流自检与恢复工具", 95),
            _opportunity(conn, computer, "电脑清理优化工具", 94),
            _opportunity(conn, cache, "抖音缓存清理助手", 93),
        ]
        store.record_digest(conn, old_run, [100, 101, 102, 103], old_ids)
        # 模拟新版首次打开旧数据库时导入历史日报。
        conn.execute("UPDATE meta SET value='1' WHERE key='schema_version'")

    with closing(store.init_db(path)) as conn:
        assert len(store.published_cards(conn)) == 3
        _opportunity(conn, shadow, "抖音暗限流自检与起号工具", 99)
        other_cache = _cluster(conn, "other cache")
        _opportunity(conn, other_cache, "抖音缓存清理 App", 92)
        _opportunity(conn, _cluster(conn, "finance"), "多账户记账同步", 80)
        _opportunity(conn, _cluster(conn, "agenda"), "团队排班提醒", 79)
        stats = {"run_id": store.start_run(conn)}
        cards = _daily_cards(conn, settings, today, stats=stats)
        assert [card["title"] for card in cards] == ["多账户记账同步", "团队排班提醒"]
        assert stats["history_duplicates_filtered"] == 4
        assert stats["digest_duplicates_filtered"] == 0


def test_changed_cluster_is_matched_with_evidence_or_similar_wording():
    identity = CardIdentity.from_card(
        {
            "cluster_id": 1,
            "title": "抖音暗限流自检与恢复工具",
            "one_liner": "检测抖音账号暗限流，诊断低播放原因并提供恢复建议",
        },
        [1, 2, 3],
    )
    renamed = CardIdentity.from_card(
        {
            "cluster_id": 2,
            "title": "抖音暗限流自检与起号助手",
            "one_liner": "检测抖音账号暗限流，诊断低播放原因并提供起号建议",
        },
        [4, 5],
    )
    assert identity.matches(renamed)
    recycled = CardIdentity.from_card(
        {
            "cluster_id": 3,
            "title": "创作者流量异常排查",
            "one_liner": "",
        },
        [1, 2, 6],
    )
    assert identity.matches(recycled)
    distinct = CardIdentity.from_card(
        {
            "cluster_id": 4,
            "title": "抖音暗限流自检与真人陪跑助手",
            "one_liner": "为营销团队提供真人直播带货排班和绩效核对",
        },
        [7, 8],
    )
    assert not identity.matches(distinct)


def test_confirmed_card_is_persisted_when_digest_only_partly_sent(tmp_path):
    today = date.today()
    with closing(store.init_db(str(tmp_path / "test.db"))) as conn:
        run_id = store.start_run(conn)
        first = _opportunity(conn, _cluster(conn, "desktop"), "电脑清理工具", 88)
        second = _opportunity(conn, _cluster(conn, "calendar"), "日程安排工具", 73)
        settings = Settings(_env_file=None)
        cards = _daily_cards(conn, settings, today, stats={"run_id": run_id})
        notifier = Mock()
        notifier.send_html.side_effect = [100, 101, TelegramError("503"), 102]
        stats = {"run_id": run_id, "errors": []}
        _deliver(conn, notifier, stats, cards)
        assert not store.digest_sent(conn, run_id)
        assert [card["card_id"] for card in store.published_cards(conn)] == [first]
        assert [card["id"] for card in _daily_cards(conn, settings, today)] == [second]
        retry = _daily_cards(conn, settings, today, stats={"run_id": run_id})
        _deliver(conn, notifier, stats, retry)
        assert store.digest_sent(conn, run_id)
        assert {card["card_id"] for card in store.published_cards(conn)} == {
            first,
            second,
        }
        assert notifier.send_html.call_count == 4


def test_migrates_confirmed_partial_cards_and_keeps_ledger_after_cleanup(tmp_path):
    path = str(tmp_path / "test.db")
    old = (date.today() - timedelta(days=400)).isoformat()
    with closing(store.init_db(path)) as conn:
        run_id = store.start_run(conn)
        cluster_id = _cluster(conn, "notes")
        card_id = store.upsert_opportunity(
            conn,
            {
                "cluster_id": cluster_id,
                "title": "会议笔记整理",
                "signal_count": 2,
                "created_at": old,
            },
        )
        store.set_kv(
            conn, f"digest_progress:{run_id}", f'{{"None":200,"{card_id}":201}}'
        )
        conn.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    with closing(store.init_db(path)) as conn:
        assert [card["card_id"] for card in store.published_cards(conn)] == [card_id]
        assert store.cleanup(conn)["opportunities_deleted"] == 1
        assert [card["title"] for card in store.published_cards(conn)] == [
            "会议笔记整理"
        ]
