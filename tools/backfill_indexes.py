"""
MEMEX2.0 新管线索引回填

旧引擎已把 658 文档索引进 Qdrant（~60k 点，与新管线同库同 collection），
但新管线的 SQLite/BM25/关系图三路索引是空的。本脚本从 Qdrant scroll
全量点，回填新管线三路索引，让 HybridSearch 能用到全库。

策略：
1. 从 qdrant_storage scroll 每个 collection 的全部点（按 source_path 聚合）
2. 每个文档：构造 SourceDocument（chunks 来自 Qdrant payload）→ 域 = collection 名
3. 写 MetadataIndex（SQLite documents + chunks）
4. 写 KeywordIndex（BM25，逐文档 index_document）
5. 写 GraphIndex（add_document + derive_relations，共享 tag/wikilink/author）
   注：旧 Qdrant 点没有 tag/wikilink metadata，关系图只能基于内容关键词派生，
       或先空关系图，后续 daemon 增量时再建。这里只建文档节点 + SQLite/BM25。

用法：
    python tools/backfill_indexes.py              # 全量回填
    python tools/backfill_indexes.py --limit 50   # 只回填前 50 个（测试）
    python tools/backfill_indexes.py --dry-run    # 只统计不写
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from collections import defaultdict
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from qdrant_client import QdrantClient

from memex.models import SourceDocument, DocStatus, Chunk, Section
from memex.index.metadata import MetadataIndex
from memex.index.keyword import KeywordIndex
from memex.index.graph import GraphIndex


COLLECTIONS = ["MEMEX_SCIENCE", "MEMEX_HUMANITIES", "MEMEX_NOTEBOOK"]
DOMAIN_CN = {"SCIENCE": "科学文献", "HUMANITIES": "文哲社科", "NOTEBOOK": "个人笔记"}


def scroll_all_sources(client, collection):
    """scroll 某 collection 全部点，按 source_path 聚合成 {source_path: [points]}。"""
    by_source = defaultdict(list)
    pts, offset = client.scroll(collection_name=collection, limit=512, with_payload=True)
    total = 0
    while pts:
        for p in pts:
            md = p.payload.get("metadata", {})
            sp = md.get("source_path") or md.get("source_file") or "unknown"
            by_source[sp].append((p.id, p.payload))
            total += 1
        if not offset:
            break
        pts, offset = client.scroll(
            collection_name=collection, limit=512, offset=offset, with_payload=True
        )
    return by_source, total


def points_to_doc(source_path, points, domain, collection):
    """把同 source_path 的 Qdrant 点聚合成 SourceDocument。

    用 manifest 的 chunk_id（来自点 id）作 doc 的 chunks；
    raw_store_path 用 Archive/ + filename（旧引擎归档位置）。

    doc_id 用 **(collection, source_path) 联合派生**（P28 修法）：
        uuid5(NAMESPACE_URL, f"memex:{collection}:{source_path}")

    原来只用 source_path，导致 170 个跨域 source_path（同一文件在两域有
    不同切分，内容不重叠）被合成同一个 doc_id，后写 collection 的 chunks
    在 SQLite/BM25 覆盖先写的（633→463）。改用联合键后，跨域不同切分各自
    独立成文档节点（463→633），BM25 召回更全。Qdrant 向量检索不受影响
    （始终按 collection 分库查，本来就不丢点）。

    file_hash 同样用联合键，避免 MetadataIndex 的 idx_documents_hash 去重
    把跨域文档判为同 hash。
    """
    # filename
    filename = os.path.basename(source_path)
    # raw_store_path：旧引擎归档在 Archive/ 下
    raw_store_path = os.path.join(str(PROJECT_ROOT / "Archive"), filename)

    # doc_id 用 (collection, source_path) 联合派生（跨域独立）
    doc_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"memex:{collection}:{source_path}"))
    first_id = points[0][0] if points else doc_id

    chunks = []
    section_id = f"sec-{doc_id[:8]}"
    parent_hash_cache = {}
    for pid, payload in points:
        meta = payload.get("metadata", {})
        content = payload.get("page_content", "")
        if not content.strip():
            continue
        parent_hash = meta.get("parent_hash") or ""
        header_path = meta.get("parent_header") or meta.get("header_path") or ""
        chunk = Chunk(
            chunk_id=str(pid),
            doc_id=doc_id,
            section_id=section_id,
            content=content,
            chunk_type="text",
            parent_hash=parent_hash,
            header_path=header_path,
            position=meta.get("position") or 0,
            metadata={
                "chunk_hash": meta.get("chunk_hash", ""),
                "sub_index": meta.get("sub_index", 0),
                "header_path": header_path,
                "source_file": filename,
                "source_path": source_path,
                "domain": domain,
                "page": meta.get("page"),
            },
        )
        chunks.append(chunk)
    if not chunks:
        return None

    # 一个根 section
    section = Section(
        section_id=section_id, doc_id=doc_id, level=1, section_type="heading",
        title=filename, content=chunks[0].content, start_pos=None, end_pos=None,
        page_num=chunks[0].metadata.get("page"),
        metadata={"parent_hash": chunks[0].parent_hash or ""},
    )

    return SourceDocument(
        doc_id=doc_id,
        origin_path=raw_store_path,
        raw_store_path=raw_store_path,
        filename=filename,
        file_type="legacy",
        mime_type="application/octet-stream",
        size_bytes=0,
        file_hash=f"{collection}:{source_path}",
        created_at=datetime(2026, 7, 1),
        modified_at=datetime(2026, 7, 1),
        indexed_at=datetime.now(),
        status=DocStatus.INDEXED,
        metadata={"domain": domain, "legacy": True, "collection": collection},
        sections=[section],
        chunks=chunks,
        parser_name="backfill",
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="回填新管线 SQLite/BM25/关系图索引")
    parser.add_argument("--limit", type=int, default=0, help="每 collection 最多回填文档数（0=全部）")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写")
    parser.add_argument("--no-graph", action="store_true", help="跳过关系图（无 tag/wikilink 时）")
    parser.add_argument("--reset", action="store_true",
                        help="回填前清空三路索引（SQLite/BM25/relations），用于联合 doc_id 重填")
    parser.add_argument("--config", default=str(PROJECT_ROOT / "config.json"))
    args = parser.parse_args(argv)

    with open(args.config, "r", encoding="utf-8") as f:
        config = json.load(f)

    db_path = os.path.join(str(PROJECT_ROOT), "qdrant_storage")
    client = QdrantClient(path=db_path)

    mi = MetadataIndex(config)
    ki = KeywordIndex(config)
    gi = GraphIndex(config)

    if args.reset:
        # 清空三路索引：重置 SQLite 表 + 清空 BM25 内存 + 清空 graph 内存
        print("重置：清空 SQLite documents/chunks + BM25 + relations")
        with mi._lock:
            mi.conn.execute("DELETE FROM chunks")
            mi.conn.execute("DELETE FROM documents")
            mi.conn.commit()
        ki.doc_freq.clear()
        ki.term_freq.clear()
        ki.chunk_len.clear()
        ki.chunk_doc.clear()
        ki.chunk_content.clear()
        ki.doc_chunks.clear()
        gi.graph.clear()
        gi._doc_features.clear()
        # 持久化文件也清空
        import json as _json
        Path(gi.persist_path).write_text("", encoding="utf-8")
        print("重置完成")

    total_docs = 0
    total_chunks = 0
    t0 = time.time()

    for collection in COLLECTIONS:
        domain = collection.replace("MEMEX_", "")
        print(f"\n=== {collection} ({domain}) ===")
        by_source, n_pts = scroll_all_sources(client, collection)
        print(f"  scroll {n_pts} 点 / {len(by_source)} 源文档")

        count = 0
        for source_path, points in by_source.items():
            if args.limit and count >= args.limit:
                break
            doc = points_to_doc(source_path, points, domain, collection)
            if not doc:
                continue
            if not args.dry_run:
                # SQLite
                mi.upsert_document(doc, domain=domain)
                mi.upsert_chunks(doc)
                # BM25
                ki.index_document(doc)
                # 关系图（仅节点；无 tag/wikilink 跳过派生）
                if not args.no_graph:
                    gi.add_document(doc)
            total_docs += 1
            total_chunks += len(doc.chunks)
            count += 1
            if count % 50 == 0:
                print(f"  已处理 {count}/{len(by_source)}...")
        print(f"  {collection} 完成: {count} 文档")

    if not args.dry_run:
        ki.save()
        if not args.no_graph:
            gi.derive_relations()
            gi.save()

    client.close()
    mi.close()

    elapsed = time.time() - t0
    mode = "dry-run" if args.dry_run else "已写入"
    print(f"\n{mode}：{total_docs} 文档 / {total_chunks} chunks / {elapsed:.1f}s")
    if not args.dry_run:
        print("SQLite: data/memex.db")
        print("BM25: data/keyword_index.json")
        if not args.no_graph:
            print("关系图: data/relations.jsonl（仅节点，无 tag 派生关系）")


if __name__ == "__main__":
    main()
