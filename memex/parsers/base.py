"""
MEMEX2.0 解析器基类与统一接口

所有格式解析器（pdf/epub/docx/markdown/code/...）继承 BaseParser，
实现 parse(doc) 将原始文件解析为 sections + chunks，填充到 SourceDocument。

设计原则：
- 解析只负责"把文件变成结构化文本块"，不做 embedding/索引（那是 index 层的事）。
- 每个 chunk 必须带 parent_hash（small-to-big 检索依赖）和 header_path（标题上下文）。
- 解析失败要抛异常，由上层 worker 捕获并转 FAILED 状态，绝不静默吞掉。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Set

from ..models import SourceDocument


class BaseParser(ABC):
    """所有解析器的基类。"""

    # 子类覆盖：本解析器能处理的 file_type 集合，如 {"pdf"} / {"markdown", "text"}
    SUPPORTED_TYPES: Set[str] = set()

    # 子类覆盖：解析器名称（写入 doc.parser_name）
    PARSER_NAME: str = "base"

    @abstractmethod
    def parse(self, doc: SourceDocument) -> SourceDocument:
        """解析原始文件，填充 sections / chunks / metadata。

        约定：
        - 输入 doc 的 raw_store_path 指向真实文件。
        - 输出 doc.sections 非空（至少一个根 section）；doc.chunks 非空且每个 chunk
          含 chunk_id/doc_id/section_id/content/chunk_type/parent_hash/header_path/position。
        - 解析失败抛异常，不要返回空 doc（上层无法区分"空内容"与"解析出错"）。
        """
        raise NotImplementedError

    def can_parse(self, file_type: str) -> bool:
        """判断是否能处理该文件类型。"""
        return file_type in self.SUPPORTED_TYPES
