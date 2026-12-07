import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from .evidence import PostEvidenceIndex, post_text_fingerprint

POST_EVIDENCE_COLUMNS = """
    r.platform,r.post_text_fingerprint,r.title,r.content,
    CASE WHEN r.item_type='post' AND json_valid(r.raw_json) THEN
        CASE WHEN r.platform='dy' THEN COALESCE(
            NULLIF(json_extract(r.raw_json,'$.author.sec_uid'),''),
            NULLIF(json_extract(r.raw_json,'$.author.uid'),'')
        )
        ELSE NULLIF(json_extract(r.raw_json,'$.creator_hash'),'')
        END
    END AS post_author_id
"""

SCHEMA = """
-- 元信息
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- 原始数据(去重入库)
CREATE TABLE IF NOT EXISTS raw_items (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  fingerprint      TEXT NOT NULL UNIQUE,          -- sha256(platform:item_id)
  platform         TEXT NOT NULL,
  platform_item_id TEXT NOT NULL,
  item_type        TEXT NOT NULL,                 -- post | comment
  url              TEXT NOT NULL DEFAULT '',
  author_name      TEXT NOT NULL DEFAULT '',
  title            TEXT NOT NULL DEFAULT '',
  content          TEXT NOT NULL DEFAULT '',
  metrics_json     TEXT NOT NULL DEFAULT '{}',
  published_at     TEXT,                          -- ISO8601 或 NULL
  parent_id        TEXT,                          -- 评论所属内容 id
  raw_json         TEXT NOT NULL DEFAULT '{}',    -- 平台原始 JSON
  fetched_at       TEXT NOT NULL,                 -- ISO8601
  source_query     TEXT NOT NULL DEFAULT ''       -- "platform:keyword"
);

-- 信号(分类结果)
CREATE TABLE IF NOT EXISTS signals (
  id                    INTEGER PRIMARY KEY AUTOINCREMENT,
  raw_item_id           INTEGER NOT NULL UNIQUE REFERENCES raw_items(id),
  source_kind           TEXT NOT NULL,            -- post | comment
  is_relevant           INTEGER NOT NULL DEFAULT 0,
  categories_json       TEXT NOT NULL DEFAULT '[]',
  problem               TEXT NOT NULL DEFAULT '',
  scenario              TEXT NOT NULL DEFAULT '',
  target_user           TEXT NOT NULL DEFAULT '',
  current_solutions_json TEXT NOT NULL DEFAULT '[]',
  pain_evidence         TEXT NOT NULL DEFAULT '',
  severity              INTEGER NOT NULL DEFAULT 1,
  tags_json             TEXT NOT NULL DEFAULT '[]',
  is_major_app_complaint INTEGER NOT NULL DEFAULT 0,
  major_app             TEXT,
  cluster_id            INTEGER,
  status                TEXT NOT NULL DEFAULT 'analyzed',  -- analyzed|failed|pending
  analyzed_at           TEXT
);

-- 标签规范化映射
CREATE TABLE IF NOT EXISTS tag_map (
  raw_tag       TEXT PRIMARY KEY,
  canonical_tag TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

-- 聚类(同一产品问题的信号集合)
CREATE TABLE IF NOT EXISTS clusters (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  cluster_key    TEXT NOT NULL UNIQUE,            -- 规范化标签排序后以 "|" 拼接
  categories_json TEXT NOT NULL DEFAULT '[]',
  signal_count   INTEGER NOT NULL DEFAULT 0,
  platform_count INTEGER NOT NULL DEFAULT 0,
  first_seen     TEXT,
  last_seen      TEXT,
  title          TEXT NOT NULL DEFAULT '',
  status         TEXT NOT NULL DEFAULT 'new',     -- new|watch|promising|dropped
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL
);

-- 机会卡(评分结果;同一 cluster 可多次评分,保留最近)
CREATE TABLE IF NOT EXISTS opportunities (
  id                     INTEGER PRIMARY KEY AUTOINCREMENT,
  cluster_id             INTEGER NOT NULL REFERENCES clusters(id),
  run_id                 INTEGER,
  title                  TEXT NOT NULL,
  one_liner              TEXT NOT NULL DEFAULT '',
  target_user            TEXT NOT NULL DEFAULT '',
  monetization_hypothesis TEXT NOT NULL DEFAULT '',
  why_now                TEXT NOT NULL DEFAULT '',
  risks_json             TEXT NOT NULL DEFAULT '[]',
  demand_strength        INTEGER,
  pain_severity          INTEGER,
  solo_feasibility       INTEGER,
  whitespace             INTEGER,
  monetization           INTEGER,
  evidence_quality       INTEGER,
  total_score            INTEGER NOT NULL DEFAULT 0,
  verdict                TEXT NOT NULL DEFAULT 'watch',   -- drop|watch|promising
  reasoning              TEXT NOT NULL DEFAULT '',
  category_json          TEXT NOT NULL DEFAULT '[]',
  platforms_json         TEXT NOT NULL DEFAULT '[]',
  signal_count           INTEGER NOT NULL DEFAULT 0,
  score_hash             TEXT NOT NULL DEFAULT '',        -- 评分内容哈希,未变化则跳过
  created_at             TEXT NOT NULL
);

-- 用户反馈
CREATE TABLE IF NOT EXISTS feedback (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  cluster_id INTEGER NOT NULL,
  action     TEXT NOT NULL,              -- like|skip|later
  message_id INTEGER,
  created_at TEXT NOT NULL
);

-- 推送记录(幂等:同一 run 不重复推送)
CREATE TABLE IF NOT EXISTS digests (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id           INTEGER NOT NULL,
  sent_at          TEXT NOT NULL,
  message_ids_json TEXT NOT NULL DEFAULT '[]',
  card_ids_json    TEXT NOT NULL DEFAULT '[]'
);

-- 已成功推送的机会卡快照，保留用于跨日报判重。
CREATE TABLE IF NOT EXISTS published_cards (
  card_id         INTEGER PRIMARY KEY,
  run_id          INTEGER NOT NULL,
  cluster_id      INTEGER NOT NULL,
  title           TEXT NOT NULL,
  one_liner       TEXT NOT NULL,
  signal_ids_json TEXT NOT NULL,
  sent_at         TEXT NOT NULL
);

-- 长期产品机会身份与阶段性聚类、评分版本的映射。
CREATE TABLE IF NOT EXISTS opportunity_identities (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  anchor_signal_id INTEGER UNIQUE REFERENCES signals(id),
  audience         TEXT NOT NULL DEFAULT '',
  intent           TEXT NOT NULL DEFAULT '',
  created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cluster_identities (
  cluster_id  INTEGER PRIMARY KEY REFERENCES clusters(id) ON DELETE CASCADE,
  identity_id INTEGER NOT NULL REFERENCES opportunity_identities(id)
);

CREATE TABLE IF NOT EXISTS card_identities (
  card_id     INTEGER PRIMARY KEY,
  identity_id INTEGER NOT NULL REFERENCES opportunity_identities(id)
);

-- 运行记录
CREATE TABLE IF NOT EXISTS runs (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at  TEXT NOT NULL,
  finished_at TEXT,
  status      TEXT NOT NULL DEFAULT 'running',  -- running|success|partial|failed
  stats_json  TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS scheduled_digests (
  day          TEXT PRIMARY KEY,
  run_id       INTEGER NOT NULL UNIQUE REFERENCES runs(id) ON DELETE CASCADE,
  payload_json TEXT  -- Empty after Telegram confirms all messages.
);

-- 键值(Telegram offset 等)
CREATE TABLE IF NOT EXISTS kv (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- 索引
CREATE INDEX IF NOT EXISTS idx_raw_platform        ON raw_items(platform);
CREATE INDEX IF NOT EXISTS idx_raw_fetched         ON raw_items(fetched_at);
CREATE INDEX IF NOT EXISTS idx_signals_cluster     ON signals(cluster_id);
CREATE INDEX IF NOT EXISTS idx_signals_status      ON signals(status);
CREATE INDEX IF NOT EXISTS idx_opp_cluster         ON opportunities(cluster_id);
CREATE INDEX IF NOT EXISTS idx_opp_score           ON opportunities(total_score DESC);
CREATE INDEX IF NOT EXISTS idx_feedback_cluster    ON feedback(cluster_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_digest_run ON digests(run_id);
"""

SIGNAL_FIELDS = (
    "is_relevant",
    "categories_json",
    "opportunity_type",
    "secondary_types_json",
    "primary_domain",
    "secondary_domains_json",
    "algorithm_subtype",
    "ai_form",
    "theme",
    "job",
    "need_statement",
    "category_reason",
    "problem",
    "scenario",
    "target_user",
    "current_solutions_json",
    "pain_evidence",
    "severity",
    "tags_json",
    "is_major_app_complaint",
    "major_app",
    "status",
    "analyzed_at",
)
OPPORTUNITY_FIELDS = (
    "cluster_id",
    "need_id",
    "run_id",
    "title",
    "one_liner",
    "target_user",
    "monetization_hypothesis",
    "why_now",
    "risks_json",
    "solution_form",
    "demand_strength",
    "pain_severity",
    "solo_feasibility",
    "whitespace",
    "monetization",
    "evidence_quality",
    "total_score",
    "verdict",
    "reasoning",
    "category_json",
    "primary_domain",
    "secondary_domains_json",
    "algorithm_subtype",
    "ai_form",
    "theme",
    "need_statement",
    "platforms_json",
    "signal_count",
    "core_signal_ids_json",
    "context_signal_ids_json",
    "core_signal_count",
    "context_signal_count",
    "score_hash",
    "created_at",
)


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def _row(row: sqlite3.Row) -> dict:
    columns = row.keys()
    return {
        (key.removesuffix("_json") if key.endswith("_json") else key): (
            json.loads(row[key]) if key.endswith("_json") else row[key]
        )
        for key in columns
    }


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict]:
    return [_row(row) for row in conn.execute(sql, params)]


def _values(fields: tuple[str, ...], payload: dict) -> dict:
    values = {}
    for field in fields:
        if field.endswith("_json") and field.removesuffix("_json") in payload:
            values[field] = _json(payload[field.removesuffix("_json")])
        elif field in payload:
            values[field] = payload[field]
    return values


def init_db(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        conn.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', '1')")
        _migrate_published_cards(conn)
        _migrate_opportunity_identities(conn)
        _migrate_v4(conn)
        _migrate_v5(conn)
        _backfill_opportunity_profiles(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def get_kv(conn: sqlite3.Connection, key: str, default=None) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_kv(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """INSERT INTO kv(key, value) VALUES (?, ?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
        (key, value),
    )


def insert_raw_item(conn: sqlite3.Connection, item: dict) -> int | None:
    item_id = item.get("platform_item_id", item.get("id"))
    platform = item["platform"]
    if item_id is None or str(item_id).strip() == "" or not platform:
        raise ValueError("原始条目缺少平台或 ID")
    if item["item_type"] not in {"post", "comment"}:
        raise ValueError("原始条目类型有误")
    fingerprint = sha256(f"{platform}:{item_id}".encode()).hexdigest()
    author = item.get("author") or {}
    title, content = item.get("title") or "", item.get("content") or ""
    text_fingerprint = (
        post_text_fingerprint(title, content) if item["item_type"] == "post" else ""
    )
    values = (
        fingerprint,
        platform,
        str(item_id),
        item["item_type"],
        item.get("url") or "",
        item.get("author_name") or author.get("name") or "",
        title,
        content,
        _json(item.get("metrics") or {}),
        item.get("published_at"),
        item.get("parent_id"),
        _json(item.get("raw") or {}),
        item.get("fetched_at") or utc_now(),
        item.get("source_query") or "",
        text_fingerprint,
    )
    cursor = conn.execute(
        """INSERT OR IGNORE INTO raw_items(
               fingerprint, platform, platform_item_id, item_type, url, author_name, title,
               content, metrics_json, published_at, parent_id, raw_json, fetched_at,
               source_query, post_text_fingerprint
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        values,
    )
    return cursor.lastrowid if cursor.rowcount else None


def raw_items_since(conn: sqlite3.Connection, since_iso: str) -> list[dict]:
    return _rows(
        conn, "SELECT * FROM raw_items WHERE fetched_at >= ? ORDER BY id", (since_iso,)
    )


def upsert_signal(conn: sqlite3.Connection, raw_item_id: int, payload: dict) -> int:
    values = _values(SIGNAL_FIELDS, payload)
    item = conn.execute(
        "SELECT item_type FROM raw_items WHERE id = ?", (raw_item_id,)
    ).fetchone()
    values["raw_item_id"] = raw_item_id
    values["source_kind"] = payload.get("source_kind") or (item and item["item_type"])
    if "relevant" in payload:
        values["is_relevant"] = payload["relevant"]
    fields = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    updates = ", ".join(
        f"{field}=excluded.{field}" for field in values if field != "raw_item_id"
    )
    return conn.execute(
        f"""INSERT INTO signals({fields}) VALUES ({placeholders})
            ON CONFLICT(raw_item_id) DO UPDATE SET {updates} RETURNING id""",
        tuple(values.values()),
    ).fetchone()["id"]


def signals_without_cluster(conn: sqlite3.Connection) -> list[dict]:
    return _rows(
        conn,
        """
        SELECT s.*, r.platform, r.fetched_at, r.published_at, r.url
        FROM signals AS s JOIN raw_items AS r ON r.id = s.raw_item_id
        WHERE s.cluster_id IS NULL AND s.is_relevant = 1 AND s.status = 'analyzed'
        ORDER BY s.id
    """,
    )


def analyzed_signals(conn: sqlite3.Connection) -> list[dict]:
    return _rows(
        conn,
        f"""
        SELECT s.*, r.fetched_at, {POST_EVIDENCE_COLUMNS}
        FROM signals AS s JOIN raw_items AS r ON r.id = s.raw_item_id
        WHERE s.is_relevant = 1 AND s.status = 'analyzed'
        ORDER BY s.id
        """,
    )


def update_signal_cluster(
    conn: sqlite3.Connection, signal_id: int, cluster_id: int
) -> None:
    conn.execute(
        "UPDATE signals SET cluster_id = ? WHERE id = ?", (cluster_id, signal_id)
    )


def pending_signals(conn: sqlite3.Connection) -> list[dict]:
    return _rows(
        conn, "SELECT * FROM signals WHERE status IN ('failed', 'pending') ORDER BY id"
    )


def upsert_cluster(
    conn: sqlite3.Connection,
    cluster_key: str,
    categories: list[str],
    signal_count: int,
    platform_count: int,
    first_seen: str | None,
    last_seen: str | None,
) -> int:
    now = utc_now()
    return conn.execute(
        """INSERT INTO clusters(cluster_key, categories_json, signal_count, platform_count,
                                first_seen, last_seen, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(cluster_key) DO UPDATE SET
               categories_json=excluded.categories_json, signal_count=excluded.signal_count,
               platform_count=excluded.platform_count, first_seen=excluded.first_seen,
               last_seen=excluded.last_seen, updated_at=excluded.updated_at
           RETURNING id""",
        (
            cluster_key,
            _json(categories),
            signal_count,
            platform_count,
            first_seen,
            last_seen,
            now,
            now,
        ),
    ).fetchone()["id"]


def clusters_needing_score(
    conn: sqlite3.Connection, min_signals: int = 2
) -> list[dict]:
    return _rows(
        conn,
        """
        SELECT c.* FROM clusters AS c
        LEFT JOIN opportunities AS o ON o.id = (
            SELECT id FROM opportunities WHERE cluster_id = c.id ORDER BY id DESC LIMIT 1
        )
        WHERE c.signal_count >= ? AND c.platform_count >= 1
          AND (o.id IS NULL OR c.signal_count != o.signal_count OR c.updated_at > o.created_at)
        ORDER BY c.platform_count DESC, c.signal_count DESC, c.id
    """,
        (min_signals,),
    )


def update_cluster_meta(conn: sqlite3.Connection, cluster_id: int, **fields) -> None:
    allowed = {"title", "status", "updated_at"}
    if fields.keys() - allowed:
        raise ValueError("未知聚类元数据字段")
    if fields:
        assignments = ", ".join(f"{field}=?" for field in fields)
        conn.execute(
            f"UPDATE clusters SET {assignments} WHERE id = ?",
            (*fields.values(), cluster_id),
        )


def upsert_opportunity(conn: sqlite3.Connection, payload: dict) -> int:
    values = _values(OPPORTUNITY_FIELDS, {"created_at": utc_now(), **payload})
    fields = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    cursor = conn.execute(
        f"INSERT INTO opportunities({fields}) VALUES ({placeholders})",
        tuple(values.values()),
    )
    card_id = cursor.lastrowid
    conn.execute(
        """INSERT INTO card_identities(card_id, identity_id)
           SELECT ?,identity_id FROM cluster_identities WHERE cluster_id=?""",
        (card_id, payload["cluster_id"]),
    )
    return card_id


def latest_opportunities(
    conn: sqlite3.Connection,
    limit: int = 10,
    since_iso: str | None = None,
) -> list[dict]:
    return _rows(
        conn,
        """
        SELECT o.* FROM opportunities AS o
        WHERE o.id = (SELECT MAX(id) FROM opportunities WHERE cluster_id = o.cluster_id)
          AND (? IS NULL OR o.created_at >= ?)
        ORDER BY o.total_score DESC, o.id DESC LIMIT ?
    """,
        (since_iso, since_iso, limit),
    )


def opportunity_by_cluster(conn: sqlite3.Connection, cluster_id: int) -> dict | None:
    rows = _rows(
        conn,
        "SELECT * FROM opportunities WHERE cluster_id = ? ORDER BY id DESC LIMIT 1",
        (cluster_id,),
    )
    return rows[0] if rows else None


def add_feedback(
    conn: sqlite3.Connection,
    cluster_id: int,
    action: str,
    message_id: int | None = None,
    need_id: int | None = None,
) -> None:
    if action not in {"like", "skip", "later"}:
        raise ValueError("未知反馈操作")
    conn.execute(
        """INSERT INTO feedback(cluster_id, need_id, action, message_id, created_at)
           VALUES (?, ?, ?, ?, ?)""",
        (cluster_id, need_id, action, message_id, utc_now()),
    )


def feedback_summary(conn: sqlite3.Connection, days: int = 30) -> dict:
    before = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    summary = dict.fromkeys(("like", "skip", "later"), 0)
    summary.update(
        conn.execute(
            "SELECT action, COUNT(*) FROM feedback WHERE created_at >= ? GROUP BY action",
            (before,),
        )
    )
    return summary


def start_run(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "INSERT INTO runs(started_at) VALUES (?)", (utc_now(),)
    ).lastrowid


def finish_run(conn: sqlite3.Connection, run_id: int, status: str, stats: dict) -> None:
    conn.execute(
        "UPDATE runs SET finished_at = ?, status = ?, stats_json = ? WHERE id = ?",
        (utc_now(), status, _json(stats), run_id),
    )


def enqueue_scheduled_digest(
    conn: sqlite3.Connection, day: str, run_id: int, payload: dict
) -> None:
    conn.execute(
        "INSERT INTO scheduled_digests VALUES (?, ?, ?)",
        (day, run_id, _json(payload)),
    )


def pending_scheduled_digests(conn: sqlite3.Connection) -> list[dict]:
    return _rows(
        conn,
        "SELECT * FROM scheduled_digests WHERE payload_json IS NOT NULL ORDER BY day",
    )


def has_scheduled_digest(conn: sqlite3.Connection, day: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM scheduled_digests WHERE day = ?", (day,)
    ).fetchone() is not None


def record_digest(
    conn: sqlite3.Connection,
    run_id: int,
    message_ids: list[int],
    card_ids: list[int],
    update_ids: list[int] | None = None,
) -> None:
    conn.execute(
        """INSERT INTO digests(run_id, sent_at, message_ids_json, card_ids_json,
                               update_ids_json)
           VALUES (?, ?, ?, ?, ?) ON CONFLICT(run_id) DO NOTHING""",
        (
            run_id,
            utc_now(),
            _json(message_ids),
            _json(card_ids),
            _json(update_ids or []),
        ),
    )


def _record_legacy_published_card(
    conn: sqlite3.Connection,
    run_id: int,
    card_id: int,
    sent_at: str | None = None,
) -> None:
    """v1/v2 迁移期用；只写旧列，v4 迁移会再回填 need/证据。"""
    conn.execute(
        """
        INSERT INTO published_cards(card_id, run_id, cluster_id, title, one_liner, signal_ids_json, sent_at)
        SELECT o.id, ?, o.cluster_id, o.title, o.one_liner, (
            SELECT json_group_array(id) FROM signals WHERE cluster_id = o.cluster_id
        ), ?
        FROM opportunities AS o WHERE o.id = ?
        ON CONFLICT(card_id) DO NOTHING
        """,
        (run_id, sent_at or utc_now(), card_id),
    )


def record_published_card(
    conn: sqlite3.Connection,
    run_id: int,
    card_id: int,
    sent_at: str | None = None,
    *,
    kind: str = "new",
    parent_card_id: int | None = None,
    core_signals: list[dict] | None = None,
) -> None:
    row = conn.execute(
        """SELECT o.*,c.need_id FROM opportunities AS o
           JOIN clusters AS c ON c.id=o.cluster_id WHERE o.id=?""",
        (card_id,),
    ).fetchone()
    if row is None:
        return
    if core_signals is None:
        core_ids = json.loads(row["core_signal_ids_json"] or "[]") or [
            item[0]
            for item in conn.execute(
                "SELECT id FROM signals WHERE cluster_id=?", (row["cluster_id"],)
            )
        ]
    else:
        core_ids = [signal["id"] for signal in core_signals]
    published = published_evidence_ids(conn)
    if core_signals:
        published_posts = published_post_index(conn)
        published.update(
            signal["id"] for signal in core_signals
            if published_posts.matches(signal)
        )
    novel_ids = [signal_id for signal_id in core_ids if signal_id not in published]
    conn.execute(
        """INSERT INTO published_cards(
               card_id, run_id, cluster_id, need_id, title, one_liner,
               signal_ids_json, core_signal_ids_json, novel_signal_ids_json,
               primary_domain, theme, kind, parent_card_id, sent_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(card_id) DO NOTHING""",
        (
            card_id,
            run_id,
            row["cluster_id"],
            row["need_id"],
            row["title"],
            row["one_liner"],
            _json(core_ids),
            _json(core_ids),
            _json(novel_ids),
            row["primary_domain"] or "other",
            row["theme"] or "other",
            kind,
            parent_card_id,
            sent_at or utc_now(),
        ),
    )
    for signal_id in core_ids:
        conn.execute(
            """INSERT OR IGNORE INTO published_evidence(
                   signal_id, first_card_id, first_sent_at) VALUES (?,?,?)""",
            (signal_id, card_id, sent_at or utc_now()),
        )


def record_published_update(
    conn: sqlite3.Connection,
    run_id: int,
    need_id: int | None,
    kind: str,
    title: str,
    summary: str,
    evidence_ids: list[int],
    new_evidence_ids: list[int],
    score: int | None = None,
    sent_at: str | None = None,
) -> int:
    update_id = conn.execute(
        """INSERT INTO published_updates(
               run_id, need_id, kind, title, summary, evidence_ids_json,
               new_evidence_ids_json, score, sent_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            run_id,
            need_id,
            kind,
            title,
            summary,
            _json(evidence_ids),
            _json(new_evidence_ids),
            score,
            sent_at or utc_now(),
        ),
    ).lastrowid
    for signal_id in evidence_ids:
        conn.execute(
            """INSERT OR IGNORE INTO published_evidence(
                   signal_id, first_update_id, first_sent_at) VALUES (?,?,?)""",
            (signal_id, update_id, sent_at or utc_now()),
        )
    return update_id


def _migrate_published_cards(conn: sqlite3.Connection) -> None:
    def needed() -> bool:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        return int(row["value"]) < 2

    if not needed():
        return
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        if not needed():
            return
        for row in conn.execute("""
            SELECT d.run_id, d.sent_at, card.value AS card_id
            FROM digests AS d, json_each(d.card_ids_json) AS card
            WHERE card.type = 'integer'
            ORDER BY d.sent_at, d.id
        """):
            _record_legacy_published_card(conn, row["run_id"], row["card_id"], row["sent_at"])
        for row in conn.execute(
            "SELECT key,value FROM kv WHERE key GLOB 'digest_progress:*'"
        ):
            run_id = row["key"].removeprefix("digest_progress:")
            if run_id.isascii() and run_id.isdecimal():
                for card_id in json.loads(row["value"]):
                    if card_id.isascii() and card_id.isdecimal():
                        _record_legacy_published_card(conn, int(run_id), int(card_id))
        conn.execute("UPDATE meta SET value='2' WHERE key='schema_version'")


def published_cards(
    conn: sqlite3.Connection, exclude_run_id: int | None = None
) -> list[dict]:
    return _rows(
        conn,
        """
        SELECT p.*,i.id AS opportunity_identity_id,i.audience AS opportunity_audience,
               i.intent AS opportunity_intent
        FROM published_cards AS p
        LEFT JOIN card_identities AS ci ON ci.card_id=p.card_id
        LEFT JOIN opportunity_identities AS i ON i.id=ci.identity_id
        WHERE ? IS NULL OR p.run_id <> ?
        """,
        (exclude_run_id, exclude_run_id),
    )


def upsert_opportunity_identity(
    conn: sqlite3.Connection,
    anchor_signal_id: int | None,
    audience: str = "",
    intent: str = "",
) -> int:
    return conn.execute(
        """
        INSERT INTO opportunity_identities(anchor_signal_id,audience,intent,created_at)
        VALUES (?,?,?,?)
        ON CONFLICT(anchor_signal_id) DO UPDATE SET
          audience=COALESCE(NULLIF(opportunity_identities.audience,''),excluded.audience),
          intent=COALESCE(NULLIF(opportunity_identities.intent,''),excluded.intent)
        RETURNING id
        """,
        (anchor_signal_id, audience, intent, utc_now()),
    ).fetchone()["id"]


def set_cluster_identity(
    conn: sqlite3.Connection, cluster_id: int, identity_id: int | None
) -> None:
    if identity_id is None:
        conn.execute("DELETE FROM cluster_identities WHERE cluster_id=?", (cluster_id,))
        return
    conn.execute(
        """INSERT INTO cluster_identities(cluster_id,identity_id) VALUES (?,?)
           ON CONFLICT(cluster_id) DO UPDATE SET identity_id=excluded.identity_id
           WHERE cluster_identities.identity_id <> excluded.identity_id""",
        (cluster_id, identity_id),
    )


def active_opportunity_identities(
    conn: sqlite3.Connection, cluster_id: int
) -> set[int]:
    """重建时一簇可覆盖多个已有身份，拆开后各身份回到自己的锚点。"""
    return {
        row[0]
        for row in conn.execute(
            """
            WITH active AS (
                SELECT i.* FROM cluster_identities AS c
                JOIN opportunity_identities AS i ON i.id=c.identity_id
                WHERE c.cluster_id=?
            )
            SELECT i.id FROM signals AS s
            JOIN opportunity_identities AS i ON i.anchor_signal_id=s.id
            WHERE s.cluster_id=?
              AND NOT EXISTS (
                  SELECT 1 FROM active AS a
                  WHERE (a.audience<>'' AND i.audience<>'' AND a.audience<>i.audience)
                     OR (a.intent<>'' AND i.intent<>'' AND a.intent<>i.intent)
              )
            UNION SELECT id FROM active
            """,
            (cluster_id, cluster_id),
        )
    }


def _migrate_opportunity_identities(conn: sqlite3.Connection) -> None:
    def needed() -> bool:
        return (
            conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()[0]
            == "2"
        )

    if not needed():
        return
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        if not needed():
            return
        rows = conn.execute("""
            SELECT c.id,c.cluster_key,ci.identity_id,
              (SELECT MIN(id) FROM signals WHERE cluster_id=c.id) AS first_signal
            FROM clusters AS c LEFT JOIN cluster_identities AS ci ON ci.cluster_id=c.id
            WHERE c.id IN (SELECT cluster_id FROM opportunities UNION SELECT cluster_id FROM published_cards)
            ORDER BY c.id
        """).fetchall()
        for row in rows:
            cluster_id, key, current, anchor = row
            if current is None:
                prefix, _, hint = key.partition(":")
                if prefix == "overlap" and hint.isascii() and hint.isdecimal():
                    original = conn.execute(
                        "SELECT id FROM signals WHERE id=?", (int(hint),)
                    ).fetchone()
                    if original:
                        anchor = original[0]
                current = upsert_opportunity_identity(conn, anchor)
                set_cluster_identity(conn, cluster_id, current)
            conn.execute(
                """INSERT OR IGNORE INTO card_identities
                   SELECT id,? FROM opportunities WHERE cluster_id=?
                   UNION SELECT card_id,? FROM published_cards WHERE cluster_id=?""",
                (current, cluster_id, current, cluster_id),
            )
        conn.execute("UPDATE meta SET value='3' WHERE key='schema_version'")


V4_TABLES = """
CREATE TABLE IF NOT EXISTS needs (
  id                    INTEGER PRIMARY KEY AUTOINCREMENT,
  status                TEXT NOT NULL DEFAULT 'active',
  primary_domain        TEXT NOT NULL DEFAULT 'other',
  secondary_domains_json TEXT NOT NULL DEFAULT '[]',
  algorithm_subtype     TEXT NOT NULL DEFAULT '',
  ai_form               TEXT NOT NULL DEFAULT '',
  theme                 TEXT NOT NULL DEFAULT 'other',
  audience              TEXT NOT NULL DEFAULT '',
  job                   TEXT NOT NULL DEFAULT '',
  scenario              TEXT NOT NULL DEFAULT '',
  need_statement        TEXT NOT NULL DEFAULT '',
  parent_need_id        INTEGER REFERENCES needs(id),
  relation              TEXT NOT NULL DEFAULT '',
  first_seen            TEXT,
  last_seen             TEXT,
  core_signal_count     INTEGER NOT NULL DEFAULT 0,
  context_signal_count  INTEGER NOT NULL DEFAULT 0,
  created_at            TEXT NOT NULL,
  updated_at            TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS need_evidence (
  need_id    INTEGER NOT NULL REFERENCES needs(id),
  signal_id  INTEGER NOT NULL REFERENCES signals(id),
  role       TEXT NOT NULL DEFAULT 'core',
  first_seen TEXT,
  last_seen  TEXT,
  PRIMARY KEY (need_id, signal_id)
);
CREATE TABLE IF NOT EXISTS need_lineage (
  child_need_id  INTEGER NOT NULL REFERENCES needs(id),
  parent_need_id INTEGER NOT NULL REFERENCES needs(id),
  relation       TEXT NOT NULL DEFAULT 'split',
  created_at     TEXT NOT NULL,
  PRIMARY KEY (child_need_id, parent_need_id, relation)
);
CREATE TABLE IF NOT EXISTS published_updates (
  id                    INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id                INTEGER NOT NULL,
  need_id               INTEGER REFERENCES needs(id),
  kind                  TEXT NOT NULL DEFAULT 'progress',
  title                 TEXT NOT NULL,
  summary               TEXT NOT NULL DEFAULT '',
  evidence_ids_json     TEXT NOT NULL DEFAULT '[]',
  new_evidence_ids_json TEXT NOT NULL DEFAULT '[]',
  score                 INTEGER,
  sent_at               TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS published_evidence (
  signal_id       INTEGER PRIMARY KEY REFERENCES signals(id),
  first_card_id   INTEGER,
  first_update_id INTEGER,
  first_sent_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_needs_domain ON needs(primary_domain, theme);
CREATE INDEX IF NOT EXISTS idx_needs_status ON needs(status);
CREATE INDEX IF NOT EXISTS idx_need_evidence_signal ON need_evidence(signal_id);
CREATE INDEX IF NOT EXISTS idx_clusters_need ON clusters(need_id);
CREATE INDEX IF NOT EXISTS idx_opp_need ON opportunities(need_id);
CREATE INDEX IF NOT EXISTS idx_published_need ON published_cards(need_id);
CREATE INDEX IF NOT EXISTS idx_signals_domain ON signals(primary_domain, theme);
"""


def _ensure_column(
    conn: sqlite3.Connection, table: str, column: str, definition: str
) -> None:
    columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _legacy_profile(values: list[dict]) -> dict:
    def mode(values_: list[str], default: str) -> str:
        counts: dict[str, int] = {}
        for value in values_:
            if value:
                counts[value] = counts.get(value, 0) + 1
        return max(counts, key=counts.get) if counts else default

    def longest(values_: list[str]) -> str:
        return max(values_, key=len) if values_ else ""

    domains = [value.get("primary_domain") or "other" for value in values]
    themes = [value.get("theme") or "other" for value in values]
    audience = longest([value.get("target_user") or "" for value in values])
    job = longest([value.get("problem") or "" for value in values])
    scenario = longest([value.get("scenario") or "" for value in values])
    statement = "，".join(part for part in (audience, job, scenario) if part)[:60]
    times = [value.get("fetched_at") for value in values if value.get("fetched_at")]
    return {
        "primary_domain": mode(domains, "other"),
        "secondary_domains": [],
        "algorithm_subtype": mode(
            [value.get("algorithm_subtype") or "" for value in values], ""
        ),
        "ai_form": mode([value.get("ai_form") or "" for value in values], ""),
        "theme": mode(themes, "other"),
        "audience": audience,
        "job": job,
        "scenario": scenario,
        "need_statement": statement,
        "first_seen": min(times) if times else None,
        "last_seen": max(times) if times else None,
    }


def _migrate_v4(conn: sqlite3.Connection) -> None:
    def needed() -> bool:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return int(row["value"]) < 4

    if not needed():
        return
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        if not needed():
            return
        for table, columns in {
            "signals": {
                "opportunity_type": "TEXT NOT NULL DEFAULT ''",
                "secondary_types_json": "TEXT NOT NULL DEFAULT '[]'",
                "primary_domain": "TEXT NOT NULL DEFAULT 'other'",
                "secondary_domains_json": "TEXT NOT NULL DEFAULT '[]'",
                "algorithm_subtype": "TEXT NOT NULL DEFAULT ''",
                "ai_form": "TEXT NOT NULL DEFAULT ''",
                "theme": "TEXT NOT NULL DEFAULT 'other'",
                "job": "TEXT NOT NULL DEFAULT ''",
                "need_statement": "TEXT NOT NULL DEFAULT ''",
                "category_reason": "TEXT NOT NULL DEFAULT ''",
            },
            "clusters": {
                "need_id": "INTEGER",
                "core_signal_count": "INTEGER NOT NULL DEFAULT 0",
                "context_signal_count": "INTEGER NOT NULL DEFAULT 0",
            },
            "opportunities": {
                "need_id": "INTEGER",
                "solution_form": "TEXT NOT NULL DEFAULT 'other'",
                "primary_domain": "TEXT NOT NULL DEFAULT 'other'",
                "secondary_domains_json": "TEXT NOT NULL DEFAULT '[]'",
                "algorithm_subtype": "TEXT NOT NULL DEFAULT ''",
                "ai_form": "TEXT NOT NULL DEFAULT ''",
                "theme": "TEXT NOT NULL DEFAULT 'other'",
                "need_statement": "TEXT NOT NULL DEFAULT ''",
                "core_signal_ids_json": "TEXT NOT NULL DEFAULT '[]'",
                "context_signal_ids_json": "TEXT NOT NULL DEFAULT '[]'",
                "core_signal_count": "INTEGER NOT NULL DEFAULT 0",
                "context_signal_count": "INTEGER NOT NULL DEFAULT 0",
            },
            "published_cards": {
                "need_id": "INTEGER",
                "core_signal_ids_json": "TEXT NOT NULL DEFAULT '[]'",
                "novel_signal_ids_json": "TEXT NOT NULL DEFAULT '[]'",
                "primary_domain": "TEXT NOT NULL DEFAULT 'other'",
                "theme": "TEXT NOT NULL DEFAULT 'other'",
                "kind": "TEXT NOT NULL DEFAULT 'new'",
                "parent_card_id": "INTEGER",
            },
            "feedback": {"need_id": "INTEGER"},
            "digests": {"update_ids_json": "TEXT NOT NULL DEFAULT '[]'"},
        }.items():
            for column, definition in columns.items():
                _ensure_column(conn, table, column, definition)
        for statement in V4_TABLES.split(";"):
            if statement.strip():
                conn.execute(statement)

        # 回填旧信号的分类字段：类型/领域拆开，其余字段先给安全默认值。
        rows = conn.execute("SELECT * FROM signals").fetchall()
        for row in rows:
            categories = []
            try:
                categories = json.loads(row["categories_json"] or "[]")
            except (TypeError, ValueError):
                pass
            opportunity = next(
                (item for item in categories if item in ("pain_point", "white_space")),
                "",
            )
            if "algorithm" in categories:
                primary = "algorithm"
            elif "ai" in categories:
                primary = "ai"
            else:
                primary = "other"
            secondary = [
                item
                for item in categories
                if item in ("algorithm", "ai", "other") and item != primary
            ]
            try:
                tags = json.loads(row["tags_json"] or "[]")
            except (TypeError, ValueError):
                tags = []
            theme = _legacy_theme(tags)
            job = row["problem"] or ""
            audience = row["target_user"] or ""
            scenario = row["scenario"] or ""
            statement = "，".join(
                part for part in (audience, job, scenario) if part
            )[:60]
            conn.execute(
                """UPDATE signals SET opportunity_type=?, secondary_types_json=?,
                   primary_domain=?, secondary_domains_json=?, theme=?, job=?,
                   need_statement=? WHERE id=?""",
                (
                    opportunity,
                    _json([]),
                    primary,
                    _json(secondary),
                    theme,
                    job,
                    statement,
                    row["id"],
                ),
            )

        # 用旧 cluster 建 need；保留 published/opportunity 引用。
        clusters = conn.execute(
            """SELECT c.* FROM clusters AS c
               WHERE c.signal_count >= 2 AND c.need_id IS NULL ORDER BY c.id"""
        ).fetchall()
        for cluster in clusters:
            members = _rows(
                conn,
                """SELECT s.*,r.fetched_at FROM signals AS s
                   JOIN raw_items AS r ON r.id=s.raw_item_id
                   WHERE s.cluster_id=? ORDER BY s.id""",
                (cluster["id"],),
            )
            if not members:
                continue
            profile = _legacy_profile(members)
            now = utc_now()
            need_id = conn.execute(
                """INSERT INTO needs(status,primary_domain,secondary_domains_json,
                   algorithm_subtype,ai_form,theme,audience,job,scenario,need_statement,
                   first_seen,last_seen,core_signal_count,context_signal_count,
                   created_at,updated_at)
                   VALUES('active',?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)""",
                (
                    profile["primary_domain"],
                    _json(profile["secondary_domains"]),
                    profile["algorithm_subtype"],
                    profile["ai_form"],
                    profile["theme"],
                    profile["audience"],
                    profile["job"],
                    profile["scenario"],
                    profile["need_statement"],
                    profile["first_seen"],
                    profile["last_seen"],
                    len(members),
                    now,
                    now,
                ),
            ).lastrowid
            conn.execute(
                "UPDATE clusters SET need_id=?, core_signal_count=?, context_signal_count=0 WHERE id=?",
                (need_id, len(members), cluster["id"]),
            )
            conn.executemany(
                "INSERT OR IGNORE INTO need_evidence(need_id,signal_id,role,first_seen,last_seen) VALUES(?,?, 'core', ?, ?)",
                [
                    (need_id, member["id"], profile["first_seen"], profile["last_seen"])
                    for member in members
                ],
            )

        # 旧卡映射到 need，并把旧证据写入 published_evidence。
        for card in conn.execute("SELECT * FROM published_cards").fetchall():
            need_id = conn.execute(
                "SELECT need_id FROM clusters WHERE id=?", (card["cluster_id"],)
            ).fetchone()
            need_id = need_id["need_id"] if need_id else None
            profile = None
            if need_id:
                profile = conn.execute(
                    "SELECT primary_domain,theme FROM needs WHERE id=?", (need_id,)
                ).fetchone()
            conn.execute(
                """UPDATE published_cards SET need_id=?, core_signal_ids_json=?,
                   novel_signal_ids_json=?, primary_domain=?, theme=?, kind='new'
                   WHERE card_id=?""",
                (
                    need_id,
                    card["signal_ids_json"],
                    card["signal_ids_json"],
                    profile["primary_domain"] if profile else "other",
                    profile["theme"] if profile else "other",
                    card["card_id"],
                ),
            )
            try:
                signal_ids = json.loads(card["signal_ids_json"] or "[]")
            except (TypeError, ValueError):
                signal_ids = []
            for signal_id in signal_ids:
                conn.execute(
                    """INSERT OR IGNORE INTO published_evidence(
                       signal_id,first_card_id,first_sent_at) VALUES(?,?,?)""",
                    (signal_id, card["card_id"], card["sent_at"]),
                )
        conn.execute("UPDATE meta SET value='4' WHERE key='schema_version'")


def _migrate_v5(conn: sqlite3.Connection) -> None:
    def needed() -> bool:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return int(row["value"]) < 5

    if not needed():
        return
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        if not needed():
            return
        _ensure_column(
            conn, "raw_items", "post_text_fingerprint", "TEXT NOT NULL DEFAULT ''"
        )
        conn.create_function(
            "post_text_fingerprint", 2, post_text_fingerprint, deterministic=True
        )
        conn.execute(
            """
            UPDATE raw_items SET post_text_fingerprint=post_text_fingerprint(title, content)
            WHERE item_type='post' AND post_text_fingerprint=''
              AND (title<>'' OR content<>'')
            """
        )
        conn.execute("UPDATE meta SET value='5' WHERE key='schema_version'")


def _legacy_theme(tags: list[str]) -> str:
    text = " ".join(str(tag) for tag in tags)
    mapping = (
        ("起号", "creator_growth"),
        ("涨粉", "creator_growth"),
        ("流量", "creator_growth"),
        ("限流", "creator_growth"),
        ("自媒体", "creator_growth"),
        ("论文", "ai_education"),
        ("教育", "ai_education"),
        ("学习", "ai_education"),
        ("客服", "ai_customer_service"),
        ("知识库", "ai_customer_service"),
        ("PPT", "ai_office"),
        ("办公", "ai_office"),
        ("表格", "ai_office"),
        ("电商", "ai_commerce"),
        ("营销", "ai_commerce"),
        ("编程", "developer_tools"),
        ("开发", "developer_tools"),
        ("代码", "developer_tools"),
        ("Agent", "ai_agent"),
        ("智能体", "ai_agent"),
        ("推荐", "recommendation_search"),
        ("搜索", "recommendation_search"),
        ("匹配", "matching_scheduling"),
        ("调度", "matching_scheduling"),
        ("排班", "matching_scheduling"),
        ("定价", "optimization_pricing"),
        ("优化", "optimization_pricing"),
        ("安全", "security_privacy"),
        ("隐私", "security_privacy"),
        ("数据", "data"),
        ("效率", "productivity"),
        ("协作", "productivity"),
        ("创作", "content_creation"),
    )
    for keyword, theme in mapping:
        if keyword.casefold() in text.casefold():
            return theme
    return "other"


def _backfill_opportunity_profiles(conn: sqlite3.Connection) -> None:
    """幂等回填：把旧 opportunity 关联到 need，并补齐领域/核心证据字段。"""
    rows = conn.execute(
        """SELECT o.*,c.need_id AS c_need_id FROM opportunities AS o
           LEFT JOIN clusters AS c ON c.id=o.cluster_id"""
    ).fetchall()
    for row in rows:
        need_id = row["need_id"] or row["c_need_id"]
        if not need_id:
            continue
        has_core = bool(row["core_signal_ids_json"] and row["core_signal_ids_json"] != "[]")
        if row["need_id"] and has_core:
            continue
        need = conn.execute("SELECT * FROM needs WHERE id=?", (need_id,)).fetchone()
        if need is None:
            continue
        core_ids = [
            item[0]
            for item in conn.execute(
                "SELECT signal_id FROM need_evidence WHERE need_id=? AND role='core'",
                (need_id,),
            )
        ]
        if not core_ids:
            core_ids = [
                item[0]
                for item in conn.execute(
                    "SELECT id FROM signals WHERE cluster_id=?", (row["cluster_id"],)
                )
            ]
        conn.execute(
            """UPDATE opportunities SET need_id=?, primary_domain=?, theme=?,
               secondary_domains_json=?, algorithm_subtype=?, ai_form=?,
               need_statement=?, core_signal_ids_json=?, core_signal_count=?,
               context_signal_count=?, signal_count=?
               WHERE id=?""",
            (
                need_id,
                need["primary_domain"],
                need["theme"],
                need["secondary_domains_json"],
                need["algorithm_subtype"],
                need["ai_form"],
                need["need_statement"],
                _json(core_ids),
                len(core_ids),
                0,
                len(core_ids),
                row["id"],
            ),
        )


def digest_sent(conn: sqlite3.Connection, run_id: int) -> bool:
    return (
        conn.execute("SELECT 1 FROM digests WHERE run_id = ?", (run_id,)).fetchone()
        is not None
    )


def strip_old_raw_texts(conn: sqlite3.Connection, before_iso: str) -> int:
    return conn.execute(
        """
        UPDATE raw_items SET title='', content='', raw_json='{}', metrics_json='{}'
        WHERE fetched_at < ?
          AND (content<>'' OR title<>'' OR raw_json<>'{}' OR metrics_json<>'{}')
    """,
        (before_iso,),
    ).rowcount


def cleanup(
    conn: sqlite3.Connection,
    retention_raw_days: int = 14,
    retention_runs_days: int = 180,
    retention_opp_days: int = 365,
    vacuum_interval_days: int = 7,
) -> dict:
    now = datetime.now(UTC)
    runs_before = (now - timedelta(days=retention_runs_days)).isoformat()
    conn.execute("BEGIN")
    with conn:
        stats = {
            "stripped": strip_old_raw_texts(
                conn,
                (now - timedelta(days=retention_raw_days)).isoformat(),
            ),
            "runs_deleted": conn.execute(
                """DELETE FROM runs WHERE started_at < ? AND id NOT IN (
                       SELECT run_id FROM scheduled_digests WHERE payload_json IS NOT NULL
                   )""",
                (runs_before,),
            ).rowcount,
            "digests_deleted": conn.execute(
                "DELETE FROM digests WHERE sent_at < ?",
                (runs_before,),
            ).rowcount,
            "opportunities_deleted": conn.execute(
                """DELETE FROM opportunities WHERE created_at < ? AND id NOT IN (
                       SELECT json_extract(card.value, '$.id')
                       FROM scheduled_digests, json_each(payload_json, '$.cards') AS card
                   )""",
                ((now - timedelta(days=retention_opp_days)).isoformat(),),
            ).rowcount,
            "vacuumed": False,
        }
    before = (now - timedelta(days=vacuum_interval_days)).isoformat()
    if (get_kv(conn, "last_vacuum_at") or "") <= before:
        conn.execute("VACUUM")
        set_kv(conn, "last_vacuum_at", now.isoformat())
        stats["vacuumed"] = True
    return stats


def db_size_mb(path: str) -> float:
    total = 0
    for file in (Path(path), Path(f"{path}-wal")):
        try:
            total += file.stat().st_size
        except FileNotFoundError:
            continue
    return total / (1024 * 1024)


def tag_mappings(conn: sqlite3.Connection) -> dict[str, str]:
    return dict(conn.execute("SELECT raw_tag, canonical_tag FROM tag_map"))


def save_run_stats(conn: sqlite3.Connection, run_id: int, stats: dict) -> None:
    conn.execute("UPDATE runs SET stats_json = ? WHERE id = ?", (_json(stats), run_id))


def query_history(conn: sqlite3.Connection, since_iso: str) -> list[dict]:
    history = []
    for run in _rows(
        conn, "SELECT stats_json FROM runs WHERE started_at >= ?", (since_iso,)
    ):
        stats = run["stats"]
        if "date" in stats:
            history.extend(
                {"date": stats["date"], "keyword": row["keyword"]}
                for row in stats.get("queries", [])
                if row["status"] != "skipped"
            )
    return history


def items_to_classify(conn: sqlite3.Connection, since_iso: str) -> list[dict]:
    return _rows(
        conn,
        """
        SELECT r.*, s.analyzed_at AS previous_attempt
        FROM raw_items AS r LEFT JOIN signals AS s ON s.raw_item_id = r.id
        WHERE r.fetched_at >= ? AND (r.title <> '' OR r.content <> '')
          AND (s.id IS NULL OR s.status IN ('pending', 'failed'))
        ORDER BY r.id
    """,
        (since_iso,),
    )


def comment_attempts_since(conn: sqlite3.Connection, since_iso: str) -> int:
    return conn.execute(
        """
        SELECT COUNT(*) FROM signals WHERE source_kind = 'comment' AND analyzed_at >= ?
    """,
        (since_iso,),
    ).fetchone()[0]


def digest_cards(conn: sqlite3.Connection, since_iso: str, limit: int) -> list[dict]:
    return _rows(
        conn,
        """
        SELECT o.*,n.audience AS need_audience,
               i.id AS opportunity_identity_id,i.audience AS opportunity_audience,
               i.intent AS opportunity_intent
        FROM opportunities AS o JOIN clusters AS c ON c.id = o.cluster_id
        LEFT JOIN needs AS n ON n.id=o.need_id
        LEFT JOIN card_identities AS ci ON ci.card_id=o.id
        LEFT JOIN opportunity_identities AS i ON i.id=ci.identity_id
        WHERE o.id = (SELECT MAX(id) FROM opportunities WHERE cluster_id = o.cluster_id)
          AND o.created_at >= ? AND o.verdict != 'drop'
          AND c.status <> 'archived'
          AND c.cluster_key = 'need:'||o.need_id
          AND c.core_signal_count = o.core_signal_count
          AND c.updated_at <= o.created_at
        ORDER BY o.total_score DESC, o.id DESC LIMIT ?
    """,
        (since_iso, limit),
    )


def evidence_url(conn: sqlite3.Connection, item: dict) -> str:
    seen = set()
    while item:
        if item["url"]:
            return item["url"]
        parent_id = item["parent_id"]
        if not parent_id or parent_id in seen:
            break
        seen.add(parent_id)
        item = conn.execute(
            "SELECT url, parent_id, platform FROM raw_items WHERE fingerprint = ?",
            (sha256(f"{item['platform']}:{parent_id}".encode()).hexdigest(),),
        ).fetchone()
    return ""


def backup_db(conn: sqlite3.Connection, path: Path, today: str) -> Path:
    directory = path.parent / "backup"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"ideascout-{today.replace('-', '')}.db"
    temporary = target.with_suffix(".tmp")
    try:
        with closing(sqlite3.connect(temporary)) as destination:
            conn.backup(destination)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    for outdated in sorted(directory.glob("ideascout-????????.db"), reverse=True)[3:]:
        outdated.unlink()
    return target


# ---------------------------------------------------------------------------
# v4 需求身份 / 证据 / 组合选卡辅助 DAO
# ---------------------------------------------------------------------------

NEED_FIELDS = (
    "status",
    "primary_domain",
    "secondary_domains_json",
    "algorithm_subtype",
    "ai_form",
    "theme",
    "audience",
    "job",
    "scenario",
    "need_statement",
    "parent_need_id",
    "relation",
    "first_seen",
    "last_seen",
    "core_signal_count",
    "context_signal_count",
)


def upsert_need(conn: sqlite3.Connection, profile: dict) -> int:
    values = _values(NEED_FIELDS, profile)
    now = utc_now()
    values.setdefault("status", "active")
    values.setdefault("primary_domain", "other")
    values.setdefault("theme", "other")
    values["updated_at"] = now
    if profile.get("id"):
        assignments = ", ".join(f"{field}=?" for field in values)
        conn.execute(
            f"UPDATE needs SET {assignments} WHERE id=?",
            (*values.values(), profile["id"]),
        )
        return int(profile["id"])
    fields = ", ".join([*values, "created_at"])
    placeholders = ", ".join("?" for _ in values)
    return conn.execute(
        f"INSERT INTO needs({fields}) VALUES ({placeholders}, ?) RETURNING id",
        (*values.values(), now),
    ).fetchone()["id"]


def update_need_profile(conn: sqlite3.Connection, need_id: int, profile: dict) -> None:
    allowed = {
        "primary_domain",
        "secondary_domains_json",
        "algorithm_subtype",
        "ai_form",
        "theme",
        "audience",
        "job",
        "scenario",
        "need_statement",
        "first_seen",
        "last_seen",
        "core_signal_count",
        "context_signal_count",
        "status",
        "updated_at",
    }
    values = {
        key: (_json(value) if key.endswith("_json") else value)
        for key, value in profile.items()
        if key in allowed
    }
    values.setdefault("updated_at", utc_now())
    assignments = ", ".join(f"{field}=?" for field in values)
    conn.execute(
        f"UPDATE needs SET {assignments} WHERE id=?",
        (*values.values(), need_id),
    )


def active_needs(conn: sqlite3.Connection) -> list[dict]:
    return _rows(conn, "SELECT * FROM needs WHERE status='active' ORDER BY id")


def need_by_id(conn: sqlite3.Connection, need_id: int) -> dict | None:
    rows = _rows(conn, "SELECT * FROM needs WHERE id=?", (need_id,))
    return rows[0] if rows else None


def need_evidence(conn: sqlite3.Connection, need_id: int) -> list[dict]:
    return _rows(
        conn,
        f"""SELECT e.*,s.id,s.problem,s.target_user,s.job,s.scenario,s.need_statement,
                  s.primary_domain,s.theme,s.tags_json,s.severity,s.categories_json,
                  s.is_major_app_complaint,s.source_kind,r.url,r.parent_id,r.fetched_at,
                  {POST_EVIDENCE_COLUMNS}
           FROM need_evidence AS e JOIN signals AS s ON s.id=e.signal_id
           JOIN raw_items AS r ON r.id=s.raw_item_id
           WHERE e.need_id=? ORDER BY e.signal_id""",
        (need_id,),
    )


def replace_need_evidence(
    conn: sqlite3.Connection, need_id: int, rows: list[dict]
) -> None:
    conn.execute("DELETE FROM need_evidence WHERE need_id=?", (need_id,))
    if not rows:
        return
    conn.executemany(
        """INSERT OR REPLACE INTO need_evidence(need_id,signal_id,role,first_seen,last_seen)
           VALUES (?,?,?,?,?)""",
        [
            (
                need_id,
                row["signal_id"],
                row.get("role", "core"),
                row.get("first_seen"),
                row.get("last_seen"),
            )
            for row in rows
        ],
    )


def add_need_lineage(
    conn: sqlite3.Connection, child_need_id: int, parent_need_id: int, relation: str
) -> None:
    if child_need_id == parent_need_id:
        return
    conn.execute(
        """INSERT OR IGNORE INTO need_lineage(child_need_id,parent_need_id,relation,created_at)
           VALUES (?,?,?,?)""",
        (child_need_id, parent_need_id, relation, utc_now()),
    )


def archive_need(conn: sqlite3.Connection, need_id: int) -> None:
    conn.execute(
        "UPDATE needs SET status='archived', updated_at=? WHERE id=?",
        (utc_now(), need_id),
    )


def upsert_cluster_for_need(
    conn: sqlite3.Connection,
    need_id: int,
    categories: list[str],
    signal_count: int,
    core_count: int,
    context_count: int,
    platform_count: int,
    first_seen: str | None,
    last_seen: str | None,
) -> int:
    now = utc_now()
    key = f"need:{need_id}"
    return conn.execute(
        """INSERT INTO clusters(
               cluster_key, need_id, categories_json, signal_count,
               core_signal_count, context_signal_count, platform_count,
               first_seen, last_seen, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(cluster_key) DO UPDATE SET
               need_id=excluded.need_id,
               categories_json=excluded.categories_json,
               signal_count=excluded.signal_count,
               core_signal_count=excluded.core_signal_count,
               context_signal_count=excluded.context_signal_count,
               platform_count=excluded.platform_count,
               first_seen=excluded.first_seen,
               last_seen=excluded.last_seen,
               updated_at=excluded.updated_at
           RETURNING id""",
        (
            key,
            need_id,
            _json(categories),
            signal_count,
            core_count,
            context_count,
            platform_count,
            first_seen,
            last_seen,
            now,
            now,
        ),
    ).fetchone()["id"]


def needs_needing_score(
    conn: sqlite3.Connection, min_core: int = 2
) -> list[dict]:
    return _rows(
        conn,
        """
        SELECT n.*,c.id AS cluster_id,c.signal_count,c.core_signal_count AS c_core,
               c.context_signal_count AS c_context,c.platform_count,
               c.first_seen AS c_first_seen,c.last_seen AS c_last_seen
        FROM needs AS n
        JOIN clusters AS c ON c.need_id=n.id AND c.cluster_key='need:'||n.id
        LEFT JOIN opportunities AS o ON o.id=(
            SELECT id FROM opportunities WHERE need_id=n.id ORDER BY id DESC LIMIT 1
        )
        WHERE n.status='active' AND c.signal_count>=? AND c.platform_count>=1
          AND (o.id IS NULL OR o.core_signal_count!=c.core_signal_count
               OR c.updated_at>o.created_at)
        ORDER BY c.platform_count DESC, c.signal_count DESC, n.id
        """,
        (min_core,),
    )


def opportunity_by_need(conn: sqlite3.Connection, need_id: int) -> dict | None:
    rows = _rows(
        conn,
        "SELECT * FROM opportunities WHERE need_id=? ORDER BY id DESC LIMIT 1",
        (need_id,),
    )
    return rows[0] if rows else None


def published_evidence_ids(conn: sqlite3.Connection) -> set[int]:
    return {
        row[0]
        for row in conn.execute("SELECT signal_id FROM published_evidence")
    }


def published_post_fingerprints(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            """
            SELECT DISTINCT r.post_text_fingerprint
            FROM published_evidence AS e JOIN signals AS s ON s.id=e.signal_id
            JOIN raw_items AS r ON r.id=s.raw_item_id
            WHERE r.post_text_fingerprint<>''
            """
        )
    }


def published_post_index(
    conn: sqlite3.Connection, additional_signal_ids: set[int] | None = None
) -> PostEvidenceIndex:
    return PostEvidenceIndex(
        _rows(
            conn,
            f"""
            SELECT {POST_EVIDENCE_COLUMNS}
            FROM (
                SELECT signal_id FROM published_evidence
                UNION SELECT value FROM json_each(?)
            ) AS e JOIN signals AS s ON s.id=e.signal_id
            JOIN raw_items AS r ON r.id=s.raw_item_id
            WHERE r.item_type='post'
            """,
            (_json(sorted(additional_signal_ids or ())),),
        )
    )


def signal_post_evidence(conn: sqlite3.Connection, signal_ids: list[int]) -> list[dict]:
    return _rows(
        conn,
        f"""SELECT s.id, {POST_EVIDENCE_COLUMNS}
            FROM json_each(?) AS ids JOIN signals AS s ON s.id=ids.value
            JOIN raw_items AS r ON r.id=s.raw_item_id
            ORDER BY ids.key""",
        (_json(signal_ids),),
    )


def published_updates(
    conn: sqlite3.Connection, exclude_run_id: int | None = None
) -> list[dict]:
    return _rows(
        conn,
        "SELECT * FROM published_updates WHERE ? IS NULL OR run_id<>? ORDER BY id",
        (exclude_run_id, exclude_run_id),
    )
