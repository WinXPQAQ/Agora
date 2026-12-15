import json
import stat
from types import SimpleNamespace

from scripts import qq_references as refs


def test_quote_history_retains_chunks_and_backup_ids_after_restart(tmp_path):
    config = tmp_path / "bot.json"
    history = refs.ReferenceStore(config, "bot", "recipient")
    history.remember(10, ref_idx="REFIDX_user==", qq_msg_id="incoming")
    history.remember(11, ref_idx="REFIDX_a", qq_msg_id="part-1")
    history.remember(11, ref_idx="REFIDX_b", qq_msg_id="part-2")
    history.remember(11, qq_msg_id="part-2")
    history.remember(11, ref_idx="REFIDX_b")
    history.remember(12, qq_msg_id="id-only")

    path = tmp_path / "qq-bridge-state.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(json.loads(path.read_text())["entries"]) == 4
    assert "recipient" not in path.read_text()
    restored = refs.ReferenceStore(config, "bot", "recipient")
    assert restored.resolve("REFIDX_user==", "part-1") == 10
    assert restored.resolve("unknown", "incoming") == 10
    assert all(restored.resolve(key) == 11 for key in ("REFIDX_a", "REFIDX_b", "part-1", "part-2"))
    assert restored.reference_for(11) == "REFIDX_b"
    assert restored.resolve("", "id-only") == 12 and restored.reference_for(12) is None
    assert restored.resolve("", None) is None
    assert refs.ReferenceStore(config, "bot", "other").resolve("incoming") is None
    assert refs.ReferenceStore(config, "another", "recipient").resolve("part-1") is None


def test_quote_history_capacity_and_expiration(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=1_800_000_000)
    monkeypatch.setattr(refs, "time", SimpleNamespace(time=lambda: clock.now))
    assert refs.MAX_ENTRIES == 2000
    monkeypatch.setattr(refs, "MAX_ENTRIES", 2)
    config = tmp_path / "bot.json"
    history = refs.ReferenceStore(config, "bot", "owner")
    history.remember(1, ref_idx="evicted")
    history.remember(2, ref_idx="older", qq_msg_id="older-id")
    clock.now += 10
    history.remember(3, ref_idx="newer")
    assert history.resolve("evicted") is None and history.resolve("older") == 2
    assert len(json.loads(history.path.read_text())["entries"]) == 2
    history.remember(2, ref_idx="older", qq_msg_id="older-id")
    clock.now += 7 * 86400 - 10
    assert history.resolve("older", "older-id") is None and history.reference_for(2) is None
    assert "older" not in history.path.read_text()
    restored = refs.ReferenceStore(config, "bot", "owner")
    assert restored.resolve("newer") == 3
    clock.now += 10
    assert restored.resolve("newer") is None


def test_corrupt_and_unwritable_history_does_not_break_delivery(tmp_path, monkeypatch, caplog):
    config = tmp_path / "bot.json"
    path = tmp_path / "qq-bridge-state.json"
    path.write_text("bad-private-data")
    history = refs.ReferenceStore(config, "bot", "owner")
    assert history.resolve("unknown") is None
    history.remember(1, qq_msg_id="first")
    good = path.read_bytes()

    def deny_replace(*args):
        raise PermissionError("private-error-data")

    monkeypatch.setattr(refs.os, "replace", deny_replace)
    history.remember(2, ref_idx="REFIDX_next")
    assert history.resolve("REFIDX_next") == 2
    assert path.read_bytes() == good and list(tmp_path.iterdir()) == [path]
    assert "private" not in caplog.text
