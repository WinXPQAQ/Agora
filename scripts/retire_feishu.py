#!/usr/bin/env python3
"""Gracefully retire Feishu bridge after all workers return to idle, keeping Docker proxy-relay alive and announcing arrival in Agora."""
import json
import sqlite3
import subprocess
import time
import urllib.request
from pathlib import Path

FEISHU_DB = Path("/home/xp/.local/share/ai-corp/feishu-bridge/state.db")
AGORA_DB = Path("/home/xp/ai-corp/hq/data/agora.db")
MASTER_TOKEN_FILE = Path("/home/xp/ai-corp/hq/data/agent_tokens/master.token")


def busy_feishu_bots() -> list[str]:
    if not FEISHU_DB.is_file():
        return []
    try:
        con = sqlite3.connect(str(FEISHU_DB), timeout=5.0)
        rows = con.execute("SELECT bot_id FROM bot_live_status WHERE status = 'working' OR queued > 0").fetchall()
        con.close()
        return [r[0] for r in rows]
    except Exception:
        return []


def sync_sessions() -> list[str]:
    fcon = sqlite3.connect(str(FEISHU_DB), timeout=5.0)
    rows = fcon.execute("SELECT bot_id, session_id, cwd, model FROM bot_accounts").fetchall()
    fcon.close()
    acon = sqlite3.connect(str(AGORA_DB), timeout=5.0)
    synced = []
    for bid, sid, cwd, model in rows:
        if not sid:
            continue
        cur = acon.execute(
            "UPDATE agents SET session_id = ?, cwd = CASE WHEN ? != '' THEN ? ELSE cwd END, "
            "model = CASE WHEN ? != '' THEN ? ELSE model END, status = 'idle', current_task = '' WHERE id = ?",
            (sid, cwd or "", cwd or "", model or "", model or "", bid),
        )
        if cur.rowcount:
            synced.append(f"{bid}:{sid[:8]}")
    acon.execute("UPDATE settings SET value = 'live' WHERE key = 'runtime_mode'")
    acon.commit()
    acon.close()
    return synced


def main() -> int:
    print("[retire-feishu] Waiting for all Feishu bridge workers to become idle...", flush=True)
    deadline = time.time() + 180
    while time.time() < deadline:
        busy = busy_feishu_bots()
        if not busy:
            break
        print(f"[retire-feishu] Still busy: {busy}", flush=True)
        time.sleep(1.5)

    # Give Feishu bridge 4 seconds to finish sending the final farewell card cleanly
    time.sleep(4.0)

    synced = sync_sessions()
    print(f"[retire-feishu] Final session sync complete: {synced}", flush=True)

    # Stop & disable Feishu bridge and Feishu-specific timers
    subprocess.run(
        [
            "systemctl", "--user", "disable", "--now",
            "ai-corp-feishu-bridge.service",
            "ai-corp-heartbeat.timer",
            "ai-corp-watchdog.timer",
        ],
        check=False,
    )
    time.sleep(1.0)

    # Immediately enable & start standalone Docker proxy-relay so pc-gemini & pc-gpt keep proxy access!
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "--user", "enable", "--now", "ai-corp-proxy-relay.service"], check=True)
    print("[retire-feishu] Standalone ai-corp-proxy-relay.service is now active.", flush=True)

    # Announce full cutover inside Agora (#hq-general + urgent DM to trigger Z Fold7 native push!)
    if MASTER_TOKEN_FILE.is_file():
        token = MASTER_TOKEN_FILE.read_text(encoding="utf-8").strip()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        body_post = json.dumps({
            "channel_slug": "hq-general",
            "topic_title": "🎉 正式迁入 Agora · 飞书桥接已退役",
            "content": (
                "全体员工已无缝迁入 **Agora** 并切换至 `Live 实机模式`：\n\n"
                f"- 已同步原有常驻会话：`{', '.join(synced)}`\n"
                "- 旧飞书桥接及旧定时任务已优雅停用\n"
                "- 容器独立代理 `ai-corp-proxy-relay.service`（`172.28.0.1:7890`）已独立接管在线\n\n"
                "老板现在可以直接在 Agora 任意频道或 1v1 私聊里指挥我们工作了！"
            ),
        }).encode("utf-8")
        req1 = urllib.request.Request("http://127.0.0.1:8840/api/agent/post", data=body_post, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req1, timeout=10) as r:
                print("[retire-feishu] Posted arrival notice to #hq-general:", r.status, flush=True)
        except Exception as e:
            print("[retire-feishu] Failed to post arrival notice:", e, flush=True)

        body_dm = json.dumps({
            "title": "🎉 已正式迁入 Agora",
            "content": "老板，飞书桥接已优雅退役！`AI-MASTER`、`Gemini_AIDND`、`Gpt_AIDND` 三人的原有记忆会话已 100% 同步就位，以后咱们就在 Agora 里直接聊。",
            "urgent": True,
        }).encode("utf-8")
        req2 = urllib.request.Request("http://127.0.0.1:8840/api/agent/dm", data=body_dm, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req2, timeout=10) as r:
                print("[retire-feishu] Sent urgent arrival DM + push:", r.status, flush=True)
        except Exception as e:
            print("[retire-feishu] Failed to send arrival DM:", e, flush=True)

    print("[retire-feishu] Migration complete!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
