"""Token management and live WebSocket registry for self-hosted remote runners."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import secrets
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile

from fastapi import WebSocket, WebSocketDisconnect

from .agent_names import agent_display_name
from .db import agent_json
from .presence import AGENT_SELECT, set_remote_online_checker

logger = logging.getLogger(__name__)

DEFAULT_REMOTE_WORKERS_FILE = Path("/home/xp/.config/agora/remote-workers.json")
HEARTBEAT_TIMEOUT_SECONDS = 90.0
HEARTBEAT_INTERVAL_SECONDS = 20


def remote_workers_file(path: Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    override = os.getenv("AGORA_REMOTE_WORKERS_FILE", "").strip()
    return Path(override) if override else DEFAULT_REMOTE_WORKERS_FILE


def load_worker_tokens(path: Path | None = None) -> dict[str, str]:
    target = remote_workers_file(path)
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(k): str(v)
        for k, v in data.items()
        if isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
    }


def ensure_worker_token(worker_id: str, path: Path | None = None) -> str:
    worker_id = (worker_id or "").strip()
    if not worker_id:
        raise ValueError("worker_id is required")
    target = remote_workers_file(path)
    tokens = load_worker_tokens(target)
    existing = tokens.get(worker_id)
    if existing:
        return existing

    token = secrets.token_urlsafe(32)
    tokens[worker_id] = token
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False) as temp:
        temp_path = Path(temp.name)
        try:
            os.chmod(temp_path, 0o600)
            json.dump(tokens, temp, ensure_ascii=False, indent=2, sort_keys=True)
            temp.write("\n")
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(temp_path, target)
            os.chmod(target, 0o600)
        finally:
            temp_path.unlink(missing_ok=True)
    return token


def verify_worker_token(worker_id: str, token: str, path: Path | None = None) -> bool:
    worker_id = (worker_id or "").strip()
    token = (token or "").strip()
    if not worker_id or not token:
        return False
    expected = load_worker_tokens(path).get(worker_id, "")
    return bool(expected) and hmac.compare_digest(expected, token)


@dataclass
class WorkerConnection:
    worker_id: str
    socket: WebSocket
    connected_at: float
    last_seen: float
    meta: dict = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class RemoteTurnHandle:
    turn_id: str
    worker_id: str
    connection: WorkerConnection
    done: asyncio.Future
    on_trace: Callable[[str, str], None] | None = None
    on_delta: Callable[[str], None] | None = None
    chunks: list[str] = field(default_factory=list)


class RemoteWorkerHub:
    """Tracks live remote runner WebSockets and dispatches turns over WSS."""

    def __init__(self, db, hub, *, tokens_file: Path | None = None,
                 heartbeat_timeout: float = HEARTBEAT_TIMEOUT_SECONDS):
        self.db = db
        self.hub = hub
        self.tokens_file = tokens_file
        self.heartbeat_timeout = max(1.0, float(heartbeat_timeout))
        self._connections: dict[str, WorkerConnection] = {}
        self._turns: dict[str, RemoteTurnHandle] = {}
        self._closing = False
        set_remote_online_checker(self.is_online)

    def is_online(self, worker_id: str) -> bool:
        conn = self._connections.get(worker_id)
        if conn is None:
            return False
        if (time.monotonic() - conn.last_seen) > self.heartbeat_timeout:
            return False
        return True

    def worker_info(self, worker_id: str) -> dict | None:
        conn = self._connections.get(worker_id)
        if conn is None or not self.is_online(worker_id):
            return None
        return {
            "worker_id": worker_id,
            "connected_at": conn.connected_at,
            "host": str(conn.meta.get("host") or ""),
            "os": str(conn.meta.get("os") or ""),
            "engine": str(conn.meta.get("engine") or ""),
        }

    def _broadcast_agent(self, worker_id: str) -> None:
        row = self.db.one(f"{AGENT_SELECT} WHERE a.id = ?", (worker_id,))
        if row is not None:
            self.hub.publish("agent.updated", agent_json(row))

    async def _send_json(self, conn: WorkerConnection, payload: dict) -> bool:
        try:
            async with conn.send_lock:
                await conn.socket.send_json(payload)
            return True
        except Exception:
            return False

    async def serve(self, socket: WebSocket) -> None:
        worker_id = (socket.headers.get("x-agora-worker-id") or "").strip()
        token = (socket.headers.get("x-agora-worker-token") or "").strip()
        if not verify_worker_token(worker_id, token, self.tokens_file):
            await socket.accept()
            await socket.close(code=4401)
            return

        await socket.accept()
        now_wall = time.time()
        now_mono = time.monotonic()
        conn = WorkerConnection(
            worker_id=worker_id,
            socket=socket,
            connected_at=now_wall,
            last_seen=now_mono,
        )
        previous = self._connections.get(worker_id)
        self._connections[worker_id] = conn
        if previous is not None and previous is not conn:
            with suppress(Exception):
                await previous.socket.close(code=4000)

        logger.info("Remote worker connected: %s", worker_id)
        self._broadcast_agent(worker_id)
        try:
            while not self._closing:
                try:
                    raw = await asyncio.wait_for(socket.receive_text(), timeout=self.heartbeat_timeout)
                except asyncio.TimeoutError:
                    logger.info("Remote worker heartbeat timeout: %s", worker_id)
                    with suppress(Exception):
                        await socket.close(code=4008)
                    break
                conn.last_seen = time.monotonic()
                try:
                    frame = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(frame, dict):
                    continue
                await self._handle_frame(conn, frame)
        except (WebSocketDisconnect, OSError, RuntimeError):
            pass
        finally:
            if self._connections.get(worker_id) is conn:
                del self._connections[worker_id]
                logger.info("Remote worker disconnected: %s", worker_id)
                self._broadcast_agent(worker_id)
            self._fail_turns_for_connection(conn)

    async def _handle_frame(self, conn: WorkerConnection, frame: dict) -> None:
        kind = frame.get("type")
        if kind == "hello":
            for key in ("host", "os", "engine", "version"):
                if key in frame and isinstance(frame[key], str):
                    conn.meta[key] = frame[key][:160]
            await self._send_json(conn, {
                "type": "hello.ack",
                "worker_id": conn.worker_id,
                "heartbeat_interval": HEARTBEAT_INTERVAL_SECONDS,
            })
            return
        if kind == "ping":
            await self._send_json(conn, {"type": "pong", "ts": frame.get("ts")})
            return
        if kind == "pong":
            return

        turn_id = frame.get("turn_id")
        if not isinstance(turn_id, str):
            return
        handle = self._turns.get(turn_id)
        if handle is None or handle.connection is not conn:
            return

        if kind == "turn.trace":
            text = str(frame.get("text") or "").strip()
            trace_kind = str(frame.get("kind") or "step")[:32]
            if text and handle.on_trace is not None:
                handle.on_trace(text, trace_kind)
            return

        if kind == "turn.delta":
            delta = frame.get("delta")
            if isinstance(delta, str) and delta:
                handle.chunks.append(delta)
                if handle.on_delta is not None:
                    handle.on_delta(delta)
            return

        if kind == "turn.done":
            if not handle.done.done():
                raw_content = frame.get("content")
                content = raw_content if isinstance(raw_content, str) and raw_content else "".join(handle.chunks)
                session_id = str(frame.get("session_id") or "")
                handle.done.set_result((True, content, session_id, False))
            return

        if kind == "turn.error":
            if not handle.done.done():
                message = str(frame.get("error") or frame.get("message") or "远程节点执行失败。").strip()
                session_id = str(frame.get("session_id") or "")
                interrupted = bool(frame.get("interrupted"))
                handle.done.set_result((False, message, session_id, interrupted))

    def _fail_turns_for_connection(self, conn: WorkerConnection) -> None:
        row = self.db.one("SELECT name FROM agents WHERE id = ?", (conn.worker_id,))
        display = agent_display_name(row["name"], conn.worker_id) if row else conn.worker_id
        for turn_id, handle in list(self._turns.items()):
            if handle.connection is conn and not handle.done.done():
                # Finish cleanly as interrupted so transient disconnect never files a host incident.
                handle.done.set_result((
                    False,
                    f"{display} 远程连接已断开，本轮已中止。请在设备重新上线后重试。",
                    "",
                    True,
                ))

    async def run_turn(
        self,
        *,
        worker_id: str,
        turn_id: str,
        prompt: str,
        session_id: str = "",
        model: str = "",
        workdir: str = "",
        on_trace: Callable[[str, str], None] | None = None,
        on_delta: Callable[[str], None] | None = None,
        stop_event: asyncio.Event | None = None,
    ) -> tuple[bool, str, str, bool] | None:
        conn = self._connections.get(worker_id)
        if conn is None or not self.is_online(worker_id):
            return False, "远程节点当前离线，任务未执行。请在设备上线后重试。", "", True

        loop = asyncio.get_running_loop()
        handle = RemoteTurnHandle(
            turn_id=turn_id,
            worker_id=worker_id,
            connection=conn,
            done=loop.create_future(),
            on_trace=on_trace,
            on_delta=on_delta,
        )
        self._turns[turn_id] = handle
        try:
            sent = await self._send_json(conn, {
                "type": "turn.start",
                "turn_id": turn_id,
                "prompt": prompt,
                "session_id": session_id or "",
                "model": model or "",
                "workdir": workdir or "",
            })
            if not sent:
                return False, "远程节点发送任务失败（连接已断开），请在设备重新上线后重试。", "", True

            if stop_event is None:
                return await handle.done

            stop_wait = asyncio.create_task(stop_event.wait())
            try:
                done, _ = await asyncio.wait(
                    (handle.done, stop_wait),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if handle.done in done:
                    return handle.done.result()
                await self._send_json(conn, {"type": "turn.cancel", "turn_id": turn_id})
                return None
            finally:
                stop_wait.cancel()
                with suppress(asyncio.CancelledError):
                    await stop_wait
        finally:
            if self._turns.get(turn_id) is handle:
                del self._turns[turn_id]

    async def close(self) -> None:
        self._closing = True
        set_remote_online_checker(None)
        for conn in list(self._connections.values()):
            self._fail_turns_for_connection(conn)
            with suppress(Exception):
                await conn.socket.close(code=1001)
        self._connections.clear()
