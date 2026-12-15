#!/usr/bin/env python3
"""Gracefully restart ai-corp-hq.service after all live agents return to idle."""
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

DB = Path("/home/xp/ai-corp/hq/data/agora.db")
HQ_CLI = Path(__file__).resolve().parents[1] / "cli" / "hq-cli"
MAX_WAIT = 180


def working_agents() -> list[str]:
    with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True, timeout=5.0)) as con:
        rows = con.execute("SELECT id, name FROM agents WHERE status = 'working' ORDER BY id").fetchall()
    return [f"{name} ({agent_id})" if name and name != agent_id else agent_id for agent_id, name in rows]


def abort_reload(detail: str) -> int:
    message = f"{detail}。后端重载未生效，待空闲后需补触发。"
    print(f"[agora-reload] {message}", file=sys.stderr, flush=True)
    token_dir = Path(os.environ.get("AGORA_TOKEN_DIR", DB.parent / "agent_tokens"))
    try:
        subprocess.run(
            [str(HQ_CLI), "--token-file", str(token_dir / "master.token"), "post", "infra-ops",
             "--title", "后端重载告警", "--content", "-"],
            input=message, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={**os.environ, "AGORA_API_URL": "http://127.0.0.1:8840", "no_proxy": "127.0.0.1"},
            timeout=5, check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({
            "level": "ERROR", "event": "reload_alert_delivery_failed", "channel": "infra-ops",
            "error": type(exc).__name__, "message": message,
        }, ensure_ascii=False), file=sys.stderr)
    return 1


def main() -> int:
    deadline = time.monotonic() + MAX_WAIT
    while True:
        try:
            busy = working_agents()
        except sqlite3.Error as exc:
            return abort_reload(f"读取员工状态失败（{exc}），当前工作员工未知")
        if not busy:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return abort_reload(f"等待 {MAX_WAIT} 秒超时，仍在工作的员工：{'、'.join(busy)}")
        print(f"[agora-reload] Waiting for working agents: {busy}", flush=True)
        time.sleep(min(2, remaining))
    subprocess.run(["systemctl", "--user", "restart", "ai-corp-hq.service"], check=True)
    print("[agora-reload] ai-corp-hq.service restarted cleanly.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
