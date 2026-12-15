import asyncio
import socket
import subprocess
import sys

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import WebSocketRoute
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from backend.access_log import uvicorn_log_config


async def exercise_protocols():
    async def handshake(ws):
        if ws.url.path == "/accepted":
            await ws.accept()
            await ws.close()
        elif ws.url.path == "/forbidden":
            await ws.close()
        else:
            await ws.send_denial_response(Response(status_code=401))

    app = Starlette(routes=[WebSocketRoute("/{outcome}", handshake)])
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_config=uvicorn_log_config()))
    query = ("?session_token=synthetic-first&SESSION_TOKEN=synthetic-second"
             "&%73ession_token=synthetic%26third&my_session_token=visible&session_token_hint=a%2Fb")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        address = f"127.0.0.1:{listener.getsockname()[1]}"
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.get(f"http://{address}/http{query}")
                assert response.status_code == 404
            async with connect(f"ws://{address}/accepted{query}", proxy=None):
                pass
            for path, status in (("/forbidden", 403), ("/denied", 401)):
                with pytest.raises(InvalidStatus) as exc:
                    async with connect(f"ws://{address}{path}{query}", proxy=None):
                        pass
                assert exc.value.response.status_code == status
        finally:
            server.should_exit = True
            await serving


def test_http_and_websocket_access_logs_redact_session_tokens():
    # Uvicorn configures process-wide logging. Capture its default handlers in a child.
    run = subprocess.run([sys.executable, "-m", "tests.test_access_log"],
                         capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stderr
    query = ("?session_token=***&SESSION_TOKEN=***&%73ession_token=***"
             "&my_session_token=visible&session_token_hint=a%2Fb")
    assert f'"GET /http{query} HTTP/1.1" 404 Not Found' in run.stdout
    for path, status in (("/accepted", "[accepted]"), ("/forbidden", "403"), ("/denied", "401")):
        assert f'"WebSocket {path}{query}" {status}' in run.stderr
    assert "synthetic" not in run.stdout + run.stderr


if __name__ == "__main__":
    asyncio.run(exercise_protocols())
