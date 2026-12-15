import re
import time
from typing import Annotated

from fastapi import HTTPException
from pydantic import BaseModel, Field, StringConstraints

from .agent_names import agent_mention_keys
from .db import (CHANNEL_FIELDS, DECISION_FIELDS, DECISION_JOINS, MESSAGE_FIELDS, OK_REACTION,
                 REPLY_JOIN, TOPIC_FIELDS, UNREAD_MESSAGE, channel_json, decision_json, message_json, topic_json)
from .presence import AGENT_SELECT

MENTION = re.compile(r"(?<![A-Za-z0-9._%+@-])@([A-Za-z0-9_.-]+)")
PEER_DM_READ_ONLY = "员工间私聊仅供 Master 旁观，不支持发言"
MAX_QUIET_ACK_CHARS = 48
QUIET_ACK_SPLIT = re.compile(r"[，,、。.;；!！]+")
QUIET_ACK_DECORATION = re.compile(r"[\s~～*_👌👍✅✓✔🙌🙏]+")
QUIET_ACK_CLAUSE = re.compile(
    r"^(?:"
    r"ok(?:ay)?|ack(?:nowledged?)?|got\s+it|noted|received|understood|confirmed|lgtm|"
    r"sounds\s+good|all\s+good|roger|copy\s+that|done|thanks|thank\s+you|"
    r"(?:reacted|acknowledged|confirmed)(?:\s+with)?(?:\s+ok)?|"
    r"好的?|收到(?:了)?|明白(?:了)?|了解(?:了)?|知道了|没问题|同意|赞同|可以|行|"
    r"(?:已|确认)?(?:收到|确认|知悉|阅|明白|了解|达成一致|验收通过)|"
    r"已(?:用|贴|点|表态|回复)?\s*(?:ok)?\s*(?:确认(?:收到)?|表态|静默收尾|安静收尾|收尾)|"
    r"安静收尾|静默收尾|无需(?:再)?回复"
    r")$",
    re.IGNORECASE,
)


class Attachment(BaseModel):
    id: str
    name: str
    url: str
    mime: str
    size: int = Field(ge=0)


class ReactionBody(BaseModel):
    emoji: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16)]


def require(row, label):
    if row is None:
        raise HTTPException(404, f"{label} not found")
    return row


def select_channel(connection, channel_id):
    row = connection.execute(f"SELECT {CHANNEL_FIELDS} FROM channels c WHERE c.id = ?", (channel_id,)).fetchone()
    return channel_json(require(row, "Channel"))


def get_channel(db, channel_id):
    with db.connect() as connection:
        return select_channel(connection, channel_id)


def select_topic(connection, topic_id):
    row = connection.execute(f"SELECT {TOPIC_FIELDS} FROM topics t WHERE t.id = ?", (topic_id,)).fetchone()
    return topic_json(require(row, "Topic"))


def get_topic(db, topic_id):
    with db.connect() as connection:
        return select_topic(connection, topic_id)


def mark_messages_read(connection, scope_id, *, whole_channel=False, read_at=None):
    scope = "t.channel_id = ?" if whole_channel else "t.id = ?"
    if read_at is None:
        read_at = time.time()
    changed = connection.execute(f"""
        SELECT 1 FROM topics t
        JOIN messages m ON m.topic_id = t.id LEFT JOIN topic_reads tr ON tr.topic_id = t.id
        WHERE {scope} AND {UNREAD_MESSAGE} AND coalesce(m.completed_at, m.created_at) <= ? LIMIT 1
    """, (scope_id, read_at)).fetchone() is not None
    connection.execute(f"""
        INSERT INTO topic_reads (topic_id, last_read_at)
        SELECT t.id, ? FROM topics t WHERE {scope}
        ON CONFLICT(topic_id) DO UPDATE SET last_read_at = max(last_read_at, excluded.last_read_at)
    """, (read_at, scope_id))
    return changed


def get_message(db, message_id):
    row = db.one(f"SELECT {MESSAGE_FIELDS} FROM messages m {REPLY_JOIN} WHERE m.id = ?", (message_id,))
    return message_json(require(row, "Message"))


def list_messages(connection, topic_id, *, limit=None):
    query = f"SELECT {MESSAGE_FIELDS} FROM messages m {REPLY_JOIN} WHERE m.topic_id = ?"
    if limit is None:
        rows = connection.execute(f"{query} ORDER BY m.id", (topic_id,))
    else:
        rows = reversed(connection.execute(f"{query} ORDER BY m.id DESC LIMIT ?", (topic_id, limit)).fetchall())
    return [message_json(row) for row in rows]


def list_messages_page(connection, topic_id, *, limit=30, before_id=None):
    limit = max(1, min(limit, 100))
    where = "m.topic_id = ?"
    params = [topic_id]
    # An upper bound beyond SQLite's signed row IDs matches all IDs in this topic.
    if before_id is not None and before_id <= (1 << 63) - 1:
        where += " AND m.id < ?"
        params.append(max(before_id, -(1 << 63)))
    rows = connection.execute(f"""
        SELECT {MESSAGE_FIELDS} FROM messages m {REPLY_JOIN}
        WHERE {where} ORDER BY m.id DESC LIMIT ?
    """, (*params, limit)).fetchall()
    has_more = len(rows) == limit and connection.execute(
        "SELECT 1 FROM messages WHERE topic_id = ? AND id < ? LIMIT 1", (topic_id, rows[-1]["id"])
    ).fetchone() is not None
    total_messages = connection.execute("SELECT count(*) FROM messages WHERE topic_id = ?", (topic_id,)).fetchone()[0]
    return [message_json(row) for row in reversed(rows)], has_more, total_messages


def message_page_payload(connection, topic_id, *, limit=30, before_id=None):
    messages, has_more, total_messages = list_messages_page(connection, topic_id, limit=limit, before_id=before_id)
    return {
        "messages": messages,
        "has_more": has_more,
        "oldest_id": messages[0]["id"] if messages else None,
        "total_messages": total_messages,
    }


def get_agent(db, agent_id):
    return require(db.one(f"{AGENT_SELECT} WHERE a.id = ?", (agent_id,)), "Agent")


def get_decision(db, decision_id):
    return decision_json(require(db.one(f"SELECT {DECISION_FIELDS} FROM decisions d {DECISION_JOINS} WHERE d.id = ?",
                                        (decision_id,)), "Decision"))


def update_fields(connection, table, row_id, values):
    if values:
        fields = ", ".join(f"{key} = ?" for key in values)
        connection.execute(f"UPDATE {table} SET {fields} WHERE id = ?", (*values.values(), row_id))


def require_message(body):
    if not body.content.strip() and not body.attachments:
        raise HTTPException(422, "Message content or an attachment is required")


def validate_reply(connection, topic_id, reply_id):
    if reply_id is not None and not connection.execute(
        "SELECT 1 FROM messages WHERE id = ? AND topic_id = ?", (reply_id, topic_id)
    ).fetchone():
        raise HTTPException(422, "Reply must reference a message in the same topic")


def require_boss_writable(channel):
    if channel["kind"] == "agent_dm":
        raise HTTPException(403, PEER_DM_READ_ONLY)


def require_boss_topic_writable(db, topic_id):
    channel = require(db.one(
        "SELECT c.id, c.kind FROM channels c JOIN topics t ON t.channel_id = c.id WHERE t.id = ?", (topic_id,)
    ), "Topic")
    require_boss_writable(channel)
    return channel["id"]


def toggle_reaction(connection, message_id, actor_type, actor_id, actor_name, emoji):
    if emoji.casefold() == "ok":
        emoji = OK_REACTION
    existing = connection.execute("""
        DELETE FROM message_reactions WHERE message_id = ? AND actor_type = ? AND actor_id = ? AND emoji = ?
    """, (message_id, actor_type, actor_id, emoji))
    if not existing.rowcount:
        connection.execute("""
            INSERT INTO message_reactions (message_id, actor_type, actor_id, actor_name, emoji, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (message_id, actor_type, actor_id, actor_name, emoji, time.time()))


def has_acknowledged(connection, agent_id, trigger_message_id):
    return connection.execute("""
        SELECT 1 FROM message_reactions r JOIN messages m ON m.id = r.message_id
        WHERE r.message_id = ? AND r.actor_type = 'agent' AND r.actor_id = ? AND r.emoji = ?
          AND m.sender_type = 'agent' AND m.sender_id != r.actor_id
    """, (trigger_message_id, agent_id, OK_REACTION)).fetchone() is not None


def is_quiet_ack_content(content: str) -> bool:
    """Return True only when a reply after 👌 reaction carries no substantive body or @mention."""
    text = (content or "").strip()
    if not text:
        return True
    if len(text) > MAX_QUIET_ACK_CHARS:
        return False
    if any(marker in text for marker in ("\n", "\r", "@", "`", "](", "http://", "https://", "file://", "/company/shared/")):
        return False
    if text.startswith(("#", "-", ">", "|")):
        return False
    # Split into short clauses while keeping '?' / '？' intact so questions are never swallowed.
    clauses = [
        QUIET_ACK_DECORATION.sub(" ", part).strip()
        for part in QUIET_ACK_SPLIT.split(text)
    ]
    clauses = [clause for clause in clauses if clause]
    if not clauses:
        return True
    if len(clauses) > 3:
        return False
    return all(QUIET_ACK_CLAUSE.fullmatch(clause) is not None for clause in clauses)


def publish_reaction(state, message_id):
    message = get_message(state.db, message_id)
    state.hub.publish("message.updated", message)
    return message


def inline_mentions(content, agents):
    names = {match.rstrip(".").casefold() for match in MENTION.findall(content)}
    return [row["id"] for row in agents if names & agent_mention_keys(row["id"], row["name"])]


def resolve_mention_targets(mentions, agents):
    by_id = {row["id"]: row["id"] for row in agents}
    resolved = []
    for raw in dict.fromkeys(mentions):
        if raw in by_id:
            resolved.append(raw)
            continue
        key = raw.lstrip("@").strip().casefold()
        if not key:
            continue
        for row in agents:
            if key in agent_mention_keys(row["id"], row["name"]):
                resolved.append(row["id"])
    return list(dict.fromkeys(resolved))


def publish_post(state, topic_id, message_id, *, created=False):
    topic = get_topic(state.db, topic_id)
    message = get_message(state.db, message_id)
    if created:
        state.hub.publish("topic.created", topic)
    state.hub.publish("message.created", message)
    if not created:
        state.hub.publish("topic.updated", topic)
    return topic, message
