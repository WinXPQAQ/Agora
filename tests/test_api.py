import asyncio
import hashlib
import json
import os
import socket as net_socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import warnings
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import cbor2
import httpx
import pytest
import uvicorn
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from starlette.exceptions import StarletteDeprecationWarning
from starlette.websockets import WebSocketDisconnect
from webauthn.helpers import bytes_to_base64url

from backend import auth as auth_module
from backend import hermes_manager
from backend import notifier as notifier_module
from backend import proxy, quota_monitor, runtime_manager
from backend.app import create_app
from backend.config import MAX_UPLOAD_SIZE
from backend.db import CHANNEL_COLUMNS, SCHEMA, Database, initialize_search, insert_message
from backend.rhythm_engine import SHANGHAI

# The supplied environment includes httpx. Starlette still supports it for TestClient.
with warnings.catch_warnings():
    warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated",
                            category=StarletteDeprecationWarning)
    from fastapi.testclient import TestClient
    from starlette.testclient import WebSocketDenialResponse

PASSWORD = "Agora test password 123"
SESSION = "agora_session"
ORIGIN = "https://agora.example.com:8443"
RP_ID = "agora.example.com"


@pytest.fixture
def paths(monkeypatch):
    with TemporaryDirectory(dir=Path(__file__).parent) as directory:
        root = Path(directory)
        db, uploads, static = root / "agora.db", root / "uploads", root / "dist"
        monkeypatch.setenv("AGORA_DB_PATH", str(db))
        monkeypatch.setenv("AGORA_UPLOAD_DIR", str(uploads))
        monkeypatch.setenv("AGORA_MEMORY_ROOT", str(root / "memory"))
        monkeypatch.setenv("AGORA_SHARED_ROOT", str(root / "shared"))
        monkeypatch.setenv("AGORA_TOKEN_DIR", str(root / "tokens"))
        monkeypatch.setenv("AGORA_LEGACY_DB_PATH", str(root / "legacy.db"))
        monkeypatch.delenv("AGORA_NTFY_TOKEN", raising=False)
        monkeypatch.delenv("AGORA_NTFY_INTERNAL_URL", raising=False)
        monkeypatch.setenv("AGORA_QQ_BRIDGE_URL", "")
        monkeypatch.setenv("AGORA_WECHAT_BRIDGE_URL", "")
        monkeypatch.setenv("AGORA_SANDBOX_STEP_MS", "90")
        monkeypatch.setenv("AGORA_QUOTA_BG", "0")
        monkeypatch.setenv("AGORA_HERMES_HOME", str(root / "unused-hermes"))
        monkeypatch.setenv("AGORA_HERMES_BIN", str(root / "unused-hermes" / "hermes"))
        yield db, uploads, static


@pytest.fixture
def client(paths):
    with TestClient(create_app(frontend_dist=paths[2]), base_url="http://localhost") as client:
        yield client


def setup(client, headers=None):
    response = client.post("/api/auth/setup", json={"username": "WinXP", "password": PASSWORD}, headers=headers)
    assert response.status_code == 200, response.text
    return response


@pytest.fixture
def boss(client):
    setup(client)
    return client


def channels(client):
    return {item["slug"]: item for item in client.get("/api/channels").json()}


def topic(client, channel_id, title="Acceptance", content="Please check the release.", **extra):
    response = client.post(f"/api/channels/{channel_id}/topics", json={"title": title, "content": content, **extra})
    assert response.status_code == 201, response.text
    return response.json()


def detail(client, topic_id):
    response = client.get(f"/api/topics/{topic_id}")
    assert response.status_code == 200, response.text
    return response.json()


def agents(client):
    return {agent["id"]: agent for agent in client.get("/api/agents").json()}


def wait_for(check):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.015)
    pytest.fail("Expected condition was never observed")


def agent_messages(client, topic_id, agent_id=None):
    return [item for item in detail(client, topic_id)["messages"]
            if item["sender_type"] == "agent" and (agent_id is None or item["sender_id"] == agent_id)]


def finished_message(client, topic_id, agent_id):
    messages = agent_messages(client, topic_id, agent_id)
    return messages[-1] if messages and messages[-1]["status"] != "streaming" else None


def receive_until(socket, event_type, predicate=lambda payload: True):
    for _ in range(50):
        event = socket.receive_json()
        assert set(event) == {"type", "payload"}
        assert event["type"] != "ping", f"Timed out waiting for {event_type}"
        if event["type"] == event_type and predicate(event["payload"]):
            return event["payload"]
    pytest.fail(f"Did not receive {event_type}")


def test_auth_setup_login_logout(client, paths):
    assert client.get("/api/health").json() == {"ok": True, "app": "Agora"}
    assert client.get("/api/auth/status").json() == {
        "initialized": False, "authenticated": False, "username": None, "passkeys_count": 0, "app_name": "Agora",
    }
    for method, path in [
        ("GET", "/api/system/state"), ("GET", "/api/channels"), ("POST", "/api/auth/logout"),
        ("POST", "/api/auth/passkey/register/options"), ("DELETE", "/api/auth/passkeys/x"),
        ("POST", "/api/uploads"), ("POST", "/api/decisions"), ("GET", "/api/missing"),
    ]:
        response = client.request(method, path)
        assert response.status_code == 401
        assert response.json() == {"detail": "Unauthorized"}
    assert client.post("/api/auth/setup", json={"username": "WinXP", "password": "short"}).status_code == 422

    response = setup(client)
    assert response.json() == {"initialized": True, "authenticated": True, "username": "WinXP",
                               "passkeys_count": 0, "app_name": "Agora"}
    header = response.headers["set-cookie"].lower()
    assert "httponly" in header and "samesite=lax" in header and "secure" not in header
    assert client.post("/api/auth/setup", json={"username": "Other", "password": PASSWORD}).status_code == 409
    token = client.cookies[SESSION]
    with sqlite3.connect(paths[0]) as conn:
        token_hash, = conn.execute("SELECT token_hash FROM sessions").fetchone()
        digest, salt = conn.execute("SELECT password_hash, password_salt FROM users").fetchone()
        assert token_hash == hashlib.sha256(token.encode()).hexdigest()
        assert digest == hashlib.pbkdf2_hmac("sha256", PASSWORD.encode(), bytes.fromhex(salt), 600_000).hex()

    assert client.post("/api/auth/logout").json() == {"ok": True}
    assert SESSION not in client.cookies
    assert client.get("/api/auth/status").json()["authenticated"] is False
    assert client.get("/api/channels", headers={"Cookie": f"{SESSION}={token}"}).status_code == 401
    login = client.post("/api/auth/login", json={"password": PASSWORD}, headers={"X-Forwarded-Proto": "https"})
    assert login.json()["authenticated"] is True
    assert "Secure" in login.headers["set-cookie"]
    with sqlite3.connect(paths[0]) as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone() == (1,)


def test_login_rate_limit_per_ip_and_expiry(boss, monkeypatch):
    elapsed = [0.0]
    real_monotonic = time.monotonic
    monkeypatch.setattr(auth_module, "time", SimpleNamespace(
        time=time.time, monotonic=lambda: real_monotonic() + elapsed[0],
    ))
    for _ in range(5):
        assert boss.post("/api/auth/login", json={"password": "incorrect"}).status_code == 401
    blocked = boss.post("/api/auth/login", json={"password": PASSWORD}, headers={"X-Forwarded-For": "198.51.100.1"})
    assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) > 0
    other = TestClient(boss.app, base_url="http://localhost", client=("192.0.2.2", 12345))
    assert other.post("/api/auth/login", json={"password": PASSWORD}).status_code == 200
    elapsed[0] = 301
    assert boss.post("/api/auth/login", json={"password": PASSWORD}).status_code == 200


def client_data(operation, challenge, origin=ORIGIN):
    return json.dumps({"type": f"webauthn.{operation}", "challenge": challenge, "origin": origin}).encode()


class SoftwarePasskey:
    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.raw_id = bytes(range(32))
        self.id = bytes_to_base64url(self.raw_id)
        self.rp_hash = hashlib.sha256(RP_ID.encode()).digest()

    def credential(self, **response):
        return {"id": self.id, "rawId": self.id, "type": "public-key",
                "response": {key: bytes_to_base64url(value) for key, value in response.items()}}

    def registration(self, challenge, origin=ORIGIN):
        public = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: public.x.to_bytes(32), -3: public.y.to_bytes(32)})
        auth_data = self.rp_hash + b"\x45" + bytes(4) + bytes(16) + len(self.raw_id).to_bytes(2) + self.raw_id + cose
        attestation = cbor2.dumps({"fmt": "none", "authData": auth_data, "attStmt": {}})
        return self.credential(clientDataJSON=client_data("create", challenge, origin), attestationObject=attestation)

    def assertion(self, challenge, counter):
        data = client_data("get", challenge)
        auth_data = self.rp_hash + b"\x05" + counter.to_bytes(4)
        signature = self.key.sign(auth_data + hashlib.sha256(data).digest(), ec.ECDSA(hashes.SHA256()))
        return self.credential(clientDataJSON=data, authenticatorData=auth_data, signature=signature)


def test_passkey_options_locally_and_through_proxy(boss):
    local = boss.post("/api/auth/passkey/register/options", headers={"Origin": "http://localhost:5173"}).json()
    assert local["rp"] == {"id": "localhost", "name": "Agora"}
    assert local["user"]["name"] == "WinXP"
    assert local["challenge"] and local["pubKeyCredParams"] and local["excludeCredentials"] == []
    assert local["authenticatorSelection"]["userVerification"] == "required"

    opts = boss.post("/api/auth/passkey/login/options", headers={
        "X-Forwarded-Host": f"{RP_ID}:8443", "X-Forwarded-Proto": "https",
    })
    assert opts.status_code == 200
    assert opts.json()["rpId"] == RP_ID and opts.json()["challenge"] != local["challenge"]
    assert opts.json()["allowCredentials"] == []
    assert "Secure" in opts.headers["set-cookie"]


def test_passkey_registration_login_counter_replay_and_removal(client):
    proxy = TestClient(client.app, base_url=ORIGIN)
    setup(proxy)
    key = SoftwarePasskey()
    options = proxy.post("/api/auth/passkey/register/options").json()
    verify_url = "/api/auth/passkey/register/verify"
    wrong = key.registration(options["challenge"], "https://wrong.example")
    assert proxy.post(verify_url, json={"credential": wrong}).status_code == 400
    spent = key.registration(options["challenge"])
    assert proxy.post(verify_url, json={"credential": spent}).status_code == 400

    options = proxy.post("/api/auth/passkey/register/options").json()
    response = proxy.post(verify_url, json={"credential": key.registration(options["challenge"]), "label": "Z Fold7"})
    assert response.json() == {"ok": True, "id": key.id}
    listing, = proxy.get("/api/auth/passkeys").json()
    assert listing["label"] == "Z Fold7" and listing["last_used_at"] is None
    assert proxy.post("/api/auth/passkey/register/options").json()["excludeCredentials"][0]["id"] == key.id
    assert proxy.post("/api/auth/logout").status_code == 200

    login_url = "/api/auth/passkey/login/verify"
    options_url = "/api/auth/passkey/login/options"
    options = proxy.post(options_url).json()
    assert options["allowCredentials"] == [{"id": key.id, "type": "public-key"}]
    outcome = proxy.post(login_url, json={"credential": key.assertion(options["challenge"], 1)})
    assert outcome.status_code == 200, outcome.text
    assert outcome.json()["passkeys_count"] == 1 and outcome.json()["authenticated"]
    assert proxy.get("/api/auth/passkeys").json()[0]["last_used_at"] > listing["created_at"]
    options = proxy.post(options_url).json()
    assert proxy.post(login_url, json={"credential": key.assertion(options["challenge"], 1)}).status_code == 401
    assert proxy.delete(f"/api/auth/passkeys/{key.id}").json() == {"ok": True}
    assert proxy.get("/api/auth/passkeys").json() == []


def test_seed_schema_and_forum_mutations(boss, paths):
    channel_map = channels(boss)
    assert set(channel_map) == {
        "hq-general", "aidnd-product", "team-sync", "infra-ops", "dm-master", "dm-gemini", "dm-gpt",
        "agent-dm-gemini-gpt", "dm-gpt-agora",
    }
    assert channel_map["team-sync"]["kind"] == "quiet_sync"
    assert channel_map["dm-gpt"]["dm_agent_id"] == "gpt"
    assert channel_map["hq-general"]["name"] == "公司大厅" and channel_map["hq-general"]["kind"] == "group"
    seeded = agents(boss)
    assert set(seeded) == {"master", "gemini", "gpt", "gpt-agora"}
    assert seeded["master"]["model"] == "gemini-4-neon-high" and seeded["master"]["runtime_mode"] == "host"
    assert seeded["gemini"]["container_name"] == "pc-gemini" and seeded["gpt"]["provider"] == "codex"
    welcome, = boss.get(f"/api/channels/{channel_map['hq-general']['id']}/topics").json()
    assert welcome["title"] == "Welcome to Agora" and welcome["participants"] == ["master"]
    assert detail(boss, welcome["id"])["messages"][0]["sender_name"] == "Agora"
    assert boss.get("/api/decisions").json()[0]["status"] == "pending"

    with sqlite3.connect(paths[0]) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"users", "passkeys", "sessions", "agents", "channels", "topics", "messages",
                "messages_fts", "decisions", "settings"} <= tables
    channel_body = {"slug": "release", "name": "Release", "description": "Release discussion", "kind": "quiet_sync"}
    response = boss.post("/api/channels", json=channel_body)
    assert response.status_code == 201
    channel = response.json()
    assert all(channel[key] == value for key, value in channel_body.items())
    assert channel["topic_count"] == 0 and channel["archived"] is False and channel["unread_count"] == 0
    assert boss.post("/api/channels", json=channel_body).status_code == 409
    first = topic(boss, channel["id"], title="A first topic")
    second = topic(boss, channel["id"], title="A second topic")
    first_id, second_id = first["topic"]["id"], second["topic"]["id"]
    path = f"/api/channels/{channel['id']}/topics"
    assert [item["id"] for item in boss.get(path).json()] == [second_id, first_id]
    response = boss.post(f"/api/topics/{first_id}/messages", json={"content": "A new reply"})
    assert response.status_code == 201 and response.json()["sender_name"] == "WinXP"
    assert response.json()["traces"] == [] and response.json()["status"] == "done"
    assert [item["id"] for item in boss.get(path).json()] == [first_id, second_id]
    revised = boss.patch(f"/api/topics/{first_id}", json={"title": "Revised", "status": "resolved"}).json()
    assert revised["status"] == "resolved" and revised["message_count"] == 2
    assert revised["last_message_preview"] == "A new reply"
    assert detail(boss, first_id)["channel"]["topic_count"] == 2
    assert boss.get("/api/topics/9999").status_code == 404
    assert boss.post(f"/api/topics/{first_id}/messages", json={"content": "  "}).status_code == 422


def test_search_matches_titles_cjk_and_tracks_database_changes(boss, paths):
    channel_map = channels(boss)
    channel = channel_map["team-sync"]["id"]
    created = topic(boss, channel, title="Nightingale review", content="Ping the observability team. 检查基础设施状态。")
    message_id = created["message"]["id"]
    topic(boss, channel_map["hq-general"]["id"], content="observability outside target channel")

    def search(q, scope=channel):
        response = boss.get("/api/search", params={"q": q, "channel_id": scope})
        assert response.status_code == 200, response.text
        return response.json()["results"]

    hit, = search("obser")
    assert hit["message_id"] == message_id and hit["channel_id"] == channel
    assert "observability" in hit["snippet"] and hit["sender_name"] == "WinXP"
    assert search("Nightingale")[0]["topic_id"] == created["topic"]["id"]
    assert search("基础设施")[0]["message_id"] == search("设施")[0]["message_id"] == message_id
    assert search('" OR * ^') == []

    with sqlite3.connect(paths[0]) as conn:
        conn.execute("UPDATE messages SET content_md = 'telemetry backfill' WHERE id = ?", (message_id,))
    assert search("obser") == [] and search("telemetry")[0]["message_id"] == message_id
    boss.patch(f"/api/topics/{created['topic']['id']}", json={"title": "Heron review"})
    assert search("Nightingale") == [] and search("Heron")[0]["message_id"] == message_id
    with sqlite3.connect(paths[0]) as conn:
        conn.execute("DELETE FROM messages WHERE id = ?", (message_id,))
    assert search("telemetry") == []


def test_file_upload_size_content_and_traversal(boss, paths):
    data = b"\x89PNG\r\n\x1a\nexample"
    response = boss.post("/api/uploads", files={"file": ("图.png", data, "image/png")})
    assert response.status_code == 201, response.text
    uploaded = response.json()
    assert uploaded["name"] == "图.png" and uploaded["size"] == len(data) and uploaded["mime"] == "image/png"
    retrieved = boss.get(uploaded["url"])
    assert retrieved.content == data and retrieved.headers["content-type"] == "image/png"
    assert retrieved.headers["content-disposition"].startswith("inline")
    assert retrieved.headers["x-content-type-options"] == "nosniff"
    created = topic(boss, channels(boss)["team-sync"]["id"], content="", attachments=[uploaded])
    assert detail(boss, created["topic"]["id"])["messages"][0]["attachments"] == [uploaded]

    bad_name = boss.post("/api/uploads", files={"file": ("../outside.txt", b"x", "text/plain")})
    assert bad_name.status_code == 400
    for path in ("/api/uploads/%2e%2e%2fagora.db", "/api/uploads/a%2fb.png",
                 "/api/uploads/a%5c..%5cagora.db", "/api/uploads/%00"):
        assert boss.get(path).status_code == 404
    response = boss.post("/api/uploads", files={"file": ("page.html", b"<script></script>", "text/html")})
    assert response.status_code == 201
    downloaded = boss.get(response.json()["url"])
    assert downloaded.headers["content-disposition"].startswith("attachment")
    assert downloaded.headers["content-type"] == "application/octet-stream"

    response = boss.post("/api/uploads", files={"file": ("limit.bin", b"a" * MAX_UPLOAD_SIZE)})
    assert response.status_code == 201 and response.json()["size"] == MAX_UPLOAD_SIZE
    response = boss.post("/api/uploads", files={"file": ("oversize.bin", b"a" * (MAX_UPLOAD_SIZE + 1))})
    assert response.status_code == 413
    assert len(list(paths[1].iterdir())) == 3


def hire(client, **extra):
    return client.post("/api/agents", json={
        "id": "reviewer", "name": "Local_QA_Reviewer", "role_title": "QA", "provider": "local",
        "persona": "Review release criteria.", **extra,
    })


def test_hire_patch_dm_and_agent_bearer_scope(boss, paths):
    response = hire(boss)
    assert response.status_code == 201, response.text
    hired = response.json()
    assert hired["status"] == "idle" and hired["enabled"]
    assert hire(boss).status_code == 409
    auto = hire(boss, id=None, name="Local_QA_Security-Reviewer")
    assert auto.status_code == 201 and auto.json()["id"] == "local_qa_security-reviewer"
    with sqlite3.connect(paths[0]) as conn:
        hash_value, = conn.execute("SELECT api_token_hash FROM agents WHERE id = 'reviewer'").fetchone()
        assert hash_value == hashlib.sha256(hired["api_token"].encode()).hexdigest()
    assert "api_token" not in agents(boss)["reviewer"] and "api_token_hash" not in agents(boss)["reviewer"]
    edited = boss.patch("/api/agents/reviewer", json={"role_title": "Release QA", "model": "local-test"}).json()
    assert edited["role_title"] == "Release QA" and edited["model"] == "local-test"
    dm = channels(boss)["dm-reviewer"]
    assert dm["kind"] == "dm" and dm["dm_agent_id"] == "reviewer"
    created = topic(boss, dm["id"])
    topic_id = created["topic"]["id"]
    assert wait_for(lambda: finished_message(boss, topic_id, "reviewer"))["status"] == "done"

    token_client = TestClient(boss.app, headers={"Authorization": f"Bearer {hired['api_token']}"})
    decision = {"topic_id": topic_id, "title": "Release QA gate", "summary_md": "Review checklist"}
    assert token_client.get("/api/channels").status_code == 401
    assert token_client.post("/api/decisions", json={**decision, "agent_id": "master"}).status_code == 403
    assert token_client.post("/api/decisions", json=decision).status_code == 403
    assert boss.patch("/api/agents/reviewer", json={"can_submit_decision": True}).status_code == 200
    response = token_client.post("/api/decisions", json=decision)
    assert response.status_code == 201 and response.json()["agent_id"] == "reviewer"
    assert boss.patch("/api/agents/reviewer", json={"enabled": False}).json()["enabled"] is False
    assert token_client.post("/api/decisions", json=decision).status_code == 401
    assert boss.patch("/api/agents/absent", json={"enabled": False}).status_code == 404


def test_websocket_sandbox_streaming_and_steering(boss):
    channel = channels(boss)["hq-general"]["id"]
    with boss.websocket_connect("ws://localhost/ws") as socket:
        socket.send_json({"type": "pong"})
        created = topic(boss, channel, content="Check our rollout", mentions=["master"])
        topic_id = created["topic"]["id"]
        assert receive_until(socket, "topic.created")["id"] == topic_id
        working = receive_until(socket, "agent.status", lambda item: item["status"] == "working")
        assert working["agent_id"] == "master" and working["active_topic_id"] == topic_id and working["started_at"]
        stream = receive_until(socket, "message.created", lambda item: item["status"] == "streaming")
        trace = receive_until(socket, "agent.trace")
        assert trace["message_id"] == stream["id"] and trace["trace"]["kind"] == "step"

        response = boss.post(f"/api/topics/{topic_id}/messages", json={
            "content": "Focus on the rollback checklist", "mentions": ["master"], "steer": True,
        })
        assert response.status_code == 201
        steer = boss.post("/api/agents/master/steer", json={"topic_id": topic_id, "content": "Include a GPU check"})
        assert steer.json() == {"ok": True, "steered": True}
        done = receive_until(socket, "message.updated", lambda item: item["id"] == stream["id"])
        assert done["status"] == "done" and done["duration_ms"] > 0
        assert "rollback checklist" in done["content_md"] and "GPU check" in done["content_md"]
        assert [item["kind"] for item in done["traces"]].count("step") == 3
        assert [item["kind"] for item in done["traces"]].count("steer") == 2
        assert receive_until(socket, "agent.status", lambda item: item["status"] == "idle")["active_topic_id"] is None
        assert agent_messages(boss, topic_id) == [done]

        thread = threading.Thread(target=boss.app.state.hub.publish, args=("ping", {"thread": True}))
        thread.start()
        thread.join()
        for _ in range(10):
            event = socket.receive_json()
            if event["type"] == "ping":
                assert event["payload"] == {"thread": True}
                break
        else:
            pytest.fail("Thread-published event was not received")


def test_websocket_rejects_missing_revoked_and_invalid_session(client):
    for headers in ({}, {"Cookie": "agora_session=invalid"}):
        with client.websocket_connect("ws://localhost/ws", headers=headers) as socket:
            with pytest.raises(WebSocketDisconnect) as rejected:
                socket.receive_json()
            assert rejected.value.code == 4401
    setup(client)
    with client.websocket_connect("ws://localhost/ws") as socket:
        channel = client.post("/api/channels", json={"slug": "socket-check", "name": "Socket Check"})
        assert receive_until(socket, "channel.created") == channel.json()
        assert client.post("/api/auth/logout").status_code == 200
        with pytest.raises(WebSocketDisconnect) as rejected:
            socket.receive_json()
        assert rejected.value.code == 4401


def test_interrupt_defer_pause_and_resume(boss):
    channel = channels(boss)["infra-ops"]["id"]
    topic_id = topic(boss, channel, mentions=["master"])["topic"]["id"]
    assert agents(boss)["master"]["status"] == "working"
    assert boss.post("/api/agents/master/interrupt").json() == {"ok": True, "interrupted": True}
    assert agent_messages(boss, topic_id, "master")[0]["status"] == "interrupted"
    assert boss.post("/api/agents/master/interrupt").json() == {"ok": True, "interrupted": False}

    deferred = boss.post(f"/api/topics/{topic_id}/defer", json={"target_agent_id": "gpt", "note": "请核对接口"})
    assert deferred.status_code == 200
    assert "甩给 @Gpt_AIDND 处理" in deferred.json()["content_md"]
    assert wait_for(lambda: finished_message(boss, topic_id, "gpt"))["status"] == "done"

    with boss.websocket_connect("ws://localhost/ws") as socket:
        active = topic(boss, channel, mentions=["master", "gemini"])["topic"]["id"]
        assert boss.post("/api/system/pause", json={"paused": True}).json() == {"global_paused": True}
        event = receive_until(socket, "system.state")
        assert event == {"global_paused": True, "runtime_mode": "sandbox"}
        assert {item["status"] for item in agent_messages(boss, active)} == {"interrupted"}
        blocked = topic(boss, channel, mentions=["master"])["topic"]["id"]
        assert agent_messages(boss, blocked) == []
        assert boss.post("/api/agents/master/steer", json={"topic_id": blocked, "content": "Blocked"}).status_code == 409

        assert boss.post("/api/system/pause", json={"paused": False}).json() == {"global_paused": False}
        response = boss.post(f"/api/topics/{blocked}/messages", json={"content": "Use default routing"})
        assert response.status_code == 201
        assert wait_for(lambda: finished_message(boss, blocked, "master"))["status"] == "done"
        assert agent_messages(boss, active)[0]["status"] == "interrupted"


def test_inline_mentions_and_idle_steer_queue(boss):
    channel = channels(boss)["team-sync"]["id"]
    first = topic(boss, channel, content="Please review @Gemini_AIDND.")["topic"]["id"]
    second = topic(boss, channel)["topic"]["id"]
    assert agents(boss)["gemini"]["active_topic_id"] == first
    assert boss.post(f"/api/topics/{first}/messages", json={
        "content": "Please review the rollout", "steer": True,
    }).status_code == 201
    queued = boss.post("/api/agents/gemini/steer", json={"topic_id": second, "content": "Handle after the review"})
    assert queued.json() == {"ok": True, "steered": False}
    assert agent_messages(boss, second) == []
    assert "review the rollout" in wait_for(lambda: finished_message(boss, first, "gemini"))["content_md"]
    assert "Handle after the review" in wait_for(lambda: finished_message(boss, second, "gemini"))["content_md"]
    idle = boss.post("/api/agents/gpt/steer", json={"topic_id": second, "content": "Start while idle"})
    assert idle.status_code == 200
    assert "Start while idle" in wait_for(lambda: finished_message(boss, second, "gpt"))["content_md"]


@pytest.mark.parametrize(("action", "status", "target"), [
    ("approve", "approved", "master"), ("reject", "rejected", "master"), ("defer", "deferred", "gpt"),
])
def test_decision_resolve_broadcast_and_dispatch(boss, action, status, target):
    channel = channels(boss)["team-sync"]["id"]
    topic_id = topic(boss, channel)["topic"]["id"]
    with boss.websocket_connect("ws://localhost/ws") as socket:
        response = boss.post("/api/decisions", json={
            "topic_id": topic_id, "agent_id": "master", "title": "Publish release", "summary_md": "**Ready**",
            "artifacts": [], "preview_url": "",
        })
        assert response.status_code == 201
        pending = response.json()
        assert pending["channel_id"] == channel and pending["agent_name"] == "Agora"
        assert receive_until(socket, "decision.created") == pending
        path = f"/api/decisions/{pending['id']}/resolve"
        body = {"action": action, "note": "My decision"}
        if action == "defer":
            assert boss.post(path, json=body).status_code == 422
            body["defer_to_agent_id"] = target
        resolved = boss.post(path, json=body).json()
        assert resolved["status"] == status and resolved["resolved_at"] > pending["created_at"]
        assert resolved["boss_note"] == body["note"]
        assert resolved["deferred_to_agent_id"] == (target if action == "defer" else None)
        assert receive_until(socket, "decision.updated") == resolved
        system = receive_until(socket, "message.created", lambda item: item["sender_type"] == "system")
        assert "My decision" in system["content_md"] and system["topic_id"] == topic_id
        assert receive_until(socket, "agent.status", lambda item: item["status"] == "working")["agent_id"] == target
        assert boss.post(path, json=body).status_code == 409
    assert pending["id"] not in {item["id"] for item in boss.get("/api/decisions?status=pending").json()}
    assert resolved in boss.get("/api/decisions?status=all").json()


def test_system_host_stats_cache_and_static_spa(boss, paths, monkeypatch):
    calls = []

    def command_output(args):
        calls.append(args)
        return "pc-gemini\tUp 5 minutes" if args[0] == "docker" else "4090 available"

    monkeypatch.setattr(runtime_manager, "command_output", command_output)
    expected = {"app_name": "Agora", "frontend_build": "dev", "global_paused": False, "runtime_mode": "sandbox", "host_stats": {
        "containers": [{"name": "pc-gemini", "status": "Up 5 minutes"}],
        "gpu": {"available": True, "summary": "4090 available"},
    }}
    assert boss.get("/api/system/state").json() == boss.get("/api/system/state").json() == expected
    assert sorted(calls) == [["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"], ["gpu-lease", "status"]]

    dist = paths[2]
    assert boss.get("/").status_code == 404
    dist.mkdir()
    (dist / "index.html").write_text("<main>Agora test build</main>")
    (dist / "asset.js").write_text("export {};")
    (dist / "agora-icon.svg").write_text("<svg/>")
    for method in (boss.get, boss.head):
        icon = method("/agora-icon.svg")
        assert icon.status_code == 200 and icon.headers["cache-control"] == "public, max-age=86400"
    assert boss.get("/").headers["cache-control"] == "no-cache"
    assert boss.get("/forum/topic/42").text == boss.get("/").text == "<main>Agora test build</main>"
    assert boss.get("/asset.js").text == "export {};"
    assert boss.head("/asset.js").status_code == 200
    assert boss.get("/api/does-not-exist").status_code == 404
    assert boss.get("/ws/fallback").status_code == 404
    assert "CREATE TABLE" not in boss.get("/%2e%2e%2fagora.db").text
    assert boss.get("/%00").status_code == 404


def test_restart_preserves_data_and_recovers_orphaned_turn(paths):
    db_path, _, static = paths
    with TestClient(create_app(frontend_dist=static), base_url="http://localhost") as first:
        setup(first)
        session = first.cookies[SESSION]
        channel = channels(first)["team-sync"]["id"]
        topic_id = topic(first, channel)["topic"]["id"]
        first.post("/api/system/pause", json={"paused": True})
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE agents SET status = 'working', current_task = 'stale', active_topic_id = ? WHERE id = 'master'",
                     (topic_id,))
        conn.execute("""
            INSERT INTO messages (topic_id, sender_type, sender_id, sender_name, sender_color, content_md, status, created_at)
            VALUES (?, 'agent', 'master', 'Agora', '#6366f1', '', 'streaming', ?)
        """, (topic_id, time.time()))
    with TestClient(create_app(frontend_dist=static), base_url="http://localhost", cookies={SESSION: session}) as resumed:
        assert resumed.get("/api/auth/status").json()["authenticated"]
        assert resumed.app.state.runtime.paused
        assert agents(resumed)["master"]["status"] == "idle"
        assert agent_messages(resumed, topic_id)[0]["status"] == "interrupted"
        assert len(channels(resumed)) == 9
        assert len(resumed.get("/api/decisions").json()) == 1


@pytest.mark.parametrize("agent_id", ["master", "gpt"])
def test_live_adapter_progress_steer_interrupt_and_health(boss, monkeypatch, agent_id):
    instances = []
    health_checks = []

    class FakeRuntime:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self._state_lock = threading.Lock()
            self.ready = threading.Event()
            self.stop = threading.Event()
            self.notes = []
            self.params = None
            self.interrupted = False
            instances.append(self)

        def run_turn(self, **params):
            self.params = params
            if "host_home" in self.kwargs:
                self._send_raw({"method": "session/prompt", "id": 1, "params": {"sessionId": params["session_id"]}})
            else:
                self._send_raw({"method": "turn/start", "id": 1, "params": {"threadId": params["session_id"]}})
            self.ready.set()
            params["on_progress"]("Native progress")
            self.stop.wait(timeout=2)
            self.ready.clear()
            return True, "Native answer", "agora-native-session", 0.1, False

        def _send_raw(self, message):
            pass

        def is_turn_active(self):
            return self.ready.is_set()

        def steer(self, note):
            self.notes.append(note)
            if "finish" in note:
                self.stop.set()
            return True

        def interrupt(self):
            self.interrupted = True
            self.stop.set()
            return True

        def close(self):
            self.stop.set()

    def inspect(answer):
        health_checks.append(answer)
        return SimpleNamespace(healthy=True, severity="ok")

    def module(name):
        if name == "live_runtimes":
            return SimpleNamespace(AgyAcpRuntime=FakeRuntime, CodexAppServerRuntime=FakeRuntime)
        return SimpleNamespace(
            inspect_response_text=inspect,
            inspect_native_session=lambda *_: {"verdict": {"severity": "ok"}},
        )

    monkeypatch.setattr(runtime_manager, "load_bridge_module", module)
    assert boss.post("/api/system/runtime-mode", json={"mode": "live"}).json() == {"runtime_mode": "live"}
    memory_text = "交付前核对无障碍和回滚步骤。"
    assert boss.put(f"/api/agents/{agent_id}/memory/MEMORY.md", json={"content": memory_text}).status_code == 200
    channel = channels(boss)["team-sync"]["id"]
    with boss.websocket_connect("ws://localhost/ws") as socket:
        first = topic(boss, channel, content="Original requirement for the native runtime")
        topic_id = first["topic"]["id"]
        response = boss.post(f"/api/topics/{topic_id}/messages", json={
            "content": "Please verify this", "reply_to_message_id": first["message"]["id"], "mentions": [agent_id],
        })
        assert response.status_code == 201
        assert receive_until(socket, "agent.trace")["trace"]["text"] == "Native progress"
        assert memory_text in instances[0].params["prompt"]
        assert "[回复 WinXP: Original requirement for the native runtime]" in instances[0].params["prompt"]
        response = boss.post(f"/api/agents/{agent_id}/steer", json={"topic_id": topic_id, "content": "Please finish"})
        assert response.json()["steered"]
        assert receive_until(socket, "message.updated")["content_md"] == "Native answer"
        assert "Please finish" in instances[0].notes[0]
        assert health_checks == ["Native answer"]
        assert agents(boss)[agent_id]["session_id"] == "agora-native-session"

        second = topic(boss, channel, mentions=[agent_id])["topic"]["id"]
        assert receive_until(socket, "agent.trace", lambda event: event["topic_id"] == second)["trace"]["text"]
        assert instances[1].params["session_id"] == "agora-native-session"
        assert boss.post(f"/api/agents/{agent_id}/interrupt").json()["interrupted"]
        assert receive_until(socket, "message.updated", lambda item: item["topic_id"] == second)["status"] == "interrupted"
        wait_for(lambda: instances[1].interrupted)
    assert boss.post("/api/system/runtime-mode", json={"mode": "sandbox"}).json() == {"runtime_mode": "sandbox"}


def test_living_memory_seed_edit_share_and_reject_traversal(boss, paths):
    root = paths[0].parent / "memory"
    (root / "master").mkdir(parents=True)
    (root / "master" / "SOUL.md").write_text("# 已有职责\n", encoding="utf-8")

    master = boss.get("/api/agents/master/memory")
    assert master.status_code == 200
    files = {info["name"]: info for info in master.json()["files"]}
    assert master.json()["agent_id"] == "master"
    assert set(files) == {"SOUL.md", "BOSS_TASTE.md", "MEMORY.md", "DECISIONS.md"}
    assert files["SOUL.md"]["content"] == "# 已有职责\n"
    assert "决策" in files["DECISIONS.md"]["content"]
    assert files["BOSS_TASTE.md"]["scope"] == "company" and files["MEMORY.md"]["scope"] == "agent"
    assert files["MEMORY.md"]["updated_at"] > 0

    preference = "# 老板偏好\n- 按验收顺序报告。\n"
    updated = boss.put("/api/agents/master/memory/BOSS_TASTE.md", json={"content": preference})
    assert updated.json()["name"] == "BOSS_TASTE.md" and updated.json()["ok"]
    assert (root / "_company" / "BOSS_TASTE.md").read_text() == preference
    gemini = boss.get("/api/agents/gemini/memory").json()
    assert next(file["content"] for file in gemini["files"] if file["scope"] == "company") == preference
    assert boss.put("/api/agents/gemini/memory/MEMORY.md", json={"content": "Private notes"}).status_code == 200
    assert (root / "gemini" / "MEMORY.md").read_text() == "Private notes"
    assert (root / "master" / "MEMORY.md").read_text() != "Private notes"

    for file in ("README.md", "%2e%2e%2fSOUL.md", "x%5cSOUL.md", "MEMORY.md%00"):
        assert boss.put(f"/api/agents/gemini/memory/{file}", json={"content": "injected"}).status_code == 404
    assert boss.get("/api/agents/missing/memory").status_code == 404
    target = root / "gemini" / "MEMORY.md"
    target.unlink()
    target.symlink_to(root / "master" / "MEMORY.md")
    assert boss.put("/api/agents/gemini/memory/MEMORY.md", json={"content": "injected"}).status_code == 404
    assert "injected" not in target.read_text()


def test_rhythms_crud_run_and_pause(boss):
    channel_map = channels(boss)
    seeded = boss.get("/api/rhythms").json()
    assert [(row["kind"], row["daily_time_cst"], row["participants"], row["enabled"]) for row in seeded] == [
        ("one_on_one", "09:30", ["gemini", "gpt"], False),
        ("meta_review", "21:00", ["master"], False),
    ]
    review = seeded[1]
    assert review["target_channel_id"] == channel_map["dm-master"]["id"]
    run = boss.post(f"/api/rhythms/{review['id']}/run")
    assert run.status_code == 200 and run.json()["ok"]
    review_topic = run.json()["topic_id"]
    assert detail(boss, review_topic)["channel"]["dm_agent_id"] == "master"
    assert wait_for(lambda: finished_message(boss, review_topic, "master"))["status"] == "done"

    body = {
        "name": "Release check", "kind": "heartbeat", "schedule_type": "interval", "interval_minutes": 30,
        "participants": ["gpt", "gemini"], "target_channel_id": channel_map["team-sync"]["id"],
        "prompt_template": "Check the release queue.",
    }
    assert boss.post("/api/rhythms", json={**body, "participants": ["missing"]}).status_code == 422
    created = boss.post("/api/rhythms", json=body)
    assert created.status_code == 201
    rhythm = created.json()
    assert rhythm["last_run_at"] is None and rhythm["last_topic_id"] is None and not rhythm["enabled"]
    path = f"/api/rhythms/{rhythm['id']}"
    assert boss.patch(path, json={"schedule_type": "daily"}).status_code == 422
    revised = boss.patch(path, json={"schedule_type": "daily", "daily_time_cst": "06:30", "interval_minutes": None})
    assert revised.status_code == 200 and revised.json()["interval_minutes"] is None
    boss.post("/api/system/pause", json={"paused": True})
    assert boss.post(f"{path}/run").status_code == 409
    boss.post("/api/system/pause", json={"paused": False})
    run = boss.post(f"{path}/run").json()
    assert run["ok"] is True
    thread = detail(boss, run["topic_id"])
    assert thread["channel"]["id"] == body["target_channel_id"]
    assert thread["messages"][0]["sender_type"] == "system"
    assert body["prompt_template"] in thread["messages"][0]["content_md"]
    assert wait_for(lambda: finished_message(boss, run["topic_id"], "gpt"))["status"] == "done"
    row = next(item for item in boss.get("/api/rhythms").json() if item["id"] == rhythm["id"])
    assert row["last_topic_id"] == run["topic_id"] and row["last_run_at"] > 0
    # Heartbeats keep their conversation even when configured with a daily clock.
    assert boss.post(f"{path}/run").json()["topic_id"] == run["topic_id"]
    assert boss.delete(path).json() == {"ok": True}
    assert boss.post(f"{path}/run").status_code == 404


def test_migrate_milestone_one_database_and_preserve_tokens_on_restart(paths):
    with TestClient(create_app(frontend_dist=paths[2]), base_url="http://localhost") as first:
        setup(first)
        saved_session = first.cookies[SESSION]
        note = topic(first, channels(first)["team-sync"]["id"], content="Preserve this older Agora topic")
        hired = hire(first).json()["api_token"]

    with closing(sqlite3.connect(paths[0])) as db, db:
        db.execute("DROP TABLE rhythms")
        db.execute("DROP TABLE notification_logs")
        db.execute("DROP TABLE agent_dispatch_hops")
        db.execute("DELETE FROM settings WHERE key NOT IN ('seeded','runtime_mode','global_paused')")
        db.execute("UPDATE agents SET api_token_hash = NULL WHERE id IN ('master','gemini','gpt')")
    for agent_id in ("master", "gemini", "gpt"):
        (paths[0].parent / "tokens" / f"{agent_id}.token").unlink()

    def restarted():
        return TestClient(create_app(frontend_dist=paths[2]), base_url="http://localhost",
                          cookies={SESSION: saved_session})

    with restarted() as migrated:
        assert detail(migrated, note["topic"]["id"])["messages"][0]["content_md"] == "Preserve this older Agora topic"
        assert migrated.get("/api/notifications/logs").json() == []
        master = token_for(paths, "master")
        assert migrated.get("/api/agent/channels", headers=bearer(paths, "master")).status_code == 200
        assert migrated.get("/api/agent/channels", headers={"Authorization": f"Bearer {hired}"}).status_code == 200
        defaults = migrated.get("/api/rhythms").json()
        assert len(defaults) == 2 and all(not row["enabled"] for row in defaults)
        for row in defaults:
            assert migrated.delete(f"/api/rhythms/{row['id']}").status_code == 200

    with restarted() as migrated:
        assert migrated.get("/api/rhythms").json() == []
        assert token_for(paths, "master") == master


def test_rhythm_scheduler_due_intervals_shanghai_and_no_duplicates(boss):
    engine = boss.app.state.rhythms
    daily, _ = boss.get("/api/rhythms").json()
    boss.patch(f"/api/rhythms/{daily['id']}", json={"enabled": True})
    channel_id = channels(boss)["team-sync"]["id"]
    interval = boss.post("/api/rhythms", json={
        "name": "Interval check", "kind": "heartbeat", "schedule_type": "interval", "interval_minutes": 90,
        "participants": ["gpt"], "target_channel_id": channel_id, "enabled": True,
    }).json()

    def tick(hour, minute, day=12):
        instant = datetime(2026, 12, day, hour, minute, tzinfo=SHANGHAI).timestamp()
        boss.portal.call(engine.run_due, instant)
        return {row["id"]: row["last_topic_id"] for row in boss.get("/api/rhythms").json()}

    boss.post("/api/system/pause", json={"paused": True})
    assert tick(8, 30)[interval["id"]] is None
    boss.post("/api/system/pause", json={"paused": False})
    first = tick(8, 30)
    assert first[daily["id"]] is None and first[interval["id"]] is not None
    second = tick(9, 30)
    assert second[daily["id"]] is not None and second[interval["id"]] == first[interval["id"]]
    assert tick(9, 31) == second
    interval_topic = first[interval["id"]]
    def prompts():
        return [m for m in detail(boss, interval_topic)["messages"] if m["sender_type"] == "system"]

    assert len(prompts()) == 1
    third = tick(10, 0)
    assert third == second
    assert len(prompts()) == 2
    assert tick(10, 0) == third and len(prompts()) == 2
    assert tick(9, 31, day=13)[daily["id"]] != second[daily["id"]]


@pytest.mark.parametrize("schedule", [
    pytest.param({"schedule_type": "interval", "interval_minutes": 60}, id="hourly"),
    pytest.param({"schedule_type": "daily", "daily_time_cst": "21:00"}, id="daily"),
])
def test_meta_review_reuses_only_an_unarchived_topic_in_the_leads_dm(boss, monkeypatch, schedule):
    channel_map = channels(boss)
    created = boss.post("/api/rhythms", json={
        "name": "Team review", "kind": "meta_review", **schedule,
        "participants": ["master"], "target_channel_id": channel_map["team-sync"]["id"],
    })
    assert created.status_code == 201
    path = f"/api/rhythms/{created.json()['id']}"
    events, dispatches = [], []
    monkeypatch.setattr(boss.app.state.hub, "publish", lambda event, data: events.append(event))
    def dispatch(lead, topic_id, content, *, chain_id):
        dispatches.append((lead, topic_id, chain_id))

    monkeypatch.setattr(boss.app.state.runtime, "dispatch", dispatch)

    def run():
        events.clear()
        response = boss.post(f"{path}/run")
        assert response.status_code == 200, response.text
        return response.json()["topic_id"]

    original = run()
    assert events == ["topic.created", "message.created"]
    assert detail(boss, original)["channel"]["dm_agent_id"] == "master"
    assert boss.patch(f"/api/topics/{original}", json={"status": "resolved"}).status_code == 200
    assert run() == original
    assert events == ["message.created", "topic.updated"]
    messages = detail(boss, original)["messages"]
    assert dispatches == [("master", original, m["id"]) for m in messages]

    assert boss.patch(f"/api/topics/{original}", json={"status": "archived"}).status_code == 200
    replacement = run()
    assert replacement != original and events == ["topic.created", "message.created"]
    assert boss.patch(path, json={"participants": ["gpt"]}).status_code == 200
    moved = run()
    assert moved != replacement and detail(boss, moved)["channel"]["dm_agent_id"] == "gpt"
    assert run() == moved
    assert detail(boss, original)["messages"] == messages


def token_for(paths, agent_id):
    return (paths[0].parent / "tokens" / f"{agent_id}.token").read_text(encoding="utf-8").strip()


def bearer(paths, agent_id):
    return {"Authorization": f"Bearer {token_for(paths, agent_id)}"}


def test_agent_bearer_token_rotation_channels_read_post_dm_and_decision(boss, paths):
    assert boss.get("/api/agent/channels").status_code == 401
    credentials = {"Cookie": "", **bearer(paths, "master")}

    def as_agent(method, path, **kwargs):
        return boss.request(method, path, headers=kwargs.pop("headers", credentials), **kwargs)

    assert as_agent("GET", "/api/agents").status_code == 401
    visible = as_agent("GET", "/api/agent/channels").json()
    assert {item["slug"] for item in visible if item["kind"] == "dm"} == {"dm-master"}
    assert all(set(item) == {"id", "slug", "name", "kind"} for item in visible)
    assert as_agent("GET", "/api/agent/read", params={"channel_slug": "dm-gemini"}).status_code == 404

    post = as_agent("POST", "/api/agent/post", json={
        "channel_slug": "team-sync", "topic_title": "Agent update", "content": "已完成接口检查。", "mentions": ["gpt"],
    })
    assert post.status_code == 201, post.text
    topic_id = post.json()["topic_id"]
    assert post.json()["message"]["sender_id"] == "master"
    assert wait_for(lambda: finished_message(boss, topic_id, "gpt"))["status"] == "done"
    reply = as_agent("POST", "/api/agent/post", json={"channel_slug": "team-sync", "topic_id": topic_id, "content": "补充说明。"})
    assert reply.json()["topic_id"] == topic_id and reply.json()["message"]["sender_type"] == "agent"
    read = as_agent("GET", "/api/agent/read", params={"channel_slug": "team-sync", "topic_id": topic_id, "limit": 1})
    assert [msg["content_md"] for msg in read.json()["messages"]] == ["补充说明。"]
    assert as_agent("GET", "/api/agent/read", params={"channel_slug": "hq-general", "topic_id": topic_id}).status_code == 404
    assert as_agent("GET", "/api/agent/read", params={"channel_slug": "team-sync"}).json()["topics"][0]["id"] == topic_id
    assert as_agent("POST", "/api/agent/post", json={"channel_slug": "team-sync", "content": " "}).status_code == 422

    dm = as_agent("POST", "/api/agent/dm", json={"title": "进展", "content": "已收尾。"})
    assert dm.status_code == 201
    private_id = dm.json()["topic_id"]
    assert detail(boss, private_id)["channel"]["dm_agent_id"] == "master"
    other = TestClient(boss.app, headers=bearer(paths, "gemini"))
    assert other.post("/api/agent/decision", json={
        "title": "Forbidden", "summary_md": "private", "topic_id": private_id,
    }).status_code == 404
    decision = as_agent("POST", "/api/agent/decision", json={
        "title": "批准上线", "summary_md": "验收通过。", "topic_id": topic_id, "artifacts": [{"name": "notes"}],
    })
    assert decision.status_code == 201
    assert decision.json()["agent_id"] == "master" and decision.json() in boss.get("/api/decisions").json()
    assert "待 Master 拍板" in detail(boss, topic_id)["messages"][-1]["content_md"]

    filepath = paths[0].parent / "tokens" / "master.token"
    assert stat.S_IMODE(filepath.stat().st_mode) == 0o600
    old = token_for(paths, "master")
    with closing(sqlite3.connect(paths[0])) as conn:
        assert conn.execute("SELECT api_token_hash FROM agents WHERE id='master'").fetchone() == (
            hashlib.sha256(old.encode()).hexdigest(),
        )
    rotate_url = "/api/agents/master/rotate-token"
    assert as_agent("POST", rotate_url).status_code == 401
    rotation = boss.post(rotate_url).json()
    assert rotation["agent_id"] == "master" and rotation["api_token"] != old
    assert rotation["api_token"] == token_for(paths, "master")
    assert stat.S_IMODE(filepath.stat().st_mode) == 0o600
    assert as_agent("GET", "/api/agent/channels").status_code == 401
    assert as_agent("GET", "/api/agent/channels", headers={"Cookie": "", **bearer(paths, "master")}).status_code == 200


def test_agent_post_hops_cross_topics_and_respects_pause(boss, paths):
    boss.portal.call(setattr, boss.app.state.runtime, "step", 30)
    def post(sender, target):
        response = boss.post("/api/agent/post", headers=bearer(paths, sender),
                             json={"channel_slug": "team-sync", "content": f"Follow up @{target}."})
        assert response.status_code == 201, response.text
        return response.json()["topic_id"]

    first = post("master", "gpt")
    assert agents(boss)["gpt"]["active_topic_id"] == first
    second = post("gpt", "gemini")
    assert agents(boss)["gemini"]["active_topic_id"] == second
    third = post("gemini", "master")
    assert agents(boss)["master"]["active_topic_id"] == third
    fourth = post("master", "gpt")
    assert boss.portal.call(lambda: boss.app.state.runtime.pending["gpt"][0].topic_id) == fourth
    boss.post("/api/system/pause", json={"paused": True})
    paused = post("gemini", "master")
    assert len(detail(boss, paused)["messages"]) == 1
    with closing(sqlite3.connect(paths[0])) as conn:
        assert conn.execute("SELECT hops FROM agent_dispatch_hops").fetchall() == [(4,)]


@contextmanager
def serve_test_app(app, *, preview=False):
    with net_socket.socket() as listener:
        if preview:
            for port in range(18600, 18700):
                try:
                    listener.bind(("127.0.0.1", port))
                    break
                except OSError:
                    continue
            else:
                pytest.fail("No local port available for the preview test")
        else:
            listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(
            app, loop="asyncio", ws="websockets-sansio", log_level="warning", timeout_graceful_shutdown=2,
        ))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            wait_for(lambda: server.started)
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


def test_hq_cli_subprocess_all_commands(paths):
    app = create_app(frontend_dist=paths[2])
    script = Path(__file__).resolve().parents[1] / "cli" / "hq-cli"
    with serve_test_app(app) as base:
        env = {**os.environ, "AGORA_API_URL": base, "AGORA_AGENT_TOKEN": token_for(paths, "gemini")}

        def cli(*args, input_text=None):
            result = subprocess.run([script, *args], env=env, input=input_text, capture_output=True, text=True, timeout=7)
            assert result.returncode == 0, result.stderr
            return json.loads(result.stdout)

        assert "team-sync" in {channel["slug"] for channel in cli("channels")}
        post = cli("--token-file", str(paths[0].parent / "tokens/master.token"), "post", "team-sync",
                   "--title", "CLI 全链路", "--content", "-", input_text="CLI markdown\n")
        assert post["message"]["sender_id"] == "master" and post["message"]["content_md"] == "CLI markdown\n"
        topic_id = str(post["topic_id"])
        assert cli("read", "--channel", "team-sync", "--topic-id", topic_id)["topic"]["title"] == "CLI 全链路"
        assert cli("dm", "--to", "boss", "--content", "CLI private")["message"]["sender_id"] == "gemini"
        assert cli("decision", "--title", "CLI gate", "--summary", "Ready",
                   "--topic-id", topic_id)["status"] == "pending"
        denied = subprocess.run(
            [script, "--token-file", str(paths[0].parent / "tokens/gpt.token"),
             "decision", "--title", "CLI gate", "--summary", "Ready"],
            env=env, capture_output=True, text=True, timeout=7,
        )
        assert denied.returncode == 1 and "403" in denied.stderr and "Gemini_AIDND（gemini）" in denied.stderr
        message_id = str(post["message"]["id"])
        quote = cli("post", "team-sync", "--topic-id", topic_id, "--body", "Quoting from CLI",
                    "--reply-to", message_id)
        assert quote["message"]["reply_to"]["id"] == int(message_id)
        cursor = str(quote["message"]["id"])
        older = cli("read", "--topic-id", topic_id, "--before-id", cursor, "--limit", "1")
        assert older["has_more"] is True and older["total_messages"] == 3
        assert older["oldest_id"] == older["messages"][0]["id"] < int(cursor)
        assert cli("read", "team-sync", "--topic-id", topic_id, "--before-id", cursor,
                   "--limit", "1")["messages"] == older["messages"]
        assert cli("react", "--message-id", message_id, "--emoji", "👍")["reactions"] == [
            {"emoji": "👍", "count": 1, "by_boss": False, "actors": ["Gemini_AIDND"]},
        ]
        assert cli("react", "--message-id", message_id, "--emoji", "👍")["reactions"] == []
        peer = cli("dm", "--to", "gpt", "--body", "CLI peer message")
        peer_id = str(peer["message"]["id"])
        reply = cli("dm", "--to", "gpt", "--body", "CLI peer reply", "--reply-to", peer_id)
        assert reply["topic_id"] == peer["topic_id"] and reply["message"]["reply_to"]["id"] == int(peer_id)
        with app.state.db.connect(write=True) as connection:
            connection.execute("UPDATE agents SET enabled = 0 WHERE id = 'gpt-agora'")
        assert cli("post", "team-sync", "--content", "请@GPT_Agora 核对")["unavailable_mentions"] == ["GPT_Agora"]
        offline = subprocess.run([script, "dm", "--to", "gpt-agora", "--content", "Check"],
                                 env=env, capture_output=True, text=True, timeout=7)
        assert offline.returncode == 1 and "404" in offline.stderr and "GPT_Agora is currently offline" in offline.stderr


@pytest.fixture
def fake_ntfy():
    app = FastAPI()
    observed = []
    auth = "Bearer fake-ntfy-test-token"
    release_event = threading.Event()

    @app.get("/v1/health")
    async def health():
        return {"healthy": True}

    @app.post("/")
    async def push(request: Request):
        if request.headers.get("authorization") != auth:
            raise HTTPException(401, "Missing ntfy token")
        observed.append(await request.json())
        return {"event": "message"}

    @app.api_route("/echo/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"])
    async def echo(path: str, request: Request):
        return {"path": path, "authorization": request.headers.get("authorization"),
                "forwarded": request.headers.get("x-forwarded-for"), "cookie": request.headers.get("cookie"),
                "query": request.url.query, "method": request.method, "body": (await request.body()).decode()}

    @app.get("/events")
    async def events(hold: bool = False):
        async def stream():
            yield b"data: first\n\n"
            if not hold or await asyncio.to_thread(release_event.wait, 2):
                yield b"data: second\n\n"
            else:
                yield b"data: timed-out\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.post("/release")
    async def release():
        release_event.set()
        return {"ok": True}

    @app.websocket("/socket")
    async def stream_socket(socket: WebSocket):
        if socket.headers.get("authorization") != auth:
            await socket.close()
            return
        await socket.accept(subprotocol="ntfy" if "ntfy" in socket.scope["subprotocols"] else None)
        await socket.send_json({"forwarded": socket.headers.get("x-forwarded-for"), "query": socket.url.query})
        await socket.send_bytes(await socket.receive_bytes())
        await socket.close(code=1000)

    with serve_test_app(app) as base:
        yield base, observed, auth


def configure_ntfy(boss, base, auth):
    response = boss.put("/api/notifications/config", json={"internal_url": base, "token": auth.split()[1]})
    assert response.status_code == 200, response.text
    return response.json()


def test_notification_config_delivery_logs_quiet_hours_and_runtime_error(boss, paths, fake_ntfy, monkeypatch):
    monkeypatch.delenv("AGORA_NTFY_PUBLIC_URL", raising=False)
    monkeypatch.delenv("AGORA_PUBLIC_URL", raising=False)
    base, observed, auth = fake_ntfy
    config = configure_ntfy(boss, base, auth)
    assert config == {
        "enabled": True, "public_ntfy_url": ORIGIN + "/ntfy", "topic": "agora-boss",
        "has_token": True, "token": auth.split()[1], "notify_on_decision": True, "notify_on_urgent_dm": True,
        "notify_on_error": True, "quiet_hours_start": "", "quiet_hours_end": "", "server_reachable": True,
    }
    assert boss.post("/api/notifications/test").json()["ok"]
    assert observed[0]["title"] == "Agora 通知测试" and observed[0]["topic"] == "agora-boss"
    headers = bearer(paths, "gemini")
    decision = boss.post("/api/agent/decision", headers=headers, json={"title": "首版验收", "summary_md": "可发布。"})
    assert decision.status_code == 201
    urgent = boss.post("/api/agent/dm", headers=headers, json={"title": "生产异常", "content": "需要处理。", "urgent": True})
    assert urgent.status_code == 201
    boss.post("/api/agent/dm", headers=headers, json={"title": "普通私聊", "content": "已记录。"})

    original_run = runtime_manager.RuntimeManager.run_sandbox

    async def fail(runtime, turn):
        if turn.agent_id == "gpt":
            raise RuntimeError("mock runtime error")
        return await original_run(runtime, turn)

    monkeypatch.setattr(runtime_manager.RuntimeManager, "run_sandbox", fail)
    error_topic = topic(boss, channels(boss)["team-sync"]["id"], mentions=["gpt"])["topic"]["id"]
    assert wait_for(lambda: finished_message(boss, error_topic, "gpt"))["status"] == "error"

    def logs():
        return boss.get("/api/notifications/logs").json()

    wait_for(lambda: len(logs()) == 4)
    result = {item["event_type"]: item for item in logs()}
    assert set(result) == {"test", "decision", "urgent_dm", "error"}
    assert all(item["ok"] and item["created_at"] > 0 for item in result.values())
    by_title = {item["title"]: item for item in observed}
    assert by_title["首版验收"]["click"].endswith(f"?topic={decision.json()['topic_id']}")
    assert by_title["Gemini_AIDND：生产异常"]["priority"] == 4

    assert boss.put("/api/notifications/config", json={"quiet_hours_start": "23:00"}).status_code == 422
    assert boss.put("/api/notifications/config", json={
        "quiet_hours_start": "23:00", "quiet_hours_end": "08:00", "notify_on_decision": False,
    }).status_code == 200

    class QuietClock:
        @staticmethod
        def now(zone):
            return datetime(2026, 12, 12, 1, 30, tzinfo=zone)

    monkeypatch.setattr(notifier_module, "datetime", QuietClock)
    boss.post("/api/agent/dm", headers=headers, json={"content": "Suppressed", "urgent": True})
    boss.post("/api/agent/decision", headers=headers, json={"title": "Disabled", "summary_md": "skip"})
    wait_for(lambda: len(logs()) == 5)
    assert not logs()[0]["ok"] and "quiet hours" in logs()[0]["detail"]
    assert len(observed) == 4
    assert boss.post("/api/notifications/test").json()["ok"]
    assert len(observed) == 5


def test_ntfy_reverse_proxy_http_sse_and_websocket(client, fake_ntfy, monkeypatch):
    base, _, auth = fake_ntfy
    with monkeypatch.context() as env:
        env.setenv("AGORA_NTFY_INTERNAL_URL", base)
        headers = {"Authorization": auth, "X-Forwarded-For": "192.0.2.1", "Cookie": "agora_session=do-not-forward"}
        for method in ("GET", "POST", "PUT", "DELETE", "OPTIONS"):
            payload = b"payload" if method in {"POST", "PUT", "DELETE"} else b""
            response = client.request(method, "/ntfy/echo/channel?query=a%2Fb", headers=headers, content=payload)
            assert response.status_code == 200, response.text
            assert response.json() == {
                "path": "channel", "authorization": auth, "forwarded": "192.0.2.1, testclient", "cookie": None,
                "query": "query=a%2Fb", "method": method, "body": payload.decode(),
            }
        sse = client.get("/ntfy/events")
        assert sse.headers["content-type"].startswith("text/event-stream")
        assert sse.text == "data: first\n\ndata: second\n\n"
        with pytest.raises(WebSocketDenialResponse) as denied:
            with client.websocket_connect("ws://localhost/ntfy/socket"):
                pytest.fail("Upstream authorization was bypassed")
        assert denied.value.status_code == 403
        with client.websocket_connect("ws://localhost/ntfy/socket", headers=headers) as ws:
            assert ws.accepted_subprotocol is None
            assert ws.receive_json()["forwarded"] == "192.0.2.1, testclient"
        with client.websocket_connect("ws://localhost/ntfy/socket?probe=1", subprotocols=["ntfy"], headers=headers) as ws:
            assert ws.accepted_subprotocol == "ntfy"
            assert ws.receive_json() == {"forwarded": "192.0.2.1, testclient", "query": "probe=1"}
            ws.send_bytes(b"test")
            assert ws.receive_bytes() == b"test"
            with pytest.raises(WebSocketDisconnect) as close:
                ws.receive_text()
            assert close.value.code == 1000


def test_ntfy_sse_forwards_events_before_upstream_finishes(paths, fake_ntfy, monkeypatch):
    base, _, _ = fake_ntfy
    monkeypatch.setenv("AGORA_NTFY_INTERNAL_URL", base)
    with serve_test_app(create_app(frontend_dist=paths[2])) as agora:
        with httpx.stream("GET", agora + "/ntfy/events?hold=true", timeout=4, trust_env=False) as sse:
            lines = (line for line in sse.iter_lines() if line)
            assert next(lines) == "data: first"
            assert httpx.post(base + "/release", timeout=2, trust_env=False).json() == {"ok": True}
            assert list(lines) == ["data: second"]


def test_preview_validates_whitelist_ports_and_proxies_isolated_content(boss, monkeypatch):
    calls = []
    site = FastAPI()

    @site.get("/")
    async def site_index(request: Request):
        assert not request.headers.get("cookie") and not request.headers.get("authorization")
        return HTMLResponse(f"<main>{request.url.query}</main>", headers={"Set-Cookie": "preview=ignored; Path=/"})

    @site.get("/redirect")
    async def site_redirect():
        return RedirectResponse("/asset?x=1")

    def docker_inspect(args):
        calls.append(args)
        return "127.0.0.1"

    monkeypatch.setattr(proxy, "command_output", docker_inspect)
    assert boss.get("/api/preview/unknown/3000/").status_code == 404
    assert boss.get("/api/preview/pc-gemini/2999/").status_code == 400
    assert boss.get("/api/preview/pc-gpt/20000/").status_code == 400
    assert calls == []
    with serve_test_app(site, preview=True) as base:
        port = int(base.rsplit(":", 1)[1])
        path = f"/api/preview/pc-gemini/{port}"
        response = boss.get(path + "/?example=valid", headers={"Authorization": "Bearer should-not-forward"})
        assert response.status_code == 200 and response.text == "<main>example=valid</main>"
        assert "set-cookie" not in response.headers and "sandbox" in response.headers["content-security-policy"]
        redirected = boss.get(path + "/redirect", follow_redirects=False)
        assert redirected.headers["location"] == path + "/asset?x=1"
        assert len(calls) == 1 and calls[0][-2:] == ["--", "pc-gemini"]

        hired = hire(boss, id="preview-agent", runtime_mode="docker", container_name="workstation-x")
        assert hired.status_code == 201
        assert boss.get(f"/api/preview/workstation-x/{port}/").status_code == 200


def test_import_legacy_sessions_reads_wal_without_mutating_source(boss, paths):
    legacy = paths[0].parent / "legacy.db"
    assert boss.post("/api/system/import-legacy-sessions").status_code == 404
    with closing(sqlite3.connect(legacy)) as external:
        external.execute("PRAGMA journal_mode=WAL")
        external.execute("PRAGMA wal_autocheckpoint=0")
        external.execute("CREATE TABLE bot_accounts (bot_id, session_id, cwd, model, private_metadata)")
        external.executemany("INSERT INTO bot_accounts VALUES (?, ?, ?, ?, ?)", [
            ("gemini", "old-gemini", "/agent/a", "gemini-old", "unused"),
            ("gpt", "old-gpt", "/agent/b", "", "unused"),
            ("master", "old-master", "/agent/c", "master-old", "unused"),
            ("irrelevant", "old-other", "/agent/d", "custom", "unused"),
        ])
        external.commit()
        originals = {file.name: file.stat().st_mtime_ns for file in legacy.parent.glob("legacy.db*")}
        imported = boss.post("/api/system/import-legacy-sessions")
        assert imported.status_code == 200, imported.text
        assert imported.json() == {"imported": 3, "agent_ids": ["gemini", "gpt", "master"]}
        assert originals == {file.name: file.stat().st_mtime_ns for file in legacy.parent.glob("legacy.db*")}
        current = agents(boss)
        assert current["gemini"]["session_id"] == "old-gemini"
        assert current["gpt"]["cwd"] == "/agent/b" and current["gpt"]["model"] == ""
        assert current["master"]["model"] == "master-old"
        assert "irrelevant" not in current


def test_dual_link_endpoints_cors_bearer_and_ws(client, monkeypatch):
    setup(client)
    monkeypatch.setenv("AGORA_IPV6_URL", "https://[2409:8a1e:2330:e4e0::1]:8444")
    monkeypatch.setenv("AGORA_PUBLIC_URL", "https://agora.example.com:8443")

    eps = client.get("/api/system/endpoints")
    assert eps.status_code == 200
    data = eps.json()
    assert data["ipv6_url"] == "https://[2409:8a1e:2330:e4e0::1]:8444"
    assert data["tailscale_url"] == "https://agora.example.com:8443"

    # Fetch transport token for cross-origin IPv6 calls
    tok_resp = client.get("/api/auth/transport-token")
    assert tok_resp.status_code == 200
    tok = tok_resp.json()["session_token"]
    assert len(tok) >= 20

    # Preflight CORS allowed for Tailscale origin, blocked for evil origin
    ok_pre = client.options("/api/agents", headers={"Origin": "https://agora.example.com:8443"})
    assert ok_pre.status_code == 204
    assert ok_pre.headers.get("access-control-allow-origin") == "https://agora.example.com:8443"

    bad_pre = client.options("/api/agents", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in bad_pre.headers

    # Authenticate without cookies using Bearer session token (simulating cross-origin IPv6 request)
    client.cookies.clear()
    assert client.get("/api/agents").status_code == 401
    ok_bearer = client.get(
        "/api/agents",
        headers={"Authorization": f"Bearer {tok}", "Origin": "https://agora.example.com:8443"},
    )
    assert ok_bearer.status_code == 200
    assert ok_bearer.headers.get("access-control-allow-origin") == "https://agora.example.com:8443"

    # Authenticate WebSocket with ?session_token= without cookies
    with client.websocket_connect(f"/ws?session_token={tok}") as ws:
        client.app.state.hub.publish("ping", {"transport": "ipv6"})
        assert ws.receive_json() == {"type": "ping", "payload": {"transport": "ipv6"}}
        assert client.post("/api/auth/logout", headers={"Authorization": f"Bearer {tok}"}).is_success
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 4401
        wait_for(lambda: not client.app.state.hub.clients)


def test_native_push_ws_event_and_release_endpoints(client):
    setup(client)
    rel = client.get("/api/releases/latest")
    assert rel.status_code == 200
    assert "android" in rel.json() and "mac" in rel.json()

    tok = client.get("/api/auth/transport-token").json()["session_token"]
    with client.websocket_connect(f"/ws?session_token={tok}") as ws:
        res = client.post("/api/notifications/test")
        assert res.status_code == 200
        seen = []
        for _ in range(5):
            ev = ws.receive_json()
            seen.append(ev)
            if ev.get("type") == "notification.push":
                break
        assert any(e.get("type") == "notification.push" and e["payload"]["event"] == "test" for e in seen)


def test_unread_tracking_and_health_watchdog(boss):
    # Initially seeded welcome message in channel 1 is unread by boss
    chs = boss.get("/api/channels").json()
    general = next(c for c in chs if c["slug"] == "hq-general")
    assert general["unread_count"] >= 1
    topics = boss.get(f"/api/channels/{general['id']}/topics").json()
    assert topics[0]["unread_count"] >= 1

    # Opening topic marks it read
    detail_resp = boss.get(f"/api/topics/{topics[0]['id']}").json()
    assert detail_resp["topic"]["unread_count"] == 0
    general_after = next(c for c in boss.get("/api/channels").json() if c["slug"] == "hq-general")
    assert general_after["unread_count"] == 0

    # Manual read endpoint
    assert boss.post(f"/api/topics/{topics[0]['id']}/read").json() == {"ok": True, "topic_id": topics[0]["id"]}

    # Health watchdog on-demand run & status
    wd = boss.post("/api/system/watchdog/run")
    assert wd.status_code == 200
    snap = wd.json()
    assert snap["last_check_at"] is not None
    assert len(snap["checks"]) >= 3
    assert boss.get("/api/system/watchdog").status_code == 200


@pytest.fixture
def section_six_db(paths):
    old_channels = """CREATE TABLE IF NOT EXISTS channels (
        id INTEGER PRIMARY KEY,
        slug TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL CHECK (kind IN ('public', 'quiet_sync', 'dm')),
        dm_agent_id TEXT UNIQUE REFERENCES agents(id),
        default_agent_id TEXT REFERENCES agents(id),
        archived INTEGER NOT NULL DEFAULT 0
    );"""
    old_schema = SCHEMA.replace(f"CREATE TABLE IF NOT EXISTS channels {CHANNEL_COLUMNS};", old_channels)
    old_schema = old_schema.replace(",\n    reply_to_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL", "")
    old_schema = old_schema.replace("'agy', 'codex', 'local', 'hermes'", "'agy', 'codex', 'local'")
    path = paths[0]
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(old_schema)
        conn.execute("DROP TABLE message_reactions")
        conn.execute("ALTER TABLE agents DROP COLUMN can_submit_decision")
        conn.execute("ALTER TABLE agents DROP COLUMN reports_to")
        initialize_search(conn)
        conn.executescript("""
            INSERT INTO settings VALUES ('seeded', '1'), ('global_paused', 'false'), ('runtime_mode', 'sandbox');
            INSERT INTO users VALUES(1, 'Existing Boss', 'hash', 'salt', 1);
            INSERT INTO sessions VALUES ('existing-session', 1, 1, 3000000000);
            INSERT INTO passkeys VALUES ('existing-key', 1, 'localhost', X'0011', 1, 'Security key', 1, 1);
            INSERT INTO agents (id, name, role_title, avatar_color, provider, persona) VALUES
                ('master', 'Agora', 'Operations', '#111111', 'agy', 'Root'),
                ('gemini', 'Gemini', 'Product', '#222222', 'agy', 'Product'),
                ('gpt', 'GPT', 'Engineering', '#333333', 'codex', 'Engineering');
            INSERT INTO channels (id, slug, name, kind, archived, dm_agent_id, default_agent_id) VALUES
                (17, 'hq-general', 'Legacy Lobby', 'public', 0, NULL, 'master'),
                (41, 'team-sync', 'Legacy Sync', 'quiet_sync', 0, NULL, NULL),
                (82, 'dm-master', 'Legacy DM', 'dm', 1, 'master', NULL);
            INSERT INTO topics (id, channel_id, title, created_by_type, created_by_id, last_activity_at, created_at) VALUES
                (103, 17, 'External topic', 'boss', '1', 28, 20),
                (201, 41, 'Legacy sync topic', 'system', 'system', 29, 22),
                (307, 82, 'Archived private topic', 'agent', 'master', 24, 24);
            INSERT INTO messages (id, topic_id, sender_type, sender_id, sender_name, sender_color, content_md, created_at)
                VALUES (208, 103, 'boss', '1', 'Existing Boss', '#000000', 'migration invariant', 28),
                       (209, 307, 'agent', 'master', 'Agora', '#111111', 'private archival message', 24);
            INSERT INTO decisions (id, topic_id, agent_id, title, summary_md, created_at)
                VALUES (54, 103, 'gemini', 'Existing Decision', 'Keep me', 27);
            INSERT INTO rhythms (id, name, kind, schedule_type, interval_minutes, participants_json, target_channel_id,
                                 prompt_template, last_run_at, last_topic_id)
                VALUES (69, 'Legacy Heartbeat', 'heartbeat', 'interval', 30, '["gpt"]', 41, 'Keep me too', 29, 201);
            INSERT INTO topic_reads VALUES (103, 28);
            INSERT INTO agent_dispatch_hops VALUES (208, 2);
            INSERT INTO uploads VALUES ('old-upload', 'old-upload.md', 'Old upload', 'text/plain', 42);
            INSERT INTO notification_logs VALUES (77, 'decision', 'Existing delivery', 'Body', 1, 'Delivered', 28);
            UPDATE agents SET active_topic_id = 201 WHERE id = 'gpt';
            CREATE INDEX legacy_channels_description ON channels(description);
            CREATE TRIGGER legacy_channel_change AFTER UPDATE OF name ON channels BEGIN
                INSERT INTO settings (key, value) VALUES ('renamed', NEW.name)
                ON CONFLICT(key) DO UPDATE SET value = NEW.name;
            END;
            CREATE VIEW legacy_channel_topics AS
                SELECT c.id AS channel_id, t.id AS topic_id FROM channels c JOIN topics t ON t.channel_id = c.id;
        """)
    return path


def test_section_seven_online_migration_preserves_all_rows_and_references(section_six_db):
    path = section_six_db
    tables = ("users", "sessions", "passkeys", "agents", "channels", "topics", "messages", "decisions", "rhythms",
              "topic_reads", "agent_dispatch_hops", "uploads", "notification_logs", "settings")

    with closing(sqlite3.connect(path)) as reader:
        reader.execute("BEGIN")
        before = {table: reader.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall() for table in tables}
        assert reader.execute("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'invariant'").fetchall() == [(208,)]

        db = Database(path)
        db.initialize()
        db.initialize()
        # A reader holding its WAL snapshot can finish using the previous schema.
        assert reader.execute("SELECT kind FROM channels WHERE id=17").fetchone() == ("public",)
        reader.rollback()

    with db.connect(write=True) as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        for table, expected in before.items():
            rows = [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            if table == "channels":
                assert [row[:8] for row in rows if row[0] in {17, 41, 82}] == [
                    tuple("group" if index == 4 and row[0] == 17 else value for index, value in enumerate(row))
                    for row in expected
                ]
                peers = conn.execute("SELECT peer_agent_a, peer_agent_b, default_topic_id FROM channels WHERE kind='agent_dm'")
                assert [tuple(row) for row in peers] == [("gemini", "gpt", None)]
            elif table == "messages":
                assert rows == [row + (None,) for row in expected]
            elif table == "agents":
                assert [row[:-2] for row in rows if row[0] != "gpt-agora"] == expected
                assert [row[1] for row in rows if row[0] == "gpt-agora"] == ["GPT_Agora"]
            else:
                assert rows == expected, table
        assert [tuple(row) for row in conn.execute("SELECT * FROM legacy_channel_topics ORDER BY topic_id")] == [
            (17, 103), (41, 201), (82, 307),
        ]
        assert conn.execute("SELECT name FROM sqlite_schema WHERE name='legacy_channels_description'").fetchone()
        conn.execute("UPDATE channels SET name='Still works' WHERE id=17")
        assert conn.execute("SELECT value FROM settings WHERE key='renamed'").fetchone()[0] == "Still works"
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("""
                INSERT INTO channels (slug, name, kind, peer_agent_a, peer_agent_b)
                VALUES ('collision', 'Duplicate', 'agent_dm', 'gemini', 'gpt')
            """)
        assert conn.execute("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'invariant'").fetchone()[0] == 208
        assert conn.execute("SELECT * FROM message_reactions").fetchall() == []
        assert any(row["from"] == "reply_to_message_id" and row["on_delete"] == "SET NULL"
                   for row in conn.execute("PRAGMA foreign_key_list(messages)"))


def test_section_seven_failed_foreign_key_check_rolls_back_migration(section_six_db):
    path = section_six_db
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE rhythms SET target_channel_id = 99999 WHERE id=69")
    with pytest.raises(sqlite3.IntegrityError, match="Foreign key violation in rhythms"):
        Database(path).initialize()
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT kind FROM channels WHERE id=17").fetchone() == ("public",)
        assert conn.execute("SELECT content_md FROM messages WHERE id=208").fetchone() == ("migration invariant",)
        assert "reply_to_message_id" not in {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
        assert conn.execute("SELECT name FROM sqlite_schema WHERE name='message_reactions'").fetchone() is None


def open_stream(client, channel_id):
    response = client.get(f"/api/channels/{channel_id}/stream")
    assert response.status_code == 200, response.text
    return response.json()


def test_group_and_boss_dm_streams_keep_primary_and_history(boss, paths):
    group = boss.post("/api/channels", json={"slug": "test-group", "name": "Test group", "kind": "group"})
    assert group.status_code == 201
    room = group.json()
    assert room["kind"] == "group" and room["default_topic_id"] is None
    assert room["peer_agent_a"] is None and room["peer_agent_b"] is None
    stream = open_stream(boss, room["id"])
    primary = stream["topic"]["id"]
    assert stream["topic"]["title"] == room["name"]
    assert stream["channel"]["default_topic_id"] == primary and stream["messages"] == stream["history_topics"] == []
    history = topic(boss, room["id"], title="Past discussion")["topic"]["id"]
    updated = open_stream(boss, room["id"])
    assert updated["topic"]["id"] == primary and [row["id"] for row in updated["history_topics"]] == [history]

    lobby = channels(boss)["hq-general"]
    assert lobby["unread_count"] >= 1
    existing = open_stream(boss, lobby["id"])
    assert existing["topic"]["title"] == "Welcome to Agora"
    assert existing["topic"]["unread_count"] == 0 and existing["channel"]["unread_count"] == 0
    assert existing["messages"][0]["reply_to"] is None and existing["messages"][0]["reactions"] == []

    agent_headers = bearer(paths, "gemini")
    dm = channels(boss)["dm-gemini"]
    first = boss.post("/api/agent/dm", headers=agent_headers, json={"content": "Primary stream"}).json()
    second = boss.post("/api/agent/dm", headers=agent_headers, json={
        "content": "Primary reply", "reply_to_message_id": first["message"]["id"],
    }).json()
    assert second["topic_id"] == first["topic_id"]
    assert second["message"]["reply_to"]["snippet"] == "Primary stream"
    named = boss.post("/api/agent/dm", headers=agent_headers, json={"title": "Past subject", "content": "Precisely scoped"}).json()
    again = boss.post("/api/agent/dm", headers=agent_headers, json={"title": "Past subject", "content": "Follow up"}).json()
    assert named["topic_id"] == again["topic_id"] != first["topic_id"]
    wrong = boss.post("/api/agent/dm", headers=agent_headers, json={
        "title": "Other subject", "content": "Invalid quote", "reply_to_message_id": named["message"]["id"],
    })
    assert wrong.status_code == 422
    stream = open_stream(boss, dm["id"])
    assert stream["topic"]["id"] == first["topic_id"] and stream["topic"]["unread_count"] == 0
    assert [message["content_md"] for message in stream["messages"]] == ["Primary stream", "Primary reply"]
    assert [item["id"] for item in stream["history_topics"]] == [named["topic_id"]]
    assert stream["channel"]["unread_count"] == 2


@pytest.fixture
def peer_reply(boss, monkeypatch):
    """Let each sandbox employee complete only when the test releases its reply."""
    responses = {}

    async def run_sandbox(turn):
        queue = responses.setdefault(turn.agent_id, asyncio.Queue())
        return await queue.get()

    monkeypatch.setattr(boss.app.state.runtime, "run_sandbox", run_sandbox)

    def reply(agent_id, text):
        boss.portal.call(lambda: responses.setdefault(agent_id, asyncio.Queue()).put_nowait(text))

    return reply


def test_urgent_peer_dm_only_updates_the_conversation(boss, paths, monkeypatch):
    boss.post("/api/system/pause", json={"paused": True})
    notifications = []
    monkeypatch.setattr(boss.app.state.notifier, "schedule", lambda *args: notifications.append(args))
    for target in ("gpt", "boss"):
        sent = boss.post("/api/agent/dm", headers=bearer(paths, "gemini"),
                         json={"to": target, "urgent": True, "content": "Delivery test"})
        assert sent.status_code == 201
        if target == "gpt":
            assert not notifications
            assert channels(boss)["agent-dm-gemini-gpt"]["unread_count"] == 1
        else:
            assert len(notifications) == 1 and notifications[0][0] == "urgent_dm"
            assert notifications[0][-1] == sent.json()["topic_id"]


def test_peer_dm_creation_observation_dispatch_permissions_and_pause(boss, paths, peer_reply):
    channel_map = channels(boss)
    seeded = channel_map["agent-dm-gemini-gpt"]
    assert (seeded["peer_agent_a"], seeded["peer_agent_b"]) == ("gemini", "gpt")
    initial = open_stream(boss, seeded["id"])
    assert initial["messages"] == [] and initial["topic"]["title"] == seeded["name"]
    master, gemini, gpt = (bearer(paths, who) for who in ("master", "gemini", "gpt"))
    assert boss.post("/api/agent/dm", headers=master, json={"to": "master", "content": "Self"}).status_code == 422

    with boss.websocket_connect("ws://localhost/ws") as socket:
        sent = boss.post("/api/agent/dm", headers=master, json={"to": "gpt", "content": "Check the handoff."})
        assert sent.status_code == 201, sent.text
        sent = sent.json()
        room = receive_until(socket, "channel.created")
        assert room["kind"] == "agent_dm" and room["name"] == "Gpt_AIDND ↔ Agora"
        assert (room["peer_agent_a"], room["peer_agent_b"]) == ("gpt", "master")
        assert room["default_topic_id"] == sent["topic_id"]
        posted = receive_until(socket, "message.created", lambda payload: payload["id"] == sent["message"]["id"])
        assert posted == sent["message"]
        working = receive_until(socket, "agent.status", lambda payload: payload["status"] == "working")
        assert working["agent_id"] == "gpt" and working["active_topic_id"] == sent["topic_id"]
        peer_reply("gpt", "Ready for your review.")
        assert receive_until(socket, "message.updated", lambda payload: payload["sender_id"] == "gpt")["status"] == "done"
        assert receive_until(socket, "agent.status", lambda p: p["status"] == "working")["agent_id"] == "master"

    boss.post("/api/system/pause", json={"paused": True})
    stream = open_stream(boss, room["id"])
    topic_id, message_id = sent["topic_id"], posted["id"]
    assert stream["topic"]["id"] == topic_id and stream["topic"]["unread_count"] == 0
    assert [message["sender_id"] for message in stream["messages"]] == ["master", "gpt", "master"]
    assert stream["messages"][-1]["status"] == "interrupted"
    readonly = "员工间私聊仅供 Master 旁观，不支持发言"
    for route, body in [
        (f"/api/channels/{room['id']}/topics", {"title": "Blocked", "content": "Blocked"}),
        (f"/api/topics/{topic_id}/messages", {"content": "Blocked"}),
        (f"/api/topics/{topic_id}/defer", {"target_agent_id": "gemini"}),
        ("/api/agents/gpt/steer", {"topic_id": topic_id, "content": "Blocked"}),
        (f"/api/messages/{message_id}/reactions", {"emoji": "👍"}),
    ]:
        denied = boss.post(route, json=body)
        assert denied.status_code == 403 and denied.json()["detail"] == readonly
    assert open_stream(boss, room["id"])["messages"] == stream["messages"]
    for headers in (master, gpt):
        visible = boss.get("/api/agent/channels", headers=headers).json()
        assert room["id"] in {item["id"] for item in visible}
    assert room["id"] not in {item["id"] for item in boss.get("/api/agent/channels", headers=gemini).json()}
    assert boss.get("/api/agent/read", headers=gemini,
                    params={"channel_slug": room["slug"], "topic_id": topic_id}).status_code == 404
    assert boss.post("/api/agent/react", headers=gemini, json={"message_id": message_id, "emoji": "👍"}).status_code == 404

    reversed_dm = boss.post("/api/agent/dm", headers=gpt, json={
        "to": "master", "content": "Acknowledged.", "reply_to_message_id": message_id,
    }).json()
    assert reversed_dm["topic_id"] == topic_id and reversed_dm["message"]["reply_to"]["id"] == message_id
    assert len(open_stream(boss, room["id"])["messages"]) == 4
    assert sum(item["kind"] == "agent_dm" for item in channels(boss).values()) == 2
    assert boss.post("/api/agent/react", headers=gpt, json={"message_id": message_id, "emoji": "👍"}).json()["reactions"] == [
        {"emoji": "👍", "count": 1, "by_boss": False, "actors": ["Gpt_AIDND"]},
    ]
    boss.patch("/api/agents/gpt", json={"enabled": False})
    assert boss.post("/api/agent/dm", headers=master, json={"to": "gpt", "content": "Unavailable"}).status_code == 404


def test_quote_validation_and_reactions_round_trip_over_websocket(boss, paths):
    channel = channels(boss)["team-sync"]["id"]
    source = topic(boss, channel, content="This is the original message")
    topic_id, source_id = source["topic"]["id"], source["message"]["id"]
    foreign = topic(boss, channel, title="Other topic")["message"]["id"]
    headers = bearer(paths, "master")
    url = f"/api/topics/{topic_id}/messages"
    for invalid in (foreign, 9999):
        assert boss.post(url, json={"content": "invalid", "reply_to_message_id": invalid}).status_code == 422
        assert boss.post("/api/agent/post", headers=headers, json={
            "channel_slug": "team-sync", "topic_id": topic_id, "content": "invalid", "reply_to_message_id": invalid,
        }).status_code == 422
    reference = {"id": source_id, "sender_name": "WinXP", "snippet": "This is the original message"}
    with boss.websocket_connect("ws://localhost/ws") as socket:
        boss_quote = boss.post(url, json={"content": "Boss quote", "reply_to_message_id": source_id})
        assert boss_quote.status_code == 201 and boss_quote.json()["reply_to"] == reference
        quote_id = boss_quote.json()["id"]
        assert receive_until(socket, "message.created") == boss_quote.json()
        agent_quote = boss.post("/api/agent/post", headers=headers, json={
            "channel_slug": "team-sync", "topic_id": topic_id, "content": "Agent quote", "reply_to_message_id": source_id,
        }).json()["message"]
        assert agent_quote["reply_to"] == reference
        assert receive_until(socket, "message.created") == agent_quote

        react_url = f"/api/messages/{quote_id}/reactions"
        for invalid in (" ", "x" * 17):
            assert boss.post(react_url, json={"emoji": invalid}).status_code == 422
        boss_reacted = boss.post(react_url, json={"emoji": "👍"}).json()
        assert boss_reacted["reactions"] == [{"emoji": "👍", "count": 1, "by_boss": True, "actors": ["WinXP"]}]
        assert receive_until(socket, "message.updated") == boss_reacted
        agent_reacted = boss.post("/api/agent/react", headers=headers, json={"message_id": quote_id, "emoji": "👍"}).json()
        assert agent_reacted["reactions"] == [
            {"emoji": "👍", "count": 2, "by_boss": True, "actors": ["WinXP", "Agora"]},
        ]
        assert receive_until(socket, "message.updated") == agent_reacted
        agent_only = boss.post(react_url, json={"emoji": "👍"}).json()
        assert agent_only["reactions"] == [{"emoji": "👍", "count": 1, "by_boss": False, "actors": ["Agora"]}]
        assert receive_until(socket, "message.updated") == agent_only
        off = boss.post("/api/agent/react", headers=headers, json={"message_id": quote_id, "emoji": "👍"}).json()
        assert off["reactions"] == [] and off["reply_to"] == reference
        assert receive_until(socket, "message.updated") == off

    read = boss.get("/api/agent/read", headers=headers, params={"channel_slug": "team-sync", "topic_id": topic_id}).json()
    assert read["messages"][-2:] == [off, agent_quote]
    assert detail(boss, topic_id)["messages"] == read["messages"]
    boss.post(react_url, json={"emoji": "🤝"})
    with Database(paths[0]).connect(write=True) as conn:
        conn.execute("DELETE FROM messages WHERE id = ?", (source_id,))
        assert conn.execute("SELECT reply_to_message_id FROM messages WHERE id = ?", (quote_id,)).fetchone()[0] is None
        conn.execute("DELETE FROM messages WHERE id = ?", (quote_id,))
        assert conn.execute("SELECT 1 FROM message_reactions WHERE message_id = ?", (quote_id,)).fetchone() is None


@pytest.mark.parametrize("sender", ["gemini", "master"])
def test_ten_natural_peer_replies_escalate_once_then_allow_new_chain(boss, paths, peer_reply, sender):
    db = boss.app.state.db
    previous_decisions = boss.get("/api/decisions").json()
    def dm(content):
        response = boss.post("/api/agent/dm", headers=bearer(paths, sender), json={"to": "gpt", "content": content})
        assert response.status_code == 201, response.text
        return response.json()

    first = dm("Review the handoff")
    root, topic_id = first["message"]["id"], first["topic_id"]
    for hop in range(1, 11):
        employee = "gpt" if hop % 2 else sender
        wait_for(lambda: agents(boss)[employee]["active_topic_id"] == topic_id)
        assert db.one("SELECT hops FROM agent_dispatch_hops WHERE chain_id=?", (root,))[0] == hop
        peer_reply(employee, f"Review point {hop} in the handoff")

    def escalated():
        assigned = agents(boss)["master"]["active_topic_id"]
        return assigned if assigned and assigned != topic_id else None

    escalation = wait_for(escalated)
    review = detail(boss, escalation)
    assert review["channel"]["dm_agent_id"] == "master"
    brief = review["messages"][0]["content_md"]
    for expected in ("低～中风险", "继续执行", "背景", "2～3", "利弊", "推荐", "手动提交", f"话题 #{topic_id}"):
        assert expected in brief
    assert "Review point 10" in brief
    assert boss.get("/api/decisions").json() == previous_decisions
    record = db.one("SELECT decision_id, pending_dispatch FROM agent_dispatch_escalations WHERE chain_id=?", (root,))
    assert tuple(record) == (None, 0)
    rows = detail(boss, topic_id)["messages"]
    assert [m["content_md"] for m in rows if m["sender_type"] == "agent"][1:] == [
        f"Review point {hop} in the handoff" for hop in range(1, 11)
    ]
    assert db.one("SELECT hops FROM agent_dispatch_hops WHERE chain_id=?", (root,))[0] == 10
    peer_reply("master", "请按第一套方案执行。")
    wait_for(lambda: agents(boss)["master"]["status"] == "idle")
    fresh = dm("Start a separate chain in the same conversation")
    assert fresh["topic_id"] == topic_id
    assert db.one("SELECT hops FROM agent_dispatch_hops WHERE chain_id=?", (fresh["message"]["id"],))[0] == 1


def test_tenth_peer_can_ack_without_text_wakeup_or_decision(boss, paths, peer_reply):
    original_decisions = boss.get("/api/decisions").json()
    first = boss.post("/api/agent/dm", headers=bearer(paths, "master"), json={
        "to": "gpt", "content": "Review the implementation",
    })
    assert first.status_code == 201
    topic_id = first.json()["topic_id"]
    for hop in range(1, 10):
        employee = "gpt" if hop % 2 else "master"
        wait_for(lambda: agents(boss)[employee]["active_topic_id"] == topic_id)
        peer_reply(employee, f"Deliverable update {hop}")
    wait_for(lambda: agents(boss)["master"]["active_topic_id"] == topic_id)
    pending = detail(boss, topic_id)["messages"]
    source, placeholder = pending[-2:]
    assert placeholder["sender_id"] == "master" and placeholder["status"] == "streaming"
    with boss.websocket_connect("ws://localhost/ws") as socket:
        ack = boss.post("/api/agent/react", headers=bearer(paths, "master"),
                        json={"message_id": source["id"], "emoji": "OK"})
        assert ack.status_code == 200 and ack.json()["reactions"][0]["emoji"] == "👌"
        peer_reply("master", "Acknowledged")
        removed = receive_until(socket, "message.deleted")
        assert removed["id"] == placeholder["id"] and removed["topic_id"] == topic_id
    final = detail(boss, topic_id)["messages"]
    assert [m["id"] for m in final] == [m["id"] for m in pending[:-1]]
    assert final[-1]["reactions"] == [{"emoji": "👌", "count": 1, "by_boss": False, "actors": ["Agora"]}]
    assert boss.get("/api/decisions").json() == original_decisions
    assert all(a["status"] == "idle" for a in agents(boss).values())
    next_dm = boss.post("/api/agent/dm", headers=bearer(paths, "master"), json={"to": "gpt", "content": "Next task"})
    assert next_dm.json()["message"]["id"] > placeholder["id"]


def test_peer_post_and_runtime_final_only_wake_recipient_once(boss, paths, peer_reply):
    room = channels(boss)["agent-dm-gemini-gpt"]
    def post(sender, text):
        response = boss.post("/api/agent/post", headers=bearer(paths, sender),
                             json={"channel_slug": room["slug"], "content": text})
        assert response.status_code == 201, response.text
        return response.json()

    start = post("gemini", "Please inspect the build")
    post("gpt", "I checked the build. Please verify.")
    assert agents(boss)["gemini"]["active_topic_id"] == start["topic_id"]
    peer_reply("gpt", "I also posted my findings above.")
    wait_for(lambda: agents(boss)["gpt"]["status"] == "idle")
    assert boss.app.state.db.one("SELECT hops FROM agent_dispatch_hops WHERE chain_id=?", (start["message"]["id"],))[0] == 2
    assert not boss.portal.call(lambda: bool(boss.app.state.runtime.pending.get("gemini")))


def test_shared_channel_natural_reply_requires_an_explicit_mention(boss, paths, peer_reply):
    start = boss.post("/api/agent/post", headers=bearer(paths, "master"), json={
        "channel_slug": "team-sync", "content": "@gpt Please run the review",
    }).json()
    topic_id = start["topic_id"]
    peer_reply("gpt", "@gemini Please verify the UI")
    wait_for(lambda: agents(boss)["gemini"]["active_topic_id"] == topic_id)
    peer_reply("gemini", "Review complete")
    wait_for(lambda: agents(boss)["gemini"]["status"] == "idle")
    assert boss.app.state.db.one("SELECT hops FROM agent_dispatch_hops WHERE chain_id=?", (start["message"]["id"],))[0] == 2
    assert len(detail(boss, topic_id)["messages"]) == 3


def test_message_cursor_pages_in_stream_detail_and_message_feed(boss, paths):
    group = boss.post("/api/channels", json={"slug": "page-room", "name": "Page room", "kind": "group"}).json()
    older_topic = topic(boss, group["id"], title="Older topic")["topic"]["id"]
    thread = topic(boss, group["id"], title="Long discussion")
    topic_id = thread["topic"]["id"]
    message_ids = [thread["message"]["id"]]
    db = Database(paths[0])
    with db.connect(write=True) as conn:
        for index in range(1, 105):
            if index == 60:
                insert_message(conn, older_topic, "agent", "master", "Agora", "#111111", "Unrelated conversation")
            message_ids.append(insert_message(conn, topic_id, "agent", "master", "Agora", "#111111",
                                              f"Message {index}"))

    def assert_page(path, params, expected, has_more):
        response = boss.get(path, params=params)
        assert response.status_code == 200, response.text
        page = response.json()
        assert [message["id"] for message in page["messages"]] == expected
        assert page["has_more"] is has_more
        assert page["oldest_id"] == (expected[0] if expected else None)
        assert page["total_messages"] == len(message_ids)
        return page

    messages_url = f"/api/topics/{topic_id}/messages"
    assert db.one("SELECT last_read_at FROM topic_reads WHERE topic_id = ?", (topic_id,)) is None
    feed = assert_page(messages_url, {"limit": 4}, message_ids[-4:], True)
    assert set(feed) == {"topic_id", "messages", "has_more", "oldest_id", "total_messages"}
    assert feed["topic_id"] == topic_id
    assert db.one("SELECT last_read_at FROM topic_reads WHERE topic_id = ?", (topic_id,)) is None

    for path in (f"/api/channels/{group['id']}/stream", f"/api/topics/{topic_id}", messages_url):
        first = assert_page(path, {}, message_ids[-30:], True)
        second = assert_page(path, {"limit": 70, "before_id": first["oldest_id"]}, message_ids[5:75], True)
        third = assert_page(path, {"limit": 10, "before_id": second["oldest_id"]}, message_ids[:5], False)
        assert [row["id"] for row in third["messages"] + second["messages"] + first["messages"]] == message_ids

    stream = assert_page(f"/api/channels/{group['id']}/stream", {"limit": 2}, message_ids[-2:], True)
    assert stream["topic"]["id"] == topic_id and stream["topic"]["unread_count"] == 0
    assert [item["id"] for item in stream["history_topics"]] == [older_topic]
    last_read = db.one("SELECT last_read_at FROM topic_reads WHERE topic_id = ?", (topic_id,))["last_read_at"]
    assert_page(messages_url, {"limit": -1}, message_ids[-1:], True)
    assert_page(messages_url, {"limit": 1000}, message_ids[-100:], True)
    assert_page(messages_url, {"before_id": message_ids[0]}, [], False)
    assert db.one("SELECT last_read_at FROM topic_reads WHERE topic_id = ?", (topic_id,))["last_read_at"] == last_read
    assert boss.get("/api/topics/999999/messages").status_code == 404


def test_agent_can_page_verbatim_messages_with_topic_permissions(boss, paths):
    room = channels(boss)["agent-dm-gemini-gpt"]
    topic_id = open_stream(boss, room["id"])["topic"]["id"]
    with Database(paths[0]).connect(write=True) as conn:
        ids = [
            insert_message(conn, topic_id, "agent", "gemini", "Gemini_AIDND", "#111111", f"Agent text {index}")
            for index in range(4)
        ]

    url = f"/api/agent/topics/{topic_id}"
    assert boss.get(url).status_code == 401
    assert boss.get(url, headers=bearer(paths, "master")).status_code == 404
    headers = bearer(paths, "gemini")
    first = boss.get(url, params={"limit": 2}, headers=headers).json()
    second = boss.get(url, params={"limit": 2, "before_id": first["oldest_id"]}, headers=headers).json()
    assert first["topic"]["id"] == second["topic"]["id"] == topic_id
    assert first["has_more"] is True and second["has_more"] is False
    assert first["total_messages"] == second["total_messages"] == 4
    assert second["oldest_id"] == ids[0]
    assert [row["id"] for row in second["messages"] + first["messages"]] == ids
    assert [row["content_md"] for row in second["messages"] + first["messages"]] == [
        f"Agent text {index}" for index in range(4)
    ]
    legacy = boss.get("/api/agent/read", params={
        "channel_slug": room["slug"], "topic_id": topic_id, "limit": 2, "before_id": first["oldest_id"],
    }, headers=headers).json()
    assert legacy["messages"] == second["messages"]


@pytest.mark.parametrize("kind", ["group", "agent_dm"])
def test_rolling_context_preserves_full_history_in_group_and_peer_dm(boss, paths, monkeypatch, kind):
    from backend.context_manager import build_topic_context

    monkeypatch.setenv("AGORA_CONTEXT_RECENT_LIMIT", "4")
    monkeypatch.setenv("AGORA_CONTEXT_MAX_CHARS", "256")
    monkeypatch.setenv("AGORA_CONTEXT_SUMMARY_MAX_CHARS", "420")
    if kind == "group":
        room = boss.post("/api/channels", json={"slug": "context-room", "name": "Context Room", "kind": "group"}).json()
    else:
        room = channels(boss)["agent-dm-gemini-gpt"]
    topic_id = open_stream(boss, room["id"])["topic"]["id"]
    runtime = boss.app.state.runtime
    db = runtime.db
    agent = dict(db.one("SELECT * FROM agents WHERE id = 'gemini'"))

    original = [
        "Decision: use `backend/db.py` in commit a1b2c3d.",
        "Discuss the release plan.",
        "Use the new deployment checklist.",
        "Confirm validation scope.",
        "Recent verbatim message four.",
        "Recent verbatim message three.",
        "Recent verbatim message two.",
        "Recent verbatim message one.",
    ]
    with db.connect(write=True) as conn:
        ids = [insert_message(conn, topic_id, "agent", "gemini", "Gemini_AIDND", "#111111", content)
               for content in original]
        turn_message_id = insert_message(conn, topic_id, "agent", "gemini", "Gemini_AIDND", "#111111",
                                         "In-progress placeholder", status="streaming")
        insert_message(conn, topic_id, "agent", "gemini", "Gemini_AIDND", "#111111", "After the turn cutoff.")

    def messages_in_db():
        return [tuple(row) for row in db.all("SELECT * FROM messages WHERE topic_id = ? ORDER BY id", (topic_id,))]

    def summary_in_db():
        return tuple(db.one("""
            SELECT context_summary, summary_through_msg_id, summary_updated_at FROM topics WHERE id = ?
        """, (topic_id,)))

    stored_before = messages_in_db()
    turn = runtime_manager.Turn(agent, runtime_manager.Assignment(topic_id, "Current task"), turn_message_id,
                                time.time(), "live")
    prompt = runtime.live_prompt(turn)
    assert "历史上下文摘要（已压缩早期 4 条消息，全量原文仍完整保留在数据库，可用 hq-cli read 回查）:" in prompt
    assert "backend/db.py" in prompt and "a1b2c3d" in prompt
    assert "In-progress placeholder" not in prompt and "After the turn cutoff." not in prompt
    recent = prompt.split("最近对话：\n", 1)[1]
    assert all(content in recent for content in original[-4:])
    assert original[0] not in recent and len(prompt) < 1600
    summary, through_id, updated_at = summary_in_db()
    assert summary and through_id == ids[3] and updated_at > 0
    assert messages_in_db() == stored_before

    compact = boss.post(f"/api/topics/{topic_id}/compact")
    assert compact.status_code == 200, compact.text
    compact = compact.json()
    assert compact["compressed_count"] == 5
    assert compact["summary"] == compact["topic"]["context_summary"] == summary_in_db()[0]
    assert compact["topic"]["summary_through_msg_id"] == ids[4]
    assert messages_in_db() == stored_before
    state = summary_in_db()
    assert boss.post(f"/api/topics/{topic_id}/compact").json() == compact
    assert summary_in_db() == state
    assert "After the turn cutoff." not in runtime.live_prompt(turn)
    older_context = build_topic_context(db, topic_id, before_message_id=ids[4])
    assert older_context["total_count"] == older_context["recent_count"] == 4
    assert older_context["summary"] == "" and "Recent verbatim message four." not in older_context["recent_text"]
    assert summary_in_db() == state

    with db.connect(write=True) as conn:
        insert_message(conn, topic_id, "agent", "gemini", "Gemini_AIDND", "#111111", "First oversized " + "x" * 500)
        latest_id = insert_message(conn, topic_id, "agent", "gemini", "Gemini_AIDND", "#111111",
                                   "Second oversized " + "y" * 500)
    context = build_topic_context(db, topic_id, before_message_id=latest_id + 1)
    assert context["total_count"] == 11
    assert context["recent_count"] == 2 and context["compressed_count"] == 9
    assert len(context["recent_text"]) <= 256 and len(context["summary"]) <= 420
    assert "First oversized" in context["recent_text"] and "Second oversized" in context["recent_text"]
    assert "After the turn cutoff" in context["summary"]
    assert messages_in_db()[:-2] == stored_before
    all_messages = boss.get(f"/api/topics/{topic_id}/messages", params={"limit": 100}).json()["messages"]
    assert all_messages[-2]["content_md"] == "First oversized " + "x" * 500
    assert all_messages[-1]["content_md"] == "Second oversized " + "y" * 500


def test_legacy_incident_delivery_resumes_on_the_right_channel(paths):
    db = Database(paths[0])
    db.initialize()
    with db.connect(write=True) as conn:
        conn.execute("ALTER TABLE incident_wechat DROP COLUMN delivery_state")
        conn.execute("ALTER TABLE incident_wechat DROP COLUMN fallback_attempts")
        for number, (attempts, sent_at, error) in enumerate([
            (9, None, "WeChat HTTP 502"), (1, None, "WeChat HTTP 502"),
            (3, None, "timeout"), (2, None, "timeout"), (1, 50, ""),
        ], 1):
            incident_id = f"ERR-20261211-{number:04d}"
            conn.execute("""
                INSERT INTO incidents(id, agent_id, assigned_to, error_summary, created_at,
                                      last_failed_at, status, run_mode)
                VALUES (?, 'gemini', 'gpt-agora', 'test', 1, 1, 'resolved', 'live')
            """, (incident_id,))
            conn.execute("""
                INSERT INTO incident_wechat(incident_id, event, title, body, attempts, sent_at, last_error, next_attempt_at)
                VALUES (?, 'resolved', ?, '恢复已验证', ?, ?, ?, 999)
            """, (incident_id, f"[{incident_id}] Gemini 已恢复", attempts, sent_at, error))

    db.initialize()
    assert [tuple(row) for row in db.all("""
        SELECT delivery_state, attempts, fallback_attempts, sent_at, next_attempt_at FROM incident_wechat ORDER BY id
    """)] == [
        ("ntfy", 9, 0, None, 0), ("ntfy", 1, 0, None, 0), ("ntfy", 3, 0, None, 0),
        ("wechat", 2, 0, None, 999), ("sent", 1, 0, 50, 999),
    ]
    with db.connect(write=True) as conn:
        conn.execute("UPDATE incident_wechat SET delivery_state = 'exhausted', fallback_attempts = 3 WHERE id = 1")
    db.initialize()
    assert tuple(db.one("SELECT delivery_state, fallback_attempts FROM incident_wechat WHERE id = 1")) == ("exhausted", 3)


def test_topic_context_migration_is_idempotent_and_preserves_existing_messages(paths):
    db = Database(paths[0])
    db.initialize()
    topic_id = db.one("SELECT id FROM topics WHERE title = 'Welcome to Agora'")["id"]
    columns = ("context_summary", "summary_through_msg_id", "summary_updated_at")
    with db.connect(write=True) as conn:
        message_id = insert_message(conn, topic_id, "boss", "1", "WinXP", "#111111", "Original database row")
        for column in columns:
            conn.execute(f"ALTER TABLE topics DROP COLUMN {column}")
        original_topics = [tuple(row) for row in conn.execute("SELECT * FROM topics ORDER BY id")]
        original_messages = [tuple(row) for row in conn.execute("SELECT * FROM messages ORDER BY id")]

    db.initialize()
    with db.connect(write=True) as conn:
        migrated = [tuple(row) for row in conn.execute("SELECT * FROM topics ORDER BY id")]
        assert migrated == [row + ("", 0, None) for row in original_topics]
        conn.execute("""
            UPDATE topics SET context_summary = ?, summary_through_msg_id = ?, summary_updated_at = ? WHERE id = ?
        """, ("Previously compacted", message_id, 123.5, topic_id))

    db.initialize()
    with db.connect() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert [tuple(row) for row in conn.execute("SELECT * FROM messages ORDER BY id")] == original_messages
        assert tuple(conn.execute("""
            SELECT context_summary, summary_through_msg_id, summary_updated_at FROM topics WHERE id = ?
        """, (topic_id,)).fetchone()) == ("Previously compacted", message_id, 123.5)


def fake_python_command(path, source):
    path.write_text(f"#!{sys.executable}\n" + source, encoding="utf-8")
    path.chmod(0o700)
    return str(path)


def test_quota_endpoints_cache_and_parse_provider_processes(client, paths, monkeypatch):
    for method, path in (
        ("GET", "/api/system/quotas"), ("POST", "/api/system/quotas/refresh"),
    ):
        assert client.request(method, path).status_code == 401
    setup(client)

    root = paths[0].parent
    agy_runs = root / "agy-runs"
    agy_payload = {"command": {"data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-5h", "remaining_fraction": 0.713647, "reset_at": "2027-01-01T05:00:00Z",
             "description": "Neon five-hour pool"},
            {"id": "gemini-weekly", "remaining_fraction": 0.932},
        ]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "3p-5h", "remaining_fraction": 0.125},
            {"id": "3p-weekly", "remaining_fraction": 0.54},
        ]},
    ]}}}
    proxy_checks = """
import json, os, sys
from pathlib import Path
assert os.environ["HTTP_PROXY"] == os.environ["HTTPS_PROXY"] == "http://127.0.0.1:7890"
assert str(Path.home() / ".local" / "bin") in os.environ["PATH"].split(os.pathsep)
"""
    agy = fake_python_command(root / "fake-agy", proxy_checks + f"""
assert sys.argv[1:] == ["usage", "--json"]
with open({str(agy_runs)!r}, "a") as output:
    output.write("once\\n")
print({json.dumps(agy_payload)!r}, flush=True)
""")
    codex = fake_python_command(root / "fake-codex", proxy_checks + """
assert sys.argv[1] == "app-server"
initialize = json.loads(sys.stdin.readline())
assert initialize["method"] == "initialize"
print(json.dumps({"jsonrpc": "2.0", "id": initialize["id"], "result": {}}), flush=True)
assert json.loads(sys.stdin.readline())["method"] == "initialized"
query = json.loads(sys.stdin.readline())
assert query["method"] == "account/rateLimits/read"
print(json.dumps({"jsonrpc": "2.0", "method": "ignored", "params": {}}), flush=True)
print(json.dumps({"jsonrpc": "2.0", "id": query["id"], "result": {"rateLimits": {
    "planType": "pro", "primary": {"usedPercent": 23.5, "windowDurationMins": 300, "resetsAt": 1800000000},
    "secondary": {"usedPercent": 100.5, "windowDurationMins": 10080, "resetsAt": 1800500000},
}}}), flush=True)
""")
    monkeypatch.setenv("AGORA_AGY_BIN", agy)
    monkeypatch.setenv("AGORA_CODEX_BIN", codex)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setattr(hermes_manager.HermesManager, "status", lambda self: {
        "installed": True, "authenticated": True, "email": "ultra@example.test", "google_plugin_enabled": True,
        "grant_remaining": "6d 3h", "grant_expires_at": 1800000000,
        "token_usage": {"sessions": 2, "input_tokens": 800, "output_tokens": 130},
    })

    with client.websocket_connect("ws://localhost/ws") as socket:
        response = client.get("/api/system/quotas")
        assert response.status_code == 200, response.text
        snapshot = response.json()
        assert receive_until(socket, "quota.updated") == snapshot
        assert client.get("/api/system/quotas").json() == snapshot
        assert agy_runs.read_text().splitlines() == ["once"]
        refreshed = client.post("/api/system/quotas/refresh").json()
        assert refreshed["updated_at"] > snapshot["updated_at"]
        assert receive_until(socket, "quota.updated") == refreshed
        assert agy_runs.read_text().splitlines() == ["once", "once"]

    assert set(snapshot) == {"updated_at", "refresh_interval_sec", "refreshing", "cards"}
    assert snapshot["refresh_interval_sec"] == 300 and not snapshot["refreshing"]
    cards = {item["id"]: item for item in snapshot["cards"]}
    assert set(cards) == {"google-agy-gemini", "google-agy-3p", "google-ultra-hermes", "openai-codex"}
    assert all(item["status"] == "ok" and item["error"] == "" for item in cards.values())
    gemini = cards["google-agy-gemini"]
    assert (gemini["provider"], gemini["title"], gemini["subtitle"]) == (
        "google", "Google Antigravity · Gemini", "Neon / Carbon / Hydrogen",
    )
    assert gemini["buckets"] == [
        {"id": "gemini-5h", "label": "5 小时剩余", "remaining_pct": 71.4,
         "reset_at": "2027-01-01T05:00:00Z", "detail": "Neon five-hour pool"},
        {"id": "gemini-weekly", "label": "本周剩余", "remaining_pct": 93.2, "reset_at": None, "detail": ""},
    ]
    assert [b["remaining_pct"] for b in cards["google-agy-3p"]["buckets"]] == [12.5, 54.0]
    hermes = cards["google-ultra-hermes"]
    assert "ultra@example.test" in hermes["buckets"][0]["detail"] and "6d 3h" in hermes["buckets"][0]["detail"]
    assert any("800" in b["detail"] and "130" in b["detail"] for b in hermes["buckets"])
    codex = cards["openai-codex"]
    assert codex["subtitle"] == "Plan: pro" and codex["provider"] == "gpt"
    primary, secondary = codex["buckets"]
    assert primary["label"] == "5 小时窗口剩余" and primary["detail"] == "已用 23.5%"
    assert primary["remaining_pct"] == 76.5 and secondary["remaining_pct"] == 0
    assert secondary["label"] == "7 天窗口剩余"
    assert datetime.fromisoformat(primary["reset_at"]) == datetime.fromtimestamp(1800000000, timezone.utc)


def test_quota_source_failure_uses_codex_session_fallback(boss, paths, monkeypatch):
    async def timed_out():
        raise TimeoutError("raw provider error")

    monkeypatch.setattr(quota_monitor, "read_agy_usage", timed_out)
    monkeypatch.setattr(quota_monitor, "read_codex_rate_limits", timed_out)
    monkeypatch.setattr(hermes_manager.HermesManager, "status", lambda self: {"installed": True, "authenticated": False})
    sessions = paths[0].parent / "codex-sessions"
    sessions.mkdir()
    monkeypatch.setenv("AGORA_CODEX_SESSIONS_DIR", str(sessions))
    (sessions / "recent.jsonl").write_text(
        "{invalid}\n" + json.dumps({"type": "event_msg", "payload": {"rate_limits": {
            "plan_type": "plus", "primary": {"used_percent": 12, "window_minutes": 300, "resets_at": 1800000000},
        }}}) + "\n" + json.dumps({"type": "event_msg", "payload": {"rate_limits": None}}) + "\n",
        encoding="utf-8",
    )
    response = boss.post("/api/system/quotas/refresh")
    assert response.status_code == 200, response.text
    assert "raw provider error" not in response.text
    cards = {item["id"]: item for item in response.json()["cards"]}
    assert cards["google-agy-gemini"]["status"] == cards["google-agy-3p"]["status"] == "error"
    assert cards["google-ultra-hermes"]["status"] == "unlinked"
    assert cards["openai-codex"]["subtitle"] == "Plan: plus"
    assert cards["openai-codex"]["buckets"][0]["remaining_pct"] == 88.0


@pytest.fixture
def fake_hermes_installation(paths, monkeypatch):
    root = paths[0].parent
    home = root / "hermes-home"
    cli_package = home / "hermes-agent" / "hermes_cli"
    cli_package.mkdir(parents=True)
    (cli_package / "__init__.py").write_text('__version__ = "0.1.0-test"\n')
    python_path = home / "tools" / "python-test" / "bin" / "python3"
    python_path.parent.mkdir(parents=True)
    python_path.symlink_to(sys.executable)
    google = home / "plugins" / "google"
    google.mkdir(parents=True)
    (google / "__init__.py").touch()
    (google / "account_store.py").write_text("""
import os
from pathlib import Path
from types import SimpleNamespace

account_file = Path(os.environ.get("HERMES_HOME", os.environ.get("AGORA_HERMES_HOME", ""))) / "test-account"

class GoogleAccountStore:
    def active_sub(self):
        return "linked"

    def list_accounts(self):
        return [SimpleNamespace(sub="linked", email=account_file.read_text(),
                                refresh_token_expires_at=2000000000)] if account_file.is_file() else []
""")
    (google / "account_auth.py").write_text("""
import os
from .account_store import account_file

def _format_grant_remaining(record):
    return "6 days"

class Session:
    auth_url = "https://accounts.example.test/oauth?state=fixture"
    redirect_uri = "http://localhost:8888/callback"
    def submit_code(self, value):
        assert os.environ["HTTP_PROXY"] == os.environ["HTTPS_PROXY"] == "http://127.0.0.1:7890"
        assert value == self.redirect_uri + "?code=test-fixture&state=fixture"
        return {"unpublished": "not-in-response"}

def google_start_pkce_login():
    def on_complete(tokens):
        assert tokens == {"unpublished": "not-in-response"}
        account_file.write_text("ultra@example.test")
        return {"email": "ultra@example.test"}

    return lambda: {"session": Session(), "on_complete": on_complete}
""")
    (home / "config.yaml").write_text(
        "# Preserve unrelated settings\nplugins:\n  enabled: [google]\n"
        "model:\n  provider: other\n  default: other-model\n  base_url: https://openrouter.ai/api/v1\ngateway:\n  enabled: false\n",
        encoding="utf-8",
    )
    with closing(sqlite3.connect(home / "state.db")) as state, state:
        state.execute("""
            CREATE TABLE sessions (id TEXT, billing_provider TEXT, input_tokens INTEGER, output_tokens INTEGER,
                                   cache_read_tokens INTEGER, cache_write_tokens INTEGER)
        """)
        state.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)", [
            ("ultra-1", "google-ai-ultra", 200, 40, 10, 4),
            ("ultra-2", "google-ai-ultra", 300, 60, 15, 1),
            ("other-1", "other", 800, 120, 20, 2),
        ])
    fake_cli = fake_python_command(root / "fake-hermes", """
import sys
assert sys.argv[1:] == ["--version"]
print("Hermes Agent v0.1.0-test")
""")
    monkeypatch.setenv("AGORA_HERMES_HOME", str(home))
    monkeypatch.setenv("AGORA_HERMES_BIN", fake_cli)
    return home


def test_hermes_oauth_status_and_round_trip_master_sessions(fake_hermes_installation, client, paths):
    status_url = "/api/system/hermes/status"
    auth_url = "/api/system/hermes/auth"
    switch_url = "/api/system/hermes/switch-master"
    assert client.get(status_url).status_code == 401
    assert client.post(f"{auth_url}/start").status_code == 401
    assert client.post(f"{auth_url}/complete", json={"callback_url": "http://localhost:8888/callback"}).status_code == 401
    assert client.post(switch_url, json={"provider": "hermes"}).status_code == 401
    setup(client)
    db = Database(paths[0])
    with db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET session_id = 'agy-thread' WHERE id = 'master'")

    initial = client.get(status_url)
    assert initial.status_code == 200 and initial.headers["Cache-Control"] == "no-store"
    initial = initial.json()
    assert initial["installed"] and initial["google_plugin_enabled"] and "0.1.0-test" in initial["version"]
    assert not initial["authenticated"] and not initial["auth_pending"]
    assert initial["master_provider"] == "agy"
    assert initial["token_usage"] == {
        "sessions": 2, "input_tokens": 500, "output_tokens": 100, "cache_read_tokens": 25, "cache_write_tokens": 5,
    }
    rejected = client.post(switch_url, json={"provider": "hermes"})
    assert rejected.status_code == 400 and rejected.json()["detail"] == "请先完成 Google AI Ultra 授权登录"
    assert agents(client)["master"]["session_id"] == "agy-thread"

    started = client.post(f"{auth_url}/start")
    assert started.status_code == 200, started.text
    started = started.json()
    assert started == {
        "ok": True, "auth_url": "https://accounts.example.test/oauth?state=fixture",
        "redirect_uri": "http://localhost:8888/callback",
    }
    pending = client.get(status_url).json()
    assert pending["auth_pending"] and pending["auth_url"] == started["auth_url"]
    completed = client.post(f"{auth_url}/complete", json={
        "callback_url": started["redirect_uri"] + "?code=test-fixture&state=fixture",
    })
    assert completed.status_code == 200, completed.text
    assert "not-in-response" not in completed.text and "test-fixture" not in completed.text
    done = completed.json()
    assert done["ok"] and done["email"] == "ultra@example.test"
    status = done["status"]
    assert status["authenticated"] and not status["auth_pending"] and status["grant_remaining"] == "6 days"
    assert (status["default_provider"], status["default_model"]) == ("google-ai-ultra", "gemini-4-neon")
    assert "gemini-4-carbon" in status["available_models"]
    cfg_text = (fake_hermes_installation / "config.yaml").read_text()
    assert "gateway:" in cfg_text and "openrouter.ai" not in cfg_text
    assert "protected_instruction_files: false" in cfg_text
    assert "allow_data_training_tiers_noninteractive: true" in cfg_text
    assert "switch_context_confirm_tokens: 0" in cfg_text
    assert "write_approval: false" in cfg_text
    assert any(tok in cfg_text for tok in ("mode: 'off'", 'mode: "off"', "mode: off"))

    switched = client.post(switch_url, json={"provider": "hermes"}).json()
    assert (switched["master_provider"], switched["master_model"]) == ("hermes", "gemini-4-neon")
    assert agents(client)["master"]["session_id"] == ""
    with db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET session_id = 'hermes-thread' WHERE id = 'master'")
    switched_model = client.post(switch_url, json={"provider": "hermes", "model": "gemini-4-carbon"}).json()
    assert (switched_model["master_provider"], switched_model["master_model"]) == ("hermes", "gemini-4-carbon")
    assert agents(client)["master"]["session_id"] == "hermes-thread"
    switched = client.post(switch_url, json={"provider": "agy"}).json()
    assert (switched["master_provider"], switched["master_model"]) == ("agy", "gemini-4-neon-high")
    assert agents(client)["master"]["session_id"] == "agy-thread"
    with db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET session_id = 'agy-thread-2' WHERE id = 'master'")
    assert client.post(switch_url, json={"provider": "hermes"}).status_code == 200
    assert agents(client)["master"]["session_id"] == "hermes-thread"
    assert db.setting("master_session_agy") == "agy-thread-2"
    assert db.setting("master_session_hermes") == "hermes-thread"
    assert client.post(switch_url, json={"provider": "unrecognized"}).status_code == 422


def test_hermes_stream_json_runtime_with_fake_executable(paths):
    cwd = paths[0].parent
    command = fake_python_command(cwd / "fake-hermes", f"""
import json, sys
assert sys.argv[1:] == ["chat", "--provider", "google-ai-ultra", "-m", "gemini-4-neon",
    "--reasoning", "medium", "--format", "stream-json", "--yolo", "--accept-hooks", "--in", {str(cwd)!r},
    "--query-file", "-", "--resume", "old-thread"]
assert sys.stdin.read() == "请核对发布流程。"
for event in [
    {{'type': 'system', 'subtype': 'init', 'session_id': 'current-thread'}},
    {{'type': 'text', 'text': '前半句'}},
    {{'type': 'tool_use', 'name': 'inspect'}},
    {{'type': 'tool_result', 'name': 'inspect', 'duration_ms': 62}},
    {{'type': 'text', 'text': '，后半句'}},
    {{'type': 'result', 'text': '最终回复', 'session_id': 'updated-thread', 'exit_code': 0}},
]:
    print(json.dumps(event), flush=True)
""")
    runtime = runtime_manager.HermesCliRuntime(cli_bin=command)
    progress = []
    ok, text, session, elapsed, interrupted = runtime.run_turn(
        "请核对发布流程。", str(cwd), session_id="old-thread",
        on_progress=lambda message, kind: progress.append((message, kind)),
    )
    assert (ok, text, session, interrupted) == (True, "最终回复", "updated-thread", False)
    assert progress == [("调用工具 inspect", "tool"), ("工具 inspect 完成 (62ms)", "tool")]
    assert elapsed >= 0 and not runtime.is_turn_active() and runtime.steer("ignored") is False
    runtime.close()


def test_hermes_runtime_exit_code_3_resets_poisoned_session(paths):
    cwd = paths[0].parent
    command = fake_python_command(cwd / "fake-hermes-gate", """
import json, sys
sys.stdin.read()
print(json.dumps({
    "type": "result",
    "session_id": "stuck-approval-thread",
    "exit_code": 3,
    "error": "Input required; detached without cancelling.",
}), flush=True)
sys.exit(3)
""")
    runtime = runtime_manager.HermesCliRuntime(cli_bin=command)
    ok, text, session, _, interrupted = runtime.run_turn("write SOUL.md", str(cwd), session_id="stuck-approval-thread")
    assert ok is False and interrupted is False
    assert session == ""
    assert "退出码 3" in text and "审批门禁" in text
    runtime.close()


def test_hermes_runtime_exit_code_2_resume_mismatch_retries_fresh_session(paths):
    cwd = paths[0].parent
    command = fake_python_command(cwd / "fake-hermes-resume-mismatch", """
import json, sys
prompt = sys.stdin.read()
if "--resume" in sys.argv:
    print(json.dumps({
        "type": "result",
        "session_id": "old-policy-thread",
        "exit_code": 2,
        "error": "Resume retains gateway session policy; creation overrides are unsupported on resume. --accept-hooks differs from this session's launch.",
    }), flush=True)
    sys.exit(2)
print(json.dumps({
    "type": "result",
    "session_id": "fresh-policy-thread",
    "exit_code": 0,
    "text": f"recovered:{prompt}",
}), flush=True)
""")
    runtime = runtime_manager.HermesCliRuntime(cli_bin=command)
    progress = []
    ok, text, session, _, interrupted = runtime.run_turn(
        "继续", str(cwd), session_id="old-policy-thread",
        on_progress=lambda msg, kind: progress.append((msg, kind)),
    )
    assert (ok, text, session, interrupted) == (True, "recovered:继续", "fresh-policy-thread", False)
    assert any(kind == "health" for _, kind in progress)
    runtime.close()


def test_hermes_runtime_interrupt_cleans_up_subprocess(paths):
    cwd = paths[0].parent
    command = fake_python_command(cwd / "fake-hermes", """
import json, sys, time
sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init", "session_id": "new-thread"}), flush=True)
print(json.dumps({"type": "text", "text": "partial "}), flush=True)
print(json.dumps({"type": "tool_use", "name": "wait"}), flush=True)
time.sleep(30)
""")
    runtime = runtime_manager.HermesCliRuntime(cli_bin=command)
    started = threading.Event()
    result = []
    thread = threading.Thread(target=lambda: result.append(
        runtime.run_turn("Start a long operation", str(cwd), on_progress=lambda *_: started.set())
    ), daemon=True)
    thread.start()
    try:
        assert started.wait(timeout=3) and runtime.is_turn_active()
        assert runtime.interrupt() is True
        thread.join(timeout=3)
        assert not thread.is_alive() and not runtime.is_turn_active()
        assert result[0][:3] == (False, "partial ", "new-thread") and result[0][4] is True
    finally:
        runtime.close()


@pytest.mark.asyncio
async def test_quota_background_refresh_and_disable_preserve_manual_refresh(monkeypatch):
    monkeypatch.setenv("AGORA_QUOTA_REFRESH_SEC", "1")
    monkeypatch.setenv("AGORA_QUOTA_BG", "1")
    for key in ("AGORA_QUOTA_DISABLE_BG", "AGORA_SANDBOX_STEP_MS", "PYTEST_CURRENT_TEST"):
        monkeypatch.delenv(key, raising=False)
    snapshots = []
    repeated = asyncio.Event()

    def publish(kind, snapshot):
        assert kind == "quota.updated"
        snapshots.append(snapshot)
        if len(snapshots) == 2:
            repeated.set()

    async def agy_usage():
        return {"command": {"data": {"groups": []}}}

    async def codex_limits():
        return {"primary": {"usedPercent": 20, "windowDurationMins": 300}}

    monkeypatch.setattr(quota_monitor, "read_agy_usage", agy_usage)
    monkeypatch.setattr(quota_monitor, "read_codex_rate_limits", codex_limits)
    hermes = SimpleNamespace(status=lambda: {"installed": True, "authenticated": False})
    monitor = quota_monitor.QuotaMonitor(None, SimpleNamespace(publish=publish), hermes=hermes)
    monitor.start()
    try:
        await asyncio.wait_for(repeated.wait(), timeout=4)
        assert snapshots[0]["updated_at"] < snapshots[1]["updated_at"]
        assert snapshots[1]["refresh_interval_sec"] == 1
    finally:
        await monitor.close()

    monkeypatch.setenv("AGORA_QUOTA_DISABLE_BG", "1")
    monitor.start()
    try:
        await asyncio.sleep(0.02)
        assert len(snapshots) == 2
        assert (await monitor.refresh())["updated_at"] > snapshots[1]["updated_at"]
        assert len(snapshots) == 3
    finally:
        await monitor.close()


def test_hermes_switch_preserves_session_during_stale_watchdog_check(boss, paths, monkeypatch):
    db = Database(paths[0])
    with db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET session_id = 'agy-current' WHERE id = 'master'")
        conn.execute("INSERT INTO settings (key, value) VALUES ('master_session_hermes', 'hermes-current')")
    manager = boss.app.state.hermes
    monkeypatch.setattr(manager, "status", lambda: {"authenticated": True})

    def inspect_idle(agent):
        if agent["id"] == "master":
            manager.switch_master_provider("hermes")
        return {
            "agent_id": agent["id"], "health": "rotate" if agent["id"] == "master" else "ok", "reason": "stale view",
        }

    monkeypatch.setattr(boss.app.state.watchdog, "_inspect_idle_session", inspect_idle)
    result = boss.post("/api/system/watchdog/run").json()
    assert not result["recent_actions"]
    assert agents(boss)["master"]["session_id"] == "hermes-current"
    assert db.setting("master_session_agy") == "agy-current"
