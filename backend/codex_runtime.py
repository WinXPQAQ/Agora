"""Scope Codex app-server v2 events to the HQ employee's thread and turn."""
import json
import logging
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass
class ReplyItem:
    phase: str | None = None
    asynchronous: bool = False
    chunks: list[str] = field(default_factory=list)


class CodexTurnEvents:
    """Use the bridge's process, RPC and turn controls with a scoped event reader."""

    def run_turn(self, **kwargs):
        # The shared bridge returns ok=False for a completed turn with no text.
        # Keep the protocol outcome for HQ, including when a runtime is reused.
        self.completed_without_output = False
        return super().run_turn(**kwargs)

    def _send_raw(self, message):
        if message.get("method") == "turn/start":
            with self._state_lock:
                self._start_request = message["id"]
                self._early_events = []
                self._reply_items = {}
                self._children = set()
        super()._send_raw(message)

    def _rpc_response(self, message):
        request_id = message["id"]
        with self._state_lock:
            waiter = self._waiters.pop(request_id, None)
            if waiter is None:
                return
            early = []
            if request_id == getattr(self, "_start_request", None):
                self._start_request = None
                turn_id = ((message.get("result") or {}).get("turn") or {}).get("id")
                if turn_id and not message.get("error"):
                    self._active_turn_id = turn_id
                    early = self._early_events
                elif "error" not in message:
                    message = {"error": "turn/start returned no turn ID"}
                self._early_events = []
            self._responses[request_id] = message
        # The reader is the sole consumer of notifications, so replay preserves wire order.
        try:
            for method, params in early:
                self._notification(method, params)
        finally:
            waiter.set()

    def _record_item(self, item):
        if item.get("type") != "agentMessage" or not item.get("id"):
            return
        # Reinsert so a completed turn's item order takes precedence over the order
        # in which per-item deltas happened to arrive.
        entry = self._reply_items.pop(item["id"], None) or ReplyItem()
        self._reply_items[item["id"]] = entry
        if item.get("phase"):
            entry.phase = item["phase"]
        if item.get("delivery"):
            entry.asynchronous = True
        if item.get("text"):
            entry.chunks = [item["text"]]

    def _finish_root_turn(self, turn):
        # completed.items may contain the only full snapshot of the final message.
        for item in turn.get("items") or []:
            self._record_item(item)
        for entry in self._reply_items.values():
            if entry.asynchronous:
                continue
            text = "".join(entry.chunks).strip()
            if text and entry.phase == "final_answer":
                self._final_answer = text
            elif text and entry.phase is None:
                self._last_agent_msg = text   # Legacy models omit the phase.
        error = turn.get("error")
        with self._state_lock:
            if error:
                self._turn_error = str(error.get("message") or error) if isinstance(error, dict) else str(error)
            self._turn_status = turn.get("status") or "failed"
            self.completed_without_output = (
                self._turn_status == "completed" and not self._turn_error
                and not self._final_answer and not self._last_agent_msg
            )
            self._turn_active = False
            self._turn_done.set()

    def _notification(self, method, params):
        if not self._turn_active:
            return
        if method not in {"thread/started", "item/started", "item/updated", "item/completed",
                          "item/agentMessage/delta", "turn/completed", "error"}:
            return
        if getattr(self, "_start_request", None) is not None:
            # turn/started is also sent for subagents. Only our turn/start response
            # identifies this invocation, even on a reused or resumed root thread.
            self._early_events.append((method, params))
            return
        if not self._active_turn_id:
            return
        if method == "thread/started":
            thread = params.get("thread") or {}
            parent = thread.get("parentThreadId")
            if (thread.get("id") and thread["id"] != self._active_thread_id
                    and (parent == self._active_thread_id or parent in self._children)):
                self._children.add(thread["id"])
            return
        thread_id = params.get("threadId")
        child = thread_id != self._active_thread_id and thread_id in self._children
        turn = params.get("turn") or {}
        turn_id = turn.get("id") if method == "turn/completed" else params.get("turnId")
        if not child and (thread_id != self._active_thread_id or turn_id != self._active_turn_id):
            return
        if method in {"item/started", "item/updated", "item/completed"}:
            item = params.get("item") or {}
            if item.get("type") == "collabAgentToolCall":
                self._children.update(tid for tid in item.get("receiverThreadIds") or []
                                      if tid and tid != self._active_thread_id)
            elif item.get("type") == "subAgentActivity":
                target = item.get("agentThreadId")
                if target and target != self._active_thread_id:
                    self._children.add(target)
            if not child:
                self._record_item(item)
            if child and method == "item/completed" and item.get("type") == "agentMessage":
                summary = " ".join((item.get("text") or "")[:240].split())[:140]
                if summary and self._on_progress:
                    try:
                        self._on_progress(f"子 Agent 进展：{summary}")
                    except Exception:
                        logger.exception("Could not publish Codex subagent progress")
            else:
                self._emit_item_progress(method, item)
        elif not child:
            if method == "item/agentMessage/delta" and params.get("itemId"):
                entry = self._reply_items.setdefault(params["itemId"], ReplyItem())
                entry.chunks.append(params.get("delta") or "")
            elif method == "turn/completed":
                self._finish_root_turn(turn)
            elif method == "error" and not params.get("willRetry"):
                error = params.get("error") or params.get("message")
                self._turn_error = str(error.get("message") or error) if isinstance(error, dict) else str(error or "")

    def _reader_loop(self, proc):
        try:
            for line in proc.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if "id" in message and "method" in message:
                    self._handle_server_request(message)
                elif "id" in message:
                    self._rpc_response(message)
                else:
                    self._notification(message.get("method"), message.get("params") or {})
        except Exception:
            logger.exception("Codex app-server event reader stopped")
        finally:
            with self._state_lock:
                if self._proc is proc or self._proc is None:
                    for waiter in self._waiters.values():
                        waiter.set()
                    self._waiters.clear()
                    if self._turn_active:
                        self._turn_active = False
                        self._turn_status = "crashed"
                        self._turn_error = self._turn_error or "codex app-server exited unexpectedly"
                        self._turn_done.set()
