import mimetypes
import os
import stat
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

SHARED_ROOT = Path("/home/xp/ai-corp/company/shared")
MAX_TEXT_BYTES = 512 * 1024

IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"})
TEXT_EXTENSIONS = frozenset({
    ".md", ".txt", ".json", ".yaml", ".yml", ".toml",
    ".py", ".ts", ".tsx", ".js", ".css", ".html", ".sh", ".log", ".csv",
})
MIME_OVERRIDES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".yaml": "text/yaml; charset=utf-8",
    ".yml": "text/yaml; charset=utf-8",
    ".toml": "text/plain; charset=utf-8",
    ".py": "text/plain; charset=utf-8",
    ".ts": "text/plain; charset=utf-8",
    ".tsx": "text/plain; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".sh": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
}
SENSITIVE_SUFFIXES = frozenset({".token", ".key", ".pem", ".p12", ".pfx", ".jks", ".secret", ".kdbx"})
SENSITIVE_NAMES = frozenset({
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
    ".netrc", "credentials", "secrets.json", "secrets.yaml", "secrets.yml",
})
INLINE_RAW_EXTENSIONS = IMAGE_EXTENSIONS | {".pdf"}

router = APIRouter(prefix="/api/shared-files")


def _is_forbidden_rel(parts: tuple[str, ...]) -> bool:
    if not parts:
        return True
    if parts[0].lower() == "tools":
        return True
    for segment in parts:
        lower = segment.lower()
        if lower == ".env" or lower.startswith(".env.") or lower.endswith(".env"):
            return True
    filename = parts[-1].lower()
    if filename in SENSITIVE_NAMES:
        return True
    if any(filename.endswith(suffix) for suffix in SENSITIVE_SUFFIXES):
        return True
    return False


def _guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in MIME_OVERRIDES:
        return MIME_OVERRIDES[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def resolve_shared_file(shared_root: Path, rel_path: str) -> tuple[Path, str]:
    if not rel_path or "\x00" in rel_path or "\\" in rel_path:
        raise HTTPException(403, "Invalid shared file path")
    if rel_path.startswith("/") or rel_path.endswith("/"):
        raise HTTPException(403, "Invalid shared file path")

    raw_parts = rel_path.split("/")
    if any(part in {"", ".", ".."} for part in raw_parts):
        raise HTTPException(403, "Path traversal is not allowed")

    parts = tuple(raw_parts)
    if _is_forbidden_rel(parts):
        raise HTTPException(403, "Access to this shared file is forbidden")

    root = Path(shared_root).resolve()
    candidate = root.joinpath(*parts)
    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:
        raise HTTPException(403, "Invalid shared file path") from exc

    if resolved == root or not resolved.is_relative_to(root):
        raise HTTPException(403, "Path escapes shared root")

    resolved_rel_parts = resolved.relative_to(root).parts
    if _is_forbidden_rel(resolved_rel_parts):
        raise HTTPException(403, "Access to this shared file is forbidden")

    try:
        info = os.stat(resolved)
    except FileNotFoundError:
        raise HTTPException(404, "Shared file not found")
    except OSError as exc:
        raise HTTPException(403, "Unable to access shared file") from exc

    if stat.S_ISDIR(info.st_mode):
        raise HTTPException(403, "Directory listing is not allowed")
    if not stat.S_ISREG(info.st_mode):
        raise HTTPException(403, "Unsupported file type")

    return resolved, "/".join(parts)


def read_shared_file_metadata(shared_root: Path, rel_path: str) -> dict:
    resolved, canonical_rel = resolve_shared_file(shared_root, rel_path)
    size = resolved.stat().st_size
    ext = resolved.suffix.lower()
    raw_url = f"/api/shared-files/{quote(canonical_rel, safe='/')}?raw=1"

    if ext in IMAGE_EXTENSIONS:
        return {
            "kind": "image",
            "name": resolved.name,
            "rel_path": canonical_rel,
            "size": size,
            "mime": _guess_mime(resolved),
            "raw_url": raw_url,
        }

    if ext in TEXT_EXTENSIONS:
        with open(resolved, "rb") as stream:
            data = stream.read(MAX_TEXT_BYTES + 1)
        truncated = len(data) > MAX_TEXT_BYTES
        if truncated:
            data = data[:MAX_TEXT_BYTES]
        content = data.decode("utf-8", errors="replace")
        return {
            "kind": "markdown" if ext == ".md" else "text",
            "name": resolved.name,
            "rel_path": canonical_rel,
            "size": size,
            "content": content,
            "truncated": truncated,
            "raw_url": raw_url,
        }

    return {
        "kind": "binary",
        "name": resolved.name,
        "rel_path": canonical_rel,
        "size": size,
        "mime": _guess_mime(resolved),
        "raw_url": raw_url,
    }


@router.get("/{rel_path:path}")
async def get_shared_file(rel_path: str, request: Request, raw: bool = False, download: bool = False):
    shared_root = request.app.state.shared_root
    if raw:
        resolved, _ = await run_in_threadpool(resolve_shared_file, shared_root, rel_path)
        ext = resolved.suffix.lower()
        mime = _guess_mime(resolved)
        inline = (not download) and (ext in INLINE_RAW_EXTENSIONS)
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        }
        return FileResponse(
            resolved,
            media_type=mime,
            filename=resolved.name,
            content_disposition_type="inline" if inline else "attachment",
            headers=headers,
        )
    return await run_in_threadpool(read_shared_file_metadata, shared_root, rel_path)
