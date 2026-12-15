"""The SQLite revision is authoritative, including when shared files are stale."""
import json
import os
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from backend.app import create_app
from backend.db import insert_message, insert_topic
from backend.project_exports import restore_exports
from backend.projects import acknowledge_reminders, project_context
from .test_api import bearer, boss, channels, client, hire, paths, serve_test_app, token_for

MASTER = "/api/projects/AIDND"
OWNER = "/api/agent/projects/AIDND"


def add_topic(db, count, slug="aidnd-product"):
    with db.connect(write=True) as conn:
        channel = conn.execute("SELECT id FROM channels WHERE slug=?", (slug,)).fetchone()[0]
        tid = insert_topic(conn, channel, "项目阶段", "boss", "1")
        for _ in range(count):
            insert_message(conn, tid, "agent", "gpt", "GPT", "#124", "已完成")
    return tid


def test_affiliations_prefill_only_once_and_explicit_assignment_wins(boss):
    state = boss.app.state
    db = state.db
    assert hire(boss, name="astra_AIDND_Meridian").status_code == 201
    projects = boss.get("/api/projects").json()
    assert {p["key"]: p["owner_agent_id"] for p in projects["projects"]} == {"Agora": "master", "AIDND": "gemini"}
    assert [c["slug"] for c in projects["channels"]] == ["aidnd-product"]
    assert {"agent_id": "reviewer", "project_key": "AIDND", "is_primary": 1} in projects["members"]
    assert boss.put("/api/projects/_projects", json={"owner_agent_id": None}).status_code == 422
    assert boss.put(MASTER, json={"owner_agent_id": "master"}).status_code == 422
    assert boss.delete(MASTER + "/members/gemini").status_code == 409
    assert boss.put(MASTER, json={"owner_agent_id": "gpt"}).is_success
    assert boss.put("/api/projects/Agora/members/reviewer", json={"is_primary": True}).is_success
    memories = boss.get("/api/agents/reviewer/memory").json()["projects"]
    assert [m["project_key"] for m in memories] == ["Agora", "AIDND"]
    with pytest.raises(sqlite3.IntegrityError), db.connect(write=True) as conn:
        conn.execute("UPDATE project_members SET is_primary=1 WHERE agent_id='reviewer'")
    tid = add_topic(db, 1)
    assert project_context(db, "reviewer", tid)["project_key"] == "AIDND"
    assert project_context(db, "master", tid)["project_key"] is None
    assert boss.delete(MASTER + "/members/reviewer").is_success
    assert project_context(db, "reviewer", tid)["scope"] == "!AIDND"
    channel = channels(boss)["aidnd-product"]["id"]
    with db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET status='working', active_topic_id=? WHERE id='gpt'", (tid,))
    assert boss.put(f"/api/channels/{channel}/project", json={"project_key": None}).status_code == 409
    with db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET status='idle', active_topic_id=NULL WHERE id='gpt'")
    assert boss.put(f"/api/channels/{channel}/project", json={"project_key": None}).is_success
    db.initialize()
    assert project_context(db, "reviewer", tid)["project_key"] == "Agora"
    assert not db.one("SELECT 1 FROM project_members WHERE agent_id='reviewer' AND project_key='AIDND'")
    assert db.one("SELECT owner_agent_id FROM projects WHERE key='AIDND'")[0] == "gpt"
    assert not db.all("PRAGMA foreign_key_check")


def test_revoke_clears_native_and_cached_provider_threads_and_blocks_busy(boss):
    state = boss.app.state
    member = MASTER + "/members/master"
    assert boss.put(member, json={"is_primary": False}).is_success
    state.runtime.prompt_checkpoints["master"] = object()
    with state.db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET session_id='active',status='working' WHERE id='master'")
        conn.execute("INSERT INTO settings VALUES ('master_session_hermes','cached')")
        conn.execute("""
            INSERT INTO agent_prompt_checkpoints SELECT 'master','agy','active',id,'{}','',0,0,0,0 FROM topics LIMIT 1
        """)
    assert boss.delete(member).status_code == 409
    with state.db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET status='idle' WHERE id='master'")
    assert boss.delete(member).is_success
    assert state.db.one("SELECT session_id FROM agents WHERE id='master'")[0] == ""
    assert not state.db.one("SELECT 1 FROM settings WHERE key='master_session_hermes'")
    assert not state.db.one("SELECT 1 FROM agent_prompt_checkpoints WHERE agent_id='master'")
    assert "master" not in state.runtime.prompt_checkpoints


def test_owner_only_cas_history_and_shared_copy_failure(boss, paths):
    owner, member, other = (bearer(paths, name) for name in ("gemini", "gpt", "master"))
    post = OWNER + "/memory"
    initial = {"base_revision": 0, "content": "契约" * 2000}
    assert boss.post(post, json=initial).status_code == 401
    assert boss.post(post, headers=other, json=initial).status_code == 403
    assert boss.get(post, headers=other).status_code == 403
    assert boss.patch("/api/agents/gpt", json={"can_submit_decision": True}).is_success
    assert boss.post(post, headers=member, json=initial).status_code == 403
    assert boss.post(post, headers=owner, json={**initial, "author_id": "master"}).status_code == 422
    first = boss.post(post, headers=owner, json=initial).json()
    assert first["revision"] == 1 and first["author_id"] == "gemini"
    assert first["exported"] and not first["over_soft_limit"]
    export = boss.app.state.memory.root / "_projects/AIDND/PROJECT_MEMORY.md"
    assert export.read_text() == initial["content"]
    assert boss.get(post, headers=member).json()["content"] == initial["content"]
    assert boss.put(MASTER + "/memory", json=initial).status_code == 409
    for bad in ["", "    ", "x\0y", "🪐" * 6001]:
        assert boss.post(post, headers=owner, json={"base_revision": 1, "content": bad}).status_code == 422
    assert export.read_text() == initial["content"]
    export.unlink()
    export.parent.rmdir()
    outside = paths[0].parent / "outside"
    outside.mkdir()
    export.parent.symlink_to(outside)
    next_body = {"base_revision": 1, "content": "🪐" * 6000}
    saved = boss.put(MASTER + "/memory", json=next_body).json()
    assert saved["over_soft_limit"] and not saved["exported"] and saved["author_type"] == "boss" and saved["author_id"] == "1"
    assert not list(outside.iterdir())
    assert boss.get(post, headers=owner).json()["content"] == next_body["content"]
    assert boss.get(post + "?revision=1", headers=owner).json()["content"] == initial["content"]
    export.parent.unlink()
    restore_exports(boss.app.state.db, boss.app.state.memory.root)
    assert export.read_text() == next_body["content"]
    assert boss.patch("/api/agents/gemini", json={"enabled": False}).is_success
    assert boss.post(post, headers=owner, json={"base_revision": 2, "content": "不可写"}).status_code == 401
    assert boss.post(post, headers=member, json={"base_revision": 2, "content": "不可写"}).status_code == 403


def test_concurrent_publish_has_one_winner_and_no_lost_revision(boss, paths):
    def publish(i):
        payload = {"content": f"draft {i}", "base_revision": 0}
        if i:
            return boss.put(MASTER + "/memory", json=payload)
        return boss.post(OWNER + "/memory", headers=bearer(paths, "gemini"), json=payload)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(publish, [0, 1]))
    assert sorted(r.status_code for r in results) == [200, 409]
    winner = next(r.json()["content"] for r in results if r.is_success)
    assert boss.get(MASTER + "/memory").json()["content"] == winner
    assert (boss.app.state.memory.root / "_projects/AIDND/PROJECT_MEMORY.md").read_text() == winner


def test_only_open_bound_public_completed_messages_and_one_milestone_per_backlog(boss, paths):
    state, headers = boss.app.state, bearer(paths, "gemini")
    db = state.db
    tid = add_topic(db, 99)
    closed = add_topic(db, 101)
    archived = add_topic(db, 101)
    other = add_topic(db, 101, "infra-ops")
    quiet = add_topic(db, 101, "team-sync")
    with db.connect(write=True) as conn:
        conn.execute("UPDATE topics SET status='resolved' WHERE id=?", (closed,))
        conn.execute("UPDATE topics SET status='archived' WHERE id=?", (archived,))
        conn.execute("UPDATE channels SET project_key='AIDND' WHERE slug='team-sync'")
        for kind, status in (("system", "done"), ("agent", "interrupted"), ("agent", "streaming"), ("agent", "error")):
            insert_message(conn, tid, kind, "gpt", "Test", "#124", "跳过", status=status)
    assert not project_context(db, "gemini", tid)["reminders"]
    for invalid in (closed, archived, other, quiet):
        assert boss.post(OWNER + "/distill", headers=headers, json={
            "topic_id": invalid, "base_revision": 0, "content": "拒绝",
        }).status_code == 422
    with db.connect(write=True) as conn:
        for _ in range(160):
            insert_message(conn, tid, "boss", "1", "Master", "#124", "批准")
    assert not project_context(db, "gpt", tid)["reminders"]
    reminder, = project_context(db, "gemini", tid)["reminders"]
    assert (reminder["topic_id"], reminder["milestone"], reminder["message_count"]) == (tid, 180, 259)
    with db.connect(write=True) as conn:
        acknowledge_reminders(conn, "gemini", [reminder])
    db.initialize()
    assert not project_context(db, "gemini", tid)["reminders"]
    assert boss.get(OWNER + "/memory", headers=headers).json()["reminders"] == [reminder]
    with db.connect(write=True) as conn:
        insert_message(conn, tid, "agent", "gpt", "GPT", "#124", "新增")
    assert project_context(db, "gemini", tid)["reminders"][0]["milestone"] == 260
    request = {"topic_id": tid, "base_revision": 0, "content": "当前目标 / 已生效决策 / 待定事项"}
    assert boss.post(OWNER + "/distill", headers=headers, json={
        **request, "through_message_id": reminder["through_message_id"],
    }).status_code == 409
    assert boss.post(OWNER + "/distill", headers=bearer(paths, "gpt"), json=request).status_code == 403
    result = boss.post(OWNER + "/distill", headers=headers, json=request).json()
    assert result["review"]["message_count"] == 260 and not result["reminders"]
    assert result["source"]["topic_id"] == tid
    assert result["source"]["through_message_id"] == result["review"]["through_message_id"]
    assert not project_context(db, "gemini", tid)["reminders"]
    assert db.one("SELECT status FROM topics WHERE id=?", (tid,))[0] == "open"
    assert db.one("SELECT count(*) FROM messages WHERE topic_id=?", (tid,))[0] == 264
    assert not state.runtime.active and not state.runtime.pending


def test_owner_cli_review_no_change_and_conflicts(paths):
    app = create_app(frontend_dist=paths[2])
    script = Path(__file__).resolve().parents[1] / "cli/hq-cli"
    with serve_test_app(app) as base:
        tid = add_topic(app.state.db, 100)
        env = {**os.environ, "AGORA_API_URL": base, "AGORA_AGENT_TOKEN": token_for(paths, "gemini")}

        def run(*args, text=None, success=True):
            reply = subprocess.run([script, *args], input=text, env=env, text=True, capture_output=True, timeout=10)
            if not success:
                assert reply.returncode != 0
                return reply.stderr
            assert reply.returncode == 0, reply.stderr
            return json.loads(reply.stdout)

        get = ("project-memory", "AIDND")
        review = ("distill", "AIDND", "--topic-id", str(tid), "--base-revision")
        assert run(*get)["revision"] == 0
        assert "409" in run(*review, "0", "--unchanged", success=False)
        assert run(*get, "--base-revision", "0", "--content", "-", text="第一版")["revision"] == 1
        assert "v1" in run(*get, "--base-revision", "0", "--content", "草稿", success=False)
        for _ in range(2):
            res = run(*review, "1", "--unchanged", "--message-count", "100")
            assert not res["reminders"] and res["revision"] == 1 and res["review"]["unchanged"]
        assert app.state.db.one("SELECT count(*) FROM project_distillations")[0] == 1
        assert run(*review, "1", "--content", "-", text="第二版")["revision"] == 2
        assert run(*get, "--revision", "1")["content"] == "第一版"
