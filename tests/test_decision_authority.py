import pytest

from backend.db import Database
from backend.runtime_manager import Assignment, Turn
from .test_api import agents, bearer, boss, client, hire, paths


def test_migrate_decision_authority_once(tmp_path):
    db = Database(tmp_path / "hq.db")
    db.initialize()
    with db.connect(write=True) as conn:
        conn.execute("""
            INSERT INTO agents (id, name, role_title, avatar_color, provider, persona)
            VALUES ('opus-aidnd', 'opus_AIDND_Seraphine', 'QA', '#888888', 'local', 'Review')
        """)
        conn.execute("ALTER TABLE agents DROP COLUMN can_submit_decision")
        conn.execute("ALTER TABLE agents DROP COLUMN reports_to")

    db.initialize()
    assert {r["id"]: (r["can_submit_decision"], r["reports_to"]) for r in db.all("SELECT * FROM agents")} == {
        "master": (1, ""), "gpt-agora": (0, "master"), "gemini": (1, "master"),
        "gpt": (0, "gemini"), "opus-aidnd": (0, "gemini"),
    }
    with db.connect(write=True) as conn:
        conn.execute("UPDATE agents SET can_submit_decision = 0, reports_to = '' WHERE id = 'gemini'")
    db.initialize()
    assert tuple(db.one("SELECT can_submit_decision, reports_to FROM agents WHERE id = 'gemini'")) == (0, "")


@pytest.mark.parametrize("endpoint", ["/api/agent/decision", "/api/agent/decisions", "/api/decisions"])
def test_decision_gate_checks_current_grant_before_writing(endpoint, boss, paths, monkeypatch):
    roster = agents(boss)
    topic_id = boss.get("/api/decisions").json()[0]["topic_id"]
    body = {"title": "发布检查", "summary_md": "请核对", "topic_id": topic_id}
    if endpoint == "/api/decisions":
        body["agent_id"] = "gpt"
    db = boss.app.state.db
    def counts():
        return tuple(db.one("""
            SELECT (SELECT count(*) FROM decisions), (SELECT count(*) FROM topics), (SELECT count(*) FROM messages)
        """))

    notices = []
    monkeypatch.setattr(boss.app.state.notifier, "schedule", lambda *args: notices.append(args))
    before = counts()
    # Even a browser carrying a Master cookie must honor an explicit employee bearer on this route.
    def submit():
        return boss.post(endpoint, json=body, headers=bearer(paths, "gpt"))

    denied = submit()
    assert denied.status_code == 403
    assert roster["gemini"]["name"] in denied.json()["detail"] and "gemini" in denied.json()["detail"]
    assert counts() == before and notices == []
    assert boss.patch("/api/agents/gpt", json={"can_submit_decision": True}).json()["can_submit_decision"] is True
    allowed = submit()
    assert allowed.status_code == 201 and allowed.json()["agent_id"] == "gpt"
    assert len(notices) == 1
    assert boss.patch("/api/agents/gpt", json={"can_submit_decision": False, "reports_to": "master"}).status_code == 200
    denied = submit()
    assert denied.status_code == 403 and "Agora（master）" in denied.json()["detail"]
    assert len(notices) == 1


def test_employee_management_and_live_guidance(boss):
    fresh = hire(boss).json()
    assert fresh["can_submit_decision"] is False and fresh["reports_to"] == ""
    hired = hire(boss, id="producer", name="Local_QA_Producer", can_submit_decision=True, reports_to="gemini").json()
    assert hired["can_submit_decision"] is True and hired["reports_to"] == "gemini"
    assert agents(boss)["producer"]["can_submit_decision"] is True
    for supervisor in ("producer", "missing"):
        assert boss.patch("/api/agents/producer", json={"reports_to": supervisor}).status_code == 422
    assert boss.patch("/api/agents/gemini", json={"reports_to": "producer"}).status_code == 422
    assert agents(boss)["gemini"]["reports_to"] == "master"

    state = boss.app.state
    agent = dict(state.db.one("SELECT * FROM agents WHERE id = 'producer'"))
    message = state.db.one("SELECT id, topic_id FROM messages ORDER BY id LIMIT 1")
    turn = Turn(agent, Assignment(message["topic_id"], "Review"), message["id"], 0, "live")
    prompt = state.runtime.live_prompt(turn)
    assert "你可以用 hq-cli decision" in prompt and "Gemini_AIDND（gemini）" in prompt
    assert boss.patch("/api/agents/producer", json={"reports_to": "", "can_submit_decision": False}).status_code == 200
    prompt = state.runtime.live_prompt(turn)
    assert "当前账号无直接向 Master 提交拍板的权限" in prompt and "未设置直属指挥官" in prompt
