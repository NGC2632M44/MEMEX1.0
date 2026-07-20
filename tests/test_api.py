"""
MEMEX2.0 FastAPI API 测试套件

用 starlette TestClient（不真实起 uvicorn），临时 base_workspace 隔离，不碰现库。
覆盖：health / stats / search / documents 列表 / 单文档 / 关联 / 文件名检索 / backfill。

运行：
    cd <YOUR_WORKSPACE>
    python tests/test_api.py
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

from starlette.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _make_config(tmpdir: str) -> dict:
    """构造临时 base_workspace 的 config（同 test_index 模式）。"""
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg = json.loads(json.dumps(cfg))
    cfg["system_config"]["base_workspace"] = tmpdir
    cfg["vault"]["path"] = os.path.join(tmpdir, "vault")
    cfg["raw_store"]["path"] = os.path.join(tmpdir, "raw_store")
    return cfg


def _make_synthetic_doc(doc_id: str, content: str, metadata: dict = None):
    """构造一个已解析好（含 chunk）的合成文档。"""
    from memex.utils.hash import text_hash, chunk_id
    from memex.models import SourceDocument, DocStatus, Section, Chunk
    ch_hash = text_hash(content)
    ch = Chunk(
        chunk_id=chunk_id("/fake/" + doc_id, ch_hash),
        doc_id=doc_id, section_id="sec-" + doc_id, content=content,
        chunk_type="text", parent_hash=ch_hash, header_path="测试",
        position=0,
        metadata={"chunk_hash": ch_hash, "sub_index": 0, "header_path": "测试"},
    )
    sec = Section(
        section_id="sec-" + doc_id, doc_id=doc_id, level=1, section_type="heading",
        title="测试", content=content, start_pos=None, end_pos=None, page_num=None,
        metadata={"parent_hash": ch_hash},
    )
    return SourceDocument(
        doc_id=doc_id, origin_path="/fake/" + doc_id, raw_store_path="/fake/" + doc_id,
        filename=doc_id + ".md", file_type="markdown", mime_type="text/markdown",
        size_bytes=len(content), file_hash="x", created_at=datetime(2026, 7, 1),
        modified_at=datetime(2026, 7, 1), status=DocStatus.INDEXED,
        metadata=metadata or {}, sections=[sec], chunks=[ch], parser_name="synthetic",
    )


class TestApiBase(unittest.TestCase):
    """通用 setUp/tearDown：临时库 + 写临时 config + 起 TestClient。"""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="memex_api_")
        cls.cfg = _make_config(cls.tmpdir)
        # 把临时 config 写盘，让 api.app._load_config 读到
        cfg_path = Path(cls.tmpdir) / "config.json"
        cfg_path.write_text(json.dumps(cls.cfg, ensure_ascii=False), encoding="utf-8")
        # monkeypatch api.app.PROJECT_ROOT 指向 tmpdir（_load_config 找 config.json）
        import api.app as api_app
        cls._orig_root = api_app.PROJECT_ROOT
        api_app.PROJECT_ROOT = Path(cls.tmpdir)
        # TestClient 进入 context 时触发 lifespan startup → _STATE 填充
        cls.client = TestClient(api_app.app)
        cls.client.__enter__()
        cls.api_app = api_app

    @classmethod
    def tearDownClass(cls):
        cls.api_app.PROJECT_ROOT = cls._orig_root
        try:
            cls.client.__exit__(None, None, None)
        except Exception:
            pass
        shutil.rmtree(cls.tmpdir, ignore_errors=True)


class TestApiReadOnly(TestApiBase):
    """只读端点：health / stats / documents / related / by-filename。"""

    def setUp(self):
        # 注入 3 个合成文档到临时 SQLite/BM25/graph
        mi = self.api_app._STATE["mi"]
        ki = self.api_app._STATE["ki"]
        gi = self.api_app._STATE["gi"]
        for i, (did, dom, tags) in enumerate([
            ("api-doc-A", "SCIENCE", ["量子", "物理"]),
            ("api-doc-B", "SCIENCE", ["量子"]),
            ("api-doc-C", "HUMANITIES", ["尼采"]),
        ]):
            doc = _make_synthetic_doc(did, f"量子纠缠内容 {did} 物理实验",
                                       metadata={"domain": dom, "tags": tags})
            mi.upsert_document(doc, domain=dom)
            ki.index_document(doc)
            gi.add_document(doc)
        gi.derive_relations()

    def test_health(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["status"], "ok")
        self.assertTrue(body["components"]["metadata"])

    def test_stats(self):
        r = self.client.get("/stats")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertIn("documents_by_status", body)
        self.assertGreaterEqual(sum(body["documents_by_status"].values()), 3)
        self.assertGreaterEqual(body["graph_nodes"], 3)
        self.assertGreaterEqual(body["bm25_chunks"], 3)

    def test_documents_list_by_domain(self):
        r = self.client.get("/documents", params={"domain": "SCIENCE"})
        self.assertEqual(r.status_code, 200)
        docs = r.json()
        self.assertEqual(len(docs), 2)
        for d in docs:
            self.assertEqual(d["domain"], "SCIENCE")

    def test_document_detail(self):
        r = self.client.get("/documents/api-doc-A")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["doc_id"], "api-doc-A")

    def test_document_detail_404(self):
        r = self.client.get("/documents/no-such-doc")
        self.assertEqual(r.status_code, 404)

    def test_documents_by_filename(self):
        r = self.client.get("/documents/by-filename", params={"q": "api-doc-B"})
        self.assertEqual(r.status_code, 200)
        docs = r.json()
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]["doc_id"], "api-doc-B")

    def test_related(self):
        # api-doc-A 与 api-doc-B 共享 tag 量子 → same_topic 关联
        r = self.client.get("/documents/api-doc-A/related")
        self.assertEqual(r.status_code, 200)
        related = r.json()
        related_ids = [d.get("doc_id") for d in related]
        self.assertIn("api-doc-B", related_ids)


class TestApiBackfill(TestApiBase):
    """backfill 端点：空 00_Inbox 返回 0。"""

    def test_backfill_empty_inbox(self):
        # 临时 vault 无 00_Inbox 文件 → backfill 应返回 0
        r = self.client.post("/backfill")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["backfilled"], 0)


class TestApiSearch(TestApiBase):
    """/search 与 /query-note：需 VectorIndex，临时库内建向量点。"""

    def setUp(self):
        # 注入 2 个 SCIENCE 文档并索引到临时 qdrant（/search 触发惰性 vi）
        mi = self.api_app._STATE["mi"]
        ki = self.api_app._STATE["ki"]
        gi = self.api_app._STATE["gi"]
        for did, tags in [
            ("search-doc-A", ["量子", "纠缠"]),
            ("search-doc-B", ["量子", "退相干"]),
        ]:
            doc = _make_synthetic_doc(did, f"量子纠缠实验 {did} 物理相干",
                                       metadata={"domain": "SCIENCE", "tags": tags})
            mi.upsert_document(doc, domain="SCIENCE")
            ki.index_document(doc)
            gi.add_document(doc)
            # 入向量库（触发 API 惰性 vi 加载并索引）
            vi = self.api_app._ensure_vector_index()
            vi.index_document(doc, "SCIENCE")
        gi.derive_relations()

    def test_search_returns_note_slug(self):
        r = self.client.get("/search", params={"q": "量子纠缠", "top": 5})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        for item in body["results"]:
            self.assertIn("note_slug", item)
            self.assertTrue(item["note_slug"], "note_slug 不应为空")

    def test_query_note(self):
        r = self.client.post("/query-note",
                             json={"q": "量子纠缠", "top": 3})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertIn("path", body)
        self.assertTrue(body["path"].replace("\\", "/").endswith(".md"))
        self.assertIn("40_Queries", body["path"].replace("\\", "/"))
        self.assertGreaterEqual(body["result_count"], 1)
        # 文件真实生成
        import os as _os
        self.assertTrue(_os.path.exists(body["path"]),
                        "查询笔记文件应真实生成")

    @classmethod
    def tearDownClass(cls):
        # 清临时 vault/40_Queries（write_query_note 会建）
        try:
            import shutil as _sh
            qdir = _os.path.join(cls.tmpdir, "vault", "40_Queries")
            if _os.path.isdir(qdir):
                _sh.rmtree(qdir, ignore_errors=True)
        except Exception:
            pass
        super().tearDownClass()


if __name__ == "__main__":
    unittest.main(verbosity=2)
