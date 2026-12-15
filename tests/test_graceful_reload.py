import json
import sqlite3
import subprocess
from contextlib import closing
from unittest.mock import Mock

import pytest

from scripts import graceful_reload


@pytest.fixture(autouse=True)
def run(monkeypatch):
    run = Mock()
    monkeypatch.setattr(graceful_reload.subprocess, "run", run)
    return run


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "agora.db"
    monkeypatch.setattr(graceful_reload, "DB", path)
    monkeypatch.delenv("AGORA_TOKEN_DIR", raising=False)
    return path


@pytest.fixture
def agents(db_path):
    with closing(sqlite3.connect(db_path, isolation_level=None)) as db:
        db.execute("CREATE TABLE agents (id TEXT PRIMARY KEY, name TEXT, status TEXT)")
        yield db


def alert_message(run, db_path):
    assert run.call_count == 1
    args, kwargs = run.call_args
    assert args[0] == [
        str(graceful_reload.HQ_CLI), "--token-file", str(db_path.parent / "agent_tokens" / "master.token"),
        "post", "infra-ops", "--title", "后端重载告警", "--content", "-",
    ]
    assert kwargs["check"] and 0 < kwargs["timeout"] <= 5
    assert kwargs["env"]["AGORA_API_URL"] == "http://127.0.0.1:8840"
    return kwargs["input"]


def test_busy_timeout_aborts_restart(agents, db_path, run, monkeypatch, capsys):
    agents.executemany("INSERT INTO agents VALUES (?, ?, 'working')",
                       [("worker", "Cinderrook"), ("second", "Vesper"), ("done", "Seraphine")])
    elapsed = 0

    def advance(seconds):
        nonlocal elapsed
        assert seconds > 0
        elapsed += seconds
        agents.execute("UPDATE agents SET status = 'idle' WHERE id = 'done'")

    monkeypatch.setattr(graceful_reload, "MAX_WAIT", 3)
    monkeypatch.setattr(graceful_reload.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(graceful_reload.time, "sleep", advance)

    assert graceful_reload.main() == 1
    assert elapsed == 3
    message = alert_message(run, db_path)
    assert "Vesper (second)" in message and "Cinderrook (worker)" in message and "Seraphine" not in message
    assert "超时" in message and "后端重载未生效，待空闲后需补触发" in message
    assert message in capsys.readouterr().err


def test_missing_database_aborts_restart(db_path, run):
    assert graceful_reload.main() == 1
    assert not db_path.exists()
    assert "当前工作员工未知" in alert_message(run, db_path)


def test_unreadable_status_aborts_restart(db_path, run):
    db_path.write_bytes(b"This is not an SQLite database.")
    assert graceful_reload.main() == 1
    message = alert_message(run, db_path)
    assert "读取员工状态失败" in message and "待空闲后需补触发" in message


@pytest.mark.parametrize("error", [
    FileNotFoundError(), subprocess.CalledProcessError(1, "hq-cli"), subprocess.TimeoutExpired("hq-cli", 5),
])
def test_delivery_failure_logs_alert_and_preserves_abort(db_path, run, capsys, error):
    run.side_effect = error
    assert graceful_reload.main() == 1
    message = alert_message(run, db_path)
    stderr = capsys.readouterr().err.splitlines()
    assert message in stderr[0]
    assert json.loads(stderr[-1]) == {
        "level": "ERROR", "event": "reload_alert_delivery_failed", "channel": "infra-ops",
        "error": type(error).__name__, "message": message,
    }


@pytest.mark.parametrize("initial_status", ["idle", "working"])
def test_restart_when_agent_is_idle(agents, run, monkeypatch, initial_status):
    agents.execute("INSERT INTO agents VALUES ('worker', 'Worker', ?)", (initial_status,))

    def finish_work(_seconds):
        agents.execute("UPDATE agents SET status = 'idle' WHERE id = 'worker'")

    sleep = Mock(side_effect=finish_work)
    monkeypatch.setattr(graceful_reload.time, "sleep", sleep)

    assert graceful_reload.main() == 0
    assert sleep.call_count == (1 if initial_status == "working" else 0)
    run.assert_called_once_with(["systemctl", "--user", "restart", "ai-corp-hq.service"], check=True)
