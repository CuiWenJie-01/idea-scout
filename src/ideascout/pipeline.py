import json
import logging
import sqlite3
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict
from datetime import UTC, date, datetime, time, timedelta
from html import escape
from pathlib import Path
from time import monotonic, sleep

import httpx

from . import store
from .analyze.classify import classify_item, prefilter
from .analyze.cluster import (
    cluster_metrics,
    cluster_signals,
    cluster_topic,
    normalize_tags,
    rebuild_clusters,
)
from .analyze.score import configured_weights, score_cluster, score_input_hash
from .config import PROJECT_ROOT, Settings
from .gatecrawler import (
    GateCrawlerClient,
    GateCrawlerError,
    NeedLoginError,
    RateLimitedError,
)
from .keywords import PLATFORM_COUNTS, Query, build_daily_plan, plan_params
from .llm import DeepSeekClient, LLMBudgetError, LLMError, load_prompt
from .telegram.dedupe import CardIdentity
from .telegram.format import build_keyboard, render_card, render_summary
from .telegram.notifier import TelegramError, TelegramNotifier

LOG = logging.getLogger(__name__)
PROMPTS = {
    "classify": "01-classify",
    "normalize": "02-normalize-tags",
    "score": "03-score",
}


class RunConfigError(ValueError):
    pass


def database_path(settings: Settings) -> str:
    if settings.db_path == ":memory:":
        return settings.db_path
    return str(PROJECT_ROOT / settings.db_path)


@contextmanager
def database_run_lock(path: str):
    import fcntl

    if path == ":memory:":
        yield
        return
    lock = Path(path + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("该数据库正在执行另一轮采集或清理") from exc
        yield


def _local_start(day: date) -> str:
    return datetime.combine(day, time.min).astimezone(UTC).isoformat()


def daily_plan(
    conn: sqlite3.Connection, settings: Settings, today: date
) -> list[Query]:
    platforms = settings.platform_list()
    if not platforms or set(platforms) - PLATFORM_COUNTS.keys():
        raise RunConfigError(
            f"PLATFORMS 须从以下平台选择：{', '.join(PLATFORM_COUNTS)}"
        )
    history = store.query_history(conn, _local_start(today - timedelta(days=7)))
    return build_daily_plan(settings.daily_query_budget, platforms, history, today)


def cleanup_database(
    conn: sqlite3.Connection, settings: Settings, *, manual: bool = False
) -> dict:
    return store.cleanup(
        conn,
        settings.retention_raw_days,
        settings.retention_runs_days,
        settings.retention_opportunities_days,
        0 if manual else settings.vacuum_interval_days,
    )


def _issue(stats: dict, stage: str, message: str) -> None:
    LOG.warning("%s：%s", stage, message)
    stats["errors"].append({"stage": stage, "error": message})


def _remind(notifier: TelegramNotifier | None, stats: dict, text: str) -> None:
    if notifier is not None:
        try:
            notifier.send_html(text)
        except TelegramError as exc:
            _issue(stats, "telegram", str(exc))


def _collect(
    conn: sqlite3.Connection,
    crawler: GateCrawlerClient,
    notifier: TelegramNotifier | None,
    plan: list[Query],
    stats: dict,
) -> None:
    stopped = {}
    for query in plan:
        start = monotonic()
        outcome = {
            **asdict(query),
            "job_id": None,
            "status": "running",
            "items_new": 0,
            "items_dup": 0,
            "elapsed": 0.0,
        }
        stats["queries"].append(outcome)
        if query.platform in stopped:
            outcome.update(status="skipped", reason=stopped[query.platform])
            store.save_run_stats(conn, stats["run_id"], stats)
            continue
        store.save_run_stats(conn, stats["run_id"], stats)
        try:
            items = crawler.scrape(
                query.platform, query.keyword, **plan_params(query.platform)
            )
            for item in items:
                try:
                    if (
                        not isinstance(item, dict)
                        or item.get("platform") != query.platform
                    ):
                        raise ValueError("条目格式有误或平台与查询不符")
                    identity = store.insert_raw_item(
                        conn,
                        {**item, "source_query": f"{query.platform}:{query.keyword}"},
                    )
                except (
                    ValueError,
                    TypeError,
                    KeyError,
                    AttributeError,
                    sqlite3.ProgrammingError,
                ):
                    _issue(
                        stats,
                        "raw_item",
                        f"{query.platform}/{query.keyword} 返回无效条目",
                    )
                    continue
                outcome["items_new" if identity is not None else "items_dup"] += 1
            outcome["status"] = "success"
        except NeedLoginError as exc:
            outcome.update(status="need_login", error=str(exc))
            stopped[query.platform] = "need_login"
            _issue(stats, "query", str(exc))
            _remind(
                notifier,
                stats,
                f"⚠️ 平台 {query.platform} 登录态失效，请在爬虫 Chrome 重新登录后运行 ideascout run",
            )
        except RateLimitedError as exc:
            outcome.update(
                status="rate_limited", blocked_until=exc.blocked_until, error=str(exc)
            )
            stopped[query.platform] = "rate_limited"
            _issue(stats, "query", str(exc))
            _remind(
                notifier,
                stats,
                f"⏸ 平台 {query.platform} 风控熔断中，恢复时间 {escape(str(exc.blocked_until or '未知'))}，本轮跳过",
            )
        except GateCrawlerError as exc:
            outcome.update(status="failed", error=str(exc))
            _issue(stats, "query", str(exc))
        finally:
            outcome.update(
                job_id=crawler.last_job_id, elapsed=round(monotonic() - start, 2)
            )
            stats["items_new"] += outcome["items_new"]
            stats["items_dup"] += outcome["items_dup"]
            store.save_run_stats(conn, stats["run_id"], stats)
            LOG.info(
                "采集结果 %s/%s %s 新增 %s 重复 %s",
                query.platform,
                query.keyword,
                outcome["status"],
                outcome["items_new"],
                outcome["items_dup"],
            )


def _track_usage(
    conn: sqlite3.Connection, llm: DeepSeekClient, today: date, stats: dict
) -> None:
    key = f"llm_usage:{today}"
    previous = json.loads(store.get_kv(conn, key, "[0, 0]"))
    last_day = today
    last_calls, last_tokens = previous

    def persist(day: date, calls: int, tokens: int) -> None:
        nonlocal last_day, last_calls, last_tokens
        if day != last_day:
            last_day, last_calls, last_tokens = day, 0, 0
        stats["llm_calls"] += calls - last_calls
        stats["total_tokens"] += tokens - last_tokens
        last_calls, last_tokens = calls, tokens
        store.set_kv(conn, f"llm_usage:{day}", json.dumps([calls, tokens]))

    llm.restore_usage(today, *previous, persist)


def _classify_items(
    conn: sqlite3.Connection,
    llm: DeepSeekClient,
    settings: Settings,
    today: date,
    stats: dict,
) -> None:
    since = (
        datetime.now(UTC) - timedelta(days=settings.retention_raw_days)
    ).isoformat()
    midnight = _local_start(today)
    comment_count = store.comment_attempts_since(conn, midnight)
    reserve = min(settings.digest_top_n + 1, settings.max_llm_calls_per_day // 3)
    for item in store.items_to_classify(conn, since):
        if not prefilter(item):
            continue
        is_comment = item["item_type"] == "comment"
        already_counted = (item["previous_attempt"] or "") >= midnight
        if is_comment and (
            not settings.analyze_comments
            or (
                not already_counted
                and comment_count >= settings.max_comment_signals_per_day
            )
        ):
            continue
        if llm.calls_today >= settings.max_llm_calls_per_day - reserve:
            stats["classification_budget_reached"] = True
            break
        if is_comment and not already_counted:
            comment_count += 1
        attempted = {"analyzed_at": store.utc_now(), "status": "pending"}
        store.upsert_signal(conn, item["id"], attempted)
        try:
            signal = classify_item(llm, item)
        except LLMBudgetError as exc:
            _issue(stats, "classify", str(exc))
            break
        except LLMError as exc:
            store.upsert_signal(conn, item["id"], {**attempted, "status": "failed"})
            _issue(stats, "classify", f"条目 {item['id']}: {exc}")
        else:
            store.upsert_signal(
                conn, item["id"], {**signal, **attempted, "status": "analyzed"}
            )
            stats["classified"] += 1
            stats["signals"] += int(signal["relevant"])
        finally:
            sleep(0.3)


def _analyze(
    conn: sqlite3.Connection,
    llm: DeepSeekClient,
    settings: Settings,
    today: date,
    stats: dict,
    weights: dict[str, float],
) -> None:
    _classify_items(conn, llm, settings, today, stats)
    tags = Counter(
        tag.strip()
        for row in store.analyzed_signals(conn)
        for tag in row["tags"]
        if tag.strip()
    )
    remaining = max(0, settings.max_llm_calls_per_day - llm.calls_today)
    score_reserve = min(settings.digest_top_n, max(0, remaining - 1))
    normalize_tags(llm, conn, tags, max_batches=remaining - score_reserve)
    rebuild_clusters(conn)
    _score_candidates(conn, llm, stats, weights)


def _score_candidates(
    conn: sqlite3.Connection,
    llm: DeepSeekClient,
    stats: dict,
    weights: dict[str, float],
) -> list[dict]:
    stats.update(cluster_metrics(conn))
    candidates = store.clusters_needing_score(conn)
    stats["score_candidates"] = len(candidates)
    LOG.info(
        "聚类完成，单例簇 %s，待评分簇 %s", stats["singleton_clusters"], len(candidates)
    )
    mapping = store.tag_mappings(conn)
    scored = []
    for cluster in candidates:
        signals = cluster_signals(conn, cluster["id"])
        cluster["topic"] = cluster_topic(signals, mapping)
        score_hash = score_input_hash(cluster, signals, weights)
        prior = store.opportunity_by_cluster(conn, cluster["id"])
        if prior and prior["score_hash"] == score_hash:
            store.update_cluster_meta(
                conn, cluster["id"], updated_at=prior["created_at"]
            )
            continue
        try:
            card = score_cluster(llm, cluster, signals, weights)
        except LLMBudgetError as exc:
            _issue(stats, "score", str(exc))
            break
        except LLMError as exc:
            _issue(stats, "score", f"聚类 {cluster['id']}: {exc}")
            continue
        conn.execute("BEGIN")
        with conn:
            store.upsert_opportunity(
                conn, {**card, "run_id": stats["run_id"], "score_hash": score_hash}
            )
            status = "dropped" if card["verdict"] == "drop" else card["verdict"]
            store.update_cluster_meta(
                conn, cluster["id"], status=status, title=card["title"]
            )
        stats["scored"] += 1
        scored.append(card)
    return scored


def score_existing(settings: Settings) -> dict:
    try:
        weights = configured_weights(settings.score_weights)
    except ValueError as exc:
        raise RunConfigError(str(exc)) from exc
    today = date.today()
    path = database_path(settings)
    with (
        database_run_lock(path),
        closing(store.init_db(path)) as conn,
        closing(
            DeepSeekClient(
                settings.deepseek_api_key,
                settings.deepseek_base_url,
                settings.deepseek_model,
                settings.max_llm_calls_per_day,
            )
        ) as llm,
    ):
        stats = {
            "run_id": store.start_run(conn),
            "date": today.isoformat(),
            "mode": "score-existing",
            "status": "success",
            "scored": 0,
            "score_candidates": 0,
            "cards": 0,
            "errors": [],
            "llm_calls": 0,
            "total_tokens": 0,
            "opportunities": [],
        }
        try:
            _track_usage(conn, llm, today, stats)
            scored = _score_candidates(conn, llm, stats, weights)
            stats["cards"] = sum(card["verdict"] != "drop" for card in scored)
            stats["opportunities"] = [
                {
                    key: card[key]
                    for key in ("title", "total_score", "verdict", "signal_count")
                }
                for card in sorted(
                    scored, key=lambda card: card["total_score"], reverse=True
                )
            ]
            if stats["errors"]:
                stats["status"] = "partial"
        except KeyboardInterrupt:
            stats["status"] = "failed"
            raise
        except Exception:
            stats["status"] = "failed"
            raise
        finally:
            stats["llm_token_breakdown"] = llm.token_breakdown
            store.finish_run(conn, stats["run_id"], stats["status"], stats)
        return stats


def _daily_cards(
    conn: sqlite3.Connection,
    settings: Settings,
    today: date,
    *,
    stats: dict | None = None,
) -> list[dict]:
    if not settings.digest_top_n:
        return []
    run_id = stats.get("run_id") if stats is not None else None
    history = [
        CardIdentity.from_card(card, card["signal_ids"])
        for card in store.published_cards(conn, exclude_run_id=run_id)
    ]
    cards = []
    selected = []
    history_duplicates = 0
    digest_duplicates = 0
    for card in store.digest_cards(conn, _local_start(today), -1):
        signals = cluster_signals(conn, card["cluster_id"])
        identity = CardIdentity.from_card(
            card,
            [signal["id"] for signal in signals],
            store.active_opportunity_identities(conn, card["cluster_id"]),
        )
        if any(identity.matches(old) for old in history):
            history_duplicates += 1
            continue
        if any(identity.matches(old) for old in selected):
            digest_duplicates += 1
            continue
        card["platform_counts"] = Counter(signal["platform"] for signal in signals)
        signals.sort(
            key=lambda row: (row["source_kind"] == "comment", -row["severity"])
        )
        card["evidence_urls"] = list(
            dict.fromkeys(
                url for signal in signals if (url := store.evidence_url(conn, signal))
            )
        )
        cards.append(card)
        selected.append(identity)
    if stats is not None:
        stats["history_duplicates_filtered"] = history_duplicates
        stats["digest_duplicates_filtered"] = digest_duplicates
    return cards[: settings.digest_top_n]


def _deliver(
    conn: sqlite3.Connection,
    notifier: TelegramNotifier | None,
    stats: dict,
    cards: list[dict],
) -> None:
    run_id = stats["run_id"]
    if notifier is not None and store.digest_sent(conn, run_id):
        return
    messages = [(None, render_summary(stats, cards), None)]
    messages.extend(
        (card["id"], render_card(card, rank), build_keyboard(card["cluster_id"]))
        for rank, card in enumerate(cards, 1)
    )
    if notifier is None:
        print("\n\n".join(text for _, text, _ in messages))
        return
    key = f"digest_progress:{run_id}"
    delivered = json.loads(store.get_kv(conn, key, "{}"))
    for card_id, text, keyboard in messages:
        message_key = str(card_id)
        if message_key in delivered:
            continue
        try:
            delivered[message_key] = notifier.send_html(text, keyboard)
        except TelegramError as exc:
            _issue(stats, "telegram", f"日报消息 {message_key}: {exc}")
        else:
            conn.execute("BEGIN")
            with conn:
                store.set_kv(conn, key, json.dumps(delivered))
                if card_id is not None:
                    store.record_published_card(conn, run_id, card_id)
    stats["messages_sent"] = len(delivered)
    if len(delivered) == len(messages):
        conn.execute("BEGIN")
        with conn:
            store.record_digest(
                conn,
                run_id,
                [delivered[str(card_id)] for card_id, _, _ in messages],
                [card_id for card_id, _, _ in messages if card_id is not None],
            )
            conn.execute("DELETE FROM kv WHERE key = ?", (key,))


def _ensure_gate_health(crawler: GateCrawlerClient) -> dict:
    try:
        health = crawler.health()
        if health.get("status") != "ok":
            raise GateCrawlerError("GateCrawler 未就绪")
        return health
    except GateCrawlerError as exc:
        raise GateCrawlerError(f"{exc}，请先启动 GateCrawler 服务") from exc


def _finalize(
    conn: sqlite3.Connection, settings: Settings, path: str, stats: dict
) -> None:
    try:
        stats["cleanup"] = cleanup_database(conn, settings)
    except sqlite3.Error as exc:
        _issue(stats, "cleanup", type(exc).__name__)
    if stats["status"] == "success" and stats["errors"]:
        stats["status"] = "partial"
    if path != ":memory:":
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            stats["db_size_mb"] = round(store.db_size_mb(path), 3)
        except (OSError, sqlite3.Error) as exc:
            _issue(stats, "db_size", type(exc).__name__)
            if stats["status"] == "success":
                stats["status"] = "partial"
    if stats["db_size_mb"] > settings.db_size_warn_mb:
        LOG.warning(
            "数据库体积 %.1f MB，已超过告警阈值 %s MB",
            stats["db_size_mb"],
            settings.db_size_warn_mb,
        )
    store.finish_run(conn, stats["run_id"], stats["status"], stats)
    if path != ":memory:":
        try:
            store.backup_db(conn, Path(path), stats["date"])
        except (OSError, sqlite3.Error) as exc:
            _issue(stats, "backup", type(exc).__name__)
            if stats["status"] == "success":
                stats["status"] = "partial"
            store.finish_run(conn, stats["run_id"], stats["status"], stats)


def run_pipeline(
    settings: Settings, dry_run: bool = False, limit: int | None = None
) -> dict:
    return _run_pipeline(settings, dry_run, limit)


def _run_pipeline(
    settings: Settings,
    dry_run: bool,
    limit: int | None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict:
    today = date.today()
    path = database_path(settings)
    with (
        database_run_lock(path),
        closing(store.init_db(path)) as conn,
        ExitStack() as clients,
    ):
        stats = {
            "run_id": store.start_run(conn),
            "date": today.isoformat(),
            "status": "success",
            "dry_run": dry_run,
            "queries": [],
            "items_new": 0,
            "items_dup": 0,
            "classified": 0,
            "signals": 0,
            "scored": 0,
            "cards": 0,
            "llm_calls": 0,
            "total_tokens": 0,
            "errors": [],
            "db_size_mb": 0.0,
        }
        LOG.info("运行开始 #%s", stats["run_id"])
        notifier = None
        llm = None
        try:
            if limit is not None and limit < 0:
                raise RunConfigError("--limit 须为非负整数")
            try:
                weights = configured_weights(settings.score_weights)
            except ValueError as exc:
                raise RunConfigError(str(exc)) from exc
            plan = daily_plan(conn, settings, today)[:limit]
            if not dry_run:
                if not settings.telegram_chat_id.strip():
                    raise TelegramError("请配置 TELEGRAM_CHAT_ID")
                notifier = TelegramNotifier(
                    settings.telegram_bot_token,
                    settings.telegram_chat_id,
                    proxy=settings.telegram_proxy,
                )
                clients.callback(notifier.close)
            crawler = GateCrawlerClient(
                settings.gatecrawler_base_url, transport=transport
            )
            clients.callback(crawler.close)
            llm = DeepSeekClient(
                settings.deepseek_api_key if transport is None else "",
                settings.deepseek_base_url,
                settings.deepseek_model,
                settings.max_llm_calls_per_day,
                transport=transport,
            )
            clients.callback(llm.close)
            _ensure_gate_health(crawler)
            stats["prompt_versions"] = {
                stage: load_prompt(name)
                .splitlines()[0]
                .removeprefix("<!-- ")
                .split(" ", 1)[0]
                for stage, name in PROMPTS.items()
            }
            stats["plan"] = [
                {**asdict(query), **plan_params(query.platform)} for query in plan
            ]
            store.save_run_stats(conn, stats["run_id"], stats)
            _track_usage(conn, llm, today, stats)
            _collect(conn, crawler, notifier, plan, stats)
            _analyze(conn, llm, settings, today, stats, weights)
            cards = _daily_cards(conn, settings, today, stats=stats)
            stats["cards"] = len(cards)
            _deliver(conn, notifier, stats, cards)
        except KeyboardInterrupt:
            stats["status"] = "failed"
            _issue(stats, "run", "运行已中断")
            raise
        except Exception as exc:  # noqa: BLE001 — 即使遇到意外错误，也要持久化失败状态。
            stats["status"] = "failed"
            expected = isinstance(
                exc, (GateCrawlerError, LLMError, TelegramError, RunConfigError)
            )
            message = str(exc) if expected else type(exc).__name__
            _issue(stats, "run", message)
            _remind(notifier, stats, f"❌ 本轮运行失败: {escape(message[:200])}")
        finally:
            if llm is not None:
                stats["llm_token_breakdown"] = llm.token_breakdown
            _finalize(conn, settings, path, stats)
        LOG.info(
            "运行结束 #%s %s，信号 %s，机会卡 %s，LLM %s 次",
            stats["run_id"],
            stats["status"],
            stats["signals"],
            stats["cards"],
            stats["llm_calls"],
        )
        return stats


def check_health(settings: Settings) -> dict:
    def gate() -> dict:
        with closing(GateCrawlerClient(settings.gatecrawler_base_url)) as client:
            return _ensure_gate_health(client)

    def deepseek() -> dict:
        with closing(
            DeepSeekClient(
                settings.deepseek_api_key,
                settings.deepseek_base_url,
                settings.deepseek_model,
            )
        ) as client:
            return client.health()

    def telegram() -> dict:
        if not settings.telegram_chat_id.strip():
            raise TelegramError("请配置 TELEGRAM_CHAT_ID")
        with closing(
            TelegramNotifier(
                settings.telegram_bot_token,
                settings.telegram_chat_id,
                proxy=settings.telegram_proxy,
            )
        ) as client:
            return client.health()

    checks = {}
    for name, check in (
        ("gatecrawler", gate),
        ("deepseek", deepseek),
        ("telegram", telegram),
    ):
        try:
            check()
            checks[name] = {"ok": True}
        except (GateCrawlerError, LLMError, TelegramError) as exc:
            checks[name] = {"ok": False, "error": str(exc)}
        except (ValueError, httpx.InvalidURL) as exc:
            checks[name] = {"ok": False, "error": f"配置有误：{type(exc).__name__}"}
    return checks
