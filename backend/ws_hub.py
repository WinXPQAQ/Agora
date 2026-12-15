import asyncio
from contextlib import suppress

from fastapi import WebSocket, WebSocketDisconnect

from .auth import COOKIE_NAME
from .presence import presence_for_agents, senders_affected_by_message


class WebSocketHub:
    def __init__(self, auth, db):
        self.auth = auth
        self.db = db
        self.loop = asyncio.get_running_loop()
        self.clients = {}
        self.presences = {}
        self.pending_presence = set()

    def publish(self, event_type, payload):
        event = {"type": event_type, "payload": payload}
        if not self.loop.is_closed():
            with suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self._publish, event)

    def _publish(self, event):
        if not self.clients:
            return
        for queue, _ in self.clients.values():
            if not queue.full():
                queue.put_nowait(event)
            else:
                # Reconnect and reload canonical state if a client falls too far behind.
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(None)

        kind, payload = event["type"], event["payload"]
        if kind in {"agent.status", "agent.updated", "agent.presence"} and "presence" in payload:
            agent_id = payload["id"] if kind == "agent.updated" else payload["agent_id"]
            self.presences[agent_id] = payload["presence"]
        if kind in {"decision.created", "decision.updated"}:
            self._queue_presence([payload["agent_id"]])
        elif (kind in {"message.created", "message.updated"} and payload.get("sender_type") == "agent"
              and payload.get("status") == "done"):
            self._queue_presence(senders_affected_by_message(self.db, payload))

    def topic_archive_changed(self, topic_id):
        if self.clients:
            self._queue_presence([row[0] for row in self.db.all("""
                SELECT DISTINCT h.sender_id FROM messages m JOIN agent_dispatch_handoffs h ON h.message_id = m.id
                WHERE m.topic_id = ?
            """, (topic_id,))])

    def _queue_presence(self, agent_ids):
        if agent_ids and not self.pending_presence:
            self.loop.call_soon(self._refresh_presence)
        self.pending_presence.update(agent_ids)

    def _refresh_presence(self):
        agent_ids, self.pending_presence = self.pending_presence, set()
        if self.clients:
            for agent_id, presence in presence_for_agents(self.db, agent_ids).items():
                if self.presences.get(agent_id) != presence:
                    self._publish({"type": "agent.presence", "payload": {"agent_id": agent_id, "presence": presence}})

    def disconnect_session(self, token):
        for queue, client_token in self.clients.values():
            if client_token == token:
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(None)

    async def serve(self, socket: WebSocket):
        token = socket.cookies.get(COOKIE_NAME) or socket.query_params.get("session_token")
        if self.auth.user(token) is None:
            await socket.accept()
            await socket.close(code=4401)
            return

        queue = asyncio.Queue(maxsize=256)
        if not self.clients:
            self.presences.clear()
        self.clients[socket] = (queue, token)
        try:
            await socket.accept()
            await self._serve_client(socket, queue, token)
        finally:
            self.clients.pop(socket, None)

    async def _serve_client(self, socket, queue, token):
        sender = asyncio.create_task(self._send(socket, queue, token))
        receiver = asyncio.create_task(self._receive(socket))
        try:
            done, _ = await asyncio.wait((sender, receiver), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except (WebSocketDisconnect, OSError):
            pass
        finally:
            sender.cancel()
            receiver.cancel()
            await asyncio.gather(sender, receiver, return_exceptions=True)

    async def _send(self, socket, queue, token):
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=25)
            except TimeoutError:
                event = {"type": "ping", "payload": {}}
            if self.auth.user(token) is None:
                await socket.close(code=4401)
                return
            if event is None:
                await socket.close(code=1013)
                return
            await socket.send_json(event)

    @staticmethod
    async def _receive(socket):
        while True:
            await socket.receive_text()
