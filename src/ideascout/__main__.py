import argparse
import json
import logging
import sqlite3
from contextlib import closing
from datetime import date

from pydantic import ValidationError

from . import store
from .config import Settings
from .fixture_run import run_fixture
from .llm import LLMError
from .logging_setup import configure_logging
from .pipeline import (
    RunConfigError,
    check_health,
    cleanup_database,
    daily_plan,
    database_path,
    database_run_lock,
    digest_preview,
    rebuild_needs_command,
    run_pipeline,
    run_scheduled,
    score_existing,
)
from .telegram.notifier import TelegramError
from .telegram.poller import FeedbackPoller

LOG = logging.getLogger(__name__)


def main() -> int:
    parser = argparse.ArgumentParser(prog="ideascout")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="采集、分析并生成日报")
    run.add_argument("--dry-run", action="store_true", help="在控制台打印日报")
    run.add_argument("--limit", type=int, metavar="N", help="仅执行前 N 项查询")
    run.add_argument("--fixture", action="store_true", help="使用离线合成数据试跑")
    commands.add_parser("scheduled", help="补跑当天日报并重试待推送消息（launchd 入口）")
    commands.add_parser("plan", help="展示当日查询计划")
    commands.add_parser("bot", help="接收 Telegram 按钮反馈")
    commands.add_parser("health", help="检查三个服务的连通性")
    commands.add_parser("cleanup", help="清理旧数据并压实数据库")
    commands.add_parser("score-existing", help="对已有的待评分 need 执行 DeepSeek 评分")
    rebuild = commands.add_parser("rebuild-needs", help="重算 needs/clusters（不采集、不评分）")
    rebuild.add_argument("--dry-run", action="store_true", help="在副本上试算，不写正式库")
    commands.add_parser("digest-preview", help="用当前库离线预览日报（不发送）")
    args = parser.parse_args()
    if args.command == "run" and args.limit is not None and args.limit < 0:
        parser.error("--limit 须为非负整数")

    try:
        settings = Settings()
        configure_logging(settings.log_level)
        if args.command == "health":
            health = check_health(settings)
            print(json.dumps(health, ensure_ascii=False, indent=2))
            return int(not all(service["ok"] for service in health.values()))
        if args.command == "run":
            if args.fixture or (args.dry_run and not settings.deepseek_api_key.strip()):
                stats = run_fixture(settings, args.limit)
            else:
                stats = run_pipeline(settings, dry_run=args.dry_run, limit=args.limit)
            return int(stats["status"] == "failed")
        if args.command == "scheduled":
            return int(not run_scheduled(settings))
        if args.command == "score-existing":
            stats = score_existing(settings)
            print(json.dumps(stats, ensure_ascii=False, indent=2))
            return int(stats["status"] != "success")
        if args.command == "rebuild-needs":
            stats = rebuild_needs_command(settings, dry_run=args.dry_run)
            print(json.dumps(stats, ensure_ascii=False, indent=2))
            return 0
        if args.command == "digest-preview":
            stats = digest_preview(settings)
            print(json.dumps(stats, ensure_ascii=False, indent=2))
            return 0

        path = database_path(settings)
        if args.command == "cleanup":
            with database_run_lock(path), closing(store.init_db(path)) as conn:
                before = store.db_size_mb(path)
                stats = cleanup_database(conn, settings, manual=True)
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                after = store.db_size_mb(path)
            print(f"清理前 {before:.2f} MB，清理后 {after:.2f} MB")
            print(json.dumps(stats, ensure_ascii=False))
        elif args.command == "plan":
            with closing(store.init_db(path)) as conn:
                plan = daily_plan(conn, settings, date.today())
            print(f"{date.today()} · 共 {len(plan)} 项查询")
            for query in plan:
                print(f"{query.platform}\t{query.keyword}\t{query.category}")
        else:
            if not settings.telegram_chat_id.strip():
                raise TelegramError("请配置 TELEGRAM_CHAT_ID")
            with (
                closing(store.init_db(path)) as conn,
                closing(
                    FeedbackPoller(
                        settings.telegram_bot_token,
                        conn,
                        settings.telegram_chat_id,
                        proxy=settings.telegram_proxy,
                    )
                ) as poller,
            ):
                poller.run_forever()
    except (
        RuntimeError,
        TelegramError,
        LLMError,
        RunConfigError,
        ValidationError,
    ) as exc:
        LOG.error("%s", exc)
        return 1
    except (OSError, sqlite3.Error, ValueError) as exc:
        LOG.error("运行失败：%s", type(exc).__name__)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
