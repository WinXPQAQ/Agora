import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from backend import quota_monitor
from backend.db import Database
from backend.notifier import NotificationPatch, Notifier


@pytest.fixture
def quota(tmp_path, monkeypatch):
    db = Database(tmp_path / "agora.db")
    db.initialize()
    monkeypatch.setenv("AGORA_QQ_BRIDGE_URL", "")
    monkeypatch.setenv("AGORA_WECHAT_BRIDGE_URL", "https://wechat.test/push")
    monkeypatch.setenv("AGORA_WECHAT_BRIDGE_SECRET", "test-secret")
    http = AsyncMock(spec=httpx.AsyncClient)
    http.post.return_value = httpx.Response(200)
    http.send.return_value = httpx.Response(200)
    notifier = Notifier(db, http)
    notifier.update(NotificationPatch(token="private-token", topic="quota", internal_url="https://ntfy.test"))
    primary = {"usedPercent": 95, "windowDurationMins": 300, "resetsAt": "2027-01-01T05:00:00Z"}
    limits = {"primary": primary}
    groups = []
    monkeypatch.setattr(quota_monitor, "read_codex_rate_limits", AsyncMock(return_value=limits))
    monkeypatch.setattr(quota_monitor, "read_agy_usage", AsyncMock(return_value={"command": {"data": {"groups": groups}}}))
    hermes = SimpleNamespace(status=lambda: {"installed": False})

    def monitor():
        return quota_monitor.QuotaMonitor(db, Mock(), hermes=hermes, notifier=notifier)

    return SimpleNamespace(db=db, http=http, monitor=monitor, primary=primary, limits=limits, groups=groups)


@pytest.mark.asyncio
async def test_threshold_recovery_and_reset_persist_across_refresh_and_restart(quota):
    monitor = quota.monitor()
    quota.primary["usedPercent"] = 94.99
    await monitor.refresh()
    quota.http.post.assert_not_awaited()
    quota.primary["usedPercent"] = 95
    await asyncio.gather(monitor.refresh(), monitor.refresh(), quota.monitor().refresh())
    quota.http.post.assert_awaited_once()
    payload = quota.http.post.await_args.kwargs["json"]
    assert payload["urgent"] is True
    for text in ("OpenAI GPT / Codex", "5 小时", "剩余 5%", "01-01 13:00", "北京时间"):
        assert text in payload["body"]

    for usage in [100, 80, 96]:
        quota.primary["usedPercent"] = usage
        await quota.monitor().refresh()
    quota.http.post.assert_awaited_once()
    quota.primary["usedPercent"] = 79.99
    await monitor.refresh()
    assert json.loads(quota.db.setting("quota_alert_state")) == {}
    quota.primary["usedPercent"] = 100
    await monitor.refresh()
    assert quota.http.post.await_count == 2
    for reset in [None, "2027-01-01T13:00:00+08:00", "2027-01-01T10:00:00Z"]:
        quota.primary["resetsAt"] = reset
        await monitor.refresh()
    assert quota.http.post.await_count == 3
    quota.http.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_wechat_502_falls_back_once_to_authenticated_ntfy(quota):
    quota.http.post.return_value = httpx.Response(502)
    await quota.monitor().refresh()
    await quota.monitor().refresh()
    quota.http.post.assert_awaited_once()
    quota.http.send.assert_awaited_once()
    request = quota.http.send.await_args.args[0]
    assert str(request.url) == "https://ntfy.test/"
    assert request.headers["Authorization"] == "Bearer private-token"
    assert json.loads(request.content)["message"] == quota.http.post.await_args.kwargs["json"]["body"]


@pytest.mark.asyncio
async def test_failed_both_channels_does_not_consume_alert(quota):
    quota.http.post.side_effect = TimeoutError()
    quota.http.send.return_value = httpx.Response(503)
    snapshot = await quota.monitor().refresh()
    assert snapshot["cards"][-1]["status"] == "ok"
    quota.http.post.side_effect = None
    await quota.monitor().refresh()
    await quota.monitor().refresh()
    assert quota.http.post.await_count == 2
    quota.http.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_multiple_pools_grouped_and_rearmed_independently(quota):
    quota.groups.extend([
        {"name": "Gemini Models", "buckets": [{"id": "gemini-5h", "remaining_fraction": 0.05}]},
        {"name": "Claude and GPT models", "buckets": [{"id": "3p-5h", "remaining_fraction": 0}]},
    ])
    quota.limits["secondary"] = {"usedPercent": 96, "windowDurationMins": 10080}
    monitor = quota.monitor()
    await monitor.refresh()
    await monitor.refresh()
    quota.http.post.assert_awaited_once()
    body = quota.http.post.await_args.kwargs["json"]["body"]
    assert len(body.splitlines()) == 4
    assert "Gemini" in body and "Claude / GPT" in body and "7 天" in body
    quota.groups[0]["buckets"][0]["remaining_fraction"] = 0.21
    await monitor.refresh()
    quota.groups[0]["buckets"][0]["remaining_fraction"] = 0.01
    await monitor.refresh()
    assert quota.http.post.await_count == 2
    body = quota.http.post.await_args.kwargs["json"]["body"]
    assert "Gemini" in body and "Claude" not in body and "Codex" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["pool", "window", "no_usage"])
async def test_rate_limit_flag_is_sufficient_and_deduplicated(quota, source):
    quota.primary["usedPercent"] = 25
    if source == "no_usage":
        quota.limits.clear()
    if source == "window":
        quota.primary["rate_limit_reached_type"] = "usage_limit"
    else:
        quota.limits["rateLimitReachedType"] = "usage_limit"
    await quota.monitor().refresh()
    await quota.monitor().refresh()
    quota.http.post.assert_awaited_once()
    body = quota.http.post.await_args.kwargs["json"]["body"]
    assert "已触发限额" in body and ("剩余 未知" if source == "no_usage" else "剩余 75%") in body
    flagged = quota.limits.copy()
    quota.limits.clear()
    quota.limits["primary"] = {"usedPercent": 20, "windowDurationMins": 300}
    await quota.monitor().refresh()
    quota.limits.clear()
    quota.limits.update(flagged)
    await quota.monitor().refresh()
    assert quota.http.post.await_count == 2


@pytest.mark.asyncio
async def test_session_cache_cannot_rearm_a_live_alert_or_report_an_expired_window(quota, monkeypatch):
    monitor = quota.monitor()
    await monitor.refresh()
    cached = {**quota.primary, "usedPercent": 30}
    monkeypatch.setattr(quota_monitor, "read_codex_session_limits", lambda: {"primary": cached})
    quota_monitor.read_codex_rate_limits.side_effect = TimeoutError()
    await monitor.refresh()
    cached.update(usedPercent=100, resetsAt="2000-01-01T05:00:00Z")
    await monitor.refresh()
    quota_monitor.read_codex_rate_limits.side_effect = None
    await monitor.refresh()
    quota.http.post.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 503, 502])
async def test_quota_qq_first_and_deduplicate_after_fallback(quota, monkeypatch, status):
    monkeypatch.setenv("AGORA_QQ_BRIDGE_URL", "https://qq.test/push")
    monkeypatch.setenv("AGORA_QQ_BRIDGE_SECRET", "isolated")
    quota.http.post.side_effect = [httpx.Response(status), httpx.Response(502 if status == 502 else 200)]
    await quota.monitor().refresh()
    await quota.monitor().refresh()
    urls = [args.args[0] for args in quota.http.post.await_args_list]
    assert urls == ["https://qq.test/push"] + (["https://wechat.test/push"] if status != 200 else [])
    assert quota.http.send.await_count == int(status == 502)
