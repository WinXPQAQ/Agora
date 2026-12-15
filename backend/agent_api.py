import time

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from .agent_names import agent_display_name, agent_mention_keys
from .auth import token_hash
from .decision_authority import require_decision_authority
from .db import TOPIC_FIELDS, ensure_stream_topic, find_or_create_agent_dm, insert_decision, insert_message, insert_topic, topic_json
from .forum import (
    Attachment, ReactionBody, get_channel, get_decision, message_page_payload, publish_post,
    publish_reaction, require, require_message, toggle_reaction, validate_reply,
)

from .peer_routing import prepare_handoff
from .presence import PEER_SELECT, available_for_handoff

router = APIRouter()
AGENT_CHANNEL_ACCESS = """
    NOT c.archived AND (
        c.kind IN ('group', 'public', 'quiet_sync')
        OR (c.kind = 'dm' AND c.dm_agent_id = :agent_id)
        OR (c.kind = 'agent_dm' AND :agent_id IN (c.peer_agent_a, c.peer_agent_b))
    )
"""
AGENT_CHANNEL_FIELDS = ("id", "slug", "name", "kind")


class AgentPost(BaseModel):
    channel_slug: str
    topic_id: int | None = None
    topic_title: str | None = Field(None, max_length=300)
    content: str
    mentions: list[str] = Field(default_factory=list)
    attachments: list[Attachment] = Field(default_factory=list)
    reply_to_message_id: int | None = None


class AgentDM(BaseModel):
    to: str = "boss"
    title: str | None = Field(None, max_length=300)
    content: str
    urgent: bool = False
    reply_to_message_id: int | None = None


class AgentReaction(ReactionBody):
    message_id: int


class AgentDecision(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    summary_md: str
    channel_slug: str | None = None
    topic_id: int | None = None
    preview_url: str = ""
    artifacts: list = Field(default_factory=list)


def authenticate_agent(db, authorization):
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return db.one("SELECT * FROM agents WHERE api_token_hash = ? AND enabled", (token_hash(token.strip()),))
    return None


def channel_for_agent(connection, agent_id, *, slug=None, topic_id=None):
    if topic_id is None:
        row = connection.execute(f"""
            SELECT c.* FROM channels c WHERE c.slug = :slug AND {AGENT_CHANNEL_ACCESS}
        """, {"slug": slug, "agent_id": agent_id}).fetchone()
    else:
        row = connection.execute(f"""
            SELECT c.* FROM channels c JOIN topics t ON t.channel_id = c.id
            WHERE t.id = :topic_id AND (:slug IS NULL OR c.slug = :slug) AND {AGENT_CHANNEL_ACCESS}
        """, {"topic_id": topic_id, "slug": slug, "agent_id": agent_id}).fetchone()
    if row is None:
        raise HTTPException(404, "Channel or topic not found")
    return row


def post_in_topic(connection, agent, channel_id, topic_id, title, content, attachments=(), *, reply_to_message_id=None):
    created = topic_id is None
    if created:
        topic_id = insert_topic(connection, channel_id, title, "agent", agent["id"])
    validate_reply(connection, topic_id, reply_to_message_id)
    message_id = insert_message(
        connection, topic_id, "agent", agent["id"], agent_display_name(agent["name"], agent["id"]),
        agent["avatar_color"], content, attachments, reply_to_message_id=reply_to_message_id,
    )
    return topic_id, message_id, created


def post_title(title, content, fallback):
    if title and title.strip():
        return title.strip()
    return next((line.strip()[:120] for line in content.splitlines() if line.strip()), fallback)


@router.get("/api/agent/channels")
async def agent_channels(request: Request):
    agent = request.state.agent
    return [dict(row) for row in request.app.state.db.all(f"""
        SELECT c.id, c.slug, c.name, c.kind FROM channels c WHERE {AGENT_CHANNEL_ACCESS} ORDER BY c.id
    """, {"agent_id": agent["id"]})]


def agent_topic_page(connection, agent_id, topic_id, *, limit, before_id, channel_slug=None):
    channel = channel_for_agent(connection, agent_id, slug=channel_slug, topic_id=topic_id)
    topic = connection.execute(f"SELECT {TOPIC_FIELDS} FROM topics t WHERE t.id = ?", (topic_id,)).fetchone()
    return {
        "channel": {field: channel[field] for field in AGENT_CHANNEL_FIELDS},
        "topic": topic_json(require(topic, "Topic")),
        **message_page_payload(connection, topic_id, limit=limit, before_id=before_id),
    }


@router.get("/api/agent/read")
async def agent_read(request: Request, channel_slug: str, topic_id: int | None = None,
                     limit: int = Query(20, ge=1, le=100), before_id: int | None = None):
    agent_id = request.state.agent["id"]
    db = request.app.state.db
    with db.connect() as connection:
        connection.execute("BEGIN")
        if topic_id is not None:
            return agent_topic_page(connection, agent_id, topic_id, limit=limit, before_id=before_id,
                                    channel_slug=channel_slug)
        channel = channel_for_agent(connection, agent_id, slug=channel_slug)
        topics = connection.execute(f"""
            SELECT {TOPIC_FIELDS} FROM topics t WHERE t.channel_id = ?
            ORDER BY t.last_activity_at DESC, t.id DESC LIMIT ?
        """, (channel["id"], limit)).fetchall()
        return {"channel": {field: channel[field] for field in AGENT_CHANNEL_FIELDS},
                "topics": [topic_json(row) for row in topics]}


@router.get("/api/agent/topics/{topic_id}")
async def agent_read_topic(topic_id: int, request: Request, limit: int = 30, before_id: int | None = None):
    with request.app.state.db.connect() as connection:
        connection.execute("BEGIN")
        return agent_topic_page(connection, request.state.agent["id"], topic_id, limit=limit, before_id=before_id)


@router.post("/api/agent/post", status_code=201)
async def agent_post(body: AgentPost, request: Request):
    require_message(body)
    agent, state = request.state.agent, request.app.state
    title = post_title(body.topic_title, body.content, "专家分享")
    with state.db.connect(write=True) as connection:
        channel = channel_for_agent(connection, agent["id"], slug=body.channel_slug, topic_id=body.topic_id)
        direct = channel["kind"] == "agent_dm"
        topic_id, stream_created = body.topic_id, False
        if direct and topic_id is None:
            topic_id, stream_created = ensure_stream_topic(connection, channel)
        topic_id, message_id, created = post_in_topic(
            connection, agent, channel["id"], topic_id, title, body.content,
            [item.model_dump() for item in body.attachments], reply_to_message_id=body.reply_to_message_id,
        )
        task = body.content if body.content.strip() else "请查看附件：" + "、".join(item.name for item in body.attachments)
        handoff = prepare_handoff(connection, state.runtime, channel, topic_id, message_id, agent["id"], task,
                                  mentions=body.mentions, reply_to=body.reply_to_message_id)
    topic, message = publish_post(state, topic_id, message_id, created=created or stream_created)
    if handoff:
        handoff.deliver(state.runtime)
    return {"topic_id": topic_id, "topic": topic, "message": message,
            "unavailable_mentions": handoff.unavailable_mentions if handoff else [],
            "blocked_mentions": handoff.blocked_mentions if handoff else []}


@router.post("/api/agent/dm", status_code=201)
async def agent_dm(body: AgentDM, request: Request):
    if not body.content.strip():
        raise HTTPException(422, "Message content is required")
    agent, state = request.state.agent, request.app.state
    if body.to == agent["id"]:
        raise HTTPException(422, "An agent cannot DM itself")
    to_boss = body.to == "boss"
    with state.db.connect(write=True) as connection:
        channel_created = False
        if to_boss:
            channel = require(connection.execute("""
                SELECT * FROM channels WHERE dm_agent_id = ? AND kind = 'dm' AND NOT archived
            """, (agent["id"],)).fetchone(), "DM channel")
        else:
            peer = connection.execute(f"{PEER_SELECT} WHERE id = ?", (body.to,)).fetchone()
            if peer is None:
                key = body.to.lstrip("@").strip().casefold()
                candidates = connection.execute(f"{PEER_SELECT} ORDER BY enabled DESC, rowid")
                peer = next((row for row in candidates if key in agent_mention_keys(row["id"], row["name"])), None)
            peer = require(peer, "Agent")
            if not available_for_handoff(peer):
                name = agent_display_name(peer["name"], peer["id"])
                raise HTTPException(404, f"Agent {name} is currently offline/disabled")
            if peer["id"] == agent["id"]:
                raise HTTPException(422, "An agent cannot DM itself")
            channel, channel_created = find_or_create_agent_dm(connection, agent, peer)
            if channel["archived"]:
                raise HTTPException(404, "DM channel not found")

        title = (body.title or "").strip()
        if to_boss and title:
            existing = connection.execute("""
                SELECT id FROM topics WHERE channel_id = ? AND title = ?
                ORDER BY last_activity_at DESC, id DESC LIMIT 1
            """, (channel["id"], title)).fetchone()
            topic_id, stream_created = (existing["id"] if existing else None), False
        else:
            topic_id, stream_created = ensure_stream_topic(connection, channel)
        topic_id, message_id, created = post_in_topic(
            connection, agent, channel["id"], topic_id, title, body.content, reply_to_message_id=body.reply_to_message_id,
        )
        handoff = prepare_handoff(connection, state.runtime, channel, topic_id, message_id, agent["id"], body.content,
                                  reply_to=body.reply_to_message_id)

    if channel_created:
        state.hub.publish("channel.created", get_channel(state.db, channel["id"]))
    topic, message = publish_post(state, topic_id, message_id, created=created or stream_created)
    if handoff:
        handoff.deliver(state.runtime)
    if to_boss and body.urgent:
        label = post_title(body.title, body.content, "Master 私聊")
        state.notifier.schedule("urgent_dm", f"{agent_display_name(agent['name'], agent['id'])}：{label}", body.content, topic_id)
    return {"topic_id": topic_id, "topic": topic, "message": message,
            "blocked_mentions": handoff.blocked_mentions if handoff else []}


@router.post("/api/agent/react")
async def agent_react(body: AgentReaction, request: Request):
    agent, state = request.state.agent, request.app.state
    with state.db.connect(write=True) as connection:
        message = require(connection.execute("SELECT topic_id FROM messages WHERE id = ?", (body.message_id,)).fetchone(),
                          "Message")
        channel_for_agent(connection, agent["id"], topic_id=message["topic_id"])
        toggle_reaction(
            connection, body.message_id, "agent", agent["id"],
            agent_display_name(agent["name"], agent["id"]), body.emoji,
        )
    return publish_reaction(state, body.message_id)


@router.post("/api/agent/decisions", status_code=201)
@router.post("/api/agent/decision", status_code=201)
async def agent_decision(body: AgentDecision, request: Request):
    title = body.title.strip()
    if not title:
        raise HTTPException(422, "Decision title is required")
    agent, state = request.state.agent, request.app.state
    with state.db.connect(write=True) as connection:
        require_decision_authority(connection, agent["id"])
        slug = body.channel_slug if body.topic_id is not None else body.channel_slug or "hq-general"
        channel = channel_for_agent(connection, agent["id"], slug=slug, topic_id=body.topic_id)
        if channel["kind"] == "agent_dm":
            raise HTTPException(422, "Submit decisions in a shared channel or your Master DM")
        content = f"**待 Master 拍板：{title}**\n\n{body.summary_md}"
        topic_id, message_id, created = post_in_topic(connection, agent, channel["id"], body.topic_id, title, content)
        decision_id = insert_decision(connection, topic_id, agent["id"], title, body.summary_md,
                                      body.artifacts, body.preview_url)
    publish_post(state, topic_id, message_id, created=created)
    decision = get_decision(state.db, decision_id)
    state.hub.publish("decision.created", decision)
    state.notifier.schedule("decision", title, body.summary_md, topic_id)
    return decision


@router.post("/api/agents/{agent_id}/rotate-token")
async def rotate_token(agent_id: str, request: Request, response: Response):
    state = request.app.state
    with state.tokens.transaction() as (connection, issue):
        require(connection.execute("SELECT id FROM agents WHERE id = ?", (agent_id,)).fetchone(), "Agent")
        token = issue(agent_id)
        connection.execute("UPDATE agents SET api_token_hash = ? WHERE id = ?", (token_hash(token), agent_id))
    response.headers["Cache-Control"] = "no-store"
    return {"agent_id": agent_id, "api_token": token}
