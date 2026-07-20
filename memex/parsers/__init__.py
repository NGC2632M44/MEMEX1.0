"""
MEMEX2.0 解析器包

ParserRegistry 根据 file_type 路由到对应解析器实例，
并按 config.json parsers.*.enabled 过滤禁用的格式。

用法：
    from memex.parsers import ParserRegistry
    registry = ParserRegistry(config)
    parser = registry.get_parser("pdf")   # 返回 PDFParser 实例或 None
    parser.parse(doc)
"""

from __future__ import annotations

from typing import Dict, Optional, Type

from .base import BaseParser
from .markdown import MarkdownParser
from .text import TextParser
from .code import CodeParser
from .pdf import PDFParser
from .epub import EPUBParser
from .docx import DOCXParser


class ParserRegistry:
    """解析器注册表：按 file_type 路由，按 config 过滤。"""

    # file_type → 解析器类
    _PARSER_MAP: Dict[str, Type[BaseParser]] = {
        "markdown": MarkdownParser,
        "text": TextParser,
        "code": CodeParser,
        "pdf": PDFParser,
        "epub": EPUBParser,
        "docx": DOCXParser,
    }

    # config.json parsers.* 中启用开关的 key 映射
    _CONFIG_KEY_MAP: Dict[str, str] = {
        "markdown": "markdown",
        "text": "markdown",   # 纯文本跟随 markdown 开关
        "code": "code",
        "pdf": "pdf",
        "epub": "epub",
        "docx": "docx",
    }

    def __init__(self, config: dict):
        self.config = config
        self.local_cfg = config.get("local_model", {})
        self.parsers_cfg = config.get("parsers", {})
        self.chunk_size = int(self.local_cfg.get("chunk_size", 1000))
        self.chunk_overlap = int(self.local_cfg.get("chunk_overlap", 150))

        # 预实例化各解析器（轻量对象，构造无副作用）
        self._instances: Dict[str, BaseParser] = {}
        for file_type, cls in self._PARSER_MAP.items():
            if self._is_enabled(file_type):
                self._instances[file_type] = cls(
                    chunk_size=self.chunk_size,
                    chunk_overlap=self.chunk_overlap,
                )

    def _is_enabled(self, file_type: str) -> bool:
        """检查某 file_type 是否在 config 中启用。"""
        config_key = self._CONFIG_KEY_MAP.get(file_type)
        if not config_key:
            return True  # 未配置开关的格式默认启用
        entry = self.parsers_cfg.get(config_key, {})
        # markdown/text 默认启用，其它默认跟随 enabled 字段
        if config_key in ("markdown", "pdf", "epub", "docx"):
            return bool(entry.get("enabled", True))
        return bool(entry.get("enabled", False))

    def get_parser(self, file_type: str) -> Optional[BaseParser]:
        """根据 file_type 返回解析器实例，未启用/不支持返回 None。"""
        return self._instances.get(file_type)

    def supported_types(self):
        """当前已启用、可处理的 file_type 集合。"""
        return set(self._instances.keys())

    def can_parse(self, file_type: str) -> bool:
        return file_type in self._instances


__all__ = [
    "BaseParser",
    "ParserRegistry",
    "MarkdownParser",
    "TextParser",
    "CodeParser",
    "PDFParser",
    "EPUBParser",
    "DOCXParser",
]
