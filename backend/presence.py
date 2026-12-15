"""The employee indicator is derived from committed work, incidents and directed handoffs."""
import json
from collections.abc import Callable

_remote_online_checker: Callable[[str], bool] | None = None


def set_remote_online_checker(checker: Callable[[str], bool] | None) -> None:
    global _remote_online_checker
    _remote_online_checker = checker


def remote_online(agent) -> bool | None:
    # An enabled directory entry alone cannot establish a device connection.
    if agent["provider"] != "remote_worker":
        return None
    if _remote_online_checker is None:
        return False
    return bool(_remote_online_checker(agent["id"]))


def available_for_handoff(agent) -> bool:
    return bool(agent["enabled"]) and remote_online(agent) is not False


PEER_SELECT = "SELECT id, name, enabled, provider FROM agents"


# A later handoff replaces an older request to the same colleague in the same
# topic. Use publication time: runtime replies reserve a message ID while streaming.
PRESENCE = """
    CASE
        WHEN a.status = 'error' OR EXISTS (
            SELECT 1 FROM incidents i WHERE i.agent_id = a.id AND i.status = 'open'
        ) THEN 'error'
        WHEN a.id = 'master' THEN 'idle'
        WHEN a.status = 'working' THEN 'working'
        WHEN a.status = 'idle' AND (EXISTS (
            SELECT 1 FROM decisions d WHERE d.agent_id = a.id AND d.status = 'pending'
        ) OR EXISTS (
            SELECT 1 FROM (
                SELECT h.chain_id, h.message_id, h.target_id, m.topic_id,
                       coalesce(m.completed_at, m.created_at) AS sent_at,
                       row_number() OVER (
                           PARTITION BY m.topic_id, h.target_id
                           ORDER BY coalesce(m.completed_at, m.created_at) DESC, m.id DESC
                       ) AS recency
                FROM agent_dispatch_handoffs h
                JOIN messages m ON m.id = h.message_id
                JOIN topics t ON t.id = m.topic_id
                JOIN channels c ON c.id = t.channel_id
                WHERE h.sender_id = a.id AND m.status = 'done' AND t.status != 'archived' AND NOT c.archived
            ) latest
            WHERE latest.recency = 1
              AND NOT EXISTS (SELECT 1 FROM agent_dispatch_escalations e WHERE e.chain_id = latest.chain_id)
              AND NOT EXISTS (
                  SELECT 1 FROM message_reactions r WHERE r.message_id = latest.message_id
                    AND r.actor_type = 'agent' AND r.actor_id = latest.target_id AND r.emoji = '👌'
              )
              AND NOT EXISTS (
                  SELECT 1 FROM messages reply
                  WHERE reply.topic_id = latest.topic_id AND reply.sender_type = 'agent'
                    AND reply.sender_id = latest.target_id AND reply.status = 'done'
                    AND (reply.reply_to_message_id IS NULL OR reply.reply_to_message_id = latest.message_id)
                    AND (reply.created_at, reply.id) > (latest.sent_at, latest.message_id)
              )
        )) THEN 'waiting'
        ELSE 'idle'
    END
"""

AGENT_SELECT = f"SELECT a.*, {PRESENCE} AS presence FROM agents a"


def current_presence(db, agent_id):
    return db.one(f"SELECT {PRESENCE} FROM agents a WHERE a.id = ?", (agent_id,))[0]


def presence_for_agents(db, agent_ids):
    return dict(db.all(f"""
        SELECT a.id, {PRESENCE} FROM agents a WHERE a.id IN (SELECT value FROM json_each(?))
    """, (json.dumps(sorted(agent_ids)),)))


def senders_affected_by_message(db, message):
    # A reaction or new handoff affects its author; a recipient's reply can
    # settle earlier requests in this topic. Escalation can close a cross-topic chain.
    return [row[0] for row in db.all("""
        SELECT sender_id FROM agent_dispatch_handoffs WHERE message_id = :id
        UNION
        SELECT h.sender_id FROM messages m JOIN agent_dispatch_handoffs h ON h.message_id = m.id
        WHERE m.topic_id = :topic AND m.id < :id AND h.target_id = :sender
        UNION
        SELECT prior.sender_id FROM agent_dispatch_handoffs h
        JOIN agent_dispatch_escalations e ON e.chain_id = h.chain_id
        JOIN agent_dispatch_handoffs prior ON prior.chain_id = e.chain_id
        WHERE h.message_id = :id
    """, {"id": message["id"], "topic": message["topic_id"], "sender": message["sender_id"]})]
