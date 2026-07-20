# P-MEMEX2.0 第一阶段：项目结构重组

> 创建时间：2026-07-14
> 状态：进行中
> 来源：MEMEX2.0_多模态知识库改造方案.md

---

## 背景

MEMEX2.0 需要从单一 `memex_engine.py` 架构升级为模块化、可扩展的多模态知识库系统。

### 核心改进

1. **原始文件资产库**（raw_store）：保留原始文件，不丢失任何信息
2. **模块化架构**：parsers/index/search/extract/export 分离
3. **异步处理**：入库即时响应，后台异步解析
4. **多级索引**：文件级 → 章节级 → 块级 → 实体/关系级

---

## 目标架构

```
MEMEX2.0/
├── raw_store/          # 原始文件资产库（按 file_type/year/month/doc_id.ext）
├── inbox/              # 用户拖放入口（已存在为 InBox）
├── Archive/            # 已处理文件归档（已存在）
├── data/
│   ├── registry.jsonl  # 文件注册表
│   ├── jobs.jsonl      # 异步任务状态
│   └── relations.jsonl # 关系图谱数据
├── memex/
│   ├── __init__.py
│   ├── engine.py       # 高层调度引擎（从 memex_engine.py 瘦身）
│   ├── models.py       # 数据模型
│   ├── worker.py       # 异步处理队列
│   ├── registry.py     # 文件注册与管理
│   ├── parsers/        # 多格式解析器
│   ├── index/          # 多级索引（向量/关键词/元数据/关系图）
│   ├── search/         # 检索层（精准/模糊/关联）
│   ├── extract/        # 实体/关键词/主题抽取
│   ├── export/         # 导出（Obsidian/Web）
│   └── utils/          # 工具函数
├── api/                # FastAPI REST API
├── web/                # Web UI
├── tests/              # 测试套件
├── memex_engine.py     # 保留（逐步迁移）
├── config.json         # 配置文件（扩展）
└── README.md
```

---

## 实施步骤

### Phase 1.1：创建目录结构和配置 ✅

#### 已完成

1. ✅ 创建目录结构
   ```bash
   mkdir -p raw_store data memex/{parsers,index,search,extract,export,utils} api web tests
   ```

2. ✅ 创建 Python 包初始化文件
   ```bash
   touch memex/__init__.py memex/{parsers,index,search,extract,export,utils}/__init__.py
   ```

#### 待完成

3. ⏳ 更新 `config.json`，增加以下配置项：
   ```json
   {
     "raw_store": {
       "path": "C:/Users/<YOUR_USER>/Desktop/MEMEX2.0/raw_store",
       "organize_by": "file_type/year/month"
     },
     "data_store": {
       "registry": "data/registry.jsonl",
       "jobs": "data/jobs.jsonl",
       "relations": "data/relations.jsonl"
     },
     "job_queue": {
       "enabled": true,
       "max_workers": 2,
       "timeout_seconds": 300,
       "retry_on_failure": true,
       "max_retries": 3
     },
     "parsers": {
       "pdf": {
         "enabled": true,
         "use_ocr_for_scanned": true,
         "ocr_engine": "paddleocr",
         "extract_tables": true,
         "extract_images": false
       },
       "epub": {
         "enabled": true,
         "preserve_html_structure": true,
         "use_zipfile_fallback": true
       },
       "docx": {
         "enabled": true,
         "extract_tables": true
       },
       "image": {
         "enabled": false,
         "ocr_engine": "paddleocr",
         "use_vlm_for_description": false
       },
       "audio": {
         "enabled": false,
         "asr_engine": "faster-whisper",
         "whisper_model": "medium"
       },
       "video": {
         "enabled": false,
         "extract_keyframes": true,
         "frame_interval_seconds": 30
       },
       "web": {
         "enabled": false,
         "fetcher": "firecrawl",
         "timeout_seconds": 30
       },
       "markdown": {
         "enabled": true,
         "parse_frontmatter": true,
         "parse_wikilinks": true
       },
       "code": {
         "enabled": false,
         "use_treesitter": true,
         "languages": ["python", "javascript", "typescript"]
       }
     }
   }
   ```

### Phase 1.2：实现数据模型 ⏳

创建 `memex/models.py`，定义核心数据结构：

```python
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Any
from datetime import datetime
from enum import Enum

class DocStatus(str, Enum):
    PENDING = "pending"
    PARSING = "parsing"
    INDEXING = "indexing"
    INDEXED = "indexed"
    FAILED = "failed"
    SKIPPED = "skipped"

@dataclass
class SourceDocument:
    doc_id: str
    origin_path: str
    raw_store_path: str
    filename: str
    file_type: str
    mime_type: str
    size_bytes: int
    file_hash: str
    created_at: datetime
    modified_at: datetime
    indexed_at: Optional[datetime] = None
    status: DocStatus = DocStatus.PENDING
    metadata: Dict[str, Any] = field(default_factory=dict)
    sections: List['Section'] = field(default_factory=list)
    chunks: List['Chunk'] = field(default_factory=list)
    entities: List['Entity'] = field(default_factory=list)
    relations: List['Relation'] = field(default_factory=list)
    parser_name: Optional[str] = None
    error_message: Optional[str] = None

@dataclass
class Section:
    section_id: str
    doc_id: str
    level: int
    section_type: str
    title: Optional[str]
    content: Optional[str]
    start_pos: Optional[int]
    end_pos: Optional[int]
    page_num: Optional[int]
    parent_id: Optional[str] = None
    children: List[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

@dataclass
class Chunk:
    chunk_id: str
    doc_id: str
    section_id: Optional[str]
    content: str
    chunk_type: str
    embedding: Optional[List[float]] = None
    parent_hash: Optional[str] = None
    header_path: Optional[str] = None
    position: Optional[int] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

@dataclass
class Entity:
    entity_id: str
    doc_id: str
    name: str
    entity_type: str
    aliases: List[str] = field(default_factory=list)
    mention_positions: List[Dict] = field(default_factory=list)

@dataclass
class Relation:
    relation_id: str
    source_id: str
    target_id: str
    relation_type: str
    strength: float
    evidence: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
```

### Phase 1.3：实现文件注册模块 ⏳

创建 `memex/registry.py`：

```python
import os
import json
import hashlib
import shutil
from pathlib import Path
from datetime import datetime
from typing import Optional
import uuid
from .models import SourceDocument, DocStatus

class FileRegistry:
    """文件注册与管理器"""
    
    def __init__(self, config: dict):
        self.raw_store_path = Path(config['raw_store']['path'])
        self.registry_path = Path(config['data_store']['registry'])
        self.raw_store_path.mkdir(parents=True, exist_ok=True)
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        
    def register_file(self, file_path: str) -> SourceDocument:
        """注册新文件到系统"""
        file_path = Path(file_path)
        
        # 计算文件 hash
        file_hash = self._compute_hash(file_path)
        
        # 检查重复
        if self._is_duplicate(file_hash):
            raise ValueError(f"文件已存在：{file_path}")
        
        # 生成 doc_id
        doc_id = str(uuid.uuid4())
        
        # 确定 raw_store 路径
        file_type = self._get_file_type(file_path)
        year_month = datetime.now().strftime("%Y/%m")
        raw_store_dir = self.raw_store_path / file_type / year_month
        raw_store_dir.mkdir(parents=True, exist_ok=True)
        
        raw_store_path = raw_store_dir / f"{doc_id}{file_path.suffix}"
        shutil.copy2(file_path, raw_store_path)
        
        # 创建 SourceDocument
        stat = file_path.stat()
        doc = SourceDocument(
            doc_id=doc_id,
            origin_path=str(file_path.absolute()),
            raw_store_path=str(raw_store_path),
            filename=file_path.name,
            file_type=file_type,
            mime_type=self._get_mime_type(file_path),
            size_bytes=stat.st_size,
            file_hash=file_hash,
            created_at=datetime.fromtimestamp(stat.st_ctime),
            modified_at=datetime.fromtimestamp(stat.st_mtime),
            status=DocStatus.PENDING
        )
        
        # 写入 registry
        self._append_to_registry(doc)
        
        return doc
    
    def _compute_hash(self, file_path: Path) -> str:
        """计算文件 SHA-256"""
        hasher = hashlib.sha256()
        with open(file_path, 'rb') as f:
            for chunk in iter(lambda: f.read(8192), b''):
                hasher.update(chunk)
        return hasher.hexdigest()
    
    def _is_duplicate(self, file_hash: str) -> bool:
        """检查是否重复"""
        if not self.registry_path.exists():
            return False
        
        with open(self.registry_path, 'r', encoding='utf-8') as f:
            for line in f:
                doc = json.loads(line)
                if doc.get('file_hash') == file_hash:
                    return True
        return False
    
    def _get_file_type(self, file_path: Path) -> str:
        """获取文件类型"""
        ext = file_path.suffix.lower()
        type_map = {
            '.pdf': 'pdf',
            '.epub': 'epub',
            '.docx': 'docx',
            '.doc': 'docx',
            '.md': 'markdown',
            '.txt': 'text',
            '.jpg': 'image',
            '.jpeg': 'image',
            '.png': 'image',
            '.gif': 'image',
            '.mp3': 'audio',
            '.wav': 'audio',
            '.mp4': 'video',
            '.mov': 'video',
            '.py': 'code',
            '.js': 'code',
            '.ts': 'code',
        }
        return type_map.get(ext, 'unknown')
    
    def _get_mime_type(self, file_path: Path) -> str:
        """获取 MIME 类型"""
        # 简化实现，可用 python-magic 库增强
        file_type = self._get_file_type(file_path)
        mime_map = {
            'pdf': 'application/pdf',
            'epub': 'application/epub+zip',
            'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
            'markdown': 'text/markdown',
            'text': 'text/plain',
            'image': 'image/*',
            'audio': 'audio/*',
            'video': 'video/*',
            'code': 'text/plain',
        }
        return mime_map.get(file_type, 'application/octet-stream')
    
    def _append_to_registry(self, doc: SourceDocument):
        """追加到 registry.jsonl"""
        from dataclasses import asdict
        
        def serialize_datetime(obj):
            if isinstance(obj, datetime):
                return obj.isoformat()
            raise TypeError(f"Type {type(obj)} not serializable")
        
        with open(self.registry_path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(asdict(doc), default=serialize_datetime, ensure_ascii=False) + '\n')
```

---

## 验收标准

### Phase 1.1
- [x] 目录结构创建完成
- [x] Python 包初始化文件创建完成
- [ ] config.json 更新完成
- [ ] 目录结构可视化确认

### Phase 1.2
- [ ] models.py 创建完成
- [ ] 所有数据模型定义完成
- [ ] 单元测试通过

### Phase 1.3
- [ ] registry.py 创建完成
- [ ] 文件注册功能测试通过
- [ ] 重复检测功能测试通过
- [ ] raw_store 文件组织测试通过

---

## 下一步

完成 Phase 1 后，进入 Phase 2：
- 实现异步 worker
- 实现 PDF/EPUB/DOCX/Markdown 解析器
- 测试文件入库流程

---

## 注意事项

1. **向后兼容**：保留现有 `memex_engine.py`，逐步迁移功能到新模块
2. **增量开发**：每个 Phase 完成后验证，不破坏现有功能
3. **文档同步**：每完成一个模块，更新对应 Protocol
4. **测试覆盖**：关键功能必须有单元测试

---

## 参考文档

- [MEMEX2.0_多模态知识库改造方案.md](../MEMEX2.0_多模态知识库改造方案.md)
- [P-检索性能优化.md](P-检索性能优化.md)
- [P-关键词抽取优化.md](P-关键词抽取优化.md)
