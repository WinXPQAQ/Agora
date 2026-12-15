import sqlite3

import pytest

from backend.db import Database, insert_message, insert_topic
from backend.forum import select_topic
from .test_api import boss, channels, client, paths


@pytest.mark.parametrize("legacy", [False, True], ids=["fresh", "existing-projects"])
def test_topic_links_migrate_once_and_enforce_a_unique_successor_and_predecessor(tmp_path, legacy):
    db = Database(tmp_path / "hq.db")
    db.initialize()
    with db.connect(write=True) as conn:
        channel = conn.execute("SELECT id FROM channels WHERE slug='aidnd-product'").fetchone()[0]
        old = insert_topic(conn, channel, "阶段一", "agent", "gemini")
        message = insert_message(conn, old, "agent", "gemini", "Gemini", "#6366f1", "原始讨论")
        if legacy:
            # Simulate the first release of project memory with existing affiliations.
            conn.execute("UPDATE projects SET owner_agent_id='gpt' WHERE key='AIDND'")
            for field in ("continued_from_topic_id", "continued_to_topic_id"):
                conn.execute(f"DROP INDEX topics_{field}")
                conn.execute(f"ALTER TABLE topics DROP COLUMN {field}")
    if legacy:
        db.initialize()
        assert db.one("SELECT owner_agent_id FROM projects WHERE key='AIDND'")[0] == "gpt"

    with db.connect(write=True) as conn:
        original = select_topic(conn, old)
        assert original["continued_from_topic_id"] is original["continued_to_topic_id"] is None
        new = insert_topic(conn, channel, "阶段二", "agent", "gemini")
        other = insert_topic(conn, channel, "另一个话题", "agent", "gemini")
        conn.execute("UPDATE topics SET continued_to_topic_id=? WHERE id=?", (new, old))
        conn.execute("UPDATE topics SET continued_from_topic_id=? WHERE id=?", (old, new))
        for field, target in (("continued_from_topic_id", old), ("continued_to_topic_id", new)):
            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
                conn.execute(f"UPDATE topics SET {field}=? WHERE id=?", (target, other))
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                conn.execute(f"UPDATE topics SET {field}=id WHERE id=?", (other,))
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                conn.execute(f"UPDATE topics SET {field}=? WHERE id=?", (other + 1000, other))

    db.initialize()
    assert db.one("SELECT content_md FROM messages WHERE id=?", (message,))[0] == "原始讨论"
    with db.connect(write=True) as conn:
        assert select_topic(conn, old)["continued_to_topic_id"] == new
        assert select_topic(conn, new)["continued_from_topic_id"] == old
        conn.execute("DELETE FROM topics WHERE id=?", (new,))
        assert select_topic(conn, old)["continued_to_topic_id"] is None
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_channel_and_topic_views_expose_binding_and_phase_links(boss):
    rooms = channels(boss)
    assert rooms["hq-general"]["project_key"] is None
    channel = rooms["aidnd-product"]
    assert channel["project_key"] == "AIDND"
    with boss.app.state.db.connect(write=True) as conn:
        old = insert_topic(conn, channel["id"], "原话题", "agent", "gemini")
        new = insert_topic(conn, channel["id"], "新话题", "agent", "gemini")
        conn.execute("UPDATE topics SET status='resolved', continued_to_topic_id=? WHERE id=?", (new, old))
        conn.execute("UPDATE topics SET continued_from_topic_id=? WHERE id=?", (old, new))
    topics = boss.get(f"/api/channels/{channel['id']}/topics").json()
    assert {t["id"]: (t["continued_from_topic_id"], t["continued_to_topic_id"]) for t in topics} == {
        old: (None, new), new: (old, None),
    }
    for topic in topics:
        detail = boss.get(f"/api/topics/{topic['id']}?mark_read=false").json()
        assert detail["channel"]["project_key"] == "AIDND"
        assert detail["topic"] == topic
