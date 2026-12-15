"""Feed interleaved v2 JSON-RPC notifications through HQ's actual Codex stdio adapter."""
import json

import pytest

from backend.runtime_manager import LiveBridge
from .test_api import bearer, boss, channels, client, fake_python_command, finished_message, paths, topic, wait_for


def turn(thread_id, turn_id, status="inProgress", *, items=(), error=None):
    params = {"threadId": thread_id, "turn": {"id": turn_id, "status": status, "items": list(items)}}
    if error:
        params["turn"]["error"] = {"message": error}
    method = "turn/started" if status == "inProgress" else "turn/completed"
    return {"method": method, "params": params}


def item(thread_id, turn_id, value, method="item/completed"):
    return {"method": method, "params": {"threadId": thread_id, "turnId": turn_id, "item": value}}


def message(item_id, text, phase="final_answer"):
    return {"id": item_id, "type": "agentMessage", "text": text, "phase": phase}


def delta(thread_id, turn_id, item_id, text):
    return {"method": "item/agentMessage/delta", "params": {
        "threadId": thread_id, "turnId": turn_id, "itemId": item_id, "delta": text,
    }}


def spawn_child():
    return item("root", "current", {
        "type": "collabAgentToolCall", "id": "spawn", "tool": "spawnAgent", "status": "completed",
        "senderThreadId": "root", "receiverThreadIds": ["child"], "agentsStates": {},
    })


def report_to_parent():
    return item("child", "worker", {
        "type": "collabAgentToolCall", "id": "report", "tool": "sendMessage", "status": "completed",
        "senderThreadId": "child", "receiverThreadIds": ["root"], "agentsStates": {},
    })


@pytest.fixture
def stdio_server(tmp_path, monkeypatch):
    # Each turn is an ordered transcript. "reply" is the actual turn/start RPC
    # response, which may arrive after notifications. No real Codex process runs.
    fake_cli = fake_python_command(tmp_path / "codex", '''
import json, signal, sys, time
from pathlib import Path

def read():
    return json.loads(sys.stdin.readline())

def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)

def reply(request, result):
    send({"id": request["id"], "result": result})

assert sys.argv[1:] == ["app-server", "--listen", "stdio://"]
scripts = json.loads(Path(__file__).with_suffix(".json").read_text())
signal.alarm(8)
for raw in sys.stdin:
    request = json.loads(raw)
    method = request["method"]
    if method == "initialize":
        reply(request, {})
    elif method in ("thread/start", "thread/resume"):
        with Path(__file__).with_suffix(".calls").open("a") as log:
            print(method, file=log)
        if scripts[0].get("writer_lock"):
            if method == "thread/resume" or scripts[0]["writer_lock"] == "both":
                send({"id": request["id"], "error": {"message": "Thread already has an active writer"}})
                continue
        reply(request, {"thread": {"id": scripts[0].get("thread", "root")}})
    elif method == "turn/start":
        script = scripts.pop(0)
        if script.get("writer_lock"):
            Path(__file__).with_suffix(".prompt").write_text(request["params"]["input"][0]["text"])
        for event in script["events"]:
            if event == "reply":
                reply(request, {"turn": {"id": script["id"], "status": "inProgress", "items": []}})
            elif event == "wait-for-reaction":
                while not Path(__file__).with_suffix(".release").exists():
                    time.sleep(0.01)
            elif event == "steer":
                steer = read()
                assert steer["method"] == "turn/steer"
                assert steer["params"]["threadId"] == "root"
                assert steer["params"]["expectedTurnId"] == script["id"]
                reply(steer, {"turnId": script["id"]})
            else:
                send(event)
''')
    monkeypatch.setenv("AGORA_CODEX_BIN", fake_cli)

    def install(*scripts):
        (tmp_path / "codex.json").write_text(json.dumps(scripts))

    return install


@pytest.mark.parametrize("lock", ["resume", "both"])
def test_writer_conflict_retries_once_with_full_context(boss, stdio_server, tmp_path, lock):
    employee = "gpt-agora"
    assert boss.patch("/api/agents/master", json={"enabled": False}).is_success
    assert boss.post("/api/system/runtime-mode", json={"mode": "live"}).is_success
    stdio_server({"id": "first", "events": [
        "reply", turn("root", "first", "completed", items=[message("answer", "Original answer")]),
    ]})
    topic_id = topic(boss, channels(boss)["team-sync"]["id"], content="Original discussion",
                     mentions=[employee])["topic"]["id"]
    assert wait_for(lambda: finished_message(boss, topic_id, employee))["status"] == "done"
    db = boss.app.state.db
    assert db.one("SELECT session_id FROM agent_prompt_checkpoints WHERE agent_id=?", (employee,))[0] == "root"

    stdio_server({"writer_lock": lock, "thread": "new-thread", "id": "second", "events": [
        "reply", turn("new-thread", "second", "completed", items=[message("answer", "Recovered answer")]),
    ]})
    response = boss.post(f"/api/topics/{topic_id}/messages", json={"content": "Next task", "mentions": [employee]})
    assert response.is_success
    wait_for(lambda: db.one("SELECT status FROM agents WHERE id=?", (employee,))[0] != "working")
    assert (tmp_path / "codex.calls").read_text().splitlines() == ["thread/start", "thread/resume", "thread/start"]
    agent = db.one("SELECT status, session_id FROM agents WHERE id=?", (employee,))
    if lock == "both":
        assert tuple(agent) == ("error", "")
        assert len(db.all("SELECT id FROM incidents")) == 1
        return
    assert tuple(agent) == ("idle", "new-thread")
    prompt = (tmp_path / "codex.prompt").read_text()
    assert "SOUL.md" in prompt and "Original discussion" in prompt and "Next task" in prompt
    assert finished_message(boss, topic_id, employee)["content_md"] == "Recovered answer"
    assert db.one("SELECT session_id FROM agent_prompt_checkpoints WHERE agent_id=?", (employee,))[0] == "new-thread"
    assert not db.all("SELECT id FROM incidents")


def test_interrupted_codex_turn_does_not_retry_writer_error(boss, stdio_server, tmp_path):
    db = boss.app.state.db
    with db.connect(write=True) as connection:
        connection.execute("UPDATE agents SET session_id = 'root' WHERE id = 'gpt-agora'")
    assert boss.patch("/api/agents/master", json={"enabled": False}).is_success
    assert boss.post("/api/system/runtime-mode", json={"mode": "live"}).is_success
    stdio_server({"id": "stopped", "events": [
        "reply", turn("root", "stopped", "interrupted", items=[message("answer", "already has an active writer")]),
    ]})
    topic_id = topic(boss, channels(boss)["team-sync"]["id"], mentions=["gpt-agora"])["topic"]["id"]
    assert wait_for(lambda: finished_message(boss, topic_id, "gpt-agora"))["status"] == "interrupted"
    assert (tmp_path / "codex.calls").read_text().splitlines() == ["thread/resume"]
    assert db.one("SELECT session_id FROM agents WHERE id = 'gpt-agora'")[0] == "root"
    assert not db.all("SELECT id FROM incidents")


@pytest.fixture
def run_codex(stdio_server, tmp_path):
    runtime, cwd = LiveBridge().runtime({
        "id": "test-codex", "provider": "codex", "runtime_mode": "host", "cwd": str(tmp_path), "container_name": "",
    })
    try:
        def run(session_id=""):
            return runtime.run_turn(prompt="Validate results", cwd=cwd, model="", session_id=session_id)
        yield run
    finally:
        runtime.close()


def test_child_completion_leaves_main_turn_steerable_and_persists_only_main_answer(boss, stdio_server):
    stdio_server({"id": "current", "events": [
        "reply", turn("root", "current"), spawn_child(), turn("child", "worker"),
        item("child", "worker", message("progress", "Checking visual layout", "commentary")),
        item("child", "worker", message("child-answer", "The layout check passed.")),
        report_to_parent(),
        turn("child", "worker", "completed"),
        item("root", "current", message("progress-root", "Reviewing the combined results", "commentary")),
        "steer",
        item("root", "current", message("answer", "Implementation and end-to-end validation are complete.")),
        # A late descendant item and completion cannot replace or finish the parent.
        item("child", "worker", message("late", "One visual test remains.")),
        turn("child", "worker", "completed"), turn("root", "current", "completed"),
    ]})
    # An adapter regression can trip incident dispatch. Keep the recovery agent
    # disabled in the isolated database so even a failing test cannot launch it.
    assert boss.patch("/api/agents/master", json={"enabled": False}).status_code == 200
    assert boss.post("/api/system/runtime-mode", json={"mode": "live"}).status_code == 200
    channel_id = channels(boss)["team-sync"]["id"]
    thread = topic(boss, channel_id, mentions=["gpt-agora"])["topic"]["id"]
    db = boss.app.state.db

    def waiting_for_review():
        msg = db.one("SELECT status, trace_json FROM messages WHERE topic_id=? AND sender_id='gpt-agora'", (thread,))
        return msg and (msg["status"] != "streaming" or "Reviewing the combined results" in msg["trace_json"])

    wait_for(waiting_for_review)
    assert finished_message(boss, thread, "gpt-agora") is None
    steering = boss.post("/api/agents/gpt-agora/steer", json={"topic_id": thread, "content": "Include verification"})
    assert steering.json()["steered"]
    stored = wait_for(lambda: finished_message(boss, thread, "gpt-agora"))
    assert stored["status"] == "done"
    assert stored["content_md"] == "Implementation and end-to-end validation are complete."
    assert any("Checking visual layout" in trace["text"] for trace in stored["traces"])


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_resumed_thread_ignores_previous_turn_and_other_thread_before_start_reply(stdio_server, run_codex, status):
    stdio_server(
        {"id": "old", "events": [
            "reply", turn("root", "old"), item("root", "old", message("initial", "First answer")),
            turn("root", "old", "completed"),
        ]},
        {"id": "current", "events": [
            turn("root", "old"), item("root", "old", message("old-last", "Stale answer")),
            turn("root", "old", "completed"),
            turn("child", "current"), item("child", "current", message("other-thread", "Wrong thread")),
            turn("child", "current", "interrupted"),
            turn("root", "current"),
            item("root", "current", message("progress", "This is only progress", "commentary")),
            turn("root", "current", status, items=[message("actual", "Main answer without phase", None)]
                 if status == "completed" else [], error="Parent provider failed" if status == "failed" else None),
            "reply",
        ]},
    )
    first = run_codex()
    assert first[:3] == (True, "First answer", "root")
    ok, answer, session, _, interrupted = run_codex(session_id=first[2])
    assert session == "root" and not interrupted
    if status == "completed":
        assert ok and answer == "Main answer without phase"
    else:
        assert not ok and "Parent provider failed" in answer


def test_interleaved_deltas_use_only_root_final_item(stdio_server, run_codex):
    stdio_server({"id": "current", "events": [
        "reply", turn("root", "current"), spawn_child(),
        item("root", "current", message("note", "", "commentary"), "item/started"),
        delta("root", "current", "note", "Checking..."),
        item("root", "current", message("answer", ""), "item/started"),
        delta("root", "current", "answer", "Main "),
        delta("child", "current", "answer", "unrelated "),
        delta("root", "old", "answer", "stale "),
        delta("root", "current", "answer", "result"),
        item("child", "current", message("answer", "Child summary")),
        turn("root", "current", "completed"),
    ]})
    assert run_codex()[:3] == (True, "Main result", "root")


def test_root_without_a_final_cannot_publish_child_or_intermediate_text(stdio_server, run_codex):
    stdio_server({"id": "current", "events": [
        "reply", turn("root", "current"), spawn_child(),
        item("root", "current", message("note", "Interim note", "commentary")),
        item("root", "current", message("partial", "Partial parent answer", "partial_answer")),
        item("root", "current", {**message("async", "Async status"), "delivery": "async"}),
        item("child", "worker", message("answer", "Partial worker report")),
        turn("root", "current", "completed"),
    ]})
    ok, answer, _, _, _ = run_codex()
    assert not ok
    assert all(text not in answer for text in ("Partial worker report", "Interim note", "Partial parent answer", "Async status"))


@pytest.mark.parametrize(("native_status", "reaction", "expected"), [
    ("completed", "trigger", "silent"),
    ("completed", None, "error"),
    ("completed", "older", "error"),
    ("completed", "other-employee", "error"),
    ("failed", "trigger", "error"),
    ("interrupted", "trigger", "interrupted"),
])
def test_empty_live_turn_requires_success_and_the_employees_ack(
        boss, paths, stdio_server, tmp_path, native_status, reaction, expected):
    employee = "gpt-agora"
    # Match the legacy empty-completion diagnostic even for a genuine provider failure.
    # Terminal state must come from the protocol rather than the wording of this error.
    failure = "codex turn ended (completed)" if native_status == "failed" else None
    stdio_server({"id": "current", "events": [
        "reply", turn("root", "current"),
        item("root", "current", message("step", "Checking the delivery", "commentary")),
        "wait-for-reaction", turn("root", "current", native_status, error=failure),
    ]})
    assert boss.patch("/api/agents/master", json={"enabled": False}).status_code == 200
    assert boss.post("/api/system/runtime-mode", json={"mode": "live"}).status_code == 200

    def post(content, **fields):
        response = boss.post("/api/agent/post", headers=bearer(paths, "gpt"),
                             json={"channel_slug": "team-sync", "content": content, **fields})
        assert response.status_code == 201, response.text
        return response.json()

    previous = post("Older delivery")
    topic_id = previous["topic_id"]
    trigger = post("Please acknowledge this delivery", topic_id=topic_id, mentions=[employee])
    db = boss.app.state.db
    placeholder = db.one("SELECT id FROM messages WHERE topic_id=? AND status='streaming'", (topic_id,))["id"]
    if reaction:
        source = previous if reaction == "older" else trigger
        actor = "gemini" if reaction == "other-employee" else employee
        result = boss.post("/api/agent/react", headers=bearer(paths, actor),
                           json={"message_id": source["message"]["id"], "emoji": "OK"})
        assert result.status_code == 200 and result.json()["reactions"][0]["emoji"] == "👌"
    (tmp_path / "codex.release").touch()
    wait_for(lambda: db.one("SELECT status FROM agents WHERE id=?", (employee,))["status"] != "working")

    message_row = db.one("SELECT status, content_md FROM messages WHERE id=?", (placeholder,))
    incidents = db.all("SELECT source_message_id FROM incidents WHERE agent_id=?", (employee,))
    if expected == "silent":
        assert message_row is None
        assert db.one("SELECT status, session_id FROM agents WHERE id=?", (employee,))[:] == ("idle", "root")
        assert db.one("SELECT emoji FROM message_reactions WHERE message_id=? AND actor_id=?",
                      (trigger["message"]["id"], employee))["emoji"] == "👌"
    else:
        assert message_row["status"] == expected
    assert [i["source_message_id"] for i in incidents] == ([placeholder] if expected == "error" else [])
