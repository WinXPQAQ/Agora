import asyncio
import json
import os
import secrets
import stat
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

from scripts import qq_bridge as qq
from .test_api import boss, client, paths, serve_test_app, wait_for

HEADERS = {"X-Agora-Bridge-Secret": "local-test"}


def account(path, master=""):
    path.write_text(json.dumps({
        "app_id": "12345", "app_secret": secrets.token_hex(16), "master_openid": master,
        "api_base": "https://api.sgroup.qq.com", "custom": True,
    }))
    path.chmod(0o600)


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    path = tmp_path / "bot.json"
    account(path)
    state = SimpleNamespace(path=path, tokens=0, pushes=[], inbound=[], send_status=200, receipts=[],
                            records=[], record_status=200,
                            reply="## **处理完成**", token="", auth_ok=True)

    def official(req):
        if str(req.url) == qq.TOKEN_URL:
            state.tokens += 1
            state.token = secrets.token_hex(16)
            body = json.loads(req.content)
            state.auth_ok &= (body.get("appId") == "12345"
                              and body.get("clientSecret") == json.loads(path.read_text()).get("app_secret"))
            return httpx.Response(200, json={"access_token": state.token, "expires_in": "7200"})
        state.auth_ok &= req.headers.get("Authorization") == "QQBot " + state.token
        if req.url.path == "/gateway":
            return httpx.Response(200, json={"url": "wss://gateway.qq.com/"})
        state.pushes.append((req.url.path, json.loads(req.content)))
        if state.receipts:
            return state.receipts.pop(0)
        return httpx.Response(state.send_status, json={"id": "sent", "message": state.token})

    def internal(req):
        assert req.headers["X-Agora-Bridge-Secret"] == "local-test"
        if req.url.path == "/api/internal/qq/push-record":
            state.records.append(json.loads(req.content))
            return httpx.Response(state.record_status, json={"message_id": 96, "topic_id": 29})
        if req.url.path == "/api/internal/qq/inbound":
            state.inbound.append(json.loads(req.content))
            return httpx.Response(200, json={"topic_id": 29, "message_id": 106 + 2 * len(state.inbound)})
        assert req.url.path == "/api/internal/qq/reply"
        assert req.url.params["topic_id"] == "29"
        source = int(req.url.params["after_message_id"])
        return httpx.Response(200, json={"found": True, "status": "done", "content_md": state.reply,
                                         "message_id": source + 1})

    async with (httpx.AsyncClient(transport=httpx.MockTransport(official)) as http,
                httpx.AsyncClient(base_url="http://hq.test", transport=httpx.MockTransport(internal)) as hq,
                httpx.AsyncClient(base_url="http://bridge.test", transport=httpx.ASGITransport(app=qq.app)) as api):
        state.api = api
        state.client = qq.QQClient(path, http)
        state.runtime = qq.BridgeRuntime(state.client, hq, "local-test")
        monkeypatch.setattr(qq.app.state, "runtime", state.runtime, raising=False)
        try:
            yield state
        finally:
            await state.runtime.stop()
            assert state.auth_ok


@pytest.mark.asyncio
async def test_token_refresh_five_minutes_early_and_concurrent_requests(env, monkeypatch):
    clock = SimpleNamespace(now=3000)
    monkeypatch.setattr(qq, "time", SimpleNamespace(monotonic=lambda: clock.now))
    await asyncio.gather(*(env.client.authorize() for _ in range(8)))
    assert env.tokens == 1
    clock.now += 6899
    await env.client.authorize()
    assert env.tokens == 1
    clock.now += 1
    await asyncio.gather(*(env.client.authorize() for _ in range(8)))
    assert env.tokens == 2


def event(user="master", msg_id="c2c-1", text="请汇报", timestamp=None):
    return {"id": msg_id, "author": {"user_openid": user}, "content": text, "timestamp": timestamp}


def test_scene_indices_preserve_padding_and_ignore_unrelated_fields():
    scene = {"ext": [None, {}, "unrelated=ignore", "ref_msg_idx=REFIDX_old=", "msg_idx=REFIDX_new=="]}
    assert qq.extract_message_scene_fields({"message_scene": scene}) == ("REFIDX_new==", "REFIDX_old=")
    for bad in [None, [], {"ext": "msg_idx=broken"}, {"ext": [123, "unrelated"]}]:
        assert qq.extract_message_scene_fields({"message_scene": bad}) == ("", "")


@pytest.mark.asyncio
async def test_c2c_user_and_bot_quotes_survive_restart_and_fall_back_to_message_id(env):
    env.receipts.append(httpx.Response(200, json={"id": "bot-1", "ext_info": {"ref_idx": "REFIDX_bot=="}}))
    env.runtime.handle_message({**event(), "message_scene": {"ext": ["msg_idx=REFIDX_user=", "auth_token=ignore"]}})
    await asyncio.gather(*env.runtime.tasks)
    assert env.pushes[0][1]["message_reference"] == {"message_id": "REFIDX_user="}
    assert "ignore" not in (env.path.parent / "qq-bridge-state.json").read_text()

    restored = qq.QQClient(env.path, env.client.http)
    runtime = qq.BridgeRuntime(restored, env.runtime.agora, "local-test")
    for index, (ref, fallback, target) in enumerate([
        ("REFIDX_user=", "bot-1", 108), ("REFIDX_bot==", "", 109),
        ("TMP_unknown", "c2c-1", 108), ("", "bot-1", 109), ("expired", "", None),
    ], 2):
        runtime.handle_message({**event(msg_id=f"c2c-{index}"), "message_scene": {"ext": [f"ref_msg_idx={ref}"]},
                                "message_reference": {"message_id": fallback}})
        await asyncio.gather(*runtime.tasks)
        assert env.inbound[-1].get("reply_to_message_id") == target
        assert "message_reference" not in env.pushes[-1][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("rejection", [httpx.Response(400), httpx.Response(200, json={"code": 40001})])
async def test_reference_rejected_resends_first_chunk_only_and_remembers_all_chunks(env, rejection):
    env.reply = "甲" * 2100
    env.receipts.extend([rejection, httpx.Response(200, json={"id": "part1", "msg_idx": "REFIDX_first"}),
                         httpx.Response(200, json={"id": "part2", "ext_info": {"msg_idx": "REFIDX_second"}})])
    env.runtime.handle_message({**event(), "message_scene": {"ext": ["msg_idx=REFIDX_original"]}})
    await asyncio.gather(*env.runtime.tasks)
    first, retry, rest = [payload for _, payload in env.pushes]
    assert first == {**retry, "message_reference": {"message_id": "REFIDX_original"}}
    assert retry["msg_seq"] == 1 and rest["msg_seq"] == 2
    assert "message_reference" not in retry and "message_reference" not in rest
    assert retry["content"] + rest["content"] == env.reply
    assert all(env.client.references.resolve(key) == 109 for key in ("part1", "part2", "REFIDX_first", "REFIDX_second"))


@pytest.mark.asyncio
async def test_ambiguous_send_failure_does_not_repeat_the_message(env):
    env.client.bind("master")
    env.send_status = 502
    with pytest.raises(qq.BridgeError, match="502"):
        await env.client.send_text("ack", msg_idx="REFIDX_quote")
    assert len(env.pushes) == 1


@pytest.mark.asyncio
async def test_back_to_back_quote_waits_for_first_commit_and_recovers_from_stale_target(env):
    submissions = []

    async def route(request):
        body = json.loads(request.content)
        submissions.append(body)
        if body["msg_id"] == "first":
            await asyncio.sleep(0)  # Let the next event arrive while the first is committing.
        elif "reply_to_message_id" in body:
            return httpx.Response(422, json={"detail": "Reply must reference a message in the same topic"})
        return httpx.Response(200, json={"topic_id": 29, "message_id": len(submissions), "dispatch": "paused"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(route), base_url="http://hq.test") as hq:
        runtime = qq.BridgeRuntime(env.client, hq, "local-test")
        runtime.handle_message({**event(msg_id="first"), "message_scene": {"ext": ["msg_idx=REFIDX_first"]}})
        runtime.handle_message({**event(msg_id="second"), "message_scene": {"ext": ["ref_msg_idx=REFIDX_first"]}})
        await asyncio.gather(*runtime.tasks)
    assert submissions[1:] == [
        {"msg_id": "second", "text": "请汇报", "reply_to_message_id": 1},
        {"msg_id": "second", "text": "请汇报"},
    ]
    assert len(env.pushes) == 2 and env.client.references.resolve("second") == 3


@pytest.mark.asyncio
async def test_push_refs_reuse_id_or_record_one_standalone_alert_without_resending(env):
    env.client.bind("master")
    for idx in range(4):
        env.receipts.append(httpx.Response(200, json={"id": f"sent-{idx}", "ext_info": {"ref_idx": f"REFIDX_{idx}"}}))
    result = await env.api.post("/push", headers=HEADERS, json={"body": "linked", "agora_message_id": 71})
    assert result.status_code == 200 and not env.records
    assert env.client.references.resolve("REFIDX_0") == 71
    text = "提醒" * 1000
    result = await env.api.post("/push", headers=HEADERS, json={"body": text})
    assert result.json() == {"ok": True, "chunks": 2} and env.records == [{"text": text}]
    assert env.client.references.resolve("REFIDX_1") == env.client.references.resolve("sent-2") == 96
    env.record_status = 503
    result = await env.api.post("/push", headers=HEADERS, json={"body": "already delivered"})
    assert result.status_code == 200 and len(env.pushes) == 4
    assert env.client.references.resolve("REFIDX_3") is None
    env.runtime.handle_message({**event(), "message_scene": {"ext": ["ref_msg_idx=REFIDX_2"]}})
    await asyncio.gather(*env.runtime.tasks)
    assert env.inbound[-1]["reply_to_message_id"] == 96


@pytest.mark.asyncio
async def test_bind_first_sender_persist_and_filter_strangers_and_duplicates(env):
    env.runtime.handle_message({"author": {}, "id": "bad", "content": "ignore"})
    assert not env.client.master
    env.runtime.handle_message(event())
    env.runtime.handle_message(event())
    env.runtime.handle_message(event("stranger", "intruder"))
    await asyncio.gather(*env.runtime.tasks)
    assert stat.S_IMODE(env.path.stat().st_mode) == 0o600
    assert json.loads(env.path.read_text())["master_openid"] == "master"
    assert json.loads(env.path.read_text())["custom"]
    assert not qq.QQClient(env.path, env.client.http).bind("stranger")
    assert env.inbound == [{"msg_id": "c2c-1", "text": "请汇报"}]
    assert env.pushes == [("/v2/users/master/messages",
                           {"content": "处理完成", "msg_type": 0, "msg_id": "c2c-1", "msg_seq": 1})]


@pytest.mark.asyncio
async def test_long_passive_reply_sequence_and_expired_active_reply(env):
    env.reply = "## **报告**\n" + "甲" * 6500
    env.runtime.handle_message(event(timestamp=time.time() - 2940))
    await asyncio.gather(*env.runtime.tasks)
    chunks = [payload for _, payload in env.pushes]
    assert [p.get("msg_seq") for p in chunks] == [1, 2, 3, 4, None]
    assert all(p["msg_id"] == "c2c-1" for p in chunks[:4]) and "msg_id" not in chunks[4]
    assert all(len(p["content"]) <= 1600 for p in chunks)
    assert "".join(p["content"] for p in chunks) == "报告\n" + "甲" * 6500
    env.reply = "late"
    env.runtime.handle_message(event(msg_id="old", timestamp=time.time() - 3000))
    await asyncio.gather(*env.runtime.tasks)
    assert env.pushes[-1][1] == {"content": "late", "msg_type": 0}


@pytest.mark.asyncio
async def test_push_auth_unbound_proactive_chunks_and_redacted_error(env, caplog):
    api = env.api
    assert (await api.post("/push", json={"body": "hello"})).status_code == 403
    result = await api.post("/push", headers=HEADERS, json={"body": "hello"})
    assert result.status_code == 503 and result.json()["detail"] == qq.UNBOUND
    assert not env.pushes
    env.client.bind("master")
    result = await api.post("/push", headers=HEADERS, json={"title": "测试", "body": "x" * 2000})
    assert result.json() == {"ok": True, "chunks": 2}
    assert all(set(p) == {"content", "msg_type"} for _, p in env.pushes)
    env.send_status = 400
    result = await api.post("/push", headers=HEADERS, json={"body": "test"})
    assert result.status_code == 502 and result.json()["detail"] == "QQ send HTTP 400"
    status = await api.get("/health")
    assert status.json()["target_bound"]
    output = result.text + status.text + caplog.text
    clean = all(value not in output for value in (env.token, env.client.account["app_secret"]))
    assert clean


class Socket:
    def __init__(self, env, interval=5000):
        self.env = env
        self.frames = asyncio.Queue()
        self.frames.put_nowait({"op": 10, "d": {"heartbeat_interval": interval}})
        self.sent = asyncio.Queue()

    async def recv(self):
        return json.dumps(await self.frames.get())

    async def send(self, raw):
        frame = json.loads(raw)
        if frame["op"] in (2, 6):
            self.env.auth_ok &= frame["d"].pop("token") == "QQBot " + self.env.token
        self.sent.put_nowait(frame)


@pytest.mark.asyncio
async def test_gateway_identify_heartbeat_resume_replay_and_invalid_session(env):
    rt = env.runtime
    ws = Socket(env, interval=100)
    ws.frames.put_nowait({"op": 0, "t": "READY", "s": 1, "d": {"session_id": "session"}})
    ws.frames.put_nowait({"op": 0, "t": "C2C_MESSAGE_CREATE", "s": 2, "d": event()})
    task = asyncio.create_task(rt.gateway_session(ws))
    async with asyncio.timeout(2):
        assert await ws.sent.get() == {"op": 2, "d": {"intents": 1 << 25, "shard": [0, 1]}}
        assert await ws.sent.get() == {"op": 1, "d": 2}
        assert rt.status()["ok"]
        ws.frames.put_nowait({"op": 11})
        ws.frames.put_nowait({"op": 7})
        await task

    ws = Socket(env)
    ws.frames.put_nowait({"op": 0, "t": "C2C_MESSAGE_CREATE", "s": 2, "d": event()})
    ws.frames.put_nowait({"op": 0, "t": "RESUMED", "s": 3})
    ws.frames.put_nowait({"op": 1})
    ws.frames.put_nowait({"op": 9, "d": False})
    await rt.gateway_session(ws)
    assert ws.sent.get_nowait() == {"op": 6, "d": {"session_id": "session", "seq": 2}}
    assert ws.sent.get_nowait() == {"op": 1, "d": 3}
    assert not rt.session_id and rt.seq is None
    await asyncio.gather(*rt.tasks)
    assert len(env.inbound) == len(env.pushes) == 1


@pytest.mark.asyncio
async def test_missing_heartbeat_ack_reconnects(env):
    ws = Socket(env, interval=10)
    with pytest.raises(qq.BridgeError, match="heartbeat"):
        await asyncio.wait_for(env.runtime.gateway_session(ws), 1)


def test_hq_bridge_queued_reply_correlation_idempotency_and_wechat(boss, monkeypatch):
    monkeypatch.setenv("AGORA_QQ_BRIDGE_SECRET", "local-test")
    monkeypatch.setenv("AGORA_WECHAT_BRIDGE_SECRET", "wechat-test")
    wechat = {"X-Agora-Bridge-Secret": "wechat-test"}
    payload = {"msg_id": "1", "text": "first"}
    assert boss.post("/api/internal/qq/inbound", headers=wechat, json=payload).status_code == 403
    one = boss.post("/api/internal/qq/inbound", headers=HEADERS, json=payload).json()
    duplicate = boss.post("/api/internal/qq/inbound", headers=HEADERS, json=payload).json()
    assert duplicate["duplicate"] and duplicate["message_id"] == one["message_id"]
    two = boss.post("/api/internal/wechat/inbound", headers=wechat, json={"text": "second"}).json()
    assert two["topic_id"] == one["topic_id"]
    db = boss.app.state.db
    assert db.one("SELECT default_topic_id FROM channels WHERE slug='dm-master'")[0] == one["topic_id"]
    assert db.one("SELECT content_md FROM messages WHERE id=?", (one["message_id"],))[0] == "[QQ] first"
    assert db.one("SELECT COUNT(*) FROM qq_inbound")[0] == 1
    wait_for(lambda: db.one("SELECT COUNT(*) FROM messages WHERE reply_to_message_id IN (?, ?) AND status='done'",
                            (one["message_id"], two["message_id"]))[0] == 2)
    for source, headers, row, text in [("qq", HEADERS, one, "[QQ] first"), ("wechat", wechat, two, "[微信] second")]:
        params = {"topic_id": row["topic_id"], "after_message_id": row["message_id"]}
        url = f"/api/internal/{source}/reply"
        assert boss.get(url, params=params).status_code == 403
        result = boss.get(url, params=params, headers=headers).json()
        assert result["found"] and text in result["content_md"]
        params["after_message_id"] = two["message_id"] if source == "qq" else one["message_id"]
        assert not boss.get(url, params=params, headers=headers).json()["found"]


@pytest.mark.asyncio
async def test_unauthorized_invalidates_token_only_once(env):
    env.client.bind("master")
    env.send_status = 401
    with pytest.raises(qq.BridgeError, match="401"):
        await env.client.send_text("test")
    assert env.tokens == 2 and len(env.pushes) == 2


def test_bridge_lifespan_websocket_hq_round_trip_and_symlink_ping(paths, monkeypatch):
    """Run both ASGI apps with local HTTP and WebSocket sockets. Only QQ is simulated."""
    import websockets
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect
    from backend.app import create_app

    root = paths[0].parent
    path = root / "bot.json"
    account(path)
    secret = root / "bridge.secret"
    secret.write_text("local-test")
    monkeypatch.setenv("AGORA_QQ_CONFIG", str(path))
    monkeypatch.setenv("AGORA_QQ_BRIDGE_SECRET_FILE", str(secret))
    monkeypatch.delenv("AGORA_QQ_BRIDGE_SECRET", raising=False)
    token = secrets.token_hex(16)
    platform = FastAPI()
    outgoing = []
    identified = []

    @platform.websocket("/gateway")
    async def gateway(socket: WebSocket):
        await socket.accept()
        await socket.send_json({"op": 10, "d": {"heartbeat_interval": 300}})
        auth = await socket.receive_json()
        identified.append(auth["op"] == 2 and auth["d"]["token"] == "QQBot " + token)
        await socket.send_json({"op": 0, "s": 1, "t": "READY", "d": {"session_id": "test-session"}})
        for seq in (2, 3):
            await socket.send_json({"op": 0, "s": seq, "t": "C2C_MESSAGE_CREATE", "d": event()})
        try:
            while True:
                if (await socket.receive_json())["op"] == 1:
                    await socket.send_json({"op": 11})
        except WebSocketDisconnect:
            pass

    def official(req):
        if str(req.url) == qq.TOKEN_URL:
            return httpx.Response(200, json={"access_token": token, "expires_in": 7200})
        if req.headers.get("Authorization") != "QQBot " + token:
            return httpx.Response(401)
        if req.url.path == "/gateway":
            return httpx.Response(200, json={"url": "wss://gateway.qq.com/"})
        outgoing.append(json.loads(req.content))
        return httpx.Response(200, json={"id": "delivery"})

    def test_http(**params):
        if "base_url" not in params:
            params["transport"] = httpx.MockTransport(official)
        return httpx.AsyncClient(**params)

    with serve_test_app(platform) as gateway_base, serve_test_app(create_app(frontend_dist=paths[2])) as hq:
        monkeypatch.setenv("AGORA_INTERNAL_URL", hq)
        monkeypatch.setattr(qq, "httpx", SimpleNamespace(AsyncClient=test_http, HTTPError=httpx.HTTPError))

        def connect(url, **kwargs):
            return websockets.connect(gateway_base.replace("http:", "ws:") + "/gateway", **kwargs)

        monkeypatch.setattr(qq, "websockets", SimpleNamespace(connect=connect))
        with serve_test_app(qq.app) as base:
            wait_for(lambda: outgoing)
            assert identified == [True]
            with httpx.Client(trust_env=False) as client:
                assert client.get(base + "/health").json()["ok"]
            assert len(outgoing) == 1 and "[QQ] 请汇报" in outgoing[0]["content"]
            assert outgoing[0]["msg_id"] == "c2c-1" and outgoing[0]["msg_seq"] == 1
            link = root / "qq-ping"
            link.symlink_to(Path(qq.__file__).with_name("qq-ping"))
            ping = subprocess.run([link, "-", "CLI"], input="hello", env={**os.environ, "AGORA_QQ_BRIDGE_URL": base},
                                  cwd=root, capture_output=True, text=True, timeout=5)
            assert ping.returncode == 0 and ping.stdout.strip() == "QQ push sent"
            assert outgoing[1:] == [{"content": "【CLI】\nhello", "msg_type": 0}]


@pytest.mark.asyncio
async def test_retry_lost_hq_response_reuses_id_and_waits_for_original_reply(env):
    submissions = []

    def route(request):
        if request.method == "POST":
            submissions.append(json.loads(request.content))
            if len(submissions) == 1:
                raise httpx.ReadTimeout("connection lost")
            return httpx.Response(200, json={"topic_id": 29, "message_id": 108, "duplicate": True})
        return httpx.Response(200, json={"found": True, "status": "done", "content_md": "已处理"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(route), base_url="http://hq.test") as hq:
        runtime = qq.BridgeRuntime(env.client, hq, "local-test")
        runtime.handle_message(event())
        await asyncio.gather(*runtime.tasks)
        assert submissions == [{"msg_id": "c2c-1", "text": "请汇报"}] * 2
        assert len(env.pushes) == 1 and env.pushes[0][1]["content"] == "已处理"


@pytest.mark.asyncio
async def test_push_file_chunked_upload_one_based_parts_no_presigned_auth_and_refs(tmp_path, monkeypatch):
    import hashlib

    cfg = tmp_path / "bot.json"
    account(cfg, master="master-open-id")
    sample = tmp_path / "agora_remote_worker.py"
    raw_bytes = b"print('hello agora')\n"
    sample.write_bytes(raw_bytes)

    token = secrets.token_hex(16)
    calls = []
    put_chunks = {}
    records = []

    def official(req):
        if str(req.url) == qq.TOKEN_URL:
            return httpx.Response(200, json={"access_token": token, "expires_in": 7200})
        if req.method == "PUT":
            assert "authorization" not in {k.lower() for k in req.headers}
            assert str(req.url).startswith("https://upload.qq-media.test/part-")
            put_chunks[str(req.url)] = req.content
            calls.append(("PUT", str(req.url)))
            return httpx.Response(200)
        assert req.headers.get("Authorization") == f"QQBot {token}"
        payload = json.loads(req.content)
        calls.append((req.url.path, payload))
        if req.url.path == "/v2/users/master-open-id/upload_prepare":
            return httpx.Response(200, json={
                "upload_id": "up-1",
                "block_size": 10,
                "parts": [
                    {"index": 1, "presigned_url": "https://upload.qq-media.test/part-1?sig=aaa"},
                    {"index": 2, "presigned_url": "https://upload.qq-media.test/part-2?sig=bbb"},
                    {"index": 3, "presigned_url": "https://upload.qq-media.test/part-3?sig=ccc"},
                ],
            })
        if req.url.path == "/v2/users/master-open-id/upload_part_finish":
            return httpx.Response(200, json={"code": 0})
        if req.url.path == "/v2/users/master-open-id/files":
            return httpx.Response(200, json={"file_info": "FILEINFO_TOKEN_123"})
        if req.url.path == "/v2/users/master-open-id/messages":
            return httpx.Response(200, json={"id": "qq-file-1", "ext_info": {"ref_idx": "REFIDX_file_1"}})
        raise AssertionError(f"Unexpected QQ request: {req.method} {req.url}")

    def internal(req):
        assert req.url.path == "/api/internal/qq/push-record"
        records.append(json.loads(req.content))
        return httpx.Response(200, json={"message_id": 205, "topic_id": 29})

    async with (httpx.AsyncClient(transport=httpx.MockTransport(official)) as http,
                httpx.AsyncClient(base_url="http://hq.test", transport=httpx.MockTransport(internal)) as hq,
                httpx.AsyncClient(base_url="http://bridge.test", transport=httpx.ASGITransport(app=qq.app)) as api):
        client_obj = qq.QQClient(cfg, http)
        runtime = qq.BridgeRuntime(client_obj, hq, "local-test")
        monkeypatch.setattr(qq.app.state, "runtime", runtime, raising=False)
        resp = await api.post("/push-file", headers=HEADERS, json={
            "file_path": str(sample),
            "caption": "请查收远程执行脚本",
        })
        assert resp.status_code == 200
        assert resp.json() == {
            "ok": True,
            "file_name": "agora_remote_worker.py",
            "file_type": 4,
            "size": len(raw_bytes),
            "msg_id": "qq-file-1",
            "ref_idx": "REFIDX_file_1",
        }
        assert [c[0] for c in calls] == [
            "/v2/users/master-open-id/upload_prepare",
            "PUT",
            "/v2/users/master-open-id/upload_part_finish",
            "PUT",
            "/v2/users/master-open-id/upload_part_finish",
            "PUT",
            "/v2/users/master-open-id/upload_part_finish",
            "/v2/users/master-open-id/files",
            "/v2/users/master-open-id/messages",
        ]
        prepare_body = calls[0][1]
        assert prepare_body == {
            "file_type": 4,
            "file_size": str(len(raw_bytes)),
            "file_name": "agora_remote_worker.py",
            "md5": hashlib.md5(raw_bytes).hexdigest(),
            "sha1": hashlib.sha1(raw_bytes).hexdigest(),
            "md5_10m": hashlib.md5(raw_bytes[:qq.MD5_10M_BYTES]).hexdigest(),
        }
        assert (put_chunks["https://upload.qq-media.test/part-1?sig=aaa"]
                + put_chunks["https://upload.qq-media.test/part-2?sig=bbb"]
                + put_chunks["https://upload.qq-media.test/part-3?sig=ccc"]) == raw_bytes
        assert calls[2][1] == {
            "upload_id": "up-1",
            "part_index": 1,
            "block_size": "10",
            "md5": hashlib.md5(raw_bytes[0:10]).hexdigest(),
        }
        assert calls[6][1] == {
            "upload_id": "up-1",
            "part_index": 3,
            "block_size": "1",
            "md5": hashlib.md5(raw_bytes[20:21]).hexdigest(),
        }
        assert calls[7][1] == {
            "file_type": 4,
            "srv_send_msg": False,
            "file_name": "agora_remote_worker.py",
            "upload_id": "up-1",
        }
        assert calls[8][1] == {
            "msg_type": 7,
            "media": {"file_info": "FILEINFO_TOKEN_123"},
            "content": "请查收远程执行脚本",
        }
        assert records == [{"text": "[文件] agora_remote_worker.py\n请查收远程执行脚本"}]
        assert client_obj.references.resolve("REFIDX_file_1") == 205
        assert client_obj.references.resolve("qq-file-1") == 205


@pytest.mark.asyncio
async def test_push_file_auth_unbound_and_sensitive_credential_guard(env, tmp_path):
    normal = tmp_path / "report.md"
    normal.write_text("# ok\n", encoding="utf-8")

    # Missing secret -> 403
    assert (await env.api.post("/push-file", json={"file_path": str(normal)})).status_code == 403

    # Unbound master_openid -> 503
    unbound = await env.api.post("/push-file", headers=HEADERS, json={"file_path": str(normal)})
    assert unbound.status_code == 503 and unbound.json()["detail"] == qq.UNBOUND

    # Bind master and verify sensitive credential files & symlinks are blocked with 400
    env.client.bind("master")
    secret_worker = tmp_path / "remote-workers.json"
    secret_worker.write_text('{"agora-ioa": "secret"}', encoding="utf-8")
    secret_token = tmp_path / "foo.token"
    secret_token.write_text("topsecret", encoding="utf-8")
    symlink_alias = tmp_path / "harmless.txt"
    symlink_alias.symlink_to(secret_worker)
    env_file = tmp_path / ".env.local"
    env_file.write_text("KEY=VAL", encoding="utf-8")

    for forbidden in (secret_worker, secret_token, symlink_alias, env_file, tmp_path / "qq-bot.json"):
        resp = await env.api.post("/push-file", headers=HEADERS, json={"file_path": str(forbidden)})
        assert resp.status_code == 400

    assert not env.pushes
