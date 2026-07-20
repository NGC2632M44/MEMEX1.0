"""
MEMEX2.0 检索层包

提供三种检索模式（改造方案 §6.1）：
- HybridSearch：混合检索（语义 + BM25 + 关联 + 时间），主入口
- SemanticSearch：语义检索（向量 + small-to-big + reranker）
- ExactSearch：精准检索（文件名/作者/标签/类型/时间，走 SQLite）
- RelationSearch：关联检索（同主题/同作者/同时间/引用，走关系图）
"""

from .semantic import SemanticSearch
from .exact import ExactSearch
from .relation import RelationSearch
from .hybrid import HybridSearch

__all__ = ["SemanticSearch", "ExactSearch", "RelationSearch", "HybridSearch"]
