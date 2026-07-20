"""
MEMEX2.0 关联检索模块

基于 GraphIndex 关系图，给定 doc_id/entity/主题，返回关联文档列表：
- 同作者（same_author）
- 同主题（same_topic）
- 同时间（same_time）
- 显式引用（cites / relates_to）

适合：
- "和这篇论文同主题的文档"
- "史铁生 还写过哪些"
- "这篇引用了谁"
"""

from __future__ import annotations

from typing import List, Dict, Any, Optional, Set

from ..index.graph import (
    GraphIndex, REL_CITES, REL_RELATES_TO,
    REL_SAME_TOPIC, REL_SAME_AUTHOR, REL_SAME_TIME, REL_CONTAINS,
)
from ..index.metadata import MetadataIndex


class RelationSearch:
    """关联检索（GraphIndex）。"""

    def __init__(self, graph_index: GraphIndex, metadata_index: MetadataIndex,
                 config: dict):
        self.gi = graph_index
        self.mi = metadata_index
        self.config = config

    def related_docs(self, doc_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        """获取与某文档关联的所有文档（按关系强度排序）。"""
        neighbors = self.gi.get_related_docs(doc_id, limit=limit)
        return self._enrich(neighbors)

    def same_author(self, doc_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        """同作者的文档。"""
        neighbors = self.gi.get_neighbors(
            doc_id, relation_types={REL_SAME_AUTHOR})
        neighbors.sort(key=lambda x: x.get("strength", 0), reverse=True)
        return self._enrich(neighbors[:limit])

    def same_topic(self, doc_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        """同主题（共享 tag/wikilink）的文档。"""
        neighbors = self.gi.get_neighbors(
            doc_id, relation_types={REL_SAME_TOPIC})
        neighbors.sort(key=lambda x: x.get("strength", 0), reverse=True)
        return self._enrich(neighbors[:limit])

    def same_time(self, doc_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        """同月入库的文档。"""
        neighbors = self.gi.get_neighbors(
            doc_id, relation_types={REL_SAME_TIME})
        neighbors.sort(key=lambda x: x.get("strength", 0), reverse=True)
        return self._enrich(neighbors[:limit])

    def citations(self, doc_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        """该文档显式引用的文档（cites / relates_to）。"""
        neighbors = self.gi.get_neighbors(
            doc_id, relation_types={REL_CITES, REL_RELATES_TO})
        neighbors.sort(key=lambda x: x.get("strength", 0), reverse=True)
        return self._enrich(neighbors[:limit])

    def find_by_topic(self, topic: str, limit: int = 20) -> List[Dict[str, Any]]:
        """按主题/关键词查找所有相关文档。

        遍历图节点，找 metadata 里 tag/wikilink 含该主题的文档。
        """
        results = []
        for node_id in list(self.gi.graph.nodes):
            meta = self.mi.get_document(node_id)
            if not meta:
                continue
            import json as _json
            try:
                m = _json.loads(meta.get("metadata_json") or "{}")
            except _json.JSONDecodeError:
                m = {}
            tags = (m.get("tags") or [])
            wikilinks = (m.get("wikilinks") or [])
            haystack = ",".join(str(x) for x in tags + wikilinks)
            if topic.lower() in haystack.lower():
                results.append(meta)
                if len(results) >= limit:
                    break
        return results

    # ── 内部 ──────────────────────────────────────────────────

    def _enrich(self, neighbors: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """把邻居关系补上文档元数据（filename/file_type/domain）。"""
        enriched = []
        for n in neighbors:
            doc_id = n.get("doc_id")
            if not doc_id:
                continue
            meta = self.mi.get_document(doc_id) or {}
            enriched.append({
                "doc_id": doc_id,
                "relation_type": n.get("relation_type"),
                "strength": n.get("strength", 0),
                "evidence": n.get("evidence", ""),
                "filename": meta.get("filename"),
                "file_type": meta.get("file_type"),
                "domain": meta.get("domain"),
            })
        return enriched
