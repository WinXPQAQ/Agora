"""A reviewed topic continues exactly once, without dispatching a turn."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.db import insert_decision, insert_message
from .test_api import bearer, boss, client, paths, peer_reply, wait_for
from .test_projects import MASTER, OWNER, add_topic


def distill(boss, topic_id, revision=0):
    change = {"unchanged": True} if revision else {"content": "第一阶段结论"}
    result = boss.post(MASTER + "/distill", json={
        "base_revision": revision, "topic_id": topic_id, **change,
    })
    assert result.status_code == 200, result.text
    return result.json()["review"]


@pytest.fixture
def ready(boss):
    topic_id = add_topic(boss.app.state.db, 2)
    distill(boss, topic_id)
    return {"topic_id": topic_id, "title": "第二阶段"}


def conflict(boss, body, reason):
    response = boss.post(MASTER + "/rollover", json=body)
    assert response.status_code == 409 and reason in response.json()["detail"], response.text
    db = boss.app.state.db
    assert not db.one("SELECT 1 FROM topics WHERE continued_from_topic_id IS NOT NULL OR continued_to_topic_id IS NOT NULL")


def test_rollover_authorization_also_applies_to_retry(boss, paths, ready):
    owner, member, other = (bearer(paths, uid) for uid in ("gemini", "gpt", "master"))
    url = OWNER + "/rollover"
    assert boss.post(url, json=ready).status_code == 401
    assert boss.post(url, headers=other, json=ready).status_code == 403
    assert boss.patch("/api/agents/gpt", json={"can_submit_decision": True}).is_success
    assert boss.post(url, headers=member, json=ready).status_code == 403
    for invalid in ({"owner_agent_id": "gemini"}, {"topic_id": True}, {"topic_id": 1 << 63},
                    {"title": "    "}, {"title": "a\0b"}, {"title": "字" * 301}):
        assert boss.post(url, headers=owner, json={**ready, **invalid}).status_code == 422
    created = boss.post(url, headers=owner, json=ready).json()
    assert created["created"] and created["new_topic"]["created_by_type"] == "agent"
    assert created["new_topic"]["created_by_id"] == "gemini"
    assert boss.put(MASTER, json={"owner_agent_id": "gpt"}).is_success
    assert boss.post(url, headers=owner, json=ready).status_code == 403
    assert boss.post(url, headers=member, json=ready).json() == {**created, "created": False}
    assert boss.patch("/api/agents/gpt", json={"enabled": False}).is_success
    assert boss.post(url, headers=member, json=ready).status_code == 401
    assert boss.post(MASTER + "/rollover", json=ready).json()["created"] is False


def test_only_open_public_topic_in_this_active_project(boss, ready):
    db = boss.app.state.db
    for slug in ("infra-ops", "team-sync", "hq-general", "dm-master"):
        topic_id = add_topic(db, 1, slug)
        if slug != "infra-ops":
            with db.connect(write=True) as conn:
                conn.execute("UPDATE channels SET project_key='AIDND' WHERE slug=?", (slug,))
        conflict(boss, {**ready, "topic_id": topic_id}, "公开频道")
    assert boss.post("/api/projects/Agora/rollover", json=ready).status_code == 409
    for status in ("resolved", "archived"):
        assert boss.patch(f"/api/topics/{ready['topic_id']}", json={"status": status}).is_success
        conflict(boss, ready, "开放话题")
    with db.connect(write=True) as conn:
        conn.execute("UPDATE topics SET status='open' WHERE id=?", (ready["topic_id"],))
        conn.execute("UPDATE channels SET archived=1 WHERE slug='aidnd-product'")
    conflict(boss, ready, "未归档")


def test_owner_cannot_roll_over_own_turn_or_queued_assignment(boss, paths, peer_reply, ready):
    runtime = boss.app.state.runtime
    tid = ready["topic_id"]
    elsewhere = add_topic(boss.app.state.db, 1)
    assert boss.portal.call(runtime.dispatch, "gemini", elsewhere, "占用") == "started"
    assert boss.portal.call(runtime.dispatch, "gemini", tid, "下一步") == "queued"
    conflict(boss, ready, "排队")
    peer_reply("gemini", "其他任务已完成")
    wait_for(lambda: boss.portal.call(lambda: runtime.active["gemini"].topic_id == tid))
    response = boss.post(OWNER + "/rollover", headers=bearer(paths, "gemini"), json=ready)
    assert response.status_code == 409 and "运行" in response.json()["detail"]
    peer_reply("gemini", "原话题新结论")
    wait_for(lambda: boss.portal.call(lambda: "gemini" not in runtime.active))
    conflict(boss, ready, "重新执行 distill")
    distill(boss, tid, 1)
    assert boss.post(MASTER + "/rollover", json=ready).json()["created"]


def test_retiring_and_persisted_running_turns_block_rollover(boss, ready):
    state, tid = boss.app.state, ready["topic_id"]
    boss.portal.call(state.runtime.retiring.update, {"gpt": SimpleNamespace(topic_id=tid)})
    try:
        conflict(boss, ready, "收尾")
    finally:
        boss.portal.call(state.runtime.retiring.clear)
    with state.db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET status='working', active_topic_id=? WHERE id='gpt'", (tid,))
    conflict(boss, ready, "运行")


def test_repair_waiting_for_redispatch_only_blocks_its_destination(boss, ready):
    assert boss.post("/api/system/pause", json={"paused": True}).is_success
    db, tid = boss.app.state.db, ready["topic_id"]
    other = add_topic(db, 1)
    with db.connect(write=True) as conn:
        source = insert_message(conn, other, "agent", "gpt", "GPT", "#111", "故障", status="error")
        target = insert_message(conn, tid, "system", "system", "Agora", "#222", "待恢复的派单")
        conn.execute("""
            INSERT INTO incidents(id,agent_id,error_summary,assigned_to,created_at,last_failed_at,run_mode,
                                  source_message_id,repair_message_id)
            VALUES ('repair','gpt','错误','gpt-agora',1,1,'sandbox',?,?)
        """, (source, target))
    conflict(boss, ready, "排队")
    distill(boss, other, 1)
    assert boss.post(MASTER + "/rollover", json={**ready, "topic_id": other}).json()["created"]


def test_pending_decision_blocks_without_mutating_history(boss, ready):
    db = boss.app.state.db
    with db.connect(write=True) as conn:
        decision = insert_decision(conn, ready["topic_id"], "gemini", "需要拍板", "", [], "")
    conflict(boss, ready, f"拍板 #{decision}")
    assert db.one("SELECT status FROM decisions WHERE id=?", (decision,))[0] == "pending"
    assert db.one("SELECT count(*) FROM messages WHERE topic_id=?", (ready["topic_id"],))[0] == 2
    with db.connect(write=True) as conn:
        conn.execute("UPDATE decisions SET status='approved' WHERE id=?", (decision,))
    assert boss.post(MASTER + "/rollover", json=ready).json()["created"]


def test_distill_covers_both_count_and_latest_id_even_for_out_of_order_completion(boss):
    db = boss.app.state.db
    tid = add_topic(db, 1)
    body = {"topic_id": tid, "title": "新阶段"}
    conflict(boss, body, "尚未沉淀")
    with db.connect(write=True) as conn:
        late = insert_message(conn, tid, "agent", "gemini", "Gemini", "#111", "未完", status="streaming")
        latest = insert_message(conn, tid, "boss", "1", "Master", "#222", "后发")
    assert distill(boss, tid)["through_message_id"] == latest
    conflict(boss, body, "流式")
    with db.connect(write=True) as conn:
        conn.execute("UPDATE messages SET status='done', completed_at=created_at+1 WHERE id=?", (late,))
    conflict(boss, body, "重新执行 distill")  # Same maximum ID, increased count.
    assert distill(boss, tid, 1)["message_count"] == 3
    with db.connect(write=True) as conn:
        conn.execute("DELETE FROM messages WHERE id=?", (late,))
        insert_message(conn, tid, "boss", "1", "Master", "#222", "更新")
    conflict(boss, body, "重新执行 distill")  # Same count, different maximum ID.


def test_rollover_commits_before_broadcast_preserves_history_and_does_not_wake(boss, ready, monkeypatch):
    state, tid = boss.app.state, ready["topic_id"]
    db = state.db
    before = boss.get(f"/api/topics/{tid}/messages").json()["messages"]
    assert boss.put(MASTER + "/memory", json={"base_revision": 1, "content": "另一话题更新了项目总纲"}).is_success
    events = []
    dispatch, notify = Mock(), Mock()
    monkeypatch.setattr(state.runtime, "dispatch", dispatch)
    monkeypatch.setattr(state.notifier, "schedule", notify)

    def record(kind, payload):
        # Verify both posts are already visible to a different connection on the first event.
        if not events:
            assert db.one("""
                SELECT count(*) FROM messages m JOIN topics t ON m.topic_id=t.id
                WHERE (t.id=? OR t.continued_from_topic_id=?) AND m.sender_type='system'
            """, (tid, tid))[0] == 2
        events.append((kind, payload))

    monkeypatch.setattr(state.hub, "publish", record)
    reply = boss.post(MASTER + "/rollover", json=ready).json()
    old, new = reply["old_topic"], reply["new_topic"]
    assert reply["created"] and new["created_by_type"] == "boss" and new["created_by_id"] == "1"
    assert old["channel_id"] == new["channel_id"] and new["title"] == ready["title"]
    assert old["status"] == "resolved" and new["status"] == "open"
    assert old["continued_to_topic_id"] == new["id"] and new["continued_from_topic_id"] == tid
    history = boss.get(f"/api/topics/{tid}/messages").json()["messages"]
    assert history[:-1] == before and f"#{new['id']}" in history[-1]["content_md"]
    opening, = boss.get(f"/api/topics/{new['id']}/messages").json()["messages"]
    assert opening["sender_type"] == history[-1]["sender_type"] == "system"
    for snippet in (f"#{tid}", "PROJECT_MEMORY revision 2", f"/#/topic/{tid}"):
        assert snippet in opening["content_md"]
    assert boss.post(MASTER + "/rollover", json=ready).json() == {**reply, "created": False}
    assert events == [("message.created", history[-1]), ("topic.updated", old),
                      ("topic.created", new), ("message.created", opening)]
    dispatch.assert_not_called()
    notify.assert_not_called()


def test_second_post_failure_rolls_everything_back(boss, ready, monkeypatch):
    db, tid = boss.app.state.db, ready["topic_id"]
    publish = Mock()
    monkeypatch.setattr(boss.app.state.hub, "publish", publish)
    with db.connect(write=True) as conn:
        conn.execute("""
            CREATE TRIGGER fail_opening BEFORE INSERT ON messages
            WHEN EXISTS(SELECT 1 FROM topics WHERE id=NEW.topic_id AND continued_from_topic_id IS NOT NULL)
            BEGIN SELECT RAISE(ABORT, 'opening failed'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="opening failed"):
        boss.post(MASTER + "/rollover", json=ready)
    assert tuple(db.one("SELECT status,continued_to_topic_id FROM topics WHERE id=?", (tid,))) == ("open", None)
    assert not db.one("SELECT 1 FROM topics WHERE continued_from_topic_id=? OR title=?", (tid, ready["title"]))
    assert db.one("SELECT count(*) FROM messages WHERE topic_id=?", (tid,))[0] == 2
    publish.assert_not_called()


def test_concurrent_master_owner_and_later_retry_return_the_same_successor(boss, paths, ready):
    headers = bearer(paths, "gemini")

    def rollover(i):
        path = MASTER if i % 2 else OWNER
        response = boss.post(path + "/rollover", headers={} if i % 2 else headers,
                             json={**ready, "title": f"阶段 {i}"})
        assert response.is_success, response.text
        return response.json()

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(rollover, range(6)))
    assert sum(r["created"] for r in results) == 1
    assert len({r["new_topic"]["id"] for r in results}) == 1
    assert len({r["new_topic"]["title"] for r in results}) == 1
    db = boss.app.state.db
    db.initialize()
    assert not rollover(7)["created"]
    assert db.one("SELECT count(*) FROM topics WHERE continued_from_topic_id=?", (ready["topic_id"],))[0] == 1
    assert db.one("SELECT count(*) FROM messages WHERE topic_id=?", (ready["topic_id"],))[0] == 3
    assert db.one("SELECT count(*) FROM messages WHERE topic_id=?", (results[0]["new_topic"]["id"],))[0] == 1
