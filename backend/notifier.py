import asyncio
import logging
import os
import time
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AliasChoices, BaseModel, Field, field_validator

from . import config
from .rhythm_engine import CLOCK_PATTERN, SHANGHAI

DEFAULT_INTERNAL_URL = "http://127.0.0.1:8841"
DEFAULT_PUBLIC_URL = "https://agora.example.com:8443/ntfy"
DEFAULT_SETTINGS = {
    "ntfy_internal_url": DEFAULT_INTERNAL_URL,
    "public_ntfy_url": DEFAULT_PUBLIC_URL,
    "ntfy_enabled": "true",
    "ntfy_topic": "agora-boss",
    "ntfy_token": "",
    "quiet_hours_start": "",
    "quiet_hours_end": "",
    "notify_on_decision": "true",
    "notify_on_urgent_dm": "true",
    "notify_on_error": "true",
}
EVENT_FLAGS = {"decision": "notify_on_decision", "urgent_dm": "notify_on_urgent_dm", "error": "notify_on_error"}
router = APIRouter(prefix="/api/notifications")
logger = logging.getLogger(__name__)


async def delivery_result(request):
    try:
        return await request
    except Exception as exc:
        return False, f"Delivery failed ({type(exc).__name__})"


async def send_bridges(notifier, title, body, *, urgent=True):
    """Stop at the first successful bridge. Some callers persist the ntfy step."""
    ok, detail = await delivery_result(notifier.send_qq(title, body, urgent=urgent))
    if ok:
        return ok, detail
    return await delivery_result(notifier.send_wechat(title, body, urgent=urgent))


def validate_url(value):
    raw = value.strip().rstrip("/")
    parsed = urlsplit(raw)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or any(char.isspace() for char in raw)):
        raise ValueError("Expected an HTTP(S) base URL")
    parsed.port  # Validate an optional port.
    return raw


class NotificationPatch(BaseModel):
    enabled: bool | None = None
    public_ntfy_url: str | None = None
    internal_url: str | None = Field(None, validation_alias=AliasChoices("internal_url", "ntfy_internal_url"))
    topic: str | None = Field(None, pattern=r"^[-A-Za-z0-9_]{1,64}$")
    token: str | None = Field(None, pattern=r"^[\x21-\x7e]*$")
    notify_on_decision: bool | None = None
    notify_on_urgent_dm: bool | None = None
    notify_on_error: bool | None = None
    quiet_hours_start: str | None = Field(None, pattern=f"^(?:{CLOCK_PATTERN[1:-1]})?$")
    quiet_hours_end: str | None = Field(None, pattern=f"^(?:{CLOCK_PATTERN[1:-1]})?$")

    @field_validator("public_ntfy_url", "internal_url")
    @classmethod
    def urls(cls, value):
        return validate_url(value) if value is not None else None


class Notifier:
    def __init__(self, db, http, hub=None):
        self.db = db
        self.http = http
        self.hub = hub
        self.tasks = set()
        self.health = None
        self.health_lock = asyncio.Lock()
        with db.connect(write=True) as connection:
            connection.executemany("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                                   DEFAULT_SETTINGS.items())

    def settings(self):
        stored = {row["key"]: row["value"] for row in self.db.all("SELECT key, value FROM settings")}
        private = stored["ntfy_internal_url"]
        if private == DEFAULT_INTERNAL_URL and os.getenv("AGORA_NTFY_INTERNAL_URL"):
            private = validate_url(os.environ["AGORA_NTFY_INTERNAL_URL"])
        public = stored["public_ntfy_url"]
        if public == DEFAULT_PUBLIC_URL and os.getenv("AGORA_NTFY_PUBLIC_URL"):
            public = validate_url(os.environ["AGORA_NTFY_PUBLIC_URL"])
        return {
            "enabled": stored["ntfy_enabled"] == "true",
            "internal_url": private,
            "public_ntfy_url": public,
            "topic": stored["ntfy_topic"],
            "token": stored["ntfy_token"] or os.getenv("AGORA_NTFY_TOKEN", "").strip(),
            **{key: stored[key] == "true" for key in EVENT_FLAGS.values()},
            "quiet_hours_start": stored["quiet_hours_start"],
            "quiet_hours_end": stored["quiet_hours_end"],
        }

    def update(self, patch):
        columns = {"enabled": "ntfy_enabled", "internal_url": "ntfy_internal_url",
                   "topic": "ntfy_topic", "token": "ntfy_token"}
        data = patch.model_dump(exclude_none=True)
        settings = {**self.settings(), **data}
        if bool(settings["quiet_hours_start"]) != bool(settings["quiet_hours_end"]):
            raise HTTPException(422, "Set both quiet-hour times or clear both")
        with self.db.connect(write=True) as connection:
            connection.executemany("UPDATE settings SET value = ? WHERE key = ?", [
                (str(value).lower() if isinstance(value, bool) else value, columns.get(key, key))
                for key, value in data.items()
            ])
        self.health = None

    def internal_url(self):
        return self.settings()["internal_url"]

    @staticmethod
    def headers(settings):
        return {"Authorization": f"Bearer {settings['token']}"} if settings["token"] else {}

    async def request(self, settings, method, path, timeout, **kwargs):
        request = httpx.Request(method, settings["internal_url"] + path, headers=self.headers(settings), **kwargs)
        return await asyncio.wait_for(self.http.send(request), timeout=timeout)

    async def reachable(self, settings):
        key = (settings["internal_url"], settings["token"])
        async with self.health_lock:
            if self.health and self.health[0] == key and self.health[1] > time.monotonic():
                return self.health[2]
            try:
                response = await self.request(settings, "GET", "/v1/health", 2)
                available = response.is_success
                if available and response.headers.get("content-type", "").startswith("application/json"):
                    available = response.json().get("healthy") is not False
            except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, AttributeError):
                available = False
            self.health = (key, time.monotonic() + 5, available)
            return available

    async def public_config(self):
        settings = self.settings()
        return {
            **{key: value for key, value in settings.items() if key != "internal_url"},
            "has_token": bool(settings["token"]),
            "server_reachable": await self.reachable(settings),
        }

    @staticmethod
    def quiet(settings):
        start, end = settings["quiet_hours_start"], settings["quiet_hours_end"]
        if not start or not end or start == end:
            return False
        local = datetime.now(SHANGHAI).strftime("%H:%M")
        return start <= local < end if start < end else local >= start or local < end

    def schedule(self, event, title, body, topic_id):
        task = asyncio.create_task(self.deliver(event, title, body, topic_id))
        self.tasks.add(task)
        task.add_done_callback(self.delivery_finished)

    def delivery_finished(self, task):
        self.tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("Background Agora notification failed", exc_info=task.exception())

    async def close(self):
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def send_qq(self, title, body, *, urgent):
        url = config.qq_bridge_url()
        if url and not url.endswith("/push"):
            url += "/push"
        return await self._send_bridge("QQ", url, config.qq_bridge_secret(), title, body, urgent, timeout=12)

    async def send_wechat(self, title, body, *, urgent):
        url = os.getenv("AGORA_WECHAT_BRIDGE_URL", "http://127.0.0.1:8842/push").strip()
        return await self._send_bridge("WeChat", url, config.bridge_secret("wechat"), title, body, urgent, timeout=3)

    async def _send_bridge(self, name, url, secret, title, body, urgent, *, timeout):
        if not url:
            return False, f"{name} bridge disabled"
        if not secret:
            return False, f"{name} bridge secret missing"
        try:
            response = await asyncio.wait_for(self.http.post(
                url, json={"title": title[:200], "body": body[:2000], "urgent": urgent},
                headers={"X-Agora-Bridge-Secret": secret}, timeout=timeout,
            ), timeout=timeout)
            return response.is_success, f"{name} HTTP {response.status_code}"
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, OSError, ValueError):
            return False, f"Could not reach {name} bridge"

    async def _send_ntfy(self, settings, title, body, *, priority, topic_id=None):
        if not settings["token"]:
            return False, "ntfy token is not configured"
        payload = {"topic": settings["topic"], "title": title, "message": body, "priority": priority}
        if topic_id is not None:
            agora_public = os.getenv("AGORA_PUBLIC_URL", "").strip().rstrip("/")
            if agora_public:
                payload["click"] = f"{agora_public}/#/topic/{topic_id}"
            else:
                public = urlsplit(settings["public_ntfy_url"])
                payload["click"] = urlunsplit((public.scheme, public.netloc, "/", f"topic={topic_id}", ""))
        try:
            response = await self.request(settings, "POST", "/", 4, json=payload)
            return response.is_success, f"ntfy returned HTTP {response.status_code}"
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError):
            return False, "Could not reach ntfy"

    async def send_incident_ntfy(self, title, body, *, topic_id=None):
        return await self._send_ntfy(self.settings(), title, body, priority=4, topic_id=topic_id)

    def publish(self, event, title, body, topic_id):
        if self.hub is not None:
            self.hub.publish("notification.push", {
                "event": event, "title": title[:200], "body": body[:1000],
                "topic_id": topic_id, "ts": time.time(),
            })

    def log_delivery(self, event, title, body, ok, detail):
        with self.db.connect(write=True) as connection:
            connection.execute("""
                INSERT INTO notification_logs (event_type, title, body, ok, detail, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (event, title, body, ok, detail, time.time()))

    def record_core_alert(self, title, body, topic_id, ok, detail):
        # The incident worker owns external delivery, including retries.
        settings = self.settings()
        if settings["enabled"] and settings["notify_on_error"] and not self.quiet(settings):
            self.publish("error", title, body, topic_id)
            self.log_delivery("error", title, body, ok, detail)

    async def deliver(self, event, title, body, topic_id=None):
        # Peer DMs are observable in HQ only. This also covers turn errors and
        # watchdog warnings, before either the native push event or any bridge.
        if topic_id is not None and self.db.one("""
            SELECT 1 FROM topics t JOIN channels c ON c.id = t.channel_id
            WHERE t.id = ? AND c.kind = 'agent_dm'
        """, (topic_id,)):
            return False, "Muted agent DM"
        settings = self.settings()
        if event != "test" and (not settings["enabled"] or not settings[EVENT_FLAGS[event]]):
            return False, "Notification disabled"
        ok = False
        if event != "test" and self.quiet(settings):
            detail = "Suppressed during quiet hours"
        else:
            self.publish(event, title, body, topic_id)
            urgent = event in {"urgent_dm", "error"}
            # The explicit ntfy connectivity test must continue to exercise ntfy.
            if event != "test":
                ok, detail = await send_bridges(self, title, body, urgent=urgent)
            if not ok:
                ok, detail = await self._send_ntfy(
                    settings, title[:200], body[:3000], priority=4 if urgent else 3, topic_id=topic_id,
                )
        self.log_delivery(event, title, body, ok, detail)
        return ok, detail


@router.get("/config")
async def notification_config(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await request.app.state.notifier.public_config()


@router.put("/config")
async def update_notification_config(body: NotificationPatch, request: Request, response: Response):
    notifier = request.app.state.notifier
    notifier.update(body)
    response.headers["Cache-Control"] = "no-store"
    return await notifier.public_config()


@router.post("/test")
async def test_notification(request: Request):
    ok, detail = await request.app.state.notifier.deliver("test", "Agora 通知测试", "Agora 私有通知已连通。")
    return {"ok": ok, "detail": detail}


@router.get("/logs")
async def notification_logs(request: Request):
    return [{**dict(row), "ok": bool(row["ok"])} for row in request.app.state.db.all("""
        SELECT id, event_type, title, body, ok, detail, created_at
        FROM notification_logs ORDER BY id DESC LIMIT 30
    """)]
