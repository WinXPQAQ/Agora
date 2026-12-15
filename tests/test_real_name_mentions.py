from backend.agent_names import agent_display_name
from backend.context_manager import agent_instructions, render_message
from backend.forum import inline_mentions
from .test_api import agents, bearer, boss, channels, client, detail, hire, paths, peer_reply, receive_until, topic, wait_for


def test_agent_display_name_extraction_rules():
    assert agent_display_name("neon_AIDND_Vesper", "gemini") == "Vesper"
    assert agent_display_name("sol_AIDND_Cinderrook", "gpt") == "Cinderrook"
    assert agent_display_name("opus_AIDND_Seraphine", "opus-aidnd") == "Seraphine"
    assert agent_display_name("neon_Agora_Halcyon", "halcyon") == "Halcyon"
    assert agent_display_name("sol_AIDND_松柏", "songbai") == "松柏"
    assert agent_display_name("Agora", "master") == "Agora"
    assert agent_display_name("GPT_Agora", "gpt-agora") == "GPT_Agora"
    assert agent_display_name("Gpt_AIDND", "gpt") == "Gpt_AIDND"
    assert agent_display_name("Legacy", "legacy") == "Legacy"


def test_inline_mentions_matches_real_names_legacy_and_rejects_substrings():
    roster = [
        {"id": "master", "name": "Agora"},
        {"id": "gpt-agora", "name": "GPT_Agora"},
        {"id": "gemini", "name": "neon_AIDND_Vesper"},
        {"id": "gpt", "name": "sol_AIDND_Cinderrook"},
        {"id": "opus-aidnd", "name": "opus_AIDND_Seraphine"},
        {"id": "halcyon", "name": "neon_Agora_Halcyon"},
    ]
    assert inline_mentions("请 @Vesper 看一下", roster) == ["gemini"]
    assert inline_mentions("请 @vesper 看一下", roster) == ["gemini"]
    assert inline_mentions("@Seraphine，请核对接口，然后交 @Halcyon。", roster) == ["opus-aidnd", "halcyon"]
    assert inline_mentions("旧写法 @neon_AIDND_Vesper 和 @gemini 依然有效", roster) == ["gemini"]
    assert inline_mentions("@GPT_Agora 请协助", roster) == ["gpt-agora"]
    # Substring and email safety
    assert inline_mentions("@Ves @Vesper2 mail@Vesper.com @Hal", roster) == []


def disable_seraphine(boss):
    assert hire(boss, id="opus-aidnd", name="opus_AIDND_Seraphine").status_code == 201
    assert boss.patch("/api/agents/opus-aidnd", json={"enabled": False}).is_success


def test_offline_roster_uses_display_names_and_clears_on_return(boss):
    db = boss.app.state.db
    assert "当前已下线" not in agent_instructions(db, "gpt")
    disable_seraphine(boss)
    instructions = agent_instructions(db, "gpt")
    assert "当前已下线/不可用（勿派活或 @ 唤醒）：Seraphine。" in instructions
    assert "@Seraphine" not in instructions and "opus_AIDND_" not in instructions
    assert boss.patch("/api/agents/opus-aidnd", json={"enabled": True}).is_success
    restored = agent_instructions(db, "gpt")
    assert "@Seraphine" in restored and "当前已下线" not in restored


def test_post_reports_offline_mentions_without_spending_hops(boss, paths, monkeypatch):
    disable_seraphine(boss)
    state = boss.app.state
    calls = []
    monkeypatch.setattr(state.runtime, "dispatch", lambda target, *args, **kwargs: calls.append(target))

    def post(content, *mentions):
        response = boss.post("/api/agent/post", headers=bearer(paths, "master"), json={
            "channel_slug": "team-sync", "content": content, "mentions": mentions,
        })
        assert response.status_code == 201
        return response.json()

    sent = post("请找@Seraphine、@opus_AIDND_Seraphine 或 @opus-aidnd")
    assert sent["unavailable_mentions"] == ["Seraphine"]
    assert len(detail(boss, sent["topic_id"])["messages"]) == 1
    assert post("> @Seraphine\nmail@Seraphine.com @Unknown")["unavailable_mentions"] == []
    assert post("请验收", "@seraphine", "opus-aidnd")["unavailable_mentions"] == ["Seraphine"]
    assert not calls and not state.db.all("SELECT * FROM agent_dispatch_hops")
    assert post("@Seraphine @gpt @gemini", "gpt")["unavailable_mentions"] == ["Seraphine"]
    assert calls == ["gpt"]
    assert [r["target_id"] for r in state.db.all("SELECT target_id FROM agent_dispatch_handoffs")] == ["gpt"]
    assert boss.post("/api/system/pause", json={"paused": True}).is_success
    assert post("@Seraphine @gpt")["unavailable_mentions"] == ["Seraphine"]
    assert calls == ["gpt"]


def test_final_reply_only_notifies_for_offline_only_mentions(boss, paths, peer_reply):
    disable_seraphine(boss)
    with boss.websocket_connect("ws://localhost/ws") as socket:
        first = boss.post("/api/agent/post", headers=bearer(paths, "master"), json={
            "channel_slug": "team-sync", "content": "@gpt 请核对",
        }).json()
        assert first["unavailable_mentions"] == []
        tid = first["topic_id"]
        peer_reply("gpt", "> @gemini\n请@Seraphine 和 @opus-aidnd 复核。")
        wait_for(lambda: agents(boss)["gpt"]["status"] == "idle")
        messages = detail(boss, tid)["messages"]
        assert [m["sender_id"] for m in messages] == ["master", "gpt", "system"]
        notice = messages[-1]
        assert notice["content_md"] == "系统提示：Seraphine 当前已下线，未触发唤醒。"
        assert receive_until(socket, "message.created", lambda m: m["sender_type"] == "system") == notice
    assert boss.app.state.db.one("SELECT hops FROM agent_dispatch_hops")[0] == 1

    mixed = boss.post("/api/agent/post", headers=bearer(paths, "master"), json={
        "channel_slug": "team-sync", "content": "@gpt 继续",
    }).json()
    peer_reply("gpt", "@Seraphine @gemini 请核对")
    wait_for(lambda: agents(boss)["gemini"]["active_topic_id"] == mixed["topic_id"])
    peer_reply("gemini", "> @Seraphine\n已确认。")
    wait_for(lambda: agents(boss)["gemini"]["status"] == "idle")
    assert [m["sender_id"] for m in detail(boss, mixed["topic_id"])["messages"]] == ["master", "gpt", "gemini"]


def test_dm_distinguishes_disabled_agent_from_missing_agent(boss, paths):
    disable_seraphine(boss)
    original_channels = set(channels(boss))
    for target in ("opus-aidnd", "@seraphine", "opus_AIDND_Seraphine", "unknown"):
        response = boss.post("/api/agent/dm", headers=bearer(paths, "master"),
                             json={"to": target, "content": "请核对"})
        assert response.status_code == 404
        expected = "Agent not found" if target == "unknown" else "Agent Seraphine is currently offline/disabled"
        assert response.json()["detail"] == expected
    assert set(channels(boss)) == original_channels


def test_real_name_mentions_wakeup_and_system_messages(boss, paths):
    # Rename gemini to 3-segment name and hire Seraphine & Halcyon
    with boss.app.state.db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET name = 'neon_AIDND_Vesper' WHERE id = 'gemini'")
    assert hire(boss, id="opus-aidnd", name="opus_AIDND_Seraphine", role_title="QA", provider="local").status_code == 201
    assert hire(boss, id="halcyon", name="neon_HQ_Halcyon", role_title="Fullstack", provider="local").status_code == 201

    roster = agents(boss)
    assert roster["gemini"]["display_name"] == "Vesper"
    assert roster["opus-aidnd"]["display_name"] == "Seraphine"
    assert roster["halcyon"]["display_name"] == "Halcyon"
    assert roster["master"]["display_name"] == "Agora"
    assert roster["gpt-agora"]["display_name"] == "GPT_Agora"

    # DM channel for newly hired Halcyon uses real display name
    ch_map = channels(boss)
    halcyon_dm = next(c for c in ch_map.values() if c["kind"] == "dm" and c["dm_agent_id"] == "halcyon")
    assert halcyon_dm["name"] == "Halcyon"
    assert halcyon_dm["description"] == "与 Halcyon 的私聊"

    # Boss posts @Vesper, @Seraphine, @Halcyon in quiet sync channel -> all 3 wake up and reply with real sender_name
    sync_id = ch_map["team-sync"]["id"]
    created = topic(boss, sync_id, title="Real Name Mention", content="请 @vesper @Seraphine @Halcyon 核对")
    topic_id = created["topic"]["id"]
    wait_for(lambda: {
        m["sender_id"] for m in detail(boss, topic_id)["messages"]
        if m["sender_type"] == "agent" and m["status"] == "done"
    } >= {"gemini", "opus-aidnd", "halcyon"})
    msgs = detail(boss, topic_id)["messages"]
    agent_senders = {m["sender_id"]: m["sender_name"] for m in msgs if m["sender_type"] == "agent"}
    assert agent_senders["gemini"] == "Vesper"
    assert agent_senders["opus-aidnd"] == "Seraphine"
    assert agent_senders["halcyon"] == "Halcyon"

    # Backward compatible @neon_AIDND_Vesper and @gemini still trigger wakeup
    before_count = len([m for m in msgs if m["sender_id"] == "gemini"])
    assert boss.post(f"/api/topics/{topic_id}/messages", json={"content": "@neon_AIDND_Vesper 兼容测试"}).status_code == 201
    wait_for(lambda: len([m for m in detail(boss, topic_id)["messages"]
                          if m["sender_id"] == "gemini" and m["status"] == "done"]) == before_count + 1)

    # Peer agent post + reaction + peer DM using real display names
    peer_dm = boss.post(
        "/api/agent/dm",
        headers=bearer(paths, "halcyon"),
        json={"to": "Agora", "content": "向 Agora 汇报进度"},
    )
    assert peer_dm.status_code == 201, peer_dm.text
    dm_topic = peer_dm.json()["topic"]
    dm_msg = peer_dm.json()["message"]
    assert dm_msg["sender_name"] == "Halcyon"
    assert dm_topic["title"] == "Halcyon ↔ Agora"

    # Agent reaction stores real display name
    react = boss.post("/api/agent/react", headers=bearer(paths, "halcyon"), json={
        "message_id": created["message"]["id"], "emoji": "OK",
    })
    assert react.status_code == 200
    assert react.json()["reactions"][0]["actors"] == ["Halcyon"]

    # Defer message uses real display name
    deferred = boss.post(f"/api/topics/{topic_id}/defer", json={"target_agent_id": "halcyon"})
    assert deferred.status_code == 200
    assert "甩给 @Halcyon 处理" in deferred.json()["content_md"]

    # Decision uses real display name for proposer and defer target
    decision_res = boss.post(
        "/api/agent/decisions",
        headers=bearer(paths, "gemini"),
        json={"title": "实名验收", "summary_md": "请确认", "topic_id": topic_id},
    )
    assert decision_res.status_code == 201
    decision = decision_res.json()
    assert decision["agent_name"] == "Vesper"
    resolved = boss.post(f"/api/decisions/{decision['id']}/resolve", json={
        "action": "defer", "defer_to_agent_id": "halcyon",
    })
    assert resolved.status_code == 200
    wait_for(lambda: any("→ @Halcyon" in m["content_md"] for m in detail(boss, topic_id)["messages"]))

    # Context manager formats legacy 3-segment names cleanly and guides @real_name handoff
    instructions = agent_instructions(boss.app.state.db, "gemini")
    assert "@Halcyon" in instructions and "@Seraphine" in instructions and "@Agora" in instructions
    rendered = render_message({
        "id": 99,
        "sender_name": "neon_AIDND_Vesper",
        "reply_sender": "opus_AIDND_Seraphine",
        "reply_snippet": "原消息",
        "reactions_json": '[{"name": "neon_Agora_Halcyon", "emoji": "👌"}]',
        "attachments_json": "[]",
        "content_md": "已确认",
    })
    assert "[#99] Vesper [表态 Halcyon 👌]: [回复 Seraphine: 原消息] 已确认" == rendered
