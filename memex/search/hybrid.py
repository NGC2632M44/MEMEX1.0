"""
MEMEX2.0 混合检索模块

融合 vector(语义) + BM25(关键词) + relation(关联增强) + recency(时间衰减)，
按归一化加权公式排序，返回统一 SearchResult 列表。

公式（与改造方案 §6.2 对齐）：
    final_score = α·bm25_norm + β·cosine_norm
                + γ·reranker_norm + δ·relation_boost + ε·recency_boost

默认权重：α=0.2 / β=0.4 / γ=0.2 / δ=0.1 / ε=0.1
（reranker 关闭时 γ 归零，权重自动重新归一化）

检索流程：
1. 意图分类 → 路由 target_domain（单域只查 1 库）
2. 语义检索（含 small-to-big + 词频重排 + 可选 reranker）
3. BM25 关键词检索补召回
4. 关联增强：语义命中文档的同主题/同作者文档加 δ 分
5. 时间衰减：按 indexed_at/modified_at 新近度加 ε 分
6. 归一化 + 加权排序 + 去重 + 截断
"""

from __future__ import annotations

import math
import time
from datetime import datetime
from typing import List, Optional, Dict, Any, Tuple

from ..models import SearchResult
from ..extract.intent import IntentClassifier, classify_intent_fast
from .semantic import SemanticSearch
from .exact import ExactSearch
from .relation import RelationSearch


def _minmax(values: List[float]) -> List[float]:
    """min-max 归一化；全相同则全 0。"""
    if not values:
        return []
    lo, hi = min(values), max(values)
    if hi - lo < 1e-9:
        return [0.0] * len(values)
    return [(v - lo) / (hi - lo) for v in values]


def _recency_score(ts: Optional[str], now_ts: float,
                   half_life_days: float = 365.0) -> float:
    """时间衰减分：越新越高，半衰期 half_life_days。"""
    if not ts:
        return 0.0
    try:
        # ISO 字符串 → 时间戳
        dt = datetime.fromisoformat(ts.replace("Z", ""))
        t = dt.timestamp()
    except (ValueError, TypeError):
        return 0.0
    age_days = max(0.0, (now_ts - t) / 86400.0)
    return math.exp(-0.693 * age_days / half_life_days)


class HybridSearch:
    """混合检索（语义 + BM25 + 关联 + 时间）。"""

    def __init__(self, semantic: SemanticSearch, exact: Optional[ExactSearch] = None,
                 relation: Optional[RelationSearch] = None,
                 intent_classifier: Optional[IntentClassifier] = None,
                 config: Optional[dict] = None):
        """
        Args:
            semantic: SemanticSearch 实例（必需，向量检索主路径）
            exact: ExactSearch 实例（可选，精准检索/元数据查询）
            relation: RelationSearch 实例（可选，关联增强）
            intent_classifier: 意图分类器（None 时新建）
            config: config.json（None 时用 semantic 的 config）
        """
        self.semantic = semantic
        self.exact = exact
        self.relation = relation
        self.config = config or semantic.config
        self.intent = intent_classifier or IntentClassifier()

        # 权重
        self.alpha = 0.2   # BM25
        self.beta = 0.4    # cosine
        self.gamma = 0.2   # reranker
        self.delta = 0.1   # relation
        self.epsilon = 0.1  # recency
        self._reranker_on = bool(self.config.get("local_model", {}).get("enable_reranker", False))

    def search(self, query: str, target_domain: Optional[str] = None,
               top_k: int = 20, now_ts: Optional[float] = None) -> Tuple[List[SearchResult], Dict[str, Any]]:
        """混合检索主入口。

        Args:
            query: 自然语言查询
            target_domain: 手动指定域；None 时用意图分类路由
            top_k: 返回数量
            now_ts: 当前时间戳（测试可注入；None 用 time.time）

        Returns:
            (results, stats) —— results 按 final_score 降序；stats 含各路召回数
        """
        now = now_ts if now_ts is not None else time.time()

        # 1. 意图分类路由
        if target_domain is None:
            intent = self.intent.classify(query)
            target_domain = intent.get("target_domain", "HYBRID")
        else:
            intent = {"target_domain": target_domain}

        # CHAT 不检索，直接返回空（由调用方走 LLM 自由对话）
        if target_domain == "CHAT":
            return [], {"intent": intent, "semantic": 0, "keyword": 0, "relation_boost": 0}

        stats: Dict[str, Any] = {"intent": intent}

        # 2. 语义检索（含 small-to-big + 词频重排 + 可选 reranker）
        semantic_results = self.semantic.search(query, target_domain=target_domain)
        stats["semantic"] = len(semantic_results)

        # 3. BM25 关键词补召回（需要 keyword index；从 semantic.vi 无法直接拿，
        #    故这里只对语义结果做词频加成，BM25 全量召回需调用方传入 keyword 命中）
        bm25_hits = self._bm25_search(query)
        stats["keyword"] = len(bm25_hits)

        # 合并：以 chunk_id 去重，语义结果优先，BM25 补充语义未命中的
        merged = self._merge(semantic_results, bm25_hits)
        if not merged:
            return [], stats

        # 4. 关联增强
        relation_boost = self._relation_boost(merged, now)
        stats["relation_boost"] = sum(1 for v in relation_boost.values() if v > 0)

        # 5. 计算各路分数
        cosine_scores = [r.score for r in merged]
        bm25_scores = [r.metadata.get("_bm25", 0.0) for r in merged]
        reranker_scores = [r.metadata.get("_reranker", r.score) for r in merged]
        recency_scores = [
            _recency_score(r.metadata.get("indexed_at") or r.metadata.get("modified_at"), now)
            for r in merged
        ]

        cosine_n = _minmax(cosine_scores)
        bm25_n = _minmax(bm25_scores)
        reranker_n = _minmax(reranker_scores) if self._reranker_on else [0.0] * len(merged)
        recency_n = _minmax(recency_scores)

        # 归一化权重（reranker 关闭时 γ 归零并重新归一）
        alpha, beta, gamma, delta, epsilon = self._normalized_weights()

        for i, r in enumerate(merged):
            rel = relation_boost.get(r.chunk_id or r.doc_id, 0.0)
            final = (
                alpha * bm25_n[i]
                + beta * cosine_n[i]
                + gamma * reranker_n[i]
                + delta * min(1.0, rel)
                + epsilon * recency_n[i]
            )
            r.metadata["_final_score"] = final
            r.score = final

        merged.sort(key=lambda r: r.score, reverse=True)
        results = merged[:top_k]
        stats["final"] = len(results)
        return results, stats

    # ── 各路召回 ──────────────────────────────────────────────

    def _bm25_search(self, query: str) -> List[Dict[str, Any]]:
        """BM25 检索，返回 [{chunk_id, content, score}]。

        需要 KeywordIndex；若 HybridSearch 持有 keyword_index 则查之，否则返回空。
        """
        ki = getattr(self, "keyword_index", None)
        if ki is None:
            return []
        hits = ki.search(query, top_k=30)
        results = []
        for chunk_id, score in hits:
            content = ki.get_content(chunk_id)
            results.append({"chunk_id": chunk_id, "content": content or "",
                            "_bm25": float(score)})
        return results

    def _merge(self, semantic_results: List[SearchResult],
               bm25_hits: List[Dict[str, Any]]) -> List[SearchResult]:
        """合并语义与 BM25 结果，chunk_id 去重。"""
        merged: List[SearchResult] = []
        seen = set()

        # 语义结果优先，记录其 bm25 加成（默认 0，BM25 命中则覆盖）
        bm25_map = {h["chunk_id"]: h["_bm25"] for h in bm25_hits if h.get("chunk_id")}
        for r in semantic_results:
            cid = r.chunk_id
            seen.add(cid)
            r.metadata["_bm25"] = bm25_map.get(cid, 0.0)
            merged.append(r)

        # BM25 补充语义未命中的
        for h in bm25_hits:
            cid = h.get("chunk_id")
            if cid and cid not in seen:
                seen.add(cid)
                merged.append(SearchResult(
                    doc_id="", chunk_id=cid, content=h.get("content", ""),
                    score=0.0, source_file="", metadata={"_bm25": h.get("_bm25", 0.0)},
                ))
        return merged

    def _relation_boost(self, merged: List[SearchResult], now: float) -> Dict[str, float]:
        """关联增强：对语义命中所属文档的同主题/同作者邻居加成。

        返回 {chunk_id_or_doc_id: boost}
        """
        if self.relation is None:
            return {}
        boost: Dict[str, float] = {}
        boosted_docs = set()
        for r in merged:
            doc_id = r.doc_id
            if not doc_id or doc_id in boosted_docs:
                continue
            boosted_docs.add(doc_id)
            try:
                related = self.relation.same_topic(doc_id, limit=10)
                for rel in related:
                    # 每个同主题文档给其所有 chunk 加成
                    boost[rel.get("doc_id")] = boost.get(rel.get("doc_id"), 0.0) + 0.3
            except Exception:
                continue
        return boost

    def _normalized_weights(self) -> Tuple[float, float, float, float, float]:
        """reranker 关闭时 γ=0 并重新归一化其余权重。"""
        if not self._reranker_on:
            total = self.alpha + self.beta + self.delta + self.epsilon
            if total <= 0:
                return 0.2, 0.4, 0.0, 0.1, 0.1
            return (self.alpha / total, self.beta / total, 0.0,
                    self.delta / total, self.epsilon / total)
        return self.alpha, self.beta, self.gamma, self.delta, self.epsilon

    def attach_keyword_index(self, keyword_index):
        """后置注入 KeywordIndex（启用 BM25 召回）。"""
        self.keyword_index = keyword_index


__all__ = ["HybridSearch", "_minmax", "_recency_score"]
