import pytest

from backend.preview_links import preview_link
from .test_api import bearer, boss, channels, client, paths, receive_until, topic


@pytest.mark.parametrize(("raw", "expected"), [
    ("http://pc-gpt:3000", "/api/preview/pc-gpt/3000/"),
    ("HTTP://PC-GEMINI:19999?draft#top", "/api/preview/pc-gemini/19999/?draft#top"),
    ("http://pc-gpt:05173/a%2Fb//?q=a%26b&q=2#x%23y", "/api/preview/pc-gpt/5173/a%2Fb//?q=a%26b&q=2#x%23y"),
    ("http://pc-gpt:5050/a/../../index?#", "/api/preview/pc-gpt/5050/index?#"),
    ("http://pc-gpt:5050/%2e%2e/index", "/api/preview/pc-gpt/5050/index"),
])
def test_workstation_preview_urls(raw, expected):
    assert preview_link(raw) == expected
    assert preview_link(expected) == expected


@pytest.mark.parametrize("value", [
    "", "/demo", "/api/preview/pc-gpt/4000/demo", "https://example.org/path?q=x#h",
    "https://pc-gpt:4000/", "http://workstation-x:4000/", "//pc-gpt:4000/", "http://pc-gpt/",
    "http://pc-gpt:2999/", "http://pc-gpt:20000/", "http://pc-gpt:100000/", "http://pc-gpt:3e3/",
    "http://pc-gpt.example.org:4000/", "http://user@pc-gpt:4000/", "http://pc-gpt:4000@example.org/",
    "http://pc-gpt:4000\\demo/", "http://pc-\tgpt:4000/", "http://%70c-gpt:4000/",
])
def test_nonmatching_preview_urls_pass_through(value):
    assert preview_link(value) == value


def test_decision_preview_on_create_list_and_resolve(boss, paths, monkeypatch):
    db = boss.app.state.db
    db.set_setting("global_paused", "true")
    monkeypatch.setattr(boss.app.state.notifier, "schedule", lambda *args: None)
    topic_id = topic(boss, channels(boss)["hq-general"]["id"])["topic"]["id"]
    raw = "http://pc-gemini:5173/demo?tab=dev#panel"
    expected = "/api/preview/pc-gemini/5173/demo?tab=dev#panel"
    summary = f"[demo]({raw}) and `{raw}`"
    body = {"title": "Review", "topic_id": topic_id, "preview_url": raw, "summary_md": summary}

    with boss.websocket_connect("ws://localhost/ws") as socket:
        for endpoint, fields, headers in [
            ("/api/decisions", {"agent_id": "gpt"}, {}),
            ("/api/agent/decision", {}, bearer(paths, "gemini")),
        ]:
            response = boss.post(endpoint, json={**body, **fields}, headers=headers)
            assert response.status_code == 201, response.text
            created = response.json()
            assert created["preview_url"] == expected and created["summary_md"] == summary
            assert receive_until(socket, "decision.created") == created
            stored = db.one("SELECT preview_url FROM decisions WHERE id = ?", (created["id"],))
            assert stored["preview_url"] == expected

        # A decision from before normalization is served through the same REST and WS paths.
        with db.connect(write=True) as conn:
            conn.execute("UPDATE decisions SET preview_url = ? WHERE id = ?", (raw, created["id"]))
        assert created in boss.get("/api/decisions").json()
        resolved = boss.post(f"/api/decisions/{created['id']}/resolve", json={"action": "approve"}).json()
        assert resolved["preview_url"] == expected
        assert receive_until(socket, "decision.updated") == resolved
        assert resolved in boss.get("/api/decisions?status=all").json()
