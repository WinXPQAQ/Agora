"""Real browser, isolated HQ. Exercise Master confirmation and a later owner handoff."""
from backend.db import Database, insert_message, insert_topic
from .browser_support import mobile_workspace
from .test_api import bearer, paths


def expect_fits(pw, page, *controls):
    for control in controls:
        pw.expect(control).to_be_in_viewport(ratio=1)
        assert control.evaluate("""el => {
            const r = el.getBoundingClientRect(), p = el.parentElement.getBoundingClientRect()
            return el.scrollWidth <= el.clientWidth+1 && r.left >= p.left-1 && r.right <= p.right+1
        }""")
    assert page.evaluate("""document.documentElement.scrollWidth <= innerWidth &&
        [...document.querySelectorAll('main, main header')].every(el => el.scrollWidth <= el.clientWidth+1)""")


def test_master_confirms_after_review_and_can_follow_both_directions(paths):
    db = Database(paths[0])
    db.initialize()
    with db.connect(write=True) as conn:
        channel = conn.execute("SELECT id FROM channels WHERE slug='aidnd-product'").fetchone()[0]
        old = insert_topic(conn, channel, "原型验收", "boss", "1")
        insert_message(conn, old, "agent", "gemini", "Gemini", "#a855f7", "保留原始验收结论")
        conn.execute("UPDATE topics SET context_summary='验收摘要' WHERE id=?", (old,))

    with mobile_workspace() as (pw, context, base):
        page = context.new_page()
        page.set_viewport_size({"width": 320, "height": 780})
        page.goto(base + f"/#/topic/{old}")
        main = page.get_by_role("main")
        launch = main.get_by_role("button", name="接力新话题")
        dialog = page.get_by_role("dialog", name="接力新话题")
        confirm = dialog.get_by_role("button", name="确认接力")
        title = dialog.get_by_role("textbox", name="新阶段标题")
        pw.expect(main.get_by_text("保留原始验收结论")).to_be_visible()
        expect_fits(pw, page, launch, main.get_by_role("button", name="完成", exact=True))
        main.locator("textarea").fill("原话题草稿")
        launch.click()
        pw.expect(confirm).to_be_disabled()
        page.keyboard.press("Escape")
        pw.expect(dialog).to_have_count(0)
        launch.click()
        assert page.evaluate("window.__agoraHandleBack()") is True
        pw.expect(dialog).to_have_count(0)
        launch.click()
        title.fill("接口联调")
        expect_fits(pw, page, dialog, title, confirm)
        api = base + "/api/projects/AIDND"
        with page.expect_response(api + "/rollover") as conflict:
            confirm.click()
        assert conflict.value.status == 409
        pw.expect(dialog.get_by_role("alert")).to_contain_text("distill")
        pw.expect(title).to_have_value("接口联调")
        assert context.request.post(api + "/distill", data={
            "topic_id": old, "base_revision": 0, "content": "第一版结论",
        }).ok
        with page.expect_response(api + "/rollover") as response:
            confirm.click()
        assert response.value.ok
        mid = response.value.json()["new_topic"]["id"]
        pw.expect(dialog).to_have_count(0)
        pw.expect(main.get_by_role("heading", name="接口联调")).to_be_visible()
        pw.expect(main.get_by_text("PROJECT_MEMORY revision 1", exact=False)).to_be_visible()
        previous = main.get_by_role("button", name=f"承接自 #{old}", exact=True)
        previous.click()
        pw.expect(main.locator("textarea")).to_have_value("原话题草稿")
        pw.expect(main.get_by_text("保留原始验收结论")).to_be_visible()
        pw.expect(launch).to_have_count(0)
        pw.expect(main.get_by_role("button", name="重开")).to_have_count(0)
        banner = main.get_by_text("本话题已阶段沉淀并接力至新话题", exact=True)
        forward = main.get_by_role("button", name=f"前往 #{mid}", exact=True)
        for width in (320, 680, 1280):
            page.set_viewport_size({"width": width, "height": 820})
            expect_fits(pw, page, banner, forward)
        forward.click()
        pw.expect(previous).to_be_visible()

        # A different client advances this stage. No reload, forced switch or lost link.
        owner = bearer(paths, "gemini")
        assert context.request.post(base + "/api/agent/post", headers=owner, data={
            "channel_slug": "aidnd-product", "topic_id": mid, "content": "联调验收通过",
        }).ok
        assert context.request.post(api + "/distill", data={
            "topic_id": mid, "base_revision": 1, "unchanged": True,
        }).ok
        third = context.request.post(base + "/api/agent/projects/AIDND/rollover", headers=owner, data={
            "topic_id": mid, "title": "上线准备",
        })
        assert third.ok
        last = third.json()["new_topic"]["id"]
        onward = main.get_by_role("button", name=f"前往 #{last}", exact=True)
        pw.expect(main.get_by_text("联调验收通过", exact=True)).to_be_visible()
        for width in (1280, 768, 680, 600, 390, 320):
            page.set_viewport_size({"width": width, "height": 820})
            expect_fits(pw, page, previous, banner, onward)
        onward.click()
        pw.expect(main.get_by_role("heading", name="上线准备")).to_be_visible()
        main.get_by_role("button", name=f"承接自 #{mid}", exact=True).click()
        previous.click()
        pw.expect(main.get_by_text("保留原始验收结论")).to_be_visible()
