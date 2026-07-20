"""
MEMEX2.0 查询意图分类器（规则版）

从 memex_engine._classify_intent_fast + _compile_classifiers 移植，
把用户查询路由到检索域：SCIENCE / HUMANITIES / NOTEBOOK / HYBRID / CHAT。

供 search 层在检索前决定查哪些 collection（单域只查 1 库，HYBRID 全查）。
带 LRU 缓存，重复查询 0 成本。永不抛异常，失败回 HYBRID。
"""

from __future__ import annotations

import re
from typing import Dict, Any

from .classify import _RE_SCIENCE, _RE_NOTEBOOK, _RE_HUMANITIES

GREETING_QUERIES = {"你好", "在吗", "hello", "hi", "测试"}

_RE_PERSONAL = re.compile(
    r"我的|草稿|笔记|protocol|todo|碎碎念|预算|记录|日志|diary",
    re.IGNORECASE,
)
_RE_CITATION = re.compile(
    r"原文|引用|出处|原句|第\s*\d+\s*页|提取|extract|摘录",
    re.IGNORECASE,
)
_RE_BOOK_TITLE = re.compile(r"《[^》]{1,40}》")


def classify_intent_fast(query: str) -> Dict[str, Any]:
    """规则意图分类，永不抛，失败回 HYBRID。

    Returns:
        {"target_domain": "SCIENCE"|"HUMANITIES"|"NOTEBOOK"|"HYBRID"|"CHAT",
         "qtype": "GREETING"|"QA"|"CITE"}
    """
    try:
        s = query.lower()
        if len(s) < 3 or any(g in s for g in GREETING_QUERIES):
            return {"target_domain": "CHAT", "qtype": "GREETING"}

        sci = len(_RE_SCIENCE.findall(s))
        hum = len(_RE_HUMANITIES.findall(s))
        if _RE_BOOK_TITLE.search(query):  # 书名号=文哲/出版物强信号
            hum += 1
        note = len(_RE_NOTEBOOK.findall(s)) + len(_RE_PERSONAL.findall(s))
        cite = bool(_RE_CITATION.findall(s))

        # NOTEBOOK 有个人标记时优先（用户的草稿/笔记）
        if note > 0 and note >= max(sci, hum):
            return {"target_domain": "NOTEBOOK", "qtype": "CITE" if cite else "QA"}
        if sci > hum and sci > 0:
            return {"target_domain": "SCIENCE", "qtype": "CITE" if cite else "QA"}
        if hum > 0:
            return {"target_domain": "HUMANITIES", "qtype": "CITE" if cite else "QA"}
        return {"target_domain": "HYBRID", "qtype": "QA"}
    except Exception:
        return {"target_domain": "HYBRID"}


class IntentClassifier:
    """带 LRU 缓存的意图分类入口。命中缓存 = 0 成本。"""

    def __init__(self, max_cache: int = 256):
        self._cache: Dict[str, Dict[str, Any]] = {}
        self.max_cache = max_cache

    def classify(self, query: str) -> Dict[str, Any]:
        key = re.sub(r"\s+", " ", query.strip().lower())
        if key in self._cache:
            return self._cache[key]
        intent = classify_intent_fast(query)
        self._cache[key] = intent
        if len(self._cache) > self.max_cache:
            # 删最旧一条（FIFO 近似 LRU）
            self._cache.pop(next(iter(self._cache)))
        return intent

    def clear(self):
        self._cache.clear()


__all__ = ["classify_intent_fast", "IntentClassifier", "GREETING_QUERIES"]
