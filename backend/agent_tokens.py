import os
import re
import secrets
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from .auth import token_hash

SEEDED_AGENTS = ("master", "gemini", "gpt", "gpt-agora")


def replace_private_file(path, content):
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp_path = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)


class AgentTokens:
    def __init__(self, db, directory):
        self.db = db
        self.directory = Path(directory)

    @contextmanager
    def transaction(self):
        # Restore files if SQLite rolls back a failed hire or rotation.
        with ExitStack() as rollback:
            def issue(agent_id):
                if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", agent_id):
                    raise ValueError("Invalid agent ID")
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                path = self.directory / f"{agent_id}.token"
                if path.is_symlink() or (path.exists() and not path.is_file()):
                    raise OSError("Invalid agent token file")
                previous = path.read_bytes() if path.exists() else None
                token = secrets.token_urlsafe(32)
                replace_private_file(path, f"{token}\n".encode())
                if previous is None:
                    rollback.callback(path.unlink, missing_ok=True)
                else:
                    rollback.callback(replace_private_file, path, previous)
                return token

            with self.db.connect(write=True) as connection:
                yield connection, issue
            rollback.pop_all()

    def seed_missing(self):
        with self.transaction() as (connection, issue):
            for agent_id in SEEDED_AGENTS:
                row = connection.execute("SELECT api_token_hash FROM agents WHERE id = ?", (agent_id,)).fetchone()
                if row is not None and not row["api_token_hash"]:
                    token = issue(agent_id)
                    connection.execute("UPDATE agents SET api_token_hash = ? WHERE id = ?", (token_hash(token), agent_id))
