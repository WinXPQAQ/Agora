from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import pytest_asyncio

from backend.db import Database, ensure_stream_topic, insert_message, insert_topic
from backend.incidents import Incidents
from backend.runtime_manager import Assignment, Turn


@pytest_asyncio.fixture
async def worker(tmp_path):
    db = Database(tmp_path / "agora.db")
    db.initialize()
    runtime = SimpleNamespace(db=db, hub=Mock(), dispatch=Mock(return_value="started"),
                              active={}, retiring={}, suspended_agents=set(), paused=False, closing=False)
    incidents = Incidents(runtime)
    await incidents.close()
    return incidents


def record_failure(worker, failed_agent):
    with worker.db.connect(write=True) as connection:
        agent = dict(connection.execute("SELECT * FROM agents WHERE id = ?", (failed_agent,)).fetchone())
        topic_id = connection.execute("SELECT id FROM topics ORDER BY id LIMIT 1").fetchone()["id"]
        message_id = insert_message(connection, topic_id, "agent", failed_agent, agent["name"], agent["avatar_color"],
                                    "连接服务失败", status="error")
        turn = Turn(agent, Assignment(topic_id, "原任务"), message_id, 100, "live")
        return worker.finish_turn(connection, turn, "error", "连接服务失败", 101)


def assignment(db, incident_id):
    return db.one("""
        SELECT i.assigned_to, i.repair_state, i.source_message_id, i.repair_message_id, m.topic_id, m.content_md,
               t.title, c.kind, c.slug, c.default_topic_id FROM incidents i
        JOIN messages m ON m.id = i.repair_message_id JOIN topics t ON t.id = m.topic_id
        JOIN channels c ON c.id = t.channel_id WHERE i.id = ?
    """, (incident_id,))


@pytest.mark.parametrize(("failed_agent", "assignee"), [
    ("master", "gpt-agora"), ("gpt-agora", "master"), ("gemini", "gpt-agora"),
])
def test_new_incident_dispatches_assignee_in_infra_ops(worker, failed_agent, assignee):
    incident_id = record_failure(worker, failed_agent)
    worker.dispatch_pending()
    worker.dispatch_pending()

    row = assignment(worker.db, incident_id)
    assert (row["slug"], row["kind"], row["assigned_to"], row["repair_state"]) == (
        "infra-ops", "public", assignee, "dispatched",
    )
    assert incident_id in row["title"] and failed_agent in row["title"]
    assert f"故障消息 #{row['source_message_id']}" in row["content_md"]
    assert f"hq-cli resolve {incident_id}" in row["content_md"]
    worker.runtime.dispatch.assert_called_once_with(assignee, row["topic_id"], row["content_md"],
                                                    chain_id=row["repair_message_id"], repair_id=incident_id)
    assert [call.args[0] for call in worker.runtime.hub.publish.call_args_list] == ["topic.created", "message.created"]


@pytest.mark.parametrize("archived", [True, False], ids=["archived-with-dm-stream", "missing-with-empty-dm"])
def test_unavailable_infra_ops_dispatches_in_assignee_default_stream(worker, archived):
    incident_id = record_failure(worker, "master")
    with worker.db.connect(write=True) as connection:
        if archived:
            connection.execute("UPDATE channels SET archived = 1 WHERE slug = 'infra-ops'")
            dm = connection.execute("SELECT * FROM channels WHERE dm_agent_id = 'gpt-agora'").fetchone()
            stream_id, _ = ensure_stream_topic(connection, dm)
            insert_topic(connection, dm["id"], "旧工单", "system", "system")
        else:
            connection.execute("DELETE FROM channels WHERE slug = 'infra-ops'")
    worker.dispatch_pending()

    row = assignment(worker.db, incident_id)
    assert row["slug"] == "dm-gpt-agora" and row["title"] == "GPT_Agora"
    assert row["topic_id"] == row["default_topic_id"]
    if archived:
        assert row["topic_id"] == stream_id
        assert worker.db.one("SELECT archived FROM channels WHERE slug = 'infra-ops'")["archived"]
    assert incident_id in row["content_md"]
    worker.runtime.dispatch.assert_called_once_with("gpt-agora", row["topic_id"], row["content_md"],
                                                    chain_id=row["repair_message_id"], repair_id=incident_id)
    events = [call.args[0] for call in worker.runtime.hub.publish.call_args_list]
    assert events == (["message.created", "topic.updated"] if archived else ["topic.created", "message.created"])


def test_redispatch_keeps_legacy_repair_message_and_topic(worker):
    incident_id = record_failure(worker, "gpt-agora")
    with worker.db.connect(write=True) as connection:
        dm = connection.execute("SELECT id FROM channels WHERE dm_agent_id = 'master'").fetchone()
        topic_id = insert_topic(connection, dm["id"], "旧故障排查", "system", "system")
        message_id = insert_message(connection, topic_id, "system", "system", "Agora 运维", "#64748b", "旧派单")
        connection.execute("UPDATE incidents SET repair_message_id = ? WHERE id = ?", (message_id, incident_id))
    worker.dispatch_pending()

    row = assignment(worker.db, incident_id)
    assert (row["repair_state"], row["repair_message_id"], row["topic_id"]) == ("dispatched", message_id, topic_id)
    worker.runtime.dispatch.assert_called_once_with("master", topic_id, "旧派单", chain_id=message_id, repair_id=incident_id)
    worker.runtime.hub.publish.assert_not_called()
