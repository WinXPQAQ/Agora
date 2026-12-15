"""Exercise compact, unfolded and desktop navigation against the built UI."""
from backend.db import Database, insert_message, insert_topic
from .browser_support import mobile_workspace
from .test_agent_roster_browser import mobile_row, sidebar_row
from .test_api import paths


def expect_split(pw, page, left):
    detail = page.get_by_role("main")
    pw.expect(left).to_be_visible()
    pw.expect(detail.locator("textarea")).to_be_visible()
    pw.expect(detail.get_by_role("button", name="返回列表")).to_be_hidden()
    left_box, right_box = left.bounding_box(), detail.bounding_box()
    assert left_box["width"] >= 200 and right_box["width"] >= 300
    assert left_box["x"] + left_box["width"] <= right_box["x"] + 1
    assert abs(left_box["y"] - right_box["y"]) <= 1
    assert right_box["x"] + right_box["width"] <= page.viewport_size["width"] + 1
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    for element in (detail.locator("header"), detail.locator("form")):
        # App-level overflow:hidden alone can mask clipped header actions or the send button.
        assert element.evaluate("el => el.scrollWidth <= el.clientWidth + 1")


def expect_mobile_nav(pw, page):
    nav = page.get_by_role("navigation")
    pw.expect(nav).to_be_in_viewport(ratio=1)
    for label in ("聊天", "话题", "拍板", "运维"):
        pw.expect(nav.get_by_role("button").filter(has=page.get_by_text(label, exact=True))).to_be_visible()
    return nav


def test_chat_selection_and_draft_survive_fold_and_desktop_breakpoints(paths):
    with mobile_workspace() as (pw, context, base):
        page = context.new_page()  # Folded external screen, 390 x 844.
        page.goto(base)
        roster = page.get_by_role("region", name="聊天列表")
        dms = mobile_row(page, "GPT_Agora")
        main = page.get_by_role("main")
        composer = main.locator("textarea")
        back = main.get_by_role("button", name="返回列表")
        expect_mobile_nav(pw, page)
        pw.expect(composer).to_be_hidden()
        dms.click()
        pw.expect(main.get_by_role("heading", name="GPT_Agora", exact=True)).to_be_visible()
        pw.expect(roster).to_be_hidden()
        pw.expect(page.get_by_role("navigation")).to_be_hidden()
        pw.expect(back).to_be_visible()
        draft = "保留在私聊里的未发送草稿"
        composer.fill(draft)

        page.set_viewport_size({"width": 680, "height": 820})
        expect_split(pw, page, roster)
        expect_mobile_nav(pw, page)
        pw.expect(page.get_by_role("complementary")).to_be_hidden()
        pw.expect(composer).to_have_value(draft)
        roster.get_by_role("button", name="公司大厅", exact=False).click()
        pw.expect(main.get_by_role("heading", name="公司大厅", exact=True)).to_be_visible()
        pw.expect(composer).to_have_value("")
        expect_split(pw, page, roster)
        dms.click()
        pw.expect(composer).to_have_value(draft)

        page.set_viewport_size({"width": 600, "height": 820})
        expect_split(pw, page, roster)
        page.set_viewport_size({"width": 599, "height": 820})
        pw.expect(back).to_be_visible()
        pw.expect(roster).to_be_hidden()
        pw.expect(composer).to_have_value(draft)
        back.click()
        pw.expect(dms).to_be_visible()
        pw.expect(composer).to_be_hidden()
        expect_mobile_nav(pw, page)
        dms.click()
        page.set_viewport_size({"width": 767, "height": 820})
        expect_split(pw, page, roster)
        expect_mobile_nav(pw, page)

        for width in (768, 1280):
            page.set_viewport_size({"width": width, "height": 800})
            pw.expect(sidebar_row(page, "GPT_Agora")).to_be_visible()
            pw.expect(roster).to_be_hidden()
            pw.expect(page.get_by_role("navigation")).to_be_hidden()
            expect_split(pw, page, page.get_by_role("complementary"))
            pw.expect(composer).to_have_value(draft)


def test_unfolded_topics_have_switchable_detail_and_persistent_tabs(paths):
    db = Database(paths[0])
    db.initialize()
    titles = ("外屏布局讨论", "内屏布局讨论")
    with db.connect(write=True) as conn:
        forum = conn.execute("SELECT id FROM channels WHERE slug='aidnd-product'").fetchone()["id"]
        for title in titles:
            topic = insert_topic(conn, forum, title, "system", "system")
            insert_message(conn, topic, "agent", "master", "Agora", "#6366f1", f"讨论记录：{title}")
    with mobile_workspace() as (pw, context, base):
        page = context.new_page()
        page.set_viewport_size({"width": 680, "height": 820})
        page.goto(base)
        main = page.get_by_role("main")
        pw.expect(main.get_by_role("heading", name="公司大厅", exact=True)).to_be_visible()
        nav = expect_mobile_nav(pw, page)
        nav.get_by_role("button", name="话题").click()
        topics = page.get_by_role("region", name="话题列表")
        for title in titles:
            topics.get_by_role("button", name=title, exact=False).click()
            pw.expect(main.get_by_role("heading", name=title, exact=True)).to_be_visible()
            pw.expect(main.get_by_text(f"讨论记录：{title}", exact=True)).to_be_visible()
            expect_split(pw, page, topics)
        draft = "待补充的验收细节"
        main.locator("textarea").fill(draft)
        page.set_viewport_size({"width": 390, "height": 844})
        pw.expect(topics).to_be_hidden()
        pw.expect(main.get_by_role("button", name="返回列表")).to_be_visible()
        pw.expect(main.locator("textarea")).to_have_value(draft)
        page.set_viewport_size({"width": 680, "height": 820})
        expect_split(pw, page, topics)
        pw.expect(main.get_by_role("heading", name=titles[-1], exact=True)).to_be_visible()
        pw.expect(main.locator("textarea")).to_have_value(draft)
        nav.get_by_role("button", name="拍板").click()
        pw.expect(page.get_by_role("heading", name="Decision Inbox · Master 拍板台")).to_be_visible()
        nav.get_by_role("button", name="运维").click()
        pw.expect(page.get_by_role("group", name="GPT_Agora", exact=True)).to_be_visible()
        nav.get_by_role("button", name="聊天").click()
        mobile_row(page, "Agora").click()
        pw.expect(main.get_by_role("heading", name="Agora", exact=True)).to_be_visible()
        expect_mobile_nav(pw, page)
