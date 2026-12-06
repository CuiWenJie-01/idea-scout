import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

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
    "run_id",
    "title",
    "one_liner",
    "target_user",
    "monetization_hypothesis",
    "why_now",
    "risks_json",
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
    "platforms_json",
    "signal_count",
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
    values = (
        fingerprint,
        platform,
        str(item_id),
        item["item_type"],
        item.get("url") or "",
        item.get("author_name") or author.get("name") or "",
        item.get("title") or "",
        item.get("content") or "",
        _json(item.get("metrics") or {}),
        item.get("published_at"),
        item.get("parent_id"),
        _json(item.get("raw") or {}),
        item.get("fetched_at") or utc_now(),
        item.get("source_query") or "",
    )
    cursor = conn.execute(
        """INSERT OR IGNORE INTO raw_items(
               fingerprint, platform, platform_item_id, item_type, url, author_name, title,
               content, metrics_json, published_at, parent_id, raw_json, fetched_at, source_query
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
        """
        SELECT s.*, r.platform, r.fetched_at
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
) -> None:
    if action not in {"like", "skip", "later"}:
        raise ValueError("未知反馈操作")
    conn.execute(
        "INSERT INTO feedback(cluster_id, action, message_id, created_at) VALUES (?, ?, ?, ?)",
        (cluster_id, action, message_id, utc_now()),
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


def record_digest(
    conn: sqlite3.Connection,
    run_id: int,
    message_ids: list[int],
    card_ids: list[int],
) -> None:
    conn.execute(
        """INSERT INTO digests(run_id, sent_at, message_ids_json, card_ids_json)
           VALUES (?, ?, ?, ?) ON CONFLICT(run_id) DO NOTHING""",
        (run_id, utc_now(), _json(message_ids), _json(card_ids)),
    )


def record_published_card(
    conn: sqlite3.Connection,
    run_id: int,
    card_id: int,
    sent_at: str | None = None,
) -> None:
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
            record_published_card(conn, row["run_id"], row["card_id"], row["sent_at"])
        for row in conn.execute(
            "SELECT key,value FROM kv WHERE key GLOB 'digest_progress:*'"
        ):
            run_id = row["key"].removeprefix("digest_progress:")
            if run_id.isascii() and run_id.isdecimal():
                for card_id in json.loads(row["value"]):
                    if card_id.isascii() and card_id.isdecimal():
                        record_published_card(conn, int(run_id), int(card_id))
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
                "DELETE FROM runs WHERE started_at < ?",
                (runs_before,),
            ).rowcount,
            "digests_deleted": conn.execute(
                "DELETE FROM digests WHERE sent_at < ?",
                (runs_before,),
            ).rowcount,
            "opportunities_deleted": conn.execute(
                "DELETE FROM opportunities WHERE created_at < ?",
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
        SELECT o.*,i.id AS opportunity_identity_id,i.audience AS opportunity_audience,
               i.intent AS opportunity_intent
        FROM opportunities AS o JOIN clusters AS c ON c.id = o.cluster_id
        LEFT JOIN card_identities AS ci ON ci.card_id=o.id
        LEFT JOIN opportunity_identities AS i ON i.id=ci.identity_id
        WHERE o.id = (SELECT MAX(id) FROM opportunities WHERE cluster_id = o.cluster_id)
          AND o.created_at >= ? AND o.verdict != 'drop'
          AND c.status <> 'archived' AND c.signal_count = o.signal_count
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
