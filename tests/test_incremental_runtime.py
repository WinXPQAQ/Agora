import asyncio
from types import SimpleNamespace

import pytest

from backend import runtime_manager
from backend.db import Database, insert_message
from backend.forum import toggle_reaction
from backend.memory_store import MemoryStore
from backend.runtime_manager import RuntimeManager
from .test_api import bearer, boss, channels, client, paths, topic, wait_for


@pytest.fixture
def conversation(boss, monkeypatch):
    # Keep the real dispatch, bridge, prompt builder and completion transaction.
    # Only the native model and its health report are scripted.
    scenario = SimpleNamespace(
        calls=[], rotate=False, fail=False, silent=False, during_turn=None, force_session="",
    )
    manager = boss.app.state.runtime
    employee = "gemini"

    class Model:
        def __init__(self, **kwargs):
            self._sent_text = None

        def _send_raw(self, message):
            self._sent_text = message["params"]["prompt"][0]["text"]

        def run_turn(self, *, prompt, session_id, **kwargs):
            native_id = scenario.force_session or session_id or f"native-{len(scenario.calls) + 1}"
            if scenario.force_session:
                self._send_raw({
                    "method": "session/prompt",
                    "params": {"sessionId": native_id, "prompt": [{"type": "text", "text": prompt}]},
                })
                prompt = self._sent_text
            scenario.calls.append((session_id, prompt))
            if scenario.during_turn:
                scenario.during_turn()
                scenario.during_turn = None
            answer = "" if scenario.silent else f"native answer {len(scenario.calls)}"
            return not scenario.fail, answer, native_id, 0, False

        def is_turn_active(self):
            return False

        def close(self):
            pass

    modules = {
        "live_runtimes": SimpleNamespace(AgyAcpRuntime=Model, CodexAppServerRuntime=Model),
        "health_guard": SimpleNamespace(
            inspect_native_session=lambda *_: {"verdict": {"severity": "rotate" if scenario.rotate else "ok"}},
            inspect_response_text=lambda *_: SimpleNamespace(healthy=True),
        ),
    }
    monkeypatch.setattr(runtime_manager, "load_bridge_module", modules.__getitem__)
    with manager.db.connect(write=True) as connection:
        connection.execute("UPDATE agents SET runtime_mode = 'host', session_id = '' WHERE id = ?", (employee,))
        connection.execute("UPDATE agents SET enabled = 0 WHERE id = 'gpt-agora'")
    assert boss.post("/api/system/runtime-mode", json={"mode": "live"}).is_success
    channel_id = channels(boss)["team-sync"]["id"]
    scenario.new_topic = lambda content: topic(boss, channel_id, content=content)

    def ask(topic_id, content):
        expected = len(scenario.calls) + 1
        response = boss.post(f"/api/topics/{topic_id}/messages", json={"content": content, "mentions": [employee]})
        assert response.status_code == 201, response.text
        wait_for(lambda: len(scenario.calls) == expected and employee not in manager.active)
        return scenario.calls[-1]

    scenario.ask = ask
    return scenario


def test_successful_turn_only_reinjects_new_messages_reactions_and_edited_memory(boss, conversation):
    db = boss.app.state.db
    setup = conversation.new_topic("Original discussion, already seen")
    topic_id = setup["topic"]["id"]
    original_id = setup["message"]["id"]
    initial_memory = "Original memory for the release."
    url = "/api/agents/gemini/memory/MEMORY.md"
    assert boss.put(url, json={"content": initial_memory}).is_success

    def concurrent_activity():
        with db.connect(write=True) as connection:
            insert_message(connection, topic_id, "boss", "boss", "Master", "#888888", "Arrived during work")
            connection.execute("""
                INSERT INTO message_reactions(message_id, actor_type, actor_id, actor_name, emoji, created_at)
                VALUES (?, 'agent', 'gpt', 'Reviewer', '👌', 1)
            """, (original_id,))

    conversation.during_turn = concurrent_activity
    session, first = conversation.ask(topic_id, "First task")
    assert session == "" and initial_memory in first and "Original discussion" in first
    assert "SOUL.md" in first and "Arrived during work" not in first
    session, second = conversation.ask(topic_id, "Second task")
    assert session == "native-1" and "Second task" in second and "Arrived during work" in second
    assert f"[#{original_id}]" in second and "Reviewer 👌" in second
    assert all(old not in second for old in [initial_memory, "SOUL.md", "Original discussion", "native answer 1"])
    assert len(second) < len(first)

    assert boss.put(url, json={"content": "Revised memory for the release."}).is_success
    _, third = conversation.ask(topic_id, "Third task")
    assert "MEMORY.md\nRevised memory" in third
    assert all(old not in third for old in ["BOSS_TASTE.md", "Arrived during work", "Reviewer 👌", "Second task"])
    assert boss.patch("/api/agents/gemini", json={"persona": "Revised responsibilities"}).is_success
    _, fourth = conversation.ask(topic_id, "Fourth task")
    assert "Revised responsibilities" in fourth and "MEMORY.md" not in fourth


def test_roster_changes_reach_the_next_turn_in_the_same_session(boss, conversation):
    tid = conversation.new_topic("Roster")["topic"]["id"]
    _, initial = conversation.ask(tid, "First")
    assert "当前已下线/不可用（勿派活或 @ 唤醒）：GPT_Agora。" in initial
    assert boss.patch("/api/agents/gpt-agora", json={"enabled": True}).is_success
    session, restored = conversation.ask(tid, "Second")
    assert session == "native-1" and "@GPT_Agora" in restored and "当前已下线" not in restored
    assert boss.patch("/api/agents/gpt-agora", json={"enabled": False}).is_success
    session, disabled = conversation.ask(tid, "Third")
    assert session == "native-1" and "当前已下线/不可用（勿派活或 @ 唤醒）：GPT_Agora。" in disabled
    _, unchanged = conversation.ask(tid, "Fourth")
    assert "本轮职责与协作指引" not in unchanged and "当前已下线" not in unchanged


def test_topic_switch_health_rotation_and_failed_turn_retry_restore_full_context(boss, conversation):
    first_topic = conversation.new_topic("First topic history")["topic"]["id"]
    second_topic = conversation.new_topic("Second topic history")["topic"]["id"]
    conversation.ask(first_topic, "First turn")
    session, switched = conversation.ask(second_topic, "Switch topic")
    assert session == "native-1" and "SOUL.md" in switched and "Second topic history" in switched
    assert "First topic history" not in switched
    _, switched_back = conversation.ask(first_topic, "Switch back")
    assert "SOUL.md" in switched_back and "First topic history" in switched_back

    conversation.rotate = True
    session, rotated = conversation.ask(first_topic, "Rotate")
    assert not session and "SOUL.md" in rotated and "First topic history" in rotated
    conversation.rotate = False
    conversation.fail = True
    session, failed = conversation.ask(first_topic, "Fail during resumed turn")
    assert session == "native-4" and "SOUL.md" not in failed
    assert "gemini" not in boss.app.state.runtime.prompt_checkpoints
    conversation.fail = False
    session, retried = conversation.ask(first_topic, "Retry")
    assert session == "native-4" and "SOUL.md" in retried and "First topic history" in retried


def test_silent_ack_commits_seen_history_and_delivers_the_new_reaction(boss, paths, conversation):
    manager = boss.app.state.runtime
    topic_id = conversation.new_topic("Already known history")["topic"]["id"]

    def acknowledge():
        trigger_id = manager.active["gemini"].assignment.trigger_message_id
        with manager.db.connect(write=True) as connection:
            toggle_reaction(connection, trigger_id, "agent", "gemini", "Reviewer", "OK")

    conversation.silent = True
    conversation.during_turn = acknowledge
    response = boss.post("/api/agent/post", headers=bearer(paths, "gpt"), json={
        "channel_slug": "team-sync", "topic_id": topic_id, "content": "Please confirm receipt", "mentions": ["gemini"],
    })
    assert response.status_code == 201
    wait_for(lambda: "gemini" in manager.prompt_checkpoints and "gemini" not in manager.active)
    conversation.silent = False
    _, prompt = conversation.ask(topic_id, "Follow up")
    assert "Reviewer 👌" in prompt and "Follow up" in prompt
    assert all(old not in prompt for old in ["SOUL.md", "Please confirm receipt", "Already known history"])


def _run_on_restarted_manager(db_path, memory_root, agent_id, topic_id, content, *, on_boot=None):
    async def run():
        db = Database(db_path)
        db.initialize()
        hub = SimpleNamespace(publish=lambda *args, **kwargs: None)
        restarted = RuntimeManager(db, hub, memory=MemoryStore(memory_root))
        try:
            if on_boot is not None:
                on_boot(restarted)
            with db.connect(write=True) as connection:
                msg_id = insert_message(connection, topic_id, "boss", "boss", "Master", "#888888", content)
            status = restarted.dispatch(agent_id, topic_id, content, trigger_message_id=msg_id)
            assert status == "started"
            turn = restarted.active[agent_id]
            await turn.task
            return dict(restarted.prompt_checkpoints)
        finally:
            await restarted.close()

    return asyncio.run(run())


def test_prompt_checkpoint_persists_across_runtime_manager_restart(boss, paths, conversation):
    db_path = paths[0]
    memory_root = db_path.parent / "memory"
    db = boss.app.state.db
    setup = conversation.new_topic("Pre-restart discussion")
    topic_id = setup["topic"]["id"]
    original_id = setup["message"]["id"]
    initial_memory = "Initial persisted memory."
    url = "/api/agents/gemini/memory/MEMORY.md"
    assert boss.put(url, json={"content": initial_memory}).is_success

    session, first = conversation.ask(topic_id, "First turn before restart")
    assert session == "" and "SOUL.md" in first and "Pre-restart discussion" in first and initial_memory in first
    saved_before = boss.app.state.runtime.prompt_checkpoints["gemini"]
    persisted = db.one("SELECT * FROM agent_prompt_checkpoints WHERE agent_id = 'gemini'")
    assert persisted is not None and persisted["session_id"] == "native-1" and persisted["topic_id"] == topic_id

    # Add a reaction while HQ is offline/restarting and run on a brand-new RuntimeManager instance.
    with db.connect(write=True) as connection:
        connection.execute("""
            INSERT INTO message_reactions(message_id, actor_type, actor_id, actor_name, emoji, created_at)
            VALUES (?, 'agent', 'gpt', 'Reviewer', '👌', 2)
        """, (original_id,))

    loaded_on_boot = {}
    _run_on_restarted_manager(
        db_path, memory_root, "gemini", topic_id, "Second turn after restart",
        on_boot=lambda mgr: loaded_on_boot.update(mgr.prompt_checkpoints),
    )
    assert loaded_on_boot["gemini"] == saved_before
    session, second = conversation.calls[-1]
    assert session == "native-1"
    assert "Second turn after restart" in second and f"[#{original_id}]" in second and "Reviewer 👌" in second
    assert all(old not in second for old in ["SOUL.md", "BOSS_TASTE.md", "Pre-restart discussion", initial_memory])
    assert len(second) < len(first)

    # Edit memory before another restart: only the changed memory file diff is injected.
    assert boss.put(url, json={"content": "Updated memory after restart."}).is_success
    _run_on_restarted_manager(db_path, memory_root, "gemini", topic_id, "Third turn after memory edit")
    session, third = conversation.calls[-1]
    assert session == "native-1"
    assert "MEMORY.md\nUpdated memory after restart." in third
    assert all(old not in third for old in ["SOUL.md", "BOSS_TASTE.md", "Pre-restart discussion", "Reviewer 👌"])

    # If session_id changed before restart, safely fall back to full prompt.
    with db.connect(write=True) as connection:
        connection.execute("UPDATE agents SET session_id = 'rotated-external' WHERE id = 'gemini'")
    after_rotation = _run_on_restarted_manager(
        db_path, memory_root, "gemini", topic_id, "Fourth turn with new session",
    )
    session, fourth = conversation.calls[-1]
    assert session == "rotated-external"
    assert "SOUL.md" in fourth and "Pre-restart discussion" in fourth and "Updated memory after restart." in fourth
    assert after_rotation["gemini"].session_id == "rotated-external"


def test_restart_fallback_on_topic_switch_resume_rotation_failure_crash_and_corrupt_row(boss, paths, conversation):
    db_path = paths[0]
    memory_root = db_path.parent / "memory"
    db = boss.app.state.db
    first_topic = conversation.new_topic("First topic before restart")["topic"]["id"]
    second_topic = conversation.new_topic("Second topic before restart")["topic"]["id"]

    conversation.ask(first_topic, "Seed checkpoint")
    assert db.one("SELECT session_id FROM agent_prompt_checkpoints WHERE agent_id = 'gemini'")["session_id"] == "native-1"

    # 1. Switching topics after restart falls back to full context for the new topic.
    after_switch = _run_on_restarted_manager(db_path, memory_root, "gemini", second_topic, "Switch topic after restart")
    _, switched = conversation.calls[-1]
    assert "SOUL.md" in switched and "Second topic before restart" in switched
    assert "First topic before restart" not in switched
    assert after_switch["gemini"].topic_id == second_topic

    # 2. Resume failure rotating to a fresh native session falls back to full context via fresh_prompt().
    conversation.force_session = "native-rotated-on-resume"
    try:
        after_resume_fail = _run_on_restarted_manager(
            db_path, memory_root, "gemini", second_topic, "Resume rotated session",
        )
    finally:
        conversation.force_session = ""
    _, resumed = conversation.calls[-1]
    assert "SOUL.md" in resumed and "Second topic before restart" in resumed
    assert after_resume_fail["gemini"].session_id == "native-rotated-on-resume"

    # 3. Failed turn removes the persisted checkpoint from SQLite so a restart also falls back to full prompt.
    conversation.fail = True
    try:
        after_fail = _run_on_restarted_manager(db_path, memory_root, "gemini", second_topic, "Fail turn")
    finally:
        conversation.fail = False
    assert "gemini" not in after_fail
    assert db.one("SELECT 1 FROM agent_prompt_checkpoints WHERE agent_id = 'gemini'") is None
    _run_on_restarted_manager(db_path, memory_root, "gemini", second_topic, "Recover after failure")
    _, recovered = conversation.calls[-1]
    assert "SOUL.md" in recovered and "Second topic before restart" in recovered

    # 4. Unclean crash while status='working' invalidates only the crashed agent's checkpoint on restart.
    with db.connect(write=True) as connection:
        connection.execute("UPDATE agents SET status = 'working' WHERE id = 'gemini'")
        connection.execute("""
            INSERT INTO agent_prompt_checkpoints (
                agent_id, provider, session_id, topic_id, memory_fingerprints_json,
                role, last_seen_msg_id, last_revision, last_output_msg_id, updated_at
            ) VALUES ('gpt', 'codex', 'codex-1', ?, '{}', 'role', 1, 0, 1, 1)
        """, (second_topic,))
    booted = {}
    _run_on_restarted_manager(
        db_path, memory_root, "gemini", second_topic, "After crash",
        on_boot=lambda mgr: booted.update(mgr.prompt_checkpoints),
    )
    assert "gemini" not in booted and "gpt" in booted
    _, after_crash = conversation.calls[-1]
    assert "SOUL.md" in after_crash

    # 5. Corrupt persisted checkpoint row is dropped safely on startup without crashing RuntimeManager.
    with db.connect(write=True) as connection:
        connection.execute(
            "UPDATE agent_prompt_checkpoints SET memory_fingerprints_json = '{not-json' WHERE agent_id = 'gemini'"
        )
    booted_corrupt = {}
    _run_on_restarted_manager(
        db_path, memory_root, "gemini", second_topic, "After corrupt row",
        on_boot=lambda mgr: booted_corrupt.update(mgr.prompt_checkpoints),
    )
    assert "gemini" not in booted_corrupt
    _, after_corrupt = conversation.calls[-1]
    assert "SOUL.md" in after_corrupt
