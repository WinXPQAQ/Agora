import asyncio
import json
import os
from contextlib import suppress
from pathlib import Path
from unittest.mock import Mock

import pytest
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from backend.runtime_manager import HermesCliRuntime


@pytest.fixture
def hermes_runtime(tmp_path):
    # Use the installed Hermes dependency environment, but give it a private
    # profile, launcher, working directory and gateway for this test.
    install = Path(os.environ.get("AGORA_HERMES_HOME") or Path.home() / ".hermes")
    for facts in install.glob("installs/*/facts.json"):
        record = json.loads(facts.read_text()).get("packages", {}).get("venv", {})
        if record.get("environment"):
            python = Path(record["environment"]) / "bin/python3"
            if python.is_file():
                break
    else:
        pytest.skip("Hermes managed Python is not installed")
    home = tmp_path / "profile"
    launcher = home / "hermes-agent/.hermes/bin/hermes"
    launcher.parent.mkdir(parents=True)
    # An invocation of the ordinary CLI fails the test. Its one-shot query
    # cannot verify the resolved session before it sends the prompt.
    launcher.write_text(f'#!/bin/sh\nexec "{python}" -c "raise SystemExit(90)" "$@"\n')
    launcher.chmod(0o755)

    def runtime_for(port):
        env = {
            "HOME": str(home), "HERMES_HOME": str(home), "PATH": os.defpath,
            "HERMES_INSTALL_STATE_DIR": str(home / "test-state"),
            "HERMES_TUI_GATEWAY_URL": f"ws://127.0.0.1:{port}",
        }
        runtime = HermesCliRuntime(str(launcher), env_builder=lambda: env)
        runtime.prompt_session_id = "saved"
        runtime.fresh_prompt = Mock(return_value="完整上下文")
        return runtime

    return runtime_for


@pytest.mark.parametrize(("actual", "message_count", "expected_prompt"), [
    ("saved", 2, "增量上下文"),
    ("rotated", 2, "完整上下文"),
    ("saved", 0, "完整上下文"),
])
def test_native_hermes_sends_once_on_the_verified_attachment(tmp_path, hermes_runtime, actual, message_count,
                                                           expected_prompt):
    requests = []
    progress = []

    async def peer(ws):
        async for wire in ws:
            request = json.loads(wire)
            method, params = request["method"], request["params"]
            requests.append((method, params))
            if method == "session.resume":
                result = {"stored_session_id": actual, "message_count": message_count, "info": {
                    "cwd": str(tmp_path), "launch_request": {
                        "provider": "google-ai-ultra", "model": "gemini-4-neon", "reasoning": "medium",
                        "yolo": True, "accept_hooks": True,
                    },
                }}
            elif method == "prompt.submit":
                result = {"admission_id": "task"}
            else:
                assert method == "prompt.receipt"
                result = {"result": {"completed": True}}
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}))
            if method == "prompt.submit":
                for kind, payload in [
                    ("tool.start", {"tool_name": "review"}),
                    ("message.complete", {"outcome": "completed", "text": "验收通过"}),
                ]:
                    await ws.send(json.dumps({"jsonrpc": "2.0", "method": "session.event", "params": {
                        "session_id": actual, "admission_id": "task", "type": kind, "payload": payload,
                    }}))

    async def replay():
        async with serve(peer, "127.0.0.1", 0) as server:
            runtime = hermes_runtime(server.sockets[0].getsockname()[1])
            try:
                result = await asyncio.wait_for(asyncio.to_thread(
                    runtime.run_turn, "增量上下文", str(tmp_path), session_id="saved",
                    on_progress=lambda text, kind: progress.append((text, kind)),
                ), timeout=10)
                assert result[:3] == (True, "验收通过", actual)
                assert result[4] is False
                assert runtime.fresh_prompt.call_count == int(expected_prompt == "完整上下文")
            finally:
                runtime.close()

    asyncio.run(replay())
    assert [method for method, _ in requests] == ["session.resume", "prompt.submit", "prompt.receipt"]
    assert requests[0][1] == {"session_id": "saved", "omit_messages": True}
    submit = requests[1][1]
    assert submit["session_id"] == actual and submit["finite"] is True
    assert submit["text"] == expected_prompt
    assert progress == [("调用工具 review", "tool")]


def test_native_hermes_interrupted_while_resuming_sends_no_prompt(tmp_path, hermes_runtime):
    calls = []

    async def replay():
        received = asyncio.Event()

        async def pending_resume(ws):
            with suppress(ConnectionClosed):
                async for wire in ws:
                    calls.append(json.loads(wire)["method"])
                    received.set()

        async with serve(pending_resume, "127.0.0.1", 0) as server:
            runtime = hermes_runtime(server.sockets[0].getsockname()[1])
            run = asyncio.create_task(asyncio.to_thread(runtime.run_turn, "增量", str(tmp_path), session_id="saved"))
            try:
                await asyncio.wait_for(received.wait(), timeout=10)
                assert await asyncio.to_thread(runtime.interrupt)
                success, _, _, _, interrupted = await asyncio.wait_for(run, timeout=5)
                assert not success and interrupted
                runtime.fresh_prompt.assert_not_called()
            finally:
                runtime.close()
                await run

    asyncio.run(replay())
    assert calls == ["session.resume"]
