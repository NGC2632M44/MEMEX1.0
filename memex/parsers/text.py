"""
MEMEX2.0 纯文本解析器

处理 .txt / .log / .csv / .json 等无标题结构的文本。
切分时回退到单整块（MarkdownHeaderTextSplitter 对无 header 文本的行为），
再用 RecursiveCharacterTextSplitter 切成小块。
"""

from __future__ import annotations

from typing import List

from ..models import SourceDocument
from .base import BaseParser
from ._chunker import chunk_documents
from .markdown import _load_text_with_fallback


class TextParser(BaseParser):
    """纯文本解析器（txt/log/csv/json）。"""

    SUPPORTED_TYPES = {"text"}
    PARSER_NAME = "text"

    def __init__(self, chunk_size: int = 1000, chunk_overlap: int = 150):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    def parse(self, doc: SourceDocument) -> SourceDocument:
        text = _load_text_with_fallback(doc.raw_store_path)
        if not text.strip():
            raise RuntimeError("纯文本解析结果为空")

        sections, chunks = chunk_documents(
            doc,
            [(text, {"source": doc.raw_store_path, "parser": "text"})],
            self.chunk_size,
            self.chunk_overlap,
        )
        if not chunks:
            raise RuntimeError("纯文本切分后无可用 chunk")

        doc.sections = sections
        doc.chunks = chunks
        doc.parser_name = self.PARSER_NAME
        return doc
