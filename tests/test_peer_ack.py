import pytest

from backend.context_manager import build_topic_context
from backend.db import SCHEMA, Database, insert_message, insert_topic
from backend.forum import has_acknowledged, is_quiet_ack_content
from backend.peer_escalation import dispatch_pending_reviews, escalate_chain
from backend.runtime_manager import Assignment, Turn
from .test_api import agents, bearer, boss, channels, client, detail, hire, open_stream, paths, peer_reply, wait_for


def test_peer_ok_is_quiet_and_visible_in_the_next_prompt(boss, paths, monkeypatch):
    app = boss.app.state
    room = channels(boss)["agent-dm-gemini-gpt"]
    topic_id = open_stream(boss, room["id"])["topic"]["id"]
    with app.db.connect(write=True) as connection:
        handoff = insert_message(connection, topic_id, "agent", "gpt", "Gpt_AIDND", "#333333", "请验收。")
        unrelated = insert_message(connection, topic_id, "agent", "gpt", "Gpt_AIDND", "#333333", "另一个议题。")
        turn_id = insert_message(connection, topic_id, "agent", "gemini", "Gemini_AIDND", "#333333", "", status="streaming")
    events = []
    monkeypatch.setattr(app.hub, "publish", lambda event, payload: events.append((event, payload)))

    def unexpected(*args, **kwargs):
        raise AssertionError("A reaction must not dispatch a turn or send a notification")

    monkeypatch.setattr(app.runtime, "dispatch", unexpected)
    monkeypatch.setattr(app.notifier, "schedule", unexpected)
    headers = bearer(paths, "gemini")

    def react(emoji):
        response = boss.post("/api/agent/react", headers=headers, json={"message_id": handoff, "emoji": emoji})
        assert response.status_code == 200, response.text
        message = response.json()
        assert events == [("message.updated", message)]
        events.clear()
        return message["reactions"]

    assert react(" OK ") == [{"emoji": "👌", "count": 1, "by_boss": False, "actors": ["Gemini_AIDND"]}]
    with app.db.connect() as connection:
        assert has_acknowledged(connection, "gemini", handoff)
        assert not has_acknowledged(connection, "gemini", unrelated)
        assert not has_acknowledged(connection, "gpt", handoff)
        assert not connection.execute("SELECT 1 FROM agent_dispatch_hops").fetchone()
    assignment = Assignment(topic_id, "验收", chain_id=handoff, trigger_message_id=handoff)
    agent = dict(app.db.one("SELECT * FROM agents WHERE id='gemini'"))
    prompt = app.runtime.live_prompt(Turn(agent, assignment, turn_id, 0, "live"))
    assert f"[#{handoff}] Gpt_AIDND [表态 Gemini_AIDND 👌]" in prompt
    assert f"[#{unrelated}] Gpt_AIDND: 另一个议题。" in prompt
    assert f"来源消息 #{handoff}" in prompt
    assert "10 轮" in prompt and "hq-cli react --message-id" in prompt
    assert react("👌") == []  # Existing add/remove semantics apply across spellings.
    assert "👌" not in build_topic_context(app.db, topic_id)["recent_text"]
    assert react("ok")[0]["emoji"] == "👌"


def test_legacy_ok_spellings_merge_per_actor_and_message(paths):
    db = Database(paths[0])
    db.initialize()
    with db.connect(write=True) as connection:
        msg = connection.execute("SELECT id FROM messages ORDER BY id LIMIT 1").fetchone()["id"]
        for actor, emoji in [("gpt", "OK"), ("gpt", "ok"), ("gpt", "👌"), ("gemini", "oK"), ("gemini", "👍")]:
            connection.execute("""
                INSERT INTO message_reactions (message_id, actor_type, actor_id, actor_name, emoji, created_at)
                VALUES (?, 'agent', ?, ?, ?, 1)
            """, (msg, actor, actor, emoji))
    for _ in range(2):
        db.initialize()
        assert {(r["actor_id"], r["emoji"]) for r in db.all("SELECT actor_id, emoji FROM message_reactions")} == {
            ("gpt", "👌"), ("gemini", "👌"), ("gemini", "👍"),
        }


@pytest.mark.parametrize("master_exists", [True, False], ids=["disabled", "missing"])
def test_unavailable_agora_creates_one_fallback_without_chat_excerpts(tmp_path, master_exists):
    db = Database(tmp_path / "fallback.db")
    with db.connect(write=True) as conn:
        conn.executescript(SCHEMA)
        if master_exists:
            conn.execute("""
                INSERT INTO agents (id, name, enabled, role_title, avatar_color, provider, persona)
                VALUES ('master', 'Agora', 0, 'Ops', '#000000', 'local', '')
            """)
        conn.executemany("""
            INSERT INTO agents (id, name, role_title, avatar_color, provider, persona)
            VALUES (?, ?, 'QA', '#000000', 'local', '')
        """, [("gpt", "Gpt"), ("gemini", "Gemini")])
        channel = conn.execute("INSERT INTO channels (slug,name,kind) VALUES ('team-sync','Team','quiet_sync')").lastrowid
        topic = insert_topic(conn, channel, "Release", "agent", "gpt")
        root = insert_message(conn, topic, "agent", "gpt", "Gpt", "", "原始聊天内容")
        escalation = escalate_chain(conn, root, topic, root, "gpt", ["gemini"])
        assert escalate_chain(conn, root, topic, root, "gpt", ["gemini"]) is None
        assert conn.execute("SELECT count(*) FROM decisions").fetchone()[0] == 1
        decision = conn.execute("SELECT * FROM decisions WHERE id=?", (escalation.decision_id,)).fetchone()
        assert decision["topic_id"] == escalation.review_topic_id and decision["status"] == "pending"
        assert "总管 Agora 账号不可用" in decision["summary_md"] and f"话题 #{topic}" in decision["summary_md"]
        assert "原始聊天内容" not in decision["summary_md"]
        assert conn.execute("SELECT pending_dispatch FROM agent_dispatch_escalations").fetchone()[0] == 0


@pytest.mark.parametrize("disable", [False, True], ids=["resumes", "disabled-before-delivery"])
def test_busy_agora_review_is_delivered_or_diverted_once(boss, paths, peer_reply, disable):
    db = boss.app.state.db
    runtime = boss.app.state.runtime
    rooms = channels(boss)
    busy = open_stream(boss, rooms["dm-master"]["id"])["topic"]["id"]
    assert boss.post("/api/agents/master/steer", json={"topic_id": busy, "content": "当前工作"}).status_code == 200
    topic = open_stream(boss, rooms["agent-dm-gemini-gpt"]["id"])["topic"]["id"]
    with db.connect(write=True) as conn:
        root = insert_message(conn, topic, "agent", "gpt", "Gpt", "", "原始分歧")
        conn.execute("INSERT INTO agent_dispatch_hops (chain_id,hops) VALUES (?,10)", (root,))
    post = boss.post("/api/agent/dm", headers=bearer(paths, "gpt"), json={
        "to": "gemini", "content": "原始争论摘录", "reply_to_message_id": root,
    })
    assert post.status_code == 201
    def review():
        return db.one("""
            SELECT e.pending_dispatch, e.decision_id, m.topic_id FROM agent_dispatch_escalations e
            JOIN messages m ON m.id=e.review_message_id WHERE e.chain_id=?
        """, (root,))
    queued = review()
    assert queued["pending_dispatch"] == 1 and queued["decision_id"] is None
    assert agents(boss)["master"]["active_topic_id"] == busy
    if disable:
        assert boss.patch("/api/agents/master", json={"enabled": False}).status_code == 200
        decision_id = review()["decision_id"]
        assert decision_id is not None and review()["pending_dispatch"] == 0
        summary = db.one("SELECT summary_md FROM decisions WHERE id=?", (decision_id,))[0]
        assert f"话题 #{topic}" in summary and "原始争论摘录" not in summary
        assert boss.patch("/api/agents/master", json={"enabled": True}).status_code == 200
        assert agents(boss)["master"]["active_topic_id"] is None
    else:
        peer_reply("master", "当前工作已完成")
        wait_for(lambda: agents(boss)["master"]["active_topic_id"] == queued["topic_id"])
        assert review()["pending_dispatch"] == 0 and review()["decision_id"] is None
    boss.portal.call(dispatch_pending_reviews, runtime)
    count = db.one("SELECT count(*) FROM messages WHERE topic_id=? AND sender_type='agent'", (queued["topic_id"],))[0]
    assert count == (0 if disable else 1)


def test_inflight_post_and_early_reserved_final_share_agoras_release_budget(boss, paths, peer_reply):
    state = boss.app.state
    start = boss.post("/api/agent/post", headers=bearer(paths, "gemini"), json={
        "channel_slug": "team-sync", "content": "@gpt 请联调",
    }).json()
    topic, old = start["topic_id"], start["message"]["id"]
    final_id = state.runtime.active["gpt"].message_id
    with state.db.connect(write=True) as conn:
        conn.execute("UPDATE agent_dispatch_hops SET hops=10 WHERE chain_id=?", (old,))

    def post(sender, text):
        return boss.post("/api/agent/post", headers=bearer(paths, sender), json={
            "channel_slug": "team-sync", "topic_id": topic, "content": text,
        }).json()

    post("gpt", "@gemini 请复核")
    review = state.db.one("SELECT review_message_id FROM agent_dispatch_escalations WHERE chain_id=?", (old,))[0]
    release = post("master", "@gpt 继续联调")["message"]["id"]
    assert final_id < review < release
    sent = post("gpt", "@gpt-agora 请检查实现")
    assert state.runtime.active["gpt-agora"].assignment.chain_id == review
    peer_reply("gpt", "@gemini 请验收，@gpt-agora 已交接")
    wait_for(lambda: "gemini" in state.runtime.active)
    received = state.runtime.active["gemini"].assignment
    assert (received.chain_id, received.trigger_message_id) == (review, final_id)
    assert not state.runtime.pending.get("gpt-agora")
    assert sent["blocked_mentions"] == []
    assert dict(state.db.all("SELECT chain_id, hops FROM agent_dispatch_hops")) == {old: 10, review: 3}


def test_repeated_limit_reports_undelivered_targets_without_reopening_or_escalating_twice(boss, paths, peer_reply):
    state = boss.app.state
    start = boss.post("/api/agent/post", headers=bearer(paths, "master"), json={
        "channel_slug": "team-sync", "content": "@gpt 请联调",
    }).json()
    topic, old = start["topic_id"], start["message"]["id"]
    with state.db.connect(write=True) as conn:
        conn.execute("UPDATE agent_dispatch_hops SET hops=10 WHERE chain_id=?", (old,))
        conn.execute("UPDATE agents SET name='neon_AIDND_Vesper' WHERE id='gemini'")

    def retry():
        return boss.post("/api/agent/post", headers=bearer(paths, "gpt"), json={
            "channel_slug": "team-sync", "topic_id": topic, "content": "@Vesper 请验收",
        }).json()

    retry()
    # A ruling elsewhere, an ordinary colleague and a non-dispatching comment cannot release this topic.
    boss.post("/api/agent/post", headers=bearer(paths, "master"), json={
        "channel_slug": "team-sync", "content": "@gpt 处理其他事项",
    })
    boss.post("/api/agent/post", headers=bearer(paths, "gpt-agora"), json={
        "channel_slug": "team-sync", "topic_id": topic, "content": "@gpt 我已检查",
    })
    boss.post(f"/api/topics/{topic}/messages", json={"content": "等裁决"})
    assert retry()["blocked_mentions"] == ["Vesper"]
    peer_reply("gpt", "@Vesper 最终交付")
    wait_for(lambda: any("未唤醒" in m["content_md"] and "最终交付" in (m["reply_to"] or {}).get("snippet", "")
                         for m in detail(boss, topic)["messages"] if m["sender_type"] == "system"))
    assert "gemini" not in state.runtime.active
    assert state.db.one("SELECT hops FROM agent_dispatch_hops WHERE chain_id=?", (old,))[0] == 10
    assert state.db.one("SELECT count(*) FROM agent_dispatch_escalations")[0] == 1


def test_is_quiet_ack_content_distinguishes_trivial_acks_from_substantive_replies():
    for quiet in (
        "",
        "   \n  ",
        "👌",
        "👌。",
        "Acknowledged",
        "OK!",
        "Got it.",
        "收到",
        "收到。",
        "好的，已确认",
        "已贴 👌 安静收尾",
        "已用 👌 确认收到，无需再回复",
        "验收通过",
    ):
        assert is_quiet_ack_content(quiet) is True, quiet

    for substantive in (
        "收到 @Seraphine",
        "OK @Halcyon",
        "收到？",
        "OK?",
        "构建失败，缺少依赖",
        "已完成前端修复，请复测登录页。",
        "收到，但还有两处边界需要确认：\n- 表单校验\n- 异常兜底",
        "详见报告 [验证](/company/shared/projects/AIDND/report.md)",
        "已修复 `runtime_manager.py` 的问题",
        "这是一段超过四十八个字符的完整交付说明，详细记录了本次修改的背景、实现方案、回归测试以及下一步联调计划。",
    ):
        assert is_quiet_ack_content(substantive) is False, substantive


def test_ok_reaction_with_empty_or_trivial_reply_stays_silent(boss, paths, peer_reply):
    room = channels(boss)["team-sync"]
    trigger = boss.post("/api/agent/post", headers=bearer(paths, "gpt"), json={
        "channel_slug": room["slug"],
        "topic_title": "Quiet ack check",
        "content": "请确认收到即可。",
        "mentions": ["gemini"],
    })
    assert trigger.status_code == 201
    topic_id = trigger.json()["topic_id"]
    trigger_id = trigger.json()["message"]["id"]

    wait_for(lambda: agents(boss)["gemini"]["active_topic_id"] == topic_id)
    ack = boss.post("/api/agent/react", headers=bearer(paths, "gemini"), json={
        "message_id": trigger_id, "emoji": "👌",
    })
    assert ack.status_code == 200
    peer_reply("gemini", "")
    wait_for(lambda: agents(boss)["gemini"]["status"] == "idle")

    messages = detail(boss, topic_id)["messages"]
    assert len(messages) == 1 and messages[0]["id"] == trigger_id
    assert messages[0]["reactions"][0]["emoji"] == "👌"

    # Trivial confirmation phrase after 👌 also closes quietly without leaving noise.
    second = boss.post("/api/agent/post", headers=bearer(paths, "gpt"), json={
        "channel_slug": room["slug"],
        "topic_id": topic_id,
        "content": "第二条确认。",
        "mentions": ["gemini"],
    })
    assert second.status_code == 201
    second_id = second.json()["message"]["id"]
    wait_for(lambda: agents(boss)["gemini"]["active_topic_id"] == topic_id)
    assert boss.post("/api/agent/react", headers=bearer(paths, "gemini"), json={
        "message_id": second_id, "emoji": "OK",
    }).status_code == 200
    peer_reply("gemini", "收到，已贴 👌 安静收尾。")
    wait_for(lambda: agents(boss)["gemini"]["status"] == "idle")
    assert [m["id"] for m in detail(boss, topic_id)["messages"]] == [trigger_id, second_id]


def test_ok_reaction_with_substantive_body_or_mention_is_preserved_and_wakes_colleague(boss, paths, peer_reply):
    with boss.app.state.db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET name = 'neon_AIDND_Vesper' WHERE id = 'gemini'")
    assert hire(boss, id="opus-aidnd", name="opus_AIDND_Seraphine", role_title="QA", provider="local").status_code == 201

    room = channels(boss)["team-sync"]
    trigger = boss.post("/api/agent/post", headers=bearer(paths, "gpt"), json={
        "channel_slug": room["slug"],
        "topic_title": "Vesper to Seraphine handoff",
        "content": "请 Vesper 完成后交接给 Seraphine。",
        "mentions": ["gemini"],
    })
    assert trigger.status_code == 201
    topic_id = trigger.json()["topic_id"]
    trigger_id = trigger.json()["message"]["id"]

    # Vesper reacts 👌 to acknowledge receipt, then writes a full handoff mentioning @Seraphine.
    wait_for(lambda: agents(boss)["gemini"]["active_topic_id"] == topic_id)
    assert boss.post("/api/agent/react", headers=bearer(paths, "gemini"), json={
        "message_id": trigger_id, "emoji": "👌",
    }).status_code == 200
    handoff_body = (
        "已完成全部前端与接口联调，关键验证项如下：\n"
        "- 全量单测通过\n"
        "- 实机回归无报错\n\n"
        "请 @Seraphine 接力进行下一阶段验收！"
    )
    peer_reply("gemini", handoff_body)

    # Vesper's message must be preserved (NOT swallowed) and Seraphine must be woken up immediately.
    wait_for(lambda: agents(boss)["gemini"]["status"] == "idle")
    wait_for(lambda: agents(boss)["opus-aidnd"]["active_topic_id"] == topic_id)

    messages = detail(boss, topic_id)["messages"]
    source_msg = next(m for m in messages if m["id"] == trigger_id)
    assert source_msg["reactions"][0]["emoji"] == "👌"
    vesper_msg = next(m for m in messages if m["sender_id"] == "gemini")
    assert vesper_msg["status"] == "done"
    assert "@Seraphine" in vesper_msg["content_md"] and "全量单测通过" in vesper_msg["content_md"]

    # Short mention reply even after 👌 must also be preserved and wake downstream.
    peer_reply("opus-aidnd", "收到，我来接手验收。")
    wait_for(lambda: agents(boss)["opus-aidnd"]["status"] == "idle")
    second_trigger = boss.post("/api/agent/post", headers=bearer(paths, "gpt"), json={
        "channel_slug": room["slug"],
        "topic_id": topic_id,
        "content": "再确认一次短交接。",
        "mentions": ["gemini"],
    }).json()["message"]["id"]
    wait_for(lambda: agents(boss)["gemini"]["active_topic_id"] == topic_id)
    assert boss.post("/api/agent/react", headers=bearer(paths, "gemini"), json={
        "message_id": second_trigger, "emoji": "👌",
    }).status_code == 200
    peer_reply("gemini", "收到 @Seraphine")
    wait_for(lambda: agents(boss)["opus-aidnd"]["active_topic_id"] == topic_id)
    assert any(m["sender_id"] == "gemini" and m["content_md"] == "收到 @Seraphine"
               for m in detail(boss, topic_id)["messages"])
    peer_reply("opus-aidnd", "已收到")
    wait_for(lambda: agents(boss)["opus-aidnd"]["status"] == "idle")
