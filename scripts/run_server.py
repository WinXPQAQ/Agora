#!/usr/bin/env python3
"""Launch Agora FastAPI server with private ntfy token loaded cleanly from disk."""
import os
import sys
from pathlib import Path
import uvicorn

ROOT = Path("/home/xp/ai-corp/hq")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from backend.access_log import uvicorn_log_config

TOKEN_FILE = ROOT / "data" / "ntfy" / "boss.token"

# Ensure host CLI tools (agy, codex, gpu-lease, hq-cli) are on PATH under systemd --user
local_bin = str(Path.home() / ".local" / "bin")
cur_path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
if local_bin not in cur_path.split(":"):
    os.environ["PATH"] = f"{local_bin}:{cur_path}"

if TOKEN_FILE.is_file() and not os.environ.get("AGORA_NTFY_TOKEN"):
    os.environ["AGORA_NTFY_TOKEN"] = TOKEN_FILE.read_text(encoding="utf-8").strip()

os.environ.setdefault("AGORA_PUBLIC_URL", "https://agora.example.com:8443")
os.environ.setdefault("AGORA_NTFY_PUBLIC_URL", "https://agora.example.com:10000")
os.environ.setdefault("AGORA_NTFY_INTERNAL_URL", "http://127.0.0.1:8841")

if __name__ == "__main__":
    os.chdir(str(ROOT))
    uvicorn.run(
        "backend.app:app",
        host=os.environ.get("AGORA_HOST", "0.0.0.0"),
        port=int(os.environ.get("AGORA_PORT", "8840")),
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1,::1",
        log_level="info",
        log_config=uvicorn_log_config(),
    )
