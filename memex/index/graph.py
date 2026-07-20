"""
MEMEX2.0 关系图索引模块

用 NetworkX + JSONL 持久化文档/实体关系图。
- 节点：doc_id（type=doc）/ entity_id（type=entity）
- 边：cites / relates_to / same_topic / same_author / same_time / contains

关系来源：
1. 自动派生：共享关键词/tag/作者的文档 → same_topic / same_author
2. wikilink：[[A]] 在 B 中出现 → B relates_to A
3. 同月入库：same_time（弱关系）
4. 文档→chunk：contains（章节包含，可选）

存储：data/relations.jsonl（每行一条边），NetworkX 图作为查询加速层在内存重建。
"""

from __future__ import annotations

import json
import os
import threading
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Dict, Any, Set

import networkx as nx

from ..models import SourceDocument

# 关系类型常量
REL_CITES = "cites"
REL_RELATES_TO = "relates_to"
REL_SAME_TOPIC = "same_topic"
REL_SAME_AUTHOR = "same_author"
REL_SAME_TIME = "same_time"
REL_CONTAINS = "contains"


class GraphIndex:
    """关系图索引（NetworkX + JSONL）。"""

    def __init__(self, config: dict, persist_path: Optional[str] = None):
        sys_cfg = config.get("system_config", {})
        base_workspace = sys_cfg.get("base_workspace", os.getcwd())
        data_dir = Path(base_workspace) / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        self.persist_path = persist_path or str(data_dir / "relations.jsonl")
        self._lock = threading.Lock()
        # 用 DiGraph，每条 (u,v) 边的 data["relations"] 是 {relation_type: {strength, evidence, auto}}
        # 支持同一对节点之间多种关系并存（DiGraph 默认 add_edge 会覆盖，故手动合并）
        self.graph = nx.DiGraph()
        # doc_id → 关系特征（authors/tags/wikilinks/created_month）用于派生关系
        self._doc_features: Dict[str, Dict[str, Any]] = {}
        self._load()

    # ── 文档入图 ──────────────────────────────────────────────

    def add_document(self, doc: SourceDocument):
        """注册文档节点并记录特征（不立即派生关系，由 derive_relations 统一计算）。"""
        with self._lock:
            authors = _as_list(doc.metadata.get("authors") or doc.metadata.get("author"))
            tags = _as_list(doc.metadata.get("tags"))
            wikilinks = _as_list(doc.metadata.get("wikilinks"))
            created_month = _month_key(doc.created_at)
            # 把 features 写进节点属性，save() 持久化节点行时一起落盘，
            # 跨进程增量 _load 才能恢复（否则 derive_relations 丢旧文档特征）。
            self.graph.add_node(
                doc.doc_id,
                node_type="doc",
                filename=doc.filename,
                file_type=doc.file_type,
                domain=doc.metadata.get("domain"),
                authors=authors,
                tags=tags,
                wikilinks=wikilinks,
                created_month=created_month,
            )
            self._doc_features[doc.doc_id] = {
                "authors": set(authors),
                "tags": set(tags),
                "wikilinks": set(wikilinks),
                "created_month": created_month,
            }

    def remove_document(self, doc_id: str):
        """移除文档及其所有关系。"""
        with self._lock:
            if doc_id in self.graph:
                self.graph.remove_node(doc_id)
            self._doc_features.pop(doc_id, None)
            # 从持久化中也要删（重建时再 save）
            self._remove_edges_for_doc(doc_id)

    def _rebuild_features_from_nodes(self):
        """从已加载的图节点重建 `_doc_features`（增量入口必备）。

        GraphIndex.__init__ → _load 从持久化读回节点和边，但 `_doc_features`
        （authors/tags/wikilinks/created_month）只存在于内存，重载后丢失，
        导致增量 daemon 新加文档时 derive_relations 看不到旧文档特征、
        派生不出关系（save 后边数骤降、旧节点孤立）。

        本方法从节点属性恢复 features：save() 已把 authors/tags/wikilinks/
        created_month 写进节点记录，_load 读回时存进 node data，
        这里再迁到 `_doc_features` 供 derive_relations 用。

        在 _load 末尾调用。
        """
        if self._doc_features:
            return  # 已有特征（同进程内 add_document 过），不覆盖
        for node_id, nd in self.graph.nodes(data=True):
            self._doc_features[node_id] = {
                "authors": set(_as_list(nd.get("authors"))),
                "tags": set(_as_list(nd.get("tags"))),
                "wikilinks": set(_as_list(nd.get("wikilinks"))),
                "created_month": nd.get("created_month"),
            }

    # ── 关系派生 ──────────────────────────────────────────────

    def derive_relations(self):
        """扫描所有已注册文档，派生 same_topic / same_author / same_time 关系。

        幂等：先清同类型自动关系，再重建。
        """
        with self._lock:
            # 清旧自动关系（只删 auto=True 的子关系，保留显式关系）
            auto_types = {REL_SAME_TOPIC, REL_SAME_AUTHOR, REL_SAME_TIME}
            empty_pairs = []
            for u, v, data in list(self.graph.edges(data=True)):
                rels = data.get("relations", {})
                auto_keys = [k for k, r in rels.items()
                             if k in auto_types and r.get("auto", False)]
                for k in auto_keys:
                    rels.pop(k, None)
                if not rels:
                    empty_pairs.append((u, v))
            for u, v in empty_pairs:
                self.graph.remove_edge(u, v)

            docs = list(self._doc_features.items())
            for i, (doc_a, feat_a) in enumerate(docs):
                for doc_b, feat_b in docs[i + 1:]:
                    # 同作者
                    shared_authors = feat_a["authors"] & feat_b["authors"]
                    if shared_authors:
                        self._add_relation_internal(doc_a, doc_b, REL_SAME_AUTHOR,
                                                    strength=0.6,
                                                    evidence=",".join(sorted(shared_authors)))
                    # 同主题（共享 tag 或 wikilink）
                    shared_topics = (feat_a["tags"] | feat_a["wikilinks"]) & (
                        feat_b["tags"] | feat_b["wikilinks"]
                    )
                    if shared_topics:
                        self._add_relation_internal(doc_a, doc_b, REL_SAME_TOPIC,
                                                    strength=0.4,
                                                    evidence=",".join(sorted(shared_topics)))
                    # 同月
                    if feat_a["created_month"] and feat_a["created_month"] == feat_b["created_month"]:
                        self._add_relation_internal(doc_a, doc_b, REL_SAME_TIME,
                                                    strength=0.2,
                                                    evidence=feat_a["created_month"])

    def add_relation(self, source_id: str, target_id: str, relation_type: str,
                     strength: float = 0.5, evidence: Optional[str] = None, auto: bool = False):
        """显式添加一条关系（如 wikilink 引用）。"""
        with self._lock:
            self._add_relation_internal(source_id, target_id, relation_type,
                                        strength=strength, evidence=evidence, auto=auto)

    def _add_relation_internal(self, source_id: str, target_id: str, relation_type: str,
                               strength: float, evidence: Optional[str] = None, auto: bool = True):
        """加一条关系。同一对节点可并存多种关系（存在 edge 的 data["relations"] 字典里）。"""
        self.graph.add_edge(source_id, target_id)
        data = self.graph.edges[source_id, target_id]
        data.setdefault("relations", {})[relation_type] = {
            "strength": strength,
            "evidence": evidence or "",
            "auto": auto,
        }

    # ── 查询 ──────────────────────────────────────────────────

    def get_neighbors(self, doc_id: str, relation_types: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
        """获取文档的关系邻居（出边 + 入边，展开为每关系一条记录）。"""
        with self._lock:
            if doc_id not in self.graph:
                return []
            results = []
            seen = set()
            for nbr in self.graph.successors(doc_id):
                if nbr in seen:
                    continue
                seen.add(nbr)
                rels = self.graph.edges[doc_id, nbr].get("relations", {})
                for rtype, rdata in rels.items():
                    if relation_types and rtype not in relation_types:
                        continue
                    results.append({"doc_id": nbr, "relation_type": rtype, **rdata})
            for nbr in self.graph.predecessors(doc_id):
                if nbr in seen:
                    continue
                seen.add(nbr)
                rels = self.graph.edges[nbr, doc_id].get("relations", {})
                for rtype, rdata in rels.items():
                    if relation_types and rtype not in relation_types:
                        continue
                    results.append({"doc_id": nbr, "relation_type": rtype, **rdata})
            return results

    def get_related_docs(self, doc_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        """获取关联文档（按关系强度排序）。"""
        neighbors = self.get_neighbors(doc_id)
        neighbors.sort(key=lambda x: x.get("strength", 0), reverse=True)
        # 去重保留每 doc 最高强度
        best = {}
        for n in neighbors:
            did = n["doc_id"]
            if did not in best or n["strength"] > best[did]["strength"]:
                best[did] = n
        return list(best.values())[:limit]

    def node_count(self) -> int:
        return self.graph.number_of_nodes()

    def edge_count(self) -> int:
        return self.graph.number_of_edges()

    def relation_count(self) -> int:
        """实际关系条数（一条边可含多种关系）。"""
        with self._lock:
            return sum(len(d.get("relations", {})) for _, _, d in self.graph.edges(data=True))

    # ── 持久化 ────────────────────────────────────────────────

    def save(self):
        """持久化所有边与节点到 JSONL。

        存两类记录：
        - {"_node": true, "node_id": ..., 属性...}  节点（含孤立文档节点）
        - {"source_id": ..., "target_id": ..., "relations": {...}}  边
        节点行用 `_node` 标记区分，`_load` 遇到 `_node` 走 add_node。
        否则仅有边的文档节点会在重载后丢失（孤立文档节点没边，save 只写边时丢）。
        """
        with self._lock:
            tmp = self.persist_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                for node_id, nd in self.graph.nodes(data=True):
                    rec = {"_node": True, "node_id": node_id}
                    rec.update(nd)
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                for u, v, d in self.graph.edges(data=True):
                    e = {"source_id": u, "target_id": v, "relations": d.get("relations", {})}
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
            os.replace(tmp, self.persist_path)

    def _load(self):
        if not os.path.exists(self.persist_path):
            return
        try:
            with open(self.persist_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    e = json.loads(line)
                    if e.get("_node"):
                        # 节点行
                        node_id = e.pop("node_id", None)
                        e.pop("_node", None)
                        if node_id:
                            self.graph.add_node(node_id, **e)
                        continue
                    source_id = e.pop("source_id", None)
                    target_id = e.pop("target_id", None)
                    if source_id and target_id:
                        self.graph.add_edge(source_id, target_id, **e)
        except Exception:
            pass
        # 节点/边已读回，但 _doc_features（内存）是空的——重建它，
        # 否则下次 derive_relations 在跨进程增量场景看不到旧文档特征。
        self._rebuild_features_from_nodes()

    def _remove_edges_for_doc(self, doc_id: str):
        """从持久化文件删除涉及 doc_id 的节点行与边（内存已由 remove_node 处理）。"""
        if not os.path.exists(self.persist_path):
            return
        kept = []
        try:
            with open(self.persist_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    e = json.loads(line)
                    # 跳过该 doc 的节点行
                    if e.get("_node") and e.get("node_id") == doc_id:
                        continue
                    # 跳过该 doc 的边
                    if e.get("source_id") == doc_id or e.get("target_id") == doc_id:
                        continue
                    kept.append(line)
        except Exception:
            return
        with open(self.persist_path, "w", encoding="utf-8") as f:
            for line in kept:
                f.write(line + "\n")


def _as_list(value) -> List[str]:
    """把 frontmatter 里的 authors/tags 统一成字符串列表。"""
    if not value:
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.replace(";", ",").split(",") if v.strip()]
    if isinstance(value, list):
        out = []
        for v in value:
            if isinstance(v, str):
                out.append(v.strip())
        return out
    return []


def _month_key(dt) -> Optional[str]:
    """datetime → "YYYY-MM"；用于 same_time 弱关系。"""
    if dt is None:
        return None
    if isinstance(dt, datetime):
        return dt.strftime("%Y-%m")
    s = str(dt)
    return s[:7] if len(s) >= 7 else s
