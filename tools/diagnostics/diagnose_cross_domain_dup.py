"""
MEMEX2.0 Qdrant 跨域重复点诊断（只读）

P25 §3 发现：旧 Qdrant 有 170 个 source_path 同时出现在多个 collection
（如 Nietzsche epub 同时在 SCIENCE 16672 点 + NOTEBOOK 11674 点 = 28346 点）。
P26 §7.2 / P27 §5.2 把「清 Qdrant 跨域重复点」列为可选待办。

本脚本只做诊断，不删任何点：
1. scroll 三个 collection 全部点，按 source_path 聚合
2. 找出跨域 source_path（出现在 ≥2 个 collection）
3. 对每个跨域 source_path：对比各 collection 的点数、chunk 内容、position 分布
4. 重点抽样：Nietzsche 等「点数异常多」的文档，判断是真重复还是两份不同切分
5. 产出报告 JSON + 控制台摘要，供决策是否清理

用法：
    python tools/diagnostics/diagnose_cross_domain_dup.py
    python tools/diagnostics/diagnose_cross_domain_dup.py --top 20      # 只详查点数 top20
    python tools/diagnostics/diagnose_cross_domain_dup.py --sample 3      # 每个 top 抽样 3 条对比
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

# Windows 默认 GBK 输出含中文会崩，统一 utf-8（P08-harness-bash 坑）
if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from qdrant_client import QdrantClient

COLLECTIONS = ["MEMEX_SCIENCE", "MEMEX_HUMANITIES", "MEMEX_NOTEBOOK"]


def scroll_all(client, collection):
    """scroll 某 collection 全部点，返回 [(id, payload)] 列表。"""
    pts = []
    batch, offset = client.scroll(collection_name=collection, limit=512, with_payload=True)
    while batch:
        pts.extend(batch)
        if not offset:
            break
        batch, offset = client.scroll(
            collection_name=collection, limit=512, offset=offset, with_payload=True
        )
    return pts


def source_path_of(point):
    md = point.payload.get("metadata", {}) or {}
    return md.get("source_path") or md.get("source_file") or "unknown"


def content_of(point):
    return (point.payload.get("page_content") or "").strip()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Qdrant 跨域重复点诊断（只读）")
    parser.add_argument("--top", type=int, default=20, help="详查点数 top N 跨域 source_path")
    parser.add_argument("--sample", type=int, default=3, help="每个 top 抽样对比条数")
    parser.add_argument("--db", default=str(PROJECT_ROOT / "qdrant_storage"))
    parser.add_argument("--out", default=str(PROJECT_ROOT / "data" / "cross_domain_diag.json"))
    args = parser.parse_args(argv)

    # 清残留锁（P09）
    lock = os.path.join(args.db, ".lock")
    if os.path.exists(lock):
        try:
            os.remove(lock)
        except OSError:
            pass

    client = QdrantClient(path=args.db)

    # 1. scroll 三 collection，按 source_path 聚合
    # source_path -> {collection: [(id, payload)]}
    by_source_coll = defaultdict(dict)
    coll_totals = {}
    for coll in COLLECTIONS:
        pts = scroll_all(client, coll)
        coll_totals[coll] = len(pts)
        by_sp = defaultdict(list)
        for p in pts:
            by_sp[source_path_of(p)].append(p)
        for sp, lst in by_sp.items():
            by_source_coll[sp][coll] = lst
        print(f"{coll}: {len(pts)} 点 / {len(by_sp)} source_path")

    total_pts = sum(coll_totals.values())
    total_sources = len(by_source_coll)
    print(f"\n总点 {total_pts} / 总 source_path（跨域去重前） {total_sources}")

    # 2. 找跨域 source_path（出现在 ≥2 collection）
    cross = {}
    for sp, colls in by_source_coll.items():
        if len(colls) >= 2:
            cross[sp] = colls
    print(f"跨域 source_path: {len(cross)} 个")

    # 3. 按总点数排序，详查 top N
    cross_ranked = sorted(
        cross.items(),
        key=lambda kv: sum(len(v) for v in kv[1].values()),
        reverse=True,
    )

    details = []
    for sp, colls in cross_ranked[:args.top]:
        per_coll = {c: len(lst) for c, lst in colls.items()}
        total = sum(per_coll.values())
        # 内容指纹：各 collection 各取前 sample 条 content 的 hash 集合，看重叠度
        coll_contents = {}
        for c, lst in colls.items():
            contents = [content_of(p) for p in lst if content_of(p)]
            coll_contents[c] = contents
        # 跨 collection content 重叠：取两 collection 的 content 集合交集
        coll_names = list(coll_contents.keys())
        overlap_info = {}
        if len(coll_names) >= 2:
            base = set(coll_contents[coll_names[0]])
            for c in coll_names[1:]:
                other = set(coll_contents[c])
                inter = base & other
                overlap_info[f"{coll_names[0]}∩{c}"] = {
                    "intersect": len(inter),
                    "base_total_unique": len(base),
                    "other_total_unique": len(other),
                    "overlap_ratio": round(len(inter) / max(1, min(len(base), len(other))), 3),
                }
        # position 分布：看两 collection 的 position 是否互补（不同切分）还是重叠
        pos_info = {}
        for c, lst in colls.items():
            positions = sorted({(p.payload.get("metadata", {}) or {}).get("position") for p in lst})
            pos_info[c] = {
                "n": len(positions),
                "min": positions[0] if positions else None,
                "max": positions[-1] if positions else None,
            }
        # 文件名 & 是否在 Archive 下存在
        filename = os.path.basename(sp)
        archive_path = PROJECT_ROOT / "Archive" / filename
        details.append({
            "source_path": sp,
            "filename": filename,
            "total_points": total,
            "per_collection": per_coll,
            "content_overlap": overlap_info,
            "position_dist": pos_info,
            "archive_exists": archive_path.exists(),
            "sample_first_content": {
                c: coll_contents[c][:args.sample] for c in coll_names
            },
        })

    report = {
        "generated_at": "2026-07-19",
        "collections_total_points": coll_totals,
        "total_points": total_pts,
        "total_source_paths": total_sources,
        "cross_domain_count": len(cross),
        "top_n_details": details,
    }

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"\n报告已写：{args.out}")

    # 控制台摘要：top 10 速览
    print(f"\n=== 跨域重复 top {min(10, args.top)} 速览 ===")
    for d in details[:10]:
        per = " + ".join(f"{c}:{n}" for c, n in d["per_collection"].items())
        ov = d["content_overlap"]
        ov_str = ""
        if ov:
            k = next(iter(ov))
            ov_str = f" | 内容重叠率 {ov[k]['overlap_ratio']} ({ov[k]['intersect']}/{min(ov[k]['base_total_unique'], ov[k]['other_total_unique'])})"
        print(f"  {d['filename'][:50]:50} {d['total_points']:>6}点 [{per}]{ov_str}")

    # 判定建议：对每个 detail 给「真重复/两份切分/需人工」标签
    print(f"\n=== 自动判定建议 ===")
    for d in details[:10]:
        ov = d["content_overlap"]
        if not ov:
            continue
        k = next(iter(ov))
        ratio = ov[k]["overlap_ratio"]
        per = d["per_collection"]
        # 若两 collection 的 unique content 重叠率高 → 大概率真重复（同内容入了两域）
        # 若重叠率低但 position 互补 → 可能是两份不同切分（少见，旧引擎一般同切分）
        if ratio >= 0.8:
            verdict = "疑似真重复（content 高重叠）"
        elif ratio <= 0.1:
            verdict = "疑似两份不同内容（低重叠，慎删）"
        else:
            verdict = "部分重叠，需人工核对"
        print(f"  {d['filename'][:40]:40} 重叠率 {ratio:.2f} → {verdict}")

    client.close()


if __name__ == "__main__":
    main()
