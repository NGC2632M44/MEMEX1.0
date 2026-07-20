"""
MEMEX2.0 检索层测试套件

用临时 base_workspace 建索引，验证：
- 语义检索 + small-to-big 父段合并
- 精准检索（文件名/类型/域/时间/元数据）
- 关联检索（同主题/同作者）
- 混合检索（融合排序，权重归一化，reranker 关闭自动重归一）
- 意图分类路由

所有测试用临时路径，不碰现库。

运行：
    cd <YOUR_WORKSPACE>
    python -m pytest tests/test_search.py -q
    # 或无 pytest：
    python tests/test_search.py
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from memex.models import SourceDocument, DocStatus, Section, Chunk
from memex.utils.hash import text_hash, chunk_id
from memex.index.vector import VectorIndex
from memex.index.metadata import MetadataIndex
from memex.index.keyword import KeywordIndex
from memex.index.graph import GraphIndex, REL_SAME_TOPIC, REL_SAME_AUTHOR
from memex.extract.intent import classify_intent_fast, IntentClassifier
from memex.search import SemanticSearch, ExactSearch, RelationSearch, HybridSearch


def _make_config(tmpdir: str) -> dict:
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg = json.loads(json.dumps(cfg))
    cfg["system_config"]["base_workspace"] = tmpdir
    return cfg


def _synth_doc(doc_id: str, content: str, metadata: dict = None,
               created: datetime = None, raw_path: str = None) -> SourceDocument:
    """构造已解析的合成文档（含 chunk）。"""
    raw_path = raw_path or ("/fake/" + doc_id)
    ch_hash = text_hash(content)
    ch = Chunk(
        chunk_id=chunk_id(raw_path, ch_hash),
        doc_id=doc_id, section_id="sec-" + doc_id, content=content,
        chunk_type="text", parent_hash=ch_hash, header_path="测试章节",
        position=0, metadata={"chunk_hash": ch_hash, "sub_index": 0,
                              "header_path": "测试章节"},
    )
    sec = Section(section_id="sec-" + doc_id, doc_id=doc_id, level=1,
                  section_type="heading", title="测试章节", content=content,
                  start_pos=None, end_pos=None, page_num=0,
                  metadata={"parent_hash": ch_hash})
    return SourceDocument(
        doc_id=doc_id, origin_path=raw_path, raw_store_path=raw_path,
        filename=doc_id + ".md", file_type="markdown", mime_type="text/markdown",
        size_bytes=len(content), file_hash="x",
        created_at=created or datetime(2026, 7, 1),
        modified_at=created or datetime(2026, 7, 1),
        status=DocStatus.INDEXED, metadata=metadata or {},
        sections=[sec], chunks=[ch], parser_name="synthetic",
    )


class TestIntentClassifier(unittest.TestCase):
    """意图分类路由。"""

    def test_routing(self):
        cases = [
            ("量子纠缠是什么", "SCIENCE"),
            ("《心兽》的写作风格", "HUMANITIES"),
            ("孙悟空的性格特点", "HUMANITIES"),
            ("你好", "CHAT"),
            ("我的笔记怎么写", "NOTEBOOK"),
        ]
        for q, expected in cases:
            with self.subTest(q=q):
                result = classify_intent_fast(q)
                self.assertEqual(result["target_domain"], expected, f"查询 {q!r} 路由错误")

    def test_cache(self):
        clf = IntentClassifier()
        r1 = clf.classify("量子计算")
        r2 = clf.classify("量子计算")
        self.assertEqual(r1, r2)


class TestSemanticSearch(unittest.TestCase):
    """语义检索 + small-to-big。"""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="memex_sem_")
        cls.cfg = _make_config(cls.tmpdir)
        cls.vi = VectorIndex(cls.cfg, db_path=os.path.join(cls.tmpdir, "qdrant"))
        cls.mi = MetadataIndex(cls.cfg, db_path=os.path.join(cls.tmpdir, "memex.db"))
        cls.ki = KeywordIndex(cls.cfg, persist_path=os.path.join(cls.tmpdir, "kw.json"))
        cls.gi = GraphIndex(cls.cfg, persist_path=os.path.join(cls.tmpdir, "rel.jsonl"))
        cls.semantic = SemanticSearch(cls.vi, cls.cfg)

        # 建几个合成文档
        cls.docs = [
            _synth_doc("s-1", "量子纠缠与退相干是量子力学的核心现象。",
                       metadata={"domain": "SCIENCE"}),
            _synth_doc("s-2", "蛋白质折叠的实验方法涉及分子动力学模拟。",
                       metadata={"domain": "SCIENCE"}),
            _synth_doc("s-3", "红楼梦的主题思想与贾宝玉的人物形象。",
                       metadata={"domain": "HUMANITIES"}),
        ]
        for d in cls.docs:
            cls.vi.index_document(d, d.metadata["domain"])
            cls.mi.upsert_document(d, domain=d.metadata["domain"])
            cls.mi.upsert_chunks(d)
            cls.ki.index_document(d)
        cls.ki.save()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.vi.close()
        except Exception:
            pass
        cls.mi.close()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_semantic_retrieval(self):
        results = self.semantic.search("量子力学现象", target_domain="SCIENCE")
        self.assertGreater(len(results), 0, "语义检索应命中")
        # s-1 的内容应排在前面
        top = results[0]
        self.assertIn("量子", top.content)

    def test_small_to_big_expansion(self):
        # small-to-big 后 page_content 应包含父段完整内容
        results = self.semantic.search("量子纠缠", target_domain="SCIENCE")
        self.assertGreater(len(results), 0)
        # 父段只有一个 chunk，扩展后内容应非空
        self.assertTrue(results[0].content.strip())

    def test_format_context(self):
        results = self.semantic.search("蛋白质", target_domain="SCIENCE")
        blocks, trace = self.semantic.format_context(results)
        self.assertGreater(len(blocks), 0)
        self.assertIn("[引用编号: 1]", blocks[0])
        self.assertIn("1", trace)


class TestExactSearch(unittest.TestCase):
    """精准检索。"""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="memex_exact_")
        cls.cfg = _make_config(cls.tmpdir)
        cls.mi = MetadataIndex(cls.cfg, db_path=os.path.join(cls.tmpdir, "memex.db"))
        cls.exact = ExactSearch(cls.mi, cls.cfg)
        # 建合成文档
        cls.docs = [
            _synth_doc("e-1", "内容1", metadata={"domain": "SCIENCE", "tags": ["AI", "NLP"]}),
            _synth_doc("e-2", "内容2", metadata={"domain": "HUMANITIES", "tags": ["小说"]}),
        ]
        cls.docs[0].filename = "量子计算讲义.md"
        cls.docs[1].filename = "红楼梦解读.md"
        for d in cls.docs:
            cls.mi.upsert_document(d, domain=d.metadata["domain"])

    @classmethod
    def tearDownClass(cls):
        cls.mi.close()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_by_filename(self):
        hits = self.exact.by_filename("量子")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["doc_id"], "e-1")

    def test_by_domain(self):
        sci = self.exact.by_domain("SCIENCE")
        self.assertEqual(len(sci), 1)
        self.assertEqual(sci[0]["doc_id"], "e-1")

    def test_search_combined(self):
        hits = self.exact.search(domain="HUMANITIES")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["doc_id"], "e-2")

    def test_by_metadata_tag(self):
        hits = self.exact.by_metadata("tags", "AI")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["doc_id"], "e-1")


class TestRelationSearch(unittest.TestCase):
    """关联检索。"""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="memex_rel_")
        cls.cfg = _make_config(cls.tmpdir)
        cls.mi = MetadataIndex(cls.cfg, db_path=os.path.join(cls.tmpdir, "memex.db"))
        cls.gi = GraphIndex(cls.cfg, persist_path=os.path.join(cls.tmpdir, "rel.jsonl"))
        cls.relation = RelationSearch(cls.gi, cls.mi, cls.cfg)
        # 两个同主题文档
        cls.d1 = _synth_doc("r-1", "内容", metadata={"tags": ["量子", "物理"], "authors": ["张三"]})
        cls.d2 = _synth_doc("r-2", "内容", metadata={"tags": ["量子"], "authors": ["张三"]})
        cls.mi.upsert_document(cls.d1, domain="SCIENCE")
        cls.mi.upsert_document(cls.d2, domain="SCIENCE")
        cls.gi.add_document(cls.d1)
        cls.gi.add_document(cls.d2)
        cls.gi.derive_relations()

    @classmethod
    def tearDownClass(cls):
        cls.mi.close()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_same_topic(self):
        related = self.relation.same_topic("r-1")
        self.assertTrue(any(r["doc_id"] == "r-2" for r in related))

    def test_same_author(self):
        related = self.relation.same_author("r-1")
        self.assertTrue(any(r["doc_id"] == "r-2" for r in related))

    def test_related_docs_enriched(self):
        related = self.relation.related_docs("r-1")
        self.assertGreater(len(related), 0)
        # 元数据补全
        self.assertIsNotNone(related[0].get("filename"))


class TestHybridSearch(unittest.TestCase):
    """混合检索。"""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="memex_hyb_")
        cls.cfg = _make_config(cls.tmpdir)
        cls.vi = VectorIndex(cls.cfg, db_path=os.path.join(cls.tmpdir, "qdrant"))
        cls.mi = MetadataIndex(cls.cfg, db_path=os.path.join(cls.tmpdir, "memex.db"))
        cls.ki = KeywordIndex(cls.cfg, persist_path=os.path.join(cls.tmpdir, "kw.json"))
        cls.gi = GraphIndex(cls.cfg, persist_path=os.path.join(cls.tmpdir, "rel.jsonl"))
        cls.semantic = SemanticSearch(cls.vi, cls.cfg)
        cls.exact = ExactSearch(cls.mi, cls.cfg)
        cls.relation = RelationSearch(cls.gi, cls.mi, cls.cfg)
        cls.hybrid = HybridSearch(cls.semantic, cls.exact, cls.relation, config=cls.cfg)
        cls.hybrid.attach_keyword_index(cls.ki)

        cls.docs = [
            _synth_doc("h-1", "量子纠缠与退相干是量子力学的核心现象。",
                       metadata={"domain": "SCIENCE", "tags": ["量子", "物理"]}),
            _synth_doc("h-2", "蛋白质折叠的实验方法。",
                       metadata={"domain": "SCIENCE", "tags": ["生物"]}),
            _synth_doc("h-3", "红楼梦的主题与贾宝玉形象。",
                       metadata={"domain": "HUMANITIES", "tags": ["小说"]}),
        ]
        for d in cls.docs:
            cls.vi.index_document(d, d.metadata["domain"])
            cls.mi.upsert_document(d, domain=d.metadata["domain"])
            cls.mi.upsert_chunks(d)
            cls.ki.index_document(d)
            cls.gi.add_document(d)
        cls.ki.save()
        cls.gi.derive_relations()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.vi.close()
        except Exception:
            pass
        cls.mi.close()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_hybrid_returns_results(self):
        results, stats = self.hybrid.search("量子力学现象", top_k=5)
        self.assertGreater(len(results), 0)
        self.assertIn("semantic", stats)
        self.assertEqual(stats["intent"]["target_domain"], "SCIENCE")

    def test_chat_returns_empty(self):
        results, stats = self.hybrid.search("你好", top_k=5)
        self.assertEqual(len(results), 0)
        self.assertEqual(stats["intent"]["target_domain"], "CHAT")

    def test_weights_normalized_when_reranker_off(self):
        # config 默认 enable_reranker=false → γ 应归零并重归一
        a, b, g, d, e = self.hybrid._normalized_weights()
        self.assertEqual(g, 0.0, "reranker 关闭时 γ 应为 0")
        total = a + b + d + e
        self.assertAlmostEqual(total, 1.0, places=5)

    def test_final_score_computed(self):
        results, _ = self.hybrid.search("蛋白质实验", top_k=5)
        self.assertGreater(len(results), 0)
        # 每个 result 应有 _final_score 元数据
        self.assertIn("_final_score", results[0].metadata)


if __name__ == "__main__":
    unittest.main(verbosity=2)
