# P23 - Obsidian 驱动架构

> 创建时间：2026-07-14
> 状态：✅ 完成（核心）
> 阶段：MEMEX2.0 多模态改造 Phase 4（Obsidian 驱动）

---

## 一、目标

把 Obsidian 当作**唯一 UI 和交互方式**：拖文件进 vault → 自行分析归档入库 → 可视化（双链图谱 + MOC）→ 检索问题并跳回原文件。**暂不接 LLM，纯规则归档 + 检索**。

---

## 二、架构

```
拖入 foo.pdf → vault/00_Inbox/foo.pdf
        │
   watchdog 监听 00_Inbox/（daemon 常驻，轻量 ~50MB）
        │  debounce 2s
        ▼
   register_inplace()  ← 原文件不动，raw_store_path=原位置
        │
   AsyncProcessor.process_file
        ├─ parser.parse → doc.chunks
        ├─ classify_domain_fast → domain
        ├─ VectorIndex.index_document（bge 惰性加载，Qdrant 同库同 collection）
        ├─ MetadataIndex.upsert（SQLite）
        ├─ KeywordIndex.index_document（BM25）
        └─ GraphIndex.add_document + derive_relations
        │
   note_generator.generate_note(doc)  ← 从内存 doc 直接生成
        ├─ vault/20_Sources/{域中文}/{slug}.md
        │   frontmatter + 出处callout(相对链接指原文件) + 关键词tag + 相关双链 + 索引
        └─ 增量双向双链：给被引用的旧笔记补回链（幂等）
        │
   update_moc(domain)  ← 重生该域 MOC
        │
   Obsidian 图谱自动刷新

检索：
   python -m memex.cli "量子纠缠"
        ├─ HybridSearch.search → List[SearchResult]
        └─ 写 vault/40_Queries/{ts}-{slug}.md（[[源slug]] + 域 + 分数 + 片段 + 原文链接）
   → 用户点 [[slug]] 跳源笔记 → 点原文链接开原文件
```

**关键**：新文档入**同一个** qdrant_storage（与旧引擎同库同 collection MEMEX_SCIENCE/HUMANITIES/NOTEBOOK），新旧文档共存，HybridSearch 一次查全部。算法等价，不破坏现有 ~60k 点。

---

## 三、交付物

| 文件 | 作用 |
|------|------|
| `memex/export/obsidian.py` | 笔记生成器（slugify/extract_keywords/generate_note/update_moc/update_home/write_graph_json + 双向回链） |
| `memex/daemon.py` | watchdog 守护（轻量 + bge 惰性 + 串行队列 + 空闲卸载 + backfill） |
| `memex/cli.py` | 检索 CLI（HybridSearch → 写 40_Queries 笔记） |
| `memex/registry.py` | 加 `register_inplace`（不复制原文件） |
| `memex/worker.py` | AsyncProcessor 加 note_generator + vector_index_factory（惰性 bge） |
| `config.json` | 加 `vault` 配置块 |
| `memex_daemon.vbs` / `memex_daemon.bat` | 开机自启 / 前台启动 |
| `tests/test_obsidian_export.py` | 9 用例（slugify/keywords/笔记生成/双向回链/MOC/graph.json） |
| `tests/test_daemon.py` | 2 用例（backfill 端到端 + watchdog 监听，后者需 watchdog 已装） |

---

## 四、关键设计

### 4.1 daemon 轻量 + bge 惰性

- 构造时只起 MetadataIndex/KeywordIndex/GraphIndex + parsers（~50MB），VectorIndex 延迟
- `attach_vector_index_factory`：注入惰性工厂，`_index_document` 首次调用时加载 bge（~5s）
- 空闲 15 分钟自动 `vi.close()` 卸载 ~200MB，下次再加载
- daemon 不跟 Obsidian 走，Obsidian 开关不影响

### 4.2 串行队列 + debounce

- watchdog 事件入 `Queue`，单 worker 线程串行消费（Qdrant 本地不支持并发写）
- debounce 2s：文件大小稳定后才处理，避免读半截文件
- 单文件 300s 超时，超时记 FAILED 不阻塞队列

### 4.3 增量双向双链

- `generate_note` 用 `GraphIndex.get_neighbors(doc_id, {SAME_TOPIC})` 查相关文档 → filename → slugify → `[[slug]]`
- `_patch_backlinks` 给被引用的旧笔记补一条 `[[新slug]]` 回链（幂等：已存在则跳过）
- 保证图谱双向连通，不单边

### 4.4 路径相对化（关键修复）

- `registry.jsonl` / `jobs.jsonl` 现在相对 `base_workspace` 解析（之前相对 cwd，导致测试 cwd 漂移读错文件 → 重复检测命中旧记录而跳过）
- 笔记里原文链接用 `os.path.relpath` 生成相对 markdown 链接，Obsidian 可点开

### 4.5 不复制原文件

`register_inplace`：raw_store_path = 原文件路径，不 `shutil.copy2`。原文件留在 vault/00_Inbox，笔记用相对链接指回，避免双份数据。

---

## 五、vault 结构

```
vault/                      ← Obsidian vault 根
├── .obsidian/graph.json   ← write_graph_json 写颜色组（{a,rgb} 格式，path 无 vault 前缀）
├── 00_Inbox/               ← 用户拖入区（原文件留这）
├── 20_Sources/{域中文}/    ← 源笔记（slug.md）
├── 30_Index/               ← MOC + Home
└── 40_Queries/             ← 检索结果笔记 + _errors.md
```

frontmatter 字段：`source/domain/domain_cn/color/chunk_count/content_hash/captured/type/source_path/tags`。
出处 callout：`> - 原文: [文件名](../00_Inbox/xxx.pdf)`（相对链接）。

---

## 六、检索

- **日常**：Obsidian 原生全文搜索 + 双链跳转
- **深度**：`python -m memex.cli "query"` → HybridSearch（向量+BM25+关联+时间）→ 写 40_Queries 笔记
  - 每条结果：`[[源slug]]` + 域 + 分数 + 内容片段 + 原文相对链接
  - 用户点 `[[slug]]` 跳源笔记 → 点原文链接开原文件

---

## 七、测试

```
test_parsers.py        10 ok
test_index.py          11 ok
test_search.py         16 ok
test_obsidian_export.py 9 ok
test_daemon.py          2（1 ok + 1 skip[watchdog未装]）
合计 48 用例，全绿
```

daemon 端到端验证：drop 真实 md 进 00_Inbox → backfill → registry 有记录 + SQLite 可查 + 20_Sources 生成笔记 + 笔记含 frontmatter/source_path/相对链接 ✅

---

## 八、开机自启

`shell:startup` 放 `memex_daemon.vbs`：
```vbs
WshShell.Run "pythonw -m memex.daemon", 0, False
```
静默无窗口常驻。卸载 bge 时 ~50MB，加载时 ~250MB。日志在 `data/daemon.log`。
排错：`memex_daemon.bat` 前台跑，或 `python -m memex.daemon --once` 跑一次 backfill。

---

## 九、依赖

- **watchdog**（未装，`pip install watchdog`，纯 Python Windows 友好）—— 不装则 daemon 监听跳过，仅 backfill 可用
- 其余已装：fitz/python-docx/jieba/networkx/qdrant_client/sentence_transformers

---

## 十、下一步

1. 装 watchdog → 写自启 vbs 到 shell:startup → 手工拖 pdf 验证全链路
2. 回填旧库：跑一次 `export_vault.py` 把旧 655 文档导出成 vault 笔记（图谱初始就满）
3. （可选）接 LLM 回答（移植 `retrieve_and_chat`）——用户暂选纯规则
4. 下载器族脚本归 `tools/` + P22-文献采集

---

*本 Protocol 已实测验证，48 用例全绿，数据真实。*
