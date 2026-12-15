import hashlib
import os

from backend.memory_store import MemoryStore, TEMPLATES


def test_memory_snapshot_hashes_complete_files_and_renders_only_changed_sections(tmp_path):
    store = MemoryStore(tmp_path)
    employee = {"id": "reviewer", "role_title": "Reviewer", "persona": "验收发布"}
    memory_path = store.path("reviewer", "MEMORY.md")
    content = ("# 计划\r\n" + "核验" * 40_000 + "旧").encode()
    memory_path.write_bytes(content)
    previous = store.snapshot(employee)

    assert set(previous.fingerprints) == set(TEMPLATES)
    assert previous.fingerprints["MEMORY.md"].digest == hashlib.sha256(content).hexdigest()
    assert "MEMORY.md\n# 计划\n" in previous.render()
    assert previous.render() == store.digest(employee)
    assert store.snapshot(employee, previous.fingerprints).render_changes() == ""

    # An equal-length edit after both the excerpt and the first I/O chunk still changes the file fingerprint.
    previous_stat = memory_path.stat()
    memory_path.write_bytes(content.removesuffix("旧".encode()) + "新".encode())
    os.utime(memory_path, ns=(previous_stat.st_atime_ns, previous_stat.st_mtime_ns))
    changed = store.snapshot(employee, previous.fingerprints)
    assert changed.fingerprints["MEMORY.md"].digest != previous.fingerprints["MEMORY.md"].digest
    assert changed.render_changes().startswith("MEMORY.md\n…")
    assert changed.render_changes().endswith("新")
    assert "# 计划" not in changed.render_changes()


def test_shared_updates_clear_and_reseed_are_visible_in_memory_delta(tmp_path):
    store = MemoryStore(tmp_path)
    agent = {"id": "reviewer", "role_title": "Reviewer", "persona": "核验"}
    store.update("reviewer", "SOUL.md", "旧职责")
    previous = store.snapshot(agent)
    store.update("other", "BOSS_TASTE.md", "先验收")
    store.update("reviewer", "DECISIONS.md", "")
    store.path("reviewer", "SOUL.md").unlink()
    current = store.snapshot(agent, previous.fingerprints)
    delta = current.render_changes()
    assert "SOUL.md\n（文件已恢复为默认模板）" in delta
    assert "旧职责" not in delta and "核验" in delta
    assert "BOSS_TASTE.md\n先验收" in delta
    assert "DECISIONS.md\n（已清空）" in delta
    assert "MEMORY.md" not in delta
    assert store.snapshot(agent, current.fingerprints).render_changes() == ""


def test_long_memory_shows_middle_edit_across_block_boundary_and_truncation(tmp_path):
    store = MemoryStore(tmp_path)
    employee = {"id": "reviewer", "role_title": "Reviewer", "persona": ""}
    prefix = "A" * (256 * 10 - 1)
    suffix = "B" * 3000
    store.update("reviewer", "MEMORY.md", prefix + "旧指引" + suffix)
    original = store.snapshot(employee)
    store.update("reviewer", "MEMORY.md", prefix + "新指引要先核验" + suffix)
    edited = store.snapshot(employee, original.fingerprints)
    delta = edited.render_changes()
    assert "新指引要先核验" in delta and "旧指引" not in delta
    assert len(edited.changes["MEMORY.md"]) <= 900

    # A shorter replacement can also start at the final character of a block.
    store.update("reviewer", "MEMORY.md", prefix + "先复核" + suffix)
    shorter = store.snapshot(employee, edited.fingerprints)
    assert "先复核" in shorter.render_changes()

    # All remaining blocks are identical. Only the removed tail changed.
    store.update("reviewer", "MEMORY.md", (prefix + "先复核" + suffix)[:3072])
    truncated = store.snapshot(employee, shorter.fingerprints)
    assert "文件已缩短至 3072 字符" in truncated.render_changes()
    assert truncated.render_changes().endswith("B" * 256)
    assert len(truncated.changes["MEMORY.md"]) <= 900
