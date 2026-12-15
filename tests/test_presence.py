import asyncio

import pytest

from backend import ws_hub
from backend.db import Database, insert_decision, insert_message, insert_topic
from backend.forum import toggle_reaction
from backend.peer_escalation import track_handoff
from backend.presence import current_presence
from scripts.register_agora_ioa import register
from .test_api import agents, bearer, boss, channels, client, detail, open_stream, paths, receive_until


@pytest.fixture
def workplace(tmp_path):
    db = Database(tmp_path / "presence.db")
    db.initialize()
    with db.connect(write=True) as conn:
        channel = conn.execute("SELECT id FROM channels WHERE slug = 'team-sync'").fetchone()[0]
        topic = insert_topic(conn, channel, "Release", "agent", "gpt")
    return db, topic


def msg(conn, topic, sender, **kwargs):
    return insert_message(conn, topic, "agent", sender, sender, "#123456", "Update", **kwargs)


def test_offline_remote_employee_creates_only_a_local_notice(boss, paths, monkeypatch):
    state = boss.app.state
    assert register(state.db)
    assert not register(state.db)
    roster = agents(boss)
    assert roster["agora-ioa"]["enabled"] and roster["agora-ioa"]["remote_online"] is False
    assert roster["master"]["remote_online"] is None
    monkeypatch.setattr(state.notifier, "schedule", lambda *a, **kw: pytest.fail("Unexpected notification"))
    monkeypatch.setattr(state.runtime, "start", lambda *a: pytest.fail("Unexpected local turn"))
    stream = open_stream(boss, channels(boss)["dm-agora-ioa"]["id"])
    topic = stream["topic"]["id"]
    response = boss.post(f"/api/topics/{topic}/messages", json={"content": "检查进度"})
    assert response.status_code == 201
    request, notice = detail(boss, topic)["messages"]
    assert request["sender_type"] == "boss" and notice["sender_type"] == "system"
    assert "Agora_ioa 当前离线" in notice["content_md"]
    peer = boss.post("/api/agent/post", headers=bearer(paths, "gpt"), json={
        "channel_slug": "team-sync", "content": "请 @Agora_ioa 核对",
    })
    assert peer.json()["unavailable_mentions"] == ["Agora_ioa"]
    assert not state.db.one("SELECT 1 FROM agent_dispatch_handoffs")
    assert not state.db.one("SELECT 1 FROM incidents")


@pytest.mark.parametrize("employee", ["gpt", "master"])
def test_presence_priority_and_master_exception(workplace, employee):
    db, topic = workplace
    with db.connect(write=True) as conn:
        insert_decision(conn, topic, employee, "Review", "Summary", [], "")
    assert current_presence(db, employee) == ("idle" if employee == "master" else "waiting")
    with db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET status='working' WHERE id=?", (employee,))
    assert current_presence(db, employee) == ("idle" if employee == "master" else "working")
    with db.connect(write=True) as conn:
        conn.execute("""
            INSERT INTO incidents(id, agent_id, error_summary, assigned_to, created_at, last_failed_at, run_mode)
            VALUES ('ERR-TEST', ?, 'Failed', 'gpt-agora', 1, 1, 'sandbox')
        """, (employee,))
    assert current_presence(db, employee) == "error"
    with db.connect(write=True) as conn:
        conn.execute("UPDATE incidents SET status = 'resolved'")
        conn.execute("UPDATE agents SET status='error' WHERE id=?", (employee,))
    assert current_presence(db, employee) == "error"
    with db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET status='paused' WHERE id=?", (employee,))
    assert current_presence(db, employee) == "idle"


def test_only_latest_handoff_to_each_recipient_in_a_live_topic_counts(workplace):
    db, topic = workplace
    with db.connect(write=True) as conn:
        first = msg(conn, topic, "gpt")
        track_handoff(conn, first, first, "gpt", ["gemini", "master"])
        newer = msg(conn, topic, "gpt")
        track_handoff(conn, newer, newer, "gpt", ["gemini"])
        toggle_reaction(conn, newer, "agent", "gpt-agora", "Peer", "ok")
        toggle_reaction(conn, first, "agent", "gemini", "Gemini", "ok")
        toggle_reaction(conn, newer, "agent", "gemini", "Gemini", "👍")
        msg(conn, topic, "master")  # Only answers the handoff to master.
        for status in ("streaming", "interrupted", "error"):
            msg(conn, topic, "gemini", status=status)
        other = conn.execute("SELECT id FROM topics WHERE id != ? LIMIT 1", (topic,)).fetchone()[0]
        msg(conn, other, "gemini")
    assert current_presence(db, "gpt") == "waiting"
    with db.connect(write=True) as conn:
        toggle_reaction(conn, newer, "agent", "gemini", "Gemini", "OK")
    assert current_presence(db, "gpt") == "idle"
    with db.connect(write=True) as conn:
        toggle_reaction(conn, newer, "agent", "gemini", "Gemini", "👌")
        msg(conn, topic, "gemini", reply_to_message_id=first)
    assert current_presence(db, "gpt") == "waiting"
    with db.connect(write=True) as conn:
        msg(conn, topic, "gemini", reply_to_message_id=newer)
    assert current_presence(db, "gpt") == "idle"


def test_archived_topic_channel_and_escalated_chain_stop_waiting(workplace):
    db, topic = workplace
    with db.connect(write=True) as conn:
        handoff = msg(conn, topic, "gpt")
        track_handoff(conn, handoff, handoff, "gpt", ["gemini"])
        channel = conn.execute("SELECT channel_id FROM topics WHERE id=?", (topic,)).fetchone()[0]
        conn.execute("UPDATE topics SET status='archived' WHERE id=?", (topic,))
    assert current_presence(db, "gpt") == "idle"
    with db.connect(write=True) as conn:
        conn.execute("UPDATE topics SET status='open' WHERE id=?", (topic,))
        conn.execute("UPDATE channels SET archived=1 WHERE id=?", (channel,))
    assert current_presence(db, "gpt") == "idle"
    with db.connect(write=True) as conn:
        conn.execute("UPDATE channels SET archived=0 WHERE id=?", (channel,))
        conn.execute("""
            INSERT INTO agent_dispatch_escalations(chain_id,source_topic_id,review_message_id,pending_dispatch)
            VALUES (?, ?, ?, 1)
        """, (handoff, topic, msg(conn, topic, "master")))
    assert current_presence(db, "gpt") == "idle"


def test_late_handoff_publication_ignores_a_reply_already_in_progress(workplace):
    db, topic = workplace
    with db.connect(write=True) as conn:
        handoff = msg(conn, topic, "gpt", now=10)
        conn.execute("UPDATE messages SET completed_at=30 WHERE id=?", (handoff,))
        track_handoff(conn, handoff, handoff, "gpt", ["gemini"])
        earlier = msg(conn, topic, "gemini", now=20)
        conn.execute("UPDATE messages SET completed_at=40 WHERE id=?", (earlier,))
    assert current_presence(db, "gpt") == "waiting"


def test_handoff_ack_and_decision_publish_presence_to_open_clients(boss, paths, monkeypatch):
    monkeypatch.setattr(boss.app.state.runtime, "dispatch", lambda *args, **kwargs: "queued")
    with boss.websocket_connect("ws://localhost/ws") as ws:
        def expect(employee, presence):
            event = receive_until(ws, "agent.presence", lambda row: row["agent_id"] == employee)
            assert event["presence"] == agents(boss)[employee]["presence"] == presence

        handoff = boss.post("/api/agent/dm", headers=bearer(paths, "gpt"), json={
            "to": "gemini", "content": "请验收",
        })
        assert handoff.status_code == 201
        expect("gpt", "waiting")
        ack = boss.post("/api/agent/react", headers=bearer(paths, "gemini"), json={
            "message_id": handoff.json()["message"]["id"], "emoji": "OK",
        })
        assert ack.status_code == 200
        expect("gpt", "idle")

        submitted = boss.post("/api/agent/decision", headers=bearer(paths, "gemini"), json={
            "title": "Release approval", "summary_md": "Ready", "channel_slug": "team-sync",
        })
        assert submitted.status_code == 201
        expect("gemini", "waiting")
        result = boss.post(f"/api/decisions/{submitted.json()['id']}/resolve", json={"action": "approve"})
        assert result.status_code == 200
        expect("gemini", "idle")


def test_presence_refresh_is_limited_to_affected_employees(boss, paths, monkeypatch):
    actual = ws_hub.presence_for_agents
    recalculated = []

    def record(db, ids):
        recalculated.extend(ids)
        return actual(db, ids)

    monkeypatch.setattr(ws_hub, "presence_for_agents", record)
    monkeypatch.setattr(boss.app.state.runtime, "dispatch", lambda *args, **kwargs: "queued")
    with boss.websocket_connect("ws://localhost/ws") as ws:
        post = {"channel_slug": "team-sync", "content": "普通项目进展"}
        progress = boss.post("/api/agent/post", headers=bearer(paths, "gpt"), json=post)
        assert progress.status_code == 201
        receive_until(ws, "message.created")
        boss.portal.call(asyncio.sleep, 0)
        assert recalculated == []

        topic = progress.json()["topic"]["id"]
        sent = boss.post("/api/agent/post", headers=bearer(paths, "gpt"), json={
            **post, "topic_id": topic, "content": "请核验", "mentions": ["gemini"],
        })
        assert sent.status_code == 201
        assert receive_until(ws, "agent.presence")["presence"] == "waiting"
        for status, expected in (("archived", "idle"), ("open", "waiting")):
            assert boss.patch(f"/api/topics/{topic}", json={"status": status}).status_code == 200
            assert receive_until(ws, "agent.presence") == {"agent_id": "gpt", "presence": expected}
        assert recalculated == ["gpt", "gpt", "gpt"]
