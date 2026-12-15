"""Master edits versioned project memory from the existing employee notebook."""

from backend.db import Database, insert_message, insert_topic
from .browser_support import mobile_workspace
from .test_api import paths


def test_master_publishes_once_for_the_project_on_desktop(paths):
    with mobile_workspace() as (pw, context, base):
        page = context.new_page()
        page.set_viewport_size({"width": 1280, "height": 800})
        page.add_init_script("""{
            const ready = new Promise(resolve => window.releaseChannels = resolve)
            const fetch = window.fetch.bind(window)
            window.fetch = async (...args) => {
                const response = await fetch(...args)
                if (new URL(response.url).pathname === '/api/channels') await ready
                return response
            }
        }""")
        page.goto(base)
        page.get_by_role("button", name="专家与运维台").click()
        modal = page.get_by_role("dialog")

        def open_memory(name):
            card = page.get_by_role("group", name=name, exact=True)
            card.get_by_role("button", name="记忆", exact=True).click()
            pw.expect(modal.get_by_role("button", name="项目 · Agora")).to_have_attribute("aria-pressed", "true")

        open_memory("Agora")
        pw.expect(modal.get_by_text("尚未发布")).to_be_visible()
        modal.get_by_role("button", name="编辑", exact=True).click()
        modal.get_by_role("textbox").fill("# 项目目标\n交付可追溯的决策记录")
        # A late first channel list must not replace the editor with the default chat.
        page.evaluate("releaseChannels()")
        pw.expect(page.locator("aside:visible").get_by_role("button", name="公司大厅")).to_be_visible()
        pw.expect(modal.get_by_role("textbox")).to_have_value("# 项目目标\n交付可追溯的决策记录")
        modal.get_by_role("button", name="发布总纲").click()
        pw.expect(modal.get_by_text("版本 1", exact=True)).to_be_visible()
        modal.get_by_role("button", name="关闭记忆笔记本").click()
        open_memory("GPT_Agora")
        pw.expect(modal.get_by_role("heading", name="项目目标")).to_be_visible()
        pw.expect(modal.get_by_text("交付可追溯的决策记录")).to_be_visible()


def test_project_memory_budget_conflict_and_drafts_on_mobile(paths):
    db = Database(paths[0])
    db.initialize()
    with db.connect(write=True) as conn:
        conn.execute("INSERT INTO project_members(project_key, agent_id) VALUES ('AIDND', 'master')")
        forum = conn.execute("SELECT id FROM channels WHERE slug='aidnd-product'").fetchone()["id"]
        topic = insert_topic(conn, forum, "接口确认", "system", "system")
        for i in range(117):
            insert_message(conn, topic, "agent", "master", "Agora", "#6366f1", f"提议 {i}")

    with mobile_workspace() as (pw, context, base):
        page = context.new_page()
        page.set_viewport_size({"width": 320, "height": 700})
        endpoint = base + "/api/projects/Agora/memory"
        assert context.request.put(endpoint, data={"content": "# 第一版", "base_revision": 0}).ok
        assert context.request.put(base + "/api/projects/AIDND/memory",
                                   data={"content": "# 另一项目", "base_revision": 0}).ok
        assert context.request.put(base + "/api/agents/master/memory/SOUL.md", data={"content": "个人角色"}).ok
        page.goto(base)
        pw.expect(page.get_by_role("button", name="公司大厅").first).to_be_visible()
        page.get_by_role("navigation").get_by_role("button", name="运维").click()
        card = page.get_by_role("group", name="Agora", exact=True)
        card.get_by_role("button", name="记忆", exact=True).click()
        modal = page.get_by_role("dialog", name="Agora 的记忆")

        def button(name):
            return modal.get_by_role("button", name=name, exact=True)

        pw.expect(modal.get_by_role("heading", name="第一版")).to_be_visible()
        button("编辑").click()
        draft = modal.get_by_role("textbox")
        publish_button = button("发布总纲")
        draft.fill("   ")
        pw.expect(publish_button).to_be_disabled()
        draft.fill("🚀" * 6000)
        pw.expect(modal.get_by_text("已超过建议的 4000 字", exact=False)).to_be_visible()
        pw.expect(publish_button).to_be_enabled()
        draft.fill("🚀" * 6001)
        pw.expect(modal.get_by_text("再精简 1 字", exact=False)).to_be_visible()
        pw.expect(publish_button).to_be_disabled()
        button("项目 · AIDND").click()
        pw.expect(modal.get_by_role("heading", name="另一项目")).to_be_visible()
        modal.get_by_text("有 1 个长话题待沉淀").click()
        pw.expect(modal.get_by_text(f"#{topic} 接口确认 · 117 条消息")).to_be_visible()
        button("灵魂与角色 (SOUL)").click()
        pw.expect(modal.get_by_text("个人角色")).to_be_visible()
        button("项目 · Agora").click()
        button("编辑").click()
        pw.expect(draft).to_have_value("🚀" * 6001)
        draft.fill("我的草稿")
        assert context.request.put(endpoint, data={"content": "指挥官刚提交的内容", "base_revision": 1}).ok
        export = paths[0].parent / "memory" / "_projects" / "Agora" / "PROJECT_MEMORY.md"
        assert export.read_text() == "指挥官刚提交的内容"
        with page.expect_response(endpoint) as conflict:
            publish_button.click()
        assert conflict.value.status == 409
        button("读取最新版本").click()
        pw.expect(modal.get_by_text("指挥官刚提交的内容")).to_be_visible()
        pw.expect(draft).to_have_value("我的草稿")
        pw.expect(publish_button).to_be_disabled()
        assert modal.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        button("已核对，保留草稿继续编辑").click()
        pw.expect(draft).to_have_value("我的草稿")
        draft.fill("合并后的总纲")
        # Block projection into the isolated shared tree. SQLite publication must survive.
        export.rename(export.with_suffix(".bak"))
        export.mkdir()
        publish_button.click()
        pw.expect(modal.get_by_text("版本 3 已发布，共享文件导出失败。")).to_be_visible()
        assert context.request.get(endpoint).json()["content"] == "合并后的总纲"
