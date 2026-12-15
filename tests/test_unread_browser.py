"""Mobile unread regression. Build frontend/dist and install Playwright with Chromium to run."""
from collections import Counter
from urllib.parse import urlsplit

import pytest

from backend.db import Database, ensure_stream_topic, insert_message, insert_topic
from .browser_support import mobile_workspace
from .test_api import bearer, paths, wait_for


def test_mobile_channel_and_topic_badges_with_live_messages(paths):
    db = Database(paths[0])
    db.initialize()
    db.set_setting("global_paused", "true")
    with db.connect(write=True) as conn:
        channel = conn.execute("SELECT * FROM channels WHERE slug = 'dm-master'").fetchone()
        primary, _ = ensure_stream_topic(conn, channel)
        history = insert_topic(conn, channel["id"], "历史巡检", "system", "system")
        for topic_id in (primary, history):
            insert_message(conn, topic_id, "agent", "master", "Agora", "#6366f1", "待阅消息")
        forum_id = conn.execute("SELECT id FROM channels WHERE slug = 'aidnd-product'").fetchone()["id"]
        for title in ("待验收的话题", "相邻话题"):
            topic_id = insert_topic(conn, forum_id, title, "system", "system")
            insert_message(conn, topic_id, "agent", "master", "Agora", "#6366f1", "交付结果")
    stream = f"/api/channels/{channel['id']}/stream"
    with mobile_workspace() as (pw, context, base):
        page = context.new_page()
        page.goto(base)
        page.wait_for_load_state("networkidle")
        dm = page.locator("section:visible button").filter(has=page.get_by_text("Agora", exact=True))
        pw.expect(dm.get_by_text("2", exact=True)).to_be_visible()
        chats = page.get_by_role("navigation").get_by_role("button", name="聊天", exact=False)
        pw.expect(chats.get_by_text("3", exact=True)).to_be_visible()  # Includes the seeded lobby message.

        # Deliver the stream snapshot after a newer WebSocket message has already rendered.
        snapshots = []

        def delay_snapshot(route):
            snapshots.append((route, route.fetch()))

        page.route("**" + stream + "?*", delay_snapshot)
        dm.click()
        pw.expect(page.locator("main:visible").get_by_text("待阅消息", exact=True)).to_be_visible()
        assert len(snapshots) == 1
        message = "打开私聊期间收到的新消息"
        data = {"channel_slug": "dm-master", "topic_id": primary, "content": message}
        assert context.request.post(base + "/api/agent/post", headers=bearer(paths, "master"), data=data).ok
        bubble = page.locator("main:visible").get_by_text(message, exact=True)
        pw.expect(bubble).to_be_visible()
        route, snapshot = snapshots.pop()
        with page.expect_response(lambda res: res.url == route.request.url):
            route.fulfill(response=snapshot)
        page.wait_for_load_state("networkidle")
        pw.expect(bubble).to_be_visible()
        page.locator("main:visible header button").first.click()
        pw.expect(dm.get_by_text("2", exact=True)).to_have_count(0)
        pw.expect(chats.get_by_text("1", exact=True)).to_be_visible()
        counts = {c["id"]: c["unread_count"] for c in context.request.get(base + "/api/channels").json()}
        assert counts[channel["id"]] == 0

        topics_tab = page.get_by_role("navigation").get_by_role("button", name="话题", exact=False)
        pw.expect(topics_tab.get_by_text("2", exact=True)).to_be_visible()
        topics_tab.click()
        page.get_by_role("button", name="待验收的话题", exact=False).click()
        pw.expect(page.locator("main:visible").get_by_text("交付结果", exact=True)).to_be_visible()
        page.locator("main:visible header button").first.click()
        pw.expect(topics_tab.get_by_text("1", exact=True)).to_be_visible()
        topics = context.request.get(base + f"/api/channels/{forum_id}/topics").json()
        assert {t["title"]: t["unread_count"] for t in topics} == {"待验收的话题": 0, "相邻话题": 1}


@pytest.mark.parametrize("reopen", [False, True], ids=["left-topic", "reopened-topic"])
def test_read_and_list_requests_coalesce_without_losing_new_messages(paths, reopen):
    db = Database(paths[0])
    db.initialize()
    db.set_setting("global_paused", "true")
    with db.connect(write=True) as conn:
        channel = conn.execute("SELECT id FROM channels WHERE slug='aidnd-product'").fetchone()["id"]
        topic = insert_topic(conn, channel, "验收请求合并", "system", "system")
        insert_message(conn, topic, "agent", "master", "Agora", "#6366f1", "首条消息")
    read = f"/api/topics/{topic}/read"
    topics_path = f"/api/channels/{channel}/topics"
    with mobile_workspace() as (pw, context, base):
        page = context.new_page()
        requests = Counter()
        page.on("request", lambda req: requests.update([(req.method, urlsplit(req.url).path)]))
        page.goto(base)
        page.wait_for_load_state("networkidle")
        assert requests["GET", "/api/channels"] == 1

        page.get_by_role("navigation").get_by_role("button", name="话题").click()
        entry = page.get_by_role("button", name="验收请求合并", exact=False)
        pw.expect(entry).to_be_visible()
        held = []

        def hold_first_read(route):
            if held:
                route.continue_()
            else:
                held.append((route, route.fetch()))

        page.route("**" + read + "?*", hold_first_read)
        entry.click()
        pw.expect(page.locator("main:visible").get_by_text("首条消息", exact=True)).to_be_visible()
        page.locator("main:visible header button").first.click()
        entry.click()
        for i in range(5):
            response = context.request.post(base + "/api/agent/post", headers=bearer(paths, "master"), data={
                "channel_slug": "aidnd-product", "topic_id": topic, "content": f"追加入库 {i}",
            })
            assert response.ok
        pw.expect(page.locator("main:visible").get_by_text("追加入库 4", exact=True)).to_be_visible()
        assert requests["POST", read] == 1  # The first HTTP response is still withheld.

        page.locator("main:visible header button").first.click()
        assert context.request.post(base + "/api/agent/post", headers=bearer(paths, "master"), data={
            "channel_slug": "aidnd-product", "topic_id": topic, "content": "离开后到达",
        }).ok
        if reopen:
            pw.expect(entry.get_by_text("离开后到达", exact=True)).to_be_visible()
            entry.click()
            pw.expect(page.locator("main:visible").get_by_text("离开后到达", exact=True)).to_be_visible()
        route, response = held[0]
        with page.expect_response(lambda res: urlsplit(res.url).path == read):
            route.fulfill(response=response)
        # Only reopening the pane acknowledges the sixth message.
        expected_unread = 0 if reopen else 1
        wait_for(lambda: context.request.get(base + topics_path).json()[0]["unread_count"] == expected_unread)
        page.wait_for_load_state("networkidle")
        assert requests["POST", read] == 2
        assert requests["GET", topics_path] <= 3
        assert requests["GET", "/api/channels"] <= 3


def test_cross_device_reads_coalesce_list_refreshes_and_keep_last_change(paths):
    db = Database(paths[0])
    db.initialize()
    with db.connect(write=True) as conn:
        channel = conn.execute("SELECT id FROM channels WHERE slug='aidnd-product'").fetchone()["id"]
        topics = [insert_topic(conn, channel, f"跨端 {i}", "system", "system") for i in range(6)]
        for topic_id in topics:
            insert_message(conn, topic_id, "agent", "master", "Agora", "#6366f1", "待读")

    paths_to_refresh = ["/api/channels", f"/api/channels/{channel}/topics"]
    with mobile_workspace() as (pw, context, base):
        page = context.new_page()
        page.goto(base)
        tab = page.get_by_role("navigation").get_by_role("button", name="话题")
        tab.click()
        pw.expect(page.get_by_role("button", name="未读 (6)", exact=True)).to_be_visible()
        page.wait_for_load_state("networkidle")
        held = {}
        counts = Counter()

        def delay_first(route):
            path = urlsplit(route.request.url).path
            counts[path] += 1
            if counts[path] == 1:
                held[path] = (route, route.fetch())
            else:
                route.continue_()

        for path in paths_to_refresh:
            page.route(base + path, delay_first)
        with page.expect_request(base + paths_to_refresh[0]), page.expect_request(base + paths_to_refresh[1]):
            assert context.request.post(base + f"/api/topics/{topics[0]}/read").ok
        for topic_id in topics[1:]:
            assert context.request.post(base + f"/api/topics/{topic_id}/read").ok

        for path in paths_to_refresh:
            assert counts[path] == 1
            route, snapshot = held[path]
            route.fulfill(response=snapshot)
        pw.expect(page.get_by_role("button", name="未读 (0)", exact=True)).to_be_visible()
        pw.expect(tab).to_have_text("话题")
        assert counts == Counter({path: 2 for path in paths_to_refresh})


def test_muted_peer_badges_and_stable_divider_across_layouts(paths):
    db = Database(paths[0])
    db.initialize()
    db.set_setting("global_paused", "true")
    with db.connect(write=True) as conn:
        conn.execute("INSERT INTO topic_reads SELECT id, last_activity_at FROM topics")
        quiet = conn.execute("SELECT id FROM channels WHERE kind = 'quiet_sync'").fetchone()[0]
        sync = insert_topic(conn, quiet, "静音同步", "agent", "gpt")
        insert_message(conn, sync, "agent", "gpt", "GPT", "#6366f1", "同步记录")
        peer = conn.execute("SELECT * FROM channels WHERE kind = 'agent_dm'").fetchone()
        topic, _ = ensure_stream_topic(conn, peer)
        insert_message(conn, topic, "agent", "gemini", "Gemini", "#6366f1", "上次已读", now=10)
        delayed = insert_message(conn, topic, "agent", "gpt", "GPT", "#6366f1", "延迟完成的首条未读", now=12)
        conn.execute("UPDATE messages SET completed_at = 21 WHERE id = ?", (delayed,))
        conn.execute("INSERT INTO topic_reads VALUES (?, 20)", (topic,))
        insert_message(conn, topic, "agent", "gemini", "Gemini", "#6366f1", "第二条未读", now=22)

    with mobile_workspace() as (pw, context, base):
        page = context.new_page()
        page.goto(base)
        page.wait_for_load_state("networkidle")
        nav = page.get_by_role("navigation")
        hint = "免打扰未读（不计入总提醒）"
        mobile = page.get_by_role("region", name="聊天列表").get_by_title(hint)
        aside = page.get_by_role("complementary")
        desktop = aside.get_by_title(hint).filter(has_text="2")
        for width in (320, 680, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            badge = desktop if width == 1280 else mobile
            pw.expect(badge).to_have_text("2")
            pw.expect(badge).to_be_visible()
            color = badge.evaluate("el => getComputedStyle(el).backgroundColor")
            if width == 1280:
                sync_badge = aside.get_by_title(hint).filter(has_text="1")
                assert color == sync_badge.evaluate("el => getComputedStyle(el).backgroundColor")
            else:
                pw.expect(nav.get_by_role("button", name="聊天")).to_have_text("聊天")
                pw.expect(nav.get_by_role("button", name="话题")).to_have_text("话题")
            assert "bg-slate-" in badge.get_attribute("class")

        # Folding preserves the active lobby pane. Navigate back to the roster.
        page.set_viewport_size({"width": 390, "height": 844})
        page.get_by_role("button", name="返回列表").click()
        read = base + f"/api/channels/{peer['id']}/read"
        with page.expect_response(read):
            mobile.click()
        main = page.get_by_role("main")
        line = main.get_by_role("separator", name="上次读到这里")
        pw.expect(line).to_have_count(1)
        assert db.one("SELECT last_read_at FROM topic_reads WHERE topic_id = ?", (topic,))[0] > 22
        assert context.request.post(base + "/api/agent/dm", headers=bearer(paths, "gpt"),
                                    data={"to": "gemini", "content": "旁观时到达"}).ok
        pw.expect(main.get_by_text("旁观时到达", exact=True)).to_be_visible()
        wait_for(lambda: context.request.get(base + f"/api/channels/{peer['id']}/topics").json()[0]["unread_count"] == 0)
        for width in (320, 680, 1280, 390):
            page.set_viewport_size({"width": width, "height": 844})
            pw.expect(line).to_be_in_viewport(ratio=1)
            assert line.evaluate("""el => el.scrollWidth <= el.clientWidth &&
                el.previousElementSibling.textContent.includes('上次已读') &&
                el.nextElementSibling.textContent.includes('延迟完成的首条未读')""")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        main.get_by_role("button", name="返回列表").click()
        pw.expect(mobile).to_have_count(0)
        with page.expect_response(f"**/api/channels/{peer['id']}/stream?*"):
            page.get_by_role("region", name="聊天列表").get_by_text("实时旁观", exact=False).click()
        pw.expect(main.get_by_text("旁观时到达", exact=True)).to_be_visible()
        pw.expect(line).to_have_count(0)


def test_topic_divider_waits_for_history_and_resets_on_navigation(paths):
    db = Database(paths[0])
    db.initialize()
    with db.connect(write=True) as conn:
        forum = conn.execute("SELECT id FROM channels WHERE slug='aidnd-product'").fetchone()[0]
        prior = insert_topic(conn, forum, "长楼记录", "system", "system")
        insert_message(conn, prior, "agent", "gpt", "GPT", "#6366f1", "先前记录", now=1)
        conn.execute("INSERT INTO topic_reads VALUES (?, 1)", (prior,))
        for i in range(31):
            insert_message(conn, prior, "system", "system", "Agora", "#6366f1", f"新记录 {i}", now=i + 2)
        fresh = insert_topic(conn, forum, "从未打开", "system", "system")
        for i in range(2):
            insert_message(conn, fresh, "agent", "gpt", "GPT", "#6366f1", f"首次阅读 {i}")
    with mobile_workspace() as (pw, context, base):
        page = context.new_page()
        page.goto(base)
        page.get_by_role("navigation").get_by_role("button", name="话题").click()
        main = page.get_by_role("main")
        line = main.get_by_role("separator", name="上次读到这里")
        back = main.get_by_role("button", name="返回列表")
        entry = page.get_by_role("button", name="长楼记录")
        with page.expect_response(f"**/api/topics/{prior}/read?*"):
            entry.click()
        pw.expect(line).to_have_count(0)
        main.get_by_role("button", name="上滑或点击加载更早消息").click()
        pw.expect(line).to_have_count(1)
        assert line.evaluate("""el => el.previousElementSibling.textContent.includes('先前记录') &&
            el.nextElementSibling.textContent.includes('新记录 0')""")
        back.click()
        page.get_by_role("button", name="从未打开").click()
        pw.expect(main.get_by_text("首次阅读 1", exact=True)).to_be_visible()
        pw.expect(line).to_have_count(0)
        back.click()
        with page.expect_response(f"**/api/topics/{prior}?*"):
            entry.click()
        pw.expect(main.get_by_text("新记录 30", exact=True)).to_be_visible()
        pw.expect(line).to_have_count(0)
