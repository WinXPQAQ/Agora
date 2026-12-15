import json

from backend.db import insert_message
from .test_api import boss, channels, client, paths, topic
from .test_incremental_runtime import _run_on_restarted_manager, conversation


def publish(boss, content, *, project="AIDND", base=0):
    response = boss.put(f"/api/projects/{project}/memory", json={"content": content, "base_revision": base})
    assert response.is_success, response.text


def test_full_project_version_has_separate_budget_and_fingerprint(boss, paths, conversation):
    db = boss.app.state.db
    tid = conversation.new_topic("Original discussion")["topic"]["id"]
    original = "总纲" + "界" * 5996 + "红线"
    publish(boss, original)
    export = paths[0].parent / "memory/_projects/AIDND/PROJECT_MEMORY.md"
    export.write_text("Unpublished shared edit")
    _, prompt = conversation.ask(tid, "First turn")
    assert original in prompt and "Unpublished shared edit" not in prompt
    fingerprints = json.loads(db.one("""
        SELECT memory_fingerprints_json FROM agent_prompt_checkpoints WHERE agent_id='gemini'
    """)[0])
    assert fingerprints["project:AIDND/PROJECT_MEMORY.md"]["chars"] == 6000
    assert "红线" not in str(fingerprints)

    # A concurrent edit must not advance the version until it was in a prompt.
    revised = original[:-2] + "契约"
    conversation.during_turn = lambda: publish(boss, revised, base=1)
    session, unchanged = conversation.ask(tid, "Continue")
    assert session == "native-1" and "PROJECT_MEMORY.md" not in unchanged and "红线" not in unchanged
    session, changed = conversation.ask(tid, "Review")
    assert session == "native-1" and revised in changed and "旧版失效" in changed
    assert "SOUL.md" not in changed and "Original discussion" not in changed
    switched = topic(boss, channels(boss)["aidnd-product"]["id"])["topic"]["id"]
    session, full = conversation.ask(switched, "New topic in same project")
    assert session == "native-1" and revised in full and "SOUL.md" in full
    conversation.rotate = True
    session, fresh = conversation.ask(switched, "New thread")
    assert not session and revised in fresh and "SOUL.md" in fresh


def test_switch_or_lost_membership_never_resumes_a_foreign_thread(boss, conversation):
    db = boss.app.state.db
    publish(boss, "Secondary project only", project="Agora")
    with db.connect(write=True) as conn:
        conn.execute("UPDATE channels SET project_key='Agora' WHERE slug='infra-ops'")
        conn.execute("INSERT INTO project_members(project_key,agent_id) VALUES ('Agora','gemini')")
    main = conversation.new_topic("No version published yet")["topic"]["id"]
    other = topic(boss, channels(boss)["infra-ops"]["id"])["topic"]["id"]
    _, first = conversation.ask(main, "First")
    assert "PROJECT_MEMORY.md" not in first
    session, switched = conversation.ask(other, "Switch to Agora")
    assert not session and "Secondary project only" in switched
    conversation.fail = True
    session, _ = conversation.ask(other, "Transient error")
    assert session == "native-2" and "gemini" not in boss.app.state.runtime.prompt_checkpoints
    conversation.fail = False
    session, returned = conversation.ask(main, "Switch after a failed turn")
    assert not session and "Secondary project only" not in returned
    conversation.ask(other, "Back to Agora")
    with db.connect(write=True) as conn:
        conn.execute("DELETE FROM project_members WHERE project_key='Agora' AND agent_id='gemini'")
    publish(boss, "Primary project only")
    session, revoked = conversation.ask(other, "Access revoked")
    assert not session and "SOUL.md" in revoked and "project only" not in revoked
    session, primary = conversation.ask(main, "Own project")
    assert not session and "Primary project only" in primary and "Secondary project only" not in primary


def test_legacy_checkpoint_upgrades_once_then_skips_unchanged_brief_after_restart(boss, paths, conversation):
    db = boss.app.state.db
    tid = conversation.new_topic("Previous topic")["topic"]["id"]
    conversation.ask(tid, "Legacy")
    with db.connect(write=True) as conn:
        conn.execute("DELETE FROM settings WHERE key='project_session:gemini:agy'")
        conn.execute("UPDATE agent_prompt_checkpoints SET memory_fingerprints_json='{}' WHERE agent_id='gemini'")
    publish(boss, "New project version")
    for task in ("First after update", "Restart again"):
        _run_on_restarted_manager(paths[0], paths[0].parent / "memory", "gemini", tid, task)
    session, first = conversation.calls[-2]
    assert session == "native-1" and "New project version" in first and "SOUL.md" in first
    session, second = conversation.calls[-1]
    assert session == "native-1" and "New project version" not in second and "SOUL.md" not in second


def test_owner_reminder_consumed_only_after_a_successful_turn(boss, paths, conversation):
    db = boss.app.state.db
    tid = conversation.new_topic("Unrelated task")["topic"]["id"]
    channel_id = channels(boss)["aidnd-product"]["id"]
    due = [topic(boss, channel_id, title="Private title")["topic"]["id"] for _ in range(4)]
    with db.connect(write=True) as conn:
        for long_topic in due:
            for _ in range(99):
                insert_message(conn, long_topic, "agent", "gpt", "Reviewer", "#888888", "Raw transcript")
    assert conversation.calls == []
    conversation.during_turn = lambda: boss.post("/api/agents/gemini/interrupt")
    _, stopped = conversation.ask(tid, "Interrupt")
    conversation.fail = True
    _, failed = conversation.ask(tid, "Fail")
    conversation.fail = False
    _, succeeded = conversation.ask(tid, "Succeed")
    for prompt in (stopped, failed, succeeded):
        assert f"hq-cli distill AIDND --topic-id {due[0]}" in prompt and "--message-count 100" in prompt
        assert prompt.count("100 条") == 3 and f"AIDND #{due[3]}（" not in prompt
        assert "Private title" not in prompt and "Raw transcript" not in prompt
    saved = db.all("SELECT topic_id, milestone FROM project_reminders ORDER BY topic_id")
    assert [tuple(row) for row in saved] == [(t, 100) for t in due[:3]]
    _, pending = conversation.ask(tid, "Follow-up")
    assert f"hq-cli distill AIDND --topic-id {due[3]}" in pending and pending.count("100 条") == 1
    _run_on_restarted_manager(paths[0], paths[0].parent / "memory", "gemini", tid, "Next")
    assert "项目沉淀提醒" not in conversation.calls[-1][1]
