"""
MEMEX2.0 文件注册与管理模块

负责：
- 文件注册到系统
- 计算文件哈希（去重）
- 组织文件到 raw_store
- 维护 registry.jsonl 注册表
"""

import os
import json
import hashlib
import shutil
from pathlib import Path
from datetime import datetime
from typing import Optional, List, Dict, Any
import uuid
from .models import SourceDocument, DocStatus, serialize_datetime


class FileRegistry:
    """文件注册与管理器"""

    def __init__(self, config: dict):
        """
        初始化文件注册器

        Args:
            config: 配置字典，包含 raw_store 和 data_store 路径

        data_store.registry 是相对路径时，相对 base_workspace 解析；
        否则按字面路径。避免 cwd 漂移导致读错 registry.jsonl。
        """
        self.config = config
        base = config.get("system_config", {}).get("base_workspace", os.getcwd())
        self.raw_store_path = Path(config['raw_store']['path'])
        registry_rel = config['data_store']['registry']
        rp = Path(registry_rel)
        if not rp.is_absolute():
            rp = Path(base) / registry_rel
        self.registry_path = rp

        # 创建目录
        self.raw_store_path.mkdir(parents=True, exist_ok=True)
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)

    def register_file(self, file_path: str) -> SourceDocument:
        """
        注册新文件到系统

        Args:
            file_path: 文件路径

        Returns:
            SourceDocument: 注册的文档对象

        Raises:
            ValueError: 如果文件已存在（重复）
            FileNotFoundError: 如果文件不存在
        """
        file_path = Path(file_path)

        # 检查文件是否存在
        if not file_path.exists():
            raise FileNotFoundError(f"文件不存在：{file_path}")

        # 计算文件 hash
        file_hash = self._compute_hash(file_path)

        # 检查重复
        existing_doc = self._find_by_hash(file_hash)
        if existing_doc:
            raise ValueError(f"文件已存在：{file_path} (hash: {file_hash[:16]}...)")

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

    def register_inplace(self, file_path: str) -> SourceDocument:
        """就地注册文件：不复制原文件，raw_store_path = 原路径。

        与 register_file 相同的去重与元数据采集，但不做物理复制——
        适用于 Obsidian vault 监听场景：文件拖入 00_Inbox 后原位保留，
        笔记用相对链接指回该路径，避免双份数据。

        Args:
            file_path: 文件路径（原位置）

        Returns:
            SourceDocument: 注册的文档对象（raw_store_path == 原路径）

        Raises:
            ValueError: 文件已存在（按 hash 去重）
            FileNotFoundError: 文件不存在
        """
        file_path = Path(file_path)

        if not file_path.exists():
            raise FileNotFoundError(f"文件不存在：{file_path}")

        file_hash = self._compute_hash(file_path)

        existing_doc = self._find_by_hash(file_hash)
        if existing_doc:
            raise ValueError(f"文件已存在：{file_path} (hash: {file_hash[:16]}...)")

        doc_id = str(uuid.uuid4())
        file_type = self._get_file_type(file_path)

        # raw_store_path 直接指原文件，不复制
        stat = file_path.stat()
        doc = SourceDocument(
            doc_id=doc_id,
            origin_path=str(file_path.absolute()),
            raw_store_path=str(file_path.absolute()),
            filename=file_path.name,
            file_type=file_type,
            mime_type=self._get_mime_type(file_path),
            size_bytes=stat.st_size,
            file_hash=file_hash,
            created_at=datetime.fromtimestamp(stat.st_ctime),
            modified_at=datetime.fromtimestamp(stat.st_mtime),
            status=DocStatus.PENDING,
            metadata={"inplace": True},
        )

        self._append_to_registry(doc)
        return doc

    def get_document(self, doc_id: str) -> Optional[SourceDocument]:
        """
        根据 doc_id 获取文档

        Args:
            doc_id: 文档 ID

        Returns:
            SourceDocument 或 None
        """
        if not self.registry_path.exists():
            return None

        with open(self.registry_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    doc_data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if doc_data.get('doc_id') == doc_id:
                    return self._dict_to_document(doc_data)

        return None

    def list_documents(self, status: Optional[DocStatus] = None,
                      file_type: Optional[str] = None,
                      limit: int = 100) -> List[SourceDocument]:
        """
        列出文档

        Args:
            status: 按状态过滤
            file_type: 按文件类型过滤
            limit: 返回数量限制

        Returns:
            SourceDocument 列表
        """
        if not self.registry_path.exists():
            return []

        documents = []
        with open(self.registry_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    doc_data = json.loads(line)
                except json.JSONDecodeError:
                    continue

                # 过滤
                if status and doc_data.get('status') != status.value:
                    continue
                if file_type and doc_data.get('file_type') != file_type:
                    continue

                documents.append(self._dict_to_document(doc_data))

                if len(documents) >= limit:
                    break

        return documents

    def update_status(self, doc_id: str, status: DocStatus,
                     error_message: Optional[str] = None,
                     parser_name: Optional[str] = None):
        """
        更新文档状态

        Args:
            doc_id: 文档 ID
            status: 新状态
            error_message: 错误信息（失败时）
            parser_name: 解析器名称（成功时）
        """
        if not self.registry_path.exists():
            return

        # 读取所有文档
        documents = []
        with open(self.registry_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    documents.append(json.loads(line))
                except json.JSONDecodeError:
                    continue

        # 更新目标文档
        updated = False
        for doc_data in documents:
            if doc_data.get('doc_id') == doc_id:
                doc_data['status'] = status.value
                if error_message:
                    doc_data['error_message'] = error_message
                if parser_name:
                    doc_data['parser_name'] = parser_name
                if status == DocStatus.INDEXED:
                    doc_data['indexed_at'] = datetime.now().isoformat()
                updated = True
                break

        if not updated:
            return

        # 重写 registry
        with open(self.registry_path, 'w', encoding='utf-8') as f:
            for doc_data in documents:
                f.write(json.dumps(doc_data, ensure_ascii=False) + '\n')

    def delete_document(self, doc_id: str):
        """
        删除文档（从 registry 中移除，不删除 raw_store 中的文件）

        Args:
            doc_id: 文档 ID
        """
        if not self.registry_path.exists():
            return

        # 读取所有文档
        documents = []
        with open(self.registry_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    doc_data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if doc_data.get('doc_id') != doc_id:
                    documents.append(doc_data)

        # 重写 registry
        with open(self.registry_path, 'w', encoding='utf-8') as f:
            for doc_data in documents:
                f.write(json.dumps(doc_data, ensure_ascii=False) + '\n')

    # ========== 内部方法 ==========

    def _compute_hash(self, file_path: Path) -> str:
        """计算文件 SHA-256"""
        hasher = hashlib.sha256()
        with open(file_path, 'rb') as f:
            for chunk in iter(lambda: f.read(8192), b''):
                hasher.update(chunk)
        return hasher.hexdigest()

    def _find_by_hash(self, file_hash: str) -> Optional[Dict[str, Any]]:
        """根据 hash 查找已存在的文档"""
        if not self.registry_path.exists():
            return None

        with open(self.registry_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    # 空行（含初始的单一换行符）跳过，不能 json.loads
                    continue
                try:
                    doc_data = json.loads(line)
                except json.JSONDecodeError:
                    # 损坏行跳过，不阻塞整个去重检查
                    continue
                if doc_data.get('file_hash') == file_hash:
                    return doc_data

        return None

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

        with open(self.registry_path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(asdict(doc), default=serialize_datetime, ensure_ascii=False) + '\n')

    def _dict_to_document(self, data: dict) -> SourceDocument:
        """将字典转换为 SourceDocument 对象"""
        # 处理 datetime 字段
        for field in ['created_at', 'modified_at', 'indexed_at']:
            if field in data and data[field]:
                data[field] = datetime.fromisoformat(data[field])

        # 处理 status 枚举
        if 'status' in data:
            data['status'] = DocStatus(data['status'])

        # 处理列表字段
        for field in ['sections', 'chunks', 'entities', 'relations']:
            if field not in data:
                data[field] = []

        return SourceDocument(**data)
