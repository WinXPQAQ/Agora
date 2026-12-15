"""Rebuildable project charters in the shared (workstation-writable) tree."""
import logging
import os
import secrets
import sqlite3
import stat
from contextlib import contextmanager

from .project_schema import PROJECT_KEY

log = logging.getLogger(__name__)
FILENAME = "PROJECT_MEMORY.md"


@contextmanager
def _directory(root, key, *, create=False):
    # A workstation can replace either subdirectory with a symlink between syscalls.
    if not PROJECT_KEY.fullmatch(key):
        raise ValueError("Invalid project key")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in ("_projects", key):
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def matches_export(root, key, content):
    try:
        with _directory(root, key) as directory:
            fd = os.open(FILENAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                expected = content.encode()
                return stat.S_ISREG(os.fstat(fd).st_mode) and stream.read(len(expected) + 1) == expected
    except (OSError, ValueError):
        return False


def _replace(root, key, content):
    with _directory(root, key, create=True) as directory:
        name = f".{FILENAME}.{secrets.token_hex(12)}"
        fd = os.open(name, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content.encode())
                stream.flush()
                os.fchmod(fd, 0o644)
                os.fsync(fd)
            os.replace(name, FILENAME, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            try:
                os.unlink(name, dir_fd=directory)
            except FileNotFoundError:
                pass


def export_latest(db, root, key):
    # Serialize projections with publishers, always re-read the committed head.
    try:
        with db.connect(write=True) as connection:
            row = connection.execute("""
                SELECT content FROM project_memory_versions WHERE project_key=? ORDER BY revision DESC LIMIT 1
            """, (key,)).fetchone()
            if row and not matches_export(root, key, row["content"]):
                _replace(root, key, row["content"])
    except (OSError, ValueError, sqlite3.OperationalError):
        log.warning("Project %s saved in HQ. Shared export unavailable.", key)


def restore_exports(db, root):
    for row in db.all("SELECT DISTINCT project_key FROM project_memory_versions"):
        export_latest(db, root, row["project_key"])
