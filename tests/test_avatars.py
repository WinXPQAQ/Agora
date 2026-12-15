import io
import sqlite3
from contextlib import closing
from hashlib import sha256

from PIL import Image

from backend.avatars import CORE_PORTRAITS, MAX_AVATAR_SIZE, bind_core_portraits
from backend.db import Database, migrate_agent_avatars
from .test_api import agents, boss, client, hire, paths, receive_until


def image_bytes(format, color="red"):
    buffer = io.BytesIO()
    Image.new("RGB", (3, 4), color).save(buffer, format=format)
    return buffer.getvalue()


def test_authenticated_avatar_upload_bind_clear_and_read(boss, paths):
    for format, ext, mime in [("PNG", "png", "image/png"), ("JPEG", "jpg", "image/jpeg"), ("WEBP", "webp", "image/webp")]:
        data = image_bytes(format)
        reply = boss.post("/api/avatars", files={"file": ("portrait.txt", data, "text/plain")})
        assert reply.status_code == 201, reply.text
        url = reply.json()["avatar_url"]
        assert url == f"/api/avatars/{sha256(data).hexdigest()}.{ext}"
        media = boss.get(url)
        assert media.content == data and media.headers["content-type"] == mime
        assert media.headers["x-content-type-options"] == "nosniff"
    created = hire(boss, avatar_url=url, avatar_description="绿眸、银发").json()
    assert created["avatar_url"] == url and created["avatar_description"] == "绿眸、银发"
    assert boss.patch("/api/agents/gemini", json={"name": "Gemini_AIDND", "avatar_url": url}).json()["avatar_url"] == url
    changed = boss.patch("/api/agents/reviewer", json={"avatar_url": "", "avatar_description": "蓝发"})
    assert changed.json()["avatar_url"] == "" and changed.json()["avatar_description"] == "蓝发"
    assert boss.get(url, headers={"cookie": ""}).status_code == 401
    assert boss.post("/api/avatars", headers={"cookie": ""}, files={"file": ("x.png", data)}).status_code == 401


def test_avatar_preview_loads_original_over_an_authenticated_mobile_link(boss):
    original = image_bytes("WEBP")
    upload = boss.post("/api/avatars", files={"file": ("portrait.webp", original)})
    assert upload.status_code == 201
    profile = hire(boss, avatar_url=upload.json()["avatar_url"], avatar_description="银发").json()
    token = boss.get("/api/auth/transport-token").json()["session_token"]
    # Android can load media from its alternate origin, where the UI's cookie is absent.
    photo = boss.get(profile["avatar_url"], params={"session_token": token}, headers={"cookie": ""})
    assert photo.status_code == 200 and photo.content == original
    assert photo.headers["content-type"] == "image/webp"
    assert "private" in photo.headers["cache-control"]


def test_agent_profile_events_on_hire_avatar_change_and_clear(boss):
    upload = boss.post("/api/avatars", files={"file": ("portrait.png", image_bytes("PNG"))})
    assert upload.status_code == 201
    avatar_url = upload.json()["avatar_url"]
    with boss.websocket_connect("ws://localhost/ws") as socket:
        hired = hire(boss)
        assert hired.status_code == 201
        profile = receive_until(socket, "agent.updated")
        assert profile == agents(boss)["reviewer"]
        assert profile == {k: v for k, v in hired.json().items() if k != "api_token"}
        assert "api_token_hash" not in profile
        assert receive_until(socket, "channel.created")["dm_agent_id"] == "reviewer"

        # A rejected update must not leave a stale profile event ahead of the successful edit.
        path = "/api/agents/reviewer"
        assert hire(boss).status_code == 409
        assert boss.patch(path, json={"avatar_url": "invalid"}).status_code == 422
        for changes in ({"avatar_url": avatar_url, "role_title": "Lead QA"}, {"avatar_url": ""}):
            updated = boss.patch(path, json=changes)
            assert updated.status_code == 200
            profile = receive_until(socket, "agent.updated")
            assert profile == updated.json() == agents(boss)["reviewer"]
            assert all(profile[key] == value for key, value in changes.items())


def test_avatar_files_and_urls_are_checked(boss, paths):
    for data in [b"<svg><script/></svg>", b"\x89PNG\r\n\x1a\n"]:
        assert boss.post("/api/avatars", files={"file": ("x.png", data, "image/png")}).status_code == 422
    large = b"0" * (MAX_AVATAR_SIZE + 1)
    assert boss.post("/api/avatars", files={"file": ("large.png", large, "image/png")}).status_code == 413
    assert boss.get("/api/avatars/%2e%2e%2fagora.db").status_code == 404
    assert boss.patch("/api/agents/master", json={"avatar_url": "https://example.org/test.png"}).status_code == 422
    missing = "a" * 64 + ".png"
    assert boss.patch("/api/agents/master", json={"avatar_url": "/api/avatars/" + missing}).status_code == 404
    avatars = paths[0].parent / "avatars"
    avatars.mkdir(exist_ok=True)
    (avatars / missing).symlink_to(paths[0])
    assert boss.get("/api/avatars/" + missing).status_code == 404
    assert boss.patch("/api/agents/master", json={"avatar_url": "/api/avatars/" + missing}).status_code == 404


def test_name_policy_preserves_existing_staff(boss):
    for name in ["Reviewer", "Local_QA", "Local__Reviewer", "Local_QA_Bad_Name", "Local_QA_AgOrA", "Local_Q A_Name"]:
        assert hire(boss, name=name).status_code == 422, name
    assert hire(boss, name="GPT_Agora", id="imposter").status_code == 422
    assert hire(boss, id="one", name="Local_项目_安").status_code == 201
    assert hire(boss, id="two", name="LOCAL_项目_安").status_code == 409
    edited = boss.patch("/api/agents/gemini", json={"name": "Gemini_AIDND", "avatar_description": "青色外套"})
    assert edited.status_code == 200 and edited.json()["name"] == "Gemini_AIDND"
    assert boss.patch("/api/agents/gemini", json={"name": "Agora"}).status_code == 422
    assert boss.patch("/api/agents/gemini", json={"avatar_description": "a" * 501}).status_code == 422


def test_online_avatar_migration_and_portrait_persistence(tmp_path):
    db = Database(tmp_path / "agora.db")
    db.initialize()
    with db.connect(write=True) as connection:
        if not connection.execute("SELECT 1 FROM agents WHERE id='gpt-agora'").fetchone():
            connection.execute("""
                INSERT INTO agents(id, name, role_title, avatar_color, provider, persona)
                VALUES ('gpt-agora', 'GPT_Agora', 'Engineering', '#fff', 'codex', 'Engineering')
            """)
        for field in ("avatar_url", "avatar_description"):
            connection.execute(f"ALTER TABLE agents DROP COLUMN {field}")
    with closing(sqlite3.connect(db.path)) as reader:
        reader.execute("BEGIN")
        old = reader.execute("SELECT id, name FROM agents ORDER BY id").fetchall()
        with db.connect(write=True) as connection:
            migrate_agent_avatars(connection)
            migrate_agent_avatars(connection)
        assert "avatar_url" not in [x[1] for x in reader.execute("PRAGMA table_info(agents)")]
        reader.rollback()
        assert old == reader.execute("SELECT id, name FROM agents ORDER BY id").fetchall()
        assert reader.execute("SELECT DISTINCT avatar_url, avatar_description FROM agents").fetchall() == [("", "")]

    uploads = tmp_path / "uploads"
    uploads.mkdir()
    avatars = tmp_path / "avatars"
    for agent_id, (filename, _) in CORE_PORTRAITS.items():
        (uploads / filename).write_bytes(image_bytes("PNG", "green" if agent_id == "master" else "blue"))
    bind_core_portraits(db, uploads, avatars)
    for agent_id, (filename, description) in CORE_PORTRAITS.items():
        row = db.one("SELECT avatar_url, avatar_description FROM agents WHERE id=?", (agent_id,))
        stored = avatars / row["avatar_url"].split("/")[-1]
        assert stored.read_bytes() == (uploads / filename).read_bytes()
        assert row["avatar_description"] == description
    with db.connect(write=True) as connection:
        connection.execute("UPDATE agents SET avatar_url='', avatar_description='新描述' WHERE id='master'")
    bind_core_portraits(db, uploads, avatars)
    assert tuple(db.one("SELECT avatar_url, avatar_description FROM agents WHERE id='master'")) == ("", "新描述")
