# P25 - 回填执行与 doc_id 碰撞坑

> 创建时间：2026-07-15
> 状态：✅ 完成
> 用途：记录新管线三路索引回填的实际执行结果，以及回填脚本踩到的 doc_id 跨域碰撞 bug（463≠633 根因）
> 上一篇：[P24-经验沉淀与工程交接手册.md]

---

## 一、背景

P24 把回填脚本 `tools/backfill_indexes.py` 列为下次接手第一件事：旧 Qdrant 有 633 文档/59628 点，但新管线 SQLite/BM25/关系图全空。本次跑 `python tools/backfill_indexes.py` 全量回填，并验证 HybridSearch 能用到全库。

---

## 二、执行结果

### 2.1 回填命令

```bash
# 先清 qdrant_storage/.lock（daemon 未正常关闭残留，P09）
rm -f qdrant_storage/.lock
# dry-run 看规模
python tools/backfill_indexes.py --dry-run --no-graph   # 633 文档 / 59628 chunks / 5.5s
# 全量回填（含关系图）
python tools/backfill_indexes.py                          # 633 文档 / 59628 chunks / 120.7s
```

### 2.2 三路索引落盘

| 索引 | 文件 | 大小 | 内容 |
|------|------|------|------|
| SQLite | `data/memex.db` | 87 MB | documents 463 行 / chunks 59628 行 |
| BM25 | `data/keyword_index.json` | 113 MB | 42406 chunk 已分词索引 / 463 文档 |
| 关系图 | `data/relations.jsonl` | 21 MB | 463 节点 / 106953 边（全 same_time） |

### 2.3 端到端验证（HybridSearch 用到全库）

```bash
python -m memex.cli "胰岛素 GLP-1 受体激动剂" --top 8 --no-note
# 意图: HYBRID | 语义 44 · BM25 30 · 关联 0
# 结果 8 条，命中文档：Efficacy and safety of GLP-1 agonists / 2型糖尿病小鼠模型多器官研究综述 / 原始数据库 csv
```

向量检索（SCIENCE 单域 top5）0.6s 返回 GLP-1 相关论文；BM25 检索「胰岛素 GLP-1」「尼采」均命中全库。三路索引可用。

### 2.4 开机自启已装

`memex_daemon.vbs` 复制到 `shell:startup`（`C:\Users\<YOUR_USER>\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup\`）。`python -m memex.daemon --once` 验证 backfill 正常（0 待处理文件）。

### 2.5 cli.py 两处 bug 修复

1. **PROJECT_ROOT 解析错**：`python -m memex.cli` 时 `__file__` 在 `memex/` 下，原 `PROJECT_ROOT = Path(__file__).resolve().parent` 指向 `memex/`，找不到 `config.json`。改为 `_MODULE_DIR.name == "memex"` 时取 `parent`。
2. **Windows GBK 崩**：检索结果含 ✔ 等 unicode 字符，stdout 默认 GBK 报 `UnicodeEncodeError`。加 `io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")`（P08 已记录此坑，但 cli 入口漏了）。

---

## 三、核心坑：doc_id 跨域碰撞（463 ≠ 633 根因）

### 3.1 现象

- dry-run 报 633 文档，但回填后 SQLite documents 只有 **463** 行。
- chunks 59628 行**完整无丢失**（chunk_id 来自 Qdrant 点 id，全局唯一）。
- BM25 42406 chunks（< 59628，因 170 个跨域文档被去重合并，后者覆盖前者 chunks）。

### 3.2 根因

`backfill_indexes.py:points_to_doc` 用 **source_path** 派生 doc_id：

```python
doc_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"memex:{source_path}"))
```

而旧 Qdrant 的点里，**同一文档被同时索引进多个 collection**（旧引擎的域路由 bug 或重复入库）：

- 170 个 source_path 跨 collection 出现（如 Nietzsche epub 同时在 MEMEX_SCIENCE 16672 点 + MEMEX_NOTEBOOK 11674 点 = 28346 点）。
- 跨域同 source_path → 同 doc_id → 回填脚本遍历 SCIENCE→HUMANITIES→NOTEBOOK 时，后写的 `INSERT OR REPLACE` 覆盖先写的。
- 633 - 170 = 463，与 SQLite documents 行数完全吻合。

### 3.3 另一类：同 basename 不同目录

非碰撞，是 Qdrant scroll 按 source_path 聚合正确区分的：
- 11 组同名不同目录（如 `各所历年预算/2021.pdf` vs `本科室/2021.pdf`，11 组共丢 44 个）——**这是 scroll_all_sources 按 source_path 聚合本就保留的**，不是回填 bug。
- Qdrant 里这 11 组是各自独立的 source_path，dry-run 报 633 已含全部。

> 注：dry-run 的 633 = 三 collection 各自 scroll 的 source_path 数之和（303+126+204），**没去跨域重**。实际 distinct source_path 是 463。回填写入 SQLite 时才因 doc_id 碰撞去重到 463。

### 3.4 影响

- **chunks 不丢**：59628 全部进 SQLite，向量检索（走 Qdrant，不经 SQLite）完全正常。
- **BM25 部分丢**：跨域文档的 chunks 只留最后写入那个 collection 的（Nietzsche 28346 点只留 NOTEBOOK 的 11674）。BM25 检索「尼采」仍命中（NOTEBOOK 那份够用），但 SCIENCE 域单独搜可能召回少。
- **关系图全是 same_time**：旧点 metadata 无 tags/authors/wikilinks，`derive_relations` 只能派生 same_time（创建月都是 2026-07，全连接 → 106953 边 = C(463,2)≈106953）。same_topic/same_author 为 0。

### 3.5 是否要修

**暂不修**。理由：
1. 向量检索是主路径，不受影响，HybridSearch 已验证可用。
2. 跨域重复是旧引擎历史数据问题，正确做法是清理 Qdrant 重复点（另起任务），而非改回填脚本。
3. same_time 全连接图虽占 21MB，但 `get_neighbors` 按 relation_types 过滤即可，relation_boost 默认只看 same_topic（=0），不影响检索。

**若要修**（下次可选）：
- 回填脚本 `points_to_doc` 改用 `(collection, source_path)` 联合派生 doc_id，让跨域文档各自独立（463→633）。但这会让「同一文档跨域」变成两个 doc 节点，关系图/双链语义可能更乱。
- 或先清理 Qdrant：对每个跨域 source_path，只保留主域那份，删其他 collection 的重复点。这是更彻底的修法，但需谨慎（Nietzsche 28346 点是真重复还是两份不同切分？要先核对）。

---

## 四、待办更新（相对 P24 §八）

### 4.1 已完成（本次）

- ~~回填新管线三路索引~~ ✅（463 文档/59628 chunks，三路落盘，HybridSearch 验证通过）
- ~~装开机自启~~ ✅（`memex_daemon.vbs` 已在 `shell:startup`，`--once` 验证过）
- cli.py 两处 bug 修复 ✅（PROJECT_ROOT 解析 + GBK 编码）

### 4.2 下次接手

1. **清理 Qdrant 跨域重复点**（可选）：170 个 source_path 跨多 collection，Nietzsche 一文档占 28346 点。核对是否真重复后删冗余，让 BM25 召回更准。低优先级，向量检索不受影响。
2. **手工验证全链路**：拖 pdf 进 `vault/00_Inbox/`，看 `20_Sources/` 自动出笔记 + 图谱连线（daemon 已可自启，重启或手动 `python -m memex.daemon` 触发）。
3. **接 LLM 回答**（移植 `retrieve_and_chat`）—— 用户暂选纯规则。
4. PDF 表格 / OCR / ASR / FastAPI（Phase 5）。

---

## 五、关键数字速查

| 项 | 值 |
|----|-----|
| Qdrant 三 collection 总点 | 59628（SCIENCE 25462 + HUMANITIES 15187 + NOTEBOOK 18979）|
| dry-run 报源文档数 | 633（未去跨域重）|
| distinct source_path（跨域去重后） | 463 |
| SQLite documents 行 | 463 |
| SQLite chunks 行 | 59628（无丢失）|
| BM25 已索引 chunks | 42406 |
| 关系图节点 | 463 |
| 关系图边 | 106953（全 same_time）|
| 跨域碰撞 source_path | 170（含 Nietzsche 28346 点）|
| 回填耗时 | 120.7s |

---

## 六、相关 Protocol

- [P24-经验沉淀与工程交接手册.md]：回填脚本的原始设计与待办
- [P20-索引层实现.md]：MetadataIndex/KeywordIndex/GraphIndex 设计
- [P21-检索层实现.md]：HybridSearch 融合公式
- [P09-进程残留.md]：qdrant `.lock` 清理
- [P08-harness-bash.md]：Windows GBK 编码坑（cli.py 漏修本次补上）

---

*本 Protocol 记录回填实际执行结果与 doc_id 跨域碰撞根因，供下次回填或清理 Qdrant 时复用。*
