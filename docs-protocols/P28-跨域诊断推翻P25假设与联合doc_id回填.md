# P28 - 跨域重复点诊断推翻 P25 假设 + 联合 doc_id 回填修法

> 创建时间：2026-07-19
> 状态：✅ 完成
> 用途：记录跨域重复点只读诊断如何推翻 P25 §3.2 的「真重复」假设，及改用 (collection, source_path) 联合 doc_id 重填让 463→636、BM25 召回更全
> 上一篇：[P27-空损坏文件测试盲区补齐.md]

---

## 一、背景与动机

P25 §3 把回填后「dry-run 633 / SQLite 463」的差异归因为「同一文档被旧引擎重复索引进多 collection」，假设 170 个跨域 source_path 是**同内容入了两域**，建议删冗余点。P26 §7.2 / P27 §5.2 把「清 Qdrant 跨域重复点」列为可选待办。

本次先做**只读诊断**核对，再决定是否清理。诊断结果**推翻了 P25 假设**——跨域点不是真重复，而是同一文件的两份**不同切分**，删任一份都丢内容。修法因此从「删点」转向「改回填 doc_id 让跨域独立」。

---

## 二、诊断脚本与结论

### 2.1 脚本

`tools/diagnostics/diagnose_cross_domain_dup.py`（只读，不删任何点）：
1. scroll 三 collection 全量点，按 source_path 聚合
2. 找跨域 source_path（出现在 ≥2 collection）
3. 对 top N：对比各域点数、chunk content 重叠率、position 分布
4. 产出 `data/cross_domain_diag.json` + 控制台摘要 + 自动判定建议

### 2.2 诊断输出

```
MEMEX_SCIENCE: 25464 点 / 305 source_path
MEMEX_HUMANITIES: 15188 点 / 127 source_path
MEMEX_NOTEBOOK: 18979 点 / 204 source_path
总点 59631 / 总 source_path（跨域去重前）466
跨域 source_path: 170 个
```

top 20 跨域文档的 content 重叠率**全部在 0.00–0.12**，没有一个高重叠真重复。

### 2.3 重点核对：Nietzsche（28346 点，最大跨域）

| 项 | SCIENCE | NOTEBOOK |
|----|---------|----------|
| 点数 | 16672 | 11674 |
| 唯一 chunk | 16277 | 11674 |
| 字符数 | 932 万 | 816 万 |
| 两域 chunk 精确交集 | 583（重叠率 5%）| |
| 字符级交集 | 172 字符 | |
| **并集唯一 chunk** | **27368**（远大于任一单域）| |

→ Nietzsche 这本书在 SCIENCE 域和 NOTEBOOK 域是**两份不同的切分**（同一 epub 经两条不同解析/切分路径产生），内容大面积不重叠。删任一份丢约一半可检索内容。

### 2.4 结论

P25 §3.2 假设「跨域同 source_path = 同内容入两域」**错误**。实际是「同文件不同切分」。这解释了为何 633→463：回填脚本 `points_to_doc` 用 `uuid5(NAMESPACE_URL, f"memex:{source_path}")` 派生 doc_id，跨域不同切分共用同一 source_path → 同 doc_id → SQLite `INSERT OR REPLACE` 后写覆盖先写的 document 行；chunks 不丢（chunk_id 来自点 id 全局唯一），但 BM25 `index_document` 先 `_remove_doc_internal(doc_id)` 再重建，后写 collection 的 chunks 覆盖先写的（Nietzsche 28346 点只留 NOTEBOOK 的 11674）。

---

## 三、修法：联合 doc_id 回填

### 3.1 改动

`tools/backfill_indexes.py:points_to_doc` 签名加 `collection` 参数：

```python
def points_to_doc(source_path, points, domain, collection):
    # doc_id 用 (collection, source_path) 联合派生 —— 跨域不同切分各自独立
    doc_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"memex:{collection}:{source_path}"))
    ...
    file_hash=f"{collection}:{source_path}",   # 同样联合，防 idx_documents_hash 去重碰撞
    metadata={"domain": domain, "legacy": True, "collection": collection},
```

调用处 `points_to_doc(source_path, points, domain, collection)` 传入 collection 名。

新增 `--reset` flag：回填前清空 SQLite documents/chunks + BM25 内存 + graph 内存 + relations.jsonl，用于联合 doc_id 重填（否则旧 463 行会与新 636 行混杂）。

### 3.2 为何不改 Qdrant

向量检索始终按 collection 分库查（`_collection_for_domain` → `MEMEX_{domain}`），三 collection 各自独立，本来就不丢点。问题只在回填侧的 SQLite/BM25/graph 聚合。改回填 doc_id 即可，Qdrant 60k 点不动。

### 3.3 执行

```bash
# 1. 备份三路索引
TS=$(date +%Y%m%d_%H%M%S); mkdir -p data/backup_${TS}
cp data/{memex.db,keyword_index.json,relations.jsonl} data/backup_${TS}/
# 2. 清 qdrant 残留锁（P09）
rm -f qdrant_storage/.lock
# 3. 联合 doc_id 全量重填（--reset 先清空三路）
python tools/backfill_indexes.py --reset   # 636 文档 / 59631 chunks / 92.7s
```

备份在 `data/backup_20260719_112544/`（112MB keyword + 87MB memex.db + 20MB relations）。

---

## 四、验证

### 4.1 数据对比

| 项 | 修前（P26）| 修后（本次）|
|----|------------|------------|
| SQLite documents | 466（463 旧 + 3 测试）| 636（633 旧 + 3 测试）|
| SQLite chunks | 59631 | 59631（不变，本就不丢）|
| BM25 chunks | 42409 | **59631**（多召回 17222）|
| BM25 docs | 463 | **636** |
| Graph nodes | 467 | **636**（旧 633 + 3 测试）|
| Graph edges | 108345（same_time 全连接）| 201930（C(636,2) 量级）|
| Nietzsche BM25 chunks | 11674（仅 NOTEBOOK）| **28346**（SCIENCE 16672 + NOTEBOOK 11674）|
| Nietzsche graph 节点 | 1 | **2** |

### 4.2 检索验证

```bash
python -m memex.cli "Nietzsche Zarathustra Wahn" --top 8 --no-note
# 意图: HYBRID | 语义 44 · BM25 30 · 关联 0
# 结果 8 条，Nietzsche 两域内容都被召回
```

BM25 单测：`ki.search("Zarathustra Wahn")` 命中 SCIENCE 6 + NOTEBOOK 4（修前 SCIENCE 命中 0，因 NOTEBOOK 覆盖了 SCIENCE 的 chunks）。

科学域查询 `GLP-1 胰岛素信号通路` 仍正常（SCIENCE 域，daemon_test_note 排第一，旧库 GLP-1 文献正常召回），无回归。

### 4.3 测试

全量 63 测试全绿（test_parsers 10 / test_index 26 / test_search 16 / test_obsidian_export 9 / test_daemon 2）。回填只动 `tools/` 与 `data/`，未碰 `memex/` 代码，算法等价铁律不变。

---

## 五、经验教训

### 5.1 「假设」要先用只读诊断验证再动手

P25 §3.5「若要修」列了两条修法，但都基于「跨域=真重复」的**假设**。本次先写只读诊断脚本核对，发现假设错误，避免了**删点丢一半内容**的灾难性操作。

教训：清理类操作前，先用只读脚本核对假设，尤其是「重复」「冗余」这类判断——内容级重叠率才是铁证，点数多≠重复。

### 5.2 source_path 不等于文档身份

用 `source_path` 派生 doc_id 隐含假设「同 source_path = 同内容」。但旧引擎对同一文件在不同域做了不同切分，source_path 相同而内容不同。文档身份应由 **(域, source_path)** 或 **(解析路径, source_path)** 联合决定。

任何「按文件路径去重」的逻辑都要警惕：同路径可能是不同解析产物。

### 5.3 覆盖式写入的隐患

`INSERT OR REPLACE`（SQLite）+ `_remove_doc_internal` 再重建（BM25）都是「同 key 覆盖」。当 key 碰撞（doc_id 重复）时，后写静默覆盖先写，**不报错、不告警**，数据悄无声息丢失。P25 正是因此 633→463 还以为是「去重」。

对策：关键写入应先查 key 是否已存在且内容不同，存在差异时告警而非静默覆盖；或用不会碰撞的 key（本次联合 doc_id）。

### 5.4 向量库与关系型索引的粒度差

Qdrant 按 collection 分库，天然不丢点；SQLite/BM25/graph 按 doc_id 聚合，doc_id 碰撞就丢。**「向量检索正常」不能证明「全链路数据完整」**——P25/P26 一直说「向量检索不受影响」，掩盖了 BM25 静默丢 17222 chunk 的事实。多路索引的健康度要分别验证。

---

## 六、待办更新（相对 P27 §5.2）

### 6.1 已完成（本次）

- ~~清 Qdrant 跨域重复点~~ ✅ → **诊断推翻假设，改为联合 doc_id 回填**，463→636，BM25 召回 +17222 chunk

### 6.2 下次接手（可选）

1. **接 LLM 回答**（移植 `retrieve_and_chat`）—— 用户暂选纯规则。config 已有 Qwen/Gemini/DeepSeek 节点。
2. PDF 表格 / OCR / ASR / FastAPI（Phase 5）。
3. （可选）跨域不同切分是否应合并检索结果去重：Nietzsche 现在有 2 个 doc 节点，检索时同文件两域都召回是预期行为，但结果列表可能同文件占多条——若体验不佳可加 doc 级去重。

---

## 七、相关 Protocol

- [P25-回填执行与doc_id碰撞坑.md]：463≠633 原始发现（本次推翻其「真重复」假设并落地修法）
- [P26-daemon全链路验证与持久化bug修复.md]：daemon 链路（本次回填后 daemon 增量仍可用）
- [P20-索引层实现.md]：MetadataIndex/KeywordIndex/GraphIndex 设计（本次验证其 doc_id 粒度敏感性）
- [P09-进程残留.md]：qdrant `.lock` 清理（回填前手动清）

---

## 八、改动文件清单

| 文件 | 改动 |
|------|------|
| `tools/diagnostics/diagnose_cross_domain_dup.py` | 新增：只读跨域重复诊断脚本 |
| `tools/backfill_indexes.py` | `points_to_doc` 加 collection 参数，doc_id/file_hash 用联合键；新增 `--reset` flag |
| `data/{memex.db,keyword_index.json,relations.jsonl}` | 联合 doc_id 重填（备份在 `data/backup_20260719_112544/`）|
| `data/cross_domain_diag.json` | 诊断报告产出 |
| `MEMEX2.0_Protocols/P28-*.md` | 本 Protocol |
| `MEMEX2.0/MEMEX2.0_会话交接文档_20260719_跨域修法篇.md` | 交接文档 |

---

*本 Protocol 记录只读诊断如何推翻 P25 的跨域真重复假设，及联合 doc_id 回填修法（463→636，BM25 +17222 chunk）。教训：清理前先验证假设、source_path≠文档身份、覆盖式写入静默丢数据、多路索引健康度要分别验证。*
