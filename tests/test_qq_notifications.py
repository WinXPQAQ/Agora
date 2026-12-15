import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from backend.db import Database, ensure_stream_topic
from backend.notifier import NotificationPatch, Notifier


@pytest.mark.asyncio
async def test_agent_dm_suppresses_native_push_and_every_external_transport(tmp_path):
    db = Database(tmp_path / "hq.db")
    db.initialize()
    with db.connect(write=True) as conn:
        channel = conn.execute("SELECT * FROM channels WHERE kind = 'agent_dm'").fetchone()
        topic_id, _ = ensure_stream_topic(conn, channel)
    notifier = Notifier(db, AsyncMock(), hub=Mock())
    notifier.update(NotificationPatch(token="test"))
    notifier.send_qq = AsyncMock(return_value=(False, "offline"))
    notifier.send_wechat = AsyncMock(return_value=(False, "offline"))
    for event in ("urgent_dm", "decision", "error"):
        notifier.schedule(event, "Peer status", "details", topic_id)
    await notifier.close()
    notifier.send_qq.assert_not_awaited()
    notifier.send_wechat.assert_not_awaited()
    notifier.http.send.assert_not_awaited()
    notifier.hub.publish.assert_not_called()
    assert not db.all("SELECT * FROM notification_logs")


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["urgent_dm", "decision", "error"])
@pytest.mark.parametrize(("qq", "wechat", "hosts"), [
    (200, 200, ["qq.test"]),
    (503, 200, ["qq.test", "wechat.test"]),
    (502, 502, ["qq.test", "wechat.test", "private.test"]),
    (None, None, ["qq.test", "wechat.test", "private.test"]),
])
async def test_external_push_stops_at_first_success(tmp_path, monkeypatch, qq, wechat, hosts, event):
    monkeypatch.setenv("AGORA_QQ_BRIDGE_URL", "https://qq.test")
    monkeypatch.setenv("AGORA_QQ_BRIDGE_SECRET", "qq-test")
    monkeypatch.setenv("AGORA_WECHAT_BRIDGE_URL", "https://wechat.test/push")
    monkeypatch.setenv("AGORA_WECHAT_BRIDGE_SECRET", "wechat-test")
    db = Database(tmp_path / "hq.db")
    db.initialize()
    calls = []

    def handle(request):
        host = request.url.host
        calls.append(host)
        body = json.loads(request.content)
        if host == "private.test":
            assert request.headers["Authorization"] == "Bearer private-test"
            assert body["message"] == "details" and "click" in body
            return httpx.Response(200)
        assert request.url.path == "/push"
        assert request.headers["X-Agora-Bridge-Secret"] == host.replace(".", "-")
        assert body == {"title": "Status", "body": "details", "urgent": event != "decision"}
        code = qq if host == "qq.test" else wechat
        if code is None:
            raise httpx.ConnectError("offline")
        return httpx.Response(code)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        notifier = Notifier(db, http, hub=Mock())
        notifier.update(NotificationPatch(internal_url="https://private.test", token="private-test"))
        ok, _ = await notifier.deliver(event, "Status", "details", 10)
        assert ok and calls == hosts
        notifier.hub.publish.assert_called_once()
    assert db.one("SELECT COUNT(*) FROM notification_logs WHERE ok")[0] == 1
