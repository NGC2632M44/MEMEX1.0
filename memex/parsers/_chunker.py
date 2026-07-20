"""
MEMEX2.0 结构感知切分器

从 memex_engine._split_documents 移植，输出适配新数据模型
(Section + Chunk)，而非 langchain Document。

策略（与现有引擎等价，保证检索/小到大扩展兼容）：
1. MarkdownHeaderTextSplitter 按 #/##/###/#### 先切成"父段"（带标题上下文）。
   非结构化纯文本会回退成单整块。
2. 每个父段生成一个 Section，section_id 由 (doc_id, parent_hash) 稳定生成。
3. 父段内代码块（``` 围栏）抽出单独成块，不参与小切分（保护代码完整性）。
4. 父段剩余文本用 RecursiveCharacterTextSplitter 切成小块（检索粒度）。
5. 每个小块记录 parent_hash（回取完整父段）+ header_path（标题路径）+ position。
"""

from __future__ import annotations

import re
from typing import List, Tuple, Dict, Any

from langchain_core.documents import Document as LcDocument
from langchain_text_splitters import (
    MarkdownHeaderTextSplitter,
    RecursiveCharacterTextSplitter,
)

from ..models import SourceDocument, Section, Chunk
from ..utils.hash import text_hash, chunk_id, stable_uuid


def _make_parent_splitter() -> MarkdownHeaderTextSplitter:
    return MarkdownHeaderTextSplitter(
        headers_to_split_on=[
            ("#", "h1"),
            ("##", "h2"),
            ("###", "h3"),
            ("####", "h4"),
        ],
        strip_headers=False,
    )


def _make_small_splitter(chunk_size: int, chunk_overlap: int) -> RecursiveCharacterTextSplitter:
    return RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        separators=[
            "\n\n", "\n",
            "。", "！", "？", "；",
            ". ", "! ", "? ", "; ",
            "，", ",", " ",
            "",
        ],
        keep_separator=True,
    )


def chunk_documents(
    doc: SourceDocument,
    documents: List[Tuple[str, Dict[str, Any]]],
    chunk_size: int = 1000,
    chunk_overlap: int = 150,
) -> Tuple[List[Section], List[Chunk]]:
    """把解析器产出的 (文本, 元数据) 列表切成 Section + Chunk。

    Args:
        doc: 所属文档（取 doc_id / raw_store_path）。
        documents: 每项为 (page_content, metadata_dict)；metadata 至少含 source。
        chunk_size / chunk_overlap: 小块切分参数，与 config.json local_model 对齐。

    Returns:
        (sections, chunks)。sections 为父段（标题块），chunks 为可检索小块，
        每个 chunk.section_id 指向其父 section，chunk.parent_hash 指向父段内容指纹。
    """
    parent_splitter = _make_parent_splitter()
    small_splitter = _make_small_splitter(chunk_size, chunk_overlap)

    sections: List[Section] = []
    chunks: List[Chunk] = []
    chunk_position = 0  # 全文档连续序号

    for doc_idx, (text, base_meta) in enumerate(documents):
        if not text or not text.strip():
            continue
        # 用显式 header 切分；无 header 的纯文本回退成单整块
        try:
            parent_docs = parent_splitter.split_text(text)
        except Exception:
            parent_docs = [LcDocument(page_content=text, metadata=dict(base_meta))]

        for pidx, parent in enumerate(parent_docs):
            parent_content = re.sub(r"\n{3,}", "\n\n", parent.page_content).strip()
            if not parent_content:
                continue

            parent_hash = text_hash(parent_content)
            header_path = " / ".join(
                str(parent.metadata.get(k, "")).strip()
                for k in ("h1", "h2", "h3", "h4")
                if parent.metadata.get(k)
            )

            # 父段即一个 Section
            sec = Section(
                section_id=stable_uuid(doc.doc_id, parent_hash),
                doc_id=doc.doc_id,
                level=_infer_level(parent.metadata),
                section_type="heading" if header_path else "paragraph",
                title=header_path.split(" / ")[-1] if header_path else None,
                content=parent_content,
                start_pos=None,
                end_pos=None,
                page_num=base_meta.get("page"),
                parent_id=None,
                children=[],
                metadata={"parent_hash": parent_hash, "header_path": header_path},
            )
            sections.append(sec)

            # 代码块保护：抽出 ``` 围栏块，单独成块不参与小切分
            code_blocks: List[str] = []
            protected = re.sub(
                r"```[\s\S]*?```",
                lambda m: (code_blocks.append(m.group(0)) or "\x00CODEBLOCK\x00"),
                parent_content,
            )

            sub_chunks = small_splitter.split_text(protected)
            # 代码块作为额外 chunk 追加
            sub_chunks.extend(code_blocks)

            for cidx, sub in enumerate(sub_chunks):
                if isinstance(sub, LcDocument):
                    page_content = sub.page_content
                    sub_meta = dict(sub.metadata)
                else:
                    page_content = str(sub)
                    sub_meta = {}
                page_content = re.sub(r"\n{3,}", "\n\n", page_content).strip()
                if not page_content:
                    continue

                # 判断是否为代码块
                is_code = page_content.startswith("```") and page_content.endswith("```")
                chunk_hash_value = text_hash(page_content)
                merged_meta: Dict[str, Any] = {**base_meta, **sub_meta}
                merged_meta.update(
                    {
                        "chunk_hash": chunk_hash_value,
                        "parent_hash": parent_hash,
                        "parent_header": header_path,
                        "sub_index": cidx,
                        "header_path": header_path,
                    }
                )

                ch = Chunk(
                    chunk_id=chunk_id(doc.raw_store_path, chunk_hash_value),
                    doc_id=doc.doc_id,
                    section_id=sec.section_id,
                    content=page_content,
                    chunk_type="code" if is_code else "text",
                    parent_hash=parent_hash,
                    header_path=header_path,
                    position=chunk_position,
                    metadata=merged_meta,
                )
                chunks.append(ch)
                sec.children.append(ch.chunk_id)
                chunk_position += 1

    return sections, chunks


def _infer_level(parent_meta: Dict[str, Any]) -> int:
    """从 markdown header 元数据推断层级。"""
    if parent_meta.get("h4"):
        return 4
    if parent_meta.get("h3"):
        return 3
    if parent_meta.get("h2"):
        return 2
    if parent_meta.get("h1"):
        return 1
    return 0
