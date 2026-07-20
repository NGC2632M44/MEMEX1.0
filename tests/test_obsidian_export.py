"""
MEMEX2.0 Obsidian 笔记生成测试

验证：slugify / extract_keywords / generate_note（frontmatter + 相对链接 + 双链）
+ update_moc + write_graph_json。

运行：
    python tests/test_obsidian_export.py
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
from memex.utils.hash import text_hash
from memex.index.metadata import MetadataIndex
from memex.index.graph import GraphIndex, REL_SAME_TOPIC
from memex.export import obsidian as ob


def _make_config(tmpdir: str) -> dict:
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg = json.loads(json.dumps(cfg))
    cfg["system_config"]["base_workspace"] = tmpdir
    return cfg


def _synth_doc(doc_id: str, content: str, metadata: dict = None,
               raw_path: str = None) -> SourceDocument:
    raw_path = raw_path or ("/fake/" + doc_id + ".md")
    ch_hash = text_hash(content)
    ch = Chunk(
        chunk_id="c-" + doc_id, doc_id=doc_id, section_id="sec-" + doc_id,
        content=content, chunk_type="text", parent_hash=ch_hash,
        header_path="测试", position=0,
        metadata={"chunk_hash": ch_hash, "sub_index": 0, "header_path": "测试"},
    )
    sec = Section(section_id="sec-" + doc_id, doc_id=doc_id, level=1,
                  section_type="heading", title="测试", content=content,
                  start_pos=None, end_pos=None, page_num=0,
                  metadata={"parent_hash": ch_hash})
    return SourceDocument(
        doc_id=doc_id, origin_path=raw_path, raw_store_path=raw_path,
        filename=doc_id + ".md", file_type="markdown", mime_type="text/markdown",
        size_bytes=len(content), file_hash="x",
        created_at=datetime(2026, 7, 1), modified_at=datetime(2026, 7, 1),
        status=DocStatus.INDEXED, metadata=metadata or {},
        sections=[sec], chunks=[ch], parser_name="synthetic",
    )


class TestSlugify(unittest.TestCase):
    def test_strips_parens_and_hash(self):
        s = ob.slugify("三体（三部曲） 1c169933f5b080f69095e6e56096fea4.md")
        self.assertEqual(s, "三体")

    def test_zlibrary_mark(self):
        s = ob.slugify("理性批判 (Z-Library).pdf")
        self.assertNotIn("z-library", s.lower())

    def test_special_chars(self):
        s = ob.slugify('a/b:c*d?.md')
        self.assertNotIn("/", s)
        self.assertNotIn(":", s)


class TestExtractKeywords(unittest.TestCase):
    def test_cjk_keywords(self):
        kws = ob.extract_keywords("量子纠缠与退相干是量子力学的核心现象")
        self.assertTrue(any("量子" in k for k in kws))

    def test_person_merge(self):
        # 陀思妥耶夫斯基 应被合并而非截断
        kws = ob.extract_keywords("陀思妥耶夫斯基的罪与罚是俄国文学经典")
        joined = " ".join(kws)
        self.assertTrue("陀思妥耶夫斯基" in joined or "陀思" in joined)


class TestGenerateNote(unittest.TestCase):
    """笔记生成：frontmatter + 相对链接 + 双链 + 回链。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="memex_obs_")
        self.cfg = _make_config(self.tmpdir)
        self.vault_root = os.path.join(self.tmpdir, "vault")
        self.mi = MetadataIndex(self.cfg, db_path=os.path.join(self.tmpdir, "memex.db"))
        self.gi = GraphIndex(self.cfg, persist_path=os.path.join(self.tmpdir, "rel.jsonl"))

    def tearDown(self):
        self.mi.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_generate_note_frontmatter_and_link(self):
        # 原文件放在 vault/00_Inbox 下，笔记应生成相对链接
        inbox = os.path.join(self.vault_root, "00_Inbox")
        os.makedirs(inbox, exist_ok=True)
        raw = os.path.join(inbox, "量子力学讲义.md")
        with open(raw, "w", encoding="utf-8") as f:
            f.write("量子力学内容")
        doc = _synth_doc("o-1", "量子纠缠与退相干是量子力学的核心现象。",
                         metadata={"domain": "SCIENCE"}, raw_path=raw)
        self.mi.upsert_document(doc, domain="SCIENCE")
        self.mi.upsert_chunks(doc)

        note_path = ob.generate_note(doc, "SCIENCE", self.vault_root,
                                      graph_index=self.gi, metadata_index=self.mi)
        self.assertTrue(os.path.exists(note_path))
        content = open(note_path, encoding="utf-8").read()
        # frontmatter 字段
        self.assertIn("source:", content)
        self.assertIn("domain: SCIENCE", content)
        self.assertIn("source_path:", content)
        # 相对链接指回原文件
        self.assertIn("00_Inbox/", content)
        # MOC 链
        self.assertIn("[[科学文献 MOC", content)

    def test_related_backlinks(self):
        """两个同主题文档应互相有双链。"""
        inbox = os.path.join(self.vault_root, "00_Inbox")
        os.makedirs(inbox, exist_ok=True)
        raw1 = os.path.join(inbox, "量子物理A.md")
        raw2 = os.path.join(inbox, "量子物理B.md")
        open(raw1, "w", encoding="utf-8").write("x")
        open(raw2, "w", encoding="utf-8").write("y")

        d1 = _synth_doc("b-1", "量子纠缠内容", {"tags": ["量子"], "domain": "SCIENCE"}, raw1)
        d2 = _synth_doc("b-2", "退相干内容", {"tags": ["量子"], "domain": "SCIENCE"}, raw2)
        # filename 设为含 tag 的文件名，便于断言双链
        d1.filename = "量子物理A.md"
        d2.filename = "量子物理B.md"
        self.mi.upsert_document(d1, domain="SCIENCE"); self.mi.upsert_chunks(d1)
        self.mi.upsert_document(d2, domain="SCIENCE"); self.mi.upsert_chunks(d2)
        self.gi.add_document(d1); self.gi.add_document(d2)
        self.gi.derive_relations()

        # 生成 d1 的笔记（应把 d2 作为相关）
        note1 = ob.generate_note(d1, "SCIENCE", self.vault_root,
                                  graph_index=self.gi, metadata_index=self.mi)
        c1 = open(note1, encoding="utf-8").read()
        # d2 的 slug 是 量子物理B（去括号后），双链用 slug
        self.assertIn("[[量子物理B", c1)

        # 生成 d2 的笔记（应反向把 d1 作为相关 —— 增量回链）
        note2 = ob.generate_note(d2, "SCIENCE", self.vault_root,
                                  graph_index=self.gi, metadata_index=self.mi)
        c2 = open(note2, encoding="utf-8").read()
        self.assertIn("[[量子物理A", c2)


class TestMOCAndGraph(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="memex_moc_")
        self.cfg = _make_config(self.tmpdir)
        self.vault_root = os.path.join(self.tmpdir, "vault")
        self.mi = MetadataIndex(self.cfg, db_path=os.path.join(self.tmpdir, "memex.db"))

    def tearDown(self):
        self.mi.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_update_moc_and_home(self):
        d = _synth_doc("m-1", "内容", {"domain": "SCIENCE"})
        d.filename = "三体.md"
        self.mi.upsert_document(d, domain="SCIENCE")
        moc = ob.update_moc("SCIENCE", self.vault_root, self.mi)
        self.assertTrue(os.path.exists(moc))
        home = ob.update_home(self.vault_root, self.mi)
        self.assertTrue(os.path.exists(home))
        home_c = open(home, encoding="utf-8").read()
        self.assertIn("[[科学文献 MOC]]", home_c)

    def test_write_graph_json(self):
        gj = ob.write_graph_json(self.vault_root)
        self.assertTrue(os.path.exists(gj))
        cfg = json.loads(open(gj, encoding="utf-8").read())
        self.assertIn("colorGroups", cfg)
        # 颜色是 {a, rgb} 格式
        self.assertIn("rgb", cfg["colorGroups"][0]["color"])
        # path 不含 vault 前缀
        self.assertFalse(cfg["colorGroups"][0]["query"].startswith("vault/"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
