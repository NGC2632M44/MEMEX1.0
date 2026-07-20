"""
MEMEX2.0 关键词索引模块（BM25）

自建轻量 BM25 倒排索引，不引入 whoosh：
- jieba 分词（中文）+ 空白符分词（英文/代码）
- 内存倒排表，持久化到 data/keyword_index.json
- 检索返回带 BM25 分的 chunk_id 列表，供混合检索融合

BM25 参数：k1=1.5, b=0.75（标准值）
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
from collections import defaultdict, Counter
from pathlib import Path
from typing import List, Tuple, Dict, Any, Optional

import jieba

from ..models import SourceDocument

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+")


def tokenize(text: str) -> List[str]:
    """中英文混合分词：英文走正则、中文走 jieba、过滤过短 token。"""
    text = text.lower()
    tokens: List[str] = []
    # 英文/数字 token
    for m in _TOKEN_RE.findall(text):
        if len(m) >= 2:
            tokens.append(m)
    # 中文 token（jieba 处理整段，会自动忽略英文）
    for w in jieba.lcut_for_search(text):
        w = w.strip()
        if len(w) >= 2 and not w.isascii():
            tokens.append(w)
    return tokens


class KeywordIndex:
    """BM25 关键词索引（内存 + JSON 持久化）。"""

    def __init__(self, config: dict, persist_path: Optional[str] = None):
        """
        Args:
            config: config.json 解析结果
            persist_path: 索引持久化路径；None 时用 base_workspace/data/keyword_index.json
        """
        sys_cfg = config.get("system_config", {})
        base_workspace = sys_cfg.get("base_workspace", os.getcwd())
        data_dir = Path(base_workspace) / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        self.persist_path = persist_path or str(data_dir / "keyword_index.json")

        self.k1 = 1.5
        self.b = 0.75

        # doc_freq: term → 出现该 term 的 chunk 数
        self.doc_freq: Dict[str, int] = defaultdict(int)
        # term_freq: chunk_id → {term: count}
        self.term_freq: Dict[str, Dict[str, int]] = {}
        # chunk_len: chunk_id → token 数
        self.chunk_len: Dict[str, int] = {}
        # chunk_doc: chunk_id → doc_id
        self.chunk_doc: Dict[str, str] = {}
        # chunk_content: chunk_id → 原文（用于命中高亮/校验）
        self.chunk_content: Dict[str, str] = {}
        # doc_chunks: doc_id → set(chunk_id)
        self.doc_chunks: Dict[str, set] = defaultdict(set)

        self._lock = threading.Lock()
        self._load()

    @property
    def n_docs(self) -> int:
        return len(self.chunk_len)

    @property
    def avgdl(self) -> float:
        if not self.chunk_len:
            return 0.0
        return sum(self.chunk_len.values()) / len(self.chunk_len)

    # ── 索引操作 ──────────────────────────────────────────────

    def index_document(self, doc: SourceDocument):
        """把文档所有 chunk 加入索引（已存在则先移除再重建）。"""
        with self._lock:
            # 先清该文档旧 chunk
            self._remove_doc_internal(doc.doc_id)
            for ch in doc.chunks:
                tokens = tokenize(ch.content)
                tf = Counter(tokens)
                self.term_freq[ch.chunk_id] = dict(tf)
                self.chunk_len[ch.chunk_id] = len(tokens)
                self.chunk_doc[ch.chunk_id] = doc.doc_id
                self.chunk_content[ch.chunk_id] = ch.content
                self.doc_chunks[doc.doc_id].add(ch.chunk_id)
                for term in tf:
                    self.doc_freq[term] += 1

    def remove_document(self, doc_id: str):
        with self._lock:
            self._remove_doc_internal(doc_id)

    def _remove_doc_internal(self, doc_id: str):
        for cid in list(self.doc_chunks.get(doc_id, set())):
            terms = self.term_freq.pop(cid, {})
            for term in terms:
                self.doc_freq[term] -= 1
                if self.doc_freq[term] <= 0:
                    del self.doc_freq[term]
            self.chunk_len.pop(cid, None)
            self.chunk_doc.pop(cid, None)
            self.chunk_content.pop(cid, None)
        self.doc_chunks.pop(doc_id, None)

    # ── 检索 ──────────────────────────────────────────────────

    def search(self, query: str, top_k: int = 20) -> List[Tuple[str, float]]:
        """BM25 检索，返回 [(chunk_id, bm25_score), ...] 按 score 降序。"""
        query_terms = tokenize(query)
        if not query_terms:
            return []
        n = self.n_docs
        if n == 0:
            return []
        avgdl = self.avgdl or 1.0

        scores: Dict[str, float] = defaultdict(float)
        for term in query_terms:
            df = self.doc_freq.get(term, 0)
            if df == 0:
                continue
            idf = math.log((n - df + 0.5) / (df + 0.5) + 1.0)
            for cid, tf in self.term_freq.items():
                if term not in tf:
                    continue
                f = tf[term]
                denom = f + self.k1 * (1 - self.b + self.b * self.chunk_len.get(cid, 0) / avgdl)
                scores[cid] += idf * (f * (self.k1 + 1)) / denom

        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        return ranked[:top_k]

    def get_content(self, chunk_id: str) -> Optional[str]:
        return self.chunk_content.get(chunk_id)

    # ── 持久化 ────────────────────────────────────────────────

    def save(self):
        """持久化到 JSON。"""
        data = {
            "doc_freq": dict(self.doc_freq),
            "term_freq": self.term_freq,
            "chunk_len": self.chunk_len,
            "chunk_doc": self.chunk_doc,
            "chunk_content": self.chunk_content,
            "doc_chunks": {k: list(v) for k, v in self.doc_chunks.items()},
        }
        with self._lock:
            tmp = self.persist_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self.persist_path)

    def _load(self):
        if not os.path.exists(self.persist_path):
            return
        try:
            with open(self.persist_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.doc_freq = defaultdict(int, data.get("doc_freq", {}))
            self.term_freq = data.get("term_freq", {})
            self.chunk_len = data.get("chunk_len", {})
            self.chunk_doc = data.get("chunk_doc", {})
            self.chunk_content = data.get("chunk_content", {})
            self.doc_chunks = defaultdict(set, {k: set(v) for k, v in data.get("doc_chunks", {}).items()})
        except Exception:
            # 损坏的索引文件不阻塞启动，空索引重建即可
            pass
