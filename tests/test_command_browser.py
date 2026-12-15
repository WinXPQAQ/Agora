from backend.db import Database
from .browser_support import mobile_workspace
from .test_agent_roster_browser import mobile_row, sidebar_row
from .test_api import bearer, paths


def test_operations_controls_change_submission_rights_and_waiting_dot(paths):
    with mobile_workspace() as (pw, context, base):
        assert context.request.post(base + "/api/system/pause", data={"paused": True}).ok
        operations, mobile = context.new_page(), context.new_page()
        operations.set_viewport_size({"width": 1280, "height": 900})
        for page in (operations, mobile):
            page.goto(base)
        operations.get_by_role("button", name="专家与运维台").click()
        staff = {a["id"]: a["name"] for a in context.request.get(base + "/api/agents").json()}
        card = operations.get_by_role("group", name=staff["gpt"], exact=True)
        switch = card.get_by_role("switch", name="直接向 Master 提交拍板")
        supervisor = card.get_by_role("combobox", name="直属上级")
        pw.expect(switch).not_to_be_checked()
        pw.expect(supervisor).to_have_value("gemini")
        employee = mobile_row(mobile, staff["gpt"])
        pw.expect(employee).to_be_visible()

        patch = base + "/api/agents/gpt"
        with operations.expect_response(lambda res: res.url == patch and res.request.method == "PATCH"):
            supervisor.select_option("master")
        decision = {"title": "工程验收", "summary_md": "请确认发布窗口。"}
        endpoint = base + "/api/agent/decisions"
        auth = bearer(paths, "gpt")
        denied = context.request.post(endpoint, data=decision, headers=auth)
        assert denied.status == 403 and staff["master"] in denied.json()["detail"]
        with operations.expect_response(lambda res: res.url == patch and res.request.method == "PATCH"):
            switch.click()
        granted = context.request.post(endpoint, data=decision, headers=auth)
        assert granted.status == 201
        waiting = employee.get_by_role("img", name="等待回复")
        pw.expect(waiting).to_be_visible()
        with operations.expect_response(lambda res: res.url == patch and res.request.method == "PATCH"):
            switch.click()
        pw.expect(switch).not_to_be_checked()
        pw.expect(waiting).to_be_visible()  # The submitted decision still needs a response.
        resolved = context.request.post(base + f"/api/decisions/{granted.json()['id']}/resolve", data={"action": "approve"})
        assert resolved.ok
        pw.expect(waiting).to_have_count(0)
        assert context.request.post(endpoint, data=decision, headers=auth).status == 403

        operations.get_by_role("button", name="招新专家").click()
        form = operations.locator("form").filter(has=operations.get_by_role("button", name="立即上岗"))
        form.get_by_placeholder("例如：Gemini_AIDND_青禾").fill("Local_Studio_Lead")
        form.get_by_placeholder("例如：美术与多模态专家").fill("项目指挥官")
        grant = form.get_by_role("switch", name="直接向 Master 提交拍板")
        pw.expect(grant).not_to_be_checked()
        grant.check()
        form.get_by_role("combobox", name="直属上级").select_option("master")
        with operations.expect_response(lambda res: res.url == base + "/api/agents" and res.request.method == "POST") as hire:
            form.get_by_role("button", name="立即上岗").click()
        assert hire.value.status == 201
        profile = hire.value.json()
        assert (profile["can_submit_decision"], profile["reports_to"]) == (True, "master")
        pw.expect(mobile_row(mobile, profile["name"])).to_be_visible()


def test_desktop_and_mobile_presence_for_incident_and_peer_handoff(paths, monkeypatch):
    monkeypatch.setenv("AGORA_SANDBOX_STEP_MS", "60000")
    db = Database(paths[0])
    db.initialize()
    incident_id = "ERR-TEST-0001"
    with db.connect(write=True) as connection:
        connection.execute("""
            INSERT INTO incidents(id, agent_id, assigned_to, error_summary, created_at, last_failed_at,
                                  run_mode, repair_state)
            VALUES (?, 'master', 'gpt-agora', '需核验', 1, 1, 'sandbox', 'suppressed')
        """, (incident_id,))
    with mobile_workspace() as (pw, context, base):
        desktop = context.new_page()
        desktop.set_viewport_size({"width": 1280, "height": 900})
        mobile = context.new_page()
        staff = {a["id"]: a["name"] for a in context.request.get(base + "/api/agents").json()}
        for page in (desktop, mobile):
            page.goto(base)
        masters = sidebar_row(desktop, staff["master"]), mobile_row(mobile, staff["master"])
        for row in masters:
            pw.expect(row.get_by_title("运行异常")).to_be_visible()
        assert context.request.post(base + f"/api/incidents/{incident_id}/resolve").ok
        for row in masters:
            pw.expect(row.get_by_role("img")).to_have_count(0)  # Agora has a seeded pending decision.

        handoff = context.request.post(base + "/api/agent/dm", headers=bearer(paths, "gpt"), data={
            "to": "gemini", "content": "请核对发布说明。",
        })
        assert handoff.ok
        senders = sidebar_row(desktop, staff["gpt"]), mobile_row(mobile, staff["gpt"])
        recipients = sidebar_row(desktop, staff["gemini"]), mobile_row(mobile, staff["gemini"])
        for sender, recipient in zip(senders, recipients):
            pw.expect(sender.get_by_title("等待回复")).to_be_visible()
            pw.expect(recipient.get_by_title("正在工作")).to_be_visible()
        assert context.request.post(base + "/api/agent/react", headers=bearer(paths, "gemini"), data={
            "message_id": handoff.json()["message"]["id"], "emoji": "OK",
        }).ok
        for sender in senders:
            pw.expect(sender.get_by_role("img")).to_have_count(0)

        # Running Agora still has no green or yellow dot in either view.
        channels = context.request.get(base + "/api/channels").json()
        dm_id = next(ch["id"] for ch in channels if ch["dm_agent_id"] == "master")
        topic = context.request.get(base + f"/api/channels/{dm_id}/stream").json()["topic"]["id"]
        assert context.request.post(base + "/api/agents/master/steer", data={"topic_id": topic, "content": "检查状态"}).ok
        master = next(a for a in context.request.get(base + "/api/agents").json() if a["id"] == "master")
        assert (master["status"], master["presence"]) == ("working", "idle")
        for row in masters:
            pw.expect(row.get_by_role("img")).to_have_count(0)
