#!/usr/bin/env python3
"""Standalone Agora <-> WeChat ClawBot (iLink) bidirectional bridge.

- Inbound: long-polls WeChat ClawBot private chat from Master -> posts into
  Agora's `dm-master` stream topic -> waits for Agora's reply -> sends back to WeChat.
- Outbound: exposes loopback-only HTTP `http://127.0.0.1:8842/push` (and `/health`)
  so Agora's Notifier / HealthWatchdog / CLI can proactively ping Master on WeChat
  whenever there is an urgent alert, blocker, or decision needed.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

if __package__:
    from .bridge_text import split_chunks, strip_markdown
else:
    from bridge_text import split_chunks, strip_markdown

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [wechat-bridge] %(levelname)s %(message)s",
)
logger = logging.getLogger("agora-wechat-bridge")

ACCOUNT_PATH = Path(os.getenv("AGORA_WECHAT_ACCOUNT", "/home/xp/.config/agora/wechat-account.json"))
SECRET_PATH = Path(os.getenv("AGORA_WECHAT_BRIDGE_SECRET_FILE", "/home/xp/.config/agora/wechat-bridge.secret"))
AGORA_INTERNAL_URL = os.getenv("AGORA_INTERNAL_URL", "http://127.0.0.1:8840").rstrip("/")
LISTEN_HOST = os.getenv("AGORA_WECHAT_BRIDGE_HOST", "127.0.0.1")
LISTEN_PORT = int(os.getenv("AGORA_WECHAT_BRIDGE_PORT", "8842"))
BASE_URL_DEFAULT = "https://ilinkai.weixin.qq.com"
POLL_RETRY_SEC = 5
REPLY_TIMEOUT_SEC = 600


def load_bridge_secret() -> str:
    env_sec = os.getenv("AGORA_WECHAT_BRIDGE_SECRET", "").strip()
    if env_sec:
        return env_sec
    if SECRET_PATH.is_file():
        return SECRET_PATH.read_text(encoding="utf-8").strip()
    return ""


def trusted_url(url: str) -> str:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or not host.endswith(".weixin.qq.com")
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
    ):
        raise ValueError("Untrusted WeChat iLink URL")
    return url.rstrip("/")


class AccountStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = asyncio.Lock()
        self.state: dict[str, Any] = {
            "remark": "",
            "user_id": "",
            "token": "",
            "account_id": "",
            "base_url": BASE_URL_DEFAULT,
            "cursor": "",
            "contexts": {},
            "seen": [],
        }

    def load_sync(self) -> None:
        if not self.path.exists():
            logger.warning("WeChat account file missing at %s", self.path)
            return
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            self.state.update(data)
            if not isinstance(self.state.get("contexts"), dict):
                self.state["contexts"] = {}
            if not isinstance(self.state.get("seen"), list):
                self.state["seen"] = []

    async def save(self) -> None:
        async with self.lock:
            payload = json.dumps(self.state, ensure_ascii=False)

            def _write() -> None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                with open(tmp, "w", encoding="utf-8") as fh:
                    os.chmod(tmp, 0o600)
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.path)

            await asyncio.to_thread(_write)

    def target_user(self) -> tuple[str, str]:
        contexts = self.state.get("contexts") or {}
        uid = str(self.state.get("user_id") or "")
        if uid and contexts.get(uid):
            return uid, str(contexts[uid])
        for user, ctx in contexts.items():
            if ctx:
                return str(user), str(ctx)
        return uid, ""


class ILinkClient:
    def __init__(self, store: AccountStore) -> None:
        self.store = store
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=10.0), follow_redirects=False)
        self.send_lock = asyncio.Lock()

    async def close(self) -> None:
        await self.http.aclose()

    async def call(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        token = str(self.store.state.get("token") or "")
        if not token:
            raise RuntimeError("WeChat ClawBot token missing")
        base_url = trusted_url(str(self.store.state.get("base_url") or BASE_URL_DEFAULT))
        headers = {
            "AuthorizationType": "ilink_bot_token",
            "Authorization": f"Bearer {token}",
            "X-WECHAT-UIN": base64.b64encode(str(secrets.randbits(32)).encode()).decode(),
        }
        body = {"base_info": {"channel_version": "agora"}, **payload}
        resp = await self.http.post(f"{base_url}/ilink/bot/{endpoint}", json=body, headers=headers)
        if resp.status_code != 200:
            raise RuntimeError(f"iLink {endpoint} HTTP {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict):
            raise RuntimeError(f"iLink {endpoint} non-object response")
        code = int(data.get("errcode") or data.get("ret") or 0)
        if code:
            raise RuntimeError(f"iLink {endpoint} errcode={code}")
        return data

    async def get_updates(self, cursor: str) -> dict[str, Any]:
        try:
            return await self.call("getupdates", {"get_updates_buf": cursor})
        except (httpx.ReadTimeout, asyncio.TimeoutError):
            return {"msgs": [], "get_updates_buf": cursor}

    async def send_text(self, text: str, user_id: str | None = None) -> int:
        async with self.send_lock:
            target, ctx = self.store.target_user()
            if user_id and (self.store.state.get("contexts") or {}).get(user_id):
                target = user_id
                ctx = str(self.store.state["contexts"][user_id])
            if not target or not ctx:
                raise RuntimeError("Missing WeChat context_token; Master must send one WeChat message first.")
            chunks = split_chunks(strip_markdown(text))
            for chunk in chunks:
                await self.call(
                    "sendmessage",
                    {
                        "msg": {
                            "from_user_id": "",
                            "to_user_id": target,
                            "client_id": secrets.token_hex(16),
                            "message_type": 2,
                            "message_state": 2,
                            "context_token": ctx,
                            "item_list": [{"type": 1, "text_item": {"text": chunk}}],
                        }
                    },
                )
            return len(chunks)


class BridgeRuntime:
    def __init__(self) -> None:
        self.store = AccountStore(ACCOUNT_PATH)
        self.store.load_sync()
        self.client = ILinkClient(self.store)
        self.agora_http = httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0))
        self.secret = load_bridge_secret()
        self.connected = False
        self.last_error = ""
        self.last_poll_at = 0.0
        self.poll_task: asyncio.Task[None] | None = None
        self.reply_tasks: set[asyncio.Task[None]] = set()

    def status_dict(self) -> dict[str, Any]:
        target, ctx = self.store.target_user()
        return {
            "ok": self.connected and bool(ctx),
            "connected": self.connected,
            "remark": self.store.state.get("remark") or "",
            "has_token": bool(self.store.state.get("token")),
            "has_context": bool(ctx),
            "target_bound": bool(target),
            "last_poll_at": self.last_poll_at,
            "last_error": self.last_error,
        }

    async def start(self) -> None:
        self.poll_task = asyncio.create_task(self.poll_loop(), name="wechat-ilink-poll")

    async def stop(self) -> None:
        if self.poll_task:
            self.poll_task.cancel()
            try:
                await self.poll_task
            except asyncio.CancelledError:
                pass
        for t in list(self.reply_tasks):
            t.cancel()
        await self.client.close()
        await self.agora_http.aclose()

    async def poll_loop(self) -> None:
        logger.info("Starting WeChat ClawBot poll loop for remark=%s", self.store.state.get("remark"))
        while True:
            try:
                cursor = str(self.store.state.get("cursor") or "")
                data = await self.client.get_updates(cursor)
                self.connected = True
                self.last_error = ""
                self.last_poll_at = time.time()
                await self.handle_batch(data)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.connected = False
                self.last_error = str(exc)
                logger.warning("WeChat poll error: %s", exc)
                await asyncio.sleep(POLL_RETRY_SEC)

    async def handle_batch(self, data: dict[str, Any]) -> None:
        msgs = data.get("msgs") or []
        if isinstance(msgs, list):
            for msg in msgs:
                if not isinstance(msg, dict) or not msg.get("from_user_id"):
                    continue
                if msg.get("message_type", 1) != 1:
                    continue
                user = str(msg["from_user_id"])
                if msg.get("context_token"):
                    self.store.state["contexts"][user] = str(msg["context_token"])
                    if not self.store.state.get("user_id"):
                        self.store.state["user_id"] = user
                    await self.store.save()
                msg_key = f"{self.store.state.get('account_id', '')}:{user}:{msg.get('message_id') or msg.get('msg_id') or time.time_ns()}"
                seen = self.store.state.get("seen") or []
                if msg_key in seen:
                    continue
                parts: list[str] = []
                for item in msg.get("item_list") or []:
                    kind = item.get("type")
                    if kind == 1:
                        txt = str((item.get("text_item") or {}).get("text") or "").strip()
                        if txt:
                            parts.append(txt)
                    elif kind == 3:
                        txt = str((item.get("voice_item") or {}).get("text") or "").strip()
                        parts.append(txt or "[微信语音未转写]")
                    elif kind == 2:
                        parts.append("[Master 通过微信发来一张图片，暂请在 Agora 内查看/发送图片]")
                self.store.state["seen"] = (seen + [msg_key])[-1000:]
                await self.store.save()
                if parts:
                    combined = "\n".join(parts)
                    logger.info("Inbound WeChat message (%d chars) -> routing to Agora", len(combined))
                    task = asyncio.create_task(self.forward_to_agora_and_reply(user, combined))
                    self.reply_tasks.add(task)
                    task.add_done_callback(self.reply_tasks.discard)
        if "get_updates_buf" in data and data["get_updates_buf"] is not None:
            new_cursor = str(data["get_updates_buf"])
            if new_cursor != self.store.state.get("cursor"):
                self.store.state["cursor"] = new_cursor
                await self.store.save()

    async def forward_to_agora_and_reply(self, user_id: str, text: str) -> None:
        headers = {"X-Agora-Bridge-Secret": self.secret}
        try:
            resp = await self.agora_http.post(
                f"{AGORA_INTERNAL_URL}/api/internal/wechat/inbound",
                json={"text": text},
                headers=headers,
            )
            resp.raise_for_status()
            info = resp.json()
            topic_id = int(info["topic_id"])
            msg_id = int(info["message_id"])
        except Exception as exc:
            logger.error("Failed to route WeChat inbound to Agora: %s", exc)
            try:
                await self.client.send_text(f"Agora 内部通道暂时不可用：{exc}", user_id=user_id)
            except Exception:
                pass
            return

        # Wait for Agora's turn to finish and send final response back to WeChat
        deadline = time.monotonic() + REPLY_TIMEOUT_SEC
        while time.monotonic() < deadline:
            await asyncio.sleep(1.2)
            try:
                r = await self.agora_http.get(
                    f"{AGORA_INTERNAL_URL}/api/internal/wechat/reply",
                    params={"topic_id": topic_id, "after_message_id": msg_id},
                    headers=headers,
                )
                if not r.is_success:
                    continue
                data = r.json()
                if data.get("found") and data.get("status") in {"done", "error", "interrupted"}:
                    content = (data.get("content_md") or "").strip() or "(Agora 已完成处理，无文本回复)"
                    await self.client.send_text(content, user_id=user_id)
                    logger.info("Replied to WeChat from Agora msg_id=%s", data.get("message_id"))
                    return
            except Exception as exc:
                logger.warning("Polling Agora reply error: %s", exc)
        try:
            await self.client.send_text("⏳ Agora 仍在处理该任务，请打开 Agora 查看实时进展。", user_id=user_id)
        except Exception:
            pass


runtime = BridgeRuntime()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await runtime.start()
    try:
        yield
    finally:
        await runtime.stop()


app = FastAPI(title="Agora WeChat Bridge", lifespan=lifespan)


class PushBody(BaseModel):
    title: str = ""
    body: str
    urgent: bool = False


@app.get("/health")
async def health():
    return runtime.status_dict()


@app.post("/push")
async def push_wechat(body: PushBody, request: Request):
    secret = runtime.secret
    if secret and request.headers.get("X-Agora-Bridge-Secret", "") != secret:
        raise HTTPException(403, "Invalid bridge secret")
    prefix = f"【{body.title}】\n" if body.title.strip() else ""
    text = f"{prefix}{body.body.strip()}".strip()
    if not text:
        raise HTTPException(422, "Empty push body")
    try:
        chunks = await runtime.client.send_text(text)
    except Exception as exc:
        logger.warning("WeChat proactive push failed: %s", exc)
        raise HTTPException(502, str(exc)) from exc
    return {"ok": True, "chunks": chunks}


if __name__ == "__main__":
    uvicorn.run(app, host=LISTEN_HOST, port=LISTEN_PORT, log_level="info")
