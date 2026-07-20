"""
MEMEX2.0 语义检索模块

封装 VectorIndex.query，返回统一的 SearchResult 列表，并迁移现有引擎的
small-to-big（命中 chunk → 同 parent_hash 父段合并）与可选 reranker。

与 memex_engine._retrieve_context + _expand_to_parents + _rerank 等价，
但基于新索引层（VectorIndex），不依赖 memex_engine 实例。

性能优化（复用现有引擎已验证策略）：
1. 按意图域缩 collection（单域只查 1 库）
2. 多 collection ThreadPoolExecutor 并行
3. 关键词词频 lexical bonus 重排
4. small-to-big：按 (collection, source_path) 分组批量 scroll，LRU 缓存
5. 可选 reranker：512 字符截断 + batch_size=64，候选减到 30
"""

from __future__ import annotations

import math
import os
import re
import urllib.parse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Optional, Dict, Any, Tuple

from qdrant_client.http import models

from ..models import SearchResult
from ..index.vector import VectorIndex, _collection_for_domain, COLLECTIONS

_MAX_EXPAND_DEFAULT = 20


def keyword_terms(query: str) -> List[str]:
    """查询关键词提取（中英文混合），移植自 memex_engine._keyword_terms。

    - ASCII: 3+ 字符的词
    - CJK: 2-6 字符整段，超长按 4 字符滑窗（步长 2）
    """
    ascii_terms = re.findall(r"[A-Za-z0-9_\-]{3,}", query.lower())
    cjk_terms = re.findall(r"[一-鿿]{2,}", query)
    cjk_windows = []
    for term in cjk_terms:
        if len(term) <= 6:
            cjk_windows.append(term)
        else:
            cjk_windows.extend(term[i: i + 4] for i in range(0, len(term) - 3, 2))
    seen, terms = set(), []
    for term in ascii_terms + cjk_windows:
        if term not in seen:
            seen.add(term)
            terms.append(term)
    return terms[:16]


def lexical_score(content: str, query_terms: List[str]) -> float:
    """BM25-style lexical relevance bonus，移植自 _lexical_score。"""
    content_lower = content.lower()
    score = 0.0
    for term in query_terms:
        count = content_lower.count(term)
        if count:
            score += 1.0 + math.log(1 + count)
    return score


def rerank_score(point_score: float, content: str, query_terms: List[str],
                 enable_hybrid: bool = True) -> float:
    """向量分 + 词频加成重排，移植自 _rerank_score。

    final = cosine_score + min(0.25, lexical*0.035) + (0.05 if lexical>0)
    """
    lexical = lexical_score(content, query_terms) if enable_hybrid else 0
    source_bonus = 0.05 if lexical else 0
    return float(point_score) + min(0.25, lexical * 0.035) + source_bonus


class SemanticSearch:
    """语义检索（向量 + 词频重排 + small-to-big + 可选 reranker）。"""

    def __init__(self, vector_index: VectorIndex, config: dict,
                 reranker=None, max_expand: int = _MAX_EXPAND_DEFAULT):
        """
        Args:
            vector_index: VectorIndex 实例
            config: config.json 解析结果
            reranker: 可选 CrossEncoder 实例（None 则跳过精排）
            max_expand: small-to-big 只扩展 top-K 个命中
        """
        self.vi = vector_index
        self.config = config
        local_cfg = config.get("local_model", {})
        self.per_collection_limit = int(local_cfg.get("per_collection_limit", 25))
        self.retrieval_limit = int(local_cfg.get("retrieval_limit", 44))
        self.max_context_chars = int(local_cfg.get("max_context_chars", 32000))
        self.max_chunk_chars = int(local_cfg.get("max_chunk_chars", 900))
        self.enable_hybrid = bool(local_cfg.get("enable_hybrid_retrieval", True))
        self.enable_reranker = bool(local_cfg.get("enable_reranker", False))
        self.max_expand = max_expand
        self._reranker = reranker
        # small-to-big 父段 LRU 缓存：(coll, source_path, parent_hash) → merged_text
        self._parent_cache: Dict[Tuple[str, str, str], str] = {}

    # ── 检索入口 ──────────────────────────────────────────────

    def search(self, query: str, target_domain: str = "HYBRID",
               top_k: Optional[int] = None) -> List[SearchResult]:
        """语义检索主入口。

        Args:
            query: 自然语言查询
            target_domain: SCIENCE/HUMANITIES/NOTEBOOK 单域，或 HYBRID 全域
            top_k: 最终返回数量上限

        Returns:
            SearchResult 列表（已做 small-to-big 扩展 + 词频/reranker 重排），
            按 score 降序。
        """
        if target_domain in ("SCIENCE", "HUMANITIES", "NOTEBOOK"):
            collections = [_collection_for_domain(target_domain)]
        else:
            collections = COLLECTIONS

        limit = top_k or self.per_collection_limit
        raw_results = self._query_all(query, collections, limit)
        if not raw_results:
            return []

        # 词频重排
        qt = keyword_terms(query)
        for p in raw_results:
            p.score = rerank_score(p.score, p.payload.get("page_content", ""), qt,
                                   enable_hybrid=self.enable_hybrid)
        raw_results.sort(key=lambda p: p.score, reverse=True)

        # 可选 reranker
        if self.enable_reranker and self._reranker and len(raw_results) > 1:
            raw_results = self._rerank(query, raw_results)

        # small-to-big 扩展
        raw_results = self.expand_to_parents(raw_results)

        # 转统一 SearchResult
        return self._to_search_results(raw_results, top_k or self.retrieval_limit)

    def _query_all(self, query: str, collections: List[str], limit: int):
        """多 collection 并行向量查询。"""
        query_vector = self.vi.embeddings.embed_query(query)
        results = []

        def _q(coll):
            try:
                res = self.vi.client.query_points(
                    collection_name=coll, query=query_vector,
                    limit=limit, with_payload=True,
                )
                return res.points
            except Exception:
                return []

        if len(collections) <= 1:
            results.extend(_q(collections[0]))
        else:
            with ThreadPoolExecutor(max_workers=min(3, len(collections))) as ex:
                futures = [ex.submit(_q, coll) for coll in collections]
                for fut in as_completed(futures):
                    results.extend(fut.result())
        return results

    # ── small-to-big 扩展 ────────────────────────────────────

    def expand_to_parents(self, raw_results, max_expand: Optional[int] = None):
        """命中 chunk → 同 parent_hash 父段合并。移植自 _expand_to_parents v2。

        优化：top-K 限制 + (collection, source_path) 分组批量 scroll + LRU 缓存。
        """
        if not raw_results:
            return raw_results
        max_expand = max_expand if max_expand is not None else self.max_expand
        to_expand = raw_results[:max_expand]
        pass_through = raw_results[max_expand:]

        # 按 (collection, source_path) 分组需要扩展的点
        groups = defaultdict(list)  # {coll: [(parent_hash, source_path, idx)]}
        expanded = [None] * len(to_expand)
        seen_parents = set()

        for idx, point in enumerate(to_expand):
            metadata = point.payload.get("metadata", {})
            parent_hash = metadata.get("parent_hash")
            if not parent_hash:
                expanded[idx] = point
                continue
            if parent_hash in seen_parents:
                continue
            seen_parents.add(parent_hash)

            source_path = metadata.get("source_path", "")
            domain = metadata.get("domain", "")
            coll = _collection_for_domain(domain) if domain else None
            if not (source_path and coll):
                expanded[idx] = point
                continue
            groups[coll].append((parent_hash, source_path, idx))

        # 批量查询每个 collection
        for coll, items in groups.items():
            by_source = defaultdict(list)
            for parent_hash, source_path, idx in items:
                by_source[source_path].append((parent_hash, idx))

            for source_path, parent_items in by_source.items():
                # 先查缓存
                uncached = []
                for parent_hash, orig_idx in parent_items:
                    cache_key = (coll, source_path, parent_hash)
                    if cache_key in self._parent_cache:
                        merged_text = self._parent_cache[cache_key]
                        original_point = to_expand[orig_idx]
                        original_point.payload = dict(original_point.payload)
                        original_point.payload["metadata"] = dict(
                            original_point.payload.get("metadata", {}))
                        original_point.payload["page_content"] = merged_text
                        expanded[orig_idx] = original_point
                    else:
                        uncached.append((parent_hash, orig_idx))

                if not uncached:
                    continue

                # 一次查询同一 source_path 的所有未缓存 parent_hash
                parent_hashes = [ph for ph, _ in uncached]
                found = self.vi.scroll_parents(coll, source_path, parent_hashes)
                if not found:
                    for _, orig_idx in uncached:
                        expanded[orig_idx] = to_expand[orig_idx]
                    continue

                # 按 parent_hash 分组结果
                by_parent = defaultdict(list)
                for p in found:
                    ph = p.payload.get("metadata", {}).get("parent_hash")
                    if ph:
                        by_parent[ph].append(p)

                for parent_hash, orig_idx in uncached:
                    chunks = by_parent.get(parent_hash, [])
                    if not chunks:
                        expanded[orig_idx] = to_expand[orig_idx]
                        continue
                    chunks.sort(key=lambda p: int(
                        p.payload.get("metadata", {}).get("sub_index", 0)))
                    merged_text = "\n\n".join(
                        p.payload.get("page_content", "") for p in chunks
                    ).strip()
                    cache_key = (coll, source_path, parent_hash)
                    self._parent_cache[cache_key] = merged_text
                    # 限制缓存大小（FIFO 近似 LRU）
                    if len(self._parent_cache) > 1000:
                        for k in list(self._parent_cache.keys())[:100]:
                            del self._parent_cache[k]
                    original_point = to_expand[orig_idx]
                    original_point.payload = dict(original_point.payload)
                    original_point.payload["metadata"] = dict(
                        original_point.payload.get("metadata", {}))
                    original_point.payload["page_content"] = merged_text
                    original_point.payload["metadata"]["chunk_count"] = len(chunks)
                    expanded[orig_idx] = original_point

        return [p for p in expanded if p is not None] + pass_through

    # ── reranker ──────────────────────────────────────────────

    def _rerank(self, query, points):
        """bge-reranker 精排，移植自 _rerank（512 截断 + batch 64 + 候选 30）。"""
        if self._reranker is None or len(points) <= 1:
            return points
        candidates = points[:30]
        try:
            pairs = [[query, p.payload.get("page_content", "")[:512]] for p in candidates]
            scores = self._reranker.predict(pairs, batch_size=64, convert_to_numpy=True)
            for i, score in enumerate(scores):
                candidates[i].score = float(score)
            candidates.sort(key=lambda p: p.score, reverse=True)
        except Exception:
            pass
        return candidates + points[30:]

    # ── 结果转换 ──────────────────────────────────────────────

    def _to_search_results(self, points, limit: int) -> List[SearchResult]:
        """ScoredPoint → SearchResult，去重 + 截断到 max_context_chars。"""
        results: List[SearchResult] = []
        seen_signatures = set()
        total_chars = 0

        for point in points:
            metadata = point.payload.get("metadata", {})
            display_name = os.path.basename(
                metadata.get("source_file", metadata.get("source", "未知文件")))
            content = re.sub(r"\s+", " ", point.payload.get("page_content", "")).strip()
            if not content:
                continue
            if len(content) > self.max_chunk_chars:
                content = content[: self.max_chunk_chars - 3] + "..."

            signature = (
                metadata.get("source_path", display_name),
                metadata.get("page", 0),
                content[:180],
            )
            if signature in seen_signatures:
                continue
            seen_signatures.add(signature)

            if total_chars + len(content) > self.max_context_chars:
                if not results:
                    remaining = max(0, self.max_context_chars - 80)
                    content = content[:remaining] + ("..." if len(content) > remaining else "")
                else:
                    break

            results.append(SearchResult(
                doc_id=metadata.get("doc_id", ""),
                chunk_id=metadata.get("chunk_id") or metadata.get("point_id"),
                content=content,
                score=float(point.score),
                source_file=display_name,
                metadata=metadata,
                highlight=None,
            ))
            total_chars += len(content)
            if len(results) >= limit:
                break
        return results

    def format_context(self, results: List[SearchResult]) -> Tuple[List[str], Dict[str, str]]:
        """把检索结果格式化为 LLM 上下文块 + 来源 trace（移植自 _retrieve_context 尾段）。

        Returns:
            (context_blocks, source_trace_map)
            context_blocks: ["[引用编号: 1] 来源文件: xxx\n[所属章节: yyy]\n内容片段: zzz", ...]
            source_trace_map: {"1": "* **[1] xxx (第N页)**", ...}
        """
        context_blocks: List[str] = []
        source_trace_map: Dict[str, str] = {}
        total_chars = 0

        for idx, r in enumerate(results):
            page_num = int(r.metadata.get("page", 0))
            page_display = f" (第 {page_num + 1} 页)" if "page" in r.metadata else ""
            header_path = r.metadata.get("parent_header", "") or r.metadata.get("header_path", "")
            header_prefix = f"[所属章节: {header_path}]\n" if header_path else ""
            content = r.content
            if len(content) > self.max_chunk_chars:
                content = content[: self.max_chunk_chars - 3] + "..."

            block = (
                f"[引用编号: {idx + 1}] 来源文件: {r.source_file}\n"
                f"{header_prefix}内容片段: {content}"
            )
            if total_chars + len(block) > self.max_context_chars:
                if not context_blocks:
                    remaining = max(0, self.max_context_chars - 80)
                    clipped = content[:remaining] + ("..." if len(content) > remaining else "")
                    block = (
                        f"[引用编号: 1] 来源文件: {r.source_file}\n"
                        f"{header_prefix}内容片段: {clipped}"
                    )
                    context_blocks.append(block)
                break

            context_blocks.append(block)
            total_chars += len(block)

            preview_name = os.path.basename(r.metadata.get("archive_name", r.source_file))
            safe_file_name = urllib.parse.quote(preview_name)
            link_url = f"memex://preview?file={safe_file_name}&page={page_num}"
            source_trace_map[str(idx + 1)] = (
                f"* **<a href='{link_url}' style='color:#7cc7ff; text-decoration:none;'>"
                f"[{idx + 1}] {r.source_file}{page_display}</a>**"
            )

            if len(context_blocks) >= self.retrieval_limit:
                break

        return context_blocks, source_trace_map
