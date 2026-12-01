"""File helpers: local path -> data URL, size pre-checks, output saving.

Remote (ModelScope hosted) clients should pass URLs or data URLs; local paths
only resolve in local mode. Outputs (audio/OCR images) are saved to disk and
returned as paths; `return_base64` opts into inline data URLs for remote use.
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import datetime
from pathlib import Path

from .errors import RadeonError

MAX_BODY_BYTES = 5 * 1024 * 1024  # speech / systemone request body limit

MIME_BY_SUFFIX = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".pdf": "application/pdf",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".mp3": "audio/mpeg",
}

AUDIO_SUFFIX = {"wav": ".wav", "mp3": ".mp3", "opus": ".ogg", "flac": ".flac", "pcm": ".pcm"}


def guess_mime(path: Path) -> str:
    return MIME_BY_SUFFIX.get(path.suffix.lower(), "application/octet-stream")


def to_data_url(src: str, *, max_bytes: int | None = None) -> str:
    """Pass through http(s)/data URLs; convert an existing local file to a data URL."""
    if src.startswith(("http://", "https://", "data:")):
        return src
    path = Path(src).expanduser()
    if not path.is_file():
        raise RadeonError(
            f"文件不存在：{src}",
            code="file_not_found",
            hint="远程/托管模式请传 URL 或 data: URL；本地路径仅在本地模式有效。",
        )
    data = path.read_bytes()
    if max_bytes is not None and len(data) > max_bytes:
        raise RadeonError(
            f"文件 {path.name} 为 {len(data)} 字节，超过限制 {max_bytes}",
            code="file_too_large",
        )
    return f"data:{guess_mime(path)};base64,{base64.b64encode(data).decode()}"


def check_json_size(payload: dict, limit: int = MAX_BODY_BYTES) -> None:
    size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    if size > limit:
        raise RadeonError(
            f"请求体约 {size} 字节，超过平台 {limit} 字节上限",
            code="body_too_large",
            hint="减小输入（更短的文本/更小的图片/更少的媒体），或改用 URL 引用。",
        )


def save_output(data: bytes, suffix: str, output_dir: Path, prefix: str = "radeon") -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"{prefix}-{stamp}-{uuid.uuid4().hex[:8]}{suffix}"
    path = output_dir / name
    path.write_bytes(data)
    return path


def build_ocr_document(document: str) -> dict:
    """MinerU accepts {"type":"document_url",...} (URL or data:) or {"type":"image_url",...}."""
    url = to_data_url(document)
    path_part = document.split("?", 1)[0].split("#", 1)[0].lower()
    is_image = path_part.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")) or url.startswith(
        ("data:image/",)
    )
    if is_image:
        return {"type": "image_url", "image_url": url}
    return {"type": "document_url", "document_url": url}