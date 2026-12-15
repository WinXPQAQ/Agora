from io import BytesIO

from PIL import Image

from .browser_support import mobile_workspace
from .test_agent_roster_browser import mobile_row, sidebar_row
from .test_api import paths, wait_for


def test_avatar_preview_from_chat_and_operations(paths):
    full_name = "neon_AIDND_Vesper"
    description = "白色外套，紫色眼睛。"
    portrait = BytesIO()
    Image.new("RGB", (960, 1440), "#ede9fe").save(portrait, format="PNG")
    with mobile_workspace() as (pw, context, base):
        upload = context.request.post(base + "/api/avatars", multipart={
            "file": {"name": "portrait.png", "mimeType": "image/png", "buffer": portrait.getvalue()},
        })
        assert upload.ok
        url = upload.json()["avatar_url"]
        hired = context.request.post(base + "/api/agents", data={
            "id": "vesper", "name": full_name, "role_title": "QA", "persona": "Review",
            "provider": "agy", "model": "gemini-4-neon", "avatar_url": url,
            "avatar_description": description,
        })
        assert hired.ok
        content = "请核对我的头像。"
        auth = {"Authorization": "Bearer " + hired.json()["api_token"]}
        first = context.request.post(base + "/api/agent/dm", data={"content": content}, headers=auth)
        assert first.ok
        channel_id = first.json()["topic"]["channel_id"]

        def unread():
            channels = context.request.get(base + "/api/channels").json()
            return next(ch["unread_count"] for ch in channels if ch["id"] == channel_id)

        page = context.new_page()
        page.goto(base)
        # Clicking the same image in the navigation row opens the conversation.
        mobile_row(page, full_name).locator("img").click()
        header = page.locator("main:visible header")
        button_name = f"预览 {full_name} 的头像"
        trigger = header.get_by_role("button", name=button_name)
        dialog = page.get_by_role("dialog", name=f"{full_name} 的头像预览")
        pw.expect(trigger).to_be_visible()
        pw.expect(dialog).to_have_count(0)
        wait_for(lambda: unread() == 0)
        trigger.press("Enter")
        pw.expect(dialog).to_be_visible()
        image = dialog.get_by_role("img")
        pw.expect(image).to_have_attribute("src", url)
        pw.expect(image).to_have_js_property("naturalWidth", 960)
        pw.expect(image).to_have_js_property("naturalHeight", 1440)
        pw.expect(image).to_have_css("object-fit", "contain")
        for text in ("Vesper", "AIDND · neon", full_name, description):
            pw.expect(dialog.get_by_text(text, exact=True)).to_be_visible()
        for width, height in ((390, 844), (680, 820)):
            page.set_viewport_size({"width": width, "height": height})
            box = image.bounding_box()
            assert 200 < box["width"] <= width * 0.85 + 1
            assert box["height"] <= height * 0.72 + 1
            assert abs(box["width"] * 1.5 - box["height"]) < 1
        page.set_viewport_size({"width": 390, "height": 844})
        image.click()
        pw.expect(dialog).to_be_visible()
        followup = "预览期间收到的第二条消息"
        assert context.request.post(base + "/api/agent/dm", data={"content": followup}, headers=auth).ok
        pw.expect(page.locator("main").get_by_text(followup, exact=True)).to_be_attached()
        assert unread() == 1
        page.keyboard.press("Escape")
        pw.expect(dialog).to_have_count(0)
        pw.expect(trigger).to_be_focused()
        wait_for(lambda: unread() == 0)

        # A message avatar opens the same profile and Android back consumes only the overlay.
        message = page.locator("main:visible .group").filter(has=page.get_by_text(content, exact=True))
        message.get_by_role("button", name=button_name).click()
        pw.expect(dialog).to_be_visible()
        assert page.evaluate("window.__agoraHandleBack()") is True
        pw.expect(dialog).to_have_count(0)
        pw.expect(trigger).to_be_visible()
        pw.expect(message.get_by_role("button", name=button_name)).to_be_focused()

        page.set_viewport_size({"width": 1280, "height": 800})
        sidebar_row(page, full_name).locator("img").click()
        pw.expect(dialog).to_have_count(0)
        page.locator("aside:visible").get_by_role("button", name="公司大厅", exact=False).click()
        header.get_by_role("button", name=button_name).click()
        pw.expect(dialog).to_be_visible()
        page.keyboard.press("Escape")
        header.get_by_title(f"点击 @Vesper · {full_name} (QA)").click()
        pw.expect(page.locator("main:visible textarea")).to_have_value("@Vesper ")
        page.get_by_role("button", name="专家与运维台").click()
        card_avatar = page.get_by_role("group", name=full_name).get_by_role("button", name=button_name)
        card_avatar.click()
        pw.expect(dialog).to_be_visible()
        page.mouse.click(6, 6)
        pw.expect(dialog).to_have_count(0)
        pw.expect(card_avatar).to_be_focused()
        card_avatar.click()
        dialog.get_by_role("button", name="关闭头像预览").click()
        pw.expect(dialog).to_have_count(0)

        # Clearing the binding removes the preview action, leaving the initials fallback.
        assert context.request.patch(base + "/api/agents/vesper", data={"avatar_url": ""}).ok
        pw.expect(card_avatar).to_have_count(0)
