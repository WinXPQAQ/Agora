import asyncio
import hashlib
import importlib.util
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from pathlib import Path

from .agent_names import agent_display_name
from .config import BRIDGE_DIR
from .codex_runtime import CodexTurnEvents
from .context_manager import agent_instructions, build_prompt_history
from .db import (
    TOPIC_FIELDS, delete_prompt_checkpoint, insert_message, retire_ack_placeholder,
    topic_json, upsert_prompt_checkpoint,
)
from .forum import get_message, has_acknowledged, is_quiet_ack_content, publish_post
from .hermes_manager import HermesManager
from .incidents import CORE_AGENTS, Incidents
from .memory_store import MemoryFingerprint
from .peer_escalation import dispatch_pending_reviews
from .peer_routing import prepare_handoff
from .presence import current_presence, remote_online
from .projects import acknowledge_reminders, project_context
from .session_health import codex_compaction_limit, inspect_native_session

logger = logging.getLogger(__name__)

SANDBOX_STEPS = (
    "正在读取话题和最新任务。",
    "正在核对上下文并整理处理方案。",
    "正在整理交付结果。",
)


@dataclass
class Assignment:
    topic_id: int
    content: str
    chain_id: int | None = None
    repair_id: str | None = None
    trigger_message_id: int | None = None
    reply_to_message_id: int | None = None


@dataclass(frozen=True)
class PromptCheckpoint:
    provider: str
    session_id: str
    topic_id: int
    memory_fingerprints: dict[str, MemoryFingerprint]
    role: str
    last_seen_msg_id: int
    last_revision: int
    last_output_msg_id: int

    def memory_fingerprints_json(self) -> str:
        return json.dumps(
            {
                name: {"digest": fp.digest, "chars": fp.chars, "blocks": fp.blocks.hex()}
                for name, fp in self.memory_fingerprints.items()
            },
            ensure_ascii=False,
        )

    @classmethod
    def from_row(cls, row) -> "PromptCheckpoint":
        raw = json.loads(row["memory_fingerprints_json"])
        if not isinstance(raw, dict):
            raise ValueError("memory_fingerprints_json must be a JSON object")
        fingerprints: dict[str, MemoryFingerprint] = {}
        for name, item in raw.items():
            if not isinstance(name, str) or not isinstance(item, dict):
                raise ValueError("Invalid memory fingerprint entry")
            digest, chars, blocks = item["digest"], item["chars"], item["blocks"]
            if (not isinstance(digest, str) or not isinstance(chars, int)
                    or isinstance(chars, bool) or not isinstance(blocks, str)):
                raise ValueError("Invalid memory fingerprint fields")
            fingerprints[name] = MemoryFingerprint(digest=digest, chars=chars, blocks=bytes.fromhex(blocks))
        return cls(
            provider=row["provider"],
            session_id=row["session_id"],
            topic_id=row["topic_id"],
            memory_fingerprints=fingerprints,
            role=row["role"],
            last_seen_msg_id=row["last_seen_msg_id"],
            last_revision=row["last_revision"],
            last_output_msg_id=row["last_output_msg_id"],
        )


@dataclass
class Turn:
    agent: dict
    assignment: Assignment
    message_id: int
    started_at: float
    mode: str
    last_activity_at: float = 0.0
    task: asyncio.Task | None = None
    steering: list[str] = field(default_factory=list)
    forwarded_targets: set[str] = field(default_factory=set)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    prompt_checkpoint: PromptCheckpoint | None = None
    project: dict | None = None
    streamed_chunks: list[str] = field(default_factory=list)

    def __post_init__(self):
        if not self.last_activity_at:
            self.last_activity_at = self.started_at

    @property
    def agent_id(self):
        return self.agent["id"]

    @property
    def topic_id(self):
        return self.assignment.topic_id

    def project_snapshot(self, db):
        # Resolve once for the session choice, native retries and delivery ack.
        if self.project is None:
            snapshot = project_context(db, self.agent_id, self.topic_id)
            self.project = {**snapshot, "reminders": snapshot["reminders"][:3]}
        return self.project

    @property
    def project_memory_key(self):
        # An empty scope and an unpublished project must also survive a restart.
        return f"project:{self.project['scope']}/PROJECT_MEMORY.md"

    @property
    def session_scope_key(self):
        return f"project_session:{self.agent_id}:{self.agent['provider']}"

    def bind_session_scope(self, connection, session_id):
        # The incremental checkpoint is intentionally discarded on failure or
        # interruption. A resumable native thread still retains the old prompt.
        connection.execute("""
            INSERT INTO settings(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value WHERE value != excluded.value
        """, (self.session_scope_key, json.dumps([session_id, self.project_memory_key])))


class RuntimeManager:
    def __init__(self, db, hub, *, memory=None, notifier=None, remote_workers=None):
        self.db = db
        self.hub = hub
        self.memory = memory
        self.notifier = notifier
        self.remote_workers = remote_workers
        self.loop = asyncio.get_running_loop()
        self.step = max(0, float(os.getenv("AGORA_SANDBOX_STEP_MS", "180"))) / 1000
        self.pending = defaultdict(deque)
        self.active = {}
        self.retiring = {}
        self.suspended_agents = set()
        self.paused = db.setting("global_paused") == "true"
        self.mode = db.setting("runtime_mode")
        self.native = None
        # Load persisted prompt checkpoints so restarts continue incremental context.
        self.prompt_checkpoints: dict[str, PromptCheckpoint] = {}
        self.closing = False
        with db.connect(write=True) as connection:
            now = time.time()
            connection.execute("""
                UPDATE messages SET status = 'interrupted', completed_at = ?,
                    duration_ms = max(0, CAST((? - created_at) * 1000 AS INTEGER))
                WHERE status = 'streaming'
            """, (now, now))
            connection.execute("""
                DELETE FROM agent_prompt_checkpoints
                WHERE agent_id IN (SELECT id FROM agents WHERE status = 'working')
            """)
            connection.execute("""
                UPDATE agents SET status = 'idle', current_task = '', started_at = NULL, active_topic_id = NULL
                WHERE status = 'working'
            """)
            self._load_prompt_checkpoints(connection)
        self.incidents = Incidents(self)
        self.loop.call_soon(dispatch_pending_reviews, self)

    def _load_prompt_checkpoints(self, connection):
        rows = connection.execute("SELECT * FROM agent_prompt_checkpoints").fetchall()
        corrupt_ids = []
        for row in rows:
            agent_id = row["agent_id"]
            try:
                self.prompt_checkpoints[agent_id] = PromptCheckpoint.from_row(row)
            except (ValueError, KeyError, TypeError):
                logger.warning("Ignoring corrupt prompt checkpoint for %s", agent_id)
                corrupt_ids.append((agent_id,))
        if corrupt_ids:
            connection.executemany("DELETE FROM agent_prompt_checkpoints WHERE agent_id = ?", corrupt_ids)

    def state(self):
        return {"global_paused": self.paused, "runtime_mode": self.mode}

    def set_paused(self, paused):
        self.db.set_setting("global_paused", json.dumps(paused))
        self.paused = paused
        if paused:
            self.stop_all()
        else:
            self.loop.call_soon(dispatch_pending_reviews, self)
        self.incidents.wake.set()
        self.hub.publish("system.state", self.state())

    def set_mode(self, mode):
        if mode == "live" and self.native is None:
            self.native = LiveBridge()
        if self.mode != mode:
            self.db.set_setting("runtime_mode", mode)
            self.mode = mode
            self.stop_all()
        self.hub.publish("system.state", self.state())

    def dispatch(self, agent_id, topic_id, content, *, steer=False, chain_id=None, repair_id=None,
                 trigger_message_id=None, reply_to_message_id=None):
        if self.paused or self.closing:
            return "paused"
        agent = self.db.one("SELECT * FROM agents WHERE id = ?", (agent_id,))
        if agent is None or not agent["enabled"]:
            return "unavailable"
        if remote_online(agent) is False:
            # A system notice is neither an employee reply nor a failed turn.
            name = agent_display_name(agent["name"], agent_id)
            with self.db.connect(write=True) as connection:
                notice = insert_message(
                    connection, topic_id, "system", "system", "Agora", "#64748b",
                    f"{name} 当前离线，任务未派发。请在设备上线后重试。",
                    reply_to_message_id=reply_to_message_id,
                )
            publish_post(self, topic_id, notice)
            return "offline"
        active = self.active.get(agent_id)
        can_steer = active and (active.mode != "live" or active.agent["provider"] not in ("hermes", "remote_worker"))
        if steer and can_steer and active.topic_id == topic_id:
            active.steering.append(content)
            self.trace(active, "steer", "收到 Master 的中段指令。")
            return "steered"
        assignment = Assignment(topic_id, content, chain_id, repair_id, trigger_message_id, reply_to_message_id)
        if active or agent_id in self.retiring or agent_id in self.suspended_agents:
            self.pending[agent_id].append(assignment)
            return "queued"
        self.start(dict(agent), assignment)
        return "started"

    def start(self, agent, assignment):
        now = time.time()
        task_text = assignment.content.strip()[:180]
        agent_id = agent["id"]
        mode = "sandbox" if agent["is_sandbox"] else self.mode
        with self.db.connect(write=True) as connection:
            message_id = insert_message(
                connection, assignment.topic_id, "agent", agent_id, agent_display_name(agent["name"], agent_id),
                agent["avatar_color"], "", status="streaming", now=now,
                reply_to_message_id=assignment.reply_to_message_id,
            )
            connection.execute("""
                UPDATE agents SET status = 'working', current_task = ?, started_at = ?, active_topic_id = ?
                WHERE id = ?
            """, (task_text, now, assignment.topic_id, agent_id))
        turn = Turn(agent, assignment, message_id, now, mode)
        self.active[agent_id] = turn
        self.agent_status(agent_id, "working", task_text, assignment.topic_id, now)
        self.message_event(turn, "message.created")
        self.topic_event(turn.topic_id)
        turn.task = asyncio.create_task(self.run(turn))

    async def run(self, turn):
        try:
            if turn.mode == "sandbox":
                content = await self.run_sandbox(turn)
                self.finish(turn, "done", content)
            elif turn.agent["provider"] == "remote_worker":
                result = await RemoteWorkerRuntime(self.remote_workers).run(self, turn)
                if result and not turn.stop.is_set():
                    ok, content, session_id, interrupted = result
                    status = "interrupted" if interrupted else "done" if ok else "error"
                    self.finish(turn, status, content, session_id)
            else:
                if self.native is None:
                    self.native = LiveBridge()
                result = await self.native.run(self, turn)
                if result and not turn.stop.is_set():
                    ok, content, session_id, interrupted = result
                    status = "interrupted" if interrupted else "done" if ok else "error"
                    self.finish(turn, status, content, session_id)
        except asyncio.CancelledError:
            self.finish(turn, "interrupted", "已中止当前轮次。")
            raise
        except Exception:
            logger.exception("Agora turn failed for %s", turn.agent_id)
            self.finish(turn, "error", "运行失败，请查看 Agora 服务日志。")
        finally:
            if self.retiring.get(turn.agent_id) is turn:
                del self.retiring[turn.agent_id]
            self.start_next(turn.agent_id)
            self.incidents.wake.set()

    async def run_sandbox(self, turn):
        for step in SANDBOX_STEPS:
            self.trace(turn, "step", step)
            await asyncio.sleep(self.step)
        name = agent_display_name(turn.agent["name"], turn.agent_id)
        quoted_task = "\n".join("> " + line for line in turn.assignment.content.splitlines())
        content = (
            f"**{name} · 沙箱回执**\n\n"
            f"已梳理任务：\n\n{quoted_task}\n\n"
            "建议先明确验收条件，再按优先级验证并回报结果。"
        )
        if turn.steering:
            notes = "\n".join("> " + line for note in turn.steering for line in note.splitlines())
            content += f"\n\n**根据 Master 的中段指令调整处理方案**\n{notes}"
        return content

    def start_next(self, agent_id):
        if (self.paused or self.closing or agent_id in self.active or agent_id in self.retiring
                or agent_id in self.suspended_agents):
            return
        pending = self.pending.get(agent_id)
        if not pending:
            self.pending.pop(agent_id, None)
            if agent_id == "master":
                dispatch_pending_reviews(self)
            return
        assignment = pending.popleft()
        if not pending:
            del self.pending[agent_id]
        agent = self.db.one("SELECT * FROM agents WHERE id = ? AND enabled", (agent_id,))
        if agent is not None:
            if remote_online(agent) is False:
                name = agent_display_name(agent["name"], agent_id)
                with self.db.connect(write=True) as connection:
                    notice = insert_message(
                        connection, assignment.topic_id, "system", "system", "Agora", "#64748b",
                        f"{name} 当前离线，任务未派发。请在设备上线后重试。",
                        reply_to_message_id=assignment.reply_to_message_id,
                    )
                publish_post(self, assignment.topic_id, notice)
                self.start_next(agent_id)
                return
            self.start(dict(agent), assignment)

    def interrupt(self, agent_id, *, failure=None):
        self.pending.pop(agent_id, None)
        turn = self.active.get(agent_id)
        if turn is None:
            return False
        turn.stop.set()
        if turn.mode == "sandbox":
            turn.task.cancel()
        else:
            self.retiring[agent_id] = turn
        self.finish(turn, "error" if failure else "interrupted", failure or "已中止当前轮次。")
        return True

    def stop_all(self):
        self.pending.clear()
        for agent_id in list(self.active):
            self.interrupt(agent_id)

    async def close(self):
        self.closing = True
        tasks = {turn.task for turn in (*self.active.values(), *self.retiring.values())}
        self.stop_all()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.incidents.close()

    def finish(self, turn, status, content, session_id=None):
        if self.active.get(turn.agent_id) is not turn:
            return
        handoff = None
        checkpoint = turn.prompt_checkpoint
        saved_checkpoint = None
        with self.db.connect(write=True) as connection:
            now = time.time()
            duration = max(0, int((now - turn.started_at) * 1000))
            has_ack = status == "done" and has_acknowledged(
                connection, turn.agent_id, turn.assignment.trigger_message_id,
            )
            if status == "done" and not content.strip() and not has_ack:
                status = "error"
                content = "专家运行失败：本轮已完成，但没有最终正文或对来源消息的 👌 确认。"
            silent_ack = has_ack and is_quiet_ack_content(content)
            agent_state = "error" if status == "error" else "idle"
            if silent_ack:
                retire_ack_placeholder(connection, turn.message_id)
            else:
                connection.execute("""
                    UPDATE messages SET status = ?, content_md = ?, duration_ms = ?, completed_at = ? WHERE id = ?
                """, (status, content, duration, now, turn.message_id))
                if status == "done" and content.strip():
                    channel = connection.execute("""
                        SELECT c.* FROM channels c JOIN topics t ON t.channel_id = c.id WHERE t.id = ?
                    """, (turn.topic_id,)).fetchone()
                    handoff = prepare_handoff(connection, self, channel, turn.topic_id, turn.message_id,
                                              turn.agent_id, content, final=True)
            connection.execute("UPDATE topics SET last_activity_at = ? WHERE id = ?", (now, turn.topic_id))
            connection.execute("""
                UPDATE agents SET status = ?, current_task = '', started_at = NULL, active_topic_id = NULL,
                    session_id = CASE WHEN provider = ? THEN coalesce(?, session_id) ELSE session_id END
                WHERE id = ?
            """, (agent_state, turn.agent["provider"], session_id, turn.agent_id))
            if turn.mode == "live" and checkpoint is not None:
                if session_id:
                    turn.bind_session_scope(connection, session_id)
                if status == "done" and turn.project["reminders"]:
                    acknowledge_reminders(connection, turn.agent_id, turn.project["reminders"])
            if (turn.mode == "live" and status == "done" and session_id and checkpoint is not None
                    and (not checkpoint.session_id or checkpoint.session_id == session_id)):
                saved_checkpoint = replace(checkpoint, session_id=session_id)
                upsert_prompt_checkpoint(
                    connection,
                    turn.agent_id,
                    provider=saved_checkpoint.provider,
                    session_id=saved_checkpoint.session_id,
                    topic_id=saved_checkpoint.topic_id,
                    memory_fingerprints_json=saved_checkpoint.memory_fingerprints_json(),
                    role=saved_checkpoint.role,
                    last_seen_msg_id=saved_checkpoint.last_seen_msg_id,
                    last_revision=saved_checkpoint.last_revision,
                    last_output_msg_id=saved_checkpoint.last_output_msg_id,
                    updated_at=now,
                )
            else:
                delete_prompt_checkpoint(connection, turn.agent_id)
            incident_id = self.incidents.finish_turn(connection, turn, status, content, now)
        if saved_checkpoint is not None:
            self.prompt_checkpoints[turn.agent_id] = saved_checkpoint
        else:
            self.prompt_checkpoints.pop(turn.agent_id, None)
        del self.active[turn.agent_id]
        self.incidents.wake.set()
        if silent_ack:
            self.hub.publish("message.deleted", {"id": turn.message_id, "topic_id": turn.topic_id})
        else:
            self.message_event(turn, "message.updated")
        self.agent_status(turn.agent_id, agent_state, "", None, None)
        self.topic_event(turn.topic_id)
        if handoff:
            handoff.deliver(self)
        if incident_id and self.notifier is not None and turn.agent_id not in CORE_AGENTS:
            display = agent_display_name(turn.agent["name"], turn.agent_id)
            self.notifier.schedule("error", f"[{incident_id}] {display} 运行失败", content,
                                   turn.topic_id)

    def trace(self, turn, kind, content):
        if self.active.get(turn.agent_id) is not turn:
            return
        now = time.time()
        turn.last_activity_at = now
        trace = {"ts": now, "kind": kind, "text": str(content)}
        with self.db.connect(write=True) as connection:
            connection.execute("""
                UPDATE messages SET trace_json = json_insert(trace_json, '$[#]', json(?)) WHERE id = ?
            """, (json.dumps(trace, ensure_ascii=False), turn.message_id))
        self.hub.publish("agent.trace", {
            "agent_id": turn.agent_id, "topic_id": turn.topic_id,
            "message_id": turn.message_id, "trace": trace,
        })

    def stream_delta(self, turn, delta):
        if self.active.get(turn.agent_id) is not turn or not delta:
            return
        turn.last_activity_at = time.time()
        turn.streamed_chunks.append(delta)
        content = "".join(turn.streamed_chunks)
        with self.db.connect(write=True) as connection:
            connection.execute(
                "UPDATE messages SET content_md = ? WHERE id = ? AND status = 'streaming'",
                (content, turn.message_id),
            )
        self.message_event(turn, "message.updated")

    def message_event(self, turn, event_type):
        self.hub.publish(event_type, get_message(self.db, turn.message_id))

    def topic_event(self, topic_id):
        row = self.db.one(f"SELECT {TOPIC_FIELDS} FROM topics t WHERE t.id = ?", (topic_id,))
        self.hub.publish("topic.updated", topic_json(row))

    def agent_status(self, agent_id, status, task, topic_id, started_at):
        self.hub.publish("agent.status", {
            "agent_id": agent_id, "status": status, "current_task": task,
            "presence": current_presence(self.db, agent_id),
            "active_topic_id": topic_id, "started_at": started_at,
        })

    def project_session(self, turn):
        turn.project_snapshot(self.db)
        session_id = turn.agent["session_id"]
        if not session_id or turn.stop.is_set():
            return ""
        previous = self.prompt_checkpoints.get(turn.agent_id)
        scope = None
        if previous and previous.provider == turn.agent["provider"] and previous.session_id == session_id:
            scope = next((k for k in previous.memory_fingerprints if k.startswith("project:")), None)
        if scope == turn.project_memory_key:
            return session_id

        # A pre-upgrade session has no scope. Pin it before its first full
        # prompt, so even a process crash cannot lose its project boundary.
        with self.db.connect(write=True) as connection:
            if scope is None:
                row = connection.execute("SELECT value FROM settings WHERE key = ?", (turn.session_scope_key,)).fetchone()
                try:
                    saved_session, saved_scope = json.loads(row["value"]) if row else (None, None)
                except (TypeError, ValueError):
                    saved_session, saved_scope = session_id, None  # Unknown scope, fail closed.
                if saved_session != session_id:
                    turn.bind_session_scope(connection, session_id)
                    return session_id
                if saved_scope == turn.project_memory_key:
                    return session_id
            connection.execute("""
                UPDATE agents SET session_id = '' WHERE id = ? AND provider = ? AND session_id = ?
            """, (turn.agent_id, turn.agent["provider"], session_id))
            return ""

    def live_prompt(self, turn, *, session_id=None):
        if session_id is None:
            session_id = turn.agent["session_id"]
        project = turn.project_snapshot(self.db)
        previous = self.prompt_checkpoints.get(turn.agent_id)
        if (not session_id or previous is None or previous.session_id != session_id
                or previous.topic_id != turn.topic_id or previous.provider != turn.agent["provider"]
                or turn.project_memory_key not in previous.memory_fingerprints):
            previous = None

        topic = self.db.one("SELECT title FROM topics WHERE id = ?", (turn.topic_id,))
        context = build_prompt_history(self.db, turn.topic_id, before_message_id=turn.message_id,
                                       last_seen_msg_id=previous.last_seen_msg_id if previous else None,
                                       last_revision=previous.last_revision if previous else None,
                                       last_output_msg_id=previous.last_output_msg_id if previous else None)
        summary_section = ""
        if context["summary"]:
            summary_section = (
                f"历史上下文摘要（已压缩早期 {context['compressed_count']} 条消息，"
                f"全量原文仍完整保留在数据库，可用 hq-cli read 回查）:\n{context['summary']}\n\n"
            )
        fingerprints = {}
        digest = ""
        if self.memory is not None:
            memory = self.memory.snapshot(turn.agent, previous=previous.memory_fingerprints if previous else None)
            fingerprints = memory.fingerprints
            digest = memory.render_changes() if previous else memory.render()
        # The published version has its own write-time budget. Never excerpt it
        # like a personal memory file, nor read it back from the shared export.
        revision, content = project["revision"], project["content"]
        fingerprint = MemoryFingerprint(
            hashlib.sha256(f"{revision}\n{content}".encode()).hexdigest(), len(content), b"",
        )
        fingerprints[turn.project_memory_key] = fingerprint
        if revision and (not previous or previous.memory_fingerprints[turn.project_memory_key] != fingerprint):
            brief = f"{project['project_key']} · PROJECT_MEMORY.md（第 {revision} 版，整版替换，旧版失效）\n{content}"
            digest = f"{digest}\n\n{brief}" if digest else brief
        instructions = agent_instructions(self.db, turn.agent_id)
        role = f"{turn.agent['persona']}\n\n{instructions}"
        if previous:
            prefix = f"团队活记忆变更：\n{digest}" if digest else "团队活记忆与本会话前轮一致。"
            if role != previous.role:
                prefix += f"\n\n本轮职责与协作指引：\n{role}"
            history_label = "新增或变更的对话"
        else:
            memory_section = f"\n\n团队活记忆摘要：\n{digest}" if digest else ""
            prefix = f"{turn.agent['persona']}{memory_section}\n\n{instructions}"
            history_label = "最近对话"
        if project["reminders"]:
            due = "、".join(f"{r['project_key']} #{r['topic_id']}（{r['message_count']} 条）"
                           for r in project["reminders"])
            example = project["reminders"][0]
            key = example["project_key"]
            prefix += (f"\n\n项目沉淀提醒：{due}。请择机复核原话题和总纲，如 hq-cli project-memory {key}，"
                       f"再用 hq-cli distill {key} --topic-id {example['topic_id']} "
                       f"--base-revision {example['revision']} --through-message-id {example['through_message_id']} "
                       f"--message-count {example['message_count']} --content - 提交完整总纲。"
                       "已有版本且复核无变化时改用 --unchanged。")

        # These cursors describe the prompt as read, not the database at turn completion.
        # An empty session here means the full prompt can seed a newly allocated session.
        turn.prompt_checkpoint = PromptCheckpoint(
            provider=turn.agent["provider"], session_id=session_id if previous else "", topic_id=turn.topic_id,
            memory_fingerprints=fingerprints, role=role, last_seen_msg_id=context["last_seen_msg_id"],
            last_revision=context["last_revision"], last_output_msg_id=turn.message_id,
        )
        trigger_id = turn.assignment.trigger_message_id
        source = f"来源消息 #{trigger_id}\n" if trigger_id is not None else ""
        return (
            f"{prefix}\n\nAgora 话题：{topic['title']}\n\n"
            f"{summary_section}{history_label}：\n{context['recent_text']}\n\n{source}当前任务：\n{turn.assignment.content}"
        )


class RemoteWorkerRuntime:
    """Run a turn by streaming protocol frames to an authenticated self-hosted runner."""

    def __init__(self, remote_workers):
        self.remote_workers = remote_workers

    async def run(self, manager, turn):
        if turn.stop.is_set():
            return None
        if self.remote_workers is None or not self.remote_workers.is_online(turn.agent_id):
            name = agent_display_name(turn.agent["name"], turn.agent_id)
            return False, f"{name} 当前离线，任务未执行。请在设备上线后重试。", "", True

        session_id = manager.project_session(turn)
        if turn.stop.is_set():
            return None
        prompt = manager.live_prompt(turn, session_id=session_id)
        if turn.stop.is_set():
            return None

        return await self.remote_workers.run_turn(
            worker_id=turn.agent_id,
            turn_id=f"turn-{turn.message_id}",
            prompt=prompt,
            session_id=session_id,
            model=turn.agent["model"] or "",
            workdir=turn.agent["cwd"] or "",
            on_trace=lambda text, kind="step": manager.trace(turn, kind, text),
            on_delta=lambda delta: manager.stream_delta(turn, delta),
            stop_event=turn.stop,
        )


def load_bridge_module(name):
    if name == "health_guard":
        codex_compaction_limit()  # The shared guard parses the environment at import.
    qualified_name = f"_agora_bridge_{name}"
    if qualified_name in sys.modules:
        return sys.modules[qualified_name]
    path = BRIDGE_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(qualified_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[qualified_name] = module
    try:
        # The bridge directory is read-only to Agora, including bytecode caches.
        exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    except BaseException:
        del sys.modules[qualified_name]
        raise
    return module


class NativeSessionPrompt:
    """Choose the prompt after the bridge learns which session actually resumed."""

    prompt_session_id = ""
    _initial_prompt_thread = None

    def run_turn(self, **kwargs):
        # ACP also uses session/prompt for concurrent steering calls.
        self._initial_prompt_thread = threading.get_ident()
        try:
            return super().run_turn(**kwargs)
        finally:
            self._initial_prompt_thread = None

    def is_turn_active(self):
        # ACP allocates a prompt ID before sending it. Do not let a steer
        # overtake the initial request while its full context is being built.
        return self._initial_prompt_thread is None and super().is_turn_active()

    def _send_raw(self, message):
        method = message.get("method")
        initial = threading.get_ident() == self._initial_prompt_thread and method in ("turn/start", "session/prompt")
        if initial and self.prompt_session_id:
            params = message["params"]
            session_key, input_key = ("threadId", "input") if method == "turn/start" else ("sessionId", "prompt")
            if params[session_key] != self.prompt_session_id:
                text_item = next(item for item in params[input_key] if item["type"] == "text")
                text_item["text"] = self.fresh_prompt()
        super()._send_raw(message)
        if initial:
            self._initial_prompt_thread = None


class HermesAttachUnavailable(Exception):
    """The helper exited before it was given any prompt to submit."""


class HermesCliRuntime:
    """Run one Hermes query and consume its newline-delimited stream events."""

    def __init__(self, cli_bin="hermes", *, env_builder=None):
        self.cli_bin = cli_bin
        self.env_builder = env_builder
        self._lock = threading.Lock()
        self._process = None
        self._interrupted = False

    def is_turn_active(self):
        with self._lock:
            return self._process is not None

    def steer(self, prompt):
        return False

    def interrupt(self):
        with self._lock:
            process = self._process
            if process is None or self._interrupted:
                return False
            self._interrupted = True
        self._terminate(process)
        return True

    def close(self):
        self.interrupt()

    @staticmethod
    def _terminate(process):
        # Clean up the CLI and any tool children in its process group.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        # A tool can outlive its parent and hold stdout open after the CLI exits.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()

    def _attached_command(self, session_id, model, effort, cwd):
        env = dict(self.env_builder() if self.env_builder else os.environ)
        manager = HermesManager(None, home=env.get("HERMES_HOME"), cli_bin=self.cli_bin)
        launcher = manager.source / ".hermes" / "bin" / "hermes"
        try:
            cli = Path(self.cli_bin)
            if not cli.samefile(launcher):
                # The standard user launcher delegates to the managed install.
                # Other wrappers may intentionally select a different gateway.
                default_cli = Path.home() / ".local/bin/hermes"
                standard_wrapper = ["#!/bin/sh", f'exec {launcher.resolve()} "$@"']
                if not cli.samefile(default_cli) or cli.read_text().splitlines() != standard_wrapper:
                    return None
            script = Path(__file__).with_name("hermes_session.py")
            command, helper_env = manager._helper_command(
                f"sys.stdout = wire\nimport runpy\nrunpy.run_path({str(script)!r}, run_name='__main__')"
            )
        except (OSError, UnicodeError):
            return None
        env.pop("PYTHONHOME", None)
        env.pop("VIRTUAL_ENV", None)
        env.update(HERMES_HOME=str(manager.home), PYTHONPATH=helper_env["PYTHONPATH"])
        return command + [session_id, model, effort, cwd], env, manager.source

    def _run_once(self, prompt, cwd, model="", effort="", session_id="", on_progress=None, *, attached=None):
        started = time.monotonic()
        args = [
            self.cli_bin, "chat", "--provider", "google-ai-ultra", "-m", model or "gemini-4-neon",
            "--reasoning", effort or "medium", "--format", "stream-json", "--yolo", "--accept-hooks",
            "--in", str(cwd), "--query-file", "-",
        ]
        if session_id:
            args.extend(("--resume", session_id))
        if attached is not None:
            args, env, process_cwd = attached
        else:
            env, process_cwd = self.env_builder() if self.env_builder else None, None
        with self._lock:
            if self._process is not None:
                return False, "Hermes 已有正在运行的请求。", session_id, time.monotonic() - started, False, 0, ""
            try:
                process = subprocess.Popen(
                    args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    env=env, cwd=process_cwd,
                    text=True, encoding="utf-8", errors="replace", bufsize=1, start_new_session=True,
                )
            except OSError:
                if attached is not None:
                    raise HermesAttachUnavailable()
                return False, "Hermes CLI 启动失败。", session_id, time.monotonic() - started, False, 1, ""
            self._process = process
            self._interrupted = False

        def send_prompt(text):
            try:
                with process.stdin as stream:
                    stream.write(text)
            except BrokenPipeError:
                # Hermes may have already emitted a terminal error before reading stdin.
                pass

        text_parts = []
        result = {}
        supplied = False
        try:
            if attached is None:
                send_prompt(prompt)
            with process.stdout as output:
                for line in output:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    event_type = event.get("type")
                    if attached is not None and not supplied and event_type == "agora.session":
                        actual = event.get("session_id")
                        if not isinstance(actual, str) or not actual:
                            raise HermesAttachUnavailable()
                        supplied = True
                        session_id = actual
                        can_continue = actual == self.prompt_session_id and event.get("has_history") is True
                        send_prompt(prompt if can_continue else self.fresh_prompt())
                        continue
                    if event_type in ("system", "system/init", "result"):
                        reported_session = event.get("session_id")
                        if isinstance(reported_session, str) and reported_session:
                            session_id = reported_session
                    if event_type == "text":
                        delta = event.get("text", event.get("delta"))
                        if isinstance(delta, str):
                            text_parts.append(delta)
                    elif event_type == "result":
                        result = event
                    elif on_progress and event_type in ("tool_use", "tool_result"):
                        name = event.get("name")
                        name = name[:128] if isinstance(name, str) and name else "unknown"
                        if event_type == "tool_use":
                            on_progress(f"调用工具 {name}", "tool")
                        else:
                            duration = event.get("duration_ms")
                            duration = duration if isinstance(duration, (int, float)) else 0
                            on_progress(f"工具 {name} 完成 ({duration}ms)", "tool")
            return_code = process.wait()
        finally:
            if process.poll() is None:
                self._terminate(process)
            process.stdin.close()
            with self._lock:
                interrupted = self._interrupted
                self._process = None

        elapsed = time.monotonic() - started
        answer = result.get("text")
        if not isinstance(answer, str) or not answer:
            answer = "".join(text_parts)
        if interrupted:
            return False, answer or "已中止当前轮次。", session_id, elapsed, True, 0, ""
        if attached is not None and not supplied:
            raise HermesAttachUnavailable()
        exit_code = result.get("exit_code")
        exit_code = exit_code if isinstance(exit_code, int) and exit_code else return_code
        raw_error = str(result.get("error") or "").strip()
        if exit_code or raw_error:
            if raw_error:
                logger.warning("Hermes CLI error (exit_code=%s): %s", exit_code, raw_error[:300])
            if exit_code == 3:
                # Detached awaiting interactive approval: drop the poisoned session so next turn starts clean.
                return False, "Hermes 触发了交互式审批门禁并退出（退出码 3），已重置该会话，请重试。", "", elapsed, False, exit_code, raw_error
            # Hermes errors can contain upstream credentials or request metadata.
            message = f"Hermes 运行失败（退出码 {exit_code}）。" if isinstance(exit_code, int) and exit_code else "Hermes 运行失败。"
            return False, message, session_id, elapsed, False, exit_code, raw_error
        if not result and not answer:
            return False, "Hermes 未返回结果。", session_id, elapsed, False, 1, ""
        return True, answer, session_id, elapsed, False, 0, ""

    @staticmethod
    def _is_resume_mismatch(exit_code, raw_error):
        lower = (raw_error or "").lower()
        markers = (
            "resume retains gateway session policy",
            "unsupported on resume",
            "differs from this session's launch",
            "session not found",
            "no session found",
        )
        return exit_code == 2 and (any(marker in lower for marker in markers) or not lower)

    def run_turn(self, prompt, cwd, model="", effort="", session_id="", on_progress=None):
        started = time.monotonic()
        if getattr(self, "prompt_session_id", ""):
            attached = self._attached_command(session_id, model or "gemini-4-neon", effort or "medium", cwd)
            if attached is not None:
                try:
                    # Once the helper received text, the admission may have
                    # happened: its terminal result must never trigger a replay.
                    return self._run_once(prompt, cwd, session_id=session_id, on_progress=on_progress,
                                          attached=attached)[:5]
                except HermesAttachUnavailable:
                    pass
            # The ordinary CLI reads stdin before resolving --resume (IDs can
            # refer to titles or compression successors), so it needs full text.
            prompt = self.fresh_prompt()
        ok, answer, next_session, elapsed, interrupted, exit_code, raw_error = self._run_once(
            prompt, cwd, model=model, effort=effort, session_id=session_id, on_progress=on_progress,
        )
        if not ok and not interrupted and session_id and self._is_resume_mismatch(exit_code, raw_error):
            logger.info("Hermes --resume rejected (exit_code=%s); retrying cleanly with a fresh session.", exit_code)
            if on_progress:
                on_progress("检测到会话参数或模型变更，自动开启新 Hermes 会话续跑。", "health")
            ok, answer, next_session, _, interrupted, _, _ = self._run_once(
                prompt, cwd, model=model, effort=effort, session_id="", on_progress=on_progress,
            )
            elapsed = time.monotonic() - started
        return ok, answer, next_session, elapsed, interrupted


class LiveBridge:
    def __init__(self):
        runtimes = load_bridge_module("live_runtimes")

        class CodexRuntime(NativeSessionPrompt, CodexTurnEvents, runtimes.CodexAppServerRuntime):
            pass

        class AgyRuntime(NativeSessionPrompt, runtimes.AgyAcpRuntime):
            pass

        self.classes = {
            "agy": AgyRuntime, "codex": CodexRuntime, "hermes": HermesCliRuntime,
        }
        self.health = load_bridge_module("health_guard")

    def agent_env(self, agent):
        env = {k: v for k, v in os.environ.items() if not k.startswith("ANTIGRAVITY_")}
        local_bin = str(Path.home() / ".local" / "bin")
        parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
        for extra in ("/bin", "/usr/bin", "/usr/local/bin", local_bin):
            if os.path.isdir(extra) and extra not in parts:
                parts.insert(0, extra)
        env["PATH"] = os.pathsep.join(parts)
        proxy = os.getenv("AGORA_AGENT_PROXY", "http://127.0.0.1:7890").strip()
        no_proxy = os.getenv("AGORA_AGENT_NO_PROXY", "localhost,127.0.0.1,::1,172.28.0.0/16").strip()
        if proxy:
            env.setdefault("HTTP_PROXY", proxy)
            env.setdefault("HTTPS_PROXY", proxy)
            env.setdefault("http_proxy", proxy)
            env.setdefault("https_proxy", proxy)
        if no_proxy:
            env.setdefault("NO_PROXY", no_proxy)
            env.setdefault("no_proxy", no_proxy)
        env["AGORA_API_URL"] = "http://127.0.0.1:8840"
        tok_file = Path("/home/xp/ai-corp/hq/data/agent_tokens") / f"{agent['id']}.token"
        if tok_file.is_file():
            env["AGORA_TOKEN_FILE"] = str(tok_file)
        return env

    def runtime(self, agent):
        provider = agent["provider"]
        docker = agent["runtime_mode"] == "docker"
        cwd = agent["cwd"] or str(Path.home())
        if provider == "hermes":
            cli_bin = os.getenv("AGORA_HERMES_BIN") or str(Path.home() / ".local" / "bin" / "hermes")

            def hermes_env():
                env = self.agent_env(agent)
                home = os.getenv("AGORA_HERMES_HOME") or Path.home() / ".hermes"
                env["HERMES_HOME"] = str(Path(home).expanduser().resolve())
                return env

            return self.classes[provider](cli_bin=cli_bin, env_builder=hermes_env), cwd
        kwargs = {
            "bot_id": f"agora-{agent['id']}",
            "cli_bin": os.getenv(f"AGORA_{provider.upper()}_BIN", provider),
            "docker_cfg": {"enabled": True} if docker else None,
            "container_name": agent["container_name"],
            "container_user": os.getenv("AGORA_CONTAINER_USER", "agent"),
            "default_cwd": cwd,
            "env_builder": lambda: self.agent_env(agent),
            "credential_syncer": lambda: None,
        }
        if provider == "agy":
            if docker and agent["container_name"]:
                short = agent["container_name"].removeprefix("pc-")
                candidate = Path("/home/xp/ai-corp/workstations") / short / "home"
                kwargs["host_home"] = str(candidate if candidate.is_dir() else Path.home())
            else:
                kwargs["host_home"] = str(Path.home())
        return self.classes[provider](**kwargs), cwd

    async def run(self, manager, turn):
        provider = turn.agent["provider"]
        if provider not in self.classes:
            return False, "此专家未配置可用的 live provider。", turn.agent["session_id"], False
        if turn.stop.is_set():
            return None

        runtime, cwd = self.runtime(turn.agent)

        def progress(content, kind="step"):
            manager.loop.call_soon_threadsafe(manager.trace, turn, kind, content)

        def run_native():
            try:
                session_id = manager.project_session(turn)
                if session_id and turn.agent["runtime_mode"] == "host" and provider in ("agy", "codex"):
                    inspection = inspect_native_session(self.health, provider, session_id)
                    if inspection["verdict"]["severity"] == "rotate":
                        progress("健康检查要求启动新的原生会话。", "health")
                        if callback := getattr(manager, "on_session_rotation", None):
                            manager.loop.call_soon_threadsafe(callback, turn.agent, inspection["verdict"].get("reason", ""))
                        return run_session("")
                return run_session(session_id)
            finally:
                runtime.close()

        def run_session(native_session):
            if turn.stop.is_set():
                return None
            prompt = manager.live_prompt(turn, session_id=native_session)
            runtime.prompt_session_id = turn.prompt_checkpoint.session_id
            runtime.fresh_prompt = lambda: manager.live_prompt(turn, session_id="")
            if turn.stop.is_set():
                return None
            ok, answer, next_session, _, interrupted = runtime.run_turn(
                prompt=prompt, cwd=cwd, model=turn.agent["model"], effort=turn.agent["effort"],
                session_id=native_session, on_progress=progress,
            )
            if (provider == "codex" and native_session and not ok and not interrupted
                    and not turn.stop.is_set() and "already has an active writer" in (answer or "").casefold()):
                # Retire only the rejected thread, even if starting its replacement fails.
                with manager.db.connect(write=True) as connection:
                    connection.execute("""
                        UPDATE agents SET session_id = ''
                        WHERE id = ? AND provider = 'codex' AND session_id = ?
                    """, (turn.agent_id, native_session))
                progress("Codex 会话正由其他客户端写入，已改用完整上下文启动新会话。", "health")
                return run_session("")  # Empty session forces a full prompt and precludes another retry.
            if provider == "codex" and not interrupted and runtime.completed_without_output:
                # finish() checks the persisted source reaction in the same transaction
                # that retires the placeholder or records an empty-response failure.
                return True, "", next_session, False
            if not ok:
                if not interrupted:
                    logger.warning("Native turn failed for %s (%s): %s", turn.agent_id, provider, (answer or "")[:400])
                    answer = f"专家运行失败：{(answer or '请查看 Agora 服务日志。')[:300]}"
                return False, answer, next_session, interrupted
            verdict = self.health.inspect_response_text(answer)
            if not verdict.healthy:
                progress(f"健康检查发现问题：{verdict.reason}", "health")
                if verdict.severity == "rotate":
                    return False, "输出未通过健康检查。", "", False
            return True, answer, next_session, False

        job = asyncio.create_task(asyncio.to_thread(run_native))
        delivered = 0
        while not job.done():
            if turn.stop.is_set():
                await self.cancel_native(runtime, job)
                return None
            if delivered < len(turn.steering) and runtime.is_turn_active():
                note = turn.steering[delivered]

                def send_steering():
                    return runtime.steer(f"Master 对当前任务的补充指令：\n{note}")

                steer = asyncio.create_task(asyncio.to_thread(send_steering))
                stop = asyncio.create_task(turn.stop.wait())
                await asyncio.wait((steer, stop), return_when=asyncio.FIRST_COMPLETED)
                stop.cancel()
                if turn.stop.is_set():
                    await self.cancel_native(runtime, job)
                    await steer
                    return None
                if await steer:
                    delivered += 1
                elif not job.done() and runtime.is_turn_active():
                    progress("原生运行时未接受该次中段指令。", "steer")
                    delivered += 1
            await asyncio.wait((job,), timeout=0.05)
        return await job

    @staticmethod
    async def cancel_native(runtime, job):
        if job.done():
            await job
            return
        # Interrupt waits for the provider to assign a turn, including during native startup.
        for _ in range(20):
            if job.done() or runtime.is_turn_active():
                break
            await asyncio.wait((job,), timeout=0.05)
        if not job.done() and runtime.is_turn_active():
            interrupt = asyncio.create_task(asyncio.to_thread(runtime.interrupt))
            await asyncio.wait((job, interrupt), timeout=0.5)
        else:
            interrupt = None
        while not job.done():
            await asyncio.to_thread(runtime.close)
            await asyncio.wait((job,), timeout=0.1)
        if interrupt is not None:
            await interrupt
        await job


def command_output(args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=1.0, check=True)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    return result.stdout.strip()


class HostStats:
    def __init__(self):
        self.value = None
        self.expires_at = 0
        self.lock = asyncio.Lock()

    async def read(self):
        async with self.lock:
            if time.monotonic() >= self.expires_at:
                docker, gpu = await asyncio.gather(
                    asyncio.to_thread(command_output, ["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"]),
                    asyncio.to_thread(command_output, ["gpu-lease", "status"]),
                )
                containers = []
                for line in (docker or "").splitlines():
                    name, separator, status = line.partition("\t")
                    if separator and name:
                        containers.append({"name": name, "status": status})
                self.value = {
                    "containers": containers,
                    "gpu": {"available": gpu is not None, "summary": gpu or ""},
                }
                self.expires_at = time.monotonic() + 5
            return self.value
