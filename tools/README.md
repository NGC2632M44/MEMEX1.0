# tools/ — 活跃工具脚本

仅保留当前主流程仍依赖或仍有诊断价值的脚本。历史采集/诊断脚本已归档到 `Archive/legacy_scripts/`。

## 结构

```
tools/
├── backfill_indexes.py                  # P28 联合 doc_id 回填载体（--reset 清三路索引重填）
├── diagnostics/
│   └── diagnose_cross_domain_dup.py    # P28 跨域重复点只读诊断（产出 data/cross_domain_diag.json）
├── rebuild_topic_edges.py              # P31 jieba 抽词建 same_topic 关系边（dry-run 优先）
├── dedupe_archive.py                   # P31 Archive 重复副本去重（dry-run 优先）
└── README.md                           # 本说明
```

## 活跃脚本

### backfill_indexes.py
联合 doc_id 回填修法载体（P28）。从 Qdrant scroll 回填 SQLite/BM25/Graph 三路索引，
保证 doc_id 一致。`--reset` 清三路索引重填。**主流程依赖，勿删。**

### diagnostics/diagnose_cross_domain_dup.py
Qdrant 跨域重复点只读诊断（P28）。scroll 三 collection 按 source_path 聚合，对比跨域
content 重叠率，判定真重复 vs 不同切分。产出 `data/cross_domain_diag.json`。**有诊断价值。**

### rebuild_topic_edges.py（P31 新增）
遍历 636 文档，用 `memex/export/obsidian.py:extract_keywords`（jieba TF-IDF）抽每文档
top-8 关键词，两两共享≥2 关键词 → 建 `REL_SAME_TOPIC` 关系边，补全文档库知识图谱的
语义关联（当前 `data/relations.jsonl` 只有 same_time 弱关系）。`--dry-run` 先报告将建
边数。

### dedupe_archive.py（P31 新增）
Archive 重复副本去重。按"去掉 `_N` 后缀的基础名同组 + 文件大小相同"判重复，查 SQLite
`documents.raw_store_path` 确认副本未注册后删除。`--dry-run` 先报告待删列表。

## 归档目录

历史脚本已移至 `Archive/legacy_scripts/`：
- `downloaders/`（18 个高校预决算采集脚本，P22 任务已完成）
- `diagnostics/`（10 个依赖旧 `memex_engine.py` 的检索诊断脚本，功能沉淀到 `memex/search/` + `tests/`）
- `batch_rebuild.py` / `subprocess_rebuild.py`（旧 force 全量重建；daemon `--once` 已是增量等价）
- `export_vault.py` / `export_vault.md`（功能已等价到 `memex/export/obsidian.py`）

## 相关 Protocol

- P22-文献采集（downloaders 的采集策略记录，已归档）
- P25/P28-回填与联合 doc_id（backfill_indexes.py + diagnose_cross_domain_dup.py）
- P31-清理与检索图谱增强（rebuild_topic_edges.py + dedupe_archive.py）
