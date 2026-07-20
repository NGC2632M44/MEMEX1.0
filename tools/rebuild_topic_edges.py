"""
MEMEX2.0 same_topic 关系边重建（P31）

现库 data/relations.jsonl 636 节点 + 201930 边，但**只有 same_time 一种关系**
（同月入库），无 same_topic/same_author/cites。原因是旧库 frontmatter 未抽
tags/authors/wikilinks，GraphIndex.derive_relations 派生不出主题关系。

本脚本用 jieba TF-IDF（复用 memex/export/obsidian.py:extract_keywords）给每文档
抽 top-8 关键词，两两文档共享≥2 关键词 → 建 REL_SAME_TOPIC 关系边。这让文档库
知识图谱有语义关联（GLP1 相关文档会因共享 GLP-1/胰岛素/糖尿病 等关键词连成簇），
检索插件「在图谱高亮逻辑链」才有内容。

幂等：derive_relations 已先清旧 same_topic(auto=True) 再重建，故可重跑。

用法：
    python tools/rebuild_topic_edges.py --dry-run     # 报告将建多少边
    python tools/rebuild_topic_edges.py --apply       # 实际建边 + save
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sqlite3
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

if sys.platform == "win32":
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8")
    except Exception:
        pass

from memex.index.graph import GraphIndex, REL_SAME_TOPIC
from memex.export.obsidian import extract_keywords


def _load_config() -> dict:
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


def _doc_keywords(mi_db_path: Path) -> dict:
    """doc_id → top-8 关键词列表（从 chunks content 抽）。"""
    conn = sqlite3.connect(str(mi_db_path))
    conn.row_factory = sqlite3.Row
    doc_text = {}
    for row in conn.execute(
        "SELECT doc_id, GROUP_CONCAT(content, '\n') AS text "
        "FROM chunks WHERE content IS NOT NULL GROUP BY doc_id"
    ):
        doc_text[row["doc_id"]] = row["text"] or ""
    conn.close()

    result = {}
    for doc_id, text in doc_text.items():
        if not text or len(text) < 20:
            continue
        try:
            kws = extract_keywords(text, topn=8, minlen=2)
        except Exception:
            kws = []
        if kws:
            result[doc_id] = set(kws)
    return result


def find_topic_edges(doc_kws: dict, min_shared: int = 2):
    """两两文档共享≥min_shared 关键词 → (doc_a, doc_b, shared_kws) 列表。"""
    docs = list(doc_kws.keys())
    edges = []
    for i in range(len(docs)):
        a = docs[i]
        ka = doc_kws[a]
        for j in range(i + 1, len(docs)):
            b = docs[j]
            shared = ka & doc_kws[b]
            if len(shared) >= min_shared:
                edges.append((a, b, sorted(shared)))
    return edges


def main(argv=None):
    parser = argparse.ArgumentParser(description="重建 same_topic 关系边")
    parser.add_argument("--dry-run", action="store_true", default=True,
                        help="只报告将建边数（默认）")
    parser.add_argument("--apply", action="store_true",
                        help="实际建边并 save")
    parser.add_argument("--min-shared", type=int, default=2,
                        help="共享关键词阈值（默认 2）")
    args = parser.parse_args(argv)

    cfg = _load_config()
    mi_db_path = PROJECT_ROOT / "data" / "memex.db"

    print("抽每文档关键词（jieba TF-IDF）...")
    doc_kws = _doc_keywords(mi_db_path)
    print(f"  有关键词的文档数：{len(doc_kws)} / 636")

    print(f"\n计算共享≥{args.min_shared} 关键词的文档对...")
    edges = find_topic_edges(doc_kws, min_shared=args.min_shared)
    print(f"  将建 same_topic 边数：{len(edges)}")

    # 样例：GLP1 相关
    glp_samples = [(a, b, s) for a, b, s in edges
                   if any("GLP" in k or "胰岛素" in k or "糖尿病" in k for k in s)]
    print(f"  含 GLP/胰岛素/糖尿病 的边样例（前 5）：")
    for a, b, s in glp_samples[:5]:
        print(f"    {a[:12]}.. ↔ {b[:12]}.. 共享={s}")

    if not args.apply:
        print("\n（dry-run 模式，未实际建边。加 --apply 执行）")
        return

    print("\n建边中（GraphIndex.derive_relations 会先清旧 same_topic 再加）...")
    gi = GraphIndex(cfg)
    # 先清旧 auto same_topic（derive_relations 的幂等逻辑）
    gi.derive_relations()
    added = 0
    for a, b, shared in edges:
        gi.add_relation(a, b, REL_SAME_TOPIC,
                        strength=0.4,
                        evidence=",".join(shared),
                        auto=True)
        added += 1
    gi.save()
    print(f"  已建 {added} 条 same_topic 边，已 save 到 data/relations.jsonl")
    print(f"  图谱当前：{gi.node_count()} 节点 / {gi.edge_count()} 边 / "
          f"{gi.relation_count()} 关系")


if __name__ == "__main__":
    main()
