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
    needs_needing_score,
    normalize_tags,
    rebuild_needs,
)
from .analyze.score import configured_weights, score_input_hash, score_need
from .config import DAILY_RUN_TIME, PROJECT_ROOT, Settings
from .digest.dedupe import classify_publish
from .digest.select import select_digest
from .evidence import PostEvidenceIndex, distinct_core_signals
from .gatecrawler import (
    GateCrawlerClient,
    GateCrawlerError,
    NeedLoginError,
    RateLimitedError,
)
from .keywords import PLATFORM_COUNTS, Query, build_daily_plan, plan_params
from .llm import DeepSeekClient, LLMBudgetError, LLMError, load_prompt
from .telegram.format import (
    build_keyboard,
    render_card,
    render_progress,
    render_summary,
)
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
    classification_limit = None
    max_calls = settings.llm_daily_limit
    if max_calls is not None:
        reserve = min(settings.digest_top_n + 1, max_calls // 3)
        classification_limit = max_calls - reserve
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
        if classification_limit is not None and llm.calls_today >= classification_limit:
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
    max_batches = None
    max_calls = settings.llm_daily_limit
    if max_calls is not None:
        remaining = max(0, max_calls - llm.calls_today)
        score_reserve = min(settings.digest_top_n, max(0, remaining - 1))
        max_batches = remaining - score_reserve
    normalize_tags(llm, conn, tags, max_batches=max_batches)
    stats.update(rebuild_needs(conn))
    _score_candidates(conn, llm, settings, stats, weights)


def _need_payload(row: dict) -> dict:
    return {
        "need_id": int(row["id"]),
        "cluster_id": int(row["cluster_id"]),
        "primary_domain": row.get("primary_domain") or "other",
        "secondary_domains": row.get("secondary_domains") or [],
        "algorithm_subtype": row.get("algorithm_subtype") or "",
        "ai_form": row.get("ai_form") or "",
        "theme": row.get("theme") or "other",
        "audience": row.get("audience") or "",
        "job": row.get("job") or "",
        "scenario": row.get("scenario") or "",
        "need_statement": row.get("need_statement") or "",
        "core_signal_count": int(row.get("c_core") or 0),
        "context_signal_count": int(row.get("c_context") or 0),
        "first_seen": row.get("c_first_seen"),
        "last_seen": row.get("c_last_seen"),
        "platforms": [],
    }


def _core_signals(conn: sqlite3.Connection, need_id: int) -> list[dict]:
    rows = store.need_evidence(conn, need_id)
    return distinct_core_signals(row for row in rows if row.get("role") == "core")


def _context_signals(conn: sqlite3.Connection, need_id: int) -> list[dict]:
    rows = store.need_evidence(conn, need_id)
    return [row for row in rows if row.get("role") == "context"]


def _score_candidates(
    conn: sqlite3.Connection,
    llm: DeepSeekClient,
    settings: Settings,
    stats: dict,
    weights: dict[str, float],
) -> list[dict]:
    stats.update(cluster_metrics(conn))
    candidates = needs_needing_score(conn, settings.min_core_signals_to_score)
    stats["score_candidates"] = len(candidates)
    LOG.info(
        "需求聚类完成，活跃 need %s，待评分 %s",
        stats.get("needs_active", 0),
        len(candidates),
    )
    scored = []
    for row in candidates:
        need = _need_payload(row)
        core = _core_signals(conn, need["need_id"])
        if len(core) < settings.min_core_signals_to_score:
            continue
        need["context_signal_ids"] = [
            signal["id"] for signal in _context_signals(conn, need["need_id"])
        ]
        need["platforms"] = sorted({signal["platform"] for signal in core})
        score_hash = score_input_hash(need, core, weights)
        prior = store.opportunity_by_need(conn, need["need_id"])
        if prior and prior["score_hash"] == score_hash:
            store.update_cluster_meta(
                conn, need["cluster_id"], updated_at=prior["created_at"]
            )
            continue
        try:
            card = score_need(llm, need, core, weights)
        except LLMBudgetError as exc:
            _issue(stats, "score", str(exc))
            break
        except LLMError as exc:
            _issue(stats, "score", f"需求 {need['need_id']}: {exc}")
            continue
        conn.execute("BEGIN")
        with conn:
            store.upsert_opportunity(
                conn, {**card, "run_id": stats["run_id"], "score_hash": score_hash}
            )
            status = "dropped" if card["verdict"] == "drop" else card["verdict"]
            store.update_cluster_meta(
                conn, need["cluster_id"], status=status, title=card["title"]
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
                settings.llm_daily_limit,
                thinking=settings.deepseek_thinking,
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
            scored = _score_candidates(conn, llm, settings, stats, weights)
            stats["cards"] = sum(card["verdict"] != "drop" for card in scored)
            stats["opportunities"] = [
                {
                    key: card[key]
                    for key in (
                        "title",
                        "total_score",
                        "verdict",
                        "signal_count",
                        "primary_domain",
                        "theme",
                    )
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


def rebuild_needs_command(settings: Settings, dry_run: bool = False) -> dict:
    """只重算 needs/clusters，不采集、不评分、不推送。"""
    path = database_path(settings)
    if dry_run:
        import shutil
        import tempfile

        with tempfile.TemporaryDirectory(prefix="ideascout-rebuild-") as directory:
            copy_path = str(Path(directory) / "preview.db")
            shutil.copy2(path, copy_path)
            with closing(store.init_db(copy_path)) as conn:
                return {"dry_run": True, **rebuild_needs(conn)}
    with database_run_lock(path), closing(store.init_db(path)) as conn:
        backup_name = f"{date.today():%Y%m%d}-{datetime.now():%H%M%S}"
        store.backup_db(conn, Path(path), backup_name)
        stats = rebuild_needs(conn)
        stats["backup"] = f"ideascout-{backup_name}.db"
        return stats


def digest_preview(settings: Settings) -> dict:
    """用当前库离线预览日报，不发送、不写推送账本。"""
    path = database_path(settings)
    with closing(store.init_db(path)) as conn:
        stats = {"run_id": None, "errors": []}
        cards, progress = _daily_cards(conn, settings, date.today(), stats=stats)
        return {
            "cards": [
                {
                    "id": card.get("id"),
                    "title": card.get("title"),
                    "score": card.get("total_score"),
                    "primary_domain": card.get("primary_domain"),
                    "algorithm_subtype": card.get("algorithm_subtype"),
                    "ai_form": card.get("ai_form"),
                    "theme": card.get("theme"),
                    "core_signal_count": card.get("core_signal_count"),
                    "context_signal_count": card.get("context_signal_count"),
                    "new_count": card.get("new_count"),
                    "new_ratio": card.get("new_ratio"),
                    "kind": card.get("kind"),
                }
                for card in cards
            ],
            "progress": [
                {
                    "need_id": item.get("need_id"),
                    "title": item.get("title"),
                    "kind": item.get("kind"),
                    "new_count": item.get("new_count"),
                    "summary": item.get("summary"),
                }
                for item in progress
            ],
            "stats": stats,
        }


def _candidate_from_card(
    conn: sqlite3.Connection,
    card: dict,
    published_cards: list[dict],
    published_updates: list[dict],
    published_evidence: set[int],
    settings: Settings,
    *,
    published_posts: PostEvidenceIndex | None = None,
) -> dict:
    need_id = card.get("need_id")
    if need_id:
        core = _core_signals(conn, int(need_id))
        context = _context_signals(conn, int(need_id))
    else:
        core = distinct_core_signals(cluster_signals(conn, card["cluster_id"]))
        context = []
    core_ids = [int(signal["id"]) for signal in core]
    candidate = {
        **card,
        "need_id": need_id,
        "core_signal_ids": core_ids,
        "core_signal_count": len(core),
        "context_signal_count": len(context),
        "core_signals": core,
        "context_signals": context,
    }
    if published_posts is None:
        published_posts = store.published_post_index(conn)
    previously_published = published_evidence | {
        signal["id"] for signal in core if published_posts.matches(signal)
    }
    decision = classify_publish(
        candidate, published_cards, published_updates, previously_published, settings
    )
    candidate.update(decision)
    return candidate


def _daily_cards(
    conn: sqlite3.Connection,
    settings: Settings,
    today: date,
    *,
    stats: dict | None = None,
) -> tuple[list[dict], list[dict]]:
    if not settings.digest_top_n:
        return [], []
    run_id = stats.get("run_id") if stats is not None else None
    published_cards = store.published_cards(conn, exclude_run_id=run_id)
    published_updates = store.published_updates(conn, exclude_run_id=run_id)
    queued_evidence = set()
    for digest in store.pending_scheduled_digests(conn):
        for card in digest["payload"]["cards"]:
            published_cards.append({**card, "card_id": card["id"]})
            queued_evidence.update(card.get("core_signal_ids") or [])
        for item in digest["payload"]["progress"]:
            published_updates.append({**item, "signal_ids": item["evidence_ids"]})
            queued_evidence.update(item["evidence_ids"])
    published_evidence = store.published_evidence_ids(conn) | queued_evidence
    published_posts = store.published_post_index(conn, queued_evidence)
    candidates = []
    history_duplicates = 0
    for card in store.digest_cards(conn, _local_start(today), -1):
        candidate = _candidate_from_card(
            conn,
            card,
            published_cards,
            published_updates,
            published_evidence,
            settings,
            published_posts=published_posts,
        )
        if candidate["kind"] == "internal":
            if candidate.get("best_old_card"):
                history_duplicates += 1
            continue
        candidates.append(candidate)

    selected = select_digest(candidates, settings)
    cards = []
    for card in selected["cards"]:
        core = card.get("core_signals") or []
        core.sort(key=lambda row: (row["source_kind"] == "comment", -row["severity"]))
        card["platform_counts"] = Counter(signal["platform"] for signal in core)
        card["evidence_urls"] = list(
            dict.fromkeys(
                url for signal in core if (url := store.evidence_url(conn, signal))
            )
        )
        cards.append(card)

    progress = []
    for item in selected["progress"]:
        core = item.get("core_signals") or []
        progress.append(
            {
                "need_id": item.get("need_id"),
                "kind": item.get("kind") or "progress",
                "title": item.get("title") or "",
                "old_score": (item.get("best_old_card") or {}).get("total_score"),
                "score": item.get("total_score"),
                "new_count": item.get("new_count") or 0,
                "summary": item.get("reason") or "",
                "evidence_ids": [signal["id"] for signal in core],
                "new_evidence_ids": item.get("new_signal_ids") or [],
            }
        )

    if stats is not None:
        stats["history_duplicates_filtered"] = history_duplicates
        stats["digest_duplicates_filtered"] = selected["stats"][
            "digest_duplicates_filtered"
        ]
        stats["recycled_evidence_cards"] = sum(
            1 for card in cards if not card.get("new_count")
        )
        stats["category_counts"] = selected["stats"]["category_counts"]
        stats["theme_counts"] = selected["stats"]["theme_counts"]
        stats["progress_items"] = len(progress)
        stats["cards"] = len(cards)
    return cards, progress


def _deliver(
    conn: sqlite3.Connection,
    notifier: TelegramNotifier | None,
    stats: dict,
    cards: list[dict],
    progress: list[dict] | None = None,
    *,
    scheduled: bool = False,
) -> None:
    progress = progress or []
    run_id = stats["run_id"]
    if notifier is not None and store.digest_sent(conn, run_id):
        return
    messages = [(None, render_summary(stats, cards, progress), None, "summary")]
    messages.extend(
        (
            card["id"],
            render_card(card, rank),
            build_keyboard(card["cluster_id"]),
            "card",
        )
        for rank, card in enumerate(cards, 1)
    )
    if progress:
        messages.append(("progress", render_progress(progress), None, "progress"))
    payload = {"messages": messages, "cards": cards, "progress": progress}
    if scheduled:
        payload["cards"] = [
            {
                "id": card["id"],
                "kind": card.get("kind"),
                "need_id": card.get("need_id"),
                "title": card["title"],
                "need_statement": card.get("need_statement"),
                "total_score": card["total_score"],
                "core_signal_ids": [signal["id"] for signal in card["core_signals"]],
                "parent_card_id": (card.get("best_old_card") or {}).get("card_id"),
            }
            for card in cards
        ]
        store.enqueue_scheduled_digest(conn, stats["date"], run_id, payload)
    elif notifier is None:
        print("\n\n".join(text for _, text, _, _ in messages))
    else:
        _send_digest(conn, notifier, stats, payload)


def _send_digest(
    conn: sqlite3.Connection,
    notifier: TelegramNotifier,
    stats: dict,
    payload: dict,
    *,
    scheduled: bool = False,
) -> bool:
    run_id = stats["run_id"]
    messages = payload["messages"]
    cards = payload["cards"]
    progress = payload["progress"]
    key = f"digest_progress:{run_id}"
    delivered = json.loads(store.get_kv(conn, key, "{}"))
    cards_by_id = {str(card["id"]): card for card in cards}
    for message_key, text, keyboard, kind in messages:
        message_key = str(message_key)
        if message_key in delivered:
            continue
        try:
            delivered[message_key] = notifier.send_html(text, keyboard)
        except TelegramError as exc:
            _issue(stats, "telegram", f"日报消息 {message_key}: {exc}")
            if scheduled:
                break
        else:
            conn.execute("BEGIN")
            with conn:
                store.set_kv(conn, key, json.dumps(delivered))
                if kind == "card":
                    card = cards_by_id[message_key]
                    core_signals = card.get("core_signals")
                    parent_card_id = (card.get("best_old_card") or {}).get("card_id")
                    if scheduled:
                        core_signals = store.signal_post_evidence(conn, card["core_signal_ids"])
                        parent_card_id = card["parent_card_id"]
                    store.record_published_card(
                        conn,
                        run_id,
                        card["id"],
                        kind=card.get("kind") or "new",
                        core_signals=core_signals,
                        parent_card_id=parent_card_id,
                    )
                elif kind == "progress":
                    for item in progress:
                        store.record_published_update(
                            conn,
                            run_id,
                            item.get("need_id"),
                            item.get("kind") or "progress",
                            item.get("title") or "",
                            item.get("summary") or "",
                            item.get("evidence_ids") or [],
                            item.get("new_evidence_ids") or [],
                            item.get("score"),
                        )
    stats["messages_sent"] = len(delivered)
    if len(delivered) != len(messages):
        return False
    conn.execute("BEGIN")
    with conn:
        update_ids = [
            row[0]
            for row in conn.execute(
                "SELECT id FROM published_updates WHERE run_id = ? ORDER BY id", (run_id,)
            )
        ]
        store.record_digest(
            conn,
            run_id,
            [delivered[str(key_)] for key_, _, _, _ in messages],
            [card["id"] for card in cards],
            update_ids,
        )
        conn.execute("DELETE FROM kv WHERE key = ?", (key,))
        if scheduled:
            conn.execute(
                "UPDATE scheduled_digests SET payload_json = NULL WHERE run_id = ?",
                (run_id,),
            )
            conn.execute(
                "UPDATE runs SET stats_json = json_set(stats_json, '$.messages_sent', ?) WHERE id = ?",
                (len(delivered), run_id),
            )
    return True


def _ensure_gate_health(crawler: GateCrawlerClient) -> dict:
    try:
        health = crawler.health()
        if health.get("status") != "ok":
            raise GateCrawlerError("GateCrawler 未就绪")
        return health
    except GateCrawlerError as exc:
        raise GateCrawlerError(f"{exc}，请先启动 GateCrawler 服务") from exc


def _telegram_notifier(settings: Settings) -> TelegramNotifier:
    if not settings.telegram_chat_id.strip():
        raise TelegramError("请配置 TELEGRAM_CHAT_ID")
    return TelegramNotifier(
        settings.telegram_bot_token,
        settings.telegram_chat_id,
        proxy=settings.telegram_proxy,
    )


def _send_pending_digests(conn: sqlite3.Connection, settings: Settings) -> bool:
    pending = store.pending_scheduled_digests(conn)
    if not pending:
        return True
    with closing(_telegram_notifier(settings)) as notifier:
        for digest in pending:
            stats = {"run_id": digest["run_id"], "errors": []}
            if not _send_digest(
                conn, notifier, stats, digest["payload"], scheduled=True
            ):
                return False
            LOG.info("%s 日报推送完成，共 %s 条消息", digest["day"], stats["messages_sent"])
    return True


def _scheduled_crawler_ready(settings: Settings) -> bool:
    with closing(GateCrawlerClient(settings.gatecrawler_base_url, timeout=6)) as crawler:
        try:
            auths = crawler.auth_status()["auths"]
        except (GateCrawlerError, KeyError):
            LOG.warning("GateCrawler 登录状态暂不可用，下次定时检查时重试")
            return False
    if any(
        auths.get(platform, {}).get("status") == "ok"
        for platform in settings.platform_list()
    ):
        return True
    LOG.warning("采集未就绪，请检查 GateCrawler 真实模式、Chrome 和平台登录态")
    return False


def run_scheduled(settings: Settings, *, now: datetime | None = None) -> bool:
    path = database_path(settings)
    if path == ":memory:":
        raise RunConfigError("定时任务需要持久化 SQLite 数据库")
    with database_run_lock(path), closing(store.init_db(path)) as conn:
        changes = conn.total_changes
        try:
            backlog_sent = _send_pending_digests(conn, settings)
            current = now or datetime.now()
            today = current.date()
            if current.time() < DAILY_RUN_TIME or store.has_scheduled_digest(
                conn, today.isoformat()
            ):
                return backlog_sent
            if not _scheduled_crawler_ready(settings):
                return False
            stats = _execute_run(conn, path, settings, today, False, None, scheduled=True)
            if stats["status"] == "failed" or not backlog_sent:
                return False
            return _send_pending_digests(conn, settings)
        finally:
            if conn.total_changes != changes:
                try:
                    store.backup_db(conn, Path(path), date.today().isoformat())
                except (OSError, sqlite3.Error) as exc:
                    LOG.warning("日报备份失败：%s", type(exc).__name__)


def _finalize(
    conn: sqlite3.Connection, settings: Settings, path: str, stats: dict, *, backup: bool = True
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
    if backup and path != ":memory:":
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
    path = database_path(settings)
    with database_run_lock(path), closing(store.init_db(path)) as conn:
        return _execute_run(
            conn, path, settings, date.today(), dry_run, limit, transport=transport
        )


def _execute_run(
    conn: sqlite3.Connection,
    path: str,
    settings: Settings,
    today: date,
    dry_run: bool,
    limit: int | None,
    *,
    transport: httpx.BaseTransport | None = None,
    scheduled: bool = False,
) -> dict:
    with ExitStack() as clients:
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
                notifier = clients.enter_context(closing(_telegram_notifier(settings)))
            crawler = GateCrawlerClient(
                settings.gatecrawler_base_url, transport=transport
            )
            clients.callback(crawler.close)
            llm = DeepSeekClient(
                settings.deepseek_api_key if transport is None else "",
                settings.deepseek_base_url,
                settings.deepseek_model,
                settings.llm_daily_limit,
                transport=transport,
                thinking=settings.deepseek_thinking,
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
            if scheduled and plan and not any(
                query["status"] == "success" for query in stats["queries"]
            ):
                raise GateCrawlerError("本轮所有采集查询均未完成，稍后重试")
            _analyze(conn, llm, settings, today, stats, weights)
            cards, progress = _daily_cards(conn, settings, today, stats=stats)
            stats["cards"] = len(cards)
            stats["progress_items"] = len(progress)
            _deliver(conn, notifier, stats, cards, progress, scheduled=scheduled)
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
            if not scheduled:
                _remind(notifier, stats, f"❌ 本轮运行失败: {escape(message[:200])}")
        finally:
            if llm is not None:
                stats["llm_token_breakdown"] = llm.token_breakdown
            _finalize(conn, settings, path, stats, backup=not scheduled)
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
        with closing(_telegram_notifier(settings)) as client:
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
