import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .config import BRIDGE_DIR

router = APIRouter(prefix="/api/system")
LEGACY_DB_PATH = BRIDGE_DIR / "state.db"
LEGACY_ACCOUNTS = ("master", "gemini", "gpt")


def read_accounts(path, *, immutable=False):
    uri = path.as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        return connection.execute("""
            SELECT bot_id, session_id, cwd, model FROM bot_accounts
            WHERE bot_id IN (?, ?, ?) ORDER BY bot_id
        """, LEGACY_ACCOUNTS).fetchall()


def file_state(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns


def read_legacy(path, snapshot_directory):
    if path.name.casefold() == "bots.json" or not path.is_file():
        raise HTTPException(404, "Legacy state database not found")
    wal = path.with_name(f"{path.name}-wal")
    if wal.is_symlink():
        raise HTTPException(422, "Invalid legacy WAL path")
    try:
        state = file_state(wal)
        if state is None or state[1] == 0:
            return read_accounts(path, immutable=True)

        # SQLite's WAL reader can write shared-memory lock markers, even with mode=ro.
        # Read a detached snapshot to include live WAL commits without opening that shm.
        with TemporaryDirectory(prefix="agora-legacy-", dir=snapshot_directory) as directory:
            clone = Path(directory) / "state.db"
            clone_wal = clone.with_name("state.db-wal")
            for _ in range(3):
                before = (file_state(path), file_state(wal))
                shutil.copyfile(path, clone)
                if before[1] and before[1][1]:
                    try:
                        shutil.copyfile(wal, clone_wal)
                    except FileNotFoundError:
                        continue
                else:
                    clone_wal.unlink(missing_ok=True)
                if before == (file_state(path), file_state(wal)):
                    return read_accounts(clone)
        raise HTTPException(409, "Legacy database changed during import")
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(422, "Could not read legacy bot accounts") from exc


@router.post("/import-legacy-sessions")
async def import_legacy_sessions(request: Request):
    state = request.app.state
    path = Path(os.getenv("AGORA_LEGACY_DB_PATH", LEGACY_DB_PATH)).resolve()
    rows = await run_in_threadpool(read_legacy, path, state.db.path.parent)
    imported = []
    with state.db.connect(write=True) as connection:
        for agent_id, session_id, cwd, model in rows:
            if agent_id in state.runtime.active or agent_id in state.runtime.retiring:
                raise HTTPException(409, "Wait for active turns before importing sessions")
            updated = connection.execute("""
                UPDATE agents SET session_id = coalesce(?, session_id), cwd = coalesce(?, cwd),
                                  model = coalesce(?, model)
                WHERE id = ?
            """, (session_id, cwd, model, agent_id))
            if updated.rowcount:
                imported.append(agent_id)
    return {"imported": len(imported), "agent_ids": imported}
