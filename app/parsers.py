"""文档解析：把 .txt / .md / .docx / .png / .jpg 字节流转成纯文本（图片先经视觉模型识别文字）。"""

from __future__ import annotations

import io
from pathlib import Path

from .constants import ALLOWED_DOC_EXTENSIONS, IMAGE_DOC_EXTENSIONS
from .errors import BadInput

# 图片扩展名 → (MIME, 文件头魔数, 格式名)
_IMAGE_TYPES = {
    ".png": ("image/png", b"\x89PNG\r\n\x1a\n", "PNG"),
    ".jpg": ("image/jpeg", b"\xff\xd8\xff", "JPEG"),
    ".jpeg": ("image/jpeg", b"\xff\xd8\xff", "JPEG"),
}

# 图片导入时的 OCR 提示词：只要文字本身，后续再按所选类型抽取概念
IMAGE_OCR_PROMPT = (
    "你是一个 OCR 文字识别助手。请把这张图片里的全部可读文字完整提取出来：\n"
    "1. 按从上到下、从左到右的阅读顺序输出，保留原有段落与换行；\n"
    "2. 数学公式用 $...$ 的 LaTeX 表示；表格按行列转成纯文本；\n"
    "3. 只输出提取到的文字本身，不要添加标题、编号、解释或任何额外说明。"
)


class ParseError(BadInput):
    """文档无法解析。"""


def extract_text(filename: str, data: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_DOC_EXTENSIONS:
        allowed = "、".join(ALLOWED_DOC_EXTENSIONS)
        raise ParseError(f"暂不支持 {suffix or '无扩展名'} 文件，目前支持：{allowed}")

    is_image = suffix in IMAGE_DOC_EXTENSIONS
    if is_image:
        text = _extract_image(data, suffix)
    elif suffix == ".docx":
        text = _extract_docx(data)
    else:
        text = _decode_text(data)

    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        if is_image:
            raise ParseError("图片里没有识别到文字，请换一张更清晰的图片后重试")
        raise ParseError("文档内容为空，没有可抽取的文本")
    return text


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ParseError("无法识别文本编码，请将文件另存为 UTF-8 后重试")


def _extract_image(data: bytes, suffix: str) -> str:
    mime, magic, label = _IMAGE_TYPES[suffix]
    if not data.startswith(magic):
        raise ParseError(f"文件内容不是有效的 {label} 图片，请确认文件没有损坏且扩展名与实际格式一致")
    from . import llm

    try:
        return llm.vision_ocr(data, mime, IMAGE_OCR_PROMPT)
    except llm.LLMError as exc:
        raise ParseError(f"图片文字识别失败：{exc}") from exc


def _extract_docx(data: bytes) -> str:
    try:
        from docx import Document
    except ImportError as exc:  # pragma: no cover - 依赖缺失属于环境问题
        raise ParseError("缺少 python-docx 依赖，请先运行 uv sync") from exc

    try:
        document = Document(io.BytesIO(data))
    except Exception as exc:
        raise ParseError("无法解析该 .docx 文件，请确认文件未损坏且未加密") from exc

    parts: list[str] = []
    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        if not text:
            continue
        # 保留 Word 标题样式，转成 Markdown 标题以便分块时识别章节边界
        style_name = (paragraph.style.name or "").lower() if paragraph.style else ""
        if style_name.startswith("heading"):
            digits = "".join(ch for ch in style_name if ch.isdigit())
            level = int(digits) if digits else 1
            text = "#" * max(1, min(level, 6)) + " " + text
        parts.append(text)
    return "\n\n".join(parts)
