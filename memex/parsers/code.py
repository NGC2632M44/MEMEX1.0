"""
MEMEX2.0 代码文件解析器

读取源码文件全文，按代码块（``` 围栏）逻辑整块保留，
chunk_type 标记为 code，便于后续用 code embedding 模型单独索引。

当前为轻量实现：整文件作为一个父段，内部代码块天然完整。
后续可接 tree-sitter 提取函数/类结构（config.json parsers.code.use_treesitter）。
"""

from __future__ import annotations

from ..models import SourceDocument
from .base import BaseParser
from ._chunker import chunk_documents
from .markdown import _load_text_with_fallback


class CodeParser(BaseParser):
    """代码文件解析器（py/js/ts 等）。"""

    SUPPORTED_TYPES = {"code"}
    PARSER_NAME = "code"

    def __init__(self, chunk_size: int = 1000, chunk_overlap: int = 150):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    def parse(self, doc: SourceDocument) -> SourceDocument:
        text = _load_text_with_fallback(doc.raw_store_path)
        if not text.strip():
            raise RuntimeError("代码文件解析结果为空")

        # 把整段代码包成 ``` 围栏块，让 _chunker 的代码块保护逻辑整块保留
        fenced = f"```{doc.metadata.get('language', '')}\n{text}\n```"

        sections, chunks = chunk_documents(
            doc,
            [(fenced, {"source": doc.raw_store_path, "parser": "code"})],
            self.chunk_size,
            self.chunk_overlap,
        )
        if not chunks:
            raise RuntimeError("代码切分后无可用 chunk")

        # 强制全部 chunk 标记为 code 类型
        for ch in chunks:
            ch.chunk_type = "code"

        doc.sections = sections
        doc.chunks = chunks
        doc.parser_name = self.PARSER_NAME
        return doc
