import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .db import insert_message, insert_topic
from .forum import publish_post, require, update_fields
from .presence import PEER_SELECT, available_for_handoff

SHANGHAI = ZoneInfo("Asia/Shanghai")
CLOCK_PATTERN = r"^(?:[01]\d|2[0-3]):[0-5]\d$"
CHECK_SECONDS = 30
router = APIRouter(prefix="/api/rhythms")
logger = logging.getLogger(__name__)


class RhythmPatch(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str | None = Field(None, min_length=1, max_length=300)
    kind: Literal["one_on_one", "heartbeat", "meta_review"] | None = None
    schedule_type: Literal["interval", "daily"] | None = None
    interval_minutes: int | None = Field(None, gt=0)
    daily_time_cst: str | None = Field(None, pattern=CLOCK_PATTERN)
    participants: list[str] | None = Field(None, min_length=1)
    target_channel_id: int | None = None
    prompt_template: str | None = None
    enabled: bool | None = None

    @field_validator("daily_time_cst", mode="before")
    @classmethod
    def blank_clock(cls, value):
        return value or None


class RhythmBody(RhythmPatch):
    name: str = Field(min_length=1, max_length=300)
    kind: Literal["one_on_one", "heartbeat", "meta_review"]
    schedule_type: Literal["interval", "daily"]
    participants: list[str] = Field(min_length=1)
    target_channel_id: int
    prompt_template: str = ""
    enabled: bool = False

    @model_validator(mode="after")
    def valid_schedule(self):
        if self.schedule_type == "daily" and self.daily_time_cst is None:
            raise ValueError("Daily rhythms require daily_time_cst")
        if self.schedule_type == "interval" and self.interval_minutes is None:
            raise ValueError("Interval rhythms require interval_minutes")
        if len(set(self.participants)) != len(self.participants):
            raise ValueError("Participants must be unique")
        return self

    def fields(self):
        data = self.model_dump()
        data["participants_json"] = json.dumps(data.pop("participants"), ensure_ascii=False)
        return data


def rhythm_json(row):
    result = dict(row)
    result["participants"] = json.loads(result.pop("participants_json"))
    result["enabled"] = bool(result["enabled"])
    return result


def initialize_rhythms(db):
    # Mark this migration separately so deleting all rhythms does not reseed them.
    with db.connect(write=True) as connection:
        seeded = connection.execute("""
            INSERT INTO settings (key, value) VALUES ('rhythms_seeded', '1')
            ON CONFLICT(key) DO NOTHING
        """)
        if not seeded.rowcount or connection.execute("SELECT 1 FROM rhythms LIMIT 1").fetchone():
            return
        connection.execute("""
            INSERT INTO rhythms (name, kind, schedule_type, daily_time_cst, participants_json,
                                 target_channel_id, prompt_template)
            SELECT '产品与工程每日 1:1 同步', 'one_on_one', 'daily', '09:30', '["gemini","gpt"]', id,
                   '同步产品与工程进展、需要协调的接口、阻塞事项及下一步的负责人。'
            FROM channels WHERE slug = 'team-sync'
        """)
        connection.execute("""
            INSERT INTO rhythms (name, kind, schedule_type, daily_time_cst, participants_json,
                                 target_channel_id, prompt_template)
            SELECT 'Agora 系统全局复盘与进化建议', 'meta_review', 'daily', '21:00', '["master"]', id,
                   '复盘系统健康、团队交付和风险，列出可验证的改进建议及需要 Master 拍板的事项。'
            FROM channels WHERE dm_agent_id = 'master' AND kind = 'dm'
        """)


def validate_targets(connection, body):
    channel = connection.execute("SELECT * FROM channels WHERE id = ? AND NOT archived",
                                 (body.target_channel_id,)).fetchone()
    if channel is None:
        raise HTTPException(422, "Target channel is unavailable")
    if channel["kind"] == "agent_dm":
        raise HTTPException(422, "Team rhythms cannot post into peer DMs")
    for agent_id in body.participants:
        if not connection.execute("SELECT 1 FROM agents WHERE id = ?", (agent_id,)).fetchone():
            raise HTTPException(422, "Unknown rhythm participant")
    if body.kind != "meta_review" and channel["dm_agent_id"] not in {None, body.participants[0]}:
        raise HTTPException(422, "A rhythm in a private DM must be led by its owner")


def heartbeat_has_activity(connection, row, since, now):
    return connection.execute("""
        SELECT 1
        WHERE EXISTS (SELECT 1 FROM agents WHERE status = 'working' AND id != :lead)
           OR EXISTS (SELECT 1 FROM messages WHERE created_at BETWEEN :since AND :now
                      AND topic_id IS NOT :last_topic_id)
           OR EXISTS (SELECT 1 FROM incidents WHERE created_at BETWEEN :since AND :now)
           OR EXISTS (SELECT 1 FROM decisions WHERE status = 'pending' AND created_at BETWEEN :since AND :now)
    """, {"lead": json.loads(row["participants_json"])[0], "last_topic_id": row["last_topic_id"],
          "since": since, "now": now}).fetchone() is not None


def due(connection, row, now):
    last_run = row["last_run_at"]
    if row["schedule_type"] == "interval":
        if last_run is None:
            return True
        elapsed = now - last_run
        interval_seconds = row["interval_minutes"] * 60
        if elapsed < interval_seconds:
            return False
        if row["kind"] != "heartbeat" or elapsed >= max(interval_seconds * 4, 4 * 3600):
            return True
        return heartbeat_has_activity(connection, row, now - interval_seconds, now)
    local = datetime.fromtimestamp(now, SHANGHAI)
    scheduled = row["daily_time_cst"]
    return local.strftime("%H:%M") >= scheduled and (
        last_run is None or datetime.fromtimestamp(last_run, SHANGHAI).date() < local.date()
    )


class RhythmEngine:
    def __init__(self, state):
        self.state = state
        self.task = asyncio.create_task(self.schedule())

    async def close(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    async def schedule(self):
        while True:
            await asyncio.sleep(CHECK_SECONDS)
            try:
                self.run_due()
            except Exception:
                logger.exception("Agora rhythm scheduler failed")

    def run_due(self, now=None):
        if self.state.runtime.paused:
            return
        now = time.time() if now is None else now
        for row in self.state.db.all("SELECT id FROM rhythms WHERE enabled ORDER BY id"):
            self.run(row["id"], scheduled=True, now=now)

    def run(self, rhythm_id, *, scheduled=False, now=None):
        if self.state.runtime.paused:
            if scheduled:
                return None
            raise HTTPException(409, "Agora is paused")
        now = time.time() if now is None else now
        with self.state.db.connect(write=True) as connection:
            row = connection.execute("SELECT * FROM rhythms WHERE id = ?", (rhythm_id,)).fetchone()
            if scheduled and (row is None or not row["enabled"] or not due(connection, row, now)):
                return None
            rhythm = rhythm_json(require(row, "Rhythm"))
            lead = rhythm["participants"][0]
            agent = connection.execute(f"{PEER_SELECT} WHERE id = ?", (lead,)).fetchone()
            if rhythm["kind"] == "meta_review":
                channel = connection.execute("""
                    SELECT id FROM channels WHERE dm_agent_id = ? AND kind = 'dm' AND NOT archived
                """, (lead,)).fetchone()
            else:
                channel = connection.execute("SELECT id FROM channels WHERE id = ? AND NOT archived AND kind != 'agent_dm'",
                                             (rhythm["target_channel_id"],)).fetchone()
            if agent is None or not available_for_handoff(agent) or channel is None:
                if scheduled:
                    return None
                raise HTTPException(409, "Rhythm lead or channel is unavailable")

            previous_topic = None
            if rhythm["last_topic_id"] is not None and (
                rhythm["kind"] in {"heartbeat", "meta_review"} or rhythm["schedule_type"] == "interval"
            ):
                previous_topic = connection.execute("""
                    SELECT id FROM topics WHERE id = ? AND channel_id = ? AND status != 'archived'
                """, (rhythm["last_topic_id"], channel["id"])).fetchone()
            if previous_topic is None:
                topic_id = insert_topic(connection, channel["id"], rhythm["name"], "system", "system", now)
            else:
                topic_id = previous_topic["id"]
            participants = "、".join(rhythm["participants"])
            content = f"**团队节律：{rhythm['name']}**\n\n参与者：{participants}"
            if rhythm["prompt_template"]:
                content += f"\n\n{rhythm['prompt_template']}"
            message_id = insert_message(connection, topic_id, "system", "system", "Agora", "#64748b", content, now=now)
            connection.execute("UPDATE rhythms SET last_run_at = ?, last_topic_id = ? WHERE id = ?",
                               (now, topic_id, rhythm_id))
        publish_post(self.state, topic_id, message_id, created=previous_topic is None)
        self.state.runtime.dispatch(lead, topic_id, content, chain_id=message_id)
        return topic_id


@router.get("")
async def list_rhythms(request: Request):
    return [rhythm_json(row) for row in request.app.state.db.all("SELECT * FROM rhythms ORDER BY id")]


@router.post("", status_code=201)
async def create_rhythm(body: RhythmBody, request: Request):
    with request.app.state.db.connect(write=True) as connection:
        validate_targets(connection, body)
        fields = body.fields()
        columns = ", ".join(fields)
        placeholders = ", ".join("?" for _ in fields)
        rhythm_id = connection.execute(f"INSERT INTO rhythms ({columns}) VALUES ({placeholders})",
                                       tuple(fields.values())).lastrowid
        return rhythm_json(connection.execute("SELECT * FROM rhythms WHERE id = ?", (rhythm_id,)).fetchone())


@router.patch("/{rhythm_id}")
async def patch_rhythm(rhythm_id: int, body: RhythmPatch, request: Request):
    with request.app.state.db.connect(write=True) as connection:
        current = rhythm_json(require(connection.execute("SELECT * FROM rhythms WHERE id = ?", (rhythm_id,)).fetchone(),
                                      "Rhythm"))
        try:
            updated = RhythmBody.model_validate({**current, **body.model_dump(exclude_unset=True)})
        except ValidationError as exc:
            raise HTTPException(422, "Invalid rhythm schedule or participants") from exc
        validate_targets(connection, updated)
        update_fields(connection, "rhythms", rhythm_id, updated.fields())
        return rhythm_json(connection.execute("SELECT * FROM rhythms WHERE id = ?", (rhythm_id,)).fetchone())


@router.delete("/{rhythm_id}")
async def delete_rhythm(rhythm_id: int, request: Request):
    with request.app.state.db.connect(write=True) as connection:
        if not connection.execute("DELETE FROM rhythms WHERE id = ?", (rhythm_id,)).rowcount:
            raise HTTPException(404, "Rhythm not found")
    return {"ok": True}


@router.post("/{rhythm_id}/run")
async def run_rhythm(rhythm_id: int, request: Request):
    return {"ok": True, "topic_id": request.app.state.rhythms.run(rhythm_id)}
