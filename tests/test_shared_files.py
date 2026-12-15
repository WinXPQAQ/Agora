from io import BytesIO
from urllib.parse import quote

from PIL import Image

from backend.shared_files import MAX_TEXT_BYTES
from .test_api import bearer, boss, client, paths


def _shared_root(paths):
    root = paths[0].parent / "shared"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _png_bytes(width=64, height=48, color="#4f46e5"):
    buf = BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def test_shared_files_requires_authenticated_user(client, paths):
    root = _shared_root(paths)
    target = root / "projects" / "AIDND" / "notes.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# Hello", encoding="utf-8")

    assert client.get("/api/shared-files/projects/AIDND/notes.md").status_code == 401
    assert client.get("/api/shared-files/projects/AIDND/notes.md?raw=1").status_code == 401
    assert client.get("/api/shared-files/projects/AIDND/notes.md", headers=bearer(paths, "gpt")).status_code == 401


def test_shared_files_reads_markdown_text_image_binary_and_raw(boss, paths):
    root = _shared_root(paths)
    project_dir = root / "projects" / "AIDND"
    project_dir.mkdir(parents=True, exist_ok=True)

    md_file = project_dir / "验证报告.md"
    md_text = "# 验证与复现\n\n一切正常。\n"
    md_file.write_text(md_text, encoding="utf-8")

    png_file = project_dir / "screen.png"
    png_data = _png_bytes()
    png_file.write_bytes(png_data)

    py_file = project_dir / "large.py"
    large_text = "x" * (MAX_TEXT_BYTES + 2048)
    py_file.write_text(large_text, encoding="utf-8")

    bin_file = project_dir / "archive.bin"
    bin_data = b"\x00\x01\x02\x03binary"
    bin_file.write_bytes(bin_data)

    # Markdown with Chinese filename
    md_res = boss.get(f"/api/shared-files/{quote('projects/AIDND/验证报告.md', safe='/')}")
    assert md_res.status_code == 200, md_res.text
    md_json = md_res.json()
    assert md_json["kind"] == "markdown"
    assert md_json["name"] == "验证报告.md"
    assert md_json["rel_path"] == "projects/AIDND/验证报告.md"
    assert md_json["content"] == md_text
    assert md_json["truncated"] is False
    assert md_json["size"] == len(md_text.encode("utf-8"))
    raw_md = boss.get(md_json["raw_url"])
    assert raw_md.status_code == 200
    assert raw_md.content == md_text.encode("utf-8")
    assert raw_md.headers["x-content-type-options"] == "nosniff"

    # PNG image metadata + raw stream
    img_res = boss.get("/api/shared-files/projects/AIDND/screen.png")
    assert img_res.status_code == 200
    img_json = img_res.json()
    assert img_json == {
        "kind": "image",
        "name": "screen.png",
        "rel_path": "projects/AIDND/screen.png",
        "size": len(png_data),
        "mime": "image/png",
        "raw_url": "/api/shared-files/projects/AIDND/screen.png?raw=1",
    }
    raw_img = boss.get(img_json["raw_url"])
    assert raw_img.status_code == 200
    assert raw_img.content == png_data
    assert raw_img.headers["content-type"] == "image/png"
    assert "inline" in raw_img.headers["content-disposition"]
    assert "sandbox" in raw_img.headers["content-security-policy"]

    # Explicit download=1 forces attachment disposition
    dl_img = boss.get(img_json["raw_url"] + "&download=1")
    assert dl_img.status_code == 200
    assert "attachment" in dl_img.headers["content-disposition"]

    # Truncated >512KB text file
    py_res = boss.get("/api/shared-files/projects/AIDND/large.py")
    assert py_res.status_code == 200
    py_json = py_res.json()
    assert py_json["kind"] == "text"
    assert py_json["truncated"] is True
    assert len(py_json["content"]) == MAX_TEXT_BYTES
    assert py_json["size"] == len(large_text)

    # Binary fallback
    bin_res = boss.get("/api/shared-files/projects/AIDND/archive.bin")
    assert bin_res.status_code == 200
    bin_json = bin_res.json()
    assert bin_json["kind"] == "binary"
    assert bin_json["name"] == "archive.bin"
    assert bin_json["size"] == len(bin_data)
    raw_bin = boss.get(bin_json["raw_url"])
    assert raw_bin.status_code == 200
    assert raw_bin.content == bin_data
    assert "attachment" in raw_bin.headers["content-disposition"]


def test_shared_files_blocks_traversal_symlinks_directories_tools_and_secrets(boss, paths):
    root = _shared_root(paths)
    outside = paths[0].parent / "outside-secret.txt"
    outside.write_text("TOP SECRET", encoding="utf-8")

    (root / "projects").mkdir(parents=True, exist_ok=True)
    (root / "tools").mkdir(parents=True, exist_ok=True)
    (root / "tools" / "hq-cli").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    (root / "projects" / ".env").write_text("API_KEY=123", encoding="utf-8")
    (root / "projects" / ".env.local").write_text("API_KEY=456", encoding="utf-8")
    (root / "projects" / "agent.token").write_text("tok", encoding="utf-8")
    (root / "projects" / "server.key").write_text("key", encoding="utf-8")
    (root / "projects" / "cert.pem").write_text("pem", encoding="utf-8")

    escape_link = root / "projects" / "escape.txt"
    escape_link.symlink_to(outside)
    tools_link = root / "projects" / "sneaky-tool.txt"
    tools_link.symlink_to(root / "tools" / "hq-cli")
    secret_link = root / "projects" / "sneaky-env.txt"
    secret_link.symlink_to(root / "projects" / ".env")

    # Path traversal
    assert boss.get("/api/shared-files/%2e%2e/outside-secret.txt").status_code == 403
    assert boss.get("/api/shared-files/projects/%2e%2e/%2e%2e/outside-secret.txt").status_code == 403
    assert boss.get("/api/shared-files/projects/..%2f..%2foutside-secret.txt").status_code == 403

    # Escaping & sneaky symlinks
    assert boss.get("/api/shared-files/projects/escape.txt").status_code == 403
    assert boss.get("/api/shared-files/projects/escape.txt?raw=1").status_code == 403
    assert boss.get("/api/shared-files/projects/sneaky-tool.txt").status_code == 403
    assert boss.get("/api/shared-files/projects/sneaky-env.txt").status_code == 403

    # Directory listing denied
    assert boss.get("/api/shared-files/projects").status_code == 403
    assert boss.get("/api/shared-files/projects/").status_code == 403

    # Forbidden tools/ and sensitive credential files
    for forbidden in (
        "tools/hq-cli",
        "projects/.env",
        "projects/.env.local",
        "projects/agent.token",
        "projects/server.key",
        "projects/cert.pem",
    ):
        assert boss.get(f"/api/shared-files/{forbidden}").status_code == 403, forbidden
        assert boss.get(f"/api/shared-files/{forbidden}?raw=1").status_code == 403, forbidden

    # Missing file returns 404
    assert boss.get("/api/shared-files/projects/does-not-exist.md").status_code == 404
