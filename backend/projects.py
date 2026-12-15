"""Versioned project memory, manual reviews and explicit topic continuations."""
import time

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .agent_names import agent_display_name
from .db import insert_message, insert_topic
from .forum import publish_post, select_topic
from .project_exports import export_latest, matches_export
from .project_schema import HARD_LIMIT, PROJECT_KEY, SOFT_LIMIT

router = APIRouter(prefix="/api")


def _version(conn, key, revision=None):
    if revision is None:
        row = conn.execute("""
            SELECT * FROM project_memory_versions WHERE project_key=? ORDER BY revision DESC LIMIT 1
        """, (key,)).fetchone()
    else:
        row = conn.execute("""
            SELECT * FROM project_memory_versions WHERE project_key=? AND revision=?
        """, (key, revision)).fetchone()
        if not row:
            raise HTTPException(404, "Project revision not found")
    if not row:
        return dict(project_key=key, revision=0, content="", author_type=None, author_id=None, updated_at=None)
    return dict(project_key=key, revision=row["revision"], content=row["content"],
                author_type=row["author_type"], author_id=row["author_id"], updated_at=row["created_at"])


# Count only settled contributions. A streaming response can finish behind a newer message,
# so retain both the count and the high-water message ID for the review.
_TOPIC_COUNTS = """
    SELECT c.project_key, t.id AS topic_id, t.title, count(*) AS message_count,
           max(m.id) AS through_message_id
    FROM channels c JOIN topics t ON t.channel_id=c.id JOIN messages m ON m.topic_id=t.id
    WHERE c.kind='public' AND NOT c.archived AND t.status='open' AND c.project_key=?
      AND m.sender_type IN ('boss','agent') AND m.status='done'
"""


def _coverage(conn, key, topic_id):
    return conn.execute(_TOPIC_COUNTS + " AND t.id=? GROUP BY t.id", (key, topic_id)).fetchone()


def _reminders(conn, key, revision, *, unsent=False):
    rows = conn.execute(f"""
        WITH counts AS ({_TOPIC_COUNTS} GROUP BY t.id HAVING count(*)>=100),
        due AS (SELECT *, 100 + 80*((message_count-100)/80) AS milestone FROM counts)
        SELECT d.*, ? AS revision FROM due d
        LEFT JOIN project_reminders r USING(project_key,topic_id)
        WHERE (?=0 OR d.milestone>coalesce(r.milestone,0))
          AND NOT EXISTS (SELECT 1 FROM project_distillations s
                          WHERE s.project_key=d.project_key AND s.topic_id=d.topic_id
                            AND s.message_count>=d.milestone)
        ORDER BY d.topic_id
    """, (key, revision, int(unsent)))
    return [dict(row) for row in rows]


def acknowledge_reminders(connection, agent_id, reminders):
    for reminder in reminders:
        connection.execute("""
            INSERT INTO project_reminders(project_key,topic_id,milestone)
            SELECT p.key,t.id,? FROM projects p JOIN channels c ON c.project_key=p.key
            JOIN topics t ON t.channel_id=c.id WHERE p.key=? AND p.owner_agent_id=? AND t.id=?
            ON CONFLICT(project_key,topic_id) DO UPDATE SET milestone=max(milestone,excluded.milestone)
        """, (reminder["milestone"], reminder["project_key"], agent_id, reminder["topic_id"]))


def project_context(db, agent_id, topic_id):
    """One consistent read for the whole turn. Bound channels never fall back to another project."""
    with db.connect() as conn:
        conn.execute("BEGIN")
        channel = conn.execute("""
            SELECT c.project_key FROM topics t JOIN channels c ON c.id=t.channel_id WHERE t.id=?
        """, (topic_id,)).fetchone()
        bound = channel["project_key"] if channel else None
        memberships = conn.execute("""
            SELECT p.key, p.owner_agent_id, pm.is_primary FROM project_members pm
            JOIN projects p ON pm.project_key=p.key JOIN agents a ON a.id=pm.agent_id
            WHERE pm.agent_id=? AND a.enabled
        """, (agent_id,)).fetchall()
        if bound:
            key = bound if any(m["key"] == bound for m in memberships) else None
        else:
            key = next((m["key"] for m in memberships if m["is_primary"]), None)
        snapshot = _version(conn, key)
        reminders = []
        for m in memberships:
            if m["owner_agent_id"] == agent_id:
                version = snapshot if key == m["key"] else _version(conn, m["key"])
                reminders.extend(_reminders(conn, m["key"], version["revision"], unsent=True))
        return {**snapshot, "scope": key or (f"!{bound}" if bound else ""), "reminders": reminders}


def _project(conn, key, agent=None, *, write=False):
    if not PROJECT_KEY.fullmatch(key):
        raise HTTPException(422, "Invalid project key")
    row = conn.execute("""
        SELECT p.*, a.name FROM projects p LEFT JOIN agents a ON a.id=p.owner_agent_id WHERE p.key=?
    """, (key,)).fetchone()
    if not row:
        raise HTTPException(404, "Project not found")
    if agent is not None:
        member = conn.execute("""
            SELECT 1 FROM project_members pm JOIN agents a ON a.id=pm.agent_id
            WHERE project_key=? AND agent_id=? AND a.enabled
        """, (key, agent["id"])).fetchone()
        if not member or (write and agent["id"] != row["owner_agent_id"]):
            raise HTTPException(403, "仅项目指挥官可发布或复核总纲、接力话题" if write else "仅项目成员可读取总纲")
    return row


def _memory(conn, root, project, revision=None):
    key, owner = project["key"], project["owner_agent_id"]
    version = _version(conn, key, revision)
    source = conn.execute("""
        SELECT topic_id,through_message_id,message_count FROM project_distillations
        WHERE project_key=? AND revision=? AND NOT unchanged
    """, (key, version["revision"])).fetchone()
    return {**version, "owner_agent_id": owner,
            "source": dict(source) if source else None,
            "owner_name": agent_display_name(project["name"], owner) if owner else None,
            "soft_limit": SOFT_LIMIT, "hard_limit": HARD_LIMIT,
            "over_soft_limit": len(version["content"]) > SOFT_LIMIT,
            "exported": bool(version["revision"]) and matches_export(root, key, version["content"]),
            "reminders": _reminders(conn, key, version["revision"]) if revision is None else []}


def member_memories(db, root, agent_id):
    with db.connect() as conn:
        conn.execute("BEGIN")
        keys = conn.execute("""
            SELECT project_key FROM project_members WHERE agent_id=? ORDER BY is_primary DESC, project_key
        """, (agent_id,))
        return [_memory(conn, root, _project(conn, row["project_key"])) for row in keys]


@router.get("/projects/{key}/memory")
@router.get("/agent/projects/{key}/memory")
def get_memory(request: Request, key: str, revision: int | None = None):
    state = request.app.state
    with state.db.connect() as conn:
        conn.execute("BEGIN")
        project = _project(conn, key, request.state.agent)
        return _memory(conn, state.memory.root, project, revision)


class Publication(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_revision: int = Field(ge=0, strict=True)
    content: str


class Distillation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_revision: int = Field(ge=0, strict=True)
    topic_id: int = Field(gt=0)
    content: str | None = None
    unchanged: bool = False
    through_message_id: int | None = None
    message_count: int | None = None


def _publish(request, key, body):
    state, agent = request.app.state, request.state.agent
    author = ("agent", agent["id"]) if agent is not None else ("boss", str(request.state.user["id"]))
    review = None
    with state.db.connect(write=True) as conn:
        project = _project(conn, key, agent, write=True)
        revision = _version(conn, key)["revision"]
        if body.base_revision != revision:
            raise HTTPException(409, f"总纲已更新至 v{revision}，请读取最新版后合并草稿")
        if isinstance(body, Distillation):
            if body.unchanged == (body.content is not None):
                raise HTTPException(422, "请选择更新总纲或复核无变化")
            if body.unchanged and not revision:
                raise HTTPException(409, "尚无已发布总纲，请先发布第一版")
            row = _coverage(conn, key, body.topic_id)
            if not row:
                raise HTTPException(422, "只能复核本项目公开频道中有已完成消息的开放话题")
            review = dict(row)
            for field in ("through_message_id", "message_count"):
                if getattr(body, field) is not None and getattr(body, field) != review[field]:
                    raise HTTPException(409, "话题已发生变化，请核对新增消息后复核")
        now = time.time()
        if body.content is not None:
            content = body.content
            if not content.strip() or "\0" in content or len(content) > HARD_LIMIT:
                raise HTTPException(422, f"项目总纲不可为空、包含空字符或超过 {HARD_LIMIT} 字符")
            revision += 1
            conn.execute("""
                INSERT INTO project_memory_versions(project_key,revision,content,author_type,author_id,created_at)
                VALUES (?,?,?,?,?,?)
            """, (key, revision, content, *author, now))
        if review:
            conn.execute("""
                INSERT INTO project_distillations(project_key,topic_id,revision,through_message_id,
                    message_count,unchanged,author_type,author_id,created_at) VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT DO NOTHING
            """, (key, body.topic_id, revision, review["through_message_id"], review["message_count"],
                  body.unchanged, *author, now))
        saved = _memory(conn, state.memory.root, project)
    export_latest(state.db, state.memory.root, key)
    saved["exported"] = matches_export(state.memory.root, key, saved["content"])
    if review:
        saved["review"] = {**review, "unchanged": body.unchanged, "revision": revision}
    return saved


@router.put("/projects/{key}/memory")
@router.post("/agent/projects/{key}/memory")
def publish_memory(request: Request, key: str, body: Publication):
    return _publish(request, key, body)


@router.post("/projects/{key}/distill")
@router.post("/agent/projects/{key}/distill")
def distill(request: Request, key: str, body: Distillation):
    return _publish(request, key, body)


class Rollover(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    topic_id: int = Field(strict=True, gt=0, le=(1 << 63) - 1)
    title: str = Field(min_length=1, max_length=300, pattern=r"^[^\x00]+$")


def _require_idle(conn, runtime, topic_id):
    if (any(turn.topic_id == topic_id for turn in runtime.active.values())
            or any(turn.topic_id == topic_id for turn in runtime.retiring.values())
            or conn.execute("SELECT 1 FROM agents WHERE active_topic_id=? AND status='working'", (topic_id,)).fetchone()):
        raise HTTPException(409, "原话题仍有任务运行或收尾，请在任务结束后从其他话题或管理界面接力")
    # On restart an interrupted repair can be awaiting redispatch to this topic
    # before it reappears in the runtime queue. Only its destination is busy.
    if (any(task.topic_id == topic_id for queue in runtime.pending.values() for task in queue)
            or conn.execute("""
                SELECT 1 FROM incidents i JOIN messages m ON m.id=i.repair_message_id
                WHERE m.topic_id=? AND i.status='open' AND i.repair_state='pending'
            """, (topic_id,)).fetchone()):
        raise HTTPException(409, "原话题仍有排队任务，请等待任务完成后再接力")
    if conn.execute("SELECT 1 FROM messages WHERE topic_id=? AND status='streaming'", (topic_id,)).fetchone():
        raise HTTPException(409, "原话题仍有流式回复，请等待回复完成后再接力")


def _require_distilled(conn, key, topic_id):
    review = conn.execute("""
        SELECT through_message_id, message_count FROM project_distillations
        WHERE project_key=? AND topic_id=? ORDER BY id DESC LIMIT 1
    """, (key, topic_id)).fetchone()
    if not review:
        raise HTTPException(409, "原话题尚未沉淀，请先用 distill 发布总纲或复核无变化")
    current = _coverage(conn, key, topic_id)
    if not current or any(current[field] != review[field] for field in review.keys()):
        raise HTTPException(409, "沉淀后原话题的已完成消息有变化，请重新执行 distill 后再接力")


@router.post("/projects/{key}/rollover")
@router.post("/agent/projects/{key}/rollover")
async def rollover(request: Request, key: str, body: Rollover):
    state, agent = request.app.state, request.state.agent
    old_id = body.topic_id
    # BEGIN IMMEDIATE serializes competing requests. Stay on the runtime loop
    # without yielding between checking its queues and committing both posts.
    with state.db.connect(write=True) as conn:
        _project(conn, key, agent, write=True)
        old = conn.execute("""
            SELECT t.channel_id, t.status, t.continued_to_topic_id
            FROM topics t JOIN channels c ON c.id=t.channel_id
            WHERE t.id=? AND c.project_key=? AND c.kind='public' AND NOT c.archived
        """, (old_id, key)).fetchone()
        if not old:
            raise HTTPException(409, "原话题必须位于本项目已绑定、未归档的公开频道")
        if old["continued_to_topic_id"] is not None:
            return {"created": False, "old_topic": select_topic(conn, old_id),
                    "new_topic": select_topic(conn, old["continued_to_topic_id"])}
        if old["status"] != "open":
            raise HTTPException(409, "原话题已完成或归档，只有开放话题可以接力")
        _require_idle(conn, state.runtime, old_id)
        pending = conn.execute("""
            SELECT id FROM decisions WHERE topic_id=? AND status='pending' ORDER BY id LIMIT 1
        """, (old_id,)).fetchone()
        if pending:
            raise HTTPException(409, f"原话题还有待处理的拍板 #{pending['id']}，请先完成拍板")
        _require_distilled(conn, key, old_id)

        revision = _version(conn, key)["revision"]
        author = ("agent", agent["id"]) if agent is not None else ("boss", str(request.state.user["id"]))
        now = time.time()
        new_id = insert_topic(conn, old["channel_id"], body.title, *author, now)
        conn.execute("UPDATE topics SET continued_from_topic_id=? WHERE id=?", (old_id, new_id))
        conn.execute("UPDATE topics SET status='resolved', continued_to_topic_id=? WHERE id=?", (new_id, old_id))
        notice = insert_message(conn, old_id, "system", "system", "Agora", "#64748b",
                                f"本阶段已完成，后续讨论请前往新话题 #{new_id}。", now=now)
        opening = insert_message(conn, new_id, "system", "system", "Agora", "#64748b",
                                 f"承接自话题 #{old_id}，当前总纲为 {key} PROJECT_MEMORY revision {revision}。"
                                 f"历史档案可从顶部「承接自 #{old_id}」打开（/#/topic/{old_id}）。", now=now)

    # Only broadcast committed messages. System posts never enter employee routing.
    old_topic, _ = publish_post(state, old_id, notice)
    new_topic, _ = publish_post(state, new_id, opening, created=True)
    return {"created": True, "old_topic": old_topic, "new_topic": new_topic}


# Master-only management. Keep membership changes on the runtime's event loop so an
# assignment cannot start between the busy check and invalidation of in-memory state.
class Ownership(BaseModel):
    owner_agent_id: str | None


class Membership(BaseModel):
    is_primary: bool


class ChannelBinding(BaseModel):
    project_key: str | None


@router.get("/projects")
def affiliations(request: Request):
    with request.app.state.db.connect() as conn:
        conn.execute("BEGIN")
        return {
            "projects": [dict(r) for r in conn.execute("SELECT * FROM projects ORDER BY key")],
            "members": [dict(r) for r in conn.execute("SELECT * FROM project_members ORDER BY project_key,agent_id")],
            "channels": [dict(r) for r in conn.execute(
                "SELECT id,slug,project_key FROM channels WHERE project_key IS NOT NULL ORDER BY id")],
        }


@router.put("/projects/{key}")
async def set_owner(request: Request, key: str, body: Ownership):
    if not PROJECT_KEY.fullmatch(key):
        raise HTTPException(422, "Invalid project key")
    with request.app.state.db.connect(write=True) as conn:
        owner = body.owner_agent_id
        if owner is not None and not conn.execute("""
            SELECT 1 FROM project_members pm JOIN agents a ON pm.agent_id=a.id
            WHERE project_key=? AND agent_id=? AND a.enabled
        """, (key, owner)).fetchone():
            raise HTTPException(422, "请先将在线指挥官加入项目")
        conn.execute("""
            INSERT INTO projects(key,owner_agent_id) VALUES (?,?)
            ON CONFLICT(key) DO UPDATE SET owner_agent_id=excluded.owner_agent_id
        """, (key, owner))
    return {"project_key": key, "owner_agent_id": owner}


def _membership(state, key, agent_id, primary):
    runtime = state.runtime
    with state.db.connect(write=True) as conn:
        project = _project(conn, key)
        agent = conn.execute("SELECT status FROM agents WHERE id=?", (agent_id,)).fetchone()
        if not agent:
            raise HTTPException(404, "Agent not found")
        current = conn.execute("""
            SELECT is_primary FROM project_members WHERE project_key=? AND agent_id=?
        """, (key, agent_id)).fetchone()
        if (current["is_primary"] if current else None) == primary:
            return {"ok": True, "changed": False}
        if agent["status"] == "working" or agent_id in runtime.active or agent_id in runtime.retiring:
            raise HTTPException(409, "请在员工空闲后调整项目成员")
        if primary is None:
            if agent_id == project["owner_agent_id"]:
                raise HTTPException(409, "移除指挥官前请先改派或解除指挥官")
            conn.execute("DELETE FROM project_members WHERE project_key=? AND agent_id=?", (key, agent_id))
        else:
            if primary:
                conn.execute("UPDATE project_members SET is_primary=0 WHERE agent_id=? AND is_primary", (agent_id,))
            conn.execute("""
                INSERT INTO project_members(project_key,agent_id,is_primary) VALUES (?,?,?)
                ON CONFLICT(project_key,agent_id) DO UPDATE SET is_primary=excluded.is_primary
            """, (key, agent_id, primary))
        conn.execute("UPDATE agents SET session_id='' WHERE id=?", (agent_id,))
        conn.execute("DELETE FROM agent_prompt_checkpoints WHERE agent_id=?", (agent_id,))
        if agent_id == "master":
            conn.execute("DELETE FROM settings WHERE key IN ('master_session_agy','master_session_hermes')")
    runtime.prompt_checkpoints.pop(agent_id, None)
    return {"ok": True, "changed": True}


@router.put("/projects/{key}/members/{agent_id}")
async def set_member(request: Request, key: str, agent_id: str, body: Membership):
    return _membership(request.app.state, key, agent_id, body.is_primary)


@router.delete("/projects/{key}/members/{agent_id}")
async def remove_member(request: Request, key: str, agent_id: str):
    return _membership(request.app.state, key, agent_id, None)


@router.put("/channels/{channel_id}/project")
async def bind_channel(request: Request, channel_id: int, body: ChannelBinding):
    with request.app.state.db.connect(write=True) as conn:
        if body.project_key is not None:
            _project(conn, body.project_key)
        channel = conn.execute("""
            SELECT project_key FROM channels WHERE id=? AND kind IN ('public','group','quiet_sync')
        """, (channel_id,)).fetchone()
        if not channel:
            raise HTTPException(404, "Shared channel not found")
        if channel["project_key"] != body.project_key:
            if conn.execute("""
                SELECT 1 FROM agents a JOIN topics t ON a.active_topic_id=t.id
                WHERE t.channel_id=? AND a.status='working'
            """, (channel_id,)).fetchone():
                raise HTTPException(409, "请在频道内的任务结束后切换项目")
            conn.execute("UPDATE channels SET project_key=? WHERE id=?", (body.project_key, channel_id))
    return {"channel_id": channel_id, "project_key": body.project_key}
