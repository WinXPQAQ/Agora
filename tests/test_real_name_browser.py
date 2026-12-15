from backend.db import Database, insert_message
from .browser_support import mobile_workspace
from .test_agent_roster_browser import sidebar_row
from .test_api import paths


def test_real_name_display_and_mentions_in_browser(paths):
    with mobile_workspace() as (pw, context, base):
        db = Database(paths[0])
        with db.connect(write=True) as conn:
            conn.execute("UPDATE agents SET name = 'neon_AIDND_Vesper', role_title = 'QA' WHERE id = 'gemini'")
        assert context.request.post(base + "/api/agents", data={
            "id": "seraphine", "name": "opus_AIDND_Seraphine", "role_title": "Reviewer",
            "persona": "Review", "provider": "local", "model": "claude-opus-5-5",
        }).ok

        channels = {ch["slug"]: ch for ch in context.request.get(base + "/api/channels").json()}
        general_id = channels["hq-general"]["id"]
        stream = context.request.get(base + f"/api/channels/{general_id}/stream").json()
        topic_id = stream["topic"]["id"]

        # Seed a legacy message whose stored sender_name is still the 3-segment raw name
        with db.connect(write=True) as conn:
            insert_message(conn, topic_id, "agent", "gemini", "neon_AIDND_Vesper", "#a855f7", "历史消息实名展示验证")

        page = context.new_page()
        page.set_viewport_size({"width": 1280, "height": 840})
        page.goto(base)

        # Message bubble renders real name "Vesper" with full name on hover tooltip
        sender = page.locator("main:visible").get_by_title("neon_AIDND_Vesper", exact=True).filter(has_text="Vesper").first
        pw.expect(sender).to_be_visible()
        pw.expect(sender).to_have_text("Vesper")

        # Quick-@ button inserts "@Vesper "
        page.locator("main:visible header").get_by_title("点击 @Vesper · neon_AIDND_Vesper (QA)").click()
        composer = page.locator("main:visible textarea")
        pw.expect(composer).to_have_value("@Vesper ")

        # Typing "@" opens mention popup with subtitle "AIDND · neon" and inserts "@Vesper "
        composer.fill("@")
        popup_btn = page.locator("main:visible").get_by_role("option", name="Vesper AIDND · neon")
        pw.expect(popup_btn).to_be_visible()
        popup_btn.click()
        pw.expect(composer).to_have_value("@Vesper ")

        # Seraphine DM composer shows "给 Seraphine 发私聊…"
        sidebar_row(page, "opus_AIDND_Seraphine").click()
        pw.expect(page.locator("main:visible textarea")).to_have_attribute("placeholder", "给 Seraphine 发私聊… 回车换行")
