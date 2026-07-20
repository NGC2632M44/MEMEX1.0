# P29 - FastAPI REST API（Phase 5a）

> 创建时间：2026-07-19
> 状态：✅ 完成
> 用途：记录 Phase 5a 只读 REST API 的设计决策、端点清单、惰性 bge、不接 LLM 的网络原因，及测试方法
> 上一篇：[P28-跨域诊断推翻P25假设与联合doc_id回填.md]

---

## 一、背景

Phase 1-4 已完成模块化 `memex/` 包 + Obsidian 驱动 daemon + 检索 CLI。Phase 5 = 「FastAPI REST API + Web UI」。本次做 **5a：只读 REST API**（用户选择「只做 FastAPI API」，Web UI 留后续）。

**为何不做 LLM 直接进 Phase 5**：LLM 接入受本机网络/密钥限制——
- 本机 Ollama 离线（连 127.0.0.1:11434 超时）
- Gemini API 连不通（generativelanguage.googleapis.com 连接超时，疑网络问题）
- config 4 个 api_nodes，实测仅 DeepSeek（deepseek-v4-pro）可达（HTTP 200）

用户此前一直「暂选纯规则」，本次确认跳过 LLM 直接 Phase 5。LLM 移植（`retrieve_and_chat`）留待网络/密钥就绪后再做，不阻塞 API。

---

## 二、设计决策

### 2.1 复用 memex/ 组件，不重写检索逻辑

API 层是薄封装：startup 构造 `MetadataIndex` / `KeywordIndex` / `GraphIndex` / `HybridSearch`（复用 `memex/cli.py:_build_components` 模式），端点直接调现有方法。`memex/` 零改动。

### 2.2 惰性 VectorIndex

`VectorIndex`（bge ~200MB）惰性加载：startup 只构造轻量索引（mi/ki/gi），首个 `/search` 请求才触发 `_ensure_vector_index()` 加载 bge（~5s）。`/health` 在 vi 就绪前 `vector_ready=false`，元数据/统计/文档端点不需 vi，启动即用。与 daemon 的惰性 bge 策略一致（P24 §4.5）。

### 2.3 只读为主 + 唯一写端点 /backfill

Qdrant 本地模式不支持并发写（P24 §4.2）。API 只读端点可并发，唯一写端点 `/backfill` 复用 `memex.daemon.VaultWatcher.backfill`（单线程串行），文档标注「勿与常驻 daemon 同时跑，会抢 qdrant_storage/.lock」。

### 2.4 CORS 全开

方便后续 Web UI 跨域调用，同源 localhost 无害。

---

## 三、端点清单

| 方法 | 路径 | 复用 | 说明 |
|------|------|------|------|
| GET | `/health` | - | 健康检查 + 组件就绪状态 |
| GET | `/stats` | `mi.count_by_status()` + qdrant 三 collection 点数 + `gi.node_count/edge_count` + `ki.n_docs` | 知识库规模概览 |
| GET | `/search` | `hybrid.search(query, domain, top_k)` | 混合检索主入口 |
| GET | `/documents` | `mi.list_documents(status, file_type, domain, limit)` | 文档列表过滤（SQLite） |
| GET | `/documents/by-filename` | `exact.by_filename(keyword)` | 文件名模糊检索 |
| GET | `/documents/{doc_id}` | `mi.get_document(doc_id)` | 单文档元数据（404） |
| GET | `/documents/{doc_id}/related` | `relation.related_docs(doc_id)` | 关联文档（同主题/作者/时间） |
| POST | `/backfill` | `VaultWatcher.backfill()` | 触发一次 daemon backfill |

`/search` 返回 `{query, intent, stats:{semantic,keyword,relation_boost,final}, results:[{doc_id,chunk_id,source_file,score,domain,content,page}]}`。

**路由顺序坑**：`/documents/by-filename` 必须在 `/documents/{doc_id}` 之前定义，否则 `by-filename` 被当 doc_id 参数匹配。

---

## 四、验证

### 4.1 测试（8 用例，临时库隔离）

`tests/test_api.py` 用 starlette `TestClient`（不真实起 uvicorn），`tempfile.mkdtemp` 临时 base_workspace，monkeypatch `api.app.PROJECT_ROOT` 指向临时目录。复用 `tests/test_index.py` 的 `_make_config` / `_make_synthetic_doc` 工厂。

```
test_health / test_stats / test_documents_list_by_domain /
test_document_detail / test_document_detail_404 /
test_documents_by_filename / test_related / test_backfill_empty_inbox
Ran 8 tests in 11.1s — OK
```

**lifespan 触发坑**：`TestClient` 必须用 `with` 或显式 `__enter__()` 才触发 lifespan startup 填充 `_STATE`，否则 `_STATE["mi"]` KeyError。修复：`cls.client.__enter__()` + `tearDownClass.__exit__()`。

### 4.2 全量回归（71/71 全绿）

```
test_parsers         10  OK
test_index           26  OK
test_search          16  OK
test_obsidian_export  9  OK
test_daemon           2  OK
test_api              8  OK   ← 新增
合计                 71  OK   (原 63 + 新 8)
```

`memex/` 零改动，算法等价铁律不变。

### 4.3 手动验证（现库）

`python -m api` 起服务（127.0.0.1:8787），curl 实测现库：

```
/health    → {"status":"ok","vector_ready":false,"components":{metadata:true,...}}
/stats     → documents_by_status:{indexed:636} bm25_chunks:59631 graph_nodes:636
             graph_edges:201930 qdrant_points:{SCIENCE:25464,HUMANITIES:15188,NOTEBOOK:18979}
/search?q=GLP-1胰岛素信号通路 → 语义41·BM2530·关联0，daemon_test_note 排第一 score 0.75
/documents?domain=SCIENCE     → Nietzsche 等 SCIENCE 文档列表
/documents/by-filename?q=Nietzsche → Nietzsche epub 命中
```

首 `/search` 惰性加载 bge ~5s 后秒级响应。现库检索与 cli.py 结果一致。

---

## 五、依赖

`requirements.txt` 加 `fastapi>=0.110` `uvicorn[standard]>=0.29`。已装 fastapi 0.139.2 / uvicorn 0.51.0 / starlette 1.3.1。TestClient 依赖 httpx（starlette 提示 httpx2 更佳，但不阻塞）。

---

## 六、改动文件清单

| 文件 | 动作 |
|------|------|
| `api/app.py` | 新增：FastAPI app + lifespan + 8 端点 + 惰性 vi |
| `api/__main__.py` | 新增：`python -m api` 入口（uvicorn） |
| `api/__init__.py` | 新增：包标记 |
| `api/README.md` | 新增：端点清单 + curl 示例 |
| `tests/test_api.py` | 新增：8 个 TestClient 用例 |
| `requirements.txt` | 加 fastapi / uvicorn |
| `MEMEX2.0_Protocols/P29-*.md` | 本 Protocol |
| `MEMEX2.0/MEMEX2.0_会话交接文档_20260719_API篇.md` | 交接文档 |

---

## 七、待办更新（相对 P28 §6.2）

### 7.1 已完成（本次）

- ~~FastAPI REST API~~ ✅（Phase 5a，8 端点，71 测试全绿，现库验证通过）

### 7.2 下次接手（可选）

1. **Phase 5b：Web UI**（检索框 + 结果列表 + 文档浏览 + 图谱可视化）—— 本次只做 API，UI 留后续。
2. **接 LLM 回答**（移植 `retrieve_and_chat`）—— 需网络/密钥就绪（本机 Ollama 离线、Gemini 连不通，仅 DeepSeek 可达）。config 已有 prompts 与 4 节点。
3. **PDF 表格 / OCR / ASR**（Phase 5 多模态剩余）。

---

## 八、相关 Protocol

- [P24-经验沉淀与工程交接手册.md]：组件构造模式 / Qdrant 并发约束 / 惰性 bge / 测试隔离
- [P28-跨域诊断推翻P25假设与联合doc_id回填.md]：现库 636 文档 / 59631 chunks（API /stats 反映）
- [P21-检索层实现.md]：HybridSearch 融合公式（API /search 复用）

---

*本 Protocol 记录 Phase 5a FastAPI 只读 REST API 的设计与实现。API 层是薄封装复用 memex/ 组件，惰性 bge，只读为主。下次可选：Web UI / 接 LLM / 多模态。*
