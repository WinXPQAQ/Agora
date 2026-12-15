import stat

import pytest
from starlette.websockets import WebSocketDisconnect

from backend.remote_workers import ensure_worker_token, verify_worker_token
from scripts.register_agora_ioa import register
from .test_api import agents, boss, channels, client, detail, open_stream, paths, wait_for


def _setup_remote_worker(boss, paths, monkeypatch):
    tokens_file = paths[0].parent / "remote-workers.json"
    monkeypatch.setenv("AGORA_REMOTE_WORKERS_FILE", str(tokens_file))
    register(boss.app.state.db)
    token = ensure_worker_token("agora-ioa")
    assert stat.S_IMODE(tokens_file.stat().st_mode) == 0o600
    assert ensure_worker_token("agora-ioa") == token
    assert verify_worker_token("agora-ioa", token)
    assert not verify_worker_token("agora-ioa", "wrong-token")
    assert boss.post("/api/system/runtime-mode", json={"mode": "live"}).is_success
    return token


def test_remote_worker_auth_online_and_full_turn_lifecycle(boss, paths, monkeypatch):
    token = _setup_remote_worker(boss, paths, monkeypatch)
    assert agents(boss)["agora-ioa"]["remote_online"] is False

    # Invalid token must be rejected with 4401 and leave agent offline.
    with boss.websocket_connect(
        "ws://localhost/ws/remote-worker",
        headers={"X-Agora-Worker-Id": "agora-ioa", "X-Agora-Worker-Token": "invalid-token"},
    ) as rejected:
        with pytest.raises(WebSocketDisconnect) as exc:
            rejected.receive_text()
        assert exc.value.code == 4401
    assert agents(boss)["agora-ioa"]["remote_online"] is False

    dm_channel = channels(boss)["dm-agora-ioa"]["id"]
    topic_id = open_stream(boss, dm_channel)["topic"]["id"]

    # Valid runner connects -> online -> full turn.start / trace / delta / done lifecycle.
    with boss.websocket_connect(
        "ws://localhost/ws/remote-worker",
        headers={"X-Agora-Worker-Id": "agora-ioa", "X-Agora-Worker-Token": token},
    ) as runner:
        runner.send_json({"type": "hello", "host": "winxp-mac", "os": "Darwin", "engine": "codex"})
        ack = runner.receive_json()
        assert ack["type"] == "hello.ack" and ack["worker_id"] == "agora-ioa"
        runner.send_json({"type": "ping", "ts": 123})
        assert runner.receive_json() == {"type": "pong", "ts": 123}

        wait_for(lambda: agents(boss)["agora-ioa"]["remote_online"] is True)

        posted = boss.post(f"/api/topics/{topic_id}/messages", json={"content": "请在 Mac 上检查仓库状态"})
        assert posted.status_code == 201

        start_frame = runner.receive_json()
        assert start_frame["type"] == "turn.start"
        assert "请在 Mac 上检查仓库状态" in start_frame["prompt"]
        turn_id = start_frame["turn_id"]

        runner.send_json({"type": "turn.trace", "turn_id": turn_id, "kind": "tool", "text": "执行 git status"})
        runner.send_json({"type": "turn.delta", "turn_id": turn_id, "delta": "正在整理..."})
        wait_for(lambda: any(
            m["sender_id"] == "agora-ioa" and m["content_md"] == "正在整理..." and m["traces"]
            for m in detail(boss, topic_id)["messages"]
        ))
        runner.send_json({
            "type": "turn.done",
            "turn_id": turn_id,
            "content": "Mac 节点检查完成，一切正常。",
            "session_id": "mac-codex-session-1",
        })

        wait_for(lambda: agents(boss)["agora-ioa"]["status"] == "idle")
        msgs = detail(boss, topic_id)["messages"]
        reply = next(m for m in msgs if m["sender_id"] == "agora-ioa")
        assert reply["status"] == "done"
        assert reply["content_md"] == "Mac 节点检查完成，一切正常。"
        assert any("执行 git status" in tr["text"] for tr in reply["traces"])
        assert agents(boss)["agora-ioa"]["session_id"] == "mac-codex-session-1"

    wait_for(lambda: agents(boss)["agora-ioa"]["remote_online"] is False)


def test_remote_worker_cancel_disconnect_and_offline_never_create_incidents(boss, paths, monkeypatch):
    token = _setup_remote_worker(boss, paths, monkeypatch)
    dm_channel = channels(boss)["dm-agora-ioa"]["id"]
    topic_id = open_stream(boss, dm_channel)["topic"]["id"]

    # 1. Offline dispatch posts friendly system notice without creating any incident.
    assert boss.post(f"/api/topics/{topic_id}/messages", json={"content": "离线派发测试"}).status_code == 201
    assert any(
        m["sender_type"] == "system" and "当前离线" in m["content_md"]
        for m in detail(boss, topic_id)["messages"]
    )
    assert boss.get("/api/incidents").json() == []

    # 2. HQ emergency interrupt sends turn.cancel to runner and ends turn cleanly without incident.
    with boss.websocket_connect(
        "ws://localhost/ws/remote-worker",
        headers={"X-Agora-Worker-Id": "agora-ioa", "X-Agora-Worker-Token": token},
    ) as runner:
        runner.send_json({"type": "hello", "host": "winxp-mac", "os": "Darwin", "engine": "codex"})
        assert runner.receive_json()["type"] == "hello.ack"
        wait_for(lambda: agents(boss)["agora-ioa"]["remote_online"] is True)

        assert boss.post(f"/api/topics/{topic_id}/messages", json={"content": "长任务急停测试"}).status_code == 201
        first_turn = runner.receive_json()
        assert first_turn["type"] == "turn.start"

        assert boss.post("/api/agents/agora-ioa/interrupt").status_code == 200
        cancel_frame = runner.receive_json()
        assert cancel_frame == {"type": "turn.cancel", "turn_id": first_turn["turn_id"]}
        wait_for(lambda: agents(boss)["agora-ioa"]["status"] == "idle")
        assert boss.get("/api/incidents").json() == []

        # 3. Runner disconnects mid-turn -> cleanly finishes as interrupted with disconnect message, 0 incidents.
        assert boss.post(f"/api/topics/{topic_id}/messages", json={"content": "中途断线测试"}).status_code == 201
        second_turn = runner.receive_json()
        assert second_turn["type"] == "turn.start"

    wait_for(lambda: agents(boss)["agora-ioa"]["remote_online"] is False)
    wait_for(lambda: agents(boss)["agora-ioa"]["status"] == "idle")
    msgs = detail(boss, topic_id)["messages"]
    assert any(
        m["sender_id"] == "agora-ioa" and m["status"] == "interrupted" and "远程连接已断开" in m["content_md"]
        for m in msgs
    )
    assert boss.get("/api/incidents").json() == []
