"""
MEMEX2.0 LLM 模块测试（P31）

测试 LocalLLM + rag_answer。Ollama 不可用时 skip（本机环境依赖）。
不写 qdrant，rag_answer 用合成 SearchResult + mock LLM。
"""
from __future__ import annotations

import io
import json
import os
import sys
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import List, Dict, Any, Optional
from unittest.mock import MagicMock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

if sys.platform == "win32":
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
    except Exception:
        pass


# 用 memex.models.SearchResult 而非自造 dataclass，保证 doc_id/metadata 字段一致
from memex.models import SearchResult
from memex.llm import LocalLLM, rag_answer, rag_answer_stream, _extract_cited_doc_ids


def _make_results() -> List[SearchResult]:
    """合成 3 条检索结果（含 doc_id）。"""
    return [
        SearchResult(
            doc_id="doc-aaa", chunk_id="c1", content="GLP-1 由肠道 L 细胞分泌，激活 GLP1R 促进胰岛素分泌。",
            score=0.8, source_file="glp1_review.pdf",
            metadata={"page": 0, "parent_header": "GLP-1通路", "domain": "SCIENCE"},
        ),
        SearchResult(
            doc_id="doc-bbb", chunk_id="c2", content="GLP-1 受体激动剂如 semaglutide 用于 2 型糖尿病治疗。",
            score=0.7, source_file="semaglutide.pdf",
            metadata={"page": 2, "parent_header": "药物", "domain": "SCIENCE"},
        ),
        SearchResult(
            doc_id="doc-ccc", chunk_id="c3", content="胰岛素信号通路通过 Akt 激活促进 GLUT4 易位。",
            score=0.6, source_file="insulin_signaling.pdf",
            metadata={"page": 1, "parent_header": "通路", "domain": "SCIENCE"},
        ),
    ]


class TestLocalLLM(unittest.TestCase):
    def setUp(self):
        with open(PROJECT_ROOT / "config.json", encoding="utf-8") as f:
            self.config = json.load(f)

    def test_init_reads_config(self):
        llm = LocalLLM(self.config)
        self.assertEqual(llm.model_name, "qwen3:8b-q4_K_M")
        self.assertEqual(llm.host, "http://127.0.0.1:11434")

    def test_is_available_returns_bool(self):
        llm = LocalLLM(self.config)
        self.assertIsInstance(llm.is_available(), bool)


class TestExtractCitedDocIds(unittest.TestCase):
    def test_extracts_cited_ids(self):
        answer = "GLP-1 激活受体 [引用编号: 1]；semaglutide [引用编号: 2] 也是。"
        results = _make_results()
        source_trace_map = {"1": "[1] glp1_review.pdf", "2": "[2] semaglutide.pdf"}
        cited = _extract_cited_doc_ids(answer, source_trace_map, results)
        self.assertEqual(cited, ["doc-aaa", "doc-bbb"])

    def test_no_citation_returns_empty(self):
        answer = "无引用编号的回答"
        cited = _extract_cited_doc_ids(answer, {}, _make_results())
        self.assertEqual(cited, [])

    def test_out_of_range_ignored(self):
        answer = "[引用编号: 99]"
        cited = _extract_cited_doc_ids(answer, {"99": "[99] x"}, _make_results())
        self.assertEqual(cited, [])


class TestRagAnswer(unittest.TestCase):
    def setUp(self):
        with open(PROJECT_ROOT / "config.json", encoding="utf-8") as f:
            self.config = json.load(f)

    def test_llm_unavailable_returns_extractive(self):
        """LLM 不可用时 rag_answer 回 extractive 兜底。"""
        llm = MagicMock(spec=LocalLLM)
        llm.is_available.return_value = False
        answer, cited = rag_answer("GLP-1 通路", _make_results(), self.config, llm=llm)
        self.assertIn("GLP-1", answer)
        self.assertIn("glp1_review.pdf", answer)  # extractive 含来源片段
        self.assertEqual(cited, [])

    def test_llm_available_returns_answer_with_citations(self):
        """LLM 可用且答案含引用编号 → 返回 answer + cited_doc_ids。"""
        llm = MagicMock(spec=LocalLLM)
        llm.is_available.return_value = True
        llm.chat.return_value = "GLP-1 激活 GLP1R [引用编号: 1]；semaglutide [引用编号: 2]。"
        answer, cited = rag_answer("GLP-1 通路", _make_results(), self.config, llm=llm)
        self.assertIn("GLP-1", answer)
        self.assertEqual(cited, ["doc-aaa", "doc-bbb"])

    def test_llm_returns_empty_falls_back_extractive(self):
        llm = MagicMock(spec=LocalLLM)
        llm.is_available.return_value = True
        llm.chat.return_value = ""
        answer, cited = rag_answer("GLP-1", _make_results(), self.config, llm=llm)
        self.assertIn("暂不可用", answer)
        self.assertEqual(cited, [])


class TestRagAnswerStream(unittest.TestCase):
    def setUp(self):
        with open(PROJECT_ROOT / "config.json", encoding="utf-8") as f:
            self.config = json.load(f)

    def test_stream_yields_tokens_then_done(self):
        llm = MagicMock(spec=LocalLLM)
        llm.is_available.return_value = True

        def fake_stream(messages):
            yield "GLP-1"
            yield " 激活 [引用编号: 1]"
        llm.stream_chat = fake_stream

        tokens = list(rag_answer_stream("GLP-1", _make_results(), self.config, llm))
        self.assertTrue(any("GLP-1" in t for t in tokens))
        # 末尾应有 _done JSON
        last = tokens[-1]
        self.assertIn("_done", last)
        done_data = json.loads(last)
        self.assertTrue(done_data["_done"])
        self.assertEqual(done_data["cited_doc_ids"], ["doc-aaa"])

    def test_stream_llm_unavailable_extractive(self):
        llm = MagicMock(spec=LocalLLM)
        llm.is_available.return_value = False
        tokens = list(rag_answer_stream("GLP-1", _make_results(), self.config, llm))
        self.assertGreaterEqual(len(tokens), 2)
        done = json.loads(tokens[-1])
        self.assertTrue(done["_done"])
        self.assertEqual(done["cited_doc_ids"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
