import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import pytest_asyncio

from backend.db import Database, insert_message
from backend.rhythm_engine import RhythmEngine


HOUR = 3600


@pytest_asyncio.fixture
async def heartbeat(tmp_path):
    db = Database(tmp_path / "agora.db")
    db.initialize()
    with db.connect(write=True) as connection:
        connection.execute("""
            INSERT INTO rhythms (name, kind, schedule_type, interval_minutes, participants_json,
                                 target_channel_id, prompt_template, enabled)
            SELECT 'Hourly check', 'heartbeat', 'interval', 60, '["master"]', id, '', 1
            FROM channels WHERE slug = 'dm-master'
        """)
    state = SimpleNamespace(db=db, hub=Mock(), runtime=SimpleNamespace(paused=False, dispatch=Mock()))
    engine = RhythmEngine(state)
    await engine.close()  # Drive scheduler ticks explicitly.
    start = int(time.time()) + 24 * HOUR  # Seeded welcome messages and decisions are older than the window.
    engine.run_due(start)
    state.runtime.dispatch.assert_called_once()
    topic_id = db.one("SELECT last_topic_id FROM rhythms")[0]
    state.runtime.dispatch.reset_mock()
    state.hub.reset_mock()
    return engine, start, topic_id


def test_quiet_heartbeat_skips_until_four_hours(heartbeat):
    engine, start, topic_id = heartbeat
    db = engine.state.db
    with db.connect(write=True) as connection:
        # Neither the lead's own work nor a colleague's reply in the heartbeat thread is external activity.
        connection.execute("UPDATE agents SET status = 'working' WHERE id = 'master'")
        insert_message(connection, topic_id, "agent", "gpt", "GPT", "", "Checked", now=start + HOUR - 1)
        connection.execute("UPDATE decisions SET created_at = ?, status = 'approved'", (start + HOUR - 1,))
    for elapsed in (HOUR, 2 * HOUR, 4 * HOUR - 1):
        engine.run_due(start + elapsed)
        assert db.one("SELECT last_run_at FROM rhythms")[0] == start
    assert db.one("SELECT count(*) FROM messages WHERE topic_id = ?", (topic_id,))[0] == 2
    engine.state.runtime.dispatch.assert_not_called()
    engine.state.hub.publish.assert_not_called()

    engine.run_due(start + 4 * HOUR)
    engine.run_due(start + 4 * HOUR)
    engine.state.runtime.dispatch.assert_called_once()
    assert db.one("SELECT last_run_at FROM rhythms")[0] == start + 4 * HOUR
    assert db.one("SELECT count(*) FROM messages WHERE topic_id = ?", (topic_id,))[0] == 3


@pytest.mark.parametrize("activity", ["working", "message", "incident", "pending_decision"])
def test_hourly_heartbeat_wakes_for_each_activity(heartbeat, activity):
    engine, start, _ = heartbeat
    recent = start + HOUR - 30
    with engine.state.db.connect(write=True) as connection:
        if activity == "working":
            connection.execute("UPDATE agents SET status = 'working' WHERE id = 'gemini'")
        elif activity == "message":
            topic_id = connection.execute("SELECT topic_id FROM decisions").fetchone()[0]
            insert_message(connection, topic_id, "agent", "gpt", "GPT", "", "Update", now=recent)
        elif activity == "incident":
            connection.execute("""
                INSERT INTO incidents (id, agent_id, error_summary, assigned_to, created_at, last_failed_at, run_mode)
                VALUES ('ERR-TEST', 'gpt', 'Failed', 'master', ?, ?, 'live')
            """, (recent, recent))
        else:
            connection.execute("UPDATE decisions SET created_at = ? WHERE status = 'pending'", (recent,))

    engine.run_due(start + HOUR - 1)
    engine.state.runtime.dispatch.assert_not_called()
    engine.run_due(start + HOUR)
    engine.state.runtime.dispatch.assert_called_once()
    assert engine.state.db.one("SELECT last_run_at FROM rhythms")[0] == start + HOUR


def test_activity_after_skipped_heartbeat_wakes_on_next_tick(heartbeat):
    engine, start, _ = heartbeat
    engine.run_due(start + HOUR)
    engine.state.runtime.dispatch.assert_not_called()
    with engine.state.db.connect(write=True) as connection:
        connection.execute("UPDATE agents SET status = 'working' WHERE id = 'gpt'")
    engine.run_due(start + HOUR + 30)
    engine.state.runtime.dispatch.assert_called_once()


def test_hourly_non_heartbeat_still_runs_without_activity(heartbeat):
    engine, start, _ = heartbeat
    with engine.state.db.connect(write=True) as connection:
        connection.execute("UPDATE rhythms SET kind = 'one_on_one'")
    engine.run_due(start + HOUR)
    engine.state.runtime.dispatch.assert_called_once()
