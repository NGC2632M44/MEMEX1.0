"""
MEMEX2.0 向量索引模块

封装 Qdrant 客户端 + embedding，提供：
- init_collections()：建 MEMEX_SCIENCE/HUMANITIES/NOTEBOOK（size=1024, cosine）
- index_document(doc, domain)：批量 embed + upsert chunks
- delete_by_source(source_path)：清旧向量（重建/更新时）
- query(query_vector, domain, top_k)：向量检索

与 memex_engine 的 Qdrant 用法兼容：
- collection 名 MEMEX_{domain}
- chunk_id 由 (raw_store_path, chunk_hash) 稳定生成（见 utils/hash）
- payload.metadata 携带 source_path/source_file/domain/parent_hash/parent_header/page/sub_index
- 本地模式不支持并发写，所有写串行化（_write_lock）

切分粒度/超参对齐 config.local_model：
  chunk_size / chunk_overlap / per_collection_limit / embedding_batch_size
"""

from __future__ import annotations

import os
import threading
from typing import List, Optional, Dict, Any

from langchain_core.documents import Document as LcDocument
from langchain_huggingface import HuggingFaceEmbeddings
from qdrant_client import QdrantClient
from qdrant_client.http import models

from ..models import SourceDocument

COLLECTIONS = ["MEMEX_SCIENCE", "MEMEX_HUMANITIES", "MEMEX_NOTEBOOK"]
VECTOR_SIZE = 1024


def _collection_for_domain(domain: str) -> str:
    """域 → collection 名。未知域回退 NOTEBOOK。"""
    if domain in ("SCIENCE", "HUMANITIES", "NOTEBOOK"):
        return f"MEMEX_{domain}"
    return "MEMEX_NOTEBOOK"


class VectorIndex:
    """Qdrant 向量索引。"""

    def __init__(self, config: dict, embeddings: Optional[HuggingFaceEmbeddings] = None,
                 db_path: Optional[str] = None):
        """
        Args:
            config: config.json 解析结果
            embeddings: 已初始化的 HuggingFaceEmbeddings（None 时按 config 初始化）
            db_path: Qdrant 本地存储路径（None 时用 config system_config.base_workspace/qdrant_storage）
        """
        self.config = config
        sys_cfg = config.get("system_config", {})
        local_cfg = config.get("local_model", {})

        base_workspace = sys_cfg.get("base_workspace", os.getcwd())
        self.db_path = db_path or os.path.join(base_workspace, "qdrant_storage")
        self.embedding_batch_size = int(local_cfg.get("embedding_batch_size", 128))
        self.per_collection_limit = int(local_cfg.get("per_collection_limit", 25))

        # 清理残留锁文件（Qdrant 本地模式上次未正常关闭会留 .lock）
        lock_file = os.path.join(self.db_path, ".lock")
        if os.path.exists(lock_file):
            try:
                os.remove(lock_file)
            except OSError:
                pass

        self.client = QdrantClient(path=self.db_path)
        self.embeddings = embeddings or self._init_embeddings()
        self._write_lock = threading.Lock()
        self.init_collections()

    def _init_embeddings(self) -> HuggingFaceEmbeddings:
        sys_cfg = self.config.get("system_config", {})
        embed_path = sys_cfg.get(
            "embed_model_path",
            os.path.join(self.config.get("system_config", {}).get("base_workspace", os.getcwd()), "bge_model"),
        )
        device = "cuda"
        try:
            import torch
            if not torch.cuda.is_available():
                device = "cpu"
        except Exception:
            device = "cpu"
        return HuggingFaceEmbeddings(
            model_name=embed_path,
            model_kwargs={"device": device, "trust_remote_code": True},
            encode_kwargs={"normalize_embeddings": True, "batch_size": self.embedding_batch_size},
        )

    def init_collections(self):
        """确保三个 collection 存在（size=1024, cosine）。"""
        for collection in COLLECTIONS:
            try:
                self.client.get_collection(collection_name=collection)
            except Exception:
                self.client.create_collection(
                    collection_name=collection,
                    vectors_config=models.VectorParams(
                        size=VECTOR_SIZE,
                        distance=models.Distance.COSINE,
                    ),
                )

    def index_document(self, doc: SourceDocument, domain: str) -> int:
        """把文档的 chunks 批量 embed + upsert 到对应 collection。

        Args:
            doc: 已解析的文档（doc.chunks 非空）
            domain: SCIENCE / HUMANITIES / NOTEBOOK

        Returns:
            成功写入的 chunk 数
        """
        if not doc.chunks:
            return 0

        collection = _collection_for_domain(domain)
        # 先清旧向量（同 source_path），避免重复/陈旧
        self.delete_by_source(doc.raw_store_path, collection=collection)

        # 构造 langchain Document 列表，payload.metadata 携带检索所需字段
        lc_docs: List[LcDocument] = []
        ids: List[str] = []
        for ch in doc.chunks:
            meta = dict(ch.metadata)
            meta.update(
                {
                    "source_file": doc.filename,
                    "source_path": doc.raw_store_path,
                    "domain": domain,
                    "point_id": ch.chunk_id,
                    "chunk_id": ch.chunk_id,
                    "parent_hash": ch.parent_hash,
                    "parent_header": ch.header_path or "",
                    "header_path": ch.header_path or "",
                    "section_id": ch.section_id or "",
                    "chunk_type": ch.chunk_type,
                    "position": ch.position if ch.position is not None else 0,
                    "sub_index": meta.get("sub_index", 0),
                    "chunk_hash": meta.get("chunk_hash", ""),
                    "doc_id": doc.doc_id,
                    "parser": doc.parser_name or "",
                }
            )
            lc_docs.append(LcDocument(page_content=ch.content, metadata=meta))
            ids.append(ch.chunk_id)

        # 用 langchain_qdrant QdrantVectorStore 做 batch embed + upsert（与 memex_engine 等价）
        from langchain_qdrant import QdrantVectorStore

        vector_store = QdrantVectorStore(
            client=self.client,
            collection_name=collection,
            embedding=self.embeddings,
        )
        with self._write_lock:
            try:
                vector_store.add_documents(lc_docs, ids=ids)
            except TypeError:
                # 某些版本 add_documents 不接受 ids 参数
                vector_store.add_documents(lc_docs)
        return len(lc_docs)

    def delete_by_source(self, source_path: str, collection: Optional[str] = None):
        """按 source_path 删除某文档的所有向量。

        Args:
            source_path: 文档 raw_store_path
            collection: 指定 collection；None 时清所有三个
        """
        collections = [collection] if collection else COLLECTIONS
        filter_query = models.Filter(
            must=[
                models.FieldCondition(
                    key="metadata.source_path",
                    match=models.MatchValue(value=source_path),
                )
            ]
        )
        with self._write_lock:
            for coll in collections:
                try:
                    self.client.delete(
                        collection_name=coll,
                        points_selector=filter_query,
                    )
                except Exception:
                    # collection 不存在或无匹配，忽略
                    pass

    def query(self, query_text: str, domain: str = "HYBRID",
              top_k: Optional[int] = None) -> List[Any]:
        """向量检索。

        Args:
            query_text: 查询文本
            domain: SCIENCE/HUMANITIES/NOTEBOOK 单域，或 HYBRID 全域
            top_k: 每 collection 取数；None 时用 per_collection_limit

        Returns:
            ScoredPoint 列表（payload.metadata 含 source_path/parent_hash 等）
        """
        limit = top_k or self.per_collection_limit
        query_vector = self.embeddings.embed_query(query_text)

        if domain in ("SCIENCE", "HUMANITIES", "NOTEBOOK"):
            collections = [_collection_for_domain(domain)]
        else:
            collections = COLLECTIONS

        results: List[Any] = []
        for coll in collections:
            try:
                res = self.client.query_points(
                    collection_name=coll,
                    query=query_vector,
                    limit=limit,
                    with_payload=True,
                )
                results.extend(res.points)
            except Exception:
                continue
        return results

    def scroll_parents(self, collection: str, source_path: str,
                       parent_hashes: List[str], limit: int = 500) -> List[Any]:
        """按 source_path + 多 parent_hash 批量回取父段（small-to-big）。

        与 memex_engine._expand_to_parents 的批量查询逻辑等价。
        """
        if not parent_hashes:
            return []
        should_conditions = [
            models.FieldCondition(
                key="metadata.parent_hash",
                match=models.MatchValue(value=ph),
            )
            for ph in parent_hashes
        ]
        batch_filter = models.Filter(
            must=[
                models.FieldCondition(
                    key="metadata.source_path",
                    match=models.MatchValue(value=source_path),
                ),
            ],
            should=should_conditions,
        )
        try:
            found, _ = self.client.scroll(
                collection_name=collection,
                scroll_filter=batch_filter,
                limit=limit,
                with_payload=True,
            )
            return found
        except Exception:
            return []

    def close(self):
        """关闭 Qdrant 客户端（释放本地锁）。"""
        try:
            self.client.close()
        except Exception:
            pass
