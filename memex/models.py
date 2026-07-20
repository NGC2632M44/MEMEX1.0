"""
MEMEX2.0 数据模型定义

定义知识库中的核心数据结构：
- SourceDocument: 原始文件记录
- Section: 文档层级结构单元
- Chunk: 可检索的最小单元
- Entity: 抽取的实体
- Relation: 实体/文档间关系
"""

from dataclasses import dataclass, field
from typing import List, Dict, Optional, Any
from datetime import datetime
from enum import Enum


class DocStatus(str, Enum):
    """文档处理状态"""
    PENDING = "pending"       # 刚放入 Inbox，待解析
    PARSING = "parsing"       # 正在解析
    INDEXING = "indexing"     # 正在建索引
    INDEXED = "indexed"       # 已完成
    FAILED = "failed"         # 失败
    SKIPPED = "skipped"       # 主动跳过


@dataclass
class SourceDocument:
    """原始文件在系统中的唯一记录"""
    doc_id: str                          # UUID v4
    origin_path: str                     # 用户原始路径
    raw_store_path: str                  # 在 raw_store 中的路径
    filename: str                        # 文件名
    file_type: str                       # pdf/epub/docx/image/audio/video/web/md/code/...
    mime_type: str                       # MIME 类型
    size_bytes: int                      # 文件大小（字节）
    file_hash: str                       # SHA-256，用于去重
    created_at: datetime                 # 文件创建时间
    modified_at: datetime                # 文件修改时间
    indexed_at: Optional[datetime] = None  # 索引完成时间
    status: DocStatus = DocStatus.PENDING  # 处理状态
    metadata: Dict[str, Any] = field(default_factory=dict)  # 元数据（作者、标签等）

    # 解析出的结构
    sections: List['Section'] = field(default_factory=list)  # 章节结构
    chunks: List['Chunk'] = field(default_factory=list)      # 检索块
    entities: List['Entity'] = field(default_factory=list)   # 抽取的实体
    relations: List['Relation'] = field(default_factory=list)  # 关系

    # 处理信息
    parser_name: Optional[str] = None    # 使用的解析器名称
    error_message: Optional[str] = None  # 错误信息（失败时）


@dataclass
class Section:
    """文档的层级结构单元：章节、段落、代码块、图片等"""
    section_id: str                      # 唯一标识
    doc_id: str                          # 所属文档 ID
    level: int                           # 层级：0=文档根，1=章，2=节，3=小节
    section_type: str                    # 类型：heading/paragraph/table/code/image/quote/list
    title: Optional[str]                 # 标题（如果有）
    content: Optional[str]               # 内容（文本内容）
    start_pos: Optional[int]             # 在原文中的起始位置
    end_pos: Optional[int]               # 在原文中的结束位置
    page_num: Optional[int]              # PDF/书籍页码
    parent_id: Optional[str] = None      # 父节点 ID
    children: List[str] = field(default_factory=list)  # 子节点 ID 列表
    metadata: Dict[str, Any] = field(default_factory=dict)  # 额外元数据


@dataclass
class Chunk:
    """可检索的最小单元"""
    chunk_id: str                        # 唯一标识
    doc_id: str                          # 所属文档 ID
    section_id: Optional[str]            # 所属章节 ID
    content: str                         # 文本内容
    chunk_type: str                      # 类型：text/table/code/image_caption/audio_transcript
    embedding: Optional[List[float]] = None  # 向量表示
    parent_hash: Optional[str] = None    # 父块哈希（用于 small-to-big）
    header_path: Optional[str] = None    # 标题路径（如：第一章 > 第二节）
    position: Optional[int] = None       # 在文档中的位置序号
    metadata: Dict[str, Any] = field(default_factory=dict)  # 额外元数据


@dataclass
class Entity:
    """从文档中抽取的实体"""
    entity_id: str                       # 唯一标识
    doc_id: str                          # 所属文档 ID
    name: str                            # 实体名称
    entity_type: str                     # 类型：person/organization/book/concept/place/date
    aliases: List[str] = field(default_factory=list)  # 别名列表
    mention_positions: List[Dict] = field(default_factory=list)  # 在文档中的出现位置


@dataclass
class Relation:
    """文档与文档之间、实体与实体之间的关系"""
    relation_id: str                     # 唯一标识
    source_id: str                       # 源 ID（doc_id 或 entity_id）
    target_id: str                       # 目标 ID（doc_id 或 entity_id）
    relation_type: str                   # 类型：cites/relates_to/same_topic/same_author/same_time/contains
    strength: float                      # 强度：0.0 - 1.0
    evidence: Optional[str] = None       # 证据（支持该关系的文本片段）
    metadata: Dict[str, Any] = field(default_factory=dict)  # 额外元数据


@dataclass
class Job:
    """异步任务记录"""
    job_id: str                          # 唯一标识
    doc_id: str                          # 关联的文档 ID
    job_type: str                        # 任务类型：parse/index/extract
    status: str                          # 状态：pending/running/completed/failed
    created_at: datetime                 # 创建时间
    started_at: Optional[datetime] = None  # 开始时间
    completed_at: Optional[datetime] = None  # 完成时间
    retry_count: int = 0                 # 重试次数
    error_message: Optional[str] = None  # 错误信息
    result: Optional[Dict[str, Any]] = None  # 结果数据


@dataclass
class SearchResult:
    """检索结果"""
    doc_id: str                          # 文档 ID
    chunk_id: Optional[str]              # 块 ID（如果是块级检索）
    content: str                         # 内容片段
    score: float                         # 相关性分数
    source_file: str                     # 源文件名
    metadata: Dict[str, Any] = field(default_factory=dict)  # 元数据
    highlight: Optional[str] = None      # 高亮片段


# 序列化辅助函数
def serialize_datetime(obj):
    """序列化 datetime 对象为 ISO 格式字符串"""
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"Type {type(obj)} not serializable")


def deserialize_datetime(obj):
    """反序列化 ISO 格式字符串为 datetime 对象"""
    if isinstance(obj, str):
        try:
            return datetime.fromisoformat(obj)
        except ValueError:
            return obj
    return obj
