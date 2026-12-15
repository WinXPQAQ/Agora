#!/usr/bin/env python3
"""Pre-release UI checks. Run with .venv/bin/python scripts/ui_selfcheck.py [--json].

Uses the HQ environment's websockets client and a local headless Chromium. Set
AGORA_TEST_CHROMIUM to select an executable. No credentials or live HQ required.
"""
import argparse
import base64
import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager, closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

ROOT = Path(__file__).resolve().parents[1]
VENV_PYTHON = ROOT / ".venv/bin/python"
if __name__ == "__main__" and Path(sys.prefix) != ROOT / ".venv" and VENV_PYTHON.is_file():
    os.execv(VENV_PYTHON, [str(VENV_PYTHON), *sys.argv])

import uvicorn
from fastapi.responses import Response
from websockets.sync.client import connect

sys.path.insert(0, str(ROOT))
from backend.app import create_app
from backend.auth import Auth, COOKIE_NAME, token_hash
from backend.db import Database
from backend.shared_files import SHARED_ROOT
from backend.ws_hub import WebSocketHub

DIST = ROOT / "frontend/dist"
SHOTS = Path("/home/xp/.hermes/cache/scratch/ui-selfcheck")
SIZES = [(390, 844), (680, 820), (1280, 800)]
HISTORY_LIMIT = 180  # Six UI pages. Bound work as the busiest topics grow.


def snapshot(source, target):
    # mode=ro still sees committed WAL pages. Copying just the main DB file would miss them.
    deadline = time.monotonic() + 5

    def check_time(status, remaining, total):
        if time.monotonic() >= deadline:
            raise TimeoutError("snapshot timed out")

    token = secrets.token_urlsafe(32)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=1)) as live, \
            closing(sqlite3.connect(target)) as db:
        live.backup(db, pages=256, progress=check_time)
        db.row_factory = sqlite3.Row
        with db:
            db.execute("DELETE FROM sessions")
            now = time.time()
            added = db.execute("INSERT INTO sessions(token_hash, user_id, created_at, expires_at) "
                               "SELECT ?, id, ?, ? FROM users ORDER BY id LIMIT 1",
                               (token_hash(token), now, now + 90))
            if not added.rowcount:
                raise RuntimeError("snapshot has no HQ user")
            db.execute("UPDATE settings SET value = '' WHERE key = 'ntfy_token'")
        topics = [dict(r) for r in db.execute("""
            SELECT t.id, c.kind, count(*) AS message_count, max(m.id) AS latest,
                   c.default_topic_id = t.id AS primary_dm, length(t.context_summary)>0 AS summary
            FROM messages m JOIN topics t ON t.id=m.topic_id JOIN channels c ON c.id=t.channel_id
            WHERE NOT c.archived AND t.status != 'archived'
            GROUP BY t.id ORDER BY message_count DESC, latest DESC
        """)]
        dms = [t for t in topics if t["kind"] == "dm" and t["primary_dm"]]
        if len(topics) < 2 or not dms:
            raise RuntimeError("need two nonempty topics and one active DM")
        dm = max(dms, key=lambda t: (t not in topics[:2], t["latest"]))
        pinned = [name for (name,) in db.execute("""
            SELECT a.name FROM agents a JOIN channels c ON c.dm_agent_id=a.id
            WHERE c.kind='dm' AND NOT c.archived
              AND (a.id IN ('master','gpt-agora','agora-ioa') OR a.name GLOB '*_Agora_*')
        """)]
    return token, [*topics[:2], dm], pinned


def preview_app(target, assets):
    app = create_app(db_path=target, frontend_dist=DIST)

    @asynccontextmanager
    async def isolated(app):
        # Replace the entire worker-starting lifespan. Keep real auth, routes,
        # WebSockets, pagination and read receipts against the disposable copy.
        state = app.state
        state.db = Database(target)
        # The live server can still be on the previous schema during pre-release checks.
        # Run normal migrations on the disposable copy only.
        state.db.initialize()
        state.auth = Auth(state.db)
        state.hub = WebSocketHub(state.auth, state.db)
        state.avatars, state.uploads = assets / "avatars", assets / "uploads"
        state.shared_root = Path(os.getenv("AGORA_SHARED_ROOT") or SHARED_ROOT).resolve()
        state.frontend_build = "selfcheck"
        state.runtime = SimpleNamespace(state=lambda: {"global_paused": False, "runtime_mode": "sandbox"})
        state.host_stats = SimpleNamespace(read=empty_stats)
        state.quotas = SimpleNamespace(get=empty_quotas)
        state.hermes = SimpleNamespace(status=lambda: {"authenticated": False})
        state.watchdog = SimpleNamespace(snapshot=lambda: {"checks": [], "recent_actions": []})
        state.notifier = SimpleNamespace(public_config=offline_notifications)
        yield

    async def empty_stats():
        return {"containers": []}

    async def empty_quotas():
        return {"cards": [], "refreshing": False, "updated_at": None, "refresh_interval_sec": 300}

    async def offline_notifications():
        return {"enabled": False, "server_reachable": False, "token": "", "topic": "", "public_ntfy_url": ""}

    app.router.lifespan_context = isolated

    @app.middleware("http")
    async def guard(request, call_next):
        path = request.url.path
        if path.startswith(("/ntfy", "/api/preview/", "/api/internal/", "/api/agent/")):
            return Response(status_code=403)
        if request.method not in ("GET", "HEAD") and not (
            request.method == "POST" and path.startswith(("/api/channels/", "/api/topics/")) and path.endswith("/read")
        ):
            return Response(status_code=403)
        response = await call_next(request)
        if response.headers.get("content-type", "").startswith("text/html"):
            port = request.scope["server"][1]
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                f"connect-src 'self' ws://127.0.0.1:{port}; img-src 'self' data: blob:; object-src 'none'"
            )
        return response

    return app


@contextmanager
def serve(app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False,
                                              ws="websockets-sansio", timeout_graceful_shutdown=1))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            until = time.monotonic() + 3
            while not server.started:
                if not thread.is_alive() or time.monotonic() > until:
                    raise RuntimeError("preview failed to start")
                time.sleep(.01)
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(2)


def chromium():
    if path := os.getenv("AGORA_TEST_CHROMIUM"):
        return path
    cache = Path(os.getenv("PLAYWRIGHT_BROWSERS_PATH", Path.home() / ".cache/ms-playwright"))
    for pattern in ("chromium_headless_shell-*/chrome-*/chrome-headless-shell", "chromium-*/chrome-*/chrome"):
        for path in sorted(cache.glob(pattern), reverse=True):
            if os.access(path, os.X_OK):
                return str(path)
    for name in ("chromium", "chromium-browser", "google-chrome"):
        if path := shutil.which(name):
            return path
    raise RuntimeError("set AGORA_TEST_CHROMIUM to a Chromium executable")


@contextmanager
def browser(profile):
    args = [chromium(), "--headless", "--no-first-run", "--no-default-browser-check",
            "--disable-background-networking", "--disable-extensions", "--disable-sync",
            "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
            "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank"]
    marker = profile / "DevToolsActivePort"
    for attempt in range(2):
        with subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
            try:
                until = time.monotonic() + 3
                while not marker.exists() and process.poll() is None and time.monotonic() < until:
                    time.sleep(.01)
                if process.poll() is not None and not attempt and b"sandbox" in process.stderr.read().lower():
                    # Some headless-shell hosts disable unprivileged user namespaces.
                    args.insert(1, "--no-sandbox")
                    continue
                if not marker.exists():
                    raise RuntimeError("Chromium did not start")
                port = marker.read_text().splitlines()[0]
                with build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{port}/json/list", timeout=2) as r:
                    url = next(t["webSocketDebuggerUrl"] for t in json.load(r) if t["type"] == "page")
                with connect(url, proxy=None, max_size=None, open_timeout=2, close_timeout=.5) as ws:
                    yield Page(ws)
                return
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        process.kill()


class Page:
    """Single-tab DevTools Protocol client. Drain events during every command."""
    def __init__(self, ws):
        self.ws = ws
        self.seq = 0
        self.errors = []
        self.pending = {}
        self.responses = set()
        self.deadline = float("inf")
        for domain in ("Page", "Runtime", "Log", "Network"):
            self.call(domain + ".enable")
        self.call("Network.setBypassServiceWorker", bypass=True)
        self.call("Page.addScriptToEvaluateOnNewDocument", source=PROBES)

    def event(self, method, data):
        rid = data.get("requestId")
        if method == "Network.requestWillBeSent":
            url = urlsplit(data["request"]["url"])
            self.pending[rid] = url.path[:100] if url.scheme in ("http", "https") else url.scheme
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            path = self.pending.pop(rid, "")
            if method.endswith("Failed") and not data.get("canceled"):
                self.errors.append("request failed " + path)
        elif method == "Network.responseReceived":
            path = self.pending.get(rid, "")
            self.responses.add(path)
            if data["response"]["status"] >= 400:
                self.errors.append(f"HTTP {data['response']['status']} {path}")
        elif method == "Runtime.exceptionThrown":
            self.errors.append("pageerror")
        elif method == "Runtime.consoleAPICalled" and data["type"] == "error":
            self.errors.append("console.error")
        elif method == "Log.entryAdded" and data["entry"]["level"] == "error":
            self.errors.append("browser error " + data["entry"]["source"])

    def call(self, method, **params):
        screenshot = method == "Page.captureScreenshot"
        if not screenshot and time.monotonic() >= self.deadline:
            raise TimeoutError("UI check time budget exhausted")
        self.seq += 1
        self.ws.send(json.dumps({"id": self.seq, "method": method, "params": params}))
        until = time.monotonic() + 2 if screenshot else min(time.monotonic() + 4, self.deadline)
        while True:
            msg = json.loads(self.ws.recv(timeout=max(0, until - time.monotonic())))
            if msg.get("id") == self.seq:
                if "error" in msg:
                    raise RuntimeError(method + " failed")
                return msg["result"]
            if "method" in msg:
                self.event(msg["method"], msg.get("params", {}))

    def js(self, expr):
        result = self.call("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in result:
            raise RuntimeError("DOM probe failed at line " + str(result["exceptionDetails"]["lineNumber"]))
        return result["result"].get("value")

    def wait(self, expr, reason, timeout=2):
        until = time.monotonic() + timeout
        while not self.js(expr):
            if time.monotonic() >= until:
                raise RuntimeError(reason)
            time.sleep(.025)

    def settle(self):
        until = time.monotonic() + 2
        while True:
            ready = self.js("ui.frame().then(() => [...document.images].every(i => i.complete))")
            if not self.pending and ready:
                if self.js("[...document.images].some(i => !i.naturalWidth)"):
                    raise RuntimeError("broken images")
                return
            if time.monotonic() >= until:
                raise RuntimeError("pending resources " + str(list(self.pending.values())[:4]))

    def click(self, expr):
        point = self.js(f"ui.point({expr})")
        if not point:
            raise RuntimeError("missing or obstructed control " + expr)
        for action in ("mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", type=action, button="left", clickCount=1, **point)


# Measure the actual scrolling element and its direct message rows, not the
# entire main pane (which also contains the composer and history loader).
PROBES = r"""
window.ui = (() => {
  const q = s => document.querySelector(s);
  const visible = el => !!el?.getClientRects().length &&
    el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true});
  const stream = () => q("main div.h-full.overflow-y-auto");
  const rows = () => stream()?.querySelector(":scope > div > div.space-y-4");
  // The unread divider lives between message rows and has no database record.
  const messages = () => rows()?.querySelectorAll(":scope > :not([role=separator])") ?? [];
  const count = () => messages().length;
  const older = () => rows()?.previousElementSibling?.querySelector("button");
  const frame = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))));
  const point = el => {
    if (!visible(el)) return null;
    el.scrollIntoView({block:"nearest",inline:"nearest"});
    const r = el.getBoundingClientRect(), x = r.left+r.width/2, y = r.top+r.height/2;
    return el.contains(document.elementFromPoint(x,y)) ? {x,y} : null;
  };
  const group = () => [...document.querySelectorAll("aside button[aria-expanded],section[aria-label=聊天列表] button[aria-expanded]")]
    .find(b => visible(b) && b.querySelector("span")?.textContent === "AIDND");
  const roster = (names, expanded) => {
    const b = group();
    if (!b || b.ariaExpanded !== String(expanded)) return false;
    const list = b.parentElement.parentElement;
    const pinned = [...list.querySelectorAll(":scope > button")];
    const members = [...b.parentElement.querySelectorAll("button:not([aria-expanded])")].filter(visible);
    return names.length >= 3 && pinned.length === names.length &&
      pinned.every((el,i) => visible(el) && el === list.children[i]) &&
      names.every(name => pinned.some(el => el.querySelector("span.truncate[title]")?.title === name)) &&
      ![...list.querySelectorAll("button[aria-expanded]")].some(el => el.querySelector("span")?.textContent === "Agora") &&
      (expanded ? members.length > 0 && members.length === Number(b.querySelectorAll("span")[1]?.textContent)
                : members.length === 0);
  };
  const tab = name => [...document.querySelectorAll("nav button,aside button")]
    .find(el => visible(el) && el.innerText.includes(name));
  const measure = (expectRows, summary) => {
    const errors = [], root = document.documentElement;
    if (root.scrollWidth > innerWidth+1 || root.scrollLeft !== 0)
      errors.push("document overflow " + [root.scrollWidth,innerWidth,root.scrollLeft]);
    const header = [...document.querySelectorAll("header")].find(visible);
    let badges = 0, visibleRows = 0;
    if (!header) errors.push("missing header");
    else {
      const h = header.getBoundingClientRect();
      if (h.right > innerWidth+1 || h.left < -1) errors.push("header outside viewport");
      const controls = [...header.querySelectorAll("button,[role=button],[role=status],span.rounded-full")]
        .filter(el => visible(el) && el.innerText.trim());
      badges = controls.length;
      if (summary && !controls.some(el => el.innerText.includes("上下文已管理")))
        errors.push("missing context badge");
      controls.forEach((el,i) => {
        const r = el.getBoundingClientRect();
        let clipped = r.right > h.right+1 || r.left < h.left-1 || r.width <= 0 || r.height <= 0 ||
          el.scrollWidth > el.clientWidth+1;
        let boundary = h.right;
        for (let p=el.parentElement; p && p!==header; p=p.parentElement) {
          const box = p.getBoundingClientRect();
          if (getComputedStyle(p).overflowX !== "visible") {
            boundary = Math.min(boundary, box.right);
            if (r.left < box.left-1 || r.right > box.right+1) clipped = true;
          }
        }
        if (clipped) errors.push("header clipping #" + i + " right/bound/scroll/client " +
          [Math.round(r.right),Math.round(boundary),el.scrollWidth,el.clientWidth]);
      });
    }
    const v = stream();
    if (expectRows) {
      if (!visible(v) || !rows()) errors.push("missing message viewport");
      else {
        if (v.scrollWidth > v.clientWidth+1 || v.scrollLeft !== 0)
          errors.push("message overflow " + [v.scrollWidth,v.clientWidth,v.scrollLeft]);
        const rect = v.getBoundingClientRect();
        for (const el of messages()) {
          const r = el.getBoundingClientRect();
          const l = Math.max(0,r.left,rect.left), t = Math.max(0,r.top,rect.top);
          const w = Math.min(innerWidth,r.right,rect.right)-l, h = Math.min(innerHeight,r.bottom,rect.bottom)-t;
          if (w>0 && h>0 && visible(el) && el.contains(document.elementFromPoint(l+w/2,t+h/2))) visibleRows++;
        }
        if (!visibleRows) errors.push("blank message viewport");
      }
    }
    const broken = [...document.images].filter(i => !i.complete || !i.naturalWidth);
    if (broken.length) errors.push("broken images " + broken.length);
    return {errors, visibleRows, badges, viewport:innerWidth+'x'+innerHeight, documentWidth:root.scrollWidth,
            scrollTop:v?.scrollTop, scrollLeft:v?.scrollLeft, scrollWidth:v?.scrollWidth, clientWidth:v?.clientWidth};
  };
  return {q,visible,stream,rows,count,older,frame,point,group,roster,tab,measure};
})();
"""


def check_geometry(page, topic, result):
    metrics = page.js(f"ui.measure({json.dumps(bool(topic))}, {json.dumps(bool(topic and topic['summary']))})")
    errors = metrics.pop("errors")
    if metrics["viewport"] != result.get("viewport", metrics["viewport"]):
        errors.append("wrong viewport " + metrics["viewport"])
    result.setdefault("samples", []).append(metrics)
    if errors:
        raise RuntimeError(" | ".join(errors))


def topic_page(page, base, topic, width, result):
    tid = topic["id"]
    page.responses.clear()
    page.call("Page.navigate", url=f"{base}/?topic={tid}&width={width}")
    page.wait(f"location.search === '?topic={tid}&width={width}' && window.ui && ui.visible(ui.stream()) && ui.count()",
              "topic did not render")
    page.settle()
    if f"/api/topics/{tid}" not in page.responses:
        raise RuntimeError("requested topic was not loaded")
    left = 'aside' if width >= 768 else ('section[aria-label=聊天列表]' if topic["kind"] in
                                        ("dm", "agent_dm", "group") else 'section[aria-label=话题列表]')
    split = page.js(f"""(() => {{
        const left = ui.q('{left}'), main = ui.q("main").getBoundingClientRect();
        if (innerWidth < 600) return !ui.visible(left) && ui.visible(ui.q('main [aria-label=返回列表]'));
        return ui.visible(left) && left.getBoundingClientRect().right <= main.left+1 && main.right <= innerWidth+1;
    }})()""")
    if not split:
        raise RuntimeError("unexpected single/split pane layout")
    check_geometry(page, topic, result)
    # Exercise the real history loader, including tables outside the initial 30 rows.
    count = page.js("ui.count()")
    while count < min(topic["message_count"], HISTORY_LIMIT):
        page.wait("ui.visible(ui.older())", "missing history loader")
        page.js("ui.older().click()")
        page.wait(f"ui.count() > {count}", "history did not expand")
        count = page.js("ui.count()")
    result["loaded"] = count
    if count > topic["message_count"]:
        raise RuntimeError("unexpected message count")
    page.settle()
    targets = page.js("""(() => {
      const v=ui.stream(), end=v.scrollHeight-v.clientHeight;
      const tables=[...v.querySelectorAll('table')];
      const offsets=tables.slice(0,5).map(t => t.getBoundingClientRect().top-v.getBoundingClientRect().top+v.scrollTop);
      // When sampling a partial history, avoid triggering infinite scroll again.
      const start=ui.older() ? 101 : 0;
      return [...new Set([start,end/4,end/2,3*end/4,...offsets,end].map(y=>Math.round(Math.min(end,Math.max(start,y)))))];
    })()""")
    for top in targets:
        page.js(f"ui.stream().scrollTop={top}; ui.frame()")
        check_geometry(page, topic, result)


def interactions(page, width, pinned):
    page.click("ui.q('main textarea')")
    page.js("ui.q('main textarea').select()")
    page.call("Input.insertText", text="请帮我找@")
    page.wait("ui.q('main textarea').value === '请帮我找@' && ui.visible(ui.q('main [role=listbox] [role=option]'))",
              "mention menu did not open")
    page.settle()
    for kind in ("keyDown", "keyUp"):
        page.call("Input.dispatchKeyEvent", type=kind, key="Escape", code="Escape", windowsVirtualKeyCode=27)
    page.wait("!ui.visible(ui.q('main [role=listbox]'))", "Escape did not dismiss mention menu")
    if width < 600:
        page.click("ui.q('main [aria-label=返回列表]')")
    for index, expanded in enumerate(("true", "false", "true")):
        if index:
            page.click("ui.group()")
        page.wait(f"ui.roster({json.dumps(pinned)},{expanded})", "pinned Agora or AIDND expansion " + expanded)
    page.settle()


def section_page(page, width, section, result):
    desktop, mobile, heading = {
        "decisions": ("Master 拍板台", "拍板", "Decision Inbox"),
        "ops": ("专家与运维台", "运维", "Team & Ops"),
    }[section]
    page.click(f"ui.tab('{desktop if width >= 768 else mobile}')")
    page.wait(f"ui.q('header h2')?.innerText.includes('{heading}')", "missing " + section)
    if section == "ops":
        page.wait("ui.visible(ui.q('[role=group][aria-label]'))", "missing ops roster")
    page.settle()
    check_geometry(page, None, result)


def run_case(page, directory, result, action):
    try:
        action()
    except Exception as exc:
        page.errors.append(str(exc) or type(exc).__name__)
    result["errors"], page.errors = page.errors, []
    result["ok"] = not result["errors"]
    if not result["ok"]:
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            data = page.call("Page.captureScreenshot", format="png", captureBeyondViewport=False)["data"]
            with tempfile.NamedTemporaryFile(prefix=f"{result['viewport']}-{result['scene']}-", suffix=".png",
                                             dir=directory, delete=False) as out:
                out.write(base64.b64decode(data))
                result["screenshot"] = str(Path(out.name).resolve())
        except Exception as exc:
            result["errors"].append("screenshot failed " + type(exc).__name__)


def run(source, directory, results):
    deadline = time.monotonic() + 25  # Leave time to save a screenshot and shut down.
    if not (DIST / "index.html").is_file():
        raise RuntimeError("frontend/dist is missing")
    with tempfile.TemporaryDirectory(prefix="agora-ui-") as temp:
        target = Path(temp) / "snapshot.db"
        token, topics, pinned = snapshot(source, target)
        with serve(preview_app(target, source.parent)) as base, browser(Path(temp) / "profile") as page:
            page.deadline = deadline
            page.call("Network.setCookie", name=COOKIE_NAME, value=token, url=base, httpOnly=True)
            for width, height in SIZES:
                page.call("Emulation.setDeviceMetricsOverride", width=width, height=height,
                          deviceScaleFactor=1, mobile=width < 768)
                size = f"{width}x{height}"
                for label, topic in zip(("long-1", "long-2", "dm"), topics):
                    item = {"viewport": size, "scene": label, "topic_id": topic["id"],
                            "messages": topic["message_count"]}
                    results.append(item)
                    run_case(page, directory, item, lambda: topic_page(page, base, topic, width, item))
                    if time.monotonic() >= deadline and not item["ok"]:
                        return
                for name in ("interactions", "decisions", "ops"):
                    item = {"viewport": size, "scene": name}
                    results.append(item)
                    action = (lambda: interactions(page, width, pinned)) if name == "interactions" else (
                        lambda: section_page(page, width, name, item))
                    run_case(page, directory, item, action)
                    if time.monotonic() >= deadline and not item["ok"]:
                        return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "data/agora.db")
    parser.add_argument("--screenshot-dir", "--output-dir", type=Path, default=SHOTS)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    started = time.monotonic()
    results = []
    try:
        run(args.db.expanduser().resolve(), args.screenshot_dir.expanduser().resolve(), results)
    except Exception as exc:
        results.append({"ok": False, "scene": "setup", "errors": [str(exc) or type(exc).__name__]})
    ok = bool(results) and all(item["ok"] for item in results)
    elapsed = round(time.monotonic() - started, 2)
    if args.json:
        print(json.dumps({"ok": ok, "seconds": elapsed, "results": results}, ensure_ascii=False))
    else:
        for item in results:
            print("PASS" if item["ok"] else "FAIL", item.get("viewport", ""), item["scene"],
                  f"#{item['topic_id']} ({item['messages']} messages)" if "topic_id" in item else "",
                  *item["errors"], item.get("screenshot", ""))
        print(f"{sum(item['ok'] for item in results)}/{len(results)} passed in {elapsed}s")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
