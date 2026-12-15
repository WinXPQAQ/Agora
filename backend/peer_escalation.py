from dataclasses import dataclass

from .agent_names import agent_display_name
from .context_manager import MAX_AGENT_HOPS
from .db import create_dm, insert_decision, insert_message, insert_topic
from .forum import get_decision, publish_post


REVIEW_INSTRUCTIONS = (
    f"请审阅本条 {MAX_AGENT_HOPS} 轮争议。低～中风险分歧请直接裁决，将结论和执行要求发给对应员工继续执行。"
    "若确需 Master 拍板，请先整理背景、2～3 个明确方案及各自利弊、你的推荐及理由，再手动提交 Master 拍板台。"
)


def track_handoff(connection, chain_id, message_id, sender_id, targets):
    connection.executemany("""
        INSERT INTO agent_dispatch_handoffs (chain_id, message_id, sender_id, target_id) VALUES (?, ?, ?, ?)
        ON CONFLICT(message_id, target_id) DO NOTHING
    """, ((chain_id, message_id, sender_id, target) for target in targets))


def chain_for_message(connection, message_id):
    row = connection.execute("""
        SELECT chain_id FROM agent_dispatch_handoffs WHERE message_id = ?
        UNION ALL SELECT chain_id FROM agent_dispatch_hops WHERE chain_id = ? LIMIT 1
    """, (message_id, message_id)).fetchone()
    return row["chain_id"] if row else None


@dataclass(frozen=True)
class Escalation:
    source_topic_id: int
    notice_id: int
    review_topic_id: int
    review_message_id: int
    decision_id: int | None


def private_review_channel(connection, agent_id):
    row = connection.execute("SELECT id FROM channels WHERE kind = 'dm' AND dm_agent_id = ?", (agent_id,)).fetchone()
    if row:
        return row["id"]
    agent = connection.execute("SELECT name FROM agents WHERE id = ?", (agent_id,)).fetchone()
    return create_dm(connection, agent_id, agent["name"])


def fallback_decision(connection, chain_id, source_topic_id, review_topic_id):
    review = connection.execute("""
        SELECT c.dm_agent_id FROM topics t JOIN channels c ON c.id = t.channel_id WHERE t.id = ?
    """, (review_topic_id,)).fetchone()
    brief = (
        f"总管 Agora 账号不可用，话题 #{source_topic_id} 的协作链 #{chain_id} "
        f"已达到 {MAX_AGENT_HOPS} 轮。请 Master 指定处理人，或恢复总管账号后转交 Agora 审阅。"
    )
    return insert_decision(connection, review_topic_id, review["dm_agent_id"],
                           f"请指定争议处理人 · 话题 #{source_topic_id}", brief, [], "")


def escalate_chain(connection, chain_id, topic_id, message_id, sender_id, blocked_targets, *, blocked_mentions=()):
    # Called under the same BEGIN IMMEDIATE as the blocked post/final reply. Record it
    # even on retries so a quoted reply continues to use the exhausted chain.
    track_handoff(connection, chain_id, message_id, sender_id, blocked_targets)
    if connection.execute("SELECT 1 FROM agent_dispatch_escalations WHERE chain_id = ?", (chain_id,)).fetchone():
        return None
    source = connection.execute("SELECT title FROM topics WHERE id = ?", (topic_id,)).fetchone()
    master = connection.execute("SELECT enabled FROM agents WHERE id = 'master'").fetchone()
    available = master is not None and master["enabled"]
    destination = "总管 Agora" if available else "Master 拍板台"
    title = f"协作裁决 · 话题 #{topic_id} · {source['title'][:120]}"
    owner = "master" if master is not None else sender_id
    review_topic_id = insert_topic(connection, private_review_channel(connection, owner), title, "system", "system")
    if available:
        content = f"{REVIEW_INSTRUCTIONS}\n\n{chain_summary(connection, chain_id, topic_id, source['title'])}"
        decision_id = None
    else:
        content = f"总管 Agora 账号不可用，协作链 #{chain_id}（来源话题 #{topic_id}）已转交 Master 拍板台指定处理人。"
        decision_id = fallback_decision(connection, chain_id, topic_id, review_topic_id)
    review_message_id = insert_message(connection, review_topic_id, "system", "system", "Agora", "#64748b", content)
    notice = f"协作链 #{chain_id} 已达到 {MAX_AGENT_HOPS} 轮，自动互传已停止。"
    if blocked_mentions:
        notice += f"本条消息未唤醒{'、'.join(blocked_mentions)}。"
    notice += f"已提交{destination}裁决（话题 #{review_topic_id}）。"
    notice_id = insert_message(connection, topic_id, "system", "system", "Agora", "#64748b", notice,
                               reply_to_message_id=message_id)
    connection.execute("""
        INSERT INTO agent_dispatch_escalations (chain_id, source_topic_id, review_message_id, decision_id, pending_dispatch)
        VALUES (?, ?, ?, ?, ?)
    """, (chain_id, topic_id, review_message_id, decision_id, available))
    return Escalation(topic_id, notice_id, review_topic_id, review_message_id, decision_id)


def chain_summary(connection, chain_id, topic_id, title):
    participant_ids = [r["id"] for r in connection.execute("""
        SELECT sender_id AS id FROM agent_dispatch_handoffs WHERE chain_id = ?
        UNION SELECT target_id FROM agent_dispatch_handoffs WHERE chain_id = ? ORDER BY id
    """, (chain_id, chain_id))]
    name_map = {
        r["id"]: agent_display_name(r["name"], r["id"])
        for r in connection.execute("SELECT id, name FROM agents")
    }
    participants = [name_map.get(pid, pid) for pid in participant_ids]
    # Only Agora's private review includes excerpts, limited to this chain.
    recent = connection.execute("""
        SELECT id, sender_id, sender_name, topic_id, content_md FROM messages
        WHERE id IN (SELECT message_id FROM agent_dispatch_handoffs WHERE chain_id = ?)
        ORDER BY id DESC
    """, (chain_id,)).fetchall()
    excerpts, counts = [], {}
    for row in recent:
        author = row["sender_id"]
        if counts.get(author, 0) >= 2:
            continue
        counts[author] = counts.get(author, 0) + 1
        text = " ".join(row["content_md"].split()) or "（附件）"
        excerpt = text if len(text) <= 240 else text[:239] + "…"
        sender_label = agent_display_name(row["sender_name"], row["sender_id"])
        excerpts.append(f"- {sender_label}（话题 #{row['topic_id']}，消息 #{row['id']}） {excerpt}")
    return (
        f"来源话题 #{topic_id}「{title}」，协作链 #{chain_id}。\n"
        f"参与员工：{', '.join(participants)}。已完成 {MAX_AGENT_HOPS} 次自动唤醒，仍有继续交互请求。\n\n"
        "最近观点：\n" + "\n".join(reversed(excerpts))
    )


def dispatch_pending_reviews(runtime):
    if runtime.paused or runtime.closing:
        return
    rows = runtime.db.all("""
        SELECT e.chain_id, e.source_topic_id, m.id, m.topic_id, m.content_md,
               EXISTS (SELECT 1 FROM agents WHERE id = 'master' AND enabled) AS available
        FROM agent_dispatch_escalations e
        JOIN messages m ON m.id = e.review_message_id
        WHERE e.pending_dispatch ORDER BY m.id
    """)
    for row in rows:
        # A crash after start() wrote the streaming row must not assign the case twice.
        started = runtime.db.one("SELECT 1 FROM messages WHERE topic_id = ? AND sender_type = 'agent' AND sender_id = 'master'",
                                 (row["topic_id"],))
        if not started:
            if not row["available"]:
                divert_pending_review(runtime, row)
                continue
            if "master" in runtime.active or "master" in runtime.retiring or "master" in runtime.suspended_agents:
                return
            content = row["content_md"]
            if not content.startswith(REVIEW_INSTRUCTIONS):
                content = f"{REVIEW_INSTRUCTIONS}\n\n{content}"  # Pending review from an earlier release.
            if runtime.dispatch("master", row["topic_id"], content, chain_id=row["id"]) != "started":
                return
        with runtime.db.connect(write=True) as connection:
            connection.execute("UPDATE agent_dispatch_escalations SET pending_dispatch = 0 WHERE review_message_id = ?", (row["id"],))
        if not started:
            return


def divert_pending_review(runtime, row):
    with runtime.db.connect(write=True) as connection:
        claimed = connection.execute("""
            UPDATE agent_dispatch_escalations SET pending_dispatch = 0 WHERE chain_id = ? AND pending_dispatch
        """, (row["chain_id"],))
        if not claimed.rowcount:
            return
        decision_id = fallback_decision(connection, row["chain_id"], row["source_topic_id"], row["topic_id"])
        connection.execute("UPDATE agent_dispatch_escalations SET decision_id = ? WHERE chain_id = ?",
                           (decision_id, row["chain_id"]))
        notice_id = insert_message(connection, row["source_topic_id"], "system", "system", "Agora", "#64748b",
                                   f"总管 Agora 账号不可用，协作链 #{row['chain_id']} 已转交 Master 拍板台指定处理人。")
    publish_post(runtime, row["source_topic_id"], notice_id)
    publish_decision(runtime, decision_id)


def publish_decision(runtime, decision_id):
    decision = get_decision(runtime.db, decision_id)
    runtime.hub.publish("decision.created", decision)
    if runtime.notifier:
        runtime.notifier.schedule("decision", decision["title"], decision["summary_md"], decision["topic_id"])


def publish_escalation(runtime, escalation):
    if escalation is None:
        return
    publish_post(runtime, escalation.source_topic_id, escalation.notice_id)
    publish_post(runtime, escalation.review_topic_id, escalation.review_message_id, created=True)
    if escalation.decision_id:
        publish_decision(runtime, escalation.decision_id)
    else:
        dispatch_pending_reviews(runtime)
