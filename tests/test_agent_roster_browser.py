from backend.ws_hub import WebSocketHub
from .browser_support import mobile_workspace
from .test_api import bearer, paths
from .test_avatars import image_bytes


def portrait(context, base, color):
    response = context.request.post(base + "/api/avatars", multipart={
        "file": {"name": "portrait.png", "mimeType": "image/png", "buffer": image_bytes("PNG", color)},
    })
    assert response.ok
    return response.json()["avatar_url"]


def sidebar_row(page, name):
    return page.locator("aside:visible").get_by_role("button").filter(has=page.get_by_title(name, exact=True))


def mobile_row(page, name):
    return page.locator("section:visible button").filter(has=page.get_by_title(name, exact=True))


def expect_portrait(pw, row, url):
    image = row.locator("img")
    pw.expect(image).to_have_attribute("src", url)
    pw.expect(image).to_have_js_property("naturalWidth", 3)


def expect_identity(pw, container, full, chosen, subtitle, theme_color):
    name = container.get_by_title(full, exact=True)
    info = container.get_by_text(subtitle, exact=True)
    pw.expect(name).to_have_text(chosen)
    pw.expect(info).to_be_visible()
    first, second = name.bounding_box(), info.bounding_box()
    assert first["y"] + first["height"] <= second["y"] + 1
    assert abs(first["x"] - second["x"]) <= 1
    # A compiled stylesheet with a missing Tailwind color would inherit the name's color.
    assert info.evaluate("""(el, token) => {
        const swatch = document.createElement('span')
        swatch.style.color = 'var(--color-' + token + ')'
        document.body.append(swatch)
        const expected = getComputedStyle(swatch).color
        swatch.remove()
        return getComputedStyle(el).color === expected
    }""", theme_color)


def test_employee_identity_on_desktop_and_mobile_and_full_name_lookup(paths):
    with mobile_workspace() as (pw, context, base):
        roster = base + "/api/agents"
        employees = [
            ("vesper", "neon_AIDND_Vesper", "agy", "gemini-4-neon-high"),
            ("cinder", "sol_AIDND_Cinderrook", "codex", ""),
            ("seraphine", "opus_AIDND_Seraphine", "local", "claude-opus-5-5"),
        ]
        for employee_id, full, provider, model in employees:
            assert context.request.post(roster, data={
                "id": employee_id, "name": full, "role_title": "QA", "persona": "Review",
                "provider": provider, "model": model,
            }).ok
        desktop, mobile = context.new_page(), context.new_page()
        desktop.set_viewport_size({"width": 1280, "height": 900})
        surfaces = [(desktop, sidebar_row), (mobile, mobile_row)]
        for page, row in surfaces:
            page.goto(base)
            for full, chosen, subtitle, color in [
                ("neon_AIDND_Vesper", "Vesper", "AIDND · neon", "purple-400"),
                ("sol_AIDND_Cinderrook", "Cinderrook", "AIDND · sol", "slate-300"),
                ("opus_AIDND_Seraphine", "Seraphine", "AIDND · opus 5.5", "orange-400"),
                ("Agora", "Agora", "Agora · neon", "purple-400"),
                ("GPT_Agora", "GPT_Agora", "Agora · astra 6.2", "slate-300"),
            ]:
                expect_identity(pw, row(page, full), full, chosen, subtitle, color)

        name = "neon_AIDND_Vesper"
        mobile_row(mobile, name).click()
        header = mobile.locator("main:visible header")
        pw.expect(header.get_by_role("heading", name="Vesper", exact=True)).to_be_visible()
        expect_identity(pw, header, name, "Vesper", "AIDND · neon", "purple-400")

        assert context.request.patch(roster + "/vesper", data={"model": "claude-sonnet-4-5"}).ok
        for container in (header, sidebar_row(desktop, name)):
            expect_identity(pw, container, name, "Vesper", "AIDND · sonnet", "orange-400")
        desktop.get_by_role("button", name="专家与运维台").click()
        card = desktop.get_by_role("group", name=name, exact=True)
        expect_identity(pw, card, name, "Vesper", "AIDND · sonnet", "orange-400")

        # A quick mention inserts the real display name while keeping the full name in the tooltip.
        desktop.locator("aside:visible").get_by_role("button", name="公司大厅", exact=False).click()
        desktop.get_by_title(f"点击 @Vesper · {name} (QA)").click()
        pw.expect(desktop.locator("main:visible textarea")).to_have_value("@Vesper ")

        message = f"{name} 已完成校对"
        assert context.request.post(base + "/api/agent/dm", headers=bearer(paths, "vesper"),
                                    data={"content": message}).ok
        desktop.get_by_title("全文搜索 (⌘K)").click()
        desktop.get_by_placeholder("全文搜索话题与消息（SQLite FTS5）…").fill(name)
        pw.expect(desktop.get_by_role("button").filter(has=desktop.get_by_text(message, exact=True))).to_be_visible()


def test_live_hire_and_avatar_change_survive_an_older_roster_response(paths, monkeypatch):
    monkeypatch.setenv("AGORA_SANDBOX_STEP_MS", "60000")
    chosen_name = "CinderrookWithAnExceptionallyLongNameForTheNarrowChatList"
    name = f"sol_AIDND_{chosen_name}"
    with mobile_workspace() as (pw, context, base):
        page = context.new_page()
        page.set_viewport_size({"width": 1100, "height": 840})
        page.goto(base)
        page.wait_for_load_state("networkidle")
        pw.expect(page.get_by_title("点击重新探测 IPv6 直连速度")).to_be_visible()
        first = portrait(context, base, "red")
        second = portrait(context, base, "blue")
        roster_url = base + "/api/agents"
        held = []

        def hold_first_snapshot(route):
            if not held:
                held.append(route)
            else:
                route.continue_()

        page.route(roster_url, hold_first_snapshot)
        with page.expect_request(roster_url):
            hired = context.request.post(roster_url, data={
                "id": "sol", "name": name, "role_title": "QA", "persona": "Review", "provider": "local",
                "avatar_url": first,
            })
            assert hired.ok
        row = sidebar_row(page, name)
        expect_portrait(pw, row, first)
        route, = held
        older = route.fetch()
        assert next(a for a in older.json() if a["id"] == "sol")["avatar_url"] == first
        assert context.request.patch(roster_url + "/sol", data={"avatar_url": second}).ok
        expect_portrait(pw, row, second)
        with page.expect_response(roster_url):
            route.fulfill(response=older)
        page.wait_for_load_state("networkidle")
        expect_portrait(pw, row, second)

        mobile = context.new_page()
        mobile.set_viewport_size({"width": 320, "height": 720})
        mobile.goto(base)
        rows = [row, mobile_row(mobile, name)]
        for entry in rows:
            expect_portrait(pw, entry, second)
        dm = context.request.post(base + "/api/agent/dm", data={"content": "待验收"}, headers={
            "Authorization": "Bearer " + hired.json()["api_token"],
        })
        assert dm.ok
        avatar_positions = [entry.locator("img").bounding_box()["x"] for entry in rows]
        assert context.request.post(roster_url + "/sol/steer", data={
            "topic_id": dm.json()["topic_id"], "content": "请核验",
        }).ok
        for entry, avatar_left in zip(rows, avatar_positions):
            working = entry.get_by_role("img", name="正在工作")
            pw.expect(working).to_have_attribute("title", "正在工作")
            dot = working.bounding_box()
            avatar = entry.locator("img").bounding_box()
            assert dot["x"] + dot["width"] <= avatar_left == avatar["x"]
            label = entry.get_by_title(name, exact=True)
            pw.expect(label).to_have_text(chosen_name)
            pw.expect(label).to_have_css("text-overflow", "ellipsis")
            assert label.evaluate("el => el.clientWidth > 0 && el.scrollWidth > el.clientWidth")
            unread = entry.get_by_text("1", exact=True)
            pw.expect(unread).to_have_css("flex-shrink", "0")
            pw.expect(unread).to_have_css("white-space", "nowrap")
            badge, text, bounds = unread.bounding_box(), label.bounding_box(), entry.bounding_box()
            assert avatar["x"] + avatar["width"] <= text["x"]
            assert text["x"] + text["width"] <= badge["x"]
            assert badge["x"] + badge["width"] <= bounds["x"] + bounds["width"]
            assert abs((badge["y"] + badge["height"] / 2) - (dot["y"] + dot["height"] / 2)) <= 1
            pw.expect(entry.get_by_text("运行中", exact=True)).to_have_count(0)


def test_missing_dm_profile_and_missed_socket_update_recover_without_reload(paths, monkeypatch):
    original = WebSocketHub.publish
    dropped = []

    def lose_profile_event(hub, event, payload):
        if event == "agent.updated":
            dropped.append(hub)
        else:
            original(hub, event, payload)

    monkeypatch.setattr(WebSocketHub, "publish", lose_profile_event)
    with mobile_workspace() as (pw, context, base):
        first = portrait(context, base, "red")
        second = portrait(context, base, "green")
        roster_url = base + "/api/agents"
        assert context.request.patch(roster_url + "/gemini", data={"avatar_url": first}).ok
        dropped.clear()
        page = context.new_page()
        page.set_viewport_size({"width": 1100, "height": 840})
        requests = []
        initial = []

        def incomplete_initial_roster(route):
            requests.append(route.request)
            if len(requests) == 1:
                initial.append(route)
            else:
                route.continue_()

        page.route(roster_url, incomplete_initial_roster)
        with page.expect_request(roster_url):
            page.goto(base)
        pw.expect(page.get_by_title("点击重新探测 IPv6 直连速度")).to_be_visible()
        route, = initial
        response = route.fetch()
        route.fulfill(response=response, json=[a for a in response.json() if a["id"] != "gemini"])
        row = sidebar_row(page, "Gemini_AIDND")
        expect_portrait(pw, row, first)
        assert len(requests) == 2  # The DM channel identified the missing employee.
        page.evaluate("window.sameRosterPage = true")

        assert context.request.patch(roster_url + "/gemini", data={"avatar_url": second}).ok
        assert len(dropped) == 1
        hub, = dropped
        cookie = next(c["value"] for c in context.cookies(base) if c["name"] == "agora_session")
        # The same session may immediately authenticate the next WebSocket after this disconnect.
        hub.loop.call_soon_threadsafe(hub.disconnect_session, cookie)
        expect_portrait(pw, row, second)
        assert page.evaluate("window.sameRosterPage") is True
        assert len(requests) == 3

        # Unknown status frames also invalidate the roster, even without a new DM channel.
        assert context.request.patch(roster_url + "/gemini", data={"avatar_url": first}).ok
        for _ in range(5):
            original(hub, "agent.status", {"agent_id": "unknown-employee", "status": "working"})
        expect_portrait(pw, row, first)
        assert len(requests) == 4

        # Replay a changed display name from a public profile event independently of the PATCH naming policy.
        employee = next(a for a in context.request.get(roster_url).json() if a["id"] == "gemini")
        original(hub, "agent.updated", {**employee, "name": "neon_AIDND_Vesper"})
        expect_portrait(pw, sidebar_row(page, "neon_AIDND_Vesper"), first)
        pw.expect(row).to_have_count(0)
