import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
import pytest_asyncio

from backend import incidents
from backend.db import Database, ensure_stream_topic, insert_message


pytestmark = pytest.mark.asyncio
INCIDENT_ID = "ERR-20261210-0001"
ALERT = (f"[{INCIDENT_ID}] Agora 运行失败", "已指派给 gpt-agora。\n服务连接失败。")
RECOVERY = (f"[{INCIDENT_ID}] Agora 已恢复", "恢复已验证，确认人：gpt-agora。")


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "agora.db")
    database.initialize()
    with database.connect(write=True) as connection:
        connection.execute("""
            INSERT INTO incidents (id, agent_id, assigned_to, error_summary, created_at, last_failed_at,
                                   run_mode, source_message_id)
            SELECT ?, 'master', 'gpt-agora', '服务连接失败。', 1, 1, 'live', id FROM messages ORDER BY id LIMIT 1
        """, (INCIDENT_ID,))
        incidents.enqueue_notice(connection, INCIDENT_ID, "failed", *ALERT)
    return database


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=1_800_000_000)
    monkeypatch.setattr(incidents, "time", SimpleNamespace(time=lambda: clock.now))
    return clock


@pytest.fixture
def notifier():
    return SimpleNamespace(
        send_qq=AsyncMock(return_value=(False, "QQ HTTP 503")),
        send_wechat=AsyncMock(),
        send_incident_ntfy=AsyncMock(),
        record_core_alert=Mock(),
    )


async def new_worker(database, notifier):
    worker = incidents.Incidents(SimpleNamespace(db=database, notifier=notifier, paused=True))
    # Drive the queue one step at a time, without its background loop.
    await worker.close()
    return worker


@pytest_asyncio.fixture
async def worker(db, notifier):
    return await new_worker(db, notifier)


def enqueue_recovery(db):
    with db.connect(write=True) as connection:
        incidents.enqueue_notice(connection, INCIDENT_ID, "resolved", *RECOVERY)


def notice(db, event="failed"):
    return db.one("SELECT * FROM incident_wechat WHERE incident_id = ? AND event = ?", (INCIDENT_ID, event))


async def test_peer_incident_and_recovery_stay_local_even_after_bridge_failover(db, worker, notifier):
    with db.connect(write=True) as conn:
        channel = conn.execute("SELECT * FROM channels WHERE kind = 'agent_dm'").fetchone()
        topic_id, _ = ensure_stream_topic(conn, channel)
        message_id = insert_message(conn, topic_id, "agent", "gemini", "Gemini", "#111", "Failure", status="error")
        conn.execute("UPDATE incidents SET source_message_id = ? WHERE id = ?", (message_id, INCIDENT_ID))
        conn.execute("UPDATE incident_wechat SET delivery_state = 'ntfy' WHERE incident_id = ?", (INCIDENT_ID,))
    enqueue_recovery(db)
    for event in ("failed", "resolved"):
        assert await worker.send_next()
        assert notice(db, event)["delivery_state"] == "suppressed"
    assert not await worker.send_next()
    assert db.one("SELECT repair_state FROM incidents WHERE id = ?", (INCIDENT_ID,))[0] == "pending"
    notifier.send_qq.assert_not_awaited()
    notifier.send_wechat.assert_not_awaited()
    notifier.send_incident_ntfy.assert_not_awaited()
    notifier.record_core_alert.assert_not_called()


@pytest.mark.parametrize("qq_ok", [True, False])
async def test_bridge_success_stops_the_cascade_and_keeps_local_notice(db, worker, notifier, clock, qq_ok):
    notifier.send_qq.return_value = qq_ok, "QQ HTTP 200" if qq_ok else "QQ HTTP 503"
    notifier.send_wechat.return_value = True, "WeChat HTTP 200"
    topic_id = db.one("""
        SELECT m.topic_id FROM incidents i JOIN messages m ON m.id = i.source_message_id WHERE i.id = ?
    """, (INCIDENT_ID,))["topic_id"]
    enqueue_recovery(db)
    for event in ("failed", "resolved"):
        assert await worker.send_next()
        row = notice(db, event)
        assert row["attempts"] == 1 and row["delivery_state"] == "sent"
        assert row["sent_at"] is not None and row["fallback_attempts"] == 0

    clock.now += 86400
    restarted = await new_worker(Database(db.path), notifier)
    assert not await restarted.send_next()
    notifier.record_core_alert.assert_called_once_with(
        *ALERT, topic_id, True, "QQ HTTP 200" if qq_ok else "WeChat HTTP 200",
    )
    calls = [call(*ALERT, urgent=True), call(*RECOVERY, urgent=True)]
    assert notifier.send_qq.await_args_list == calls
    assert notifier.send_wechat.await_args_list == ([] if qq_ok else calls)
    notifier.send_incident_ntfy.assert_not_awaited()


async def test_502_sends_each_original_notice_to_ntfy_without_waiting(db, worker, notifier, clock):
    enqueue_recovery(db)
    notifier.send_wechat.return_value = False, "WeChat HTTP 502"
    notifier.send_incident_ntfy.return_value = True, "ntfy HTTP 200"

    topic_id = db.one("SELECT topic_id FROM messages ORDER BY id LIMIT 1")[0]
    for event, content in [("failed", ALERT), ("resolved", RECOVERY)]:
        assert await worker.send_next()
        notifier.send_wechat.assert_awaited_with(*content, urgent=True)
        pending = notice(db, event)
        assert (pending["delivery_state"], pending["attempts"], pending["fallback_attempts"]) == ("ntfy", 1, 0)
        assert pending["next_attempt_at"] <= clock.now
        assert await worker.send_next()
        notifier.send_incident_ntfy.assert_awaited_with(*content, topic_id=topic_id)
        sent = notice(db, event)
        assert (sent["delivery_state"], sent["attempts"], sent["fallback_attempts"]) == ("fallback_sent", 1, 1)
        assert sent["sent_at"] is not None

    clock.now += 86400
    restarted = await new_worker(Database(db.path), notifier)
    assert not await restarted.send_next()
    notifier.record_core_alert.assert_called_once()
    assert notifier.send_wechat.await_args_list == [call(*ALERT, urgent=True), call(*RECOVERY, urgent=True)]
    assert notifier.send_incident_ntfy.await_args_list == [call(*ALERT, topic_id=topic_id), call(*RECOVERY, topic_id=topic_id)]


async def test_concurrent_workers_only_send_one_successful_wechat(db, worker, notifier, clock):
    started, release = asyncio.Event(), asyncio.Event()

    async def hold_wechat(title, body, *, urgent):
        started.set()
        await release.wait()
        return True, "WeChat HTTP 200"

    notifier.send_wechat.side_effect = hold_wechat
    other = await new_worker(Database(db.path), notifier)
    first = asyncio.create_task(worker.send_next())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert not await other.send_next()
    finally:
        release.set()
        await first
    row = notice(db)
    assert (row["delivery_state"], row["attempts"], row["fallback_attempts"]) == ("sent", 1, 0)
    assert row["sent_at"] is not None
    clock.now += 86400
    assert not await other.send_next()
    notifier.send_wechat.assert_awaited_once_with(*ALERT, urgent=True)
    notifier.send_incident_ntfy.assert_not_awaited()


async def test_failed_channels_back_off_then_release_recovery(db, worker, notifier, clock):
    enqueue_recovery(db)
    notifier.send_wechat.side_effect = [(False, "WeChat HTTP 503"), (True, "WeChat HTTP 200")]
    notifier.send_incident_ntfy.return_value = False, "ntfy HTTP 503"

    assert await worker.send_next()
    assert notice(db)["delivery_state"] == "ntfy"
    for attempt, delay in [(1, 10), (2, 20)]:
        worker = await new_worker(Database(db.path), notifier)
        assert await worker.send_next()
        row = notice(db)
        assert row["delivery_state"] == "ntfy"
        assert row["attempts"] == 1 and row["fallback_attempts"] == attempt
        assert row["sent_at"] is None and row["next_attempt_at"] == clock.now + delay
        clock.now += delay - 1
        assert not await worker.send_next()
        assert notice(db, "resolved")["attempts"] == 0
        clock.now += 1
    assert await worker.send_next()
    assert notice(db)["delivery_state"] == "exhausted"
    assert notice(db, "resolved")["attempts"] == 0

    assert await worker.send_next()
    assert notice(db, "resolved")["delivery_state"] == "sent"
    clock.now += 86400
    assert not await worker.send_next()
    assert notifier.send_qq.await_count == 2
    assert notifier.send_wechat.await_args_list == [call(*ALERT, urgent=True), call(*RECOVERY, urgent=True)]
    topic_id = db.one("SELECT topic_id FROM messages ORDER BY id LIMIT 1")[0]
    assert notifier.send_incident_ntfy.await_args_list == [call(*ALERT, topic_id=topic_id)] * 3
    exhausted = notice(db)
    assert (exhausted["attempts"], exhausted["fallback_attempts"]) == (1, 3)


@pytest.mark.parametrize("channel", ["wechat", "ntfy"])
async def test_restart_after_interrupted_last_attempt_respects_budget(db, worker, notifier, clock, channel):
    with db.connect(write=True) as connection:
        connection.execute("""
            UPDATE incident_wechat SET delivery_state = ?, attempts = ?, fallback_attempts = ?
            WHERE incident_id = ? AND event = 'failed'
        """, (channel, 2 if channel == "wechat" else 3, 0 if channel == "wechat" else 2, INCIDENT_ID))

    started = asyncio.Event()
    sender = notifier.send_wechat if channel == "wechat" else notifier.send_incident_ntfy

    async def interrupted_send(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    sender.side_effect = interrupted_send
    attempt = asyncio.create_task(worker.send_next())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
    finally:
        attempt.cancel()
        with pytest.raises(asyncio.CancelledError):
            await attempt

    restarted = await new_worker(Database(db.path), notifier)
    assert not await restarted.send_next()
    deadline = notice(db)["next_attempt_at"]
    assert deadline > clock.now
    clock.now = deadline
    assert await restarted.send_next()
    row = notice(db)
    assert row["delivery_state"] == ("ntfy" if channel == "wechat" else "exhausted")
    assert row["attempts"] == 3
    assert row["fallback_attempts"] == (0 if channel == "wechat" else 3)
    sender.assert_awaited_once()
