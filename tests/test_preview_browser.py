from urllib.parse import urlsplit
from unittest.mock import AsyncMock

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse, Response

from backend.db import Database
from backend.proxy import ContainerAddresses
from .browser_support import mobile_workspace
from .test_api import paths, serve_test_app


def test_legacy_decision_and_markdown_open_through_the_preview_proxy(paths, monkeypatch):
    workstation = FastAPI()

    @workstation.get("/demo", response_class=PlainTextResponse)
    async def demo(request: Request):
        return "预览已加载 " + request.query_params["view"]

    @workstation.get("/icon.svg")
    async def icon():
        return Response('<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>', media_type="image/svg+xml")

    monkeypatch.setattr(ContainerAddresses, "get", AsyncMock(return_value="127.0.0.1"))
    db = Database(paths[0])
    db.initialize()
    with serve_test_app(workstation, preview=True) as upstream:
        port = urlsplit(upstream).port
        raw = f"http://pc-gpt:{port}/demo?view=mobile#details"
        path = f"/api/preview/pc-gpt/{port}/demo?view=mobile#details"
        markdown = f"[试玩]({raw})、[外部说明](https://example.org/docs) 和原始地址 `{raw}`"
        markdown += f"\n\n![工作站图标](http://pc-gemini:{port}/icon.svg)"
        with db.connect(write=True) as conn:
            conn.execute("UPDATE decisions SET preview_url = ?, summary_md = ?", (raw, markdown))
        with mobile_workspace() as (pw, context, base):
            # Replay an older API response to exercise the frontend during a rolling upgrade.
            def old_decisions(route):
                response = route.fetch()
                decisions = response.json()
                assert decisions[0]["preview_url"] == path
                decisions[0]["preview_url"] = raw
                route.fulfill(response=response, json=decisions)

            page = context.new_page()
            page.route("**/api/decisions?*", old_decisions)
            page.goto(base)
            page.get_by_role("navigation").get_by_role("button", name="拍板").click()
            external = page.get_by_role("link", name="新窗打开")
            pw.expect(external).to_have_attribute("href", path)
            pw.expect(page.get_by_role("link", name="试玩")).to_have_attribute("href", path)
            pw.expect(page.get_by_role("link", name="外部说明")).to_have_attribute("href", "https://example.org/docs")
            pw.expect(page.get_by_alt_text("工作站图标")).to_have_attribute("src", f"/api/preview/pc-gemini/{port}/icon.svg")
            pw.expect(page.locator("code")).to_have_text(raw)
            page.get_by_role("button", name="站内预览").click()
            pw.expect(page.frame_locator("iframe").locator("body")).to_contain_text("预览已加载 mobile")
            with page.expect_popup() as opened:
                external.click()
            pw.expect(opened.value.locator("body")).to_contain_text("预览已加载 mobile")
            assert opened.value.url == base + path
