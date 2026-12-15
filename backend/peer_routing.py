"""Route explicit employee posts and completed runtime replies using the same per-chain budget."""
from dataclasses import dataclass, field

from .agent_names import agent_display_name
from .context_manager import MAX_AGENT_HOPS
from .db import insert_message
from .forum import get_message, inline_mentions, resolve_mention_targets
from .peer_escalation import chain_for_message, escalate_chain, publish_escalation, track_handoff
from .presence import PEER_SELECT, available_for_handoff


@dataclass
class Handoff:
    topic_id: int
    message_id: int
    chain_id: int | None
    sender_id: str
    content: str
    targets: list[str]
    escalation: object
    unavailable_mentions: list[str]
    notice_id: int | None = None
    blocked_mentions: list[str] = field(default_factory=list)

    def deliver(self, runtime):
        # The application's event loop runs this after the originating message transaction commits.
        if self.notice_id is not None:
            runtime.hub.publish("message.created", get_message(runtime.db, self.notice_id))
        if self.chain_id is None:
            return
        sender_turn = runtime.active.get(self.sender_id)
        if sender_turn is not None:
            sender_turn.forwarded_targets.update(self.targets)
        for target in self.targets:
            runtime.dispatch(target, self.topic_id, self.content, chain_id=self.chain_id,
                             trigger_message_id=self.message_id)
        publish_escalation(runtime, self.escalation)


def message_targets(connection, channel, sender_id, content, mentions):
    if channel["kind"] == "agent_dm":
        peer = connection.execute(
            f"{PEER_SELECT} WHERE id IN (?, ?) AND id != ?",
            (channel["peer_agent_a"], channel["peer_agent_b"], sender_id),
        ).fetchone()
        if peer is None or not peer["enabled"]:
            return [], []
        if not available_for_handoff(peer):
            return [], [agent_display_name(peer["name"], peer["id"])]
        return [peer["id"]], []
    agents = connection.execute(f"{PEER_SELECT} WHERE id != ? ORDER BY rowid", (sender_id,)).fetchall()
    # Quoted conversation (including a sandbox receipt's task) is not a new mention.
    unquoted = "\n".join(line for line in content.splitlines() if not line.lstrip().startswith(">"))
    inline = inline_mentions(unquoted, agents)
    # Explicit recipients still control dispatch. Report disabled names in either source.
    selected = resolve_mention_targets(mentions, agents) if mentions else inline
    offline = {row["id"]: agent_display_name(row["name"], row["id"]) for row in agents
               if not available_for_handoff(row)}
    mentioned = set(inline).union(selected)
    unavailable = list(dict.fromkeys(name for uid, name in offline.items() if uid in mentioned))
    return [uid for uid in selected if uid not in offline], unavailable


def handoff_budget(connection, chain_id, topic_id, running):
    """Select the chain and its remaining budget under the caller's message write lock."""
    hops, review_id = connection.execute("""
        SELECT coalesce((SELECT hops FROM agent_dispatch_hops WHERE chain_id = ?), 0),
               (SELECT review_message_id FROM agent_dispatch_escalations WHERE chain_id = ?)
    """, (chain_id, chain_id)).fetchone()
    if review_id is None and hops < MAX_AGENT_HOPS:
        return chain_id, MAX_AGENT_HOPS - hops
    if not running:
        return chain_id, 0

    # A tool can post to a different topic from the one that started its turn.
    # Only inherit a release where the old chain actually participated.
    if running.topic_id != topic_id and not connection.execute("""
        SELECT 1 FROM agent_dispatch_handoffs h JOIN messages m ON m.id = h.message_id
        WHERE h.chain_id = ? AND m.topic_id = ? LIMIT 1
    """, (chain_id, topic_id)).fetchone():
        return chain_id, 0

    # Retries also have handoff rows. Once escalated, always measure from the
    # review message so a blocked retry cannot hide a ruling. Before review,
    # account for streamed replies that reserved their IDs before publication.
    after_id, after_time = review_id, 0
    if review_id is None:
        after_id, after_time = connection.execute("""
            SELECT coalesce(max(m.id), ?), coalesce(max(coalesce(m.completed_at, m.created_at)), 0)
            FROM agent_dispatch_handoffs h JOIN messages m ON m.id = h.message_id
            WHERE h.chain_id = ?
        """, (chain_id, chain_id)).fetchone()

    # A Master assignment uses the post ID. An Agora ruling can use a private
    # review's chain. The outgoing reply may have reserved its ID before both.
    release = connection.execute("""
        SELECT b.chain_id, b.hops FROM messages m
        LEFT JOIN agent_dispatch_handoffs h ON h.message_id = m.id AND h.sender_id = 'master'
        JOIN agent_dispatch_hops b ON b.chain_id = coalesce(h.chain_id, m.id)
        WHERE m.topic_id = ? AND m.id > ? AND m.created_at >= ? AND m.status = 'done'
          AND (m.sender_type = 'boss' OR
               (m.sender_type = 'agent' AND m.sender_id = 'master' AND h.chain_id IS NOT NULL))
          AND b.chain_id != ? AND b.hops < ?
          AND NOT EXISTS (SELECT 1 FROM agent_dispatch_escalations e WHERE e.chain_id = b.chain_id)
        ORDER BY m.id DESC LIMIT 1
    """, (topic_id, after_id, after_time, chain_id, MAX_AGENT_HOPS)).fetchone()
    if release:
        return release["chain_id"], MAX_AGENT_HOPS - release["hops"]
    return chain_id, 0


def prepare_handoff(connection, runtime, channel, topic_id, message_id, sender_id, content,
                    *, mentions=(), reply_to=None, final=False):
    if channel["archived"] or channel["kind"] == "dm":
        return None
    targets, unavailable = message_targets(connection, channel, sender_id, content, mentions)
    if not targets or runtime.paused or runtime.closing:
        if not unavailable:
            return None
        notice_id = None
        if final and not targets:
            notice_id = insert_message(connection, topic_id, "system", "system", "Agora", "#64748b",
                                       f"系统提示：{'、'.join(unavailable)} 当前已下线，未触发唤醒。")
        return Handoff(topic_id, message_id, None, sender_id, content, [], None, unavailable, notice_id)
    running = runtime.active.get(sender_id)
    if final and running:
        # A tool post already delivered to these colleagues during the turn.
        targets = [target for target in targets if target not in running.forwarded_targets]
    if not targets:
        return None

    if running:
        chain_id = running.assignment.chain_id or running.message_id
    elif reply_to is not None:
        chain_id = chain_for_message(connection, reply_to) or reply_to
    else:
        chain_id = message_id
    chain_id, remaining = handoff_budget(connection, chain_id, topic_id, running)
    allowed, blocked = targets[:remaining], targets[remaining:]
    if allowed:
        connection.execute("""
            INSERT INTO agent_dispatch_hops (chain_id, hops) VALUES (?, ?)
            ON CONFLICT(chain_id) DO UPDATE SET hops = hops + excluded.hops
        """, (chain_id, len(allowed)))
        track_handoff(connection, chain_id, message_id, sender_id, allowed)
    handoff = Handoff(topic_id, message_id, chain_id, sender_id, content, allowed, None, unavailable)
    if blocked:
        names = dict(connection.execute("SELECT id, name FROM agents"))
        handoff.blocked_mentions = [agent_display_name(names[uid], uid) for uid in blocked]
        handoff.escalation = escalate_chain(connection, chain_id, topic_id, message_id, sender_id, blocked,
                                            blocked_mentions=handoff.blocked_mentions)
        if handoff.escalation is None:
            handoff.notice_id = insert_message(
                connection, topic_id, "system", "system", "Agora", "#64748b",
                f"协作链 #{chain_id} 已达 {MAX_AGENT_HOPS} 轮上限，本条消息未唤醒{'、'.join(handoff.blocked_mentions)}。",
                reply_to_message_id=message_id,
            )
    return handoff
