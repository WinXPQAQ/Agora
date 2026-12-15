import asyncio
import ipaddress
import re
import time
from contextlib import suppress
from collections import defaultdict
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import httpx
from fastapi import APIRouter, HTTPException, Request, WebSocket
from starlette.responses import RedirectResponse, Response, StreamingResponse
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from .auth import COOKIE_NAME
from .preview_links import PREVIEW_PORTS, WORKSTATIONS
from .runtime_manager import command_output

router = APIRouter()
HTTP_METHODS = ["GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD"]
HOP_HEADERS = {
    b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization", b"proxy-connection",
    b"te", b"trailers", b"trailer", b"transfer-encoding", b"upgrade",
}
PREVIEW_RESPONSE_BLOCKED = {b"set-cookie", b"x-frame-options", b"service-worker-allowed", b"clear-site-data",
                            b"refresh"}
PREVIEW_REQUEST_ALLOWED = {
    b"accept", b"accept-encoding", b"accept-language", b"cache-control", b"if-modified-since", b"if-none-match",
    b"if-range", b"range", b"user-agent",
}
AGORA_COOKIE = COOKIE_NAME.encode()


class NtfyConnection(connect):
    def process_redirect(self, exc):
        # The original bearer token is scoped to the configured ntfy server.
        return exc


def agora_cookie(value):
    name = value.split(b"=", 1)[0].strip().lower()
    return name == AGORA_COOKIE or name.startswith(b"agora_passkey_")


def filtered_headers(headers, excluded=()):
    connection_values = [value for key, value in headers if key.lower() == b"connection"]
    drop = HOP_HEADERS | set(excluded)
    for value in connection_values:
        drop.update(part.strip().lower() for part in value.split(b","))
    return [(key, value) for key, value in headers if key.lower() not in drop]


def forwarded_headers(request, *, websocket=False):
    excluded = {b"host", b"cookie", b"content-length"} if websocket else {b"host", b"cookie"}
    if websocket:
        excluded.update({key.lower() for key, _ in request.headers.raw if key.lower().startswith(b"sec-websocket-")})
    headers = filtered_headers(request.headers.raw, excluded | {b"x-forwarded-for"})
    for key, value in request.headers.raw:
        if key.lower() == b"cookie":
            cookies = [part.strip() for part in value.split(b";") if part.strip() and not agora_cookie(part)]
            if cookies:
                headers.append((b"cookie", b"; ".join(cookies)))
    addresses = [value for key, value in request.headers.raw if key.lower() == b"x-forwarded-for"]
    if request.client:
        peer = request.client.host.encode()
        if not addresses or addresses[-1].split(b",")[-1].strip() != peer:
            addresses.append(peer)
    if addresses:
        headers.append((b"x-forwarded-for", b", ".join(addresses)))
    return headers


def upstream_url(request, base, prefix, path):
    raw_path = request.scope.get("raw_path", request.scope["path"].encode())
    raw_prefix = prefix.encode()
    if raw_path.startswith(raw_prefix + b"/"):
        suffix = raw_path[len(raw_prefix):]
    else:
        suffix = ("/" + quote(path, safe="/")).encode()
    base_url = httpx.URL(base)
    query = request.scope.get("query_string", b"")
    return base_url.copy_with(raw_path=base_url.raw_path.rstrip(b"/") + suffix + (b"?" + query if query else b""))


def rewrite_preview_location(headers, url, prefix):
    result = []
    for name, value in headers:
        if name.lower() == b"location":
            try:
                target = urlsplit(urljoin(str(url), value.decode("latin1")))
                origin = urlsplit(str(url))
                if (target.scheme, target.netloc) == (origin.scheme, origin.netloc):
                    value = urlunsplit(("", "", prefix + target.path, target.query, target.fragment)).encode("latin1")
            except ValueError:
                continue
        result.append((name, value))
    return result


async def proxy_http(request, url, headers, *, preview_prefix=None):
    client = request.app.state.proxy_http
    has_body = request.headers.get("content-length") not in {None, "0"} or "transfer-encoding" in request.headers
    upstream_request = httpx.Request(
        request.method, url, headers=headers,
        content=request.stream() if has_body or request.method in {"POST", "PUT", "DELETE"} else None,
        extensions={"timeout": {"connect": 2.0, "read": 10.0 if preview_prefix else None, "write": 10.0, "pool": 2.0}},
    )
    try:
        upstream = await asyncio.wait_for(client.send(upstream_request, stream=True), timeout=10)
    except (TimeoutError, httpx.HTTPError) as exc:
        raise HTTPException(502, "Upstream service unavailable") from exc

    response_headers = filtered_headers(upstream.headers.raw, PREVIEW_RESPONSE_BLOCKED if preview_prefix else ())
    if preview_prefix:
        response_headers = rewrite_preview_location(response_headers, url, preview_prefix)
        response_headers.extend([
            (b"content-security-policy", b"sandbox allow-scripts allow-forms; frame-ancestors 'self'"),
            (b"x-frame-options", b"SAMEORIGIN"),
            (b"x-content-type-options", b"nosniff"),
        ])
    else:
        response_headers = [
            (key, value) for key, value in response_headers
            if key.lower() != b"set-cookie" or not agora_cookie(value)
        ]

    if upstream.is_stream_consumed:
        # In-process HTTP transports may supply a decoded response body.
        response = Response(upstream.content, status_code=upstream.status_code)
        response_headers = [(key, value) for key, value in response_headers
                            if key.lower() not in {b"content-encoding", b"content-length"}]
        response_headers.extend(response.raw_headers)
        await upstream.aclose()
    else:
        async def stream():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()

        response = StreamingResponse(stream(), status_code=upstream.status_code)
    response.raw_headers = [(name.lower(), value) for name, value in response_headers]
    return response


@router.api_route("/ntfy", methods=HTTP_METHODS, include_in_schema=False)
@router.api_route("/ntfy/{path:path}", methods=HTTP_METHODS, include_in_schema=False)
async def ntfy_http(request: Request, path: str = ""):
    url = upstream_url(request, request.app.state.notifier.internal_url(), "/ntfy", path)
    return await proxy_http(request, url, forwarded_headers(request))


@router.websocket("/ntfy")
@router.websocket("/ntfy/{path:path}")
async def ntfy_websocket(socket: WebSocket, path: str = ""):
    url = upstream_url(socket, socket.app.state.notifier.internal_url(), "/ntfy", path)
    url = url.copy_with(scheme="wss" if url.scheme == "https" else "ws")
    headers = [(key.decode("ascii"), value.decode("latin1")) for key, value in forwarded_headers(socket, websocket=True)]
    try:
        async with NtfyConnection(
            str(url), additional_headers=headers, subprotocols=socket.scope.get("subprotocols") or None,
            user_agent_header=None, proxy=None, open_timeout=5, close_timeout=2,
        ) as upstream:
            await socket.accept(subprotocol=upstream.subprotocol)
            await bridge_websocket(socket, upstream)
    except InvalidStatus as exc:
        response = exc.response
        if "websocket.http.response" in socket.scope.get("extensions", {}):
            denial = Response(bytes(response.body or b""), status_code=response.status_code)
            denial.raw_headers.extend((name.lower().encode("latin1"), value.encode("latin1"))
                                      for name, value in response.headers.raw_items()
                                      if name.lower() in {"www-authenticate", "content-type"})
            await socket.send_denial_response(denial)
        else:
            await socket.close(code=1008 if response.status_code in {401, 403} else 1011)
    except (OSError, TimeoutError, WebSocketException):
        await socket.close(code=1011)


async def bridge_websocket(socket, upstream):
    async def to_ntfy():
        while True:
            message = await socket.receive()
            if message["type"] == "websocket.disconnect":
                code = message.get("code", 1000)
                await upstream.close(code if code not in {1005, 1006, 1015} else 1000, message.get("reason", ""))
                return
            if message.get("text") is not None:
                await upstream.send(message["text"])
            elif message.get("bytes") is not None:
                await upstream.send(message["bytes"])

    async def to_client():
        try:
            async for message in upstream:
                if isinstance(message, str):
                    await socket.send_text(message)
                else:
                    await socket.send_bytes(message)
        except ConnectionClosed:
            pass
        code = upstream.close_code or 1000
        with suppress(OSError, RuntimeError):
            await socket.close(code if code not in {1005, 1006, 1015} else 1011, upstream.close_reason or "")

    tasks = [asyncio.create_task(relay()) for relay in (to_ntfy, to_client)]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class ContainerAddresses:
    def __init__(self):
        self.cache = {}
        self.locks = defaultdict(asyncio.Lock)

    async def get(self, container):
        async with self.locks[container]:
            cached = self.cache.get(container)
            if cached and cached[0] > time.monotonic():
                return cached[1]
            output = await asyncio.to_thread(command_output, [
                "docker", "inspect", "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
                "--", container,
            ])
            address = "127.0.0.1"
            for candidate in (output or "").split():
                try:
                    ip = ipaddress.ip_address(candidate)
                except ValueError:
                    continue
                if not ip.is_unspecified and not ip.is_multicast and not ip.is_link_local:
                    address = str(ip)
                    break
            self.cache[container] = (time.monotonic() + 15, address)
            return address


@router.get("/api/preview/{container}/{port}")
@router.get("/api/preview/{container}/{port}/{path:path}")
async def preview(container: str, port: int, request: Request, path: str = ""):
    registered = request.app.state.db.one("SELECT 1 FROM agents WHERE container_name = ?", (container,))
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", container)
            or (container not in WORKSTATIONS and registered is None)):
        raise HTTPException(404, "Preview container not found")
    if port not in PREVIEW_PORTS:
        raise HTTPException(400, f"Preview port must be between {PREVIEW_PORTS.start} and {PREVIEW_PORTS[-1]}")
    prefix = f"/api/preview/{container}/{port}"
    if request.url.path == prefix:
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(prefix + "/" + query)
    ip = await request.app.state.container_addresses.get(container)
    host = f"[{ip}]" if ":" in ip else ip
    url = upstream_url(request, f"http://{host}:{port}", prefix, path)
    headers = [(key, value) for key, value in request.headers.raw if key.lower() in PREVIEW_REQUEST_ALLOWED]
    return await proxy_http(request, url, headers, preview_prefix=prefix)
