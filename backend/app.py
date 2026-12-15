import asyncio
import hashlib
import json
import mimetypes
import os
import re
import secrets
import time
import unicodedata
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect
from starlette.concurrency import run_in_threadpool

from . import config
from .agent_api import authenticate_agent, channel_for_agent, router as agent_router
from .agent_names import agent_display_name
from .agent_tokens import AgentTokens
from .auth import COOKIE_NAME, PUBLIC_API, Auth, router as auth_router, session_token_from_request, token_hash
from .avatars import (
    AVATAR_TYPES, CORE_NAMES, MAX_AVATAR_SIZE, avatar_file, bind_core_portraits,
    store_avatar, validate_avatar_url, validate_new_name,
)
from .context_manager import build_topic_context
from .decision_authority import require_decision_authority, validate_supervisor
from .db import (
    CHANNEL_FIELDS,
    DECISION_FIELDS,
    DECISION_JOINS,
    DIRECT_CHANNEL_KINDS,
    TOPIC_FIELDS,
    Database,
    agent_json,
    channel_json,
    create_dm,
    decision_json,
    ensure_stream_topic,
    insert_decision,
    insert_message,
    insert_topic,
    topic_json,
)
from .forum import (
    Attachment, ReactionBody, get_agent, get_channel, get_decision, get_topic, inline_mentions,
    mark_messages_read, message_page_payload, publish_post, publish_reaction, require, require_boss_topic_writable,
    require_boss_writable, require_message, resolve_mention_targets, select_channel, select_topic, toggle_reaction,
    update_fields, validate_reply,
)
from .hermes_manager import HermesManager
from .incidents import router as incident_router
from .legacy_import import router as legacy_router
from .memory_store import MEMORY_ROOT, MemoryStore, router as memory_router
from .project_schema import prefill_member
from .project_exports import restore_exports
from .projects import router as projects_router
from .peer_escalation import dispatch_pending_reviews, private_review_channel
from .notifier import Notifier, router as notification_router
from .proxy import ContainerAddresses, router as proxy_router
from .presence import AGENT_SELECT, remote_online
from .quota_monitor import QuotaMonitor
from .remote_workers import RemoteWorkerHub
from .rhythm_engine import RhythmEngine, initialize_rhythms, router as rhythm_router
from .runtime_manager import HostStats, RuntimeManager
from .shared_files import SHARED_ROOT, router as shared_files_router
from .watchdog import HealthWatchdog, router as watchdog_router
from .ws_hub import WebSocketHub

BOSS_COLOR = "#f59e0b"
SYSTEM_COLOR = "#64748b"
SLUG_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$"
STORED_NAME = re.compile(r"[a-f0-9]{32}(?:\.[a-z0-9]{1,12})?")
CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\U00020000-\U000323af]")
INLINE_IMAGE_TYPES = {
    "image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp",
    "image/x-icon", "image/vnd.microsoft.icon",
}


class Body(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)


class ChannelBody(Body):
    slug: str = Field(pattern=SLUG_PATTERN)
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    kind: Literal["group", "public", "quiet_sync"] = "public"


class MessageContent(BaseModel):
    content: str = ""
    attachments: list[Attachment] = Field(default_factory=list)
    mentions: list[str] = Field(default_factory=list)
    steer: bool = False


class MessageBody(MessageContent):
    reply_to_message_id: int | None = None


class TopicBody(MessageContent):
    title: str = Field(min_length=1, max_length=300)


class TopicPatch(Body):
    title: str | None = Field(None, min_length=1, max_length=300)
    status: Literal["open", "resolved", "archived"] | None = None


class AgentBody(Body):
    id: str | None = Field(None, pattern=SLUG_PATTERN)
    name: str = Field(min_length=1, max_length=120)
    role_title: str = Field(min_length=1, max_length=160)
    avatar_color: str = Field("#6366f1", pattern=r"^#[0-9a-fA-F]{6}$")
    avatar_url: str = Field("", max_length=128)
    avatar_description: str = Field("", max_length=500)
    provider: Literal["agy", "codex", "local"]
    model: str = ""
    runtime_mode: Literal["host", "docker"] = "host"
    container_name: str = ""
    cwd: str = ""
    persona: str
    can_submit_decision: bool = False
    reports_to: str = ""


class AgentPatch(Body):
    name: str | None = Field(None, min_length=1, max_length=120)
    avatar_url: str | None = Field(None, max_length=128)
    avatar_description: str | None = Field(None, max_length=500)
    role_title: str | None = Field(None, min_length=1, max_length=160)
    persona: str | None = None
    model: str | None = None
    enabled: bool | None = None
    can_submit_decision: bool | None = None
    reports_to: str | None = None


class PauseBody(Body):
    paused: bool


class ModeBody(Body):
    mode: Literal["sandbox", "live"]


class HermesCallbackBody(Body):
    callback_url: str = Field(min_length=1, max_length=8192)


class MasterProviderBody(Body):
    provider: Literal["agy", "hermes"]
    model: str | None = None


class SteerBody(BaseModel):
    topic_id: int
    content: str = Field(min_length=1)


class DeferBody(Body):
    target_agent_id: str
    note: str = ""


class DecisionBody(Body):
    topic_id: int
    agent_id: str | None = None
    title: str = Field(min_length=1, max_length=300)
    summary_md: str = ""
    artifacts: list = Field(default_factory=list)
    preview_url: str = ""


class ResolveBody(Body):
    action: Literal["approve", "reject", "defer"]
    note: str = ""
    defer_to_agent_id: str | None = None


async def get_db(request: Request):
    return request.app.state.db


async def get_runtime(request: Request):
    return request.app.state.runtime


def defer_target(db, agent_id):
    agent = get_agent(db, agent_id)
    if not agent["enabled"]:
        raise HTTPException(409, "Agent is disabled")
    if remote_online(agent) is False:
        raise HTTPException(409, f"{agent_display_name(agent['name'], agent_id)} 当前离线，未转交。")
    return agent


def post_boss_message(connection, topic_id, user, content, attachments=(), *, reply_to_message_id=None):
    return insert_message(connection, topic_id, "boss", str(user["id"]), user["username"],
                          BOSS_COLOR, content, attachments, reply_to_message_id=reply_to_message_id)


def publish_read(request, changed, channel_id, topic_id=None):
    if changed:
        request.app.state.hub.publish("channel.read", {"channel_id": channel_id, "topic_id": topic_id})


def dispatch_boss_tasks(runtime, targets, topic_id, message_id, task, *, steer=False):
    results = [runtime.dispatch(uid, topic_id, task, steer=steer, chain_id=message_id) for uid in targets]
    # An accepted Master assignment opens a chain even while queued. A comment
    # or steering an existing turn does not. No employee handoff was spent.
    if "started" in results or "queued" in results:
        with runtime.db.connect(write=True) as connection:
            connection.execute("""
                INSERT OR IGNORE INTO agent_dispatch_hops (chain_id, hops) VALUES (?, 0)
            """, (message_id,))
    return results


def route_message(db, runtime, channel_id, topic_id, message_id, body, *, use_default):
    channel = db.one("SELECT dm_agent_id, default_agent_id FROM channels WHERE id = ?", (channel_id,))
    if body.mentions:
        agents = db.all("SELECT id, name FROM agents ORDER BY rowid")
        targets = resolve_mention_targets(body.mentions, agents)
    elif channel["dm_agent_id"]:
        targets = [channel["dm_agent_id"]]
    else:
        agents = db.all("SELECT id, name FROM agents ORDER BY rowid") if "@" in body.content else []
        targets = inline_mentions(body.content, agents)
        if not targets and body.steer:
            active = db.all("SELECT id FROM agents WHERE active_topic_id = ? AND status = 'working'", (topic_id,))
            if len(active) == 1:
                targets = [active[0]["id"]]
        if not targets and use_default and channel["default_agent_id"]:
            targets = [channel["default_agent_id"]]
    task = body.content if body.content.strip() else "请查看附件：" + ", ".join(item.name for item in body.attachments)
    dispatch_boss_tasks(runtime, targets, topic_id, message_id, task, steer=body.steer)


def search_messages(db, query, channel_id):
    query = unicodedata.normalize("NFC", query).strip()
    if not query:
        return []
    # Quote generated expressions so user input is always literal FTS data.
    terms = re.findall(r"[^\W_]+", query, flags=re.UNICODE)
    if not terms:
        return []
    if CJK.search(query):
        if len(query) < 3:
            body_hits = """
                SELECT id, substr(content_md, max(1, instr(content_md, :query) - 40), 120)
                FROM messages WHERE instr(content_md, :query) > 0
            """
            title_hits = "SELECT id FROM topics WHERE instr(title, :query) > 0"
            match = query
        else:
            body_hits = "SELECT rowid, snippet(messages_trigram, 0, '', '', '…', 32) FROM messages_trigram WHERE messages_trigram MATCH :query"
            title_hits = "SELECT rowid FROM topics_trigram WHERE topics_trigram MATCH :query"
            match = '"' + query.replace('"', '""') + '"'
    else:
        body_hits = "SELECT rowid, snippet(messages_fts, 0, '', '', '…', 20) FROM messages_fts WHERE messages_fts MATCH :query"
        title_hits = "SELECT rowid FROM topics_fts WHERE topics_fts MATCH :query"
        match = " AND ".join(f'"{term}"*' for term in terms)
    rows = db.all(f"""
        WITH body_hits(message_id, snippet) AS ({body_hits}),
             title_hits(topic_id) AS ({title_hits}),
             matches(message_id, snippet) AS (
                SELECT message_id, snippet FROM body_hits
                UNION ALL
                SELECT (SELECT id FROM messages WHERE topic_id = t.id ORDER BY id DESC LIMIT 1), t.title
                FROM title_hits JOIN topics t ON t.id = title_hits.topic_id
                WHERE NOT EXISTS (SELECT 1 FROM messages m JOIN body_hits b ON b.message_id = m.id
                                  WHERE m.topic_id = t.id)
             )
        SELECT m.id AS message_id, t.id AS topic_id, c.id AS channel_id, c.name AS channel_name, t.title AS topic_title,
               m.sender_name, substr(matches.snippet, 1, 360) AS snippet, m.created_at
        FROM matches JOIN messages m ON m.id = matches.message_id
                     JOIN topics t ON t.id = m.topic_id JOIN channels c ON c.id = t.channel_id
        WHERE (:channel_id IS NULL OR c.id = :channel_id)
        ORDER BY m.created_at DESC, m.id DESC LIMIT 100
    """, {"query": match, "channel_id": channel_id})
    return [dict(row) for row in rows]


class MultipartLimitExceeded(MultiPartException):
    pass


async def upload_stream(request, limit):
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit + 64 * 1024:
            raise MultipartLimitExceeded(f"File exceeds {limit // (1024 * 1024)} MiB")
        yield chunk


@asynccontextmanager
async def multipart_file(request, limit):
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "multipart/form-data":
        raise HTTPException(422, "Expected a multipart file")
    try:
        form = await MultiPartParser(request.headers, upload_stream(request, limit), max_files=1, max_fields=0).parse()
    except MultipartLimitExceeded as exc:
        raise HTTPException(413, str(exc)) from exc
    except (MultiPartException, ClientDisconnect) as exc:
        raise HTTPException(400, "Invalid multipart upload") from exc
    try:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise HTTPException(422, "The file field is required")
        yield file
    finally:
        await form.close()


def store_upload(db, upload_dir, file):
    name = unicodedata.normalize("NFC", file.filename or "")
    if (not name.strip() or name in {".", ".."} or len(name.encode()) > 255
            or any(ch in name for ch in "/\\:") or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)):
        raise HTTPException(400, "Unsafe filename")
    if file.size is None or file.size > config.MAX_UPLOAD_SIZE:
        raise HTTPException(413, "File exceeds 20 MB")

    file_id = secrets.token_hex(16)
    extension = Path(name).suffix.lower()
    stored_name = file_id + (extension if re.fullmatch(r"\.[a-z0-9]{1,12}", extension) else "")
    mime = (file.content_type or "").split(";", 1)[0].strip().lower()
    if not re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", mime):
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    target = upload_dir / stored_name
    written = 0
    output = target.open("xb")
    try:
        with output:
            while chunk := file.file.read(1024 * 1024):
                written += len(chunk)
                if written > config.MAX_UPLOAD_SIZE:
                    raise HTTPException(413, "File exceeds 20 MB")
                output.write(chunk)
        with db.connect(write=True) as connection:
            connection.execute("INSERT INTO uploads VALUES (?, ?, ?, ?, ?)",
                               (file_id, stored_name, name, mime, written))
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return {"id": file_id, "name": name, "url": f"/api/uploads/{stored_name}", "mime": mime, "size": written}


def create_app(*, db_path=None, upload_dir=None, frontend_dist=None, shared_root=None):
    def current_frontend_build(dist_root: Path) -> str:
        idx = dist_root / "index.html"
        if not idx.is_file():
            return "dev"
        try:
            return hashlib.sha256(idx.read_bytes()).hexdigest()[:10]
        except OSError:
            return "dev"

    async def watch_frontend_updates(app_instance, dist_root: Path):
        last = current_frontend_build(dist_root)
        app_instance.state.frontend_build = last
        while True:
            await asyncio.sleep(3.0)
            now_build = current_frontend_build(dist_root)
            if now_build != last:
                last = now_build
                app_instance.state.frontend_build = now_build
                app_instance.state.hub.publish("app.updated", {"frontend_build": now_build, "ts": time.time()})

    @asynccontextmanager
    async def lifespan(app):
        db = Database(Path(db_path or os.getenv("AGORA_DB_PATH") or config.DB_PATH))
        db.initialize()
        uploads = Path(upload_dir or os.getenv("AGORA_UPLOAD_DIR") or config.UPLOAD_DIR)
        uploads.mkdir(parents=True, exist_ok=True)
        app.state.uploads = uploads.resolve()
        app.state.avatars = db.path.parent / "avatars"
        bind_core_portraits(db, app.state.uploads, app.state.avatars)
        app.state.db = db
        app.state.auth = Auth(db)
        app.state.hub = WebSocketHub(app.state.auth, db)
        app.state.tokens = AgentTokens(db, os.getenv("AGORA_TOKEN_DIR", config.DATA_DIR / "agent_tokens"))
        app.state.tokens.seed_missing()
        app.state.memory = MemoryStore(os.getenv("AGORA_MEMORY_ROOT", MEMORY_ROOT))
        restore_exports(db, app.state.memory.root)
        app.state.shared_root = Path(shared_root or os.getenv("AGORA_SHARED_ROOT") or SHARED_ROOT).resolve()
        app.state.host_stats = HostStats()
        app.state.container_addresses = ContainerAddresses()
        initialize_rhythms(db)
        dist_root = Path(frontend_dist or config.FRONTEND_DIST).resolve()
        app.state.frontend_build = current_frontend_build(dist_root)
        watcher_task = asyncio.create_task(watch_frontend_updates(app, dist_root))
        async with httpx.AsyncClient(trust_env=False) as client:
            app.state.proxy_http = client
            app.state.notifier = Notifier(db, client, hub=app.state.hub)
            app.state.remote_workers = RemoteWorkerHub(db, app.state.hub)
            app.state.runtime = RuntimeManager(
                db, app.state.hub, memory=app.state.memory, notifier=app.state.notifier,
                remote_workers=app.state.remote_workers,
            )
            app.state.rhythms = RhythmEngine(app.state)
            app.state.watchdog = HealthWatchdog(app.state)
            app.state.hermes = HermesManager(db)
            app.state.quotas = QuotaMonitor(db, app.state.hub, hermes=app.state.hermes, notifier=app.state.notifier)
            if os.getenv("AGORA_QUOTA_BG", "1") != "0":
                app.state.quotas.start()
            try:
                yield
            finally:
                watcher_task.cancel()
                await app.state.quotas.close()
                await app.state.hermes.close()
                await app.state.watchdog.close()
                await app.state.rhythms.close()
                await app.state.runtime.close()
                await app.state.remote_workers.close()
                await app.state.notifier.close()

    app = FastAPI(title=config.APP_NAME, lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=500)
    for router in (auth_router, agent_router, memory_router, projects_router, rhythm_router, shared_files_router,
                   notification_router, legacy_router, proxy_router, watchdog_router, incident_router):
        app.include_router(router)

    def read_dual_link_endpoints():
        ep_file = config.DATA_DIR / "ipv6_endpoint.json"
        ca_file = config.DATA_DIR / "agora-root-ca.crt"
        ipv6 = ""
        ipv6_url = os.getenv("AGORA_IPV6_URL", "").strip().rstrip("/")
        ntfy_ipv6_url = os.getenv("AGORA_NTFY_IPV6_URL", "").strip().rstrip("/")
        updated_at = None
        if ep_file.is_file():
            try:
                data = json.loads(ep_file.read_text(encoding="utf-8"))
                ipv6 = str(data.get("ipv6") or "")
                if not ipv6_url:
                    ipv6_url = str(data.get("agora_url") or "").rstrip("/")
                if not ntfy_ipv6_url:
                    ntfy_ipv6_url = str(data.get("ntfy_url") or "").rstrip("/")
                updated_at = data.get("updated_at")
            except Exception:
                pass
        tailscale_url = os.getenv("AGORA_PUBLIC_URL", "https://agora.example.com:8443").strip().rstrip("/")
        ntfy_tailscale_url = os.getenv("AGORA_NTFY_PUBLIC_URL", "https://agora.example.com:10000").strip().rstrip("/")
        return {
            "ipv6": ipv6,
            "ipv6_url": ipv6_url,
            "tailscale_url": tailscale_url,
            "ntfy_ipv6_url": ntfy_ipv6_url,
            "ntfy_tailscale_url": ntfy_tailscale_url,
            "has_ca_cert": ca_file.is_file(),
            "updated_at": updated_at,
        }

    def allowed_cors_origin(origin: str) -> bool:
        if not origin:
            return False
        norm = origin.rstrip("/")
        if norm.startswith(("http://localhost:", "http://127.0.0.1:", "http://[::1]:")):
            return True
        eps = read_dual_link_endpoints()
        return norm in {eps["tailscale_url"], eps["ipv6_url"]} - {""}

    def apply_cors(response: Response, origin: str) -> Response:
        if allowed_cors_origin(origin):
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
            response.headers["Vary"] = "Origin"
        return response

    @app.middleware("http")
    async def authenticate(request, call_next):
        origin = request.headers.get("origin", "")
        path = request.url.path
        if request.method == "OPTIONS" and path.startswith("/api"):
            return apply_cors(Response(status_code=204), origin)
        needs_auth = (path == "/api" or path.startswith("/api/")) and (request.method, path) not in PUBLIC_API
        internal_route = path.startswith("/api/internal/")
        agent_route = path == "/api/agent" or path.startswith("/api/agent/")
        user = None
        if path.startswith("/api") and not agent_route and not internal_route:
            user = request.app.state.auth.user(session_token_from_request(request))
        request.state.user = user
        request.state.agent = None
        if agent_route or (path == "/api/decisions" and request.method == "POST"):
            request.state.agent = authenticate_agent(request.app.state.db, request.headers.get("authorization", ""))
            if request.state.agent is not None:
                request.state.user = None
        if needs_auth and not internal_route and request.state.user is None and request.state.agent is None:
            return apply_cors(JSONResponse({"detail": "Unauthorized"}, status_code=401), origin)
        resp = await call_next(request)
        return apply_cors(resp, origin)

    @app.get("/api/health")
    async def health():
        return {"ok": True, "app": config.APP_NAME}

    @app.get("/api/system/endpoints")
    async def system_endpoints():
        return read_dual_link_endpoints()

    @app.get("/api/system/ipv6-ca.crt")
    async def download_ipv6_ca():
        ca_file = config.DATA_DIR / "agora-root-ca.crt"
        if not ca_file.is_file():
            raise HTTPException(404, "IPv6 Root CA certificate not found")
        return FileResponse(
            ca_file,
            media_type="application/x-x509-ca-cert",
            filename="agora-root-ca.crt",
        )

    @app.get("/api/releases/latest")
    async def latest_releases(request: Request):
        rel_dir = config.DATA_DIR / "releases"
        apk = rel_dir / "Agora-latest.apk"
        meta_file = rel_dir / "release.json"
        android_info = {"available": False, "version": "", "filename": "Agora-latest.apk",
                        "size": 0, "sha256": "", "updated_at": None, "download_url": "/api/releases/android"}
        if apk.is_file():
            st = apk.stat()
            android_info.update({"available": True, "size": st.st_size, "updated_at": st.st_mtime})
            if meta_file.is_file():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    android_info.update({k: v for k, v in meta.items() if k in {"version", "filename", "sha256", "notes"}})
                except Exception:
                    pass
        return {
            "frontend_build": getattr(request.app.state, "frontend_build", "dev"),
            "android": android_info,
            "mac": {"pwa_installable": True, "tauri_dir": "/home/xp/ai-corp/hq/desktop-mac"},
        }

    @app.get("/api/releases/android")
    async def download_android_apk():
        rel_dir = config.DATA_DIR / "releases"
        apk = rel_dir / "Agora-latest.apk"
        if not apk.is_file():
            raise HTTPException(404, "Android APK release not built yet")
        filename = "Agora-latest.apk"
        meta_file = rel_dir / "release.json"
        if meta_file.is_file():
            try:
                filename = json.loads(meta_file.read_text(encoding="utf-8")).get("filename") or filename
            except Exception:
                pass
        return FileResponse(
            apk,
            media_type="application/vnd.android.package-archive",
            filename=filename,
        )

    @app.get("/api/system/state")
    async def system_state(request: Request, runtime=Depends(get_runtime)):
        host_stats = await request.app.state.host_stats.read()
        return {
            "app_name": config.APP_NAME,
            "frontend_build": getattr(request.app.state, "frontend_build", "dev"),
            **runtime.state(),
            "host_stats": host_stats,
        }

    @app.get("/api/system/quotas")
    async def system_quotas(request: Request):
        return await request.app.state.quotas.get()

    @app.post("/api/system/quotas/refresh")
    async def refresh_system_quotas(request: Request):
        return await request.app.state.quotas.refresh()

    @app.get("/api/system/hermes/status")
    async def hermes_status(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await run_in_threadpool(request.app.state.hermes.status)

    @app.post("/api/system/hermes/auth/start")
    async def start_hermes_google_auth(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await request.app.state.hermes.start_google_oauth()

    @app.post("/api/system/hermes/auth/complete")
    async def complete_hermes_google_auth(body: HermesCallbackBody, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await request.app.state.hermes.complete_google_oauth(body.callback_url)

    @app.post("/api/system/hermes/switch-master")
    async def switch_master_provider(body: MasterProviderBody, request: Request, runtime=Depends(get_runtime)):
        agent_id = "master"
        if agent_id in runtime.active or agent_id in runtime.retiring or agent_id in runtime.suspended_agents:
            raise HTTPException(409, "Master 正在运行或切换，请稍后再试")
        runtime.suspended_agents.add(agent_id)
        try:
            return await run_in_threadpool(request.app.state.hermes.switch_master_provider, body.provider, body.model)
        finally:
            runtime.suspended_agents.remove(agent_id)
            runtime.start_next(agent_id)

    @app.post("/api/system/pause")
    async def system_pause(body: PauseBody, runtime=Depends(get_runtime)):
        runtime.set_paused(body.paused)
        return {"global_paused": runtime.paused}

    @app.post("/api/system/runtime-mode")
    async def runtime_mode(body: ModeBody, runtime=Depends(get_runtime)):
        try:
            runtime.set_mode(body.mode)
        except (OSError, ImportError, AttributeError, ValueError) as exc:
            raise HTTPException(503, "Live runtime is unavailable") from exc
        return {"runtime_mode": runtime.mode}

    @app.get("/api/agents")
    async def list_agents(db=Depends(get_db)):
        return [agent_json(row) for row in db.all(f"{AGENT_SELECT} ORDER BY a.rowid")]

    @app.post("/api/agents", status_code=201)
    async def hire_agent(body: AgentBody, request: Request, response: Response, db=Depends(get_db)):
        validate_avatar_url(request.app.state.avatars, body.avatar_url)
        with request.app.state.tokens.transaction() as (connection, issue):
            agent_id = body.id or next((key for key, value in CORE_NAMES.items() if value == body.name), None)
            if agent_id is None:
                base = re.sub(r"[^a-z0-9_-]+", "-", body.name.lower()).strip("-_")[:56] or "agent"
                agent_id = base
                suffix = 2
                while connection.execute("SELECT 1 FROM agents WHERE id = ?", (agent_id,)).fetchone():
                    agent_id = f"{base}-{suffix}"
                    suffix += 1
            if connection.execute("SELECT 1 FROM agents WHERE id = ?", (agent_id,)).fetchone():
                raise HTTPException(409, "Agent ID already exists")
            validate_new_name(connection, agent_id, body.name)
            validate_supervisor(connection, agent_id, body.reports_to)
            token = issue(agent_id)
            values = body.model_dump(exclude={"id"})
            columns = ", ".join(values)
            placeholders = ", ".join("?" for _ in values)
            connection.execute(f"""
                INSERT INTO agents (id, {columns}, api_token_hash) VALUES (?, {placeholders}, ?)
            """, (agent_id, *values.values(), token_hash(token)))
            prefill_member(connection, agent_id, body.name)
            channel_id = create_dm(connection, agent_id, body.name)
        agent = agent_json(get_agent(db, agent_id))
        request.app.state.hub.publish("agent.updated", agent)
        request.app.state.hub.publish("channel.created", get_channel(db, channel_id))
        response.headers["Cache-Control"] = "no-store"
        return {**agent, "api_token": token}

    @app.patch("/api/agents/{agent_id}")
    async def update_agent(agent_id: str, body: AgentPatch, request: Request, db=Depends(get_db), runtime=Depends(get_runtime)):
        agent = get_agent(db, agent_id)
        if body.name is not None and body.name != agent["name"]:
            raise HTTPException(422, "员工名称在入职后固定")
        validate_avatar_url(request.app.state.avatars, body.avatar_url)
        with db.connect(write=True) as connection:
            validate_supervisor(connection, agent_id, body.reports_to)
            update_fields(connection, "agents", agent_id, body.model_dump(exclude={"name"}, exclude_none=True))
        if body.enabled is False:
            runtime.interrupt(agent_id)
        if body.enabled is not None and agent_id == "master":
            dispatch_pending_reviews(runtime)
        updated = agent_json(get_agent(db, agent_id))
        request.app.state.hub.publish("agent.updated", updated)
        return updated

    @app.post("/api/agents/{agent_id}/interrupt")
    async def interrupt_agent(agent_id: str, db=Depends(get_db), runtime=Depends(get_runtime)):
        get_agent(db, agent_id)
        return {"ok": True, "interrupted": runtime.interrupt(agent_id)}

    @app.post("/api/agents/{agent_id}/steer")
    async def steer_agent(agent_id: str, body: SteerBody, request: Request,
                          db=Depends(get_db), runtime=Depends(get_runtime)):
        require_boss_topic_writable(db, body.topic_id)
        agent = get_agent(db, agent_id)
        if not agent["enabled"] or runtime.paused:
            raise HTTPException(409, "Agent is disabled or Agora is paused")
        if not body.content.strip():
            raise HTTPException(422, "Steering content is required")
        with db.connect(write=True) as connection:
            message_id = post_boss_message(connection, body.topic_id, request.state.user, body.content)
        publish_post(request.app.state, body.topic_id, message_id)
        result, = dispatch_boss_tasks(runtime, [agent_id], body.topic_id, message_id, body.content, steer=True)
        return {"ok": True, "steered": result == "steered"}

    @app.get("/api/channels")
    async def list_channels(db=Depends(get_db)):
        return [channel_json(row) for row in db.all(f"SELECT {CHANNEL_FIELDS} FROM channels c ORDER BY c.id")]

    @app.post("/api/channels", status_code=201)
    async def create_channel(body: ChannelBody, request: Request, db=Depends(get_db)):
        with db.connect(write=True) as connection:
            cursor = connection.execute("""
                INSERT INTO channels (slug, name, description, kind) VALUES (?, ?, ?, ?)
                ON CONFLICT(slug) DO NOTHING
            """, (body.slug, body.name, body.description, body.kind))
            if not cursor.rowcount:
                raise HTTPException(409, "Channel slug already exists")
            channel_id = cursor.lastrowid
        channel = get_channel(db, channel_id)
        request.app.state.hub.publish("channel.created", channel)
        return channel

    @app.get("/api/channels/{channel_id}/topics")
    async def list_topics(channel_id: int, db=Depends(get_db)):
        get_channel(db, channel_id)
        return [topic_json(row) for row in db.all(f"""
            SELECT {TOPIC_FIELDS} FROM topics t WHERE t.channel_id = ? ORDER BY t.last_activity_at DESC, t.id DESC
        """, (channel_id,))]

    @app.post("/api/channels/{channel_id}/read")
    async def read_channel(channel_id: int, request: Request, db=Depends(get_db)):
        with db.connect(write=True) as connection:
            changed = mark_messages_read(connection, channel_id, whole_channel=True)
            channel = select_channel(connection, channel_id)
        publish_read(request, changed, channel_id)
        return channel

    @app.get("/api/channels/{channel_id}/stream")
    async def channel_stream(channel_id: int, request: Request, limit: int = 30, before_id: int | None = None,
                             mark_read: bool = True, db=Depends(get_db)):
        with db.connect(write=True) as connection:
            channel = require(connection.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone(),
                              "Channel")
            if channel["kind"] not in DIRECT_CHANNEL_KINDS:
                raise HTTPException(400, "Channel does not have a direct stream")
            topic_id, created = ensure_stream_topic(connection, channel)
            changed = mark_read and mark_messages_read(connection, topic_id)
            page = message_page_payload(connection, topic_id, limit=limit, before_id=before_id)
            history = connection.execute(f"""
                SELECT {TOPIC_FIELDS} FROM topics t WHERE t.channel_id = ? AND t.id != ?
                ORDER BY t.last_activity_at DESC, t.id DESC
            """, (channel_id, topic_id)).fetchall()
            topic = select_topic(connection, topic_id)
            channel = select_channel(connection, channel_id)
        if created:
            request.app.state.hub.publish("topic.created", topic)
        publish_read(request, changed, channel_id, topic_id)
        return {"channel": channel, "topic": topic,
                "history_topics": [topic_json(row) for row in history], **page}

    @app.post("/api/channels/{channel_id}/topics", status_code=201)
    async def create_topic(channel_id: int, body: TopicBody, request: Request,
                           db=Depends(get_db), runtime=Depends(get_runtime)):
        require_boss_writable(get_channel(db, channel_id))
        require_message(body)
        title = body.title.strip()
        if not title:
            raise HTTPException(422, "Topic title is required")
        user = request.state.user
        now = time.time()
        with db.connect(write=True) as connection:
            topic_id = insert_topic(connection, channel_id, title, "boss", str(user["id"]), now)
            message_id = post_boss_message(connection, topic_id, user, body.content,
                                           [item.model_dump() for item in body.attachments])
        topic, message = publish_post(request.app.state, topic_id, message_id, created=True)
        route_message(db, runtime, channel_id, topic_id, message_id, body, use_default=False)
        return {"topic": topic, "message": message}

    @app.get("/api/topics/{topic_id}")
    async def topic_detail(topic_id: int, request: Request, limit: int = 30, before_id: int | None = None,
                           mark_read: bool = True, db=Depends(get_db)):
        with db.connect(write=mark_read) as connection:
            if not mark_read:
                connection.execute("BEGIN")
            changed = mark_read and mark_messages_read(connection, topic_id)
            topic = select_topic(connection, topic_id)
            channel = select_channel(connection, topic["channel_id"])
            page = message_page_payload(connection, topic_id, limit=limit, before_id=before_id)
        publish_read(request, changed, channel["id"], topic_id)
        return {"topic": topic, "channel": channel, **page}

    @app.get("/api/topics/{topic_id}/messages")
    async def topic_messages(topic_id: int, limit: int = 30, before_id: int | None = None, db=Depends(get_db)):
        with db.connect() as connection:
            connection.execute("BEGIN")
            require(connection.execute("SELECT id FROM topics WHERE id = ?", (topic_id,)).fetchone(), "Topic")
            return {"topic_id": topic_id, **message_page_payload(connection, topic_id, limit=limit, before_id=before_id)}

    @app.post("/api/topics/{topic_id}/compact")
    async def compact_topic(topic_id: int, db=Depends(get_db)):
        require(db.one("SELECT id FROM topics WHERE id = ?", (topic_id,)), "Topic")
        context = await run_in_threadpool(build_topic_context, db, topic_id)
        return {"topic": get_topic(db, topic_id), "summary": context["summary"],
                "compressed_count": context["compressed_count"]}

    @app.post("/api/topics/{topic_id}/read")
    async def read_topic(topic_id: int, request: Request, include_channel: bool = False,
                         through_message_id: int | None = Query(None, gt=0, le=(1 << 63) - 1), db=Depends(get_db)):
        with db.connect(write=True) as connection:
            row = connection.execute("SELECT channel_id FROM topics WHERE id = ?", (topic_id,)).fetchone()
            channel_id = require(row, "Topic")["channel_id"]
            read_at = None
            if through_message_id is not None:
                completed = connection.execute("""
                    SELECT coalesce(completed_at, created_at) FROM messages
                    WHERE id = ? AND topic_id = ? AND status != 'streaming'
                """, (through_message_id, topic_id)).fetchone()
                read_at = require(completed, "Completed message")[0]
            changed = mark_messages_read(connection, topic_id, read_at=read_at)
            result = {"ok": True, "topic_id": topic_id}
            if include_channel:
                result["channel"] = select_channel(connection, channel_id)
        publish_read(request, changed, channel_id, topic_id)
        return result

    @app.patch("/api/topics/{topic_id}")
    async def update_topic(topic_id: int, body: TopicPatch, request: Request, db=Depends(get_db)):
        require_boss_topic_writable(db, topic_id)
        with db.connect(write=True) as connection:
            archive_changed = body.status is not None and connection.execute(
                "SELECT (status = 'archived') != ? FROM topics WHERE id = ?", (body.status == "archived", topic_id)
            ).fetchone()[0]
            update_fields(connection, "topics", topic_id, body.model_dump(exclude_none=True))
        topic = get_topic(db, topic_id)
        request.app.state.hub.publish("topic.updated", topic)
        if archive_changed:
            request.app.state.hub.topic_archive_changed(topic_id)
        return topic

    @app.post("/api/topics/{topic_id}/messages", status_code=201)
    async def create_message(topic_id: int, body: MessageBody, request: Request,
                             db=Depends(get_db), runtime=Depends(get_runtime)):
        channel_id = require_boss_topic_writable(db, topic_id)
        require_message(body)
        with db.connect(write=True) as connection:
            validate_reply(connection, topic_id, body.reply_to_message_id)
            message_id = post_boss_message(connection, topic_id, request.state.user, body.content,
                                           [item.model_dump() for item in body.attachments],
                                           reply_to_message_id=body.reply_to_message_id)
        _, message = publish_post(request.app.state, topic_id, message_id)
        route_message(db, runtime, channel_id, topic_id, message_id, body, use_default=True)
        return message

    @app.post("/api/topics/{topic_id}/defer")
    async def defer_topic(topic_id: int, body: DeferBody, request: Request,
                          db=Depends(get_db), runtime=Depends(get_runtime)):
        require_boss_topic_writable(db, topic_id)
        agent = defer_target(db, body.target_agent_id)
        content = f"甩给 @{agent_display_name(agent['name'], agent['id'])} 处理"
        if body.note:
            content += f"\n\n{body.note}"
        with db.connect(write=True) as connection:
            message_id = post_boss_message(connection, topic_id, request.state.user, content)
        _, message = publish_post(request.app.state, topic_id, message_id)
        dispatch_boss_tasks(runtime, [agent["id"]], topic_id, message_id, content)
        return message

    @app.post("/api/messages/{message_id}/reactions")
    async def react_to_message(message_id: int, body: ReactionBody, request: Request, db=Depends(get_db)):
        user = request.state.user
        with db.connect(write=True) as connection:
            channel = connection.execute("""
                SELECT c.kind FROM messages m JOIN topics t ON t.id = m.topic_id
                JOIN channels c ON c.id = t.channel_id WHERE m.id = ?
            """, (message_id,)).fetchone()
            require_boss_writable(require(channel, "Message"))
            toggle_reaction(connection, message_id, "boss", str(user["id"]), user["username"], body.emoji)
        return publish_reaction(request.app.state, message_id)

    @app.get("/api/decisions")
    async def list_decisions(status: Literal["pending", "all"] = "pending", db=Depends(get_db)):
        return [decision_json(row) for row in db.all(f"""
            SELECT {DECISION_FIELDS} FROM decisions d {DECISION_JOINS}
            WHERE (? = 'all' OR d.status = 'pending') ORDER BY d.created_at DESC, d.id DESC
        """, (status,))]

    @app.post("/api/decisions", status_code=201)
    async def create_decision(body: DecisionBody, request: Request, db=Depends(get_db)):
        agent_id = body.agent_id
        if request.state.agent is not None:
            agent_id = request.state.agent["id"]
            if body.agent_id is not None and body.agent_id != agent_id:
                raise HTTPException(403, "Agent token cannot submit for another agent")
        if not agent_id:
            raise HTTPException(422, "Agent ID is required")
        if request.state.agent is None:
            require_boss_topic_writable(db, body.topic_id)
            get_agent(db, agent_id)
        with db.connect(write=True) as connection:
            if request.state.agent is not None:
                require_decision_authority(connection, agent_id)
                require_boss_writable(channel_for_agent(connection, agent_id, topic_id=body.topic_id))
            decision_id = insert_decision(connection, body.topic_id, agent_id, body.title, body.summary_md,
                                          body.artifacts, body.preview_url)
        decision = get_decision(db, decision_id)
        request.app.state.hub.publish("decision.created", decision)
        request.app.state.notifier.schedule("decision", body.title, body.summary_md, body.topic_id)
        return decision

    @app.post("/api/decisions/{decision_id}/resolve")
    async def resolve_decision(decision_id: int, body: ResolveBody, request: Request,
                               db=Depends(get_db), runtime=Depends(get_runtime)):
        decision = get_decision(db, decision_id)
        require_boss_topic_writable(db, decision["topic_id"])
        target = None
        if body.action == "defer":
            if not body.defer_to_agent_id:
                raise HTTPException(422, "A defer target is required")
            target = defer_target(db, body.defer_to_agent_id)
        status, action = {"approve": ("approved", "已批准"), "reject": ("rejected", "已拒绝"),
                          "defer": ("deferred", "已转交")}[body.action]
        content = f"{action}拍板事项：{decision['title']}"
        if target is not None:
            content += f" → @{agent_display_name(target['name'], target['id'])}"
        if body.note:
            content += f"\n\n{body.note}"
        topic_id = decision["topic_id"]
        target_id = target["id"] if target else decision["agent_id"]
        assignment_topic_id = topic_id
        with db.connect(write=True) as connection:
            cursor = connection.execute("""
                UPDATE decisions SET status = ?, deferred_to_agent_id = ?, boss_note = ?, resolved_at = ?
                WHERE id = ? AND status = 'pending'
            """, (status, target["id"] if target else None, body.note, time.time(), decision_id))
            if not cursor.rowcount:
                raise HTTPException(409, "Decision already resolved")
            message_id = insert_message(connection, topic_id, "system", "system", config.APP_NAME,
                                        SYSTEM_COLOR, content)
            assignment_id = message_id
            if target and target_id != decision["agent_id"] and connection.execute(
                "SELECT 1 FROM agent_dispatch_escalations WHERE decision_id = ?", (decision_id,),
            ).fetchone():
                # The selected employee may not read the private arbitration topic.
                # Carry the decision brief to that employee's own Master DM.
                assignment_topic_id = insert_topic(connection, private_review_channel(connection, target_id),
                                                   decision["title"], "system", "system")
                content += f"\n\n{decision['summary_md']}"
                assignment_id = insert_message(connection, assignment_topic_id, "system", "system",
                                               config.APP_NAME, SYSTEM_COLOR, content)
        updated = get_decision(db, decision_id)
        request.app.state.hub.publish("decision.updated", updated)
        publish_post(request.app.state, topic_id, message_id)
        if assignment_topic_id != topic_id:
            publish_post(request.app.state, assignment_topic_id, assignment_id, created=True)
        runtime.dispatch(target_id, assignment_topic_id, content, chain_id=assignment_id)
        return updated

    @app.get("/api/search")
    async def search(q: str, channel_id: int | None = None, db=Depends(get_db)):
        if len(q) > 500:
            raise HTTPException(422, "Search query is too long")
        return {"results": await run_in_threadpool(search_messages, db, q, channel_id)}

    @app.post("/api/uploads", status_code=201, openapi_extra={"requestBody": {
        "required": True,
        "content": {"multipart/form-data": {"schema": {"type": "object", "required": ["file"],
                    "properties": {"file": {"type": "string", "format": "binary"}}}}},
    }})
    async def upload(request: Request, db=Depends(get_db)):
        async with multipart_file(request, config.MAX_UPLOAD_SIZE) as file:
            return await run_in_threadpool(store_upload, db, request.app.state.uploads, file)

    @app.post("/api/avatars", status_code=201)
    async def upload_avatar(request: Request):
        async with multipart_file(request, MAX_AVATAR_SIZE) as file:
            url = await run_in_threadpool(store_avatar, request.app.state.avatars, file.file)
            return {"avatar_url": url}

    @app.get("/api/avatars/{name:path}")
    async def download_avatar(name: str, request: Request):
        path = avatar_file(request.app.state.avatars, name)
        return FileResponse(path, media_type=AVATAR_TYPES[path.suffix[1:]], headers={
            "Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        })

    @app.get("/api/uploads/{stored_name:path}")
    async def download(stored_name: str, request: Request, db=Depends(get_db)):
        if not STORED_NAME.fullmatch(stored_name):
            raise HTTPException(404, "Upload not found")
        row = require(db.one("SELECT name, mime FROM uploads WHERE stored_name = ?", (stored_name,)), "Upload")
        path = request.app.state.uploads / stored_name
        if path.is_symlink() or not path.is_file():
            raise HTTPException(404, "Upload not found")
        inline = row["mime"] in INLINE_IMAGE_TYPES
        return FileResponse(
            path, media_type=row["mime"] if inline else "application/octet-stream",
            filename=row["name"], content_disposition_type="inline" if inline else "attachment",
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private"},
        )

    def verify_bridge(request: Request, bridge: Literal["wechat", "qq"]):
        if not request.client or request.client.host not in {"127.0.0.1", "::1", "testclient"}:
            raise HTTPException(403, "Loopback only")
        expected = config.bridge_secret(bridge)
        provided = request.headers.get("X-Agora-Bridge-Secret", "").strip()
        if not expected or not secrets.compare_digest(expected.encode(), provided.encode()):
            raise HTTPException(403, "Invalid bridge secret")
        return bridge

    class BridgeInboundBody(BaseModel):
        text: str = Field(min_length=1, max_length=20000)
        msg_id: str | None = Field(default=None, min_length=1, max_length=512)
        reply_to_message_id: int | None = Field(default=None, strict=True, gt=0, le=(1 << 63) - 1)

    def master_stream(connection):
        channel = connection.execute(
            "SELECT * FROM channels WHERE kind = 'dm' AND dm_agent_id = 'master' LIMIT 1"
        ).fetchone()
        if channel is None:
            raise HTTPException(404, "dm-master channel not found")
        topic_id, created = ensure_stream_topic(connection, channel)
        return channel["id"], topic_id, created

    class QQPushRecord(BaseModel):
        text: str = Field(min_length=1, max_length=20000)

    @app.post("/api/internal/qq/push-record")
    async def qq_push_record(body: QQPushRecord, request: Request, db=Depends(get_db)):
        # A delivered standalone alert needs a real same-topic quote target.
        # It is neither a user request nor a new notification.
        verify_bridge(request, "qq")
        with db.connect(write=True) as connection:
            _, topic_id, created = master_stream(connection)
            message_id = insert_message(connection, topic_id, "system", "system", "QQ 通知", "#64748b", body.text)
        publish_post(request.app.state, topic_id, message_id, created=created)
        return {"topic_id": topic_id, "message_id": message_id}

    @app.post("/api/internal/{bridge}/inbound")
    async def bridge_inbound(body: BridgeInboundBody, request: Request, source=Depends(verify_bridge),
                             db=Depends(get_db), runtime=Depends(get_runtime)):
        if not body.text.strip() or (source == "qq" and not body.msg_id):
            raise HTTPException(422, "Missing bridge message")
        boss = db.one("SELECT id, username FROM users ORDER BY id LIMIT 1")
        user_dict = dict(boss) if boss else {"id": 1, "username": "WinXP"}
        with db.connect(write=True) as connection:
            if source == "qq":
                previous = connection.execute("""
                    SELECT t.channel_id, m.topic_id, m.id AS message_id FROM qq_inbound q
                    JOIN messages m ON m.id = q.message_id JOIN topics t ON t.id = m.topic_id
                    WHERE q.msg_id = ?
                """, (body.msg_id,)).fetchone()
                if previous:
                    return {**dict(previous), "duplicate": True}
            channel_id, topic_id, created = master_stream(connection)
            reply_id = body.reply_to_message_id if source == "qq" else None
            validate_reply(connection, topic_id, reply_id)
            prefix = "[QQ]" if source == "qq" else "[微信]"
            content = f"{prefix} {body.text.strip()}"
            message_id = post_boss_message(connection, topic_id, user_dict, content, reply_to_message_id=reply_id)
            if source == "qq":
                connection.execute("INSERT INTO qq_inbound VALUES (?, ?)", (body.msg_id, message_id))
        publish_post(request.app.state, topic_id, message_id, created=created)
        result = runtime.dispatch("master", topic_id, content, chain_id=message_id, reply_to_message_id=message_id)
        return {"channel_id": channel_id, "topic_id": topic_id, "message_id": message_id, "dispatch": result}

    @app.get("/api/internal/{bridge}/reply")
    async def bridge_reply(topic_id: int, after_message_id: int, source=Depends(verify_bridge), db=Depends(get_db)):
        # A later turn can finish before a bridge polls. Match the exact originating message.
        row = db.one("""
            SELECT m.id, m.status, m.content_md FROM messages m
            JOIN messages src ON src.id = m.reply_to_message_id AND src.topic_id = m.topic_id
            JOIN topics t ON t.id = m.topic_id JOIN channels c ON c.id = t.channel_id
            WHERE m.topic_id = ? AND src.id = ? AND m.sender_type = 'agent' AND m.sender_id = 'master'
              AND c.kind = 'dm' AND c.dm_agent_id = 'master' AND src.sender_type = 'boss'
              AND src.content_md LIKE ?
            ORDER BY m.id LIMIT 1
        """, (topic_id, after_message_id, "[QQ] %" if source == "qq" else "[微信] %"))
        if row is None:
            return {"found": False}
        return {"found": True, "message_id": row["id"], "status": row["status"], "content_md": row["content_md"]}

    @app.websocket("/ws")
    async def websocket(socket: WebSocket):
        await socket.app.state.hub.serve(socket)

    @app.websocket("/ws/remote-worker")
    async def remote_worker_websocket(socket: WebSocket):
        await socket.app.state.remote_workers.serve(socket)

    @app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def frontend(path: str):
        if path in {"api", "ws"} or path.startswith(("api/", "ws/")):
            raise HTTPException(404, "Not Found")
        root = Path(frontend_dist or config.FRONTEND_DIST).resolve()
        try:
            candidate = (root / path).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(404, "Not Found") from exc
        if candidate.is_relative_to(root) and candidate.is_file():
            cache_control = "no-cache"
            if path.startswith("assets/"):
                cache_control = "public, max-age=31536000, immutable"
            elif path == "agora-icon.svg":
                cache_control = "public, max-age=86400"
            return FileResponse(candidate, headers={"Cache-Control": cache_control})
        index = root / "index.html"
        if index.resolve().is_relative_to(root) and index.is_file():
            return FileResponse(index, headers={"Cache-Control": "no-cache"})
        raise HTTPException(404, "Not Found")

    return app


app = create_app()
