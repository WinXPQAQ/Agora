from fastapi import HTTPException

from .agent_names import agent_display_name


def decision_authority(connection, agent_id):
    return connection.execute("""
        SELECT employee.can_submit_decision, employee.reports_to, supervisor.name AS supervisor_name
        FROM agents employee LEFT JOIN agents supervisor ON supervisor.id = employee.reports_to
        WHERE employee.id = ?
    """, (agent_id,)).fetchone()


def decision_guidance(authority):
    supervisor = authority["reports_to"]
    supervisor_display = agent_display_name(authority["supervisor_name"], supervisor) if authority["supervisor_name"] else ""
    commander = f"{supervisor_display}（{supervisor}）" if supervisor_display else supervisor
    if authority["can_submit_decision"] == 1:
        return ("你可以用 hq-cli decision 直接向 Master 提交拍板。"
                + (f"直属指挥官为 {commander}。" if commander else "当前未设置直属指挥官。"))
    return ("当前账号无直接向 Master 提交拍板的权限。"
            + (f"请汇总给你的项目指挥官 {commander} 统一提交。" if commander else
               "当前未设置直属指挥官，请联系总管 Agora 确认汇报对象。"))


def require_decision_authority(connection, agent_id):
    authority = decision_authority(connection, agent_id)
    if authority["can_submit_decision"] != 1:
        raise HTTPException(403, decision_guidance(authority))


def validate_supervisor(connection, agent_id, supervisor_id):
    if not supervisor_id:
        return
    if connection.execute("SELECT 1 FROM agents WHERE id = ?", (supervisor_id,)).fetchone() is None:
        raise HTTPException(422, "指定的直属指挥官不存在")
    if connection.execute("""
        WITH RECURSIVE supervisors(id) AS (
            VALUES (?) UNION SELECT a.reports_to FROM agents a JOIN supervisors s ON a.id = s.id
            WHERE a.reports_to != ''
        )
        SELECT 1 FROM supervisors WHERE id = ?
    """, (supervisor_id, agent_id)).fetchone():
        raise HTTPException(422, "直属汇报关系不能形成循环")
