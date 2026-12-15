import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from backend.runtime_manager import HermesCliRuntime, LiveBridge, load_bridge_module
from .test_api import fake_python_command, wait_for


# This peer may resume a different ID than requested. Record what crosses the
# wire and let a subsequent steer complete the turn on each provider.
NATIVE_PEER = """
import json, os, signal, sys
from pathlib import Path

signal.alarm(8)
sid = os.environ['TEST_RESUMED_SESSION']
log = Path('requests.jsonl')

def send(message):
    print(json.dumps({'jsonrpc': '2.0', **message}), flush=True)

for line in sys.stdin:
    msg = json.loads(line)
    method = msg['method']
    if method == 'initialized':
        continue
    rid = msg['id']
    if method == 'initialize':
        send({'id': rid, 'result': {}})
    elif method in ('thread/resume', 'thread/start'):
        send({'id': rid, 'result': {'thread': {'id': sid}}})
    elif method in ('session/resume', 'session/new'):
        send({'id': rid, 'result': {'sessionId': sid}})
    else:
        with log.open('a') as f:
            print(json.dumps(msg), file=f)
        if method == 'turn/start':
            send({'id': rid, 'result': {'turn': {'id': 'turn'}}})
        elif method == 'turn/steer':
            send({'id': rid, 'result': {'turnId': 'turn'}})
            send({'method': 'turn/completed', 'params': {'threadId': sid, 'turn': {
                'id': 'turn', 'status': 'completed', 'items': [
                    {'id': 'output', 'type': 'agentMessage', 'text': 'answer', 'phase': 'final_answer'}]}}})
        elif method == 'session/prompt' and msg['params']['prompt'][0]['text'] == 'steer':
            send({'method': 'session/update', 'params': {'sessionId': sid, 'update': {
                'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'answer'}}}})
            send({'id': rid, 'result': {'stopReason': 'end_turn'}})
"""


@pytest.mark.parametrize("provider", ["codex", "agy"])
@pytest.mark.parametrize("actual_session", ["", "saved", "different"])
def test_wire_prompt_matches_actual_resumed_session(tmp_path, monkeypatch, provider, actual_session):
    command = fake_python_command(tmp_path / provider, NATIVE_PEER)
    monkeypatch.setenv(f"AGORA_{provider.upper()}_BIN", command)
    monkeypatch.setenv("TEST_RESUMED_SESSION", actual_session or "fresh")
    runtime, cwd = LiveBridge().runtime({
        "id": "qa", "provider": provider, "runtime_mode": "host", "cwd": str(tmp_path), "container_name": "",
    })
    runtime.prompt_session_id = "saved" if actual_session else ""
    # Block the low-level write at the last instant, including on a first-ever
    # full turn when there is no fallback callback to delay the write.
    blocked, release = threading.Event(), threading.Event()
    native = load_bridge_module("live_runtimes")
    base = native.CodexAppServerRuntime if provider == "codex" else native.AgyAcpRuntime
    original_send = base._send_raw

    def send(self, message):
        if message.get("method") in ("turn/start", "session/prompt") and not blocked.is_set():
            blocked.set()
            assert release.wait(3)
        return original_send(self, message)

    monkeypatch.setattr(base, "_send_raw", send)

    def rebuild():
        assert not runtime.is_turn_active()  # A queued steer must wait until the initial prompt is sent.
        return "full"

    runtime.fresh_prompt = Mock(side_effect=rebuild)
    log = tmp_path / "requests.jsonl"
    with ThreadPoolExecutor(1) as pool:
        try:
            prompt = "delta" if actual_session else "full"
            run = pool.submit(runtime.run_turn, prompt=prompt, cwd=cwd, model="", session_id=runtime.prompt_session_id,
                              images=["photo.png"])
            assert blocked.wait(3)
            assert not runtime.is_turn_active()
            release.set()
            wait_for(lambda: log.is_file() and runtime.is_turn_active())
            assert runtime.steer("steer")
            assert run.result(timeout=3)[:3] == (True, "answer", actual_session or "fresh")
        finally:
            release.set()
            runtime.close()

    initial, steer = [json.loads(line)["params"] for line in log.read_text().splitlines()]
    key = "input" if provider == "codex" else "prompt"
    assert initial[key][0]["text"] == ("delta" if actual_session == "saved" else "full")
    assert steer[key][0]["text"] == "steer"
    if provider == "codex":
        assert initial[key][1:] == [{"type": "localImage", "path": "photo.png"}]
    assert runtime.fresh_prompt.call_count == (actual_session == "different")


def test_hermes_mismatch_retries_with_full_prompt(tmp_path):
    command = fake_python_command(tmp_path / "hermes", """
import json, sys
prompt = sys.stdin.read()
if '--resume' in sys.argv:
    assert prompt == 'full'  # This custom CLI has no two-phase path.
    print(json.dumps({'type': 'result', 'exit_code': 2, 'error': 'session not found'}))
    sys.exit(2)
print(json.dumps({'type': 'result', 'session_id': 'different', 'exit_code': 0, 'text': prompt}))
""")
    runtime = HermesCliRuntime(cli_bin=command)
    runtime.prompt_session_id = "saved"
    runtime.fresh_prompt = Mock(return_value="full")
    try:
        assert runtime.run_turn("delta", str(tmp_path), session_id="saved")[:3] == (True, "full", "different")
        runtime.fresh_prompt.assert_called_once_with()
    finally:
        runtime.close()


@pytest.mark.parametrize("actual", ["saved", "lineage-tip", "unavailable", "failed-after-admission"])
def test_hermes_attached_prompt_and_admission_boundary(tmp_path, actual):
    fallback = fake_python_command(tmp_path / "hermes", """
import json, sys
from pathlib import Path
Path(__file__).with_suffix('.used').touch()
print(json.dumps({'type': 'result', 'session_id': 'fallback', 'text': sys.stdin.read()}))
""")
    helper = fake_python_command(tmp_path / "helper", """
import json, sys
actual = sys.argv[1]
if actual == 'unavailable':
    sys.exit(1)
print(json.dumps({'type': 'agora.session', 'session_id': actual, 'has_history': True}), flush=True)
prompt = sys.stdin.read()
if actual == 'failed-after-admission':
    print(json.dumps({'type': 'result', 'exit_code': 2, 'error': 'session not found'}))
    sys.exit(2)
print(json.dumps({'type': 'result', 'session_id': actual, 'text': prompt}))
""")
    runtime = HermesCliRuntime(cli_bin=fallback)
    runtime._attached_command = Mock(return_value=([helper, actual], os.environ.copy(), tmp_path))
    runtime.prompt_session_id = "saved"
    runtime.fresh_prompt = Mock(return_value="full")
    try:
        ok, answer, session, _, _ = runtime.run_turn("delta", str(tmp_path), session_id="saved")
    finally:
        runtime.close()
    if actual == "failed-after-admission":
        assert not ok
    else:
        assert ok and answer == ("delta" if actual == "saved" else "full")
        assert session == ("fallback" if actual == "unavailable" else actual)
    assert (tmp_path / "hermes.used").exists() == (actual == "unavailable")
    assert runtime.fresh_prompt.call_count == (actual != "saved")
