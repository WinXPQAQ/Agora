import time

from backend.db import Database, insert_message, insert_topic
from backend.forum import select_topic
from .test_api import boss, channels, client, paths, peer_reply, receive_until, topic, wait_for


def test_channel_read_covers_all_topics_and_only_notifies_on_change(boss, monkeypatch):
    db = boss.app.state.db
    rooms = channels(boss)
    channel_id = rooms["dm-gemini"]["id"]
    other_id = rooms["hq-general"]["id"]
    with db.connect(write=True) as conn:
        primary = insert_topic(conn, channel_id, "Primary", "boss", "1")
        history = insert_topic(conn, channel_id, "History", "agent", "gemini")
        empty = insert_topic(conn, channel_id, "Empty", "boss", "1")
        conn.execute("UPDATE channels SET default_topic_id = ? WHERE id = ?", (primary, channel_id))
        conn.execute("UPDATE topics SET status = 'archived' WHERE id = ?", (history,))
        insert_message(conn, history, "agent", "gemini", "Gemini", "#111", "Old reply")
        insert_message(conn, primary, "system", "system", "System", "#222", "System update")
        insert_message(conn, primary, "boss", "1", "Boss", "#333", "Own message")
    events = []
    publish = boss.app.state.hub.publish

    def record(kind, payload):
        events.append((kind, payload))
        publish(kind, payload)

    monkeypatch.setattr(boss.app.state.hub, "publish", record)

    assert channels(boss)["dm-gemini"]["unread_count"] == 2
    started = time.time()
    channel = boss.post(f"/api/channels/{channel_id}/read").json()
    assert channel == channels(boss)["dm-gemini"] and channel["unread_count"] == 0
    reads = db.all("SELECT topic_id, last_read_at FROM topic_reads ORDER BY topic_id")
    assert [row["topic_id"] for row in reads] == [primary, history, empty]
    assert len({row["last_read_at"] for row in reads}) == 1 and reads[0]["last_read_at"] >= started
    assert channels(boss)["hq-general"]["unread_count"] == rooms["hq-general"]["unread_count"] > 0
    assert all(t["unread_count"] == 0 for t in boss.get(f"/api/channels/{channel_id}/topics").json())
    assert boss.post(f"/api/channels/{channel_id}/read").json() == channel
    assert boss.post("/api/channels/999999/read").status_code == 404
    assert events == [("channel.read", {"channel_id": channel_id, "topic_id": None})]

    with db.connect(write=True) as conn:
        insert_message(conn, history, "agent", "gemini", "Gemini", "#111", "Later reply")
    with boss.websocket_connect("ws://localhost/ws") as socket:
        assert boss.post(f"/api/channels/{channel_id}/read").json()["unread_count"] == 0
        assert receive_until(socket, "channel.read") == {"channel_id": channel_id, "topic_id": None}
    assert boss.post(f"/api/channels/{other_id}/read").json()["unread_count"] == 0


def test_preview_reads_preserve_badges_and_legacy_gets_mark_only_their_topic(boss, monkeypatch):
    db = boss.app.state.db
    room = channels(boss)["hq-general"]
    stream_path = f"/api/channels/{room['id']}/stream"
    preview = boss.get(stream_path, params={"mark_read": False}).json()
    primary = preview["topic"]["id"]
    assert preview["topic"]["last_read_at"] is None
    with db.connect(write=True) as conn:
        history = insert_topic(conn, room["id"], "Historical question", "agent", "gemini")
        insert_message(conn, history, "agent", "gemini", "Gemini", "#111", "Follow-up")
    events = []
    monkeypatch.setattr(boss.app.state.hub, "publish", lambda kind, payload: events.append((kind, payload)))
    detail_path = f"/api/topics/{history}"

    assert boss.get(detail_path, params={"mark_read": False}).json()["topic"]["unread_count"] == 1
    stream = boss.get(stream_path, params={"mark_read": False}).json()
    assert stream["topic"]["unread_count"] == 1 and stream["channel"]["unread_count"] == 2
    assert stream["history_topics"][0]["last_read_at"] is None
    assert db.all("SELECT * FROM topic_reads") == [] and not events
    for _ in range(2):
        stream = boss.get(stream_path).json()
        assert stream["channel"]["unread_count"] == stream["history_topics"][0]["unread_count"] == 1
        assert stream["topic"]["unread_count"] == 0
        assert isinstance(stream["topic"]["last_read_at"], float)
        assert stream["topic"]["first_unread_id"] is None
    assert boss.get(detail_path).json()["channel"]["unread_count"] == 0
    assert boss.post(f"{detail_path}/read").json() == {"ok": True, "topic_id": history}
    with db.connect(write=True) as conn:
        insert_message(conn, history, "agent", "gemini", "Gemini", "#111", "Another message")
    result = boss.post(f"{detail_path}/read", params={"include_channel": True}).json()
    assert result == {"ok": True, "topic_id": history, "channel": channels(boss)["hq-general"]}
    assert result["channel"]["unread_count"] == 0
    assert events == [("channel.read", {"channel_id": room["id"], "topic_id": topic_id})
                      for topic_id in (primary, history, history)]


def test_stream_finishing_after_channel_read_creates_one_unread(boss, peer_reply):
    room = channels(boss)["dm-gpt"]
    topic_id = topic(boss, room["id"])["topic"]["id"]
    detail_path = f"/api/topics/{topic_id}?mark_read=false"
    pending = boss.get(detail_path).json()
    assert pending["messages"][-1]["status"] == "streaming" and pending["channel"]["unread_count"] == 0
    assert boss.post(f"/api/channels/{room['id']}/read").json()["unread_count"] == 0
    peer_reply("gpt", "Completed after the read")
    wait_for(lambda: channels(boss)["dm-gpt"]["unread_count"] == 1)
    finished = boss.get(detail_path).json()
    assert finished["messages"][-1]["status"] == "done"
    assert finished["topic"]["unread_count"] == finished["channel"]["unread_count"] == 1
    assert boss.post(f"/api/topics/{topic_id}/read?include_channel=true").json()["channel"]["unread_count"] == 0


def test_topic_read_through_message_uses_its_completion_time(boss, monkeypatch):
    db = boss.app.state.db
    channel_id = channels(boss)["dm-gpt"]["id"]
    with db.connect(write=True) as conn:
        topic_id = insert_topic(conn, channel_id, "Replies", "boss", "1")
        own = insert_message(conn, topic_id, "boss", "1", "Boss", "#111", "Question", now=1)
        delayed = insert_message(conn, topic_id, "agent", "gpt", "GPT", "#222", "Late", status="streaming", now=2)
        visible = insert_message(conn, topic_id, "system", "system", "System", "#333", "Update", now=3)
        conn.execute("UPDATE messages SET status = 'done', completed_at = 4 WHERE id = ?", (delayed,))
        insert_message(conn, topic_id, "agent", "gpt", "GPT", "#222", "Newer unseen reply", now=5)
    events = []
    monkeypatch.setattr(boss.app.state.hub, "publish", lambda kind, payload: events.append((kind, payload)))
    path = f"/api/topics/{topic_id}/read"
    event = ("channel.read", {"channel_id": channel_id, "topic_id": topic_id})

    def read_through(message_id):
        result = boss.post(path, params={"through_message_id": message_id, "include_channel": True})
        assert result.status_code == 200
        return result.json()["channel"]["unread_count"]

    assert read_through(own) == 3 and events == []
    assert read_through(visible) == 2 and events == [event]
    # The reply started before the read but finished after it. Newest-page
    # pagination must not move the boundary to the later visible message.
    listed = boss.get(f"/api/channels/{channel_id}/topics").json()[0]
    page = boss.get(f"/api/topics/{topic_id}?mark_read=false&limit=1").json()
    assert listed == page["topic"]
    assert listed["last_read_at"] == 3.0 and listed["first_unread_id"] == delayed
    assert page["messages"][0]["id"] != delayed
    messages = boss.get(f"/api/topics/{topic_id}/messages").json()["messages"]
    assert messages[0]["completed_at"] is None
    assert messages[1]["created_at"] == 2 and messages[1]["completed_at"] == 4
    assert read_through(visible) == 2 and events == [event]
    assert read_through(delayed) == 1 and events == [event, event]
    assert read_through(visible) == 1 and events == [event, event]
    assert db.one("SELECT last_read_at FROM topic_reads WHERE topic_id = ?", (topic_id,))[0] == 4
    updated = boss.get(f"/api/topics/{topic_id}?mark_read=false").json()["topic"]
    assert updated["last_read_at"] == 4 and updated["first_unread_id"] == page["messages"][0]["id"]


def test_topic_read_through_message_rejects_invalid_targets(boss, monkeypatch):
    db = boss.app.state.db
    channel_id = channels(boss)["dm-gpt"]["id"]
    with db.connect(write=True) as conn:
        target = insert_topic(conn, channel_id, "Target", "boss", "1")
        other = insert_topic(conn, channel_id, "Other topic", "boss", "1")
        pending = insert_message(conn, target, "agent", "gpt", "GPT", "#222", "Pending", status="streaming")
        foreign = insert_message(conn, other, "agent", "gpt", "GPT", "#222", "Other reply")
    events = []
    monkeypatch.setattr(boss.app.state.hub, "publish", lambda kind, payload: events.append((kind, payload)))
    path = f"/api/topics/{target}/read"
    for message_id in (pending, foreign, foreign + 1):
        assert boss.post(path, params={"through_message_id": message_id}).status_code == 404
    for invalid in (0, -1, "invalid", 1 << 63):
        assert boss.post(path, params={"through_message_id": invalid}).status_code == 422
    assert db.all("SELECT * FROM topic_reads") == [] and not events


def test_existing_database_retains_read_watermarks(paths):
    db = Database(paths[0])
    db.initialize()
    with db.connect(write=True) as conn:
        conn.execute("ALTER TABLE messages DROP COLUMN completed_at")
        row = conn.execute("SELECT topic_id, created_at FROM messages LIMIT 1").fetchone()
        conn.execute("INSERT INTO topic_reads (topic_id, last_read_at) VALUES (?, ?)", tuple(row))
    db.initialize()
    db.initialize()
    with db.connect() as conn:
        assert select_topic(conn, row["topic_id"])["unread_count"] == 0
        assert conn.execute("SELECT completed_at FROM messages LIMIT 1").fetchone()[0] is None
