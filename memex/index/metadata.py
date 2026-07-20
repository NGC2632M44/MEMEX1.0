"""
MEMEX2.0 元数据索引模块

用 SQLite（data/memex.db）镜像 registry.jsonl，提供毫秒级复杂查询：
- documents 表：doc_id 主键 + file_type/status/domain/时间/hash/parser 等
- chunks 表：chunk_id 主键 + doc_id 外键 + section_id/chunk_type/position/parent_hash/header_path/content 长度
- 支持按状态/类型/时间范围/域查询，支持全文文件名检索

设计原则：
- registry.jsonl 仍是真理之源（可重建 SQLite），SQLite 是查询加速层
- 所有操作 idempotent（INSERT OR REPLACE）
- 线程安全：用 check_same_thread=False + 操作级锁
"""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Dict, Any, Iterable

from ..models import SourceDocument, Chunk, DocStatus

_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    origin_path TEXT,
    raw_store_path TEXT,
    filename TEXT,
    file_type TEXT,
    mime_type TEXT,
    size_bytes INTEGER,
    file_hash TEXT,
    created_at TEXT,
    modified_at TEXT,
    indexed_at TEXT,
    status TEXT,
    domain TEXT,
    parser_name TEXT,
    error_message TEXT,
    metadata_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(status);
CREATE INDEX IF NOT EXISTS idx_documents_file_type ON documents(file_type);
CREATE INDEX IF NOT EXISTS idx_documents_domain ON documents(domain);
CREATE INDEX IF NOT EXISTS idx_documents_filename ON documents(filename);
CREATE INDEX IF NOT EXISTS idx_documents_hash ON documents(file_hash);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id TEXT PRIMARY KEY,
    doc_id TEXT,
    section_id TEXT,
    chunk_type TEXT,
    position INTEGER,
    parent_hash TEXT,
    header_path TEXT,
    content TEXT,
    content_length INTEGER,
    chunk_hash TEXT,
    FOREIGN KEY (doc_id) REFERENCES documents(doc_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc_id ON chunks(doc_id);
CREATE INDEX IF NOT EXISTS idx_chunks_parent_hash ON chunks(parent_hash);
CREATE INDEX IF NOT EXISTS idx_chunks_chunk_type ON chunks(chunk_type);
"""


class MetadataIndex:
    """SQLite 元数据索引。"""

    def __init__(self, config: dict, db_path: Optional[str] = None):
        """
        Args:
            config: config.json 解析结果
            db_path: SQLite 路径；None 时用 base_workspace/data/memex.db
        """
        sys_cfg = config.get("system_config", {})
        base_workspace = sys_cfg.get("base_workspace", os.getcwd())
        data_dir = Path(base_workspace) / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path or str(data_dir / "memex.db")
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._exec_schema()

    def _exec_schema(self):
        with self._lock:
            self.conn.executescript(_SCHEMA)
            self.conn.commit()

    def upsert_document(self, doc: SourceDocument, domain: Optional[str] = None):
        """插入或更新文档记录。"""
        import json
        meta_json = json.dumps(doc.metadata, ensure_ascii=False)
        with self._lock:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO documents
                (doc_id, origin_path, raw_store_path, filename, file_type, mime_type,
                 size_bytes, file_hash, created_at, modified_at, indexed_at, status,
                 domain, parser_name, error_message, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc.doc_id, doc.origin_path, doc.raw_store_path, doc.filename,
                    doc.file_type, doc.mime_type, doc.size_bytes, doc.file_hash,
                    _iso(doc.created_at), _iso(doc.modified_at), _iso(doc.indexed_at),
                    doc.status.value if isinstance(doc.status, DocStatus) else doc.status,
                    domain, doc.parser_name, doc.error_message, meta_json,
                ),
            )
            self.conn.commit()

    def update_status(self, doc_id: str, status, domain: Optional[str] = None,
                      parser_name: Optional[str] = None,
                      error_message: Optional[str] = None,
                      indexed_at: Optional[datetime] = None):
        """更新文档状态。"""
        status_val = status.value if isinstance(status, DocStatus) else status
        sets = ["status = ?"]
        params: List[Any] = [status_val]
        if domain is not None:
            sets.append("domain = ?")
            params.append(domain)
        if parser_name is not None:
            sets.append("parser_name = ?")
            params.append(parser_name)
        if error_message is not None:
            sets.append("error_message = ?")
            params.append(error_message)
        if indexed_at is not None:
            sets.append("indexed_at = ?")
            params.append(_iso(indexed_at))
        params.append(doc_id)
        with self._lock:
            self.conn.execute(
                f"UPDATE documents SET {', '.join(sets)} WHERE doc_id = ?",
                params,
            )
            self.conn.commit()

    def upsert_chunks(self, doc: SourceDocument):
        """批量插入文档的 chunks。"""
        rows = [
            (
                ch.chunk_id, doc.doc_id, ch.section_id, ch.chunk_type,
                ch.position, ch.parent_hash, ch.header_path,
                ch.content, len(ch.content), ch.metadata.get("chunk_hash", ""),
            )
            for ch in doc.chunks
        ]
        with self._lock:
            self.conn.executemany(
                """
                INSERT OR REPLACE INTO chunks
                (chunk_id, doc_id, section_id, chunk_type, position, parent_hash,
                 header_path, content, content_length, chunk_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            self.conn.commit()

    def delete_document(self, doc_id: str):
        """删除文档及其 chunks。"""
        with self._lock:
            self.conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
            self.conn.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))
            self.conn.commit()

    def get_document(self, doc_id: str) -> Optional[Dict[str, Any]]:
        """获取单文档记录。"""
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM documents WHERE doc_id = ?", (doc_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_documents(self, status: Optional[str] = None,
                      file_type: Optional[str] = None,
                      domain: Optional[str] = None,
                      limit: int = 100) -> List[Dict[str, Any]]:
        """按状态/类型/域过滤列出文档。"""
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if file_type:
            clauses.append("file_type = ?")
            params.append(file_type)
        if domain:
            clauses.append("domain = ?")
            params.append(domain)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self.conn.execute(
                f"SELECT * FROM documents{where} ORDER BY modified_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def search_by_filename(self, keyword: str, limit: int = 50) -> List[Dict[str, Any]]:
        """按文件名模糊检索（LIKE）。"""
        like = f"%{keyword}%"
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM documents WHERE filename LIKE ? ORDER BY modified_at DESC LIMIT ?",
                (like, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def count_by_status(self) -> Dict[str, int]:
        """按状态统计文档数。"""
        with self._lock:
            rows = self.conn.execute(
                "SELECT status, COUNT(*) AS n FROM documents GROUP BY status"
            ).fetchall()
        return {r["status"]: r["n"] for r in rows}

    def close(self):
        with self._lock:
            self.conn.close()


def _iso(dt) -> Optional[str]:
    """datetime → ISO 字符串；None 保持 None。"""
    if dt is None:
        return None
    if isinstance(dt, datetime):
        return dt.isoformat()
    return str(dt)
