import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from .test_api import boss, channels, client, finished_message, paths, topic, wait_for
from .test_codex_turns import message, stdio_server, turn


@pytest.fixture
def rotation(boss, tmp_path, monkeypatch):
    # Exercise the shared guard on a private history DB, never the operator's Codex home.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.delenv("AI_CORP_MAX_CODEX_COMPACTIONS", raising=False)
    with closing(sqlite3.connect(tmp_path / "thread_history_1.sqlite")) as history:
        history.executescript("""
            CREATE TABLE thread_turns (thread_id);
            CREATE TABLE thread_items (thread_id, item_type, turn_id, created_at_ms, item_json, rollout_ordinal);
            INSERT INTO thread_turns VALUES ('root');
            INSERT INTO thread_items (thread_id, item_type) VALUES
                ('root', 'contextCompaction'), ('root', 'contextCompaction');
        """)
    state = boss.app.state
    monkeypatch.setattr(state.notifier, "schedule", Mock())
    with state.db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET session_id = 'root' WHERE id = 'gpt-agora'")
    return state


def run_watchdog(boss):
    response = boss.post("/api/system/watchdog/run")
    assert response.is_success
    return response.json()["recent_actions"]


def test_preventive_rotation_logs_one_quiet_post_across_scans(boss, rotation, tmp_path, monkeypatch):
    db = rotation.db
    assert run_watchdog(boss) == []  # Two compactions are healthy under the HQ default.
    assert db.one("SELECT session_id FROM agents WHERE id = 'gpt-agora'")[0] == "root"
    with closing(sqlite3.connect(tmp_path / "thread_history_1.sqlite")) as history, history:
        history.execute("INSERT INTO thread_items (thread_id, item_type) VALUES ('root', 'contextCompaction')")
    assert run_watchdog(boss)[0]["action"] == "auto_rotate"
    assert db.one("SELECT session_id FROM agents WHERE id = 'gpt-agora'")[0] == ""
    assert len(run_watchdog(boss)) == 1

    with db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET session_id = 'long' WHERE id = 'master'")
    monkeypatch.setattr(rotation.watchdog._get_health_mod(), "inspect_native_session", lambda *a, **kw: {
        "verdict": {"severity": "rotate", "reason": "context_bloat:max_turns"},
    })
    assert len(run_watchdog(boss)) == 2
    posts = db.all("""
        SELECT m.content_md FROM messages m JOIN topics t ON t.id = m.topic_id
        JOIN channels c ON c.id = t.channel_id WHERE c.slug = 'infra-ops' AND m.sender_type = 'system'
    """)
    assert len(posts) == 1
    assert "context_bloat:max_turns" in posts[0][0] and "codex_compaction_limit" in posts[0][0]
    assert channels(boss)["infra-ops"]["unread_count"] == 0
    assert not rotation.runtime.active and not rotation.runtime.pending
    rotation.notifier.schedule.assert_not_called()


def test_concurrent_checks_rotate_once_even_when_ops_is_archived(boss, rotation, monkeypatch):
    monkeypatch.setenv("AI_CORP_MAX_CODEX_COMPACTIONS", "2")
    with rotation.db.connect(write=True) as conn:
        conn.execute("UPDATE channels SET archived = 1 WHERE slug = 'infra-ops'")
    guard = rotation.watchdog._get_health_mod()
    inspect = guard.inspect_native_session
    barrier = threading.Barrier(2, timeout=3)

    def overlapping_inspections(*args, **kwargs):
        barrier.wait()
        return inspect(*args, **kwargs)

    monkeypatch.setattr(guard, "inspect_native_session", overlapping_inspections)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run_watchdog, [boss, boss]))
    assert max(map(len, results)) == 1
    assert rotation.db.one("SELECT session_id FROM agents WHERE id = 'gpt-agora'")[0] == ""
    assert not rotation.db.all("SELECT 1 FROM topics WHERE created_by_id = 'watchdog'")
    rotation.notifier.schedule.assert_not_called()


@pytest.mark.parametrize("limit, expected", [
    (None, "thread/resume"), ("2", "thread/start"), ("invalid", "thread/resume"), ("0", "thread/resume"),
])
def test_turn_start_shares_idle_compaction_limit(boss, rotation, stdio_server, tmp_path, monkeypatch, limit, expected):
    # The shared guard also reads this variable at import, so exercise a cold load.
    monkeypatch.delitem(sys.modules, "_agora_bridge_health_guard", raising=False)
    if limit:
        monkeypatch.setenv("AI_CORP_MAX_CODEX_COMPACTIONS", limit)
    # No repair turn should escape to an unmocked provider if the test CLI fails.
    assert boss.patch("/api/agents/master", json={"enabled": False}).is_success
    assert boss.post("/api/system/runtime-mode", json={"mode": "live"}).is_success
    stdio_server({"id": "task", "events": [
        "reply", turn("root", "task", "completed", items=[message("answer", "done")]),
    ]})
    topic_id = topic(boss, channels(boss)["team-sync"]["id"], mentions=["gpt-agora"])["topic"]["id"]
    assert wait_for(lambda: finished_message(boss, topic_id, "gpt-agora"))["status"] == "done"
    assert (tmp_path / "codex.calls").read_text().splitlines() == [expected]
    assert len(rotation.watchdog.recent_actions) == int(expected == "thread/start")
    assert len(rotation.db.all("SELECT 1 FROM messages WHERE sender_id = 'watchdog'")) == len(rotation.watchdog.recent_actions)
    rotation.notifier.schedule.assert_not_called()


def test_abnormal_rotation_and_stall_keep_error_delivery(boss, rotation, monkeypatch):
    monkeypatch.setattr(rotation.watchdog._get_health_mod(), "inspect_native_session", lambda *a, **kw: {
        "verdict": {"severity": "rotate", "reason": "role_bleed:system_message_leak"},
    })
    assert run_watchdog(boss)[0]["action"] == "auto_rotate"
    assert not rotation.db.all("SELECT 1 FROM topics WHERE created_by_id = 'watchdog'")
    stuck = SimpleNamespace(agent={"name": "Agora"}, message_id=42, topic_id=1,
                            started_at=time.time() - rotation.watchdog.stall_warn_sec - 1)
    with monkeypatch.context() as guard:
        guard.setitem(rotation.runtime.active, "master", stuck)
        assert run_watchdog(boss)[0]["action"] == "stall_warn"
        assert len(run_watchdog(boss)) == 2
    alerts = rotation.notifier.schedule.call_args_list
    assert [call.args[0] for call in alerts] == ["error", "error"]
    assert "role_bleed" in alerts[0].args[2] and "卡顿" in alerts[1].args[1]
