"""
MEMEX2.0 解析器测试套件

用 Archive/ 真实文件验证各解析器产出结构正确：
- sections / chunks 非空
- chunk 必要字段完整（chunk_id / doc_id / section_id / content / parent_hash / header_path）
- chunk_id 稳定性（同文件同内容两次解析 ID 一致）
- 各格式专有特性（markdown frontmatter/wikilink、pdf 页码与图片标记、epub zipfile 回退等）

运行：
    cd <YOUR_WORKSPACE>
    python -m pytest tests/test_parsers.py -q
    # 或无 pytest 时：
    python tests/test_parsers.py
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path

# 让测试可独立运行（无需 pytest 也能跑）
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from memex.models import SourceDocument, DocStatus
from memex.parsers import ParserRegistry

ARCHIVE_DIR = PROJECT_ROOT / "Archive"
CONFIG_PATH = PROJECT_ROOT / "config.json"


def _load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _make_doc(file_path: str, file_type: str) -> SourceDocument:
    """构造一个未注册的 SourceDocument（直接指 raw_store_path 到原文件）。"""
    stat = os.stat(file_path)
    return SourceDocument(
        doc_id="test-" + file_type,
        origin_path=file_path,
        raw_store_path=file_path,
        filename=os.path.basename(file_path),
        file_type=file_type,
        mime_type="application/octet-stream",
        size_bytes=stat.st_size,
        file_hash="test",
        created_at=datetime.fromtimestamp(stat.st_ctime),
        modified_at=datetime.fromtimestamp(stat.st_mtime),
        status=DocStatus.PENDING,
    )


def _find_sample(ext: str, max_size_mb: float = 5.0):
    """在 Archive/ 找一个不超过 max_size_mb 的指定扩展名文件。"""
    for path in ARCHIVE_DIR.rglob("*" + ext):
        try:
            if path.stat().st_size <= max_size_mb * 1024 * 1024 and path.is_file():
                return str(path)
        except OSError:
            continue
    return None


def _assert_chunk_well_formed(testcase, chunk, expected_doc_id):
    """断言单个 chunk 的必要字段完整。"""
    testcase.assertTrue(chunk.chunk_id, "chunk_id 不能为空")
    testcase.assertEqual(chunk.doc_id, expected_doc_id)
    testcase.assertTrue(chunk.content and chunk.content.strip(), "chunk content 不能为空")
    testcase.assertTrue(chunk.parent_hash, "parent_hash 不能为空（small-to-big 依赖）")
    testcase.assertIsNotNone(chunk.header_path, "header_path 不能为 None")
    testcase.assertIsNotNone(chunk.position, "position 不能为 None")
    testcase.assertIn(chunk.chunk_type, ("text", "code"))
    testcase.assertTrue(chunk.section_id, "section_id 不能为空")


class TestParserRegistry(unittest.TestCase):
    """解析器注册表路由与 config 过滤。"""

    @classmethod
    def setUpClass(cls):
        cls.config = _load_config()
        cls.registry = ParserRegistry(cls.config)

    def test_enabled_types(self):
        types = self.registry.supported_types()
        # markdown/text/pdf/epub/docx 默认启用
        for ft in ("markdown", "text", "pdf", "epub", "docx"):
            self.assertIn(ft, types, f"{ft} 应默认启用")

    def test_disabled_types_excluded(self):
        # image/audio/video/web/code 默认未启用（无对应依赖或实验性）
        for ft in ("image", "audio", "video"):
            self.assertIsNone(self.registry.get_parser(ft))

    def test_unknown_type_returns_none(self):
        self.assertIsNone(self.registry.get_parser("unknown"))
        self.assertFalse(self.registry.can_parse("unknown"))


class TestMarkdownParser(unittest.TestCase):
    """Markdown 解析器：frontmatter + wikilink + 代码块 + 标题层级。"""

    @classmethod
    def setUpClass(cls):
        cls.config = _load_config()
        cls.registry = ParserRegistry(cls.config)

    def test_parse_real_markdown(self):
        sample = _find_sample(".md")
        if not sample:
            self.skipTest("Archive 中无 .md 样本")
        doc = _make_doc(sample, "markdown")
        parser = self.registry.get_parser("markdown")
        result = parser.parse(doc)

        self.assertGreater(len(result.sections), 0, "应至少有 1 个 section")
        self.assertGreater(len(result.chunks), 0, "应至少有 1 个 chunk")
        for ch in result.chunks:
            _assert_chunk_well_formed(self, ch, doc.doc_id)
        # 每个 chunk 的 section_id 都应能在 sections 中找到
        sec_ids = {s.section_id for s in result.sections}
        for ch in result.chunks:
            self.assertIn(ch.section_id, sec_ids)

    def test_frontmatter_and_wikilinks(self):
        """构造带 frontmatter + wikilink + 代码块的小样例。"""
        import tempfile
        content = """---
title: 测试笔记
tags: [a, b]
---

# 标题一

正文 [[三体]] 和 [[刘慈欣]]。

```python
def foo():
    return 42
```
"""
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
            f.write(content)
            tmp_path = f.name
        try:
            doc = _make_doc(tmp_path, "markdown")
            parser = self.registry.get_parser("markdown")
            result = parser.parse(doc)
            self.assertEqual(result.metadata.get("title"), "测试笔记")
            self.assertIn("三体", result.metadata.get("wikilinks", []))
            self.assertIn("刘慈欣", result.metadata.get("wikilinks", []))
            # 代码块应作为独立 chunk，类型为 code
            code_chunks = [c for c in result.chunks if c.chunk_type == "code"]
            self.assertGreater(len(code_chunks), 0, "代码块应被保留为独立 chunk")
            self.assertTrue(any("def foo" in c.content for c in code_chunks))
        finally:
            os.unlink(tmp_path)


class TestTextParser(unittest.TestCase):
    """纯文本解析器。"""

    @classmethod
    def setUpClass(cls):
        cls.config = _load_config()
        cls.registry = ParserRegistry(cls.config)

    def test_parse_real_text(self):
        sample = _find_sample(".txt")
        if not sample:
            self.skipTest("Archive 中无 .txt 样本")
        doc = _make_doc(sample, "text")
        parser = self.registry.get_parser("text")
        result = parser.parse(doc)
        self.assertGreater(len(result.chunks), 0)
        for ch in result.chunks:
            _assert_chunk_well_formed(self, ch, doc.doc_id)


class TestPDFParser(unittest.TestCase):
    """PDF 解析器：文本流 + 页码 + 图片标记。"""

    @classmethod
    def setUpClass(cls):
        cls.config = _load_config()
        cls.registry = ParserRegistry(cls.config)

    def test_parse_real_pdf(self):
        sample = _find_sample(".pdf", max_size_mb=3.0)
        if not sample:
            self.skipTest("Archive 中无小体积 .pdf 样本")
        doc = _make_doc(sample, "pdf")
        parser = self.registry.get_parser("pdf")
        result = parser.parse(doc)

        self.assertGreater(len(result.chunks), 0, "PDF 应产出 chunk")
        for ch in result.chunks:
            _assert_chunk_well_formed(self, ch, doc.doc_id)
        # 元数据应含页数
        self.assertIn("page_count", result.metadata)
        self.assertIsInstance(result.metadata["page_count"], int)
        # 至少有一个 chunk 带页码元数据（来自 fitz blocks）
        paged = [c for c in result.chunks if c.metadata.get("page") is not None]
        self.assertGreater(len(paged), 0, "应有 chunk 携带页码")


class TestEPUBParser(unittest.TestCase):
    """EPUB 解析器：fitz 优先 + zipfile 回退。"""

    @classmethod
    def setUpClass(cls):
        cls.config = _load_config()
        cls.registry = ParserRegistry(cls.config)

    def test_parse_real_epub(self):
        sample = _find_sample(".epub")
        if not sample:
            self.skipTest("Archive 中无 .epub 样本")
        doc = _make_doc(sample, "epub")
        parser = self.registry.get_parser("epub")
        result = parser.parse(doc)

        self.assertGreater(len(result.chunks), 0, "epub 应产出 chunk")
        for ch in result.chunks:
            _assert_chunk_well_formed(self, ch, doc.doc_id)
        # 若走了 zipfile 回退，元数据会标记 epub_fallback
        if "epub_fallback" in result.metadata:
            self.assertEqual(result.metadata["epub_fallback"], "zipfile")


class TestDOCXParser(unittest.TestCase):
    """DOCX 解析器：python-docx 优先 + zipfile 回退。"""

    @classmethod
    def setUpClass(cls):
        cls.config = _load_config()
        cls.registry = ParserRegistry(cls.config)

    def test_parse_real_docx(self):
        sample = _find_sample(".docx")
        if not sample:
            self.skipTest("Archive 中无 .docx 样本")
        doc = _make_doc(sample, "docx")
        parser = self.registry.get_parser("docx")
        result = parser.parse(doc)

        self.assertGreater(len(result.chunks), 0, "docx 应产出 chunk")
        for ch in result.chunks:
            _assert_chunk_well_formed(self, ch, doc.doc_id)


class TestChunkIdStability(unittest.TestCase):
    """chunk_id 稳定性：同文件两次解析 ID 一致（增量更新依赖）。"""

    @classmethod
    def setUpClass(cls):
        cls.config = _load_config()
        cls.registry = ParserRegistry(cls.config)

    def test_id_stability_markdown(self):
        sample = _find_sample(".md")
        if not sample:
            self.skipTest("Archive 中无 .md 样本")
        doc1 = _make_doc(sample, "markdown")
        doc2 = _make_doc(sample, "markdown")
        parser = self.registry.get_parser("markdown")
        r1 = parser.parse(doc1)
        r2 = parser.parse(doc2)
        ids1 = [c.chunk_id for c in r1.chunks]
        ids2 = [c.chunk_id for c in r2.chunks]
        self.assertEqual(ids1, ids2, "同文件两次解析 chunk_id 应一致")


if __name__ == "__main__":
    unittest.main(verbosity=2)
