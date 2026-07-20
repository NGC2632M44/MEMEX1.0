"""
MEMEX2.0 Obsidian 笔记生成器（增量版）

从 export_vault.py 提炼为可复用函数，支持增量生成单个源笔记 + 双向双链：
- slugify(name)：稳定 slug（去括号/z-library/hash段/特殊字符/截断80）
- extract_keywords(text)：jieba TF-IDF + 人名合并 + 英文术语
- generate_note(doc, domain, vault_root, graph_index, metadata_index)：写单个源笔记
  - frontmatter：source/domain/domain_cn/color/chunk_count/content_hash/captured/type/tags/source_path
  - 出处 callout：相对 markdown 链接指回原文件
  - 相关双链：GraphIndex.same_topic(doc_id) → 各 doc_id → MetadataIndex 查 filename → slugify
  - 增量双向双链：给被它相关的旧笔记补一条回链（幂等去重）
- update_moc(domain, vault_root, metadata_index)：重生该域 MOC
- write_graph_json(vault_root)：graph view 颜色组配置
"""

from __future__ import annotations

import os
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Dict, Any

DOMAIN_CN = {
    "SCIENCE": "科学文献",
    "HUMANITIES": "文哲社科",
    "NOTEBOOK": "个人笔记",
}
# graph view 颜色（十六进制字符串，write_graph_json 转 {a,rgb})
DOMAIN_COLOR = {
    "SCIENCE": "#7cc7ff",
    "HUMANITIES": "#ffb86c",
    "NOTEBOOK": "#a8e6a3",
}
INDEX_COLOR = "#c8a8e9"


def slugify(name: str) -> str:
    """转成 Obsidian 友好的稳定 slug：ASCII 优先、中文保留、去括号空格。

    移植自 export_vault.py:38，算法一致，保证新旧笔记 slug 可解析互通。
    """
    stem = os.path.splitext(name)[0]
    # 去掉括号及其内容 (xxx)（xxx）[xxx]《》保留（书名号是文哲强信号，但 slug 里去掉）
    stem = re.sub(r"[\(（\[【].*?[\)）\]】]", "", stem)
    # 去下载站点标记
    stem = re.sub(r"z-library.*$", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"1lib.*$", "", stem, flags=re.IGNORECASE)
    # 去尾部 _N 副本后缀
    stem = re.sub(r"[_\s]+\d+$", "", stem)
    # 去文件名里的 hash 段（16+ 位十六进制）
    stem = re.sub(r"\s*[0-9a-f]{16,}\s*", " ", stem)
    # 特殊字符替换
    stem = re.sub(r'[\\/:*?"<>|]', "", stem)
    # 多空格合一
    stem = re.sub(r"\s+", " ", stem).strip()
    # 截断
    stem = stem[:80]
    return stem or "untitled"


def extract_keywords(text: str, topn: int = 8, minlen: int = 2) -> List[str]:
    """关键词抽取：jieba TF-IDF + 人名合并 + 英文术语。

    移植自 export_vault.py:59，含停用词表、纯数字过滤、CJK 短语合并、ASCII 术语补充。
    """
    stop = {
        "的", "了", "和", "是", "在", "为", "与", "这", "那", "一个", "可以",
        "我们", "我", "你", "他", "她", "它", "们", "着", "过", "被", "把", "将",
        "从", "到", "向", "对", "让", "给", "用", "以", "而", "但", "如果", "虽然",
        "因为", "所以", "但是", "而且", "或者", "不是", "没有", "什么", "怎么",
        "为什么", "Category", "Content", "Type", "Books", "完成度", "进度表征",
        "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
        "been", "be", "have", "has", "had", "do", "does", "did", "will", "would",
        "should", "could", "may", "might", "must", "can", "shall", "a", "an",
        "to", "of", "in", "on", "at", "by", "as", "is", "it", "its", "or",
    }

    keywords: List[str] = []
    try:
        import jieba.analyse
        jieba_kws = jieba.analyse.extract_tags(text, topK=topn * 5, withWeight=True)
        filtered = []
        for w, weight in jieba_kws:
            if w in stop or len(w) < minlen:
                continue
            if w.isdigit():
                continue
            if len(w) == 1 and w.isalpha():
                continue
            filtered.append((w, weight))

        # 短语合并：原文中连续出现的 CJK 高权重词对合并
        merged = []
        skip_next = False
        for i, (w, weight) in enumerate(filtered):
            if skip_next:
                skip_next = False
                continue
            if i + 1 < len(filtered):
                w_next = filtered[i + 1][0]
                combined = w + w_next
                if combined in text and all("一" <= c <= "鿿" for c in combined):
                    merged.append((combined, weight + filtered[i + 1][1]))
                    skip_next = True
                    continue
            merged.append((w, weight))

        merged.sort(key=lambda x: -x[1])
        keywords = [w for w, _ in merged[:topn]]

        # 补充 ASCII 术语（CamelCase、全大写缩写、带连字符）
        ascii_terms = re.findall(r"[A-Z][A-Za-z0-9]{1,}|[a-z][a-z0-9_\-]{3,}", text)
        ascii_freq = Counter(ascii_terms)
        for term, _ in ascii_freq.most_common(topn // 2):
            tl = term.lower()
            if tl not in stop and tl not in [k.lower() for k in keywords]:
                keywords.append(term)
                if len(keywords) >= topn:
                    break
    except ImportError:
        # jieba 不可用回退正则
        cjk = re.findall(r"[一-鿿]{2,4}", text)
        ascii_terms = re.findall(r"[a-z][a-z0-9_\-]{3,}", text.lower())
        freq = Counter(cjk + ascii_terms)
        keywords = [w for w, _ in freq.most_common(topn * 3)
                    if w not in stop and len(w) >= minlen and not w.isdigit()]
    return keywords[:topn]


def _rel_link(from_note_path: Path, to_file_abs: str) -> str:
    """生成从笔记到原文件的相对 markdown 链接路径。"""
    try:
        rel = os.path.relpath(to_file_abs, start=from_note_path.parent)
        # Obsidian 用正斜杠
        rel = rel.replace("\\", "/")
        return rel
    except ValueError:
        return to_file_abs.replace("\\", "/")


def _kw_tags(keywords: List[str], n: int = 5) -> str:
    """关键词转 #tag 行（去非法字符）。"""
    return " ".join(f"#{re.sub(r'[^一-鿿a-zA-Z0-9]', '', k)}" for k in keywords[:n])


def generate_note(doc, domain: str, vault_root: str,
                  graph_index=None, metadata_index=None,
                  all_slugs: Optional[Dict[str, str]] = None) -> str:
    """为单个已解析文档生成源笔记，返回笔记路径。

    Args:
        doc: SourceDocument（chunks 非空）
        domain: SCIENCE/HUMANITIES/NOTEBOOK
        vault_root: vault 根目录
        graph_index: 可选，用于查同主题相关文档
        metadata_index: 可选，用于查相关文档的 filename
        all_slugs: 可选，已存在的 {doc_id: slug} 映射（避免重复 slugify 查询）

    Returns:
        笔记绝对路径
    """
    vault_root = Path(vault_root)
    domain_cn = DOMAIN_CN.get(domain, domain)
    color = DOMAIN_COLOR.get(domain, "#cccccc")

    slug = slugify(doc.filename)
    # slug 碰撞：检查同域是否已有同名笔记（非本次），加 -2/-3
    sources_dir = vault_root / "20_Sources" / domain_cn
    sources_dir.mkdir(parents=True, exist_ok=True)
    note_path = sources_dir / f"{slug}.md"
    counter = 2
    while note_path.exists():
        note_path = sources_dir / f"{slug}-{counter}.md"
        counter += 1
    final_slug = note_path.stem

    # 关键词 + 预览
    full_text = "\n".join(ch.content for ch in doc.chunks if ch.content)
    keywords = extract_keywords(full_text)
    preview = re.sub(r"\s+", " ", doc.chunks[0].content).strip()[:400] if doc.chunks else ""

    # 相关双链：GraphIndex.get_neighbors(doc_id, {SAME_TOPIC}) → filename → slugify
    related_slugs: List[str] = []
    if graph_index is not None and metadata_index is not None:
        try:
            # 直接用 GraphIndex 的 get_neighbors 过滤同主题关系
            from ..index.graph import REL_SAME_TOPIC
            neighbors = graph_index.get_neighbors(doc.doc_id, relation_types={REL_SAME_TOPIC})
            for nb in neighbors:
                nb_doc_id = nb.get("doc_id")
                if not nb_doc_id or nb_doc_id == doc.doc_id:
                    continue
                nb_meta = metadata_index.get_document(nb_doc_id)
                if not nb_meta:
                    continue
                nb_slug = slugify(nb_meta.get("filename") or "untitled")
                if nb_slug and nb_slug != final_slug:
                    related_slugs.append(nb_slug)
        except Exception:
            pass
    # fallback：无相关时连同域 MOC 即可（不强制连最大篇，增量场景下避免噪声）

    rel_section = ""
    if related_slugs:
        rel_section = "\n## 相关\n\n" + "\n".join(f"- [[{r}]]" for r in related_slugs)

    kw_tags = _kw_tags(keywords)
    content_hash = doc.metadata.get("_content_hash", "")[:12]
    captured = datetime.now().strftime("%Y-%m-%d")
    rel_file_link = _rel_link(note_path, doc.raw_store_path)

    body = f"""---
source: "{doc.filename}"
domain: {domain}
domain_cn: {domain_cn}
color: {color}
chunk_count: {len(doc.chunks)}
content_hash: {content_hash}
captured: {captured}
type: source
source_path: "{doc.raw_store_path}"
tags:
  - {domain}
  - {domain_cn}
---

# {final_slug}

> [!info] 出处
> - 文件: `{doc.filename}`
> - 域: [[{domain_cn} MOC|{domain_cn}]] ({domain})
> - 切块数: {len(doc.chunks)}
> - 原文: [{doc.filename}]({rel_file_link})

## 关键词

{kw_tags}

## 内容预览

{preview}{rel_section}

## 索引

- [[{domain_cn} MOC]]
- [[Home]]
"""
    with open(note_path, "w", encoding="utf-8") as f:
        f.write(body)

    # 增量双向双链：给被它相关的旧笔记补回链（幂等去重）
    if related_slugs and graph_index is not None:
        _patch_backlinks(note_path, related_slugs, sources_dir, final_slug)

    return str(note_path)


def _patch_backlinks(new_note_path: Path, related_slugs: List[str],
                     sources_dir: Path, new_slug: str):
    """给被新笔记引用的旧笔记补一条反向 `[[new_slug]]` 回链（幂等）。

    只处理 sources_dir 下的笔记（同域），跨域回链暂不加（避免噪声）。
    """
    for rel_slug in related_slugs:
        # 同域可能有多个候选，扫 sources_dir 下所有 .md 找匹配 stem
        for cand in sources_dir.glob("*.md"):
            stem = cand.stem
            # 处理 slug 碰撞后的 -N 后缀
            base_stem = re.sub(r"-\d+$", "", stem)
            if base_stem == rel_slug or stem == rel_slug:
                _ensure_backlink(cand, new_slug)
                break


def _ensure_backlink(note_path: Path, target_slug: str):
    """在旧笔记的 `## 相关` 段追加 [[target_slug]]（已存在则跳过）。"""
    try:
        content = note_path.read_text(encoding="utf-8")
    except Exception:
        return
    link = f"[[{target_slug}]]"
    if link in content:
        return  # 已有回链，幂等

    # 找 ## 相关 段；没有则在末尾建
    rel_marker = "\n## 相关\n\n"
    if rel_marker in content:
        # 在相关段第一条前插入
        idx = content.index(rel_marker) + len(rel_marker)
        content = content[:idx] + f"- {link}\n" + content[idx:]
    else:
        # 在 ## 索引 段前插相关段
        idx_marker = "\n## 索引\n"
        if idx_marker in content:
            idx = content.index(idx_marker)
            content = content[:idx] + f"\n## 相关\n\n- {link}\n" + content[idx:]
        else:
            content = content.rstrip() + f"\n\n## 相关\n\n- {link}\n"
    try:
        note_path.write_text(content, encoding="utf-8")
    except Exception:
        pass


def update_moc(domain: str, vault_root: str, metadata_index) -> str:
    """重生某域 MOC，列出该域所有已索引文档。返回 MOC 路径。"""
    vault_root = Path(vault_root)
    domain_cn = DOMAIN_CN.get(domain, domain)
    index_dir = vault_root / "30_Index"
    index_dir.mkdir(parents=True, exist_ok=True)
    moc_path = index_dir / f"{domain_cn} MOC.md"

    # 从 SQLite 查同域所有文档
    docs = metadata_index.list_documents(domain=domain, limit=100000) if metadata_index else []
    # 按 filename slugify 排序
    items = []
    for d in docs:
        sl = slugify(d.get("filename") or "untitled")
        items.append((sl, d.get("chunk_count", 0) or 0, d.get("filename")))

    moc = f"""---
type: moc
domain: {domain}
color: {DOMAIN_COLOR.get(domain, '#ccc')}
tags:
  - {domain_cn}
  - moc
---

# {domain_cn} MOC

> [!summary] 共 {len(items)} 篇源文档

## 全部

"""
    for sl, cc, _fname in sorted(items, key=lambda x: -x[1]):
        moc += f"- [[{sl}]] ({cc} 块)\n"
    with open(moc_path, "w", encoding="utf-8") as f:
        f.write(moc)
    return str(moc_path)


def update_home(vault_root: str, metadata_index) -> str:
    """重生 Home 索引页（三域统计）。"""
    vault_root = Path(vault_root)
    index_dir = vault_root / "30_Index"
    index_dir.mkdir(parents=True, exist_ok=True)
    home_path = index_dir / "Home.md"

    counts = {}
    for domain in ["SCIENCE", "HUMANITIES", "NOTEBOOK"]:
        cn = DOMAIN_CN.get(domain, domain)
        if metadata_index:
            docs = metadata_index.list_documents(domain=domain, limit=100000)
            n = len(docs)
            chunks = sum((d.get("chunk_count") or 0) for d in docs)
        else:
            n, chunks = 0, 0
        counts[domain] = (cn, n, chunks)

    home = f"""---
type: home
tags:
  - home
---

# 🏠 MEMEX Home

> [!quote] 个人外脑
> 主存储: Qdrant + raw_store。本 vault 是可视化层，由 daemon 增量生成。

更新: {datetime.now().strftime('%Y-%m-%d %H:%M')}

## 域索引

"""
    for domain in ["SCIENCE", "HUMANITIES", "NOTEBOOK"]:
        cn, n, chunks = counts[domain]
        home += f"- [[{cn} MOC]] — {n} 篇 / {chunks} 块\n"
    home += "\n## 工作区\n\n- [[00_Inbox]] — 新捕获\n- [[10_Notes]] — 原子笔记\n- [[40_Queries]] — 查询记录\n"
    with open(home_path, "w", encoding="utf-8") as f:
        f.write(home)
    return str(home_path)


def _hex_to_argb_int(hex_color: str) -> int:
    """'#7cc7ff' → Obsidian 内部 ARGB 整数（a=1 → 0xFF 前缀）。"""
    h = hex_color.lstrip("#")
    if len(h) == 6:
        return int("FF" + h, 16)
    return int(h, 16)


def write_graph_json(vault_root: str):
    """写 vault/.obsidian/graph.json 颜色组（{a,rgb} 格式，path 无 vault 前缀）。"""
    obsidian_dir = Path(vault_root) / ".obsidian"
    obsidian_dir.mkdir(parents=True, exist_ok=True)
    graph_cfg = {
        "collapse-filter": False,
        "search": "",
        "showTags": True,
        "showAttachments": False,
        "hideUnresolved": True,
        "showOrphans": True,
        "collapse-color-groups": False,
        "colorGroups": [
            {"query": f"path:20_Sources/{DOMAIN_CN['SCIENCE']}/",
             "color": {"a": 1, "rgb": _hex_to_argb_int(DOMAIN_COLOR["SCIENCE"])}},
            {"query": f"path:20_Sources/{DOMAIN_CN['HUMANITIES']}/",
             "color": {"a": 1, "rgb": _hex_to_argb_int(DOMAIN_COLOR["HUMANITIES"])}},
            {"query": f"path:20_Sources/{DOMAIN_CN['NOTEBOOK']}/",
             "color": {"a": 1, "rgb": _hex_to_argb_int(DOMAIN_COLOR["NOTEBOOK"])}},
            {"query": "path:30_Index/",
             "color": {"a": 1, "rgb": _hex_to_argb_int(INDEX_COLOR)}},
        ],
        "collapse-display": False,
        "showArrow": False,
        "textFadeMultiplier": 0,
        "showSize": True,
        "repelStrength": 12,
        "linkDistance": 200,
        "scale": 1.0,
        "close": False,
    }
    import json
    with open(obsidian_dir / "graph.json", "w", encoding="utf-8") as f:
        json.dump(graph_cfg, f, indent=2, ensure_ascii=False)
    return str(obsidian_dir / "graph.json")


__all__ = [
    "DOMAIN_CN", "DOMAIN_COLOR", "slugify", "extract_keywords",
    "generate_note", "update_moc", "update_home", "write_graph_json",
]
