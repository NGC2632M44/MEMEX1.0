"""
MEMEX2.0 PDF 解析器

策略（从 memex_engine._load_pdf_with_fitz 移植并增强）：
1. PyMuPDF 逐页提取 blocks，按 (y, x) 排序还原阅读顺序。
2. 每页带 page 元数据，下游切分时保留页码到 section.metadata。
3. 内嵌图片计数：若某页有图片但无可提取文本，标记 visual_marker，
   后续 OCR/VLM 阶段处理（当前 PaddleOCR 未装，仅标记不 OCR）。
4. TOC：若 PDF 有目录，生成一级 Section 标题树。

异常隔离：fitz 解析失败抛 RuntimeError，由 worker 转 FAILED 状态。
"""

from __future__ import annotations

import re
from typing import List, Tuple, Dict, Any

import fitz

from ..models import SourceDocument
from .base import BaseParser
from ._chunker import chunk_documents

_VISUAL_MARKER = "[PDF_PAGE_VISUALS]"


def _load_pdf_pages(file_path: str) -> Tuple[List[str], Dict[int, int]]:
    """逐页提取文本，返回 (每页文本列表, 每页内嵌图片数)。

    与 memex_engine._load_pdf_with_fitz 等价的 blocks 排序逻辑。
    """
    pages: List[str] = []
    image_counts: Dict[int, int] = {}
    pdf = fitz.open(file_path)
    try:
        for page_num in range(len(pdf)):
            page = pdf.load_page(page_num)
            blocks = page.get_text("blocks")
            blocks.sort(key=lambda item: (round(item[1], 1), round(item[0], 1)))
            text = "\n".join(
                block[4].strip()
                for block in blocks
                if len(block) > 4 and block[4].strip()
            )
            image_count = len(page.get_images(full=True))
            image_counts[page_num] = image_count
            if image_count:
                text = (
                    f"{text}\n\n{_VISUAL_MARKER} page={page_num + 1}; "
                    f"embedded_images={image_count}; visual_content_requires_source_preview"
                ).strip()
            pages.append(text)
    finally:
        pdf.close()
    return pages, image_counts


def _load_toc(file_path: str) -> List[Tuple[int, str, int]]:
    """读取 PDF 目录（若存在），返回 [(level, title, page), ...]。"""
    toc: List[Tuple[int, str, int]] = []
    pdf = fitz.open(file_path)
    try:
        raw_toc = pdf.get_toc(simple=True) or []
        for level, title, page in raw_toc:
            if title and title.strip():
                toc.append((level, title.strip(), page))
    except Exception:
        toc = []
    finally:
        pdf.close()
    return toc


class PDFParser(BaseParser):
    """PDF 解析器（PyMuPDF 文本流 + 结构 + 图片标记）。"""

    SUPPORTED_TYPES = {"pdf"}
    PARSER_NAME = "pdf"

    def __init__(self, chunk_size: int = 1000, chunk_overlap: int = 150):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    def parse(self, doc: SourceDocument) -> SourceDocument:
        try:
            pages, image_counts = _load_pdf_pages(doc.raw_store_path)
        except Exception as exc:
            raise RuntimeError(f"PDF 解析失败（PyMuPDF）：{exc}") from exc

        # TOC 写入元数据，供后续章节导航
        try:
            toc = _load_toc(doc.raw_store_path)
            if toc:
                doc.metadata["toc"] = [{"level": lv, "title": t, "page": p} for lv, t, p in toc]
        except Exception:
            pass

        # 过滤纯空页但保留 visual_marker 页（让切分器把图片占位标记也切进去）
        documents: List[Tuple[str, Dict[str, Any]]] = []
        total_images = 0
        for page_num, text in enumerate(pages):
            if not text:
                continue
            total_images += image_counts.get(page_num, 0)
            documents.append(
                (text, {"source": doc.raw_store_path, "page": page_num, "parser": "fitz_blocks"})
            )

        if not documents:
            raise RuntimeError("PDF 无可提取文本（可能是扫描件，需 OCR 支持）")

        doc.metadata["page_count"] = len(pages)
        doc.metadata["total_embedded_images"] = total_images

        sections, chunks = chunk_documents(
            doc,
            documents,
            self.chunk_size,
            self.chunk_overlap,
        )
        if not chunks:
            raise RuntimeError("PDF 切分后无可用 chunk")

        doc.sections = sections
        doc.chunks = chunks
        doc.parser_name = self.PARSER_NAME
        return doc
