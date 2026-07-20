"""
MEMEX2.0 检索 CLI

用法：
    python -m memex.cli "量子纠缠"
    python memex_search.py "量子纠缠" --domain SCIENCE --top 10

把混合检索结果写成 Obsidian 查询笔记（vault/40_Queries/），
每条含 [[源笔记 slug]] + 域 + 分数 + 内容片段 + 原文相对链接，
同时在 stdout 打印摘要。
"""

from __future__ import annotations

import argparse
import io
import os
import re
import sys
from datetime import datetime
from pathlib import Path

# Windows 中文控制台默认 GBK，混合检索结果含 ✔ 等字符会 UnicodeEncodeError。
# 统一强制 stdout/stderr 用 utf-8（P08-harness-bash 已记录此坑）。
if sys.platform == "win32":
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8")
    except Exception:
        pass

# 允许 python memex_search.py / python -m memex.cli 两种调用
# python -m memex.cli 时 __file__ 在 memex/ 下，默认 base 应是项目根（上一级），
# 否则找不到 config.json（2026-07-15 回填后实测踩到）。
_MODULE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = _MODULE_DIR.parent if _MODULE_DIR.name == "memex" else _MODULE_DIR
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from memex.utils.text import load_text_with_fallback  # noqa
from memex.index.vector import VectorIndex
from memex.index.metadata import MetadataIndex
from memex.index.keyword import KeywordIndex
from memex.index.graph import GraphIndex
from memex.search import SemanticSearch, ExactSearch, RelationSearch, HybridSearch
from memex.export.obsidian import slugify


def _build_components(config: dict, vault_root: str):
    """构造四路索引 + 检索层。VectorIndex 加载 bge 较慢，按需。"""
    mi = MetadataIndex(config)
    ki = KeywordIndex(config)
    gi = GraphIndex(config)
    vi = VectorIndex(config)  # 加载 bge ~5s
    semantic = SemanticSearch(vi, config)
    exact = ExactSearch(mi, config)
    relation = RelationSearch(gi, mi, config)
    hybrid = HybridSearch(semantic, exact, relation, config=config)
    hybrid.attach_keyword_index(ki)
    return vi, mi, ki, gi, hybrid


def _query_slug(query: str) -> str:
    """查询文本 → slug（用于结果笔记文件名）。"""
    s = re.sub(r'[\\/:*?"<>|]', "", query).strip()
    s = re.sub(r"\s+", "_", s)
    return s[:40] or "query"


def write_query_note(query: str, results, stats: dict, vault_root: str,
                     metadata_index: MetadataIndex) -> str:
    """把检索结果写成 Obsidian 查询笔记，返回路径。"""
    vault_root = Path(vault_root)
    queries_dir = vault_root / "40_Queries"
    queries_dir.mkdir(parents=True, exist_ok=True)

    ts = datetime.now().strftime("%Y%m%d-%H%M")
    slug = _query_slug(query)
    note_path = queries_dir / f"{ts}-{slug}.md"

    intent = stats.get("intent", {})
    lines = [
        "---",
        f'query: "{query}"',
        f"timestamp: {ts}",
        f"intent_domain: {intent.get('target_domain', 'HYBRID')}",
        f"result_count: {len(results)}",
        "type: query",
        "tags:",
        "  - query",
        "---",
        "",
        f"# 🔍 {query}",
        "",
        f"> 意图: **{intent.get('target_domain', 'HYBRID')}** | "
        f"语义召回 {stats.get('semantic', 0)} · BM25 {stats.get('keyword', 0)} · "
        f"关联增强 {stats.get('relation_boost', 0)}",
        "",
    ]

    if not results:
        lines.append("> [!warning] 无检索结果")
        lines.append("> 本地资料库未检索到相关内容。可尝试换个关键词或用 Obsidian 原生搜索。")
    else:
        lines.append("## 结果")
        lines.append("")
        for i, r in enumerate(results, 1):
            # 查源笔记 slug（用 doc_id 反查 filename 再 slugify）
            slug_link = None
            rel_file_link = ""
            if metadata_index is not None and r.doc_id:
                meta = metadata_index.get_document(r.doc_id)
                if meta:
                    slug_link = slugify(meta.get("filename") or "")
                    # 原文件相对链接
                    raw_path = meta.get("raw_store_path") or ""
                    if raw_path:
                        try:
                            rel = os.path.relpath(raw_path, start=queries_dir).replace("\\", "/")
                            rel_file_link = rel
                        except ValueError:
                            rel_file_link = raw_path.replace("\\", "/")
            domain = r.metadata.get("domain", "")
            score = r.score
            content = (r.content or "").replace("\n", " ")[:300]

            lines.append(f"### {i}. {r.source_file or '未知'}")
            lines.append("")
            meta_bits = [f"分数 `{score:.3f}`"]
            if domain:
                meta_bits.append(f"域 `{domain}`")
            if slug_link:
                meta_bits.append(f"[[{slug_link}]]")
            lines.append("> " + " · ".join(meta_bits))
            lines.append("")
            if rel_file_link:
                lines.append(f"📄 [原文]({rel_file_link})")
                lines.append("")
            lines.append(f"> {content}")
            lines.append("")

    note_path.write_text("\n".join(lines), encoding="utf-8")
    return str(note_path)


def main(argv=None):
    parser = argparse.ArgumentParser(description="MEMEX2.0 混合检索 CLI")
    parser.add_argument("query", help="查询文本")
    parser.add_argument("--domain", default=None,
                        help="限定域 SCIENCE/HUMANITIES/NOTEBOOK/HYBRID（默认按意图分类路由）")
    parser.add_argument("--top", type=int, default=20, help="返回数量上限")
    parser.add_argument("--no-note", action="store_true", help="不写查询笔记，只 stdout")
    parser.add_argument("--base", default=str(PROJECT_ROOT),
                        help="项目根目录（默认脚本所在目录）")
    args = parser.parse_args(argv)

    import json
    config_path = Path(args.base) / "config.json"
    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)

    vault_root = config.get("vault", {}).get("path", str(Path(args.base) / "vault"))

    vi, mi, ki, gi, hybrid = _build_components(config, vault_root)

    try:
        results, stats = hybrid.search(args.query, target_domain=args.domain, top_k=args.top)
    finally:
        try:
            vi.close()
        except Exception:
            pass

    # stdout 摘要
    print(f"\n查询: {args.query}")
    print(f"意图: {stats.get('intent', {}).get('target_domain', 'HYBRID')} | "
          f"语义 {stats.get('semantic', 0)} · BM25 {stats.get('keyword', 0)} · "
          f"关联 {stats.get('relation_boost', 0)}")
    print(f"结果: {len(results)} 条")
    for i, r in enumerate(results, 1):
        print(f"  [{i}] {r.score:.3f} {r.source_file or ''} | {(r.content or '')[:60]}")

    # 写查询笔记
    if not args.no_note:
        note = write_query_note(args.query, results, stats, vault_root, mi)
        print(f"\n查询笔记: {note}")
        print("在 Obsidian 中打开 vault/40_Queries/ 查看")


if __name__ == "__main__":
    main()
