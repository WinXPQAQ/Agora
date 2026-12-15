"""Persist runtime incidents, their repair assignments, and required notifications."""
import asyncio
import logging
import time
from datetime import datetime

from fastapi import APIRouter, HTTPException, Query, Request

from .agent_names import agent_display_name
from .db import ensure_stream_topic, insert_message, insert_topic
from .forum import publish_post
from .notifier import delivery_result, send_bridges
from .presence import current_presence
from .rhythm_engine import SHANGHAI

router = APIRouter()
logger = logging.getLogger(__name__)
CORE_AGENTS = {"master", "gpt-agora"}
MAX_DELIVERY_ATTEMPTS = 3
WECHAT_BAD_GATEWAY = "WeChat HTTP 502"


def next_id(connection, now):
    prefix = datetime.fromtimestamp(now, SHANGHAI).strftime("ERR-%Y%m%d-")
    last = connection.execute(
        "SELECT id FROM incidents WHERE id GLOB ? ORDER BY length(id) DESC, id DESC LIMIT 1",
        (prefix + "*",),
    ).fetchone()
    sequence = int(last["id"][len(prefix):], 16) + 1 if last else 1
    return f"{prefix}{sequence:04X}"


def enqueue_notice(connection, incident_id, event, title, body):
    connection.execute("""
        INSERT INTO incident_wechat (incident_id, event, title, body) VALUES (?, ?, ?, ?)
    """, (incident_id, event, title, body))


def resolve(connection, incident, name, actor, now):
    connection.execute("""
        UPDATE incidents SET status = 'resolved', resolved_at = ?, resolved_by = ? WHERE id = ?
    """, (now, actor, incident["id"]))
    title = f"[{incident['id']}] {name} 已恢复"
    enqueue_notice(connection, incident["id"], "resolved", title, f"恢复已验证，确认人：{actor}。")


class Incidents:
    def __init__(self, runtime):
        self.runtime = runtime
        self.db = runtime.db
        self.wake = asyncio.Event()
        # RuntimeManager also retires any in-flight streaming turns left by the previous process.
        with self.db.connect(write=True) as connection:
            connection.execute("""
                UPDATE incidents SET repair_state = 'pending' WHERE status = 'open' AND repair_state = 'dispatched'
            """)
        self.worker = asyncio.create_task(self.run())

    async def close(self):
        self.worker.cancel()
        await asyncio.gather(self.worker, return_exceptions=True)

    def finish_turn(self, connection, turn, status, summary, now):
        """Called within the same BEGIN IMMEDIATE transaction as the final agent/message state."""
        parent = None
        if turn.assignment.chain_id is not None:
            parent = connection.execute(
                "SELECT * FROM incidents WHERE repair_message_id = ?", (turn.assignment.chain_id,),
            ).fetchone()
        if turn.assignment.repair_id:
            state = {"done": "completed", "error": "failed", "interrupted": "interrupted"}[status]
            if status == "interrupted" and (self.runtime.paused or self.runtime.closing):
                state = "pending"
            connection.execute("UPDATE incidents SET repair_state = ? WHERE id = ?", (state, turn.assignment.repair_id))
        incident = connection.execute(
            "SELECT * FROM incidents WHERE agent_id = ? AND status = 'open'", (turn.agent_id,),
        ).fetchone()
        if status == "done" and incident and (turn.mode == "live" or incident["run_mode"] == "sandbox"):
            resolve(connection, incident, agent_display_name(turn.agent["name"], turn.agent_id), turn.agent_id, now)
        if status != "error":
            return None
        if incident:
            connection.execute("""
                UPDATE incidents SET last_failed_at = ?, failure_count = failure_count + 1, error_summary = ?,
                    run_mode = CASE WHEN ? = 'live' THEN 'live' ELSE run_mode END WHERE id = ?
            """, (now, summary[:2000], turn.mode, incident["id"]))
            return None

        incident_id = next_id(connection, now)
        assignee = "master" if turn.agent_id == "gpt-agora" else "gpt-agora"
        # If a mutual repair itself fails, both cores have already been involved.
        repair_state = "suppressed" if parent and parent["agent_id"] in CORE_AGENTS else "pending"
        connection.execute("""
            INSERT INTO incidents (id, agent_id, assigned_to, error_summary, created_at, last_failed_at,
                                   source_message_id, repair_state, run_mode)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (incident_id, turn.agent_id, assignee, summary[:2000], now, now, turn.message_id, repair_state, turn.mode))
        if turn.agent_id in CORE_AGENTS:
            detail = f"已指派给 {assignee}。" if repair_state == "pending" else "双核互修也已失败，请人工介入。"
            enqueue_notice(
                connection, incident_id, "failed",
                f"[{incident_id}] {agent_display_name(turn.agent['name'], turn.agent_id)} 运行失败",
                f"{detail}\n{summary[:1200]}",
            )
        return incident_id

    def dispatch_pending(self):
        runtime = self.runtime
        if runtime.paused or runtime.closing:
            return
        pending = self.db.all("""
            SELECT i.id, i.assigned_to FROM incidents i
            JOIN agents a ON a.id = i.assigned_to AND a.enabled
            WHERE i.status = 'open' AND i.repair_state = 'pending' ORDER BY i.created_at, i.id
        """)
        for candidate in pending:
            assignee = candidate["assigned_to"]
            if assignee in runtime.active or assignee in runtime.retiring or assignee in runtime.suspended_agents:
                continue
            with self.db.connect(write=True) as connection:
                ticket = connection.execute("""
                    SELECT * FROM incidents
                    WHERE id = ? AND status = 'open' AND repair_state = 'pending'
                """, (candidate["id"],)).fetchone()
                if not ticket:
                    continue
                message_id = ticket["repair_message_id"]
                if message_id is None:
                    title = f"[{ticket['id']}] {ticket['agent_id']} 故障排查"
                    channel = connection.execute("""
                        SELECT * FROM channels WHERE NOT archived AND (
                            (slug = 'infra-ops' AND kind IN ('public', 'quiet_sync')) OR
                            (kind = 'dm' AND dm_agent_id = ?)
                        )
                        ORDER BY kind = 'dm' LIMIT 1
                    """, (assignee,)).fetchone()
                    if channel is None:
                        continue
                    if channel["kind"] == "dm":
                        topic_id, created = ensure_stream_topic(connection, channel)
                    else:
                        topic_id = insert_topic(connection, channel["id"], title, "system", "system")
                        created = True
                    content = (
                        f"{title}\n故障消息 #{ticket['source_message_id']}。"
                        f"请排查并验证员工真实运行恢复后执行 hq-cli resolve {ticket['id']}。\n"
                        f"运行错误摘要：\n{ticket['error_summary']}"
                    )
                    message_id = insert_message(connection, topic_id, "system", "system", "Agora 运维", "#64748b", content)
                else:
                    topic_id, content = connection.execute(
                        "SELECT topic_id, content_md FROM messages WHERE id = ?", (message_id,),
                    ).fetchone()
                connection.execute("""
                    UPDATE incidents SET repair_state = 'dispatched', repair_message_id = ? WHERE id = ?
                """, (message_id, ticket["id"]))
            try:
                if ticket["repair_message_id"] is None:
                    publish_post(runtime, topic_id, message_id, created=created)
                result = runtime.dispatch(assignee, topic_id, content, chain_id=message_id, repair_id=ticket["id"])
                if result == "started":
                    continue
            except Exception:
                logger.exception("Could not dispatch incident %s", ticket["id"])
            with self.db.connect(write=True) as connection:
                connection.execute("UPDATE incidents SET repair_state = 'pending' WHERE id = ?", (ticket["id"],))

    async def send_next(self):
        notifier = self.runtime.notifier
        if notifier is None:
            return False
        with self.db.connect(write=True) as connection:
            # A recovery follows its own alert, including after a bridge outage or service restart.
            item = connection.execute("""
                SELECT n.*, m.topic_id, c.kind AS source_kind FROM incident_wechat n
                JOIN incidents i ON i.id = n.incident_id
                LEFT JOIN messages m ON m.id = i.source_message_id
                LEFT JOIN topics t ON t.id = m.topic_id
                LEFT JOIN channels c ON c.id = t.channel_id
                WHERE n.delivery_state IN ('wechat', 'ntfy') AND n.sent_at IS NULL AND n.next_attempt_at <= ?
                AND NOT EXISTS (SELECT 1 FROM incident_wechat prior WHERE prior.incident_id = n.incident_id
                                AND prior.id < n.id AND prior.sent_at IS NULL
                                AND prior.delivery_state IN ('wechat', 'ntfy'))
                ORDER BY n.id LIMIT 1
            """, (time.time(),)).fetchone()
            if not item:
                return False
            # This persistent queue bypasses Notifier.deliver. Keep repair dispatch
            # intact, but silence both failure and recovery, including old retries.
            if item["source_kind"] == "agent_dm":
                connection.execute("UPDATE incident_wechat SET delivery_state = 'suppressed' WHERE id = ?",
                                   (item["id"],))
                return True
            channel = item["delivery_state"]
            wechat = channel == "wechat"
            counter = "attempts" if wechat else "fallback_attempts"
            on_failure = "ntfy" if wechat else "exhausted"
            attempt = item[counter] + 1
            # Old rows and interrupted final attempts may already have used the channel's budget.
            if attempt > MAX_DELIVERY_ATTEMPTS or (wechat and item["last_error"] == WECHAT_BAD_GATEWAY):
                connection.execute("""
                    UPDATE incident_wechat SET delivery_state = ?, next_attempt_at = 0 WHERE id = ?
                """, (on_failure, item["id"]))
                return True
            connection.execute(f"""
                UPDATE incident_wechat SET next_attempt_at = ?, {counter} = ? WHERE id = ?
            """, (time.time() + 30, attempt, item["id"]))

        title, body = item["title"], item["body"]
        if wechat:
            # Keep the existing SQLite stage name for outstanding notices.
            ok, detail = await send_bridges(notifier, title, body)
        else:
            ok, detail = await delivery_result(notifier.send_incident_ntfy(title, body, topic_id=item["topic_id"]))

        now = time.time()
        state = channel
        retry_at = 0
        if ok:
            state = "sent" if wechat else "fallback_sent"
        elif wechat or attempt == MAX_DELIVERY_ATTEMPTS:
            # Persist the handoff before the next immediate iteration. Retries
            # after an ntfy failure must never re-send to QQ or WeChat.
            state = on_failure
        else:
            retry_at = now + 10 * 2 ** (attempt - 1)
        with self.db.connect(write=True) as connection:
            # A later claim can own this row if our lease expired while sending.
            saved = connection.execute(f"""
                UPDATE incident_wechat SET delivery_state = ?, sent_at = ?, last_error = ?, next_attempt_at = ?
                WHERE id = ? AND delivery_state = ? AND {counter} = ?
            """, (state, now if ok else None, "" if ok else detail, retry_at, item["id"], channel, attempt))
        if saved.rowcount and item["event"] == "failed" and (ok or state == "exhausted"):
            notifier.record_core_alert(title, body, item["topic_id"], ok, detail)
        return True

    async def run(self):
        while True:
            self.wake.clear()
            try:
                self.dispatch_pending()
                while await self.send_next():
                    pass
            except Exception:
                logger.exception("Incident dispatch or delivery failed")
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=10)
            except TimeoutError:
                pass


@router.get("/api/incidents")
async def list_incidents(request: Request, limit: int = Query(100, ge=1, le=500)):
    return [dict(row) for row in request.app.state.db.all(
        "SELECT * FROM incidents ORDER BY created_at DESC, id DESC LIMIT ?", (limit,),
    )]


@router.post("/api/incidents/{incident_id}/resolve")
@router.post("/api/agent/incidents/{incident_id}/resolve")
async def resolve_incident(incident_id: str, request: Request):
    agent = request.state.agent
    db = request.app.state.db
    with db.connect(write=True) as connection:
        incident = connection.execute("""
            SELECT i.*, a.name FROM incidents i JOIN agents a ON a.id = i.agent_id WHERE i.id = ?
        """, (incident_id,)).fetchone()
        if not incident or (agent and incident["assigned_to"] != agent["id"]):
            raise HTTPException(404, "Incident not found")
        if incident["status"] == "open":
            resolve(
                connection, incident,
                agent_display_name(incident["name"], incident["agent_id"]),
                agent["id"] if agent else "Master", time.time(),
            )
        result = connection.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
    request.app.state.runtime.incidents.wake.set()
    if incident["status"] == "open":
        agent_id = incident["agent_id"]
        request.app.state.hub.publish("agent.presence", {"agent_id": agent_id, "presence": current_presence(db, agent_id)})
    return dict(result)
