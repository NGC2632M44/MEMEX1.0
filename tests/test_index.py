"""
MEMEX2.0 索引层测试套件

用临时 base_workspace（临时 qdrant/sqlite/keyword/relations 路径），
不污染现有 qdrant_storage 与 data/memex.db。
覆盖：向量索引 upsert+query、元数据 SQLite CRUD、关键词 BM25、关系图派生、
AsyncProcessor 端到端解析+索引流程。

运行：
    cd <YOUR_WORKSPACE>
    python -m pytest tests/test_index.py -q
    # 或无 pytest：
    python tests/test_index.py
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

from memex.models import SourceDocument, DocStatus, Job, Section, Chunk
from memex.index.metadata import MetadataIndex
from memex.index.keyword import KeywordIndex, tokenize
from memex.index.graph import GraphIndex, REL_SAME_TOPIC, REL_SAME_AUTHOR
from memex.registry import FileRegistry
from memex.worker import JobQueue


def _make_config(tmpdir: str) -> dict:
    """构造临时 base_workspace 的 config，避免污染现库。"""
    cfg_path = PROJECT_ROOT / "config.json"
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg = json.loads(json.dumps(cfg))  # deep copy
    cfg["system_config"]["base_workspace"] = tmpdir
    return cfg


def _make_doc(file_path: str, file_type: str, doc_id: str = None,
              metadata: dict = None) -> SourceDocument:
    stat = os.stat(file_path)
    return SourceDocument(
        doc_id=doc_id or str(uuid.uuid4()),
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
        metadata=metadata or {},
    )


def _make_synthetic_doc(doc_id: str, content: str, metadata: dict = None) -> SourceDocument:
    """构造一个已解析好（含 chunk）的合成文档，便于隔离测试索引逻辑。"""
    from memex.utils.hash import text_hash, chunk_id
    ch_hash = text_hash(content)
    ch = Chunk(
        chunk_id=chunk_id("/fake/" + doc_id, ch_hash),
        doc_id=doc_id,
        section_id="sec-" + doc_id,
        content=content,
        chunk_type="text",
        parent_hash=ch_hash,
        header_path="测试",
        position=0,
        metadata={"chunk_hash": ch_hash, "sub_index": 0, "header_path": "测试"},
    )
    sec = Section(
        section_id="sec-" + doc_id, doc_id=doc_id, level=1, section_type="heading",
        title="测试", content=content, start_pos=None, end_pos=None, page_num=None,
        metadata={"parent_hash": ch_hash},
    )
    stat = None
    return SourceDocument(
        doc_id=doc_id, origin_path="/fake/" + doc_id, raw_store_path="/fake/" + doc_id,
        filename=doc_id + ".md", file_type="markdown", mime_type="text/markdown",
        size_bytes=len(content), file_hash="x", created_at=datetime(2026, 7, 1),
        modified_at=datetime(2026, 7, 1), status=DocStatus.INDEXED,
        metadata=metadata or {}, sections=[sec], chunks=[ch],
        parser_name="synthetic",
    )


class TestMetadataIndex(unittest.TestCase):
    """元数据 SQLite 索引。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="memex_meta_")
        self.cfg = _make_config(self.tmpdir)
        self.mi = MetadataIndex(self.cfg, db_path=os.path.join(self.tmpdir, "memex.db"))

    def tearDown(self):
        self.mi.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_upsert_and_get(self):
        doc = _make_synthetic_doc("doc-A", "量子纠缠是量子力学的核心现象。",
                                  metadata={"domain": "SCIENCE"})
        self.mi.upsert_document(doc, domain="SCIENCE")
        self.mi.upsert_chunks(doc)
        got = self.mi.get_document("doc-A")
        self.assertIsNotNone(got)
        self.assertEqual(got["domain"], "SCIENCE")
        self.assertEqual(got["file_type"], "markdown")

    def test_status_workflow(self):
        doc = _make_synthetic_doc("doc-B", "内容")
        self.mi.upsert_document(doc, domain="NOTEBOOK")
        self.mi.update_status("doc-B", DocStatus.INDEXED, indexed_at=datetime.now())
        got = self.mi.get_document("doc-B")
        self.assertEqual(got["status"], "indexed")
        self.assertIsNotNone(got["indexed_at"])

    def test_list_and_count(self):
        for i, dom in enumerate(["SCIENCE", "HUMANITIES", "NOTEBOOK"]):
            d = _make_synthetic_doc(f"doc-{i}", f"内容 {i}", metadata={"domain": dom})
            self.mi.upsert_document(d, domain=dom)
        sci = self.mi.list_documents(domain="SCIENCE")
        self.assertEqual(len(sci), 1)
        counts = self.mi.count_by_status()
        self.assertEqual(sum(counts.values()), 3)

    def test_filename_search(self):
        doc = _make_synthetic_doc("doc-X", "内容", metadata={})
        doc.filename = "量子力学讲义.md"
        self.mi.upsert_document(doc, domain="SCIENCE")
        hits = self.mi.search_by_filename("量子")
        self.assertEqual(len(hits), 1)


class TestKeywordIndex(unittest.TestCase):
    """BM25 关键词索引。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="memex_kw_")
        self.cfg = _make_config(self.tmpdir)
        self.ki = KeywordIndex(self.cfg, persist_path=os.path.join(self.tmpdir, "kw.json"))

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_tokenize_mixed(self):
        toks = tokenize("量子纠缠 quantum entanglement 实验")
        self.assertIn("量子", toks)
        self.assertIn("quatum" if False else "quantum", toks)  # 英文 token 保留
        self.assertIn("实验", toks)

    def test_index_and_search(self):
        doc = _make_synthetic_doc("k-doc", "量子纠缠与退相干是量子力学核心。")
        self.ki.index_document(doc)
        hits = self.ki.search("量子纠缠", top_k=5)
        self.assertGreater(len(hits), 0)
        self.assertEqual(hits[0][0], doc.chunks[0].chunk_id)

    def test_remove_and_persist(self):
        doc = _make_synthetic_doc("k-doc2", "蛋白质折叠实验方法")
        self.ki.index_document(doc)
        self.ki.save()
        # 重新加载
        ki2 = KeywordIndex(self.cfg, persist_path=os.path.join(self.tmpdir, "kw.json"))
        self.assertGreater(ki2.n_docs, 0)
        ki2.remove_document("k-doc2")
        self.assertEqual(ki2.n_docs, 0)


class TestGraphIndex(unittest.TestCase):
    """关系图索引。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="memex_graph_")
        self.cfg = _make_config(self.tmpdir)
        self.gi = GraphIndex(self.cfg, persist_path=os.path.join(self.tmpdir, "rel.jsonl"))

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_same_topic_relation(self):
        # 两个文档共享 tag/wikilink → 派生 same_topic
        d1 = _make_synthetic_doc("g-1", "内容一", metadata={"tags": ["量子", "物理"], "wikilinks": ["薛定谔"]})
        d2 = _make_synthetic_doc("g-2", "内容二", metadata={"tags": ["量子"], "wikilinks": ["薛定谔", "海森堡"]})
        self.gi.add_document(d1)
        self.gi.add_document(d2)
        self.gi.derive_relations()
        neighbors = self.gi.get_neighbors("g-1")
        self.assertGreater(len(neighbors), 0)
        rels = {n["relation_type"] for n in neighbors}
        self.assertIn(REL_SAME_TOPIC, rels)

    def test_same_author_relation(self):
        d1 = _make_synthetic_doc("g-3", "内容三", metadata={"authors": ["张三"]})
        d2 = _make_synthetic_doc("g-4", "内容四", metadata={"author": "张三"})
        self.gi.add_document(d1)
        self.gi.add_document(d2)
        self.gi.derive_relations()
        neighbors = self.gi.get_neighbors("g-3")
        rels = {n["relation_type"] for n in neighbors}
        self.assertIn(REL_SAME_AUTHOR, rels)

    def test_persist_and_reload(self):
        d1 = _make_synthetic_doc("g-5", "内容", metadata={"tags": ["AI"]})
        d2 = _make_synthetic_doc("g-6", "内容", metadata={"tags": ["AI"]})
        self.gi.add_document(d1)
        self.gi.add_document(d2)
        self.gi.derive_relations()
        self.gi.save()
        gi2 = GraphIndex(self.cfg, persist_path=os.path.join(self.tmpdir, "rel.jsonl"))
        self.assertGreater(gi2.edge_count(), 0)

    def test_isolated_node_persists_across_process(self):
        """P26 Bug 2 根因 A 回归：孤立节点（无边）save 后跨进程重载不丢。

        单 add 一个文档但**不 derive**（不派生任何边）→ save → 重新构造
        GraphIndex → 节点必须仍在。旧 save 只遍历 edges 会漏掉孤立节点。
        """
        d = _make_synthetic_doc("g-iso", "孤立节点内容", metadata={"tags": ["独有tag"]})
        self.gi.add_document(d)
        # 关键：不调 derive_relations，节点无任何边
        self.assertEqual(self.gi.edge_count(), 0)
        self.gi.save()
        # 跨「进程」重载（重新构造 = 模拟 daemon 下次 --once 的 _load）
        gi2 = GraphIndex(self.cfg, persist_path=os.path.join(self.tmpdir, "rel.jsonl"))
        self.assertEqual(gi2.node_count(), 1, "孤立节点必须跨进程持久化")
        self.assertIn("g-iso", gi2.graph.nodes)

    def test_features_rebuild_after_reload(self):
        """P26 Bug 2 根因 B 回归：_doc_features 跨进程必须从节点属性重建。

        进程 A add 带 tags/authors 的文档 → save（不 derive，features 仅在内存与节点属性）。
        进程 B 重载后 `_doc_features` 必须由 _rebuild_features_from_nodes 恢复，
        否则后续 derive_relations 看不到旧文档特征，会先清旧 auto 边再派生 0 边。
        """
        d1 = _make_synthetic_doc("g-f1", "内容", metadata={"tags": ["量子"], "authors": ["张三"]})
        d2 = _make_synthetic_doc("g-f2", "内容", metadata={"tags": ["量子"], "authors": ["张三"]})
        self.gi.add_document(d1)
        self.gi.add_document(d2)
        self.gi.save()
        # 跨进程重载
        gi2 = GraphIndex(self.cfg, persist_path=os.path.join(self.tmpdir, "rel.jsonl"))
        # _doc_features 应被重建，长度 = 节点数
        self.assertEqual(len(gi2._doc_features), gi2.node_count())
        self.assertIn("g-f1", gi2._doc_features)
        self.assertIn("量子", gi2._doc_features["g-f1"]["tags"])
        self.assertEqual(gi2._doc_features["g-f1"]["created_month"], "2026-07")

    def test_cross_process_incremental_does_not_lose_edges(self):
        """P26 Bug 2 完整后果链回归：进程 A 存满图 → 进程 B 增量加 1 文档 + derive + save
        → 旧边必须保留，不能因 features 空而清成 0。

        这是真实 daemon 场景：每次 --once 是独立进程，_load → add → derive → save 跨进程。
        """
        # 进程 A：建 3 个同 tag 文档 + derive（same_topic 全连接）+ save
        for i in range(3):
            self.gi.add_document(_make_synthetic_doc(
                f"g-a{i}", f"内容{i}", metadata={"tags": ["共享主题"]}))
        self.gi.derive_relations()
        edges_a = self.gi.edge_count()
        self.assertGreater(edges_a, 0, "A 应派生出 same_topic 边")
        self.gi.save()

        # 进程 B：重载 + 加 1 个新文档（不同 tag，不与旧的连）+ derive + save
        gi2 = GraphIndex(self.cfg, persist_path=os.path.join(self.tmpdir, "rel.jsonl"))
        self.assertEqual(gi2.edge_count(), edges_a, "B 重载应读回全部旧边")
        gi2.add_document(_make_synthetic_doc(
            "g-bnew", "新内容", metadata={"tags": ["全新主题"]}))
        gi2.derive_relations()
        gi2.save()
        # 旧边必须仍在（B 的 derive 不应清掉 A 的 auto 边）
        gi3 = GraphIndex(self.cfg, persist_path=os.path.join(self.tmpdir, "rel.jsonl"))
        self.assertGreaterEqual(gi3.edge_count(), edges_a,
                               "B 增量后旧边不能丢")
        # 旧节点全在
        for i in range(3):
            self.assertIn(f"g-a{i}", gi3.graph.nodes)


class TestRegistryCorruptJsonl(unittest.TestCase):
    """registry.jsonl 空/损坏行的防御测试（P26 §6.3 盲区）。

    P26 Bug 1：真实环境 registry.jsonl 初始是单个 \\n 空行，`_find_by_hash` 的
    `json.loads(line)` 抛 JSONDecodeError（是 ValueError 子类），被
    `register_inplace` 的 `except ValueError` 当「已存在」静默吞掉，导致
    daemon 从来没能注册任何新文件。

    临时目录里 registry.jsonl 一开始**不存在**，走 `if not exists: return None`
    早返回，碰不到「文件存在但内容异常」的路径。本组测试专门覆盖该盲区。
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="memex_reg_")
        self.cfg = _make_config(self.tmpdir)
        self.reg = FileRegistry(self.cfg)
        # registry_path 已由 __init__ 创建父目录，但文件本身不存在
        self.reg_path = self.reg.registry_path

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_registry_row(self, doc_id, file_hash="h", status="pending"):
        """构造一条合法的 registry.jsonl 行（SourceDocument 全字段）。"""
        return {
            "doc_id": doc_id,
            "origin_path": f"/fake/{doc_id}",
            "raw_store_path": f"/fake/{doc_id}",
            "filename": f"{doc_id}.md",
            "file_type": "markdown",
            "mime_type": "text/markdown",
            "size_bytes": 100,
            "file_hash": file_hash,
            "created_at": "2026-07-15T00:00:00",
            "modified_at": "2026-07-15T00:00:00",
            "indexed_at": None,
            "status": status,
            "metadata": {},
            "sections": [],
            "chunks": [],
            "entities": [],
            "relations": [],
            "parser_name": None,
            "error_message": None,
        }

    def _write_registry(self, text: str):
        """直接写坏 registry.jsonl（绕过 _append_to_registry）。"""
        with open(self.reg_path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_find_by_hash_on_single_newline_file(self):
        """P26 Bug 1 原始触发场景：registry 是单个 \\n 空行。"""
        self._write_registry("\n")
        # _find_by_hash 不应崩，应返回 None（没找到）
        self.assertIsNone(self.reg._find_by_hash("anyhash"))

    def test_find_by_hash_on_blank_and_corrupt_lines(self):
        """空行 / 损坏行 / 正常行 穿插：损坏行不阻塞，正常行能命中。"""
        good = json.dumps(self._make_registry_row("d1", file_hash="HASH_OK"),
                          ensure_ascii=False)
        self._write_registry(f"\n{good}\n{{not valid json\n\n")
        # 损坏行被跳过，good 行能命中
        hit = self.reg._find_by_hash("HASH_OK")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["doc_id"], "d1")
        # 不存在的 hash 返回 None，不崩
        self.assertIsNone(self.reg._find_by_hash("NOPE"))

    def test_find_by_hash_corrupt_only_does_not_raise(self):
        """纯损坏行不崩。"""
        self._write_registry("{{broken\n!!!\n")
        self.assertIsNone(self.reg._find_by_hash("x"))

    def test_register_inplace_not_falsely_dup_on_empty_registry(self):
        """P26 Bug 1 的业务后果：空 registry 不应误判「已存在」。

        用一个真实小文件 register_inplace，必须成功（不抛「已存在」ValueError）。
        这是 daemon 投递新文件的核心路径。
        """
        # 先把 registry 写成单个空行（模拟真实环境初始态）
        self._write_registry("\n")
        sample = None
        for p in (PROJECT_ROOT / "Archive").glob("*.md"):
            if p.stat().st_size < 30000:
                sample = str(p)
                break
        if not sample:
            self.skipTest("Archive 无小 md 样本")
        # 不应抛 ValueError「已存在」
        doc = self.reg.register_inplace(sample)
        self.assertEqual(doc.status, DocStatus.PENDING)
        # 写入后 registry 应有 1 条有效行（+ 原空行）
        with open(self.reg_path, "r", encoding="utf-8") as f:
            lines = [l for l in f.read().splitlines() if l.strip()]
        self.assertEqual(len(lines), 1)

    def test_get_document_on_corrupt_registry(self):
        """get_document 在损坏 registry 上不崩，正常行能取回。"""
        good = json.dumps(self._make_registry_row("dX"), ensure_ascii=False)
        self._write_registry(f"\n{good}\n{{bad\n")
        got = self.reg.get_document("dX")
        self.assertIsNotNone(got)
        self.assertEqual(got.doc_id, "dX")
        self.assertIsNone(self.reg.get_document("nope"))

    def test_list_documents_on_corrupt_registry(self):
        """list_documents 在损坏 registry 上不崩，正常行能列出。"""
        good = json.dumps(self._make_registry_row("dL", status="pending"),
                          ensure_ascii=False)
        self._write_registry(f"\n{{bad\n{good}\n")
        docs = self.reg.list_documents(limit=10)
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0].doc_id, "dL")

    def test_update_status_on_corrupt_registry(self):
        """update_status 在损坏 registry 上不崩，能更新正常行。"""
        good = json.dumps(self._make_registry_row("dU", status="pending"),
                          ensure_ascii=False)
        self._write_registry(f"\n{{bad\n{good}\n")
        self.reg.update_status("dU", DocStatus.INDEXED, parser_name="markdown")
        got = self.reg.get_document("dU")
        self.assertEqual(got.status, DocStatus.INDEXED)

    def test_delete_document_on_corrupt_registry(self):
        """delete_document 在损坏 registry 上不崩，能删正常行。"""
        good = json.dumps(self._make_registry_row("dD"), ensure_ascii=False)
        self._write_registry(f"\n{{bad\n{good}\n")
        self.reg.delete_document("dD")
        self.assertIsNone(self.reg.get_document("dD"))


class TestJobQueueCorruptJsonl(unittest.TestCase):
    """jobs.jsonl 空/损坏行防御测试（P26 §6.3 盲区，worker.py 3 处修复）。

    P26 Bug 1 同类问题：worker.py 的 get_job / list_jobs / _update_job_status
    也是 `for line in f: json.loads(line)`，空行/损坏行会让 daemon 任务状态
    查询崩。临时目录里 jobs.jsonl 一开始不存在，碰不到该路径。
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="memex_job_")
        self.cfg = _make_config(self.tmpdir)
        self.jq = JobQueue(self.cfg)
        self.jobs_path = self.jq.jobs_path

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_job_row(self, job_id, doc_id="d1", status="pending"):
        """构造一条合法的 jobs.jsonl 行（Job 全字段）。"""
        return {
            "job_id": job_id,
            "doc_id": doc_id,
            "job_type": "parse",
            "status": status,
            "created_at": "2026-07-15T00:00:00",
            "started_at": None,
            "completed_at": None,
            "retry_count": 0,
            "error_message": None,
            "result": None,
        }

    def _write_jobs(self, text: str):
        with open(self.jobs_path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_get_job_on_empty_newline_file(self):
        self._write_jobs("\n")
        self.assertIsNone(self.jq.get_job("any"))

    def test_get_job_skips_corrupt_lines(self):
        good = json.dumps(self._make_job_row("j1"), ensure_ascii=False)
        self._write_jobs(f"\n{{bad\n{good}\n")
        job = self.jq.get_job("j1")
        self.assertIsNotNone(job)
        self.assertEqual(job.job_id, "j1")
        self.assertIsNone(self.jq.get_job("nope"))

    def test_list_jobs_skips_corrupt_lines(self):
        good = json.dumps(self._make_job_row("j2"), ensure_ascii=False)
        self._write_jobs(f"\n{{bad\n{good}\n")
        jobs = self.jq.list_jobs(limit=10)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].job_id, "j2")

    def test_update_job_status_skips_corrupt_lines(self):
        good = json.dumps(self._make_job_row("j3"), ensure_ascii=False)
        self._write_jobs(f"\n{{bad\n{good}\n")
        self.jq._update_job_status("j3", "completed")
        job = self.jq.get_job("j3")
        self.assertEqual(job.status, "completed")


class TestAsyncProcessorEndToEnd(unittest.TestCase):
    """端到端：解析 + 域分类 + 四路索引写入 + 检索验证。

    注意：本用例加载 bge embedding 模型，较慢（~10s），但确保整条索引链路可用。
    """

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="memex_e2e_")
        cls.cfg = _make_config(cls.tmpdir)
        from memex.index.vector import VectorIndex
        from memex.parsers import ParserRegistry
        from memex.registry import FileRegistry
        from memex.worker import JobQueue, AsyncProcessor
        cls.mi = MetadataIndex(cls.cfg, db_path=os.path.join(cls.tmpdir, "memex.db"))
        cls.ki = KeywordIndex(cls.cfg, persist_path=os.path.join(cls.tmpdir, "kw.json"))
        cls.gi = GraphIndex(cls.cfg, persist_path=os.path.join(cls.tmpdir, "rel.jsonl"))
        cls.pr = ParserRegistry(cls.cfg)
        cls.vi = VectorIndex(cls.cfg, db_path=os.path.join(cls.tmpdir, "qdrant"))
        cls.ap = AsyncProcessor(
            FileRegistry(cls.cfg), JobQueue(cls.cfg), cls.pr,
            cls.vi, cls.mi, cls.ki, cls.gi,
        )

    @classmethod
    def tearDownClass(cls):
        try:
            cls.vi.close()
        except Exception:
            pass
        cls.mi.close()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_parse_and_index_real_markdown(self):
        sample = None
        for p in (PROJECT_ROOT / "Archive").glob("*.md"):
            if p.stat().st_size < 50000:
                sample = str(p)
                break
        if not sample:
            self.skipTest("Archive 无小 .md 样本")
        doc = _make_doc(sample, "markdown")
        ok = self.ap.process_file(doc)
        self.assertTrue(ok, "process_file 应成功")
        # 域分类写入 metadata
        self.assertIn("domain", doc.metadata)
        # 向量库可检索回
        q = doc.chunks[0].content[:60]
        pts = self.vi.query(q, domain="HYBRID", top_k=5)
        self.assertGreater(len(pts), 0, "向量检索应命中")
        # 元数据 SQLite 可查
        got = self.mi.get_document(doc.doc_id)
        self.assertIsNotNone(got)
        self.assertEqual(got["status"], "indexed")
        # BM25 可命中（用内容里真实存在的词检索，避免 markdown 标记符号干扰）
        from memex.index.keyword import tokenize
        real_tokens = [t for t in tokenize(doc.chunks[0].content) if not t.startswith("#")][:3]
        self.assertTrue(real_tokens, "切分内容应能抽出可用关键词")
        hits = self.ki.search(" ".join(real_tokens), top_k=5)
        self.assertGreater(len(hits), 0)
        # 关系图节点已注册
        self.assertGreaterEqual(self.gi.node_count(), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
