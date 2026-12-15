"""Agora built-in Health Watchdog: detects stalled agent turns and guards native sessions against compaction loops."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Request

from .db import delete_prompt_checkpoint, insert_message, insert_topic
from .forum import get_message, get_topic, mark_messages_read, publish_post
from .rhythm_engine import SHANGHAI
from .runtime_manager import load_bridge_module
from .session_health import inspect_native_session

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/system/watchdog")


class HealthWatchdog:
    def __init__(self, state):
        self.state = state
        self.interval_sec = max(15, int(os.getenv("AGORA_WATCHDOG_INTERVAL_SEC", "180")))
        self.stall_warn_sec = max(60, int(os.getenv("AGORA_STALL_WARN_SEC", "1500")))
        self.stall_abort_sec = max(self.stall_warn_sec + 60, int(os.getenv("AGORA_STALL_ABORT_SEC", "2700")))
        self.last_check_at: float | None = None
        self.last_checks: list[dict] = []
        self.recent_actions: deque[dict] = deque(maxlen=30)
        self._warned_turns: set[int] = set()
        self._health_mod = None
        self.state.runtime.on_session_rotation = self._record_rotation
        self._task = asyncio.create_task(self._loop())

    def _get_health_mod(self):
        if self._health_mod is None:
            try:
                self._health_mod = load_bridge_module("health_guard")
            except Exception:
                return None
        return self._health_mod

    async def _loop(self):
        try:
            while True:
                await asyncio.sleep(self.interval_sec)
                try:
                    await self.check_once()
                except Exception:
                    logger.exception("Agora HealthWatchdog cycle failed")
        except asyncio.CancelledError:
            pass

    async def close(self):
        self.state.runtime.on_session_rotation = None
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    def _record_action(self, agent_id: str, action: str, detail: str):
        self.recent_actions.appendleft({
            "ts": time.time(),
            "agent_id": agent_id,
            "action": action,
            "detail": detail,
        })

    def _record_rotation(self, agent: dict, reason: str, *, idle=False):
        guard = self._get_health_mod()
        if reason and guard and guard.is_proactive_healthy_rotation(reason):
            detail = f"{agent['name']} 已预防性轮换原生会话（{reason}），活记忆完整保留。"
            self._record_action(agent["id"], "auto_rotate", detail)
            try:
                self._update_rotation_log(detail)
            except Exception:
                # A missing or unwritable ops log must not turn maintenance into an incident.
                logger.exception("Cannot update #infra-ops session rotation log")
        elif idle:
            detail = f"检测到上下文退化/过载 ({reason})，已自动重置 {agent['name']} 原生会话以防失智循环（活记忆完整保留）。"
            self._record_action(agent["id"], "auto_rotate", detail)
            if self.state.notifier is not None:
                self.state.notifier.schedule("error", f"看门狗自动轮换会话：{agent['name']}", detail, None)

    def _update_rotation_log(self, detail: str):
        # A single rolling system post avoids repeatedly bumping the topic and unread counts.
        entry = f"- {datetime.now(SHANGHAI):%Y-%m-%d %H:%M:%S}（北京时间） {detail}"
        with self.state.db.connect(write=True) as conn:
            channel = conn.execute("""
                SELECT id FROM channels WHERE slug = 'infra-ops' AND NOT archived AND kind = 'public'
            """).fetchone()
            if not channel:
                return
            topic = conn.execute("""
                SELECT id, status FROM topics WHERE channel_id = ?
                AND created_by_type = 'system' AND created_by_id = 'watchdog'
            """, (channel["id"],)).fetchone()
            if topic and topic["status"] != "open":
                return
            topic_id = topic["id"] if topic else insert_topic(
                conn, channel["id"], "看门狗 · 预防性会话轮换", "system", "watchdog"
            )
            post = conn.execute("""
                SELECT id, content_md FROM messages WHERE topic_id = ?
                AND sender_type = 'system' AND sender_id = 'watchdog'
            """, (topic_id,)).fetchone()
            if post:
                message_id = post["id"]
                content = "\n".join([entry, *post["content_md"].splitlines()[:29]])
                conn.execute("UPDATE messages SET content_md = ? WHERE id = ?", (content, message_id))
            else:
                message_id = insert_message(conn, topic_id, "system", "watchdog", "看门狗", "#64748b", entry)
                if not topic:
                    mark_messages_read(conn, topic_id)
        if post:
            self.state.hub.publish("message.updated", get_message(self.state.db, message_id))
            self.state.hub.publish("topic.updated", get_topic(self.state.db, topic_id))
        else:
            publish_post(self.state, topic_id, message_id, created=not topic)

    def _inspect_idle_session(self, agent: dict) -> dict:
        sid = agent.get("session_id") or ""
        provider = agent.get("provider") or ""
        if not sid or provider not in {"agy", "codex"}:
            return {"agent_id": agent["id"], "name": agent["name"], "status": agent["status"], "health": "ok", "reason": "no active session"}
        mod = self._get_health_mod()
        if mod is None:
            return {"agent_id": agent["id"], "name": agent["name"], "status": agent["status"], "health": "ok", "reason": "health_guard unavailable"}

        state_home = ""
        if agent.get("runtime_mode") == "docker" and agent.get("container_name"):
            short = str(agent["container_name"]).removeprefix("pc-")
            candidate = Path("/home/xp/ai-corp/workstations") / short / "home"
            if candidate.is_dir():
                state_home = str(candidate)
        try:
            insp = inspect_native_session(mod, provider, sid, state_home=state_home)
            verdict = insp.get("verdict") or {}
            sev = str(verdict.get("severity") or "ok")
            reason = str(verdict.get("reason") or "")
            return {
                "agent_id": agent["id"],
                "name": agent["name"],
                "status": agent["status"],
                "health": sev,
                "reason": reason,
            }
        except Exception as exc:
            return {
                "agent_id": agent["id"],
                "name": agent["name"],
                "status": agent["status"],
                "health": "ok",
                "reason": f"inspect skipped: {exc}",
            }

    async def check_once(self) -> dict:
        now = time.time()
        runtime = self.state.runtime
        db = self.state.db
        notifier = self.state.notifier
        agents = [dict(r) for r in db.all("SELECT * FROM agents WHERE enabled = 1 ORDER BY rowid")]
        checks: list[dict] = []

        # 1. Check active turns for silent stalls (based on last trace activity)
        for agent_id, turn in list(runtime.active.items()):
            last_activity = getattr(turn, "last_activity_at", turn.started_at)
            idle_sec = max(0.0, now - last_activity)
            if idle_sec >= self.stall_abort_sec:
                msg = f"{turn.agent['name']} 单轮静默已超 {int(idle_sec // 60)} 分钟，看门狗已中断任务并登记故障。"
                runtime.interrupt(agent_id, failure=msg)
                self._record_action(agent_id, "auto_abort", msg)
                checks.append({"agent_id": agent_id, "name": turn.agent["name"], "status": "error", "health": "abort", "reason": msg})
            elif idle_sec >= self.stall_warn_sec:
                if turn.message_id not in self._warned_turns:
                    self._warned_turns.add(turn.message_id)
                    msg = f"{turn.agent['name']} 已连续 {int(idle_sec // 60)} 分钟无新执行轨迹，请关注是否卡住。"
                    self._record_action(agent_id, "stall_warn", msg)
                    if notifier is not None:
                        notifier.schedule("error", f"任务疑似卡顿：{turn.agent['name']}", msg, turn.topic_id)
                checks.append({"agent_id": agent_id, "name": turn.agent["name"], "status": "working", "health": "warn", "reason": f"idle {int(idle_sec)}s"})
            else:
                checks.append({"agent_id": agent_id, "name": turn.agent["name"], "status": "working", "health": "ok", "reason": f"active ({int(idle_sec)}s since last step)"})

        # Cleanup old warned message IDs
        active_mids = {t.message_id for t in runtime.active.values()}
        self._warned_turns.intersection_update(active_mids)

        # 2. Inspect idle agents' native sessions against compaction loops / bloat
        for agent in agents:
            if agent["id"] in runtime.active:
                continue
            item = await asyncio.to_thread(self._inspect_idle_session, agent)
            if item["health"] == "rotate":
                with db.connect(write=True) as conn:
                    rotated = conn.execute("""
                        UPDATE agents SET session_id = '' WHERE id = ? AND enabled AND status != 'working'
                        AND provider = ? AND session_id = ?
                    """, (agent["id"], agent["provider"], agent["session_id"])).rowcount
                    if rotated:
                        delete_prompt_checkpoint(conn, agent["id"])
                if rotated:
                    runtime.prompt_checkpoints.pop(agent["id"], None)
                    self._record_rotation(agent, item["reason"], idle=True)
            checks.append(item)

        self.last_check_at = now
        self.last_checks = checks
        return self.snapshot()

    def snapshot(self) -> dict:
        return {
            "last_check_at": self.last_check_at,
            "interval_sec": self.interval_sec,
            "stall_warn_sec": self.stall_warn_sec,
            "stall_abort_sec": self.stall_abort_sec,
            "checks": self.last_checks,
            "recent_actions": list(self.recent_actions),
        }


@router.get("")
async def watchdog_status(request: Request):
    return request.app.state.watchdog.snapshot()


@router.post("/run")
async def watchdog_run(request: Request):
    return await request.app.state.watchdog.check_once()
