#!/usr/bin/env python3
"""Single-process QQ official C2C gateway and loopback notification bridge."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import secrets
import stat
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime
from functools import cached_property
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
import uvicorn
import websockets
from fastapi import FastAPI, HTTPException, Request
from pydantic import AliasChoices, BaseModel, Field
from websockets.exceptions import ConnectionClosed

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.config import qq_bridge_secret
from scripts.bridge_text import split_chunks, strip_markdown
from scripts.qq_references import ReferenceStore

logger = logging.getLogger("agora-qq-bridge")
# Frame-level DEBUG logs would include the credentials in IDENTIFY and RESUME.
wire_logger = logging.getLogger("agora-qq-wire")
wire_logger.disabled = True

TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
DEFAULT_CONFIG = "/home/xp/.config/agora/qq-bot.json"
C2C_INTENT = 1 << 25
PASSIVE_SECONDS = 50 * 60
PASSIVE_CHUNKS = 4  # Same C2C reply budget as the MaiBot official adapter.
REPLY_TIMEOUT = 2 * 60 * 60
UNBOUND = "QQ master_openid not bound yet"
MD5_10M_BYTES = 10002432
MAX_PUSH_FILE_BYTES = 20 * 1024 * 1024
MEDIA_UPLOAD_TIMEOUT = 120.0

IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".mkv", ".webm", ".avi"})
VOICE_EXTENSIONS = frozenset({".silk", ".amr", ".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac"})

SENSITIVE_FILE_SUFFIXES = frozenset({
    ".token", ".key", ".pem", ".p12", ".pfx", ".jks", ".secret", ".kdbx",
})
SENSITIVE_FILE_NAMES = frozenset({
    "qq-bot.json", "remote-workers.json",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
    ".netrc", "credentials", "secrets.json", "secrets.yaml", "secrets.yml",
})


class BridgeError(Exception):
    """Only locally authored, non-sensitive diagnostics may be exposed."""


class SendRejected(BridgeError):
    """QQ explicitly rejected the payload, so dropping its quote is safe."""


def identifier(value):
    return value.strip() if isinstance(value, str) else ""


def extract_message_scene_fields(payload):
    """Read only the two quote fields. Values may contain '=' padding."""
    scene = payload.get("message_scene")
    ext = scene.get("ext") if isinstance(scene, dict) else None
    fields = {}
    if isinstance(ext, list):
        for item in ext:
            key, _, value = identifier(item).partition("=")
            if key in {"msg_idx", "ref_msg_idx"}:
                fields[key] = value.strip()
    elif isinstance(ext, dict):
        fields = ext
    return identifier(fields.get("msg_idx")), identifier(fields.get("ref_msg_idx"))


def sent_reference(response):
    data = response.get("data")
    if isinstance(data, dict):
        response = {**response, **data}
    ext = response.get("ext_info")
    ext = ext if isinstance(ext, dict) else {}
    idx = (identifier(ext.get("ref_idx")) or identifier(ext.get("msg_idx"))
           or identifier(response.get("msg_idx")) or identifier(response.get("ref_idx")))
    return idx, identifier(response.get("id")) or identifier(response.get("msg_id"))


def diagnostic(exc):
    return str(exc) if isinstance(exc, BridgeError) else f"QQ bridge failure ({type(exc).__name__})"


def trusted_endpoint(url, scheme):
    parsed = urlsplit(url)
    if (parsed.scheme != scheme or not (parsed.hostname or "").endswith(".qq.com")
            or parsed.username is not None or parsed.port not in (None, 443) or parsed.fragment
            or (scheme == "https" and parsed.query)):
        raise BridgeError("Invalid QQ endpoint")
    return url


def valid_presigned_url(url):
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
    )


def infer_qq_file_type(file_name: str) -> int:
    ext = Path(file_name).suffix.lower()
    if ext in IMAGE_EXTENSIONS:
        return 1
    if ext in VIDEO_EXTENSIONS:
        return 2
    if ext in VOICE_EXTENSIONS:
        return 3
    return 4


def is_sensitive_file_path(path: Path) -> bool:
    for part in path.parts:
        lower = part.lower()
        if lower == ".env" or lower.startswith(".env.") or lower.endswith(".env"):
            return True
    name = path.name.lower()
    if name in SENSITIVE_FILE_NAMES:
        return True
    if any(name.endswith(suffix) for suffix in SENSITIVE_FILE_SUFFIXES):
        return True
    return False


def validate_push_file(file_path: str, file_name: str = "") -> tuple[Path, str, int]:
    raw = (file_path or "").strip()
    if not raw or "\x00" in raw:
        raise HTTPException(400, "Invalid file_path")
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise HTTPException(400, "file_path must be an absolute path")
    if is_sensitive_file_path(candidate):
        raise HTTPException(400, "Sending sensitive credential files is forbidden")
    try:
        resolved = candidate.resolve(strict=False)
    except OSError:
        raise HTTPException(400, "Invalid file_path") from None
    if is_sensitive_file_path(resolved):
        raise HTTPException(400, "Sending sensitive credential files is forbidden")
    if not resolved.exists():
        raise HTTPException(404, "File not found")
    try:
        st = resolved.stat()
    except OSError:
        raise HTTPException(404, "File not found") from None
    if not stat.S_ISREG(st.st_mode):
        raise HTTPException(400, "Path is not a regular file")
    if st.st_size <= 0:
        raise HTTPException(400, "File is empty")
    if st.st_size > MAX_PUSH_FILE_BYTES:
        raise HTTPException(400, f"File exceeds {MAX_PUSH_FILE_BYTES // (1024 * 1024)} MB limit")

    chosen_name = (file_name or "").strip() or candidate.name
    if (not chosen_name or "\x00" in chosen_name or "/" in chosen_name or "\\" in chosen_name
            or chosen_name in {".", ".."}):
        raise HTTPException(400, "Invalid file_name")
    return resolved, chosen_name, st.st_size


def message_time(raw):
    now = time.time()
    try:
        if isinstance(raw, (int, float)) or str(raw).isdigit():
            value = float(raw)
            if value > 1e12:
                value /= 1000
        else:
            value = datetime.fromisoformat(raw).timestamp()
        return min(now, value) if math.isfinite(value) else now
    except (TypeError, ValueError, OverflowError, OSError):
        return now


class QQClient:
    def __init__(self, path: Path, http: httpx.AsyncClient):
        self.path = path
        self.http = http
        self.account = json.loads(path.read_text(encoding="utf-8"))
        if not self.account.get("app_id") or not self.account.get("app_secret"):
            raise BridgeError("Missing QQ bot credentials")
        self.base = trusted_endpoint(
            (self.account.get("api_base") or "https://api.sgroup.qq.com").rstrip("/"), "https",
        )
        self.master = (self.account.get("master_openid") or "").strip()
        self.token = ""
        self.refresh_at = 0.0
        self.token_lock = asyncio.Lock()
        self.send_lock = asyncio.Lock()

    @cached_property
    def references(self):
        # First access follows bind(), including on an initially unbound bot.
        return ReferenceStore(self.path, str(self.account["app_id"]), self.master)

    def bind(self, openid):
        # Called serially by the gateway reader, before dispatching any work.
        if self.master:
            return self.master == openid
        current = json.loads(self.path.read_text(encoding="utf-8"))
        if current != self.account:
            raise BridgeError("QQ configuration changed before binding, please reload")
        current["master_openid"] = openid
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".qq-bot-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                os.fchmod(out.fileno(), 0o600)
                json.dump(current, out, ensure_ascii=False, indent=2)
                out.flush()
                os.fsync(out.fileno())
            os.replace(name, self.path)
        finally:
            Path(name).unlink(missing_ok=True)
        self.master = openid
        logger.info("QQ master binding saved")
        return True

    @staticmethod
    def response_data(response, operation):
        if not response.is_success:
            if operation == "send" and response.status_code in {400, 403, 404, 410, 422}:
                raise SendRejected(f"QQ send HTTP {response.status_code}")
            raise BridgeError(f"QQ {operation} HTTP {response.status_code}")
        if operation == "send" and not response.content:
            return {}
        data = response.json()
        if not isinstance(data, dict):
            raise BridgeError(f"QQ {operation} rejected")
        if data.get("code") not in (None, 0, "0"):
            error = SendRejected if operation == "send" else BridgeError
            raise error(f"QQ {operation} rejected")
        return data

    async def authorize(self):
        async with self.token_lock:
            now = time.monotonic()
            if self.token and now < self.refresh_at:
                return self.token
            response = await self.http.post(TOKEN_URL, json={
                "appId": str(self.account["app_id"]), "clientSecret": self.account["app_secret"],
            })
            data = self.response_data(response, "authorization")
            token = data.get("access_token")
            ttl = int(data.get("expires_in") or 0)
            if not isinstance(token, str) or not token or ttl <= 0:
                raise BridgeError("Invalid QQ authorization response")
            self.token = token
            self.refresh_at = now + (ttl - 300 if ttl > 300 else ttl * 0.8)
            return token

    async def refresh_loop(self):
        while True:
            try:
                await self.authorize()
                await asyncio.sleep(max(1, self.refresh_at - time.monotonic()))
            except Exception as exc:
                logger.warning("Token refresh failed: %s", diagnostic(exc))
                await asyncio.sleep(15)

    async def request(self, method, path, **kwargs):
        for attempt in range(2):
            token = await self.authorize()
            response = await self.http.request(method, self.base + path,
                                               headers={"Authorization": f"QQBot {token}"}, **kwargs)
            # Only retry a definitive authorization rejection, never an ambiguous send timeout.
            if response.status_code == 401 and attempt == 0:
                if self.token == token:
                    self.token = ""
                continue
            return self.response_data(response, "gateway" if method == "GET" else "send")

    async def send_text(self, text, *, msg_id=None, received_at=0, msg_idx="", agora_message_id=None,
                        receipts=None):
        if not self.master:
            raise BridgeError(UNBOUND)
        path = f"/v2/users/{quote(self.master, safe='')}/messages"
        chunks = split_chunks(strip_markdown(text))
        if not chunks:
            raise BridgeError("Empty QQ message")
        async with self.send_lock:
            for index, chunk in enumerate(chunks, 1):
                payload = {"msg_type": 0, "content": chunk}
                if msg_id and index <= PASSIVE_CHUNKS and time.time() - received_at < PASSIVE_SECONDS:
                    payload.update(msg_id=msg_id, msg_seq=index)
                if index == 1 and msg_idx.startswith("REFIDX_"):
                    quoted = {**payload, "message_reference": {"message_id": msg_idx}}
                    try:
                        response = await self.request("POST", path, json=quoted)
                    except SendRejected:
                        # Retry this fragment only, preserving the passive idempotency key.
                        response = await self.request("POST", path, json=payload)
                else:
                    response = await self.request("POST", path, json=payload)
                ref_idx, qq_id = sent_reference(response)
                if agora_message_id:
                    self.references.remember(agora_message_id, ref_idx=ref_idx, qq_msg_id=qq_id)
                elif receipts is not None:
                    receipts.append((ref_idx, qq_id))
        return len(chunks)

    async def upload_media(self, binary: bytes, file_name: str, *, file_type: int) -> str:
        """Upload media via QQ official chunked upload API and return file_info."""
        if not self.master:
            raise BridgeError(UNBOUND)
        base_path = f"/v2/users/{quote(self.master, safe='')}"

        def prepare_metadata():
            return {
                "file_type": file_type,
                "file_size": str(len(binary)),
                "file_name": file_name,
                "md5": hashlib.md5(binary).hexdigest(),
                "sha1": hashlib.sha1(binary).hexdigest(),
                "md5_10m": hashlib.md5(binary[:MD5_10M_BYTES]).hexdigest(),
            }

        prepare = await self.request(
            "POST",
            f"{base_path}/upload_prepare",
            json=await asyncio.to_thread(prepare_metadata),
            timeout=MEDIA_UPLOAD_TIMEOUT,
        )
        upload_id = identifier(prepare.get("upload_id"))
        block_size = int(prepare.get("block_size") or 0)
        parts = prepare.get("parts")
        if not upload_id or block_size <= 0 or not isinstance(parts, list) or not parts:
            raise BridgeError("QQ upload_prepare missing upload_id, block_size, or parts")
        try:
            index_base = min(int(part["index"]) for part in parts)
        except (KeyError, TypeError, ValueError):
            raise BridgeError("QQ upload_prepare returned invalid part index") from None
        if index_base not in (0, 1):
            raise BridgeError(f"QQ upload_prepare invalid part index base: {index_base}")

        for part in parts:
            index = int(part["index"])
            presigned_url = identifier(part.get("presigned_url"))
            if not valid_presigned_url(presigned_url):
                raise BridgeError(f"QQ media part {index} presigned_url invalid")
            offset = (index - index_base) * block_size
            chunk = binary[offset : offset + block_size]
            if not chunk:
                raise BridgeError(f"QQ media part {index} out of file range")
            # Presigned URL carries its own signature; never attach QQBot Authorization header.
            put_response = await self.http.put(
                presigned_url,
                content=chunk,
                timeout=MEDIA_UPLOAD_TIMEOUT,
                follow_redirects=False,
            )
            if not put_response.is_success:
                raise BridgeError(f"QQ media part {index} upload HTTP {put_response.status_code}")
            chunk_md5 = await asyncio.to_thread(lambda data: hashlib.md5(data).hexdigest(), chunk)
            await self.request(
                "POST",
                f"{base_path}/upload_part_finish",
                json={
                    "upload_id": upload_id,
                    "part_index": index,
                    "block_size": str(len(chunk)),
                    "md5": chunk_md5,
                },
                timeout=MEDIA_UPLOAD_TIMEOUT,
            )

        result = await self.request(
            "POST",
            f"{base_path}/files",
            json={
                "file_type": file_type,
                "srv_send_msg": False,
                "file_name": file_name,
                "upload_id": upload_id,
            },
            timeout=MEDIA_UPLOAD_TIMEOUT,
        )
        file_info = identifier(result.get("file_info"))
        if not file_info:
            raise BridgeError("QQ media upload missing file_info")
        return file_info

    async def send_file(self, binary: bytes, file_name: str, *, file_type: int, caption: str = "",
                        agora_message_id=None, receipts=None):
        if not self.master:
            raise BridgeError(UNBOUND)
        file_info = await self.upload_media(binary, file_name, file_type=file_type)
        path = f"/v2/users/{quote(self.master, safe='')}/messages"
        content = strip_markdown(caption).strip() if caption and caption.strip() else " "
        payload = {
            "msg_type": 7,
            "media": {"file_info": file_info},
            "content": content or " ",
        }
        async with self.send_lock:
            response = await self.request("POST", path, json=payload, timeout=MEDIA_UPLOAD_TIMEOUT)
            ref_idx, qq_id = sent_reference(response)
            if agora_message_id:
                self.references.remember(agora_message_id, ref_idx=ref_idx, qq_msg_id=qq_id)
            elif receipts is not None:
                receipts.append((ref_idx, qq_id))
        return {"file_info": file_info, "ref_idx": ref_idx, "msg_id": qq_id}


class BridgeRuntime:
    def __init__(self, client: QQClient, agora: httpx.AsyncClient, secret: str):
        self.client = client
        self.agora = agora
        self.secret = secret
        self.connected = False
        self.session_id = ""
        self.seq = None
        self.last_error = ""
        self.last_poll_at = 0.0
        self.seen = {}
        self.tasks = set()
        self.inbound_lock = asyncio.Lock()

    def status(self):
        return {
            "ok": self.connected and bool(self.client.master) and bool(self.secret),
            "connected": self.connected, "target_bound": bool(self.client.master),
            "has_token": bool(self.client.token), "last_poll_at": self.last_poll_at,
            "last_error": self.last_error,
        }

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def stop(self):
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def handle_message(self, data):
        author = data.get("author") or {}
        user = author.get("user_openid") if isinstance(author, dict) else None
        msg_id = data.get("id") or data.get("msg_id")
        if not isinstance(user, str) or not user.strip() or not isinstance(msg_id, str) or not msg_id:
            return
        if not self.client.bind(user) or msg_id in self.seen:
            return
        text = data.get("content")
        if not isinstance(text, str) or not text.strip():
            return
        self.seen[msg_id] = None
        if len(self.seen) > 1000:
            del self.seen[next(iter(self.seen))]
        msg_idx, ref_idx = extract_message_scene_fields(data)
        reference = data.get("message_reference")
        fallback = identifier(reference.get("message_id")) if isinstance(reference, dict) else ""
        self.spawn(self.forward_and_reply(msg_id, text.strip(), message_time(data.get("timestamp")),
                                          msg_idx=msg_idx, quoted=(ref_idx, fallback)))

    async def submit(self, msg_id, text, headers, *, msg_idx="", quoted=()):
        # The HQ transaction deduplicates by QQ ID, including when the first
        # response was lost. Only serialize submission, never the wait for a turn.
        async with self.inbound_lock:
            # Resolve under the same lock as the preceding event's HQ commit.
            refs = self.client.references
            payload = {"text": text, "msg_id": msg_id}
            reply_id = refs.resolve(*quoted)
            if reply_id is not None:
                payload["reply_to_message_id"] = reply_id
            for delay in (0, 1, 3):
                if delay:
                    await asyncio.sleep(delay)
                try:
                    response = await self.agora.post("/api/internal/qq/inbound", headers=headers, json=payload)
                    if response.status_code == 422 and "reply_to_message_id" in payload:
                        # The DM may have changed or the old message may have been deleted.
                        payload.pop("reply_to_message_id")
                        response = await self.agora.post("/api/internal/qq/inbound", headers=headers, json=payload)
                except httpx.TransportError:
                    continue
                if response.is_server_error:
                    continue
                response.raise_for_status()
                info = response.json()
                refs.remember(info["message_id"], ref_idx=msg_idx, qq_msg_id=msg_id)
                if info.get("duplicate") and not delay:
                    return None
                return info
        raise BridgeError("HQ inbound unavailable")

    async def forward_and_reply(self, msg_id, text, received_at, *, msg_idx="", quoted=()):
        headers = {"X-Agora-Bridge-Secret": self.secret}
        reply_id = None
        try:
            info = await self.submit(msg_id, text, headers, msg_idx=msg_idx, quoted=quoted)
            if info is None:
                return
            if info.get("dispatch") in {"paused", "unavailable"}:
                reply = "消息已记录，Agora 暂时无法接单，请打开总部查看。"
            else:
                reply, reply_id = await self.wait_for_reply(info, headers)
        except Exception as exc:
            logger.warning("QQ inbound failed: %s", diagnostic(exc))
            reply = "Agora 内部通道暂时不可用，请打开总部确认消息状态。"
        try:
            await self.client.send_text(reply, msg_id=msg_id, received_at=received_at,
                                        msg_idx=msg_idx, agora_message_id=reply_id)
        except Exception as exc:
            logger.warning("QQ reply failed: %s", diagnostic(exc))

    async def wait_for_reply(self, info, headers):
        params = {"topic_id": info["topic_id"], "after_message_id": info["message_id"]}
        deadline = time.monotonic() + REPLY_TIMEOUT
        delay = 1.2
        while time.monotonic() < deadline:
            try:
                response = await self.agora.get("/api/internal/qq/reply", headers=headers, params=params)
                if response.status_code == 403:
                    raise BridgeError("HQ bridge authentication failed")
                response.raise_for_status()
                data = response.json()
                if data.get("found") and data.get("status") in {"done", "error", "interrupted"}:
                    text = (data.get("content_md") or "").strip() or "Agora 已完成处理，无文本回复。"
                    return text, data.get("message_id")
            except (httpx.HTTPError, ValueError):
                pass  # HQ may be briefly unavailable during a reload.
            await asyncio.sleep(delay)
            delay = min(5, delay * 1.1)
        return "Agora 仍在处理该任务，请打开总部查看实时进展。", None

    async def record_push(self, text, receipts):
        # Standalone alerts have no source message. Create a single non-dispatching
        # target for all fragments, only after QQ confirms the send with an index.
        if not any(idx for idx, _ in receipts):
            return
        try:
            async with asyncio.timeout(1.5):
                response = await self.agora.post("/api/internal/qq/push-record", json={"text": text[:20000]},
                                                 headers={"X-Agora-Bridge-Secret": self.secret})
                response.raise_for_status()
                message_id = response.json()["message_id"]
                for idx, qq_id in receipts:
                    self.client.references.remember(message_id, ref_idx=idx, qq_msg_id=qq_id)
        except Exception as exc:
            # QQ has already delivered. A failed lookup must never trigger a second channel.
            logger.warning("QQ push reference unavailable: %s", diagnostic(exc))

    def reset_gateway(self):
        self.session_id = ""
        self.seq = None
        self.client.token = ""

    async def gateway_loop(self):
        delay = 1
        while True:
            rate_limited = False
            try:
                gateway = await self.client.request("GET", "/gateway")
                url = trusted_endpoint(gateway["url"], "wss")
                async with websockets.connect(url, ping_interval=None, open_timeout=15, close_timeout=3,
                                              logger=wire_logger, proxy=None) as ws:
                    await self.gateway_session(ws)
                self.last_error = "Gateway requested reconnect"
            except ConnectionClosed as exc:
                code = exc.rcvd.code if exc.rcvd else None
                if code in {4006, 4007, 4009} or (code is not None and 4900 <= code <= 4913):
                    self.reset_gateway()
                elif code == 4004:
                    self.client.token = ""
                elif code == 4008:
                    rate_limited = True
                self.last_error = f"Gateway closed ({code})"
            except Exception as exc:
                self.last_error = diagnostic(exc)
            finally:
                ready = self.connected
                self.connected = False
            if ready:
                delay = 1
            if rate_limited:
                delay = 60
            logger.warning("%s, reconnecting in %ds", self.last_error, delay)
            await asyncio.sleep(delay)
            delay = 1 if ready else min(delay * 2, 60)

    async def gateway_session(self, ws):
        hello = json.loads(await asyncio.wait_for(ws.recv(), 15))
        if hello.get("op") != 10:
            raise BridgeError("Expected QQ HELLO")
        interval = float(hello["d"]["heartbeat_interval"]) / 1000
        if not math.isfinite(interval) or interval <= 0:
            raise BridgeError("Invalid QQ heartbeat interval")
        auth = {"token": f"QQBot {await self.client.authorize()}"}
        if self.session_id and self.seq is not None:
            auth.update(session_id=self.session_id, seq=self.seq)
            op = 6
        else:
            auth.update(intents=C2C_INTENT, shard=[0, 1])
            op = 2
        await ws.send(json.dumps({"op": op, "d": auth}))

        # Use an absolute deadline so a busy dispatch stream cannot starve heartbeats.
        loop = asyncio.get_running_loop()
        heartbeat = loop.time() + interval
        ready_by = loop.time() + 30
        acknowledged = True
        while True:
            now = loop.time()
            if not self.connected and now >= ready_by:
                raise BridgeError("QQ gateway login timed out")
            if now >= heartbeat:
                if not acknowledged:
                    raise BridgeError("QQ heartbeat not acknowledged")
                await ws.send(json.dumps({"op": 1, "d": self.seq}))
                acknowledged = False
                heartbeat = loop.time() + interval
            try:
                async with asyncio.timeout_at(heartbeat if self.connected else min(ready_by, heartbeat)):
                    frame = json.loads(await ws.recv())
            except TimeoutError:
                continue
            self.last_poll_at = time.time()
            op, data = frame.get("op"), frame.get("d")
            if op == 11:
                acknowledged = True
            elif op == 1:
                await ws.send(json.dumps({"op": 1, "d": self.seq}))
            elif op in (7, 9):
                if op == 9 and data is not True:
                    self.reset_gateway()
                return
            elif op == 0:
                event = frame.get("t")
                if event == "READY":
                    self.session_id = data["session_id"]
                if event in {"READY", "RESUMED"}:
                    self.connected = True
                    self.last_error = ""
                # A RESUME can replay dispatches before RESUMED.
                if event == "C2C_MESSAGE_CREATE" and isinstance(data, dict):
                    self.handle_message(data)
                if isinstance(frame.get("s"), int):
                    self.seq = frame["s"]


@asynccontextmanager
async def lifespan(app):
    secret = qq_bridge_secret()
    if not secret:
        raise BridgeError("QQ bridge secret missing")
    internal = os.getenv("AGORA_INTERNAL_URL", "http://127.0.0.1:8840")
    async with (httpx.AsyncClient(timeout=8, trust_env=False) as http,
                httpx.AsyncClient(base_url=internal, timeout=15, trust_env=False) as agora):
        client = QQClient(Path(os.getenv("AGORA_QQ_CONFIG", DEFAULT_CONFIG)), http)
        runtime = app.state.runtime = BridgeRuntime(client, agora, secret)
        runtime.spawn(client.refresh_loop())
        runtime.spawn(runtime.gateway_loop())
        try:
            yield
        finally:
            await runtime.stop()


app = FastAPI(title="Agora QQ Bridge", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


class PushBody(BaseModel):
    title: str = ""
    body: str
    urgent: bool = False
    agora_message_id: int | None = Field(default=None, gt=0, le=(1 << 63) - 1, strict=True,
                                         validation_alias=AliasChoices("agora_message_id", "message_id"))


class PushFileBody(BaseModel):
    file_path: str
    file_name: str = ""
    file_type: int | None = Field(default=None, ge=1, le=4, strict=True)
    caption: str = ""
    agora_message_id: int | None = Field(default=None, gt=0, le=(1 << 63) - 1, strict=True,
                                         validation_alias=AliasChoices("agora_message_id", "message_id"))


def verify_bridge_secret(request: Request, runtime: BridgeRuntime) -> None:
    provided = request.headers.get("X-Agora-Bridge-Secret", "")
    if not runtime.secret or not secrets.compare_digest(provided.encode(), runtime.secret.encode()):
        raise HTTPException(403, "Invalid bridge secret")


@app.get("/health")
async def health(request: Request):
    return request.app.state.runtime.status()


@app.post("/push")
async def push(body: PushBody, request: Request):
    runtime = request.app.state.runtime
    verify_bridge_secret(request, runtime)
    if not runtime.client.master:
        raise HTTPException(503, UNBOUND)
    prefix = f"【{body.title.strip()}】\n" if body.title.strip() else ""
    text = (prefix + body.body.strip()).strip()
    if not text:
        raise HTTPException(422, "Empty push body")
    receipts = []
    try:
        async with asyncio.timeout(10):
            chunks = await runtime.client.send_text(text, agora_message_id=body.agora_message_id, receipts=receipts)
    except Exception as exc:
        detail = diagnostic(exc)
        logger.warning("QQ push failed: %s", detail)
        raise HTTPException(502, detail) from None
    if receipts:
        await runtime.record_push(text, receipts)
    return {"ok": True, "chunks": chunks}


@app.post("/push-file")
async def push_file(body: PushFileBody, request: Request):
    runtime = request.app.state.runtime
    verify_bridge_secret(request, runtime)
    if not runtime.client.master:
        raise HTTPException(503, UNBOUND)
    resolved, file_name, size = validate_push_file(body.file_path, body.file_name)
    file_type = body.file_type if body.file_type is not None else infer_qq_file_type(file_name)
    try:
        binary = await asyncio.to_thread(resolved.read_bytes)
    except OSError:
        raise HTTPException(400, "Failed to read file") from None
    if not binary:
        raise HTTPException(400, "File is empty")
    if len(binary) > MAX_PUSH_FILE_BYTES:
        raise HTTPException(400, f"File exceeds {MAX_PUSH_FILE_BYTES // (1024 * 1024)} MB limit")
    receipts = []
    try:
        async with asyncio.timeout(MEDIA_UPLOAD_TIMEOUT):
            sent = await runtime.client.send_file(
                binary,
                file_name,
                file_type=file_type,
                caption=body.caption,
                agora_message_id=body.agora_message_id,
                receipts=receipts,
            )
    except Exception as exc:
        detail = diagnostic(exc)
        logger.warning("QQ push-file failed: %s", detail)
        raise HTTPException(502, detail) from None
    if receipts:
        summary = f"[文件] {file_name}"
        if body.caption.strip():
            summary = f"{summary}\n{body.caption.strip()}"
        await runtime.record_push(summary, receipts)
    return {
        "ok": True,
        "file_name": file_name,
        "file_type": file_type,
        "size": len(binary),
        "msg_id": sent["msg_id"],
        "ref_idx": sent["ref_idx"],
    }


if __name__ == "__main__":
    uvicorn.run(app, host=os.getenv("AGORA_QQ_BRIDGE_HOST", "127.0.0.1"),
                port=int(os.getenv("AGORA_QQ_BRIDGE_PORT", "8843")), access_log=False)
