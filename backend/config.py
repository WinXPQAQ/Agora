import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.environ.get("AGORA_DATA_DIR", ROOT_DIR / "data"))
DB_PATH = Path(os.environ.get("AGORA_DB_PATH", DATA_DIR / "agora.db"))
UPLOAD_DIR = Path(os.environ.get("AGORA_UPLOAD_DIR", DATA_DIR / "uploads"))
FRONTEND_DIST = ROOT_DIR / "frontend" / "dist"
BRIDGE_DIR = Path(os.environ.get("AGORA_BRIDGE_DIR", Path.home() / ".local" / "share" / "agora"))
SHARED_ROOT = Path(os.environ.get("AGORA_SHARED_ROOT", DATA_DIR / "shared"))

APP_NAME = "Agora"
MAX_UPLOAD_SIZE = 20 * 1024 * 1024

DEFAULT_BRIDGE_SECRET_FILE = str(Path.home() / ".config" / "agora" / "wechat-bridge.secret")


def qq_bridge_url():
    return os.getenv("AGORA_QQ_BRIDGE_URL", "http://127.0.0.1:8843").strip().rstrip("/")


def bridge_secret(channel):
    key = f"AGORA_{channel.upper()}_BRIDGE_SECRET"
    secret = os.getenv(key, "").strip()
    if secret:
        return secret
    if channel == "qq" and not os.getenv(key + "_FILE"):
        return bridge_secret("wechat")
    path = Path(os.getenv(key + "_FILE", DEFAULT_BRIDGE_SECRET_FILE))
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def qq_bridge_secret():
    return bridge_secret("qq")
