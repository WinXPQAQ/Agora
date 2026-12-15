"""Bounded quote history for one QQ bot and its bound C2C recipient."""
import hashlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import NamedTuple


logger = logging.getLogger("agora-qq-bridge")
TTL_SECONDS = 7 * 24 * 60 * 60
MAX_ENTRIES = 2000


def _key(value):
    return value.strip() if isinstance(value, str) else ""


class _Entry(NamedTuple):
    timestamp: float
    agora_message_id: int
    ref_idx: str
    qq_msg_id: str


class ReferenceStore:
    """One row per QQ message, including separate chunks of a single HQ reply."""

    def __init__(self, config_path: Path, app_id: str, master_openid: str):
        self.path = config_path.with_name("qq-bridge-state.json")
        if self.path == config_path:
            self.path = config_path.with_suffix(".state.json")
        scope = json.dumps([str(app_id), master_openid]).encode()
        self._scope = hashlib.sha256(scope).hexdigest()
        self._entries: list[_Entry] = []
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError):
            logger.warning("QQ quote history unavailable, starting empty")
            return
        if not isinstance(state, dict) or state.get("scope") != self._scope:
            return
        rows = state.get("entries")
        if not isinstance(rows, list):
            return
        for row in rows[-MAX_ENTRIES:]:
            if not isinstance(row, dict):
                continue
            stamp, mid = row.get("timestamp"), row.get("agora_message_id")
            ref, msg = _key(row.get("ref_idx")), _key(row.get("qq_msg_id"))
            if type(stamp) in (int, float) and type(mid) is int and 0 < mid < 2**63 and (ref or msg):
                self._entries.append(_Entry(stamp, mid, ref, msg))
        self._prune()
        if len(self._entries) != len(rows):
            self._save()

    def _prune(self, *, persist=False):
        previous = len(self._entries)
        now = time.time()
        self._entries = [e for e in self._entries if now - TTL_SECONDS < e.timestamp <= now]
        if persist and len(self._entries) != previous:
            self._save()

    def _save(self):
        state = {"scope": self._scope, "entries": [e._asdict() for e in self._entries]}
        try:
            fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".qq-bridge-state-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    os.fchmod(out.fileno(), 0o600)
                    out.write(json.dumps(state, separators=(",", ":")))
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(name, self.path)
            finally:
                Path(name).unlink(missing_ok=True)
        except OSError:
            # The message was already delivered. A retry here would duplicate it.
            logger.warning("Could not save QQ quote history, keeping mappings in memory")

    def remember(self, agora_message_id: int, *, ref_idx: str = "", qq_msg_id: str = "") -> None:
        ref, msg = _key(ref_idx), _key(qq_msg_id)
        if type(agora_message_id) is not int or not 0 < agora_message_id < 2**63 or not (ref or msg):
            return
        self._prune()
        kept = []
        for entry in self._entries:
            if (ref and ref == entry.ref_idx) or (msg and msg == entry.qq_msg_id):
                if entry.agora_message_id == agora_message_id:
                    ref = ref or entry.ref_idx
                    msg = msg or entry.qq_msg_id
                    if ref == entry.ref_idx and msg == entry.qq_msg_id:
                        return  # A gateway replay must not renew a quote's seven-day lifetime.
                continue
            kept.append(entry)
        kept.append(_Entry(time.time(), agora_message_id, ref, msg))
        self._entries = kept[-MAX_ENTRIES:]
        self._save()

    def resolve(self, *keys: str) -> int | None:
        self._prune(persist=True)
        for key in keys:
            value = _key(key)
            if value:
                for entry in reversed(self._entries):
                    if value in (entry.ref_idx, entry.qq_msg_id):
                        return entry.agora_message_id
        return None

    def reference_for(self, agora_message_id: int) -> str | None:
        self._prune(persist=True)
        return next((e.ref_idx for e in reversed(self._entries)
                     if e.agora_message_id == agora_message_id and e.ref_idx), None)
