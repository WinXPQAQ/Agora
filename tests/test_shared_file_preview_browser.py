from io import BytesIO

from PIL import Image

from .browser_support import mobile_workspace
from .test_api import paths


def test_shared_file_preview_markdown_image_and_code(paths):
    shared_root = paths[0].parent / "shared"
    project_dir = shared_root / "projects" / "AIDND"
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "验证与复现.md").write_text("# 验收结论\n\n所有回归测试均已通过。\n", encoding="utf-8")
    (project_dir / "config.json").write_text('{"mode": "live", "ok": true}\n', encoding="utf-8")

    shot = BytesIO()
    Image.new("RGB", (640, 400), "#312e81").save(shot, format="PNG")
    (project_dir / "screen.png").write_bytes(shot.getvalue())

    with mobile_workspace() as (pw, context, base):
        channels = {ch["slug"]: ch for ch in context.request.get(base + "/api/channels").json()}
        channel_id = channels["hq-general"]["id"]
        stream = context.request.get(base + f"/api/channels/{channel_id}/stream").json()
        topic_id = stream["topic"]["id"]

        content = (
            "请查收共享文件：\n\n"
            "- [验证与复现](/company/shared/projects/AIDND/验证与复现.md)\n"
            "- [高清截图](file:///company/shared/projects/AIDND/screen.png)\n"
            "- [配置代码](file:///home/xp/ai-corp/company/shared/projects/AIDND/config.json)\n"
        )
        posted = context.request.post(base + f"/api/topics/{topic_id}/messages", data={"content": content})
        assert posted.ok

        page = context.new_page()
        page.set_viewport_size({"width": 1280, "height": 800})
        page.goto(base)

        md_link = page.get_by_role("link", name="验证与复现").first
        img_link = page.get_by_role("link", name="高清截图").first
        json_link = page.get_by_role("link", name="配置代码").first
        pw.expect(md_link).to_be_visible()
        pw.expect(img_link).to_be_visible()
        pw.expect(json_link).to_be_visible()

        # 1. Markdown preview + Esc close
        md_link.click()
        md_dialog = page.get_by_role("dialog", name="验证与复现.md 文件预览")
        pw.expect(md_dialog).to_be_visible()
        pw.expect(md_dialog.get_by_role("heading", name="验收结论")).to_be_visible()
        pw.expect(md_dialog.get_by_text("所有回归测试均已通过。", exact=True)).to_be_visible()
        pw.expect(md_dialog.get_by_role("link", name="下载原文件")).to_be_visible()
        page.keyboard.press("Escape")
        pw.expect(md_dialog).to_have_count(0)

        # 2. Image preview (file:// rewritten) + Android back close
        img_link.click()
        img_dialog = page.get_by_role("dialog", name="screen.png 文件预览")
        pw.expect(img_dialog).to_be_visible()
        img = img_dialog.get_by_role("img", name="screen.png")
        pw.expect(img).to_have_js_property("naturalWidth", 640)
        pw.expect(img).to_have_js_property("naturalHeight", 400)
        pw.expect(img).to_have_css("object-fit", "contain")
        img.click()
        pw.expect(img_dialog).to_be_visible()
        assert page.evaluate("window.__agoraHandleBack()") is True
        pw.expect(img_dialog).to_have_count(0)

        # 3. Code/JSON preview + close button
        json_link.click()
        json_dialog = page.get_by_role("dialog", name="config.json 文件预览")
        pw.expect(json_dialog).to_be_visible()
        pw.expect(json_dialog.get_by_text('"mode": "live"', exact=False)).to_be_visible()
        pw.expect(json_dialog.get_by_role("button", name="复制")).to_be_visible()
        json_dialog.get_by_role("button", name="关闭文件预览").click()
        pw.expect(json_dialog).to_have_count(0)
