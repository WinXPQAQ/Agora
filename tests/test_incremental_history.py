from backend.context_manager import build_prompt_history
from backend.db import Database, insert_message, insert_topic
from backend.forum import toggle_reaction


def workplace(tmp_path):
    db = Database(tmp_path / "history.db")
    db.initialize()
    with db.connect(write=True) as conn:
        channel = conn.execute("SELECT id FROM channels WHERE slug='team-sync'").fetchone()[0]
        topic = insert_topic(conn, channel, "Release", "agent", "gpt")
    return db, topic


def message(conn, topic, text, status="done"):
    return insert_message(conn, topic, "agent", "gpt", "GPT", "", text, status=status, now=1)


def changes(db, topic, previous, **kwargs):
    return build_prompt_history(db, topic, last_seen_msg_id=previous["last_seen_msg_id"],
                                last_revision=previous["last_revision"], **kwargs)


def test_reaction_changes_on_seen_message_do_not_replay_body(tmp_path):
    db, topic = workplace(tmp_path)
    with db.connect(write=True) as conn:
        seen = message(conn, topic, "Long original report")
    full = build_prompt_history(db, topic)
    assert "Long original report" in full["recent_text"]
    for expected in ("Agora 👌", "无"):
        with db.connect(write=True) as conn:
            toggle_reaction(conn, seen, "agent", "master", "Agora", "OK")
        updated = changes(db, topic, full)
        assert updated["recent_text"] == f"[#{seen}] 当前表态：{expected}"
        assert updated["last_revision"] > full["last_revision"]
        full = updated
    assert changes(db, topic, full)["total_count"] == 0
    assert db.one("SELECT count(*) FROM context_message_changes WHERE message_id=?", (seen,))[0] == 1


def test_delta_uses_cutoff_and_snapshot_not_turn_finish_time(tmp_path):
    db, topic = workplace(tmp_path)
    with db.connect(write=True) as conn:
        late = message(conn, topic, "", "streaming")
        seen = message(conn, topic, "Already seen")
        own = message(conn, topic, "", "streaming")
        newer = message(conn, topic, "Posted while preparing the prompt")
        toggle_reaction(conn, newer, "agent", "master", "Agora", "OK")
    full = build_prompt_history(db, topic, before_message_id=own)
    assert full["last_seen_msg_id"] == seen
    assert full["recent_count"] == 1
    with db.connect(write=True) as conn:
        for msg_id, text in ((late, "Completed after the snapshot"), (own, "My reply in the native session")):
            conn.execute("UPDATE messages SET status='done', content_md=? WHERE id=?", (text, msg_id))
    delta = changes(db, topic, full, last_output_msg_id=own)
    assert delta["recent_count"] == 2
    assert "Completed after the snapshot" in delta["recent_text"]
    assert "Posted while preparing the prompt" in delta["recent_text"] and "Agora 👌" in delta["recent_text"]
    assert "Already seen" not in delta["recent_text"] and "My reply" not in delta["recent_text"]
    with db.connect(write=True) as conn:
        toggle_reaction(conn, own, "agent", "master", "Agora", "OK")
    delta = changes(db, topic, full, last_output_msg_id=own)
    assert f"[#{own}] 当前表态：Agora 👌" in delta["recent_text"] and "My reply" not in delta["recent_text"]
    assert changes(db, topic, delta)["total_count"] == 0


def test_only_new_history_is_compacted_when_delta_exceeds_character_budget(tmp_path, monkeypatch):
    db, topic = workplace(tmp_path)
    monkeypatch.setenv("AGORA_CONTEXT_RECENT_LIMIT", "3")
    with db.connect(write=True) as conn:
        for _ in range(5):
            message(conn, topic, "Existing history")
    full = build_prompt_history(db, topic)
    assert full["recent_count"] == 3 and full["compressed_count"] == 2
    with db.connect(write=True) as conn:
        for i in range(32):
            message(conn, topic, f"Release update {i:02d}")
    delta = changes(db, topic, full)
    assert delta["recent_count"] == 32 and delta["compressed_count"] == 0
    assert "Existing history" not in delta["recent_text"]
    monkeypatch.setenv("AGORA_CONTEXT_MAX_CHARS", "132")
    small = changes(db, topic, full)
    assert len(small["recent_text"]) <= 132
    assert small["compressed_count"] + small["recent_count"] == 32
    assert "Release update 00" in small["summary"] and "Existing history" not in small["summary"]
    assert "Release update 31" in small["recent_text"]
