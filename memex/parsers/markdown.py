"""
MEMEX2.0 Markdown / 笔记解析器

支持：
- YAML frontmatter（--- ... --- 块）→ doc.metadata
- 标题层级树（由 _chunker 的 MarkdownHeaderTextSplitter 处理）
- [[wikilinks]] 提取 → doc.metadata['wikilinks'] 列表（供双链导出）
- 代码块保护（``` 围栏整块保留，不参与小切分）
"""

from __future__ import annotations

import re
from typing import List, Tuple, Dict, Any

import yaml

from ..models import SourceDocument
from .base import BaseParser
from ._chunker import chunk_documents

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_WIKILINK_RE = re.compile(r"\[\[([^\[\]]+?)\]\]")


def _load_text_with_fallback(file_path: str) -> str:
    """多编码回退读取纯文本，与 memex_engine._load_text_with_fallback 等价。"""
    for encoding in ("utf-8", "utf-8-sig", "gb18030", "utf-16"):
        try:
            with open(file_path, "r", encoding=encoding) as f:
                return f.read()
        except UnicodeDecodeError:
            continue
    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
        return f.read()


def _extract_frontmatter(text: str) -> Tuple[str, Dict[str, Any]]:
    """分离 frontmatter 与正文。frontmatter 必须在文件最前面。"""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return text, {}
    raw_yaml = match.group(1)
    body = text[match.end():]
    try:
        meta = yaml.safe_load(raw_yaml) or {}
        if not isinstance(meta, dict):
            meta = {}
    except yaml.YAMLError:
        meta = {}
    return body, meta


def _extract_wikilinks(text: str) -> List[str]:
    """提取所有 [[wikilink]] 目标（去重保序）。"""
    seen, links = set(), []
    for m in _WIKILINK_RE.finditer(text):
        target = m.group(1).strip()
        if target and target not in seen:
            seen.add(target)
            links.append(target)
    return links


class MarkdownParser(BaseParser):
    """Markdown / Obsidian 笔记解析器。"""

    SUPPORTED_TYPES = {"markdown"}
    PARSER_NAME = "markdown"

    def __init__(self, chunk_size: int = 1000, chunk_overlap: int = 150):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    def parse(self, doc: SourceDocument) -> SourceDocument:
        text = _load_text_with_fallback(doc.raw_store_path)
        if not text.strip():
            raise RuntimeError("Markdown 解析结果为空")

        body, frontmatter = _extract_frontmatter(text)
        wikilinks = _extract_wikilinks(body)

        # 合并元数据：frontmatter 优先，再补 wikilinks
        if frontmatter:
            doc.metadata.update(frontmatter)
        doc.metadata["wikilinks"] = wikilinks

        # 切分（产出 sections + chunks）
        sections, chunks = chunk_documents(
            doc,
            [(body, {"source": doc.raw_store_path, "parser": "markdown"})],
            self.chunk_size,
            self.chunk_overlap,
        )
        if not chunks:
            raise RuntimeError("Markdown 切分后无可用 chunk")

        doc.sections = sections
        doc.chunks = chunks
        doc.parser_name = self.PARSER_NAME
        return doc
