"""One-time affiliation defaults. Renames and restarts never grant memberships."""
import re

from .agent_names import CORE_AGENT_IDS, TRIPLE_NAME

PROJECT_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
SOFT_LIMIT = 4000
HARD_LIMIT = 6000

PROJECT_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS projects (
    key TEXT PRIMARY KEY,
    owner_agent_id TEXT REFERENCES agents(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS project_members (
    project_key TEXT NOT NULL REFERENCES projects(key) ON DELETE CASCADE,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    is_primary INTEGER NOT NULL DEFAULT 0 CHECK(is_primary IN (0,1)),
    PRIMARY KEY(project_key, agent_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS agent_primary_project ON project_members(agent_id) WHERE is_primary;
CREATE TABLE IF NOT EXISTS project_memory_versions (
    project_key TEXT NOT NULL REFERENCES projects(key),
    revision INTEGER NOT NULL CHECK(revision > 0),
    content TEXT NOT NULL CHECK(length(content) BETWEEN 1 AND {HARD_LIMIT}),
    author_type TEXT NOT NULL CHECK(author_type IN ('agent','boss')),
    author_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY(project_key, revision)
);
CREATE TABLE IF NOT EXISTS project_distillations (
    id INTEGER PRIMARY KEY,
    project_key TEXT NOT NULL,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    through_message_id INTEGER NOT NULL,
    message_count INTEGER NOT NULL,
    unchanged INTEGER NOT NULL,
    author_type TEXT NOT NULL CHECK(author_type IN ('agent','boss')),
    author_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    FOREIGN KEY(project_key,revision) REFERENCES project_memory_versions(project_key,revision),
    UNIQUE(project_key,topic_id,through_message_id,message_count,revision)
);
CREATE TABLE IF NOT EXISTS project_reminders (
    project_key TEXT NOT NULL REFERENCES projects(key) ON DELETE CASCADE,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    milestone INTEGER NOT NULL,
    PRIMARY KEY(project_key,topic_id)
);
"""


def prefill_member(connection, agent_id, name):
    match = TRIPLE_NAME.fullmatch(name)
    if agent_id in CORE_AGENT_IDS:
        key = "Agora"
    elif agent_id in {"gemini", "gpt"}:  # Also recognize the original two-part seed names.
        key = "AIDND"
    elif match and PROJECT_KEY.fullmatch(match[2]):
        key = match[2]
    else:
        return
    connection.execute("INSERT OR IGNORE INTO projects(key) VALUES (?)", (key,))
    connection.execute("""
        INSERT OR IGNORE INTO project_members(project_key,agent_id,is_primary) VALUES (?,?,1)
    """, (key, agent_id))


def topic_link_column(field):
    return f"{field} INTEGER REFERENCES topics(id) ON DELETE SET NULL CHECK ({field} != id)"


def migrate_topic_links(connection):
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(topics)")}
    for field in ("continued_from_topic_id", "continued_to_topic_id"):
        if field not in columns:
            connection.execute(f"ALTER TABLE topics ADD COLUMN {topic_link_column(field)}")
        # Create indexes only after upgrading older tables that lack the columns.
        connection.execute(f"""
            CREATE UNIQUE INDEX IF NOT EXISTS topics_{field} ON topics({field})
            WHERE {field} IS NOT NULL
        """)


def initialize_projects(connection):
    migrate_topic_links(connection)
    if not any(row["name"] == "project_key" for row in connection.execute("PRAGMA table_info(channels)")):
        connection.execute("ALTER TABLE channels ADD COLUMN project_key TEXT REFERENCES projects(key)")
    # The registry and its initial assignments are created in one transaction.
    # A project can have no members or no owner intentionally.
    if connection.execute("SELECT 1 FROM projects LIMIT 1").fetchone():
        return
    for agent in connection.execute("SELECT id,name FROM agents").fetchall():
        prefill_member(connection, agent["id"], agent["name"])
    for key, owner in (("AIDND", "gemini"), ("Agora", "master")):
        connection.execute("INSERT OR IGNORE INTO projects(key) VALUES (?)", (key,))
        connection.execute("""
            UPDATE projects SET owner_agent_id=? WHERE key=? AND owner_agent_id IS NULL
            AND EXISTS(SELECT 1 FROM project_members WHERE project_key=? AND agent_id=?)
        """, (owner, key, key, owner))
    connection.execute("""
        UPDATE channels SET project_key='AIDND'
        WHERE slug='aidnd-product' AND kind='public' AND project_key IS NULL
    """)
