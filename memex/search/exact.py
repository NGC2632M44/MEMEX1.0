"""
MEMEX2.0 精准检索模块

按文件名/作者/标签/类型/域/时间范围精准检索，走 MetadataIndex SQLite，
返回文档元数据列表（毫秒级，不走向量库）。

适合：
- "史铁生 的 pdf"
- "2025年7月的笔记"
- "文件名含 三体 的文档"
- "所有 SCIENCE 域的文件"
"""

from __future__ import annotations

import json
from typing import List, Dict, Any, Optional

from ..index.metadata import MetadataIndex


class ExactSearch:
    """精准检索（MetadataIndex SQLite）。"""

    def __init__(self, metadata_index: MetadataIndex, config: dict):
        self.mi = metadata_index
        self.config = config

    def by_filename(self, keyword: str, limit: int = 50) -> List[Dict[str, Any]]:
        """按文件名模糊检索（LIKE）。"""
        return self.mi.search_by_filename(keyword, limit=limit)

    def by_file_type(self, file_type: str, limit: int = 100) -> List[Dict[str, Any]]:
        """按文件类型过滤。"""
        return self.mi.list_documents(file_type=file_type, limit=limit)

    def by_domain(self, domain: str, limit: int = 100) -> List[Dict[str, Any]]:
        """按域过滤。"""
        return self.mi.list_documents(domain=domain, limit=limit)

    def by_status(self, status: str, limit: int = 100) -> List[Dict[str, Any]]:
        """按状态过滤。"""
        return self.mi.list_documents(status=status, limit=limit)

    def by_time_range(self, start: str, end: str,
                      field: str = "modified_at", limit: int = 100) -> List[Dict[str, Any]]:
        """按时间范围过滤（ISO 日期字符串，如 '2026-07-01'）。

        Args:
            start: 起始日期（含），如 '2026-07-01'
            end: 结束日期（含），如 '2026-07-31'
            field: 时间字段 created_at / modified_at / indexed_at
        """
        field = field if field in ("created_at", "modified_at", "indexed_at") else "modified_at"
        with self.mi._lock:
            rows = self.mi.conn.execute(
                f"SELECT * FROM documents WHERE {field} >= ? AND {field} <= ? "
                f"ORDER BY {field} DESC LIMIT ?",
                (start, end + " 23:59:59", limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def by_metadata(self, key: str, value: str, limit: int = 100) -> List[Dict[str, Any]]:
        """按 metadata_json 里的键值检索（如 authors/tags 里的某项）。

        用 JSON LIKE 匹配，对中等规模（数千文档）足够快。
        """
        # 用 SQLite 的 JSON 函数（3.9+ 支持 json_extract，但 LIKE 更通用）
        pattern = f'%"{key}":%"{value}"%'
        with self.mi._lock:
            rows = self.mi.conn.execute(
                "SELECT * FROM documents WHERE metadata_json LIKE ? "
                "ORDER BY modified_at DESC LIMIT ?",
                (pattern, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def search(self, **filters) -> List[Dict[str, Any]]:
        """统一入口，按传入的过滤条件组合查询。

        支持参数：filename / file_type / domain / status / author / tag /
        start / end（时间范围，配合 field）。
        """
        filename = filters.get("filename")
        file_type = filters.get("file_type")
        domain = filters.get("domain")
        status = filters.get("status")
        author = filters.get("author")
        tag = filters.get("tag")
        start = filters.get("start")
        end = filters.get("end")
        time_field = filters.get("field", "modified_at")
        limit = int(filters.get("limit", 100))

        # 先按能走索引的字段过滤
        candidates = self.mi.list_documents(
            status=status, file_type=file_type, domain=domain, limit=10000
        )

        results = []
        for row in candidates:
            # 文件名
            if filename and filename not in (row.get("filename") or ""):
                continue
            # 时间范围
            if start and end:
                ts = row.get(time_field) or ""
                if not (start <= ts[:10] <= end):
                    continue
            # metadata 里的 author/tag
            if author or tag:
                try:
                    meta = json.loads(row.get("metadata_json") or "{}")
                except json.JSONDecodeError:
                    meta = {}
                if author:
                    authors = _as_list(meta.get("authors") or meta.get("author"))
                    if author not in authors and author not in str(authors):
                        continue
                if tag:
                    tags = _as_list(meta.get("tags"))
                    if tag not in tags and tag not in str(tags):
                        continue
            results.append(row)
            if len(results) >= limit:
                break
        return results


def _as_list(value) -> List[str]:
    """把 frontmatter 的 authors/tags 统一成字符串列表。"""
    if not value:
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.replace(";", ",").split(",") if v.strip()]
    if isinstance(value, list):
        return [str(v).strip() for v in value if v]
    return []
