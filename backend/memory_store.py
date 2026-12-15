import hashlib
import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from .projects import member_memories

MEMORY_ROOT = Path("/home/xp/ai-corp/company/shared/memory/agora")
TEMPLATES = {
    "SOUL.md": """# 专家职责与协作原则

## 职责
{role}

## 协作方式
- 先确认任务、边界和验收条件，再提出可验证的交付计划。
- 在原话题报告进展。跨团队依赖用明确的责任人和下一步交接。
- 发现风险或意见分歧时，记录证据与待确认事项。
""",
    "BOSS_TASTE.md": """# Master 偏好

- 先说结论、影响和需要拍板的事项。
- 交付时附上可复现的验证方式与必要的截图或链接。
- 高优先级异常及时私聊，常规进展留在话题里。
""",
    "MEMORY.md": """# 工作记忆

## 当前重点
记录正在推进的工作、负责人和下一步。

## 已验证的知识
记录可重复使用的事实、命令和约束，并附上来源。

## 风险与依赖
记录尚未解决的风险以及需要谁协助。
""",
    "DECISIONS.md": """# 决策与理由

为每项已确认的决策记录日期、结论、理由、影响范围及对应 Agora 话题。
""",
}
router = APIRouter(prefix="/api/agents")


class MemoryBody(BaseModel):
    content: str


@dataclass(frozen=True)
class MemoryFingerprint:
    digest: str
    chars: int
    blocks: bytes


@dataclass
class MemorySnapshot:
    fingerprints: dict[str, MemoryFingerprint]
    excerpts: dict[str, str]
    changes: dict[str, str]

    def render(self):
        return "\n\n".join(f"{name}\n{text}" for name, text in self.excerpts.items() if text)

    def render_changes(self):
        return "\n\n".join(f"{name}\n{text}" for name, text in self.changes.items())


EXCERPT_CHARS = 900
BLOCK_CHARS = 256
BLOCK_HASH_BYTES = 16


def normalized(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def snapshot_file(stream, previous):
    # Store 16 fingerprint bytes per 256 Unicode characters, never the previous
    # file's text. Three entire changed blocks fit inside the excerpt budget.
    digest = hashlib.sha256()
    blocks = bytearray()
    head = ""
    chars = 0
    has_text = False
    first_changes = []
    last_change = tail = None
    for block in iter(lambda: stream.read(BLOCK_CHARS), ""):
        data = block.encode("utf-8")
        digest.update(data)
        block_hash = hashlib.sha256(data).digest()[:BLOCK_HASH_BYTES]
        offset = len(blocks)
        blocks.extend(block_hash)
        tail = (chars, block)
        if previous and previous.blocks[offset:offset + BLOCK_HASH_BYTES] != block_hash:
            last_change = tail
            if len(first_changes) < 2:
                first_changes.append(tail)
        # A normalized character can occupy two source characters (CRLF).
        if len(head) < 2 * (EXCERPT_CHARS + 1):
            head += block
        chars += len(block)
        has_text = has_text or bool(block.strip())

    fingerprint = MemoryFingerprint(digest.hexdigest(), chars, bytes(blocks))
    text = normalized(head)[:EXCERPT_CHARS + 1].strip()
    excerpt = text[:EXCERPT_CHARS] + ("…" if len(text) > EXCERPT_CHARS else "")
    if previous is None:
        return fingerprint, excerpt, excerpt
    if fingerprint.digest == previous.digest:
        return fingerprint, excerpt, None
    if not has_text:
        return fingerprint, excerpt, "（已清空）"

    shortened = chars < previous.chars and previous.chars > EXCERPT_CHARS
    prefix = f"（文件已缩短至 {chars} 字符）\n" if shortened else ""
    if chars <= EXCERPT_CHARS and len(prefix) + len(excerpt) <= EXCERPT_CHARS:
        return fingerprint, excerpt, prefix + excerpt
    # If truncation fell exactly on a block boundary, all remaining blocks may
    # match. Show the new ending even in that case.
    selected = [*first_changes, tail if shortened else last_change]
    pieces = []
    end = 0
    for item in selected:
        if item is None:
            continue
        start, block = item
        if start < end:
            continue
        if start > end:
            pieces.append("…")
        pieces.append(block)
        end = start + len(block)
    if end < chars:
        pieces.append("…")
    return fingerprint, excerpt, prefix + normalized("".join(pieces)).strip()


class MemoryStore:
    def __init__(self, root):
        self.root = Path(root)

    def path(self, agent_id, filename):
        if filename not in TEMPLATES:
            raise HTTPException(404, "Memory file not found")
        if agent_id in {"", ".", "..", "_company", "_projects"} or any(part in agent_id for part in ("/", "\\", "\x00")):
            raise HTTPException(404, "Agent not found")
        root = self.root.resolve()
        directory = root / ("_company" if filename == "BOSS_TASTE.md" else agent_id)
        path = directory / filename
        if directory.is_symlink() or path.is_symlink():
            raise HTTPException(404, "Memory file not found")
        directory.mkdir(parents=True, exist_ok=True)
        return path

    def write(self, path, content, *, seed=False):
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
            temp_path = Path(temp.name)
            try:
                temp.write(content)
                temp.flush()
                os.fsync(temp.fileno())
                if seed:
                    try:
                        os.link(temp_path, path)
                    except FileExistsError:
                        return False
                else:
                    os.replace(temp_path, path)
                return True
            finally:
                temp_path.unlink(missing_ok=True)

    @contextmanager
    def _open(self, agent, filename, *, newline=None):
        path = self.path(agent["id"], filename)
        seeded = False
        if not path.exists():
            role = agent["persona"] or agent["role_title"]
            seeded = self.write(path, TEMPLATES[filename].format(role=role), seed=True)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8", newline=newline) as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise HTTPException(404, "Memory file not found")
            yield stream, info.st_mtime, seeded

    def read(self, agent, filename, *, limit=-1):
        with self._open(agent, filename) as (stream, updated, _):
            return stream.read(limit), updated

    def listing(self, agent):
        files = []
        for name in TEMPLATES:
            content, updated_at = self.read(agent, name)
            files.append({"name": name, "scope": "company" if name == "BOSS_TASTE.md" else "agent",
                          "content": content, "updated_at": updated_at})
        return {"agent_id": agent["id"], "files": files}

    def update(self, agent_id, filename, content):
        path = self.path(agent_id, filename)
        self.write(path, content)
        return {"ok": True, "name": filename, "updated_at": path.stat().st_mtime}

    def snapshot(self, agent, previous=None):
        fingerprints, excerpts, changes = {}, {}, {}
        for name in TEMPLATES:
            prior = previous.get(name) if previous is not None else None
            with self._open(agent, name, newline="") as (stream, _, created):
                fingerprint, excerpt, change = snapshot_file(stream, prior)
            fingerprints[name] = fingerprint
            excerpts[name] = excerpt
            if change is not None:
                changes[name] = f"（文件已恢复为默认模板）\n{excerpt}" if created and prior else change
        return MemorySnapshot(fingerprints, excerpts, changes)

    def digest(self, agent):
        return self.snapshot(agent).render()


def memory_agent(request, agent_id):
    agent = request.app.state.db.one("SELECT id, persona, role_title FROM agents WHERE id = ?", (agent_id,))
    if agent is None:
        raise HTTPException(404, "Agent not found")
    return dict(agent)


@router.get("/{agent_id}/memory")
async def list_memory(agent_id: str, request: Request):
    state = request.app.state
    listing = await run_in_threadpool(state.memory.listing, memory_agent(request, agent_id))
    listing["projects"] = await run_in_threadpool(member_memories, state.db, state.memory.root, agent_id)
    return listing


@router.put("/{agent_id}/memory/{filename:path}")
async def update_memory(agent_id: str, filename: str, body: MemoryBody, request: Request):
    memory_agent(request, agent_id)
    return await run_in_threadpool(request.app.state.memory.update, agent_id, filename, body.content)
