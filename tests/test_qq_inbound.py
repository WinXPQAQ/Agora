from backend.db import insert_message, insert_topic
from .test_api import boss, channels, client, detail, open_stream, paths, wait_for


HEADERS = {"X-Agora-Bridge-Secret": "local-test"}
INBOUND = "/api/internal/qq/inbound"


def test_qq_quotes_restore_native_cards_and_keep_each_own_reply(boss, monkeypatch):
    monkeypatch.setenv("AGORA_QQ_BRIDGE_SECRET", "local-test")
    runtime = boss.app.state.runtime
    prompts = []

    async def answer(turn):
        prompts.append(runtime.live_prompt(turn))
        return f"解答 {len(prompts)}"

    monkeypatch.setattr(runtime, "run_sandbox", answer)

    def exchange(msg_id, text, quoted_id=None):
        payload = {"msg_id": msg_id, "text": text, "reply_to_message_id": quoted_id}
        sent = boss.post(INBOUND, headers=HEADERS, json=payload)
        assert sent.status_code == 200
        info = sent.json()
        params = {"topic_id": info["topic_id"], "after_message_id": info["message_id"]}

        def completed():
            reply = boss.get("/api/internal/qq/reply", headers=HEADERS, params=params).json()
            return reply if reply.get("status") == "done" else None

        return info, wait_for(completed)

    first, answer_one = exchange("one", "初始问题")
    second, answer_two = exchange("two", "追问", answer_one["message_id"])
    third, answer_three = exchange("three", "更正", first["message_id"])

    # A replay cannot change the quote or dispatch another turn.
    replay = boss.post(INBOUND, headers=HEADERS, json={
        "msg_id": "three", "text": "更正", "reply_to_message_id": answer_two["message_id"],
    }).json()
    assert replay["duplicate"] and replay["message_id"] == third["message_id"]
    messages = {m["id"]: m for m in detail(boss, first["topic_id"])["messages"]}
    assert len(prompts) == 3
    for sent, reply, quoted, prompt in [(second, answer_two, answer_one, prompts[1]),
                                        (third, answer_three, first, prompts[2])]:
        source = messages[quoted["message_id"]]
        received = messages[sent["message_id"]]
        assert f"[回复 {source['sender_name']}: {source['content_md']}] {received['content_md']}" in prompt
        assert received["reply_to"] == {
            "id": source["id"], "sender_name": source["sender_name"], "snippet": source["content_md"],
        }
        assert messages[reply["message_id"]]["reply_to"]["id"] == sent["message_id"]


def test_qq_rejects_invalid_quotes_before_recording_or_dispatch(boss, monkeypatch):
    monkeypatch.setenv("AGORA_QQ_BRIDGE_SECRET", "local-test")
    db = boss.app.state.db
    channel_id = channels(boss)["dm-master"]["id"]
    open_stream(boss, channel_id)
    with db.connect(write=True) as connection:
        other = insert_topic(connection, channel_id, "另一个话题", "agent", "master")
        foreign = insert_message(connection, other, "agent", "master", "Agora", "#fff", "旧消息")
    payload = {"msg_id": "retry", "text": "追问"}
    for invalid in (foreign, 99999, 0, -1, True, 1 << 63):
        rejected = boss.post(INBOUND, headers=HEADERS, json={**payload, "reply_to_message_id": invalid})
        assert rejected.status_code == 422
    assert not db.one("SELECT 1 FROM qq_inbound")
    assert not db.one("SELECT 1 FROM messages WHERE content_md = '[QQ] 追问'")
    accepted = boss.post(INBOUND, headers=HEADERS, json=payload)
    assert accepted.status_code == 200 and accepted.json()["dispatch"] == "started"


def test_standalone_push_is_a_quote_target_without_dispatch(boss, monkeypatch):
    monkeypatch.setenv("AGORA_QQ_BRIDGE_SECRET", "local-test")
    state = boss.app.state
    endpoint = "/api/internal/qq/push-record"
    payload = {"text": "【额度提醒】\n剩余 5%"}
    assert boss.post(endpoint, json=payload).status_code == 403
    with monkeypatch.context() as isolated:
        def unexpected(*args, **kwargs):
            raise AssertionError("Mirroring a delivered alert must not start another turn or delivery")

        isolated.setattr(state.runtime, "dispatch", unexpected)
        isolated.setattr(state.notifier, "schedule", unexpected)
        recorded = boss.post(endpoint, headers=HEADERS, json=payload)
        assert recorded.status_code == 200
    row = recorded.json()
    response = boss.post(INBOUND, headers=HEADERS, json={
        "msg_id": "followup", "text": "什么时候恢复？", "reply_to_message_id": row["message_id"],
    }).json()
    assert response["topic_id"] == row["topic_id"]
    messages = {m["id"]: m for m in detail(boss, row["topic_id"])["messages"]}
    assert messages[row["message_id"]]["sender_type"] == "system"
    assert messages[response["message_id"]]["reply_to"]["snippet"] == payload["text"]
