#!/usr/bin/env python3
"""Agora Self-Hosted Remote Runner (macOS / Linux, Python 3.9+).

Install dependency:
    pip install websockets

Example:
    python3 agora_remote_worker.py \\
        --url wss://<your-agora-host>:8443/ws/remote-worker \\
        --worker-id agora-ioa \\
        --token-file ~/.config/agora/worker.token \\
        --engine codex \\
        --workdir ~/projects
"""
from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import os
import platform
import shutil
import signal
import socket
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Optional

try:
    import websockets
except ImportError as exc:  # pragma: no cover - runtime guidance on remote machines
    raise SystemExit("Missing dependency 'websockets'. Install with: pip install websockets") from exc

RUNNER_VERSION = "1.0.0"
MIN_BACKOFF_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 30.0
DEFAULT_HEARTBEAT_INTERVAL = 20.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [agora-runner] %(levelname)s %(message)s",
)
logger = logging.getLogger("agora_remote_worker")


def read_worker_token(token_file: Optional[str]) -> str:
    if token_file:
        path = Path(token_file).expanduser()
        if not path.is_file():
            raise SystemExit(f"Token file not found: {path}")
        token = path.read_text(encoding="utf-8").strip()
    else:
        token = os.getenv("AGORA_WORKER_TOKEN", "").strip()
    if not token:
        raise SystemExit("Worker token is required via --token-file or AGORA_WORKER_TOKEN.")
    return token


def build_cli_command(engine: str, *, workdir: str, model: str, session_id: str) -> list[str]:
    if engine == "codex":
        binary = os.getenv("AGORA_CODEX_BIN", "codex")
        if session_id:
            cmd = [binary, "exec", "resume", "--json"]
            if model:
                cmd.extend(["--model", model])
            cmd.extend([session_id, "-"])
            return cmd
        cmd = [binary, "exec", "--json", "--skip-git-repo-check"]
        if model:
            cmd.extend(["--model", model])
        if workdir:
            cmd.extend(["-C", workdir])
        cmd.append("-")
        return cmd

    if engine == "hermes":
        binary = os.getenv("AGORA_HERMES_BIN", "hermes")
        cmd = [
            binary, "chat", "--format", "stream-json", "--yolo", "--accept-hooks",
            "--in", workdir or os.getcwd(), "--query-file", "-",
        ]
        if model:
            cmd.extend(["-m", model])
        if session_id:
            cmd.extend(["--resume", session_id])
        return cmd

    if engine == "agy":
        binary = os.getenv("AGORA_AGY_BIN", "agy")
        cmd = [binary]
        if model:
            cmd.extend(["--model", model])
        if session_id:
            cmd.extend(["--resume", session_id])
        return cmd

    raise ValueError(f"Unsupported engine: {engine}")


def _extract_codex_text(item: dict[str, Any]) -> str:
    text = item.get("text")
    if isinstance(text, str) and text:
        return text
    content = item.get("content")
    if isinstance(content, list):
        parts = [
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        return "".join(parts)
    return ""


async def terminate_process_group(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    with suppress(ProcessLookupError, OSError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(process.wait(), timeout=2.0)
        return
    except asyncio.TimeoutError:
        pass
    with suppress(ProcessLookupError, OSError):
        os.killpg(process.pid, signal.SIGKILL)
    with suppress(Exception):
        await process.wait()


class RemoteRunnerClient:
    def __init__(self, *, url: str, worker_id: str, token: str, engine: str,
                 model: str, workdir: str):
        self.url = url
        self.worker_id = worker_id
        self._token = token
        self.engine = engine
        self.default_model = model
        self.default_workdir = str(Path(workdir).expanduser().resolve())
        self.heartbeat_interval = DEFAULT_HEARTBEAT_INTERVAL
        self._stop = asyncio.Event()
        self._active_tasks: dict[str, asyncio.Task] = {}
        self._active_procs: dict[str, asyncio.subprocess.Process] = {}
        self._cancelled_turns: set[str] = set()
        self._send_lock = asyncio.Lock()

    def request_stop(self) -> None:
        self._stop.set()

    async def _send(self, ws: Any, payload: dict[str, Any]) -> None:
        async with self._send_lock:
            await ws.send(json.dumps(payload, ensure_ascii=False))

    def _connect_kwargs(self) -> dict[str, Any]:
        headers = {
            "X-Agora-Worker-Id": self.worker_id,
            "X-Agora-Worker-Token": self._token,
        }
        sig = inspect.signature(websockets.connect)
        header_param = "additional_headers" if "additional_headers" in sig.parameters else "extra_headers"
        return {header_param: headers, "ping_interval": None, "max_size": 16 * 1024 * 1024}

    async def run_forever(self) -> int:
        backoff = MIN_BACKOFF_SECONDS
        while not self._stop.is_set():
            try:
                logger.info(
                    "Connecting worker=%s engine=%s workdir=%s url=%s",
                    self.worker_id, self.engine, self.default_workdir, self.url,
                )
                async with websockets.connect(self.url, **self._connect_kwargs()) as ws:
                    backoff = MIN_BACKOFF_SECONDS
                    await self._run_session(ws)
            except websockets.exceptions.ConnectionClosed as exc:
                if exc.code == 4401:
                    logger.error("Authentication rejected by HQ (code 4401). Check worker ID and token.")
                    return 2
                logger.warning("Connection closed (code=%s); reconnecting in %.0fs", exc.code, backoff)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Connection error (%s); reconnecting in %.0fs", type(exc).__name__, backoff)

            if self._stop.is_set():
                break
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                backoff = min(MAX_BACKOFF_SECONDS, backoff * 2.0)

        await self._cancel_all_turns()
        return 0

    async def _run_session(self, ws: Any) -> None:
        await self._send(ws, {
            "type": "hello",
            "worker_id": self.worker_id,
            "host": socket.gethostname(),
            "os": f"{platform.system()} {platform.release()}",
            "engine": self.engine,
            "version": RUNNER_VERSION,
        })
        logger.info("Connected to HQ as %s", self.worker_id)
        ping_task = asyncio.create_task(self._heartbeat_loop(ws))
        stop_task = asyncio.create_task(self._stop.wait())
        try:
            while not self._stop.is_set():
                recv_task = asyncio.create_task(ws.recv())
                done, _ = await asyncio.wait((recv_task, stop_task), return_when=asyncio.FIRST_COMPLETED)
                if stop_task in done:
                    recv_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await recv_task
                    await ws.close(code=1000)
                    break
                raw = recv_task.result()
                if not isinstance(raw, str):
                    continue
                try:
                    frame = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(frame, dict):
                    await self._handle_frame(ws, frame)
        finally:
            ping_task.cancel()
            stop_task.cancel()
            with suppress(asyncio.CancelledError):
                await ping_task
            await self._cancel_all_turns()

    async def _heartbeat_loop(self, ws: Any) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(self.heartbeat_interval)
            try:
                await self._send(ws, {"type": "ping", "ts": time.time()})
            except Exception:
                return

    async def _handle_frame(self, ws: Any, frame: dict[str, Any]) -> None:
        kind = frame.get("type")
        if kind == "hello.ack":
            interval = frame.get("heartbeat_interval")
            if isinstance(interval, (int, float)) and 5 <= interval <= 60:
                self.heartbeat_interval = float(interval)
            return
        if kind == "ping":
            await self._send(ws, {"type": "pong", "ts": frame.get("ts")})
            return
        if kind == "pong":
            return
        if kind == "turn.start":
            turn_id = str(frame.get("turn_id") or "").strip()
            if not turn_id:
                return
            task = asyncio.create_task(self._execute_turn(ws, frame))
            self._active_tasks[turn_id] = task
            task.add_done_callback(lambda _t, tid=turn_id: self._active_tasks.pop(tid, None))
            return
        if kind == "turn.cancel":
            turn_id = str(frame.get("turn_id") or "").strip()
            if turn_id:
                await self._cancel_turn(turn_id)

    async def _cancel_turn(self, turn_id: str) -> None:
        self._cancelled_turns.add(turn_id)
        proc = self._active_procs.get(turn_id)
        if proc is not None:
            logger.info("Cancelling turn %s", turn_id)
            await terminate_process_group(proc)

    async def _cancel_all_turns(self) -> None:
        for turn_id in list(self._active_procs):
            await self._cancel_turn(turn_id)
        tasks = list(self._active_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _execute_turn(self, ws: Any, frame: dict[str, Any]) -> None:
        turn_id = str(frame.get("turn_id") or "")
        prompt = str(frame.get("prompt") or "")
        session_id = str(frame.get("session_id") or "")
        model = str(frame.get("model") or self.default_model or "")
        requested_cwd = str(frame.get("workdir") or "").strip()
        workdir = requested_cwd if (requested_cwd and Path(requested_cwd).is_dir()) else self.default_workdir

        try:
            cmd = build_cli_command(self.engine, workdir=workdir, model=model, session_id=session_id)
        except ValueError as exc:
            await self._send(ws, {"type": "turn.error", "turn_id": turn_id, "error": str(exc)})
            return

        if shutil.which(cmd[0]) is None:
            await self._send(ws, {
                "type": "turn.error",
                "turn_id": turn_id,
                "error": f"本机未找到执行命令 `{cmd[0]}`，请确认已安装并加入 PATH。",
            })
            return

        logger.info("Starting turn %s via %s in %s", turn_id, self.engine, workdir)
        await self._send(ws, {
            "type": "turn.trace",
            "turn_id": turn_id,
            "kind": "step",
            "text": f"远程节点已接单（{self.engine}）。",
        })

        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=workdir,
                start_new_session=True,
            )
        except OSError as exc:
            await self._send(ws, {
                "type": "turn.error",
                "turn_id": turn_id,
                "error": f"启动本地 CLI 失败：{exc}",
            })
            return

        self._active_procs[turn_id] = process
        next_session = session_id
        chunks: list[str] = []
        final_text = ""
        error_text = ""

        try:
            assert process.stdin is not None and process.stdout is not None and process.stderr is not None
            process.stdin.write(prompt.encode("utf-8"))
            await process.stdin.drain()
            process.stdin.close()

            async for raw_line in process.stdout:
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    continue
                parsed = self._parse_cli_line(line)
                if parsed is None:
                    chunks.append(line + "\n")
                    await self._send(ws, {"type": "turn.delta", "turn_id": turn_id, "delta": line + "\n"})
                    continue

                if parsed.get("session_id"):
                    next_session = parsed["session_id"]
                if parsed.get("trace"):
                    await self._send(ws, {
                        "type": "turn.trace",
                        "turn_id": turn_id,
                        "kind": parsed.get("trace_kind", "step"),
                        "text": parsed["trace"],
                    })
                if parsed.get("delta"):
                    chunks.append(parsed["delta"])
                    await self._send(ws, {"type": "turn.delta", "turn_id": turn_id, "delta": parsed["delta"]})
                if parsed.get("final"):
                    final_text = parsed["final"]
                if parsed.get("error"):
                    error_text = parsed["error"]

            stderr_bytes = await process.stderr.read()
            return_code = await process.wait()
        finally:
            self._active_procs.pop(turn_id, None)
            if process.returncode is None:
                await terminate_process_group(process)

        if turn_id in self._cancelled_turns:
            self._cancelled_turns.discard(turn_id)
            with suppress(Exception):
                await self._send(ws, {
                    "type": "turn.error",
                    "turn_id": turn_id,
                    "error": "已中止当前轮次。",
                    "session_id": next_session,
                    "interrupted": True,
                })
            return

        content = (final_text or "".join(chunks)).strip()
        if return_code != 0 or error_text:
            stderr_summary = stderr_bytes.decode("utf-8", errors="replace").strip()[:300]
            message = error_text or stderr_summary or f"{self.engine} 运行失败（退出码 {return_code}）。"
            await self._send(ws, {
                "type": "turn.error",
                "turn_id": turn_id,
                "error": message,
                "session_id": next_session,
                "interrupted": False,
            })
            return

        await self._send(ws, {
            "type": "turn.done",
            "turn_id": turn_id,
            "content": content,
            "session_id": next_session,
        })
        logger.info("Finished turn %s (%d chars)", turn_id, len(content))

    def _parse_cli_line(self, line: str) -> Optional[dict[str, str]]:
        if self.engine == "agy" and not line.startswith("{"):
            return None
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(event, dict):
            return None

        out: dict[str, str] = {}
        ev_type = str(event.get("type") or "")

        # Common session ID fields across codex / hermes / agy JSON streams
        for key in ("thread_id", "session_id"):
            val = event.get(key)
            if isinstance(val, str) and val:
                out["session_id"] = val
                break

        if self.engine == "codex":
            if ev_type in ("item.started", "item.completed") and isinstance(event.get("item"), dict):
                item = event["item"]
                item_type = str(item.get("type") or "")
                if item_type == "agent_message" and ev_type == "item.completed":
                    text = _extract_codex_text(item)
                    if text:
                        out["delta"] = text
                        out["final"] = text
                elif item_type == "command_execution":
                    cmd_str = str(item.get("command") or "")[:140]
                    if cmd_str:
                        out["trace_kind"] = "tool"
                        out["trace"] = f"{'执行' if ev_type == 'item.started' else '完成'}命令：{cmd_str}"
                elif item_type == "reasoning" and ev_type == "item.completed":
                    summary = _extract_codex_text(item)[:160]
                    if summary:
                        out["trace_kind"] = "step"
                        out["trace"] = summary
            elif ev_type == "error":
                msg = event.get("message") or event.get("error")
                if isinstance(msg, str) and msg:
                    out["error"] = msg
            elif ev_type == "turn.failed" and isinstance(event.get("error"), dict):
                msg = event["error"].get("message")
                if isinstance(msg, str) and msg:
                    out["error"] = msg
            return out

        if self.engine == "hermes":
            if ev_type == "text":
                delta = event.get("text", event.get("delta"))
                if isinstance(delta, str) and delta:
                    out["delta"] = delta
            elif ev_type == "tool_use":
                name = str(event.get("name") or "tool")[:80]
                out["trace_kind"] = "tool"
                out["trace"] = f"调用工具 {name}"
            elif ev_type == "tool_result":
                name = str(event.get("name") or "tool")[:80]
                out["trace_kind"] = "tool"
                out["trace"] = f"工具 {name} 完成"
            elif ev_type == "result":
                if isinstance(event.get("text"), str) and event["text"]:
                    out["final"] = event["text"]
                if event.get("error"):
                    out["error"] = str(event["error"])
            return out

        # agy structured JSON fallback
        delta = event.get("delta") or event.get("text")
        if isinstance(delta, str) and delta:
            out["delta"] = delta
        if event.get("error"):
            out["error"] = str(event["error"])
        return out


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Agora Self-Hosted Remote Runner")
    parser.add_argument(
        "--url",
        default=os.getenv("AGORA_WORKER_URL", "").strip(),
        help="HQ WebSocket URL, e.g. wss://<host>:8443/ws/remote-worker",
    )
    parser.add_argument(
        "--worker-id",
        default=os.getenv("AGORA_WORKER_ID", "agora-ioa").strip() or "agora-ioa",
        help="Registered remote worker agent ID (default: agora-ioa)",
    )
    parser.add_argument(
        "--token-file",
        default=os.getenv("AGORA_WORKER_TOKEN_FILE", "").strip() or None,
        help="Path to file containing worker token (or set AGORA_WORKER_TOKEN)",
    )
    parser.add_argument(
        "--engine",
        choices=("codex", "agy", "hermes"),
        default=os.getenv("AGORA_WORKER_ENGINE", "codex").strip() or "codex",
        help="Local CLI engine to execute turns (default: codex)",
    )
    parser.add_argument(
        "--model",
        default=os.getenv("AGORA_WORKER_MODEL", "").strip(),
        help="Optional default model override",
    )
    parser.add_argument(
        "--workdir",
        default=os.getenv("AGORA_WORKER_WORKDIR", "").strip() or os.getcwd(),
        help="Default working directory for local CLI execution",
    )
    args = parser.parse_args(argv)
    if not args.url:
        parser.error("--url (or AGORA_WORKER_URL) is required")
    return args


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    token = read_worker_token(args.token_file)
    runner = RemoteRunnerClient(
        url=args.url,
        worker_id=args.worker_id,
        token=token,
        engine=args.engine,
        model=args.model,
        workdir=args.workdir,
    )

    async def _run() -> int:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with suppress(NotImplementedError):
                loop.add_signal_handler(sig, runner.request_stop)
        return await runner.run_forever()

    return asyncio.run(_run())


if __name__ == "__main__":
    raise SystemExit(main())
