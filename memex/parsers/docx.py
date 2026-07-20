"""
MEMEX2.0 DOCX 解析器

策略（从 memex_engine._load_docx_with_zip 移植 + python-docx 增强）：
1. 优先 python-docx：段落按样式识别标题层级（Heading 1/2/3），
   表格转 markdown 表，保留结构。
2. python-docx 失败/不可用 → 回退 zipfile 直接解析 word/document.xml
   （与现有引擎等价，提取 w:t 文本 + w:tbl 表格）。

异常隔离：两层都失败抛 RuntimeError，由 worker 转 FAILED 状态。
"""

from __future__ import annotations

import re
import zipfile
from typing import List, Tuple, Dict, Any
from xml.etree import ElementTree

from ..models import SourceDocument
from .base import BaseParser
from ._chunker import chunk_documents

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _load_docx_with_python_docx(file_path: str) -> Tuple[str, Dict[str, Any]]:
    """用 python-docx 解析，段落带标题层级标记。

    把标题（Heading 1/2/3...）转成 markdown # 标记，
    让下游 _chunker 的 MarkdownHeaderTextSplitter 能识别层级。
    """
    import docx  # python-docx
    from docx.document import Document as _Document

    document = docx.Document(file_path)
    parts: List[str] = []
    for para in document.paragraphs:
        text = (para.text or "").strip()
        if not text:
            continue
        style = (para.style.name or "").lower() if para.style else ""
        if style.startswith("heading"):
            # Heading 1 → #, Heading 2 → ## ...
            try:
                level = int(re.search(r"\d+", style).group())
            except (AttributeError, ValueError):
                level = 1
            parts.append(f"{'#' * max(1, min(level, 6))} {text}")
        else:
            parts.append(text)

    # 表格转 markdown 表
    for table in document.tables:
        rows = []
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
            if cells:
                rows.append("| " + " | ".join(cells) + " |")
        if rows:
            parts.append("\n".join(rows))

    full = "\n\n".join(p for p in parts if p)
    return full, {"source": file_path, "parser": "python_docx"}


def _load_docx_with_zip(file_path: str) -> Tuple[str, Dict[str, Any]]:
    """zipfile 回退：直接解析 word/document.xml，提取 w:t 文本 + w:tbl 表格。

    与 memex_engine._load_docx_with_zip 等价（无标题层级，纯文本流）。
    """
    namespaces = {"w": _W_NS}
    parts = []
    with zipfile.ZipFile(file_path) as archive:
        for name in archive.namelist():
            if not name.startswith("word/") or not name.endswith(".xml"):
                continue
            if not (
                name == "word/document.xml"
                or name.startswith("word/header")
                or name.startswith("word/footer")
            ):
                continue
            root = ElementTree.fromstring(archive.read(name))
            for paragraph in root.findall(".//w:p", namespaces):
                texts = [
                    node.text
                    for node in paragraph.findall(".//w:t", namespaces)
                    if node.text
                ]
                if texts:
                    parts.append("".join(texts))
            for table in root.findall(".//w:tbl", namespaces):
                rows = []
                for row in table.findall(".//w:tr", namespaces):
                    cells = []
                    for cell in row.findall(".//w:tc", namespaces):
                        cell_text = "".join(
                            node.text
                            for node in cell.findall(".//w:t", namespaces)
                            if node.text
                        )
                        if cell_text:
                            cells.append(cell_text)
                    if cells:
                        rows.append(" | ".join(cells))
                if rows:
                    parts.append("\n".join(rows))
    text = "\n\n".join(part.strip() for part in parts if part.strip())
    return text, {"source": file_path, "parser": "docx_zip"}


class DOCXParser(BaseParser):
    """Word 解析器（python-docx 优先，zipfile 回退）。"""

    SUPPORTED_TYPES = {"docx"}
    PARSER_NAME = "docx"

    def __init__(self, chunk_size: int = 1000, chunk_overlap: int = 150):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    def parse(self, doc: SourceDocument) -> SourceDocument:
        text = ""
        meta: Dict[str, Any] = {"source": doc.raw_store_path}
        errors: List[str] = []

        # 第一层：python-docx（能识别标题层级）
        try:
            text, meta = _load_docx_with_python_docx(doc.raw_store_path)
        except Exception as exc:
            errors.append(f"python_docx: {exc}")

        # 第二层：zipfile 回退
        if not text:
            try:
                text, meta = _load_docx_with_zip(doc.raw_store_path)
                if text:
                    doc.metadata["docx_fallback"] = "zipfile"
            except zipfile.BadZipFile as exc:
                errors.append(f"docx_zip: {exc}")
                raise RuntimeError(
                    f"docx 不是有效 zip：{doc.raw_store_path} ({'; '.join(errors)})"
                ) from exc
            except Exception as exc:
                errors.append(f"docx_zip: {exc}")

        if not text.strip():
            raise RuntimeError(f"docx 解析失败：{'; '.join(errors) or '无文本'}")

        sections, chunks = chunk_documents(
            doc,
            [(text, meta)],
            self.chunk_size,
            self.chunk_overlap,
        )
        if not chunks:
            raise RuntimeError("docx 切分后无可用 chunk")

        doc.sections = sections
        doc.chunks = chunks
        doc.parser_name = self.PARSER_NAME
        return doc
