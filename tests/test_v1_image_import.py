"""v1.0 图片导入测试：.png / .jpg 的 OCR 解析、上传限制、导入流程与版本号。"""

from __future__ import annotations

import base64
import os
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="ultimind-v1-")
os.environ.setdefault("ULTIMIND_MOCK", "1")
os.environ.setdefault("ULTIMIND_DB", str(Path(_TMP) / "v1.db"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as app_pkg  # noqa: E402
from app import llm, mock_llm, parsers  # noqa: E402
from app.config import Settings  # noqa: E402
from app.constants import ALLOWED_DOC_EXTENSIONS, MAX_IMAGE_UPLOAD_BYTES, MAX_UPLOAD_BYTES  # noqa: E402
from app.db import init_db  # noqa: E402
from app.main import app  # noqa: E402

# 1×1 透明 PNG（合法文件头 + IHDR/IDAT/IEND）
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)
# 仅文件头魔数即可通过校验（mock 模式不解析像素）
JPG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 16 + b"\xff\xd9"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ULTIMIND_DB", str(tmp_path / "ultimind-v1.db"))
    monkeypatch.setenv("ULTIMIND_MOCK", "1")
    init_db()
    with TestClient(app) as test_client:
        yield test_client


def test_allowed_extensions_include_images_and_limits():
    assert ".png" in ALLOWED_DOC_EXTENSIONS
    assert ".jpg" in ALLOWED_DOC_EXTENSIONS
    assert ".jpeg" in ALLOWED_DOC_EXTENSIONS
    assert ".txt" in ALLOWED_DOC_EXTENSIONS and ".docx" in ALLOWED_DOC_EXTENSIONS
    assert MAX_IMAGE_UPLOAD_BYTES > MAX_UPLOAD_BYTES


def test_image_parsers_run_mock_ocr(monkeypatch):
    monkeypatch.setenv("ULTIMIND_MOCK", "1")
    for name, data in (("题目.png", PNG_BYTES), ("照片.jpg", JPG_BYTES), ("照片.JPG", JPG_BYTES),
                       ("照片.jpeg", JPG_BYTES)):
        text = parsers.extract_text(name, data)
        assert text == mock_llm.MOCK_OCR_TEXT.strip()
        assert "认知负荷" in text


def test_image_extension_must_match_content():
    with pytest.raises(parsers.ParseError, match="PNG"):
        parsers.extract_text("假图.png", b"not a real png")
    with pytest.raises(parsers.ParseError, match="JPEG"):
        parsers.extract_text("假图.jpg", PNG_BYTES)


def test_unsupported_extension_message_lists_images():
    with pytest.raises(parsers.ParseError) as exc_info:
        parsers.extract_text("资料.pdf", b"%PDF-1.4")
    message = str(exc_info.value)
    assert ".png" in message and ".jpg" in message and ".docx" in message


def test_vision_ocr_mock_and_live_request(monkeypatch):
    monkeypatch.setenv("ULTIMIND_MOCK", "1")
    assert llm.vision_ocr(PNG_BYTES, "image/png", "请识别").strip() == mock_llm.MOCK_OCR_TEXT.strip()

    settings = Settings(
        api_key="test-key",
        base_url="https://example.test/v1",
        model="text-model",
        chain_model="text-model",
        mock=False,
        host="127.0.0.1",
        port=8765,
        db_path=Path("/tmp/ultimind-v1-test.db"),
        chunk_chars=3500,
        vision_model="my/vision-model",
    )
    monkeypatch.setattr(llm, "get_settings", lambda: settings)
    calls: list[dict] = []

    class _FakeResp:
        status_code = 200
        text = ""

        def json(self):
            return {
                "choices": [{"message": {"content": " 识别结果 "}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.001},
            }

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            calls.append({"url": url, "headers": headers, "json": json})
            return _FakeResp()

    monkeypatch.setattr(llm.httpx, "Client", _FakeClient)
    out = llm.vision_ocr(PNG_BYTES, "image/png", "请识别图片文字")
    assert out == "识别结果"
    assert len(calls) == 1
    assert calls[0]["url"] == "https://example.test/v1/chat/completions"
    assert calls[0]["headers"]["Authorization"] == "Bearer test-key"
    payload = calls[0]["json"]
    assert payload["model"] == "my/vision-model"
    parts = payload["messages"][0]["content"]
    image_part = next(p for p in parts if p.get("type") == "image_url")
    url = image_part["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == PNG_BYTES


@pytest.mark.parametrize(
    "filename,data,mime,title",
    [
        ("题目截图.png", PNG_BYTES, "image/png", "题目截图"),
        ("笔记照片.jpg", JPG_BYTES, "image/jpeg", "笔记照片"),
    ],
)
def test_upload_image_import_uses_ocr_text(client, filename, data, mime, title):
    resp = client.post(
        "/api/imports",
        files={"file": (filename, data, mime)},
        data={"new_map_title": f"{title}导入", "graph_type": "knowledge", "type_source": "user"},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    import_id = payload["import_id"]
    bundle = client.get(f"/api/imports/{import_id}").json()
    assert bundle["status"] == "awaiting_review", bundle.get("error")
    assert len(bundle["concepts"]) > 0

    docs = client.get("/api/documents").json()["documents"]
    doc = next(d for d in docs if d["filename"] == filename)
    assert doc["title"] == title
    text = client.get(f"/api/documents/{doc['id']}/text").json()["text"]
    assert text == mock_llm.MOCK_OCR_TEXT.strip()


def test_image_upload_size_limit(client, monkeypatch):
    monkeypatch.setattr("app.main.MAX_IMAGE_UPLOAD_BYTES", 1024 * 1024)
    big = PNG_BYTES + b"\x00" * (1024 * 1024)
    resp = client.post(
        "/api/imports",
        files={"file": ("超大截图.png", big, "image/png")},
        data={"new_map_title": "过大图片", "graph_type": "knowledge"},
    )
    assert resp.status_code == 400
    assert "超过 1 MB" in resp.json()["detail"]


def test_version_is_1_0_and_vision_model_exposed(client):
    assert app_pkg.__version__ == "1.0.0"
    status = client.get("/api/status").json()
    assert status["version"] == "1.0.0"
    assert status["vision_model"]
