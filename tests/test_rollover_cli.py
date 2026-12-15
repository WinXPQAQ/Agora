"""Exercise the standalone owner CLI with a local HQ and disposable tokens."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from backend.app import create_app
from .test_api import paths, serve_test_app, token_for
from .test_projects import add_topic


def cli(base, token, *args):
    script = Path(__file__).resolve().parents[1] / "cli/hq-cli"
    env = {**os.environ, "AGORA_API_URL": base, "AGORA_AGENT_TOKEN": token}
    return subprocess.run([script, *args], env=env, text=True, capture_output=True, timeout=10)


@pytest.mark.parametrize("topic_id,title,bad_arg", [
    ("0", "下一阶段", "--topic-id"),
    (str(1 << 63), "下一阶段", "--topic-id"),
    ("1", "  ", "--title"),
    ("1", "题" * 301, "--title"),
])
def test_rollover_rejects_invalid_arguments_before_request(topic_id, title, bad_arg):
    result = cli("invalid", "unused", "rollover", "AIDND", "--topic-id", topic_id, "--title", title)
    assert result.returncode == 2 and bad_arg in result.stderr


def test_owner_rollover_reports_conflicts_and_reuses_successor(paths):
    app = create_app(frontend_dist=paths[2])
    with serve_test_app(app) as base:
        owner, member = (token_for(paths, who) for who in ("gemini", "gpt"))
        topic_id = add_topic(app.state.db, 2)
        args = ("AIDND", "--topic-id", str(topic_id))
        rollover = ("rollover", *args, "--title")

        conflict = cli(base, owner, *rollover, "下一阶段")
        assert conflict.returncode == 1 and "409" in conflict.stderr and "distill" in conflict.stderr
        review = cli(base, owner, "distill", *args, "--base-revision", "0", "--content", "已确认第一阶段")
        assert review.returncode == 0, review.stderr
        denied = cli(base, member, *rollover, "越权尝试")
        assert denied.returncode == 1 and "403" in denied.stderr and "指挥官" in denied.stderr

        first = cli(base, owner, *rollover, "  第二阶段 · 接力  ")
        assert first.returncode == 0, first.stderr
        opened = json.loads(first.stdout)
        assert opened["created"] is True
        assert opened["old_topic"]["id"] == topic_id and opened["old_topic"]["status"] == "resolved"
        assert opened["new_topic"]["continued_from_topic_id"] == topic_id
        assert opened["new_topic"]["title"] == "第二阶段 · 接力"
        retry = cli(base, owner, *rollover, "重试不应改标题")
        assert retry.returncode == 0, retry.stderr
        existing = json.loads(retry.stdout)
        assert existing["created"] is False
        assert existing["new_topic"]["id"] == opened["new_topic"]["id"]
        assert existing["new_topic"]["title"] == opened["new_topic"]["title"]
