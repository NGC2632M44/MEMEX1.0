"""
MEMEX2.0 EPUB 解析器

策略（从 memex_engine._load_epub_with_fitz + _load_epub_with_zipfile 移植）：
1. 优先用 PyMuPDF(fitz) 解析（支持 epub），逐页提取文本。
2. fitz 失败/卡死/返回空 → 回退 zipfile 直接读 zip 内 HTML/XHTML 文件，
   去标签保留正文文本（与现有引擎等价回退，因 ebooklib 未安装）。

异常隔离：两层都失败抛 RuntimeError，由 worker 转 FAILED 状态。
"""

from __future__ import annotations

import html as html_mod
import re
import zipfile
from typing import List, Tuple, Dict, Any

import fitz

from ..models import SourceDocument
from .base import BaseParser
from ._chunker import chunk_documents


def _load_epub_with_fitz(file_path: str) -> List[Tuple[str, Dict[str, Any]]]:
    """用 PyMuPDF 读 epub，逐页返回 (文本, 元数据)。"""
    docs: List[Tuple[str, Dict[str, Any]]] = []
    book = fitz.open(file_path)
    try:
        for page_num in range(len(book)):
            text = book.load_page(page_num).get_text("text").strip()
            if text:
                docs.append((text, {"source": file_path, "page": page_num, "parser": "fitz_epub"}))
    finally:
        book.close()
    return docs


def _load_epub_with_zipfile(file_path: str) -> List[Tuple[str, Dict[str, Any]]]:
    """zipfile 回退：直接读 epub 内 HTML/XHTML 文件，去标签保留正文。

    epub 本质是 zip 包，跳过 CSS/图片/元数据。
    与 memex_engine._load_epub_with_zipfile 等价。
    """
    docs: List[Tuple[str, Dict[str, Any]]] = []
    with zipfile.ZipFile(file_path, "r") as zf:
        html_files = sorted(
            n for n in zf.namelist()
            if n.lower().endswith((".html", ".xhtml", ".htm"))
        )
        for idx, name in enumerate(html_files):
            try:
                raw = zf.read(name).decode("utf-8", errors="replace")
                text = re.sub(r"<script[\s\S]*?</script>", "", raw, flags=re.IGNORECASE)
                text = re.sub(r"<style[\s\S]*?</style>", "", text, flags=re.IGNORECASE)
                text = re.sub(r"<[^>]+>", " ", text)
                text = html_mod.unescape(text)
                text = re.sub(r"\s+", " ", text).strip()
                if len(text) > 20:
                    docs.append(
                        (text, {"source": file_path, "page": idx, "parser": "zipfile_epub", "epub_file": name})
                    )
            except Exception:
                continue
    return docs


class EPUBParser(BaseParser):
    """EPUB 解析器（fitz 优先，zipfile 回退）。"""

    SUPPORTED_TYPES = {"epub"}
    PARSER_NAME = "epub"

    def __init__(self, chunk_size: int = 1000, chunk_overlap: int = 150):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    def parse(self, doc: SourceDocument) -> SourceDocument:
        documents: List[Tuple[str, Dict[str, Any]]] = []
        errors: List[str] = []

        # 第一层：fitz
        try:
            documents = _load_epub_with_fitz(doc.raw_store_path)
        except Exception as exc:
            errors.append(f"fitz_epub: {exc}")

        # 第二层：zipfile 回退
        if not documents:
            try:
                documents = _load_epub_with_zipfile(doc.raw_store_path)
                if documents:
                    doc.metadata["epub_fallback"] = "zipfile"
            except zipfile.BadZipFile as exc:
                errors.append(f"zipfile_epub: {exc}")
                raise RuntimeError(f"epub 不是有效 zip：{doc.raw_store_path} ({'; '.join(errors)})") from exc
            except Exception as exc:
                errors.append(f"zipfile_epub: {exc}")

        if not documents:
            raise RuntimeError(f"epub 解析失败：{'; '.join(errors) or '未知错误'}")

        sections, chunks = chunk_documents(
            doc,
            documents,
            self.chunk_size,
            self.chunk_overlap,
        )
        if not chunks:
            raise RuntimeError("epub 切分后无可用 chunk")

        doc.sections = sections
        doc.chunks = chunks
        doc.parser_name = self.PARSER_NAME
        return doc
