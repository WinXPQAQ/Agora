import hashlib
import io
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from fastapi import HTTPException
from PIL import Image

MAX_AVATAR_SIZE = 5 * 1024 * 1024
AVATAR_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
AVATAR_NAME = re.compile(r"[a-f0-9]{64}\.(?:png|jpg|webp)")
AVATAR_PREFIX = "/api/avatars/"
CORE_NAMES = {"master": "Agora", "gpt-agora": "GPT_Agora"}
CORE_PORTRAITS = {
    "master": ("ae6d8d1d6123966e215e3d3563a1c229.png", "蓝紫发异色瞳星空猫娘，俏皮点颊微笑"),
    "gpt-agora": ("bbe7e815cae402164976ef141866d3dc.png", "纯白发淡紫瞳东方奇幻双角龙女，清冷仙气"),
}


def validate_new_name(connection, agent_id, name):
    if agent_id in CORE_NAMES:
        if name != CORE_NAMES[agent_id]:
            raise HTTPException(422, "双核员工 ID 仅可绑定其专属名称")
    elif ("agora" in name.casefold() or not re.fullmatch(r"[^\s_]+_[^\s_]+_[^\s_]+", name)
          or not name.isprintable()):
        raise HTTPException(422, "员工名称须为 模型_项目_自选名，且不得包含空白或 Agora")
    # Called inside the hire transaction (BEGIN IMMEDIATE), including the duplicate check and INSERT.
    if any(row["name"].casefold() == name.casefold() for row in connection.execute("SELECT name FROM agents")):
        raise HTTPException(409, "员工名称已存在")


def avatar_file(directory, name):
    if not AVATAR_NAME.fullmatch(name):
        raise HTTPException(404, "头像不存在")
    path = directory / name
    if directory.is_symlink() or path.is_symlink() or not path.is_file():
        raise HTTPException(404, "头像不存在")
    return path


def validate_avatar_url(directory, url):
    if not url:
        return
    if not url.startswith(AVATAR_PREFIX):
        raise HTTPException(422, "请绑定已上传的头像")
    avatar_file(directory, url[len(AVATAR_PREFIX):])


def store_avatar(directory, stream):
    data = stream.read(MAX_AVATAR_SIZE + 1)
    if len(data) > MAX_AVATAR_SIZE:
        raise HTTPException(413, "头像大小上限为 5 MiB")
    try:
        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as picture:
            if picture.width * picture.height > 16_777_216:
                raise HTTPException(413, "头像像素数量超过上限")
            if getattr(picture, "is_animated", False):
                raise HTTPException(422, "请选择静态头像图片")
            picture.load()
            extension = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}[picture.format]
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "请上传有效的 PNG、JPEG 或 WebP 图片") from exc

    name = hashlib.sha256(data).hexdigest() + "." + extension
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise OSError("Invalid avatar directory")
    path = directory / name
    # Atomically publish immutable content, including concurrent uploads of the same image.
    with NamedTemporaryFile(dir=directory, delete=False) as output:
        temp = Path(output.name)
        try:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    return AVATAR_PREFIX + name


def bind_core_portraits(db, uploads, avatars):
    for agent_id, (filename, description) in CORE_PORTRAITS.items():
        key = "core_portrait_v1:" + agent_id
        if db.one("SELECT 1 FROM settings WHERE key = ?", (key,)):
            continue
        source = uploads / filename
        if source.is_symlink() or not source.is_file() or not db.one("SELECT 1 FROM agents WHERE id = ?", (agent_id,)):
            continue
        with source.open("rb") as stream:
            url = store_avatar(avatars, stream)
        with db.connect(write=True) as connection:
            claimed = connection.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, '1')", (key,))
            if claimed.rowcount:
                connection.execute("""
                    UPDATE agents SET avatar_url = ?, avatar_description = CASE
                        WHEN avatar_description = '' THEN ? ELSE avatar_description END
                    WHERE id = ? AND avatar_url = ''
                """, (url, description, agent_id))
