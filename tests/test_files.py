import base64

import pytest

from radeon_cloud_mcp.errors import RadeonError
from radeon_cloud_mcp.files import (
    build_ocr_document,
    check_json_size,
    guess_mime,
    save_output,
    to_data_url,
)

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def test_passthrough_urls():
    assert to_data_url("https://x/a.png") == "https://x/a.png"
    assert to_data_url("data:image/png;base64,AAA") == "data:image/png;base64,AAA"


def test_local_file_to_data_url(tmp_path):
    p = tmp_path / "img.png"
    p.write_bytes(PNG)
    url = to_data_url(str(p))
    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == PNG


def test_missing_file():
    with pytest.raises(RadeonError) as ei:
        to_data_url("/nonexistent/x.png")
    assert ei.value.code == "file_not_found"


def test_size_guard(tmp_path):
    p = tmp_path / "big.png"
    p.write_bytes(b"x" * 100)
    with pytest.raises(RadeonError) as ei:
        to_data_url(str(p), max_bytes=50)
    assert ei.value.code == "file_too_large"


def test_check_json_size():
    check_json_size({"a": "x" * 10}, limit=1000)
    with pytest.raises(RadeonError) as ei:
        check_json_size({"a": "x" * 100}, limit=50)
    assert ei.value.code == "body_too_large"


def test_save_output(tmp_path):
    path = save_output(b"data", ".mp3", tmp_path / "out", "speech")
    assert path.exists() and path.read_bytes() == b"data"
    assert path.name.startswith("speech-") and path.suffix == ".mp3"


def test_guess_mime():
    from pathlib import Path
    assert guess_mime(Path("a.PDF")) == "application/pdf"
    assert guess_mime(Path("a.mp4")) == "video/mp4"
    assert guess_mime(Path("a.unknown")) == "application/octet-stream"


def test_build_ocr_document():
    assert build_ocr_document("https://x/p.pdf") == {
        "type": "document_url", "document_url": "https://x/p.pdf"
    }
    img = build_ocr_document("data:image/png;base64,AAA")
    assert img["type"] == "image_url"