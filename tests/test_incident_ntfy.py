import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from backend.db import Database
from backend.notifier import NotificationPatch, Notifier


@pytest.fixture
def notifier(tmp_path, monkeypatch):
    for key in ("AGORA_NTFY_INTERNAL_URL", "AGORA_NTFY_PUBLIC_URL", "AGORA_NTFY_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    db = Database(tmp_path / "agora.db")
    db.initialize()
    sender = Notifier(db, AsyncMock(spec=httpx.AsyncClient), hub=Mock())
    sender.update(NotificationPatch(internal_url="https://ntfy.internal.test/push", topic="ops",
                                    token="test-secret", enabled=False, notify_on_error=False))
    monkeypatch.setattr(sender, "quiet", lambda settings: True)
    monkeypatch.setattr(sender, "send_wechat", AsyncMock())
    return sender


@pytest.mark.asyncio
@pytest.mark.parametrize("status, expected", [(204, True), (302, False), (401, False), (503, False)])
async def test_incident_ntfy_uses_authenticated_private_endpoint(notifier, status, expected):
    notifier.http.send.return_value = httpx.Response(status)
    title = "[INC-1] 运行失败"
    body = "已指派修复。\n" + "x" * 3050

    ok, detail = await notifier.send_incident_ntfy(title, body)

    assert ok is expected and str(status) in detail
    notifier.http.send.assert_awaited_once()
    request = notifier.http.send.await_args.args[0]
    assert request.method == "POST" and str(request.url) == "https://ntfy.internal.test/push/"
    assert request.headers["Authorization"] == "Bearer test-secret"
    assert json.loads(request.content) == {"topic": "ops", "title": title, "message": body, "priority": 4}
    notifier.hub.publish.assert_not_called()
    notifier.send_wechat.assert_not_awaited()


@pytest.mark.asyncio
async def test_incident_ntfy_requires_token(notifier):
    notifier.update(NotificationPatch(token=""))
    ok, detail = await notifier.send_incident_ntfy("恢复", "已验证")
    assert not ok and "token" in detail
    notifier.http.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_incident_ntfy_network_error(notifier):
    notifier.http.send.side_effect = httpx.ReadTimeout("test timeout")
    ok, detail = await notifier.send_incident_ntfy("恢复", "已验证")
    assert not ok and "ntfy" in detail
    notifier.send_wechat.assert_not_awaited()
    notifier.hub.publish.assert_not_called()
