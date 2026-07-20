"""
MEMEX2.0 文本切分与编码回退工具

从 memex_engine._load_text_with_fallback 移植，多编码回退读取纯文本。
供 parsers 与 index 层共用。
"""

from __future__ import annotations


def load_text_with_fallback(file_path: str) -> str:
    """多编码回退读取纯文本，与 memex_engine._load_text_with_fallback 等价。"""
    for encoding in ("utf-8", "utf-8-sig", "gb18030", "utf-16"):
        try:
            with open(file_path, "r", encoding=encoding) as f:
                return f.read()
        except UnicodeDecodeError:
            continue
    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
        return f.read()
