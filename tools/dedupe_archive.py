"""
MEMEX2.0 Archive 重复副本去重（P31）

Archive/ 里有大量同一文件的 _1/_2/_5 副本（如 02632764221078258.pdf + _1~_5 共 10 份，
2022 有 32 份）。这些是历史采集脚本反复下载的产物。

策略：
1. 按去掉 _N 后缀的基础名分组（如 "2020决算_1_2" → "2020决算"）
2. 同组内文件大小相同判为重复
3. 查 SQLite documents.raw_store_path 确认副本未注册（被引用的不能删，避免断链）
4. 每组只留：优先无后缀原名，否则最小的 _N 后缀
5. dry-run 模式先报告待删列表给用户确认，确认后再 --apply 删除

用法：
    python tools/dedupe_archive.py --dry-run     # 报告待删（默认）
    python tools/dedupe_archive.py --apply       # 实际删除
"""
from __future__ import annotations

import argparse
import io
import os
import sqlite3
import sys
from collections import defaultdict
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

ARCHIVE_DIR = PROJECT_ROOT / "Archive"


def _base_name(filename: str) -> str:
    """去掉扩展名 + 尾部 _N 副本后缀，返回基础名。

    '2020决算_1_2.pdf' → '2020决算'
    '02632764221078258_5.pdf' → '02632764221078258'
    'Drucker - 2024.pdf' → 'Drucker - 2024'
    """
    stem = os.path.splitext(filename)[0]
    # 反复去掉尾部 _N（_1_2 → _1 → 空）
    import re
    prev = None
    while prev != stem:
        prev = stem
        stem = re.sub(r"[_\s]+\d+$", "", stem)
    return stem.strip()


def _load_referenced_archive_basenames() -> set:
    """SQLite documents.raw_store_path 指向的 Archive 文件名集合（注册过的，不能删）。"""
    db_path = PROJECT_ROOT / "data" / "memex.db"
    if not db_path.exists():
        return set()
    conn = sqlite3.connect(str(db_path))
    referenced = set()
    try:
        for row in conn.execute("SELECT raw_store_path FROM documents"):
            p = row[0] or ""
            if "Archive" in p.replace("\\", "/"):
                # 取 Archive/ 之后的文件名
                rel = p.replace("\\", "/").split("Archive/")[-1]
                referenced.add(os.path.basename(rel))
    finally:
        conn.close()
    return referenced


def find_duplicates(referenced: set) -> dict:
    """返回 {base_name: [保留的文件, 待删的文件列表]}。"""
    # base_name → [(filename, size)]
    groups = defaultdict(list)
    for name in os.listdir(str(ARCHIVE_DIR)):
        full = ARCHIVE_DIR / name
        if not full.is_file():
            continue
        if name.startswith("~$") or name.endswith(".tmp"):
            continue
        groups[_base_name(name)].append((name, full.stat().st_size))

    result = {}
    for base, files in groups.items():
        if len(files) < 2:
            continue  # 无副本
        # 按大小分组：同大小才算真重复
        by_size = defaultdict(list)
        for name, size in files:
            by_size[size].append(name)
        for size, same_size_files in by_size.items():
            if len(same_size_files) < 2:
                continue
            # 这组同大小文件互为副本
            # 保留：优先无 _N 后缀（即 filename 去后缀后==base 的原名+ext）
            import re
            def _has_suffix(n):
                stem = os.path.splitext(n)[0]
                return bool(re.search(r"[_\s]+\d+$", stem))

            no_suffix = [n for n in same_size_files if not _has_suffix(n)]
            if no_suffix:
                keep = no_suffix[0]
            else:
                # 都有后缀，留最小的 _N
                def _suffix_num(n):
                    m = re.search(r"(\d+)$", os.path.splitext(n)[0])
                    return int(m.group(1)) if m else 999
                keep = sorted(same_size_files, key=_suffix_num)[0]
            to_delete = [n for n in same_size_files if n != keep]
            # 过滤掉被 SQLite 引用的（不删引用文件，哪怕它是副本）
            safe_delete = [n for n in to_delete if n not in referenced]
            unsafe_delete = [n for n in to_delete if n in referenced]
            if safe_delete:
                result.setdefault(base, []).append({
                    "keep": keep, "size": size,
                    "delete": safe_delete,
                    "skipped_referenced": unsafe_delete,
                })
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Archive 重复副本去重")
    parser.add_argument("--dry-run", action="store_true", default=True,
                        help="只报告待删列表（默认）")
    parser.add_argument("--apply", action="store_true",
                        help="实际删除（默认 dry-run）")
    args = parser.parse_args(argv)

    if not ARCHIVE_DIR.is_dir():
        print(f"Archive 目录不存在：{ARCHIVE_DIR}")
        return

    referenced = _load_referenced_archive_basenames()
    print(f"SQLite 引用的 Archive 文件数：{len(referenced)}")

    duplicates = find_duplicates(referenced)

    total_delete = 0
    total_bytes = 0
    skipped_referenced_total = 0
    print(f"\n发现 {len(duplicates)} 组重复副本：\n")
    for base, groups in sorted(duplicates.items()):
        for g in groups:
            print(f"基础名：{base}")
            print(f"  保留：{g['keep']} ({g['size']:,} bytes)")
            for d in g["delete"]:
                print(f"  删除：{d}")
            if g["skipped_referenced"]:
                print(f"  跳过（被 SQLite 引用）：{g['skipped_referenced']}")
                skipped_referenced_total += len(g["skipped_referenced"])
            total_delete += len(g["delete"])
            total_bytes += g["size"] * len(g["delete"])
            print()

    print(f"=== 汇总 ===")
    print(f"待删文件数：{total_delete}")
    print(f"待省空间：{total_bytes / (1024*1024):.1f} MB")
    print(f"跳过（被引用）：{skipped_referenced_total}")

    if not args.apply:
        print("\n（dry-run 模式，未实际删除。加 --apply 执行删除）")
        return

    if total_delete == 0:
        print("无可删项。")
        return

    actually_deleted = 0
    for base, groups in duplicates.items():
        for g in groups:
            for d in g["delete"]:
                p = ARCHIVE_DIR / d
                try:
                    p.unlink()
                    actually_deleted += 1
                except Exception as e:
                    print(f"删除失败 {d}: {e}")
    print(f"\n已删除 {actually_deleted} 个副本文件")


if __name__ == "__main__":
    main()
