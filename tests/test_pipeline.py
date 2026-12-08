import json
from collections import Counter
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from ideascout import gatecrawler, pipeline, store
from ideascout.analyze.cluster import rebuild_needs
from ideascout.config import Settings
from ideascout.fixture_run import _handle
from ideascout.telegram.notifier import TelegramError


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setattr(gatecrawler.time, "sleep", lambda _: None)
    monkeypatch.setattr(pipeline, "sleep", lambda _: None)
    return Settings(
        _env_file=None,
        db_path=str(tmp_path / "test.db"),
        deepseek_api_key="",
        gatecrawler_base_url="http://crawler.invalid",
        deepseek_base_url="https://deepseek.invalid",
        daily_query_budget=10,
        platforms="dy,xhs",
        max_llm_calls_per_day=300,
        digest_top_n=8,
        analyze_comments=True,
        max_comment_signals_per_day=100,
        retention_raw_days=14,
        retention_runs_days=180,
        retention_opportunities_days=365,
        vacuum_interval_days=7,
    )


def dry_run(settings, limit=None, handler=_handle):
    return pipeline._run_pipeline(
        settings, True, limit, transport=httpx.MockTransport(handler)
    )


@pytest.mark.parametrize(("thinking", "mode"), [(True, "enabled"), (False, "disabled")])
def test_run_sends_flash_thinking_mode(settings, thinking, mode):
    requests = []

    def handle(request):
        if request.url.path == "/chat/completions":
            requests.append(json.loads(request.content))
        return _handle(request)

    settings = settings.model_copy(update={"deepseek_thinking": thinking})
    stats = dry_run(settings, 1, handle)

    assert stats["status"] == "success"
    assert {body["max_tokens"] for body in requests} == {1000, 1200, 1800}
    for body in requests:
        assert body["model"] == "deepseek-flash"
        assert body["thinking"] == {"type": mode}


def test_complete_dry_run_cleanup_backup_and_database(settings, capsys):
    backups = Path(settings.db_path).parent / "backup"
    backups.mkdir()
    for backup_date in ("10000101", "10000102", "10000103"):
        (backups / f"ideascout-{backup_date}.db").touch()
    stats = dry_run(settings, 2)
    out = capsys.readouterr().out
    assert stats["status"] == "success", stats
    assert len(stats["plan"]) == len(stats["queries"]) == 2
    assert stats["items_new"] == stats["items_dup"] == 5
    assert stats["signals"] == 3
    assert stats["cards"] == 1
    assert stats["score_candidates"] == 1 and stats["singleton_needs"] == 0
    assert stats["llm_calls"] == 6 and stats["total_tokens"] == 600
    assert stats["prompt_versions"] == {
        "classify": "v3",
        "normalize": "v1",
        "score": "v2",
    }
    assert stats["cleanup"]["vacuumed"] and stats["db_size_mb"] > 0
    assert "多账户记账同步" in out and "80 分" in out
    assert "https://evidence.invalid/dy/" in out
    with closing(store.init_db(settings.db_path)) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM signals WHERE is_relevant = 0"
            ).fetchone()[0]
            == 1
        )
        assert conn.execute("SELECT count(*) FROM digests").fetchone()[0] == 0
        assert json.loads(store.get_kv(conn, f"llm_usage:{stats['date']}")) == [6, 600]
        assert len(store.query_history(conn, "0000")) == 2
    files = sorted(backups.glob("*.db"))
    assert len(files) == 3
    with closing(store.init_db(str(files[-1]))) as backup:
        status, data = backup.execute("SELECT status, stats_json FROM runs").fetchone()
        assert status == "success"
        assert json.loads(data)["cleanup"]["vacuumed"]


def test_platform_failures_resume_other_platform_and_keep_query_history(settings):
    xhs_posts = []

    def handler(request):
        if request.url.path == "/api/v1/jobs/dy":
            return httpx.Response(200, json={"status": "need_login"})
        if request.url.path == "/api/v1/scrape" and b'"xhs"' in request.content:
            xhs_posts.append(request)
            return httpx.Response(429)
        if request.url.path == "/api/v1/platforms":
            return httpx.Response(
                200, json={"platforms": {"xhs": {"blocked_until": "fixture"}}}
            )
        return _handle(request)

    stats = dry_run(settings, handler=handler)
    assert stats["status"] == "partial"
    assert [q["status"] for q in stats["queries"]] == (
        ["need_login"] + ["skipped"] * 4 + ["rate_limited"] + ["skipped"] * 4
    )
    assert stats["queries"][5]["blocked_until"] == "fixture"
    assert len(xhs_posts) == 1
    with closing(store.init_db(settings.db_path)) as conn:
        assert len(store.query_history(conn, "0000")) == 2


def test_full_plan_combines_signals_across_platforms(settings, capsys):
    stats = dry_run(settings)
    assert stats["status"] == "success", stats
    assert len(stats["queries"]) == 10
    assert stats["items_new"] == 10 and stats["items_dup"] == 40
    assert stats["signals"] == 6 and stats["cards"] == 1
    assert "核心证据 4 条 · dy 3 · xhs 1" in capsys.readouterr().out


def test_failed_zhihu_job_does_not_report_empty_success_or_stop_other_platforms(settings):
    def handler(request):
        if request.url.path == "/api/v1/jobs/zhihu":
            return httpx.Response(
                200, json={"status": "failed", "error": "知乎搜索失败（上游错误码 40353）"}
            )
        return _handle(request)

    settings = settings.model_copy(
        update={"platforms": "dy,wb,zhihu,tieba", "daily_query_budget": 16}
    )
    stats = dry_run(settings, handler=handler)
    assert stats["status"] == "partial"
    zhihu = [query for query in stats["queries"] if query["platform"] == "zhihu"]
    assert [query["status"] for query in zhihu] == ["failed"] * 4
    assert all("40353" in query["error"] and query["items_new"] == 0 for query in zhihu)
    assert all(
        query["status"] == "success" for query in stats["queries"] if query["platform"] != "zhihu"
    )


def test_four_platforms_send_expected_queries_and_isolate_weibo_login(settings, capsys):
    sent = []

    def handle(request):
        if request.url.path == "/api/v1/scrape":
            sent.append(json.loads(request.content))
        if request.url.path == "/api/v1/jobs/wb":
            return httpx.Response(200, json={"status": "need_login"})
        return _handle(request)

    settings = settings.model_copy(
        update={
            "platforms": "dy,wb,zhihu,tieba",
            "daily_query_budget": 16,
            "max_llm_calls_per_day": 500,
        }
    )
    stats = dry_run(settings, handler=handle)
    assert stats["status"] == "partial"
    assert Counter(row["platform"] for row in stats["plan"]) == {
        "dy": 4,
        "wb": 4,
        "zhihu": 4,
        "tieba": 4,
    }
    assert Counter(body["platform"] for body in sent) == {
        "dy": 4,
        "wb": 1,
        "zhihu": 4,
        "tieba": 4,
    }
    assert [(row["platform"], row["status"]) for row in stats["queries"][4:8]] == [
        ("wb", "need_login"),
        ("wb", "skipped"),
        ("wb", "skipped"),
        ("wb", "skipped"),
    ]
    assert all(body["task"] == "search" for body in sent)
    assert all(
        body["params"]["count"] == (30 if body["platform"] == "dy" else 15)
        for body in sent
    )
    assert all(body["params"]["max_comments"] == 10 for body in sent)
    assert stats["signals"] == 9 and stats["cards"] == 1
    assert "核心证据 5 条 · dy 3 · tieba 1 · zhihu 1" in capsys.readouterr().out


def test_run_rejects_unsupported_platform_before_network_access(settings):
    handler = Mock(side_effect=AssertionError("无效配置时不会发出 HTTP 请求"))
    settings = settings.model_copy(update={"platforms": "dy,bili"})
    stats = dry_run(settings, handler=handler)
    assert stats["status"] == "failed"
    assert "PLATFORMS" in stats["errors"][0]["error"]
    handler.assert_not_called()


def test_comment_cap_is_persisted_between_runs(settings):
    settings = settings.model_copy(update={"max_comment_signals_per_day": 1})
    first = dry_run(settings, 4)
    second = dry_run(settings)
    assert first["signals"] == 3
    assert second["signals"] == 2
    with closing(store.init_db(settings.db_path)) as conn:
        assert store.comment_attempts_since(conn, "0000") == 1


def test_development_mode_runs_past_daily_llm_limit_and_keeps_usage(settings):
    settings = settings.model_copy(update={"max_llm_calls_per_day": 500})
    usage_key = f"llm_usage:{date.today()}"
    with closing(store.init_db(settings.db_path)) as conn:
        store.set_kv(conn, usage_key, "[500, 1000]")

    development = settings.model_copy(update={"dev_unlimited_llm_calls": True})
    stats = dry_run(development, 1)
    assert stats["status"] == "success"
    assert stats["classified"] == 4 and stats["scored"] == 1
    assert stats["llm_calls"] == 6 and stats["total_tokens"] == 600
    with closing(store.init_db(settings.db_path)) as conn:
        assert json.loads(store.get_kv(conn, usage_key)) == [506, 1600]
        store.insert_raw_item(
            conn,
            {
                "platform": "dy",
                "item_type": "post",
                "id": "unclassified",
                "content": "多张银行卡手动对账太难用了，希望记账工具能自动同步。",
            },
        )

    stats = dry_run(settings, 0)
    assert stats["classification_budget_reached"]
    assert stats["llm_calls"] == 0
    with closing(store.init_db(settings.db_path)) as conn:
        assert json.loads(store.get_kv(conn, usage_key)) == [506, 1600]


def test_incremental_normalization_on_second_run_same_day(settings):
    requests = []

    def handle(request):
        response = _handle(request)
        if request.url.path != "/chat/completions":
            return response
        body = json.loads(request.content)
        completion = response.json()
        message = completion["choices"][0]["message"]
        result = json.loads(message["content"])
        prompt = body["messages"][0]["content"]
        if body["max_tokens"] == 1000 and "xhs 平台" in prompt and result["relevant"]:
            result["tags"] = ["记账", "账户同步", "只读导入"]
        elif body["max_tokens"] == 1200:
            requests.append(prompt)
            result["canonical_choice"].update(
                {"账户同步": "多账户", "只读导入": "只读导入"}
            )
        message["content"] = json.dumps(result, ensure_ascii=False)
        return httpx.Response(200, json=completion)

    before = dry_run(settings, 4, handle)
    after = dry_run(settings, handler=handle)
    assert before["date"] == after["date"]
    assert after["score_candidates"] == after["cards"] == 1
    assert len(requests) == 2
    added = json.loads(requests[1].rsplit("待规范化的标签：\n", 1)[1])
    assert {row["tag"] for row in added} == {"账户同步", "只读导入"}
    assert "多账户" in requests[1].split("待规范化的标签：", 1)[0]
    with closing(store.init_db(settings.db_path)) as conn:
        assert conn.execute("SELECT core_signal_count FROM clusters").fetchone()[0] == 4


def test_score_existing_only_requests_pending_scores(settings, monkeypatch):
    with closing(store.init_db(settings.db_path)) as conn:
        for key in ("1", "2"):
            raw_id = store.insert_raw_item(
                conn, {"platform": "dy", "item_type": "post", "id": key}
            )
            store.upsert_signal(
                conn,
                raw_id,
                {
                    "relevant": True,
                    "tags": ["记账", "多账户", key],
                    "problem": "手动对账",
                },
            )
        rebuild_needs(conn)
    requests = []
    deepseek = pipeline.DeepSeekClient

    def handle(request):
        assert request.url.path == "/chat/completions"
        body = json.loads(request.content)
        requests.append(body["max_tokens"])
        assert body["thinking"] == {"type": "disabled"}
        assert "核心证据" in body["messages"][0]["content"]
        return _handle(request)

    monkeypatch.setattr(
        pipeline,
        "DeepSeekClient",
        lambda *args, **kwargs: deepseek(
            *args,
            transport=httpx.MockTransport(handle),
            **kwargs,
        ),
    )
    first = pipeline.score_existing(settings)
    second = pipeline.score_existing(settings)
    assert requests == [1800]
    assert first["score_candidates"] == first["scored"] == first["cards"] == 1
    assert first["opportunities"][0]["verdict"] == "watch"
    assert second["score_candidates"] == 0
    with closing(store.init_db(settings.db_path)) as conn:
        assert not store.digest_sent(conn, first["run_id"])


def test_classification_failure_isolated_and_retried_next_run(settings):
    failed = []

    def handler(request):
        if b"\xe6\x8d\xa2\xe4\xba\x86\xe5\x87\xa0" in request.content:
            failed.append(request)
            return httpx.Response(503)
        return _handle(request)

    first = dry_run(settings, 1, handler)
    assert first["status"] == "partial" and first["signals"] == 2
    assert len(failed) == 4
    second = dry_run(settings, 0)
    assert second["status"] == "success"
    assert second["signals"] == 1 and second["cards"] == 1
    with closing(store.init_db(settings.db_path)) as conn:
        assert not store.pending_signals(conn)
        calls, tokens = json.loads(store.get_kv(conn, f"llm_usage:{second['date']}"))
        assert calls == first["llm_calls"] + second["llm_calls"]
        assert tokens == first["total_tokens"] + second["total_tokens"]


def test_fatal_health_failure_persisted(settings):
    stats = dry_run(settings, handler=lambda _: httpx.Response(503))
    assert stats["status"] == "failed"
    assert "请先启动 GateCrawler" in stats["errors"][0]["error"]
    with closing(store.init_db(settings.db_path)) as conn:
        assert conn.execute("SELECT status FROM runs").fetchone()[0] == "failed"


def test_digest_retries_only_unsent_messages():
    with closing(store.init_db(":memory:")) as conn:
        run_id = store.start_run(conn)
        stats = {"run_id": run_id, "errors": []}
        cards = [{"id": 2, "cluster_id": 1, "title": "测试", "total_score": 72}]
        notifier = Mock()
        notifier.send_html.side_effect = [101, TelegramError("503"), 102]
        pipeline._deliver(conn, notifier, stats, cards)
        assert not store.digest_sent(conn, run_id)
        pipeline._deliver(conn, notifier, stats, cards)
        assert store.digest_sent(conn, run_id)
        pipeline._deliver(conn, notifier, stats, cards)
        assert notifier.send_html.call_count == 3
        assert (
            conn.execute("SELECT message_ids_json FROM digests").fetchone()[0]
            == "[101, 102]"
        )


def test_scheduled_catches_up_and_resumes_only_unsent_messages(settings, monkeypatch):
    today = date.today()
    settings = settings.model_copy(update={"daily_query_budget": 2})
    ready = Mock(side_effect=[False, True])
    monkeypatch.setattr(pipeline, "_scheduled_crawler_ready", ready)
    notifier = Mock()
    notifier.send_html.side_effect = [101, TelegramError("offline"), 102]
    monkeypatch.setattr(pipeline, "_telegram_notifier", lambda _: notifier)
    execute = pipeline._execute_run
    transport = httpx.MockTransport(_handle)
    execute_run = Mock(
        side_effect=lambda *args, **kwargs: execute(*args, **kwargs, transport=transport)
    )
    monkeypatch.setattr(pipeline, "_execute_run", execute_run)

    assert pipeline.run_scheduled(settings, now=datetime.combine(today, time(8)))
    assert not pipeline.run_scheduled(settings, now=datetime.combine(today, time(11)))
    execute_run.assert_not_called()
    assert not pipeline.run_scheduled(settings, now=datetime.combine(today, time(11, 5)))
    with closing(store.init_db(settings.db_path)) as conn:
        [pending] = store.pending_scheduled_digests(conn)
        assert not store.digest_sent(conn, pending["run_id"])
        assert store.get_kv(conn, f"digest_progress:{pending['run_id']}") == '{"None": 101}'

    assert pipeline.run_scheduled(settings, now=datetime.combine(today, time(11, 10)))
    assert pipeline.run_scheduled(settings, now=datetime.combine(today, time(11, 15)))
    assert ready.call_count == 2
    execute_run.assert_called_once()
    assert notifier.send_html.call_count == 3
    assert notifier.send_html.call_args_list[1] == notifier.send_html.call_args_list[2]
    with closing(store.init_db(settings.db_path)) as conn:
        assert not store.pending_scheduled_digests(conn)
        assert store.has_scheduled_digest(conn, today.isoformat())
        assert store.digest_sent(conn, pending["run_id"])
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
    backup = Path(settings.db_path).parent / "backup" / f"ideascout-{today:%Y%m%d}.db"
    with closing(store.init_db(str(backup))) as conn:
        assert store.digest_sent(conn, pending["run_id"])


def test_scheduled_reads_start_time_from_dotenv(settings, tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    monkeypatch.delenv("DAILY_RUN_TIME", raising=False)
    ready = Mock(return_value=True)
    execute_run = Mock(return_value={"status": "success"})
    monkeypatch.setattr(pipeline, "_scheduled_crawler_ready", ready)
    monkeypatch.setattr(pipeline, "_execute_run", execute_run)
    now = datetime.combine(date.today(), time(8, 30))

    env_file.write_text("DAILY_RUN_TIME=08:45\n")
    configured = Settings(_env_file=env_file, db_path=settings.db_path)
    assert pipeline.run_scheduled(configured, now=now)
    ready.assert_not_called()
    execute_run.assert_not_called()

    env_file.write_text("DAILY_RUN_TIME=08:30\n")
    configured = Settings(_env_file=env_file, db_path=settings.db_path)
    assert pipeline.run_scheduled(configured, now=now)
    ready.assert_called_once()
    execute_run.assert_called_once()


def test_scheduled_retries_backlog_before_daily_time(settings, monkeypatch):
    yesterday = date.today() - timedelta(days=1)
    with closing(store.init_db(settings.db_path)) as conn:
        run_id = store.start_run(conn)
        pipeline._deliver(
            conn, None, {"run_id": run_id, "date": yesterday.isoformat()}, [], scheduled=True
        )
    notifier = Mock()
    notifier.send_html.return_value = 101
    monkeypatch.setattr(pipeline, "_telegram_notifier", lambda _: notifier)
    ready = Mock()
    monkeypatch.setattr(pipeline, "_scheduled_crawler_ready", ready)

    assert pipeline.run_scheduled(settings, now=datetime.combine(date.today(), time(7)))
    notifier.send_html.assert_called_once()
    ready.assert_not_called()
    with closing(store.init_db(settings.db_path)) as conn:
        assert store.digest_sent(conn, run_id)
        assert not store.has_scheduled_digest(conn, date.today().isoformat())


def test_scheduled_gateway_requires_at_least_one_enabled_platform_ready(settings, monkeypatch):
    client = Mock()
    client.auth_status.side_effect = [
        {"auths": {"dy": {"status": "unknown"}, "xhs": {"status": "need_login"}}},
        {"auths": {"dy": {"status": "ok"}, "xhs": {"status": "need_login"}}},
    ]
    monkeypatch.setattr(pipeline, "GateCrawlerClient", lambda *args, **kwargs: client)
    assert not pipeline._scheduled_crawler_ready(settings)
    assert pipeline._scheduled_crawler_ready(settings)


def test_health_reports_services_independently(settings, monkeypatch):
    settings = settings.model_copy(update={"telegram_chat_id": "-1001"})
    gate, llm, telegram = Mock(), Mock(), Mock()
    gate.health.return_value = {"status": "ok"}
    telegram.health.side_effect = TelegramError("Telegram 返回 HTTP 401")
    for name, client in [
        ("GateCrawlerClient", gate),
        ("DeepSeekClient", llm),
        ("TelegramNotifier", telegram),
    ]:
        monkeypatch.setattr(pipeline, name, Mock(return_value=client))
    assert pipeline.check_health(settings) == {
        "gatecrawler": {"ok": True},
        "deepseek": {"ok": True},
        "telegram": {"ok": False, "error": "Telegram 返回 HTTP 401"},
    }
    assert gate.close.called and llm.close.called and telegram.close.called
