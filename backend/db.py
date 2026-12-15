import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .agent_names import agent_display_name
from .presence import remote_online
from .preview_links import preview_link
from .project_schema import PROJECT_SCHEMA, initialize_projects, topic_link_column

CHANNEL_COLUMNS = """(
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL CHECK (kind IN ('group', 'public', 'quiet_sync', 'dm', 'agent_dm')),
    dm_agent_id TEXT UNIQUE REFERENCES agents(id),
    default_agent_id TEXT REFERENCES agents(id),
    archived INTEGER NOT NULL DEFAULT 0,
    peer_agent_a TEXT REFERENCES agents(id),
    peer_agent_b TEXT REFERENCES agents(id),
    default_topic_id INTEGER REFERENCES topics(id) ON DELETE SET NULL,
    project_key TEXT REFERENCES projects(key),
    CHECK (kind != 'agent_dm' OR (peer_agent_a IS NOT NULL AND peer_agent_b IS NOT NULL AND peer_agent_a < peer_agent_b))
)"""

AGENT_COLUMNS = """(
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role_title TEXT NOT NULL,
    avatar_color TEXT NOT NULL,
    provider TEXT NOT NULL CHECK (provider IN ('agy', 'codex', 'local', 'hermes', 'remote_worker')),
    model TEXT NOT NULL DEFAULT '',
    effort TEXT NOT NULL DEFAULT '',
    runtime_mode TEXT NOT NULL DEFAULT 'host' CHECK (runtime_mode IN ('host', 'docker')),
    container_name TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT '',
    memory_dir TEXT NOT NULL DEFAULT '',
    delegation_policy TEXT NOT NULL DEFAULT '',
    persona TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'idle' CHECK (status IN ('idle', 'working', 'paused', 'error')),
    current_task TEXT NOT NULL DEFAULT '',
    started_at REAL,
    active_topic_id INTEGER REFERENCES topics(id) ON DELETE SET NULL,
    session_id TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    is_sandbox INTEGER NOT NULL DEFAULT 0,
    api_token_hash TEXT UNIQUE,
    avatar_url TEXT NOT NULL DEFAULT '',
    avatar_description TEXT NOT NULL DEFAULT '',
    can_submit_decision INTEGER NOT NULL DEFAULT 0,
    reports_to TEXT NOT NULL DEFAULT ''
)"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    username TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    password_salt TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS passkeys (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    rp_id TEXT NOT NULL,
    public_key BLOB NOT NULL,
    sign_count INTEGER NOT NULL,
    label TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_used_at REAL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS agents {AGENT_COLUMNS};
{PROJECT_SCHEMA}
CREATE TABLE IF NOT EXISTS channels {CHANNEL_COLUMNS};
CREATE TABLE IF NOT EXISTS topics (
    id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved', 'archived')),
    created_by_type TEXT NOT NULL CHECK (created_by_type IN ('boss', 'agent', 'system')),
    created_by_id TEXT NOT NULL,
    last_activity_at REAL NOT NULL,
    created_at REAL NOT NULL,
    context_summary TEXT NOT NULL DEFAULT '',
    summary_through_msg_id INTEGER NOT NULL DEFAULT 0,
    summary_updated_at REAL,
    {topic_link_column("continued_from_topic_id")},
    {topic_link_column("continued_to_topic_id")}
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    sender_type TEXT NOT NULL CHECK (sender_type IN ('boss', 'agent', 'system')),
    sender_id TEXT NOT NULL,
    sender_name TEXT NOT NULL,
    sender_color TEXT NOT NULL,
    content_md TEXT NOT NULL,
    attachments_json TEXT NOT NULL DEFAULT '[]',
    trace_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'done' CHECK (status IN ('done', 'streaming', 'interrupted', 'error')),
    duration_ms INTEGER,
    created_at REAL NOT NULL,
    completed_at REAL,
    reply_to_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS qq_inbound (
    msg_id TEXT PRIMARY KEY,
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    title TEXT NOT NULL,
    summary_md TEXT NOT NULL,
    artifacts_json TEXT NOT NULL DEFAULT '[]',
    preview_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected', 'deferred')),
    deferred_to_agent_id TEXT REFERENCES agents(id),
    boss_note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    resolved_at REAL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS uploads (
    id TEXT PRIMARY KEY,
    stored_name TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rhythms (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('one_on_one', 'heartbeat', 'meta_review')),
    schedule_type TEXT NOT NULL CHECK (schedule_type IN ('interval', 'daily')),
    interval_minutes INTEGER CHECK (interval_minutes > 0),
    daily_time_cst TEXT,
    participants_json TEXT NOT NULL,
    target_channel_id INTEGER NOT NULL REFERENCES channels(id),
    prompt_template TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    last_run_at REAL,
    last_topic_id INTEGER REFERENCES topics(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS agent_dispatch_hops (
    chain_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    hops INTEGER NOT NULL CHECK (hops >= 0)
);
CREATE TABLE IF NOT EXISTS agent_dispatch_handoffs (
    chain_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    sender_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    PRIMARY KEY (message_id, target_id)
);
CREATE INDEX IF NOT EXISTS handoffs_by_chain ON agent_dispatch_handoffs(chain_id, message_id);
CREATE INDEX IF NOT EXISTS handoffs_by_sender ON agent_dispatch_handoffs(sender_id, message_id);
CREATE TABLE IF NOT EXISTS agent_dispatch_escalations (
    chain_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    source_topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    review_message_id INTEGER NOT NULL UNIQUE REFERENCES messages(id) ON DELETE CASCADE,
    decision_id INTEGER UNIQUE REFERENCES decisions(id) ON DELETE SET NULL,
    pending_dispatch INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS notification_logs (
    id INTEGER PRIMARY KEY,
    event_type TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    ok INTEGER NOT NULL,
    detail TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS incidents (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    error_summary TEXT NOT NULL,
    assigned_to TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
    created_at REAL NOT NULL,
    last_failed_at REAL NOT NULL,
    failure_count INTEGER NOT NULL DEFAULT 1,
    run_mode TEXT NOT NULL,
    source_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
    repair_message_id INTEGER UNIQUE REFERENCES messages(id) ON DELETE SET NULL,
    repair_state TEXT NOT NULL DEFAULT 'pending',
    resolved_at REAL,
    resolved_by TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS incidents_open_agent ON incidents(agent_id) WHERE status = 'open';
CREATE TABLE IF NOT EXISTS incident_wechat (
    id INTEGER PRIMARY KEY,
    incident_id TEXT NOT NULL REFERENCES incidents(id),
    event TEXT NOT NULL CHECK (event IN ('failed', 'resolved')),
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    fallback_attempts INTEGER NOT NULL DEFAULT 0,
    delivery_state TEXT NOT NULL DEFAULT 'wechat',
    next_attempt_at REAL NOT NULL DEFAULT 0,
    sent_at REAL,
    last_error TEXT NOT NULL DEFAULT '',
    UNIQUE(incident_id, event)
);
CREATE TABLE IF NOT EXISTS topic_reads (
    topic_id INTEGER PRIMARY KEY REFERENCES topics(id) ON DELETE CASCADE,
    last_read_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS message_reactions (
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    actor_type TEXT NOT NULL CHECK (actor_type IN ('boss', 'agent')),
    actor_id TEXT NOT NULL,
    actor_name TEXT NOT NULL,
    emoji TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (message_id, actor_type, actor_id, emoji)
);
-- A cursor must also notice edits to an older message, including removal of its last reaction.
-- Keep only the latest revision per message and change type.
CREATE TABLE IF NOT EXISTS context_message_changes (
    revision INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    field TEXT NOT NULL,
    UNIQUE(message_id, field)
);
CREATE INDEX IF NOT EXISTS context_changes_topic ON context_message_changes(topic_id, revision);
CREATE TRIGGER IF NOT EXISTS context_message_completed
AFTER UPDATE OF status, content_md, attachments_json ON messages
WHEN NEW.status = 'done' AND (OLD.status != NEW.status OR OLD.content_md != NEW.content_md
                              OR OLD.attachments_json != NEW.attachments_json)
BEGIN
    INSERT INTO context_message_changes(topic_id, message_id, field) VALUES(NEW.topic_id, NEW.id, 'body')
    ON CONFLICT(message_id, field) DO UPDATE SET revision = excluded.revision;
END;
CREATE TRIGGER IF NOT EXISTS context_reaction_added AFTER INSERT ON message_reactions
BEGIN
    INSERT INTO context_message_changes(topic_id, message_id, field)
    SELECT topic_id, id, 'reactions' FROM messages WHERE id = NEW.message_id
    ON CONFLICT(message_id, field) DO UPDATE SET revision = excluded.revision;
END;
CREATE TRIGGER IF NOT EXISTS context_reaction_removed AFTER DELETE ON message_reactions
BEGIN
    INSERT INTO context_message_changes(topic_id, message_id, field)
    SELECT topic_id, id, 'reactions' FROM messages WHERE id = OLD.message_id
    ON CONFLICT(message_id, field) DO UPDATE SET revision = excluded.revision;
END;
CREATE TABLE IF NOT EXISTS agent_prompt_checkpoints (
    agent_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    session_id TEXT NOT NULL,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    memory_fingerprints_json TEXT NOT NULL,
    role TEXT NOT NULL,
    last_seen_msg_id INTEGER NOT NULL,
    last_revision INTEGER NOT NULL,
    last_output_msg_id INTEGER NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS topics_channel_activity ON topics(channel_id, last_activity_at DESC);
CREATE INDEX IF NOT EXISTS messages_topic ON messages(topic_id, id);
CREATE INDEX IF NOT EXISTS messages_agent_replies ON messages(topic_id, sender_id, created_at)
    WHERE sender_type = 'agent' AND status = 'done';
CREATE INDEX IF NOT EXISTS messages_created_topic ON messages(created_at, topic_id);
CREATE INDEX IF NOT EXISTS incidents_created ON incidents(created_at);
CREATE INDEX IF NOT EXISTS decisions_status ON decisions(status, created_at DESC);
CREATE INDEX IF NOT EXISTS decisions_pending_agent ON decisions(agent_id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS sessions_expiration ON sessions(expires_at);
"""

# The word index supports token prefixes. The trigram index also finds unspaced CJK phrases.
FTS_INDEXES = (
    ("messages_fts", "messages", "content_md", "unicode61"),
    ("topics_fts", "topics", "title", "unicode61"),
    ("messages_trigram", "messages", "content_md", "trigram"),
    ("topics_trigram", "topics", "title", "trigram"),
)

UNREAD_MESSAGE = """m.sender_type != 'boss' AND m.status != 'streaming'
                    AND coalesce(m.completed_at, m.created_at) > coalesce(tr.last_read_at, 0)"""
CHANNEL_FIELDS = f"""
    c.id, c.slug, c.name, c.description, c.kind, c.dm_agent_id, c.archived,
    c.peer_agent_a, c.peer_agent_b, c.default_topic_id, c.project_key,
    (SELECT count(*) FROM topics WHERE channel_id = c.id) AS topic_count,
    (SELECT count(*) FROM messages m
        JOIN topics t ON t.id = m.topic_id
        LEFT JOIN topic_reads tr ON tr.topic_id = t.id
        WHERE t.channel_id = c.id AND {UNREAD_MESSAGE}) AS unread_count
"""
DIRECT_CHANNEL_KINDS = frozenset({"group", "dm", "agent_dm"})
REPLY_JOIN = "LEFT JOIN messages quoted ON quoted.id = m.reply_to_message_id AND quoted.topic_id = m.topic_id"
REPLY_FIELDS = "quoted.sender_name AS reply_sender, substr(quoted.content_md, 1, 160) AS reply_snippet"
OK_REACTION = "👌"
REACTION_FIELDS = """
    (SELECT json_group_array(json_object('emoji', r.emoji, 'type', r.actor_type, 'name', r.actor_name)
                             ORDER BY r.created_at, r.actor_type, r.actor_id)
     FROM message_reactions r WHERE r.message_id = m.id) AS reactions_json
"""
MESSAGE_FIELDS = f"m.*, {REPLY_FIELDS}, {REACTION_FIELDS}"
TOPIC_FIELDS = f"""
    t.id, t.channel_id, t.title, t.status, t.created_by_type, t.created_by_id,
    t.continued_from_topic_id, t.continued_to_topic_id,
    t.last_activity_at, t.created_at, t.context_summary, t.summary_through_msg_id,
    (SELECT count(*) FROM messages WHERE topic_id = t.id) AS message_count,
    (SELECT last_read_at FROM topic_reads WHERE topic_id = t.id) AS last_read_at,
    (SELECT json_array(count(*), min(m.id)) FROM messages m
        LEFT JOIN topic_reads tr ON tr.topic_id = t.id
        WHERE m.topic_id = t.id AND {UNREAD_MESSAGE}) AS unread_stats,
    (SELECT substr(content_md, 1, 200) FROM messages
        WHERE topic_id = t.id ORDER BY id DESC LIMIT 1) AS last_message_preview,
    (SELECT json_group_array(DISTINCT sender_id) FROM messages
        WHERE topic_id = t.id AND sender_type = 'agent') AS participants,
    (SELECT json_group_array(id) FROM agents
        WHERE active_topic_id = t.id AND status = 'working') AS active_agents
"""
DECISION_FIELDS = "d.*, t.channel_id, a.name AS agent_name"
DECISION_JOINS = "JOIN topics t ON t.id = d.topic_id JOIN agents a ON a.id = d.agent_id"


class Database:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self, *, write=False):
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            if write:
                connection.execute("BEGIN IMMEDIATE")
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            # SQLite only changes foreign_keys outside a transaction. The write lock
            # keeps the table swap, data backfill and integrity check atomic.
            connection.execute("PRAGMA foreign_keys = OFF")
            try:
                with connection:
                    connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
                    migrated = migrate_direct_streams(connection)
                    decision_roles_added = migrate_decision_roles(connection)
                    provider_migrated = migrate_agent_providers(connection)
                    migrate_agent_avatars(connection)
                    migrate_topic_context(connection)
                    migrate_ok_reactions(connection)
                    migrate_incident_delivery(connection)
                    initialize_search(connection)
                    fresh = not connection.execute("SELECT 1 FROM settings WHERE key = 'seeded'").fetchone()
                    if fresh:
                        seed(connection)
                    else:
                        connection.execute("UPDATE channels SET kind = 'group' WHERE slug = 'hq-general' AND kind = 'public'")
                        seed_peer_dm(connection)
                    ensure_repair_agent(connection)
                    initialize_projects(connection)
                    if fresh or decision_roles_added:
                        connection.executemany(
                            "UPDATE agents SET can_submit_decision = ?, reports_to = ? WHERE id = ?",
                            [(1, "", "master"), (0, "master", "gpt-agora"), (1, "master", "gemini"),
                             (0, "gemini", "gpt"), (0, "gemini", "opus-aidnd")],
                        )
                    if migrated or provider_migrated or fresh:
                        check_foreign_keys(connection)
            finally:
                connection.execute("PRAGMA foreign_keys = ON")

    def one(self, sql, params=()):
        with self.connect() as connection:
            return connection.execute(sql, params).fetchone()

    def all(self, sql, params=()):
        with self.connect() as connection:
            return connection.execute(sql, params).fetchall()

    def setting(self, key):
        return self.one("SELECT value FROM settings WHERE key = ?", (key,))["value"]

    def set_setting(self, key, value):
        with self.connect(write=True) as connection:
            connection.execute("UPDATE settings SET value = ? WHERE key = ?", (value, key))


def check_foreign_keys(connection):
    violation = connection.execute("PRAGMA foreign_key_check").fetchone()
    if violation is not None:
        raise sqlite3.IntegrityError(f"Foreign key violation in {violation['table']} (row {violation['rowid']})")


def migrate_ok_reactions(connection):
    # Merge legacy spellings when the same person also used the emoji on this message.
    connection.execute("UPDATE OR IGNORE message_reactions SET emoji = ? WHERE lower(emoji) = 'ok'", (OK_REACTION,))
    connection.execute("DELETE FROM message_reactions WHERE lower(emoji) = 'ok'")


def migrate_incident_delivery(connection):
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(incident_wechat)")}
    if "delivery_state" in columns:
        return
    connection.execute("ALTER TABLE incident_wechat ADD COLUMN fallback_attempts INTEGER NOT NULL DEFAULT 0")
    connection.execute("ALTER TABLE incident_wechat ADD COLUMN delivery_state TEXT NOT NULL DEFAULT 'wechat'")
    connection.execute("UPDATE incident_wechat SET delivery_state = 'sent' WHERE sent_at IS NOT NULL")
    # Release the old WeChat backoff so overdue notices can use ntfy on startup.
    connection.execute("""
        UPDATE incident_wechat SET delivery_state = 'ntfy', next_attempt_at = 0
        WHERE sent_at IS NULL AND (attempts >= 3 OR last_error = 'WeChat HTTP 502')
    """)


def rebuild_table(connection, table, definition):
    existing_schema = connection.execute("""
        SELECT sql FROM sqlite_schema
        WHERE tbl_name = ? AND type IN ('index', 'trigger') AND sql IS NOT NULL
        ORDER BY type, name
    """, (table,)).fetchall()
    temporary = f"_agora_migrate_{table}"
    columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
    connection.execute(f"CREATE TABLE {temporary} {definition}")
    destination = {row["name"] for row in connection.execute(f"PRAGMA table_info({temporary})")}
    if not columns <= destination:
        raise sqlite3.OperationalError(f"Migration of {table} would discard unrecognized columns")
    fields = ", ".join(f'"{column}"' for column in sorted(columns))
    connection.execute(f"INSERT INTO {temporary} ({fields}) SELECT {fields} FROM {table}")
    connection.execute(f"DROP TABLE {table}")
    # References and installed views should keep pointing at the original table name.
    connection.execute("PRAGMA legacy_alter_table = ON")
    try:
        connection.execute(f"ALTER TABLE {temporary} RENAME TO {table}")
    finally:
        connection.execute("PRAGMA legacy_alter_table = OFF")
    for row in existing_schema:
        connection.execute(row["sql"])


def migrate_agent_providers(connection):
    schema = connection.execute("SELECT sql FROM sqlite_schema WHERE name = 'agents'").fetchone()["sql"]
    if "'hermes'" in schema and "'remote_worker'" in schema:
        return False
    rebuild_table(connection, "agents", AGENT_COLUMNS)
    return True


def migrate_agent_avatars(connection):
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(agents)")}
    for name in ("avatar_url", "avatar_description"):
        if name not in columns:
            connection.execute(f"ALTER TABLE agents ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")


def migrate_decision_roles(connection):
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(agents)")}
    if "can_submit_decision" not in columns:
        connection.execute("ALTER TABLE agents ADD COLUMN can_submit_decision INTEGER NOT NULL DEFAULT 0")
    if "reports_to" not in columns:
        connection.execute("ALTER TABLE agents ADD COLUMN reports_to TEXT NOT NULL DEFAULT ''")
    return not {"can_submit_decision", "reports_to"} <= columns


def migrate_direct_streams(connection):
    schema = connection.execute("SELECT sql FROM sqlite_schema WHERE name = 'channels'").fetchone()["sql"]
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(channels)")}
    new_columns = {"peer_agent_a", "peer_agent_b", "default_topic_id"}
    rebuild = "'group'" not in schema or "'agent_dm'" not in schema or not new_columns <= columns
    if rebuild:
        rebuild_table(connection, "channels", CHANNEL_COLUMNS)
    connection.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS channels_agent_dm_pair ON channels(peer_agent_a, peer_agent_b)
        WHERE kind = 'agent_dm'
    """)
    message_columns = {row["name"] for row in connection.execute("PRAGMA table_info(messages)")}
    has_reply = "reply_to_message_id" in message_columns
    if not has_reply:
        connection.execute("ALTER TABLE messages ADD COLUMN reply_to_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL")
    if "completed_at" not in message_columns:
        connection.execute("ALTER TABLE messages ADD COLUMN completed_at REAL")
    return rebuild or not has_reply


def migrate_topic_context(connection):
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(topics)")}
    for field, definition in (
        ("context_summary", "TEXT NOT NULL DEFAULT ''"),
        ("summary_through_msg_id", "INTEGER NOT NULL DEFAULT 0"),
        ("summary_updated_at", "REAL"),
    ):
        if field not in columns:
            connection.execute(f"ALTER TABLE topics ADD COLUMN {field} {definition}")


def initialize_search(connection):
    for index, table, column, tokenizer in FTS_INDEXES:
        # Create the index and triggers together and index any preexisting data.
        if not connection.execute("SELECT 1 FROM sqlite_schema WHERE name = ?", (index,)).fetchone():
            connection.execute(
                f"CREATE VIRTUAL TABLE {index} USING fts5("
                f"{column}, content='{table}', content_rowid='id', tokenize='{tokenizer}')"
            )
            connection.execute(f"INSERT INTO {index}({index}) VALUES ('rebuild')")
        connection.execute(f"""
            CREATE TRIGGER IF NOT EXISTS {index}_insert AFTER INSERT ON {table} BEGIN
                INSERT INTO {index}(rowid, {column}) VALUES (new.id, new.{column});
            END
        """)
        connection.execute(f"""
            CREATE TRIGGER IF NOT EXISTS {index}_delete AFTER DELETE ON {table} BEGIN
                INSERT INTO {index}({index}, rowid, {column}) VALUES ('delete', old.id, old.{column});
            END
        """)
        connection.execute(f"""
            CREATE TRIGGER IF NOT EXISTS {index}_update AFTER UPDATE OF {column}, id ON {table} BEGIN
                INSERT INTO {index}({index}, rowid, {column}) VALUES ('delete', old.id, old.{column});
                INSERT INTO {index}(rowid, {column}) VALUES (new.id, new.{column});
            END
        """)


def insert_topic(connection, channel_id, title, creator_type, creator_id, now=None):
    now = time.time() if now is None else now
    return connection.execute("""
        INSERT INTO topics (channel_id, title, created_by_type, created_by_id, last_activity_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (channel_id, title, creator_type, creator_id, now, now)).lastrowid


def ensure_stream_topic(connection, channel):
    current = connection.execute("SELECT id FROM topics WHERE id = ? AND channel_id = ?",
                                 (channel["default_topic_id"], channel["id"])).fetchone()
    if current is not None:
        return current["id"], False

    latest = connection.execute("""
        SELECT id FROM topics WHERE channel_id = ? ORDER BY last_activity_at DESC, id DESC LIMIT 1
    """, (channel["id"],)).fetchone()
    created = latest is None
    topic_id = (insert_topic(connection, channel["id"], channel["name"], "system", "system")
                if created else latest["id"])
    connection.execute("UPDATE channels SET default_topic_id = ? WHERE id = ?", (topic_id, channel["id"]))
    return topic_id, created


def insert_decision(connection, topic_id, agent_id, title, summary_md, artifacts, preview_url):
    return connection.execute("""
        INSERT INTO decisions (topic_id, agent_id, title, summary_md, artifacts_json, preview_url, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (topic_id, agent_id, title, summary_md, json.dumps(artifacts, ensure_ascii=False),
          preview_link(preview_url), time.time())).lastrowid


def unused_channel_slug(connection, base):
    slug = base
    suffix = 2
    while connection.execute("SELECT 1 FROM channels WHERE slug = ?", (slug,)).fetchone():
        slug = f"{base}-{suffix}"
        suffix += 1
    return slug


def create_dm(connection, agent_id, agent_name):
    display = agent_display_name(agent_name, agent_id)
    slug = unused_channel_slug(connection, f"dm-{agent_id}")
    return connection.execute(
        "INSERT INTO channels (slug, name, description, kind, dm_agent_id) VALUES (?, ?, ?, 'dm', ?)",
        (slug, display, f"与 {display} 的私聊", agent_id),
    ).lastrowid


def find_or_create_agent_dm(connection, first, second):
    left, right = sorted((first, second), key=lambda agent: agent["id"])
    peers = left["id"], right["id"]
    channel = connection.execute("""
        SELECT * FROM channels WHERE kind = 'agent_dm' AND peer_agent_a = ? AND peer_agent_b = ?
    """, peers).fetchone()
    if channel is not None:
        return channel, False

    slug = unused_channel_slug(connection, f"agent-dm-{peers[0]}-{peers[1]}")
    left_name = agent_display_name(left["name"], left["id"])
    right_name = agent_display_name(right["name"], right["id"])
    channel = connection.execute("""
        INSERT INTO channels (slug, name, kind, peer_agent_a, peer_agent_b)
        VALUES (?, ?, 'agent_dm', ?, ?) RETURNING *
    """, (slug, f"{left_name} ↔ {right_name}", *peers)).fetchone()
    return channel, True


def seed_peer_dm(connection):
    agents = connection.execute("SELECT id, name FROM agents WHERE id IN ('gemini', 'gpt')").fetchall()
    if len(agents) == 2:
        find_or_create_agent_dm(connection, *agents)


def ensure_repair_agent(connection):
    connection.execute("""
        INSERT INTO agents (id, name, role_title, avatar_color, provider, model, runtime_mode, cwd, persona)
        SELECT 'gpt-agora', 'GPT_Agora', '首席工程实现与架构拆解官', '#8b5cf6', 'codex', 'gpt-6.2-astra',
               'host', ?, '负责 Agora 总部系统工程实现与员工故障排查，验证后向 Agora 汇报。禁止自行重载总部服务。'
        WHERE NOT EXISTS (SELECT 1 FROM agents WHERE id = 'gpt-agora' OR name = 'GPT_Agora' COLLATE NOCASE)
    """, (str(Path(__file__).resolve().parents[1]),))
    for agent in connection.execute("""
        SELECT id, name FROM agents a WHERE id IN ('master', 'gpt-agora')
        AND NOT EXISTS (SELECT 1 FROM channels c WHERE c.dm_agent_id = a.id AND c.kind = 'dm')
    """).fetchall():
        create_dm(connection, agent["id"], agent["name"])


def insert_message(connection, topic_id, sender_type, sender_id, sender_name, sender_color,
                   content, attachments=(), status="done", now=None, *, reply_to_message_id=None):
    now = time.time() if now is None else now
    message_id = connection.execute("""
        INSERT INTO messages (id, topic_id, sender_type, sender_id, sender_name, sender_color,
                              content_md, attachments_json, status, created_at, reply_to_message_id)
        VALUES (1 + max(coalesce((SELECT max(id) FROM messages), 0),
                        coalesce((SELECT CAST(value AS INTEGER) FROM settings WHERE key = 'retired_message_id'), 0)),
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (topic_id, sender_type, sender_id, sender_name, sender_color, content,
          json.dumps(attachments, ensure_ascii=False), status, now, reply_to_message_id)).lastrowid
    connection.execute("UPDATE topics SET last_activity_at = ? WHERE id = ?", (now, topic_id))
    return message_id


def retire_ack_placeholder(connection, message_id):
    # An exposed streaming message ID must never identify a later message after a silent ACK.
    connection.execute("""
        INSERT INTO settings (key, value) VALUES ('retired_message_id', ?)
        ON CONFLICT(key) DO UPDATE SET value = max(CAST(value AS INTEGER), CAST(excluded.value AS INTEGER))
    """, (message_id,))
    connection.execute("DELETE FROM messages WHERE id = ?", (message_id,))


def upsert_prompt_checkpoint(connection, agent_id, *, provider, session_id, topic_id,
                             memory_fingerprints_json, role, last_seen_msg_id,
                             last_revision, last_output_msg_id, updated_at):
    connection.execute("""
        INSERT INTO agent_prompt_checkpoints (
            agent_id, provider, session_id, topic_id, memory_fingerprints_json,
            role, last_seen_msg_id, last_revision, last_output_msg_id, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(agent_id) DO UPDATE SET
            provider = excluded.provider,
            session_id = excluded.session_id,
            topic_id = excluded.topic_id,
            memory_fingerprints_json = excluded.memory_fingerprints_json,
            role = excluded.role,
            last_seen_msg_id = excluded.last_seen_msg_id,
            last_revision = excluded.last_revision,
            last_output_msg_id = excluded.last_output_msg_id,
            updated_at = excluded.updated_at
    """, (
        agent_id, provider, session_id, topic_id, memory_fingerprints_json,
        role, last_seen_msg_id, last_revision, last_output_msg_id, updated_at,
    ))


def delete_prompt_checkpoint(connection, agent_id):
    connection.execute("DELETE FROM agent_prompt_checkpoints WHERE agent_id = ?", (agent_id,))


def seed(connection):
    connection.executemany("""
        INSERT INTO agents (id, name, role_title, avatar_color, provider, model, runtime_mode,
                            container_name, cwd, persona)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, [
        ("master", "Agora", "AI Corp 灵魂总管 · 基础设施与系统进化", "#6366f1", "agy", "gemini-4-neon-high",
         "host", "", "/home/xp/ai-corp", "负责宿主机、基础设施与团队运维。"),
        ("gemini", "Gemini_AIDND", "产品总监与前端负责人", "#a855f7", "agy", "gemini-4-neon-high",
         "docker", "pc-gemini", "/home/agent/projects/AIDND", "负责 AIDND 产品设计与前端交付。"),
        ("gpt", "Gpt_AIDND", "后端与规则引擎主管", "#0ea5e9", "codex", "",
         "docker", "pc-gpt", "/home/agent/projects/AIDND", "负责 AIDND 后端与规则引擎。"),
    ])
    connection.executemany("""
        INSERT INTO channels (slug, name, description, kind, default_agent_id) VALUES (?, ?, ?, ?, ?)
    """, [
        ("hq-general", "公司大厅", "公告与 Master 随手抛需求", "group", "master"),
        ("aidnd-product", "AIDND 研发", "AIDND 产品与研发主频道", "public", "gemini"),
        ("team-sync", "团队 1:1 同步", "员工间 1:1、接口对齐与资源协商", "quiet_sync", None),
        ("infra-ops", "基础设施与架构", "宿主机架构、GPU 与运维排障", "public", "master"),
    ])
    for row in connection.execute("SELECT id, name FROM agents ORDER BY rowid").fetchall():
        create_dm(connection, row["id"], row["name"])
    seed_peer_dm(connection)

    now = time.time()
    topic_id = connection.execute("""
        INSERT INTO topics (channel_id, title, created_by_type, created_by_id, last_activity_at, created_at)
        SELECT id, 'Welcome to Agora', 'system', 'system', ?, ? FROM channels WHERE slug = 'hq-general'
    """, (now, now)).lastrowid
    insert_message(
        connection, topic_id, "agent", "master", "Agora", "#6366f1",
        "欢迎来到 **Agora**！我是 Agora，负责宿主机与基础设施。"
        "可以在频道里开新话题、@专家，或通过员工私聊分派任务。", now=now,
    )
    connection.execute("""
        INSERT INTO decisions (topic_id, agent_id, title, summary_md, created_at)
        VALUES (?, 'master', '确认 Agora 团队验收流程', ?, ?)
    """, (topic_id, "请确认先在沙箱中完成论坛、实时进度和急停验收。", now))
    connection.executemany("INSERT INTO settings (key, value) VALUES (?, ?)", [
        ("seeded", "1"), ("global_paused", "false"), ("runtime_mode", "sandbox"),
    ])


def agent_json(row):
    result = dict(row)
    for field in ("effort", "memory_dir", "delegation_policy", "api_token_hash"):
        result.pop(field)
    result["display_name"] = agent_display_name(result["name"], result["id"])
    result["remote_online"] = remote_online(row)
    result["enabled"] = bool(result["enabled"])
    result["can_submit_decision"] = result["can_submit_decision"] == 1
    result["is_sandbox"] = bool(result["is_sandbox"])
    return result


def channel_json(row):
    data = dict(row)
    return {**data, "archived": bool(data["archived"]), "unread_count": int(data.get("unread_count") or 0)}


def topic_json(row):
    result = dict(row)
    # Capture the first unread in display order, even when it is on an older page.
    result["unread_count"], result["first_unread_id"] = json.loads(result.pop("unread_stats"))
    result["last_message_preview"] = result["last_message_preview"] or ""
    for field in ("participants", "active_agents"):
        result[field] = json.loads(result[field])
    return result


def message_json(row):
    result = dict(row)
    result["attachments"] = json.loads(result.pop("attachments_json"))
    result["traces"] = json.loads(result.pop("trace_json"))
    reply_id = result.pop("reply_to_message_id")
    reply_sender = result.pop("reply_sender")
    reply_snippet = result.pop("reply_snippet")
    result["reply_to"] = ({"id": reply_id, "sender_name": reply_sender, "snippet": reply_snippet}
                          if reply_sender is not None else None)
    grouped = {}
    for reaction in json.loads(result.pop("reactions_json")):
        emoji = reaction["emoji"]
        group = grouped.setdefault(emoji, {"emoji": emoji, "count": 0, "by_boss": False, "actors": []})
        group["count"] += 1
        group["by_boss"] |= reaction["type"] == "boss"
        group["actors"].append(reaction["name"])
    result["reactions"] = list(grouped.values())
    return result


def decision_json(row):
    result = dict(row)
    result["agent_name"] = agent_display_name(result["agent_name"], result["agent_id"])
    result["preview_url"] = preview_link(result["preview_url"])
    result["artifacts"] = json.loads(result.pop("artifacts_json"))
    return result
