"""
MEMEX2.0 哈希与 ID 工具

提供内容指纹与可重建的 chunk/section ID 生成函数。
算法与现有 memex_engine.py 完全一致，保证新解析器产出的 chunk_id
能被现有 _expand_to_parents(small-to-big) 检索逻辑正确回取。
"""

import hashlib
import uuid
import uuid as _uuid  # noqa: F401  保留以备扩展


def text_hash(text: str) -> str:
    """文本指纹（SHA-1 十六进制）。

    用途：
    - parent_hash：父段落指纹，small-to-big 检索时按此 scroll 回取完整父段。
    - chunk_hash：小块内容指纹，去重与增量更新依赖。
    """
    return hashlib.sha1(text.encode("utf-8", errors="ignore")).hexdigest()


def chunk_id(source_path: str, chunk_hash_value: str) -> str:
    """根据 (源路径, 内容指纹) 生成稳定的 chunk UUID 字符串。

    与 memex_engine._chunk_id 同构：
        digest = sha1(f"{source_path}:{chunk_hash}")
        uuid   = UUID(digest[:32])
    """
    digest = hashlib.sha1(f"{source_path}:{chunk_hash_value}".encode("utf-8")).hexdigest()
    return str(uuid.UUID(digest[:32]))


def stable_uuid(*parts: str) -> str:
    """根据若干字符串片段生成稳定的 UUID 字符串（用于 section_id 等内部标识）。"""
    raw = "\x1f".join(str(p) for p in parts)
    digest = hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()
    return str(uuid.UUID(digest[:32]))
