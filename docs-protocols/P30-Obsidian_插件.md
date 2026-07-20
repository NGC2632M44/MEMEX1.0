# P30 - Obsidian 插件接 FastAPI（混合检索进 Obsidian，Phase 5b）

> 创建时间：2026-07-19
> 状态：✅ 完成
> 用途：记录把 MEMEX2.0 混合检索补进 Obsidian 的设计决策——做 TS 插件调本地 FastAPI，而非独立 Web UI；slug/链接逻辑不复刻到 TS，由 API 侧算 `note_slug` + `POST /query-note` 复用 Python 权威实现
> 上一篇：[P29-FastAPI_REST_API.md]

---

## 一、背景

P29 完成 Phase 5a（FastAPI 只读 REST API，8 端点，71 测试全绿）。Phase 5b = 把混合检索补进 UI。

**用户决策**：「不能直接用 Obsidian 的 UI 吗」→ Obsidian 就是 UI，不做独立 Web UI，**做 Obsidian 插件（TypeScript）调本地 FastAPI**。

Obsidian 原生搜索只能做全文 LIKE，做不了向量+BM25+关联融合检索。插件补这块：
ribbon 图标 / 可配快捷键 → 弹检索框 → 浏览结果 → 点结果跳源笔记 → 可选「保存为查询笔记」。

触发方式（用户选定）：**侧边栏 ribbon 图标 + 可配快捷键**（命令自动进 Obsidian 热键设置）。
检索流程（用户选定）：**检索 + 浏览 + 可选写查询笔记**。

---

## 二、关键设计决策

### 2.1 不在 TS 里复刻 slug/链接逻辑

`slugify`（`memex/export/obsidian.py:39`，去括号/z-library/hash 段/特殊字符/截断 80，含 collision `-N` 后缀）+ `write_query_note`（`memex/cli.py:70`，frontmatter/`[[slug]]`/`📄 [原文]` 相对链接）已有 Python 权威实现。若在 TS 复刻：

- 双份实现会漂移（Python 改了正则 TS 不知道）。
- collision `-N` 后缀客户端无法重建（要扫 `20_Sources/` 目录，且跨平台路径处理繁琐）。
- `📄 [原文]` 相对链接需 `raw_store_path`，只有 `/documents/{doc_id}` 才有，`/search` 结果的 `source_file` 不足。

**对策**：API 侧补 `note_slug` 字段 + `POST /query-note` 端点，slug 与笔记生成留在 Python 单一真源。`memex/` 零改动，算法等价铁律不变（P29 §7.1 的骄傲保留）。

### 2.2 点结果跳转用 Obsidian 链接解析器

`app.workspace.openLinkText(note_slug, ...)`——Obsidian 链接解析器自动处理 `20_Sources/{域中文}/` 子目录与 collision `-N` 后缀，客户端无需知道路径。`note_slug` 由服务端 `slugify(source_file)` 算出。

跳转前 `metadataCache.getFirstLinkpathDest(slug, '')` 判存在：源笔记未生成（旧库文档未跑 `export_vault.py`）时 Notice 提示，**不创建空笔记**（避免 vault 出现孤儿 stub）。

### 2.3 requestUrl 而非 fetch

Obsidian 内置 `requestUrl` 绕过浏览器同源限制（API 在 127.0.0.1:8787，插件在 app://），比 `fetch` 稳。CORS 全开（P29 §2.4）仍保留，方便未来独立 Web UI。

注：`requestUrl` 的 `RequestUrlParam` 无 `timeout` 字段（类型库确认），故 tsc 报错已移除该字段；超时靠 Obsidian 内部默认。首次检索惰性加载 bge ~5s 在默认超时内。

### 2.4 POST /query-note 服务端重跑一次 search

客户端已有一份 search 结果，保存查询笔记时服务端**重跑一次** `hybrid.search`（bge 已加载，~1s），换取复用 `write_query_note` 权威格式。不传客户端结果回服务端——避免客户端 `SearchResult` shape 与服务端 dataclass 漂移。值得，因为笔记格式正确性 > 省一次检索。

### 2.5 插件放 vault/.obsidian/plugins/

vault 在项目根下，daemon `ignore_patterns` 已含 `.obsidian`（`config.json`），插件文件不会被索引。源码直接放 plugins 目录，esbuild 输出 `main.js` 同目录，Obsidian 自动发现。社区插件默认禁用——需手动「关闭安全模式」。

---

## 三、API 侧改动（`api/app.py`，零 memex/ 改动）

1. **import**：`from memex.export.obsidian import slugify`。
2. **`/search` 结果项加 `note_slug`**：`"note_slug": slugify(r.source_file or "")`。客户端用它跳源笔记。
3. **新增 `POST /query-note`**：body `{q, domain?, top?}` → 惰性确保 vi → `hybrid.search(...)` → 懒加载 `from memex.cli import write_query_note`（懒加载避免 cli 模块级 stdout 重配在 uvicorn 启动时副作用）→ `write_query_note(q, results, stats, vault_root, _STATE["mi"])` → 返回 `{path, query, result_count, intent}`。

`/query-note` 返回绝对路径（`write_query_note` 用 `vault_root` 拼）。客户端 `openQueryNote` 把绝对路径转 vault 相对路径再 `openLinkText` 打开。

### 路由顺序

`POST /query-note` 与 `POST /backfill` 同为 POST，路径不冲突（`/query-note` vs `/backfill`），无 P29 §三的路由顺序坑。

---

## 四、插件结构（`vault/.obsidian/plugins/memex-search/`）

```
manifest.json          # id/name/version 0.1.0/minAppVersion 1.4.0/isDesktopOnly:true
package.json           # esbuild 0.21.5 + typescript 5.4.5 + @types/node + obsidian(类型)
tsconfig.json          # ES2020/strict
esbuild.config.mjs     # external obsidian/electron → main.js
src/
  main.ts              # Plugin：ribbon/2 命令/SettingTab/health 探活
  settings.ts          # MEMEXSettings + DEFAULT + SettingTab（apiBase/defaultTop/defaultDomain/openOnSelect/timeout）
  api.ts               # MemexApi：requestUrl 封装 search/queryNote/health/backfill/stats，错误 Notice
  search-modal.ts      # Modal：输入框+域下拉+top+结果列表+保存按钮；点结果 openLinkText(note_slug)
styles.css             # 结果列表/badge 排版
README.md              # 启用步骤 + 构建 + 端点依赖 + 排错
main.js                # esbuild 产物（14KB，Obsidian 加载）
```

**main.ts**：
- `addRibbonIcon('search', ...)` → 开 SearchModal。
- `addCommand({id:'memex-search', name:'MEMEX: 混合检索', callback: 开 modal})`（命令自动进热键设置 = 可配快捷键）。
- `addCommand({id:'memex-save-query-note', ...})` → 开 modal + Notice 提示用保存按钮。
- `addSettingTab(new MEMEXSettingTab(...))`。
- `onload` 末尾 `checkHealth()`：`/health` 失败 Notice「请运行 python -m api」。

**search-modal.ts**：
- 输入框回车触发 `runSearch`（debounce 350ms 但回车立即）。
- `runSearch` → `api.search(q, domain, top)` → 渲染状态行（意图/语义/BM25/关联/返回数）+ 结果列表。
- 结果行：`score` badge + `domain` badge + `source_file` + 内容片段（≤200 字）。点击 → `openNote(h)`。
- `openNote`：`getFirstLinkpathDest(note_slug,'')` 判存在 → 存在 `openLinkText`，不存在 Notice 不创建空笔记。
- 底部「💾 保存为查询笔记」→ `api.queryNote(q, domain, top)` → `openQueryNote(path)` 打开。
- `openQueryNote`：绝对路径转 vault 相对路径（用 `adapter.getBasePath()` 取 vault 根）→ `openLinkText`。

**api.ts**：`requestUrl` 封装，`throw:false` 手动判 status≥400 抛带 detail 的错；连接失败检测（`/Failed to connect|NetworkError|ECONN/`）给「请运行 python -m api」友好提示。

---

## 五、验证

### 5.1 API 测试（73 全绿，无回归）

`tests/test_api.py` 加 2 用例（71→73）：
- `test_search_returns_note_slug`：`/search?q=量子` 每条结果有非空 `note_slug`。
- `test_query_note`：`POST /query-note {q:"量子",top:3}` → 200，`path` 以 `.md` 结尾且含 `40_Queries`，`result_count`≥1，文件真实生成。`tearDownClass` 清临时 `40_Queries`。

复用 `TestApiBase` 临时库隔离 + `_make_synthetic_doc` + `_ensure_vector_index()` 注入向量点。

```
test_api 10 OK（原 8 + 新 2）
全量 73 OK（test_parsers 10 / test_index 26 / test_search 16 / test_obsidian_export 9 / test_daemon 2 / test_api 10）
```

### 5.2 现库手动验证

`python -m api` 起服务，curl 现库：

```
GET /search?q=GLP-1胰岛素信号通路&top=2
  → 结果项含 "note_slug":"daemon_test_note"（与 20_Sources/科学文献/daemon_test_note.md 文件名一致）
  → daemon_test_note score 0.75 排第一，与 P29 §4.3 一致

POST /query-note {q:"GLP-1 胰岛素信号通路",top:5}
  → {"path":".../vault/40_Queries/20260719-1733-GLP-1_胰岛素信号通路.md",
     "query":"GLP-1 胰岛素信号通路","result_count":5,"intent":{"target_domain":"SCIENCE"}}
  → 文件真实生成，内含 frontmatter（query/timestamp/intent_domain SCIENCE/result_count/type query）
    + 每条结果 `分数 · 域` + `📄 [原文]` 链接，格式与 python -m memex.cli 完全一致
```

### 5.3 插件构建

```bash
cd vault/.obsidian/plugins/memex-search
npm install          # esbuild + typescript + @types/node + obsidian(类型)
npx tsc --noEmit     # 类型检查 0 错误
npm run build        # → main.js (14KB)
```

main.js 含 `addRibbonIcon`×1 / `addCommand`×2 / `addSettingTab`×1 / `getFirstLinkpathDest`×1 / `openLinkText`×2 / `requestUrl`×1 / `checkHealth`×2，端到端链路完整。

### 5.4 Obsidian 端到端（待用户手动）

设置 → 社区插件 → 关闭安全模式 → 启用 `memex-search` → 确认 API 地址 → ribbon 搜索图标 → 输「GLP-1 胰岛素信号通路」→ 回车 → 结果列表 → 点首条跳 `20_Sources/科学文献/daemon_test_note.md` → 保存查询笔记 → `40_Queries/*.md` 生成并打开。热键设置绑快捷键。

---

## 六、坑与备注

- **`requestUrl` 无 `timeout` 字段**：`RequestUrlParam` 类型无 `timeout`（obsidian.d.ts 确认），tsc 报 TS2353。已移除该字段，靠 Obsidian 内部默认超时。设置项保留「请求超时」字段供未来 `fetch` 回退，但当前 `requestUrl` 不读它——README/设置 desc 注明。
- **`raw.githubusercontent.com` 连不通**（本机网络）：原计划 `curl` 官方 `obsidian.d.ts` vendored 失败。改用 `npm install obsidian` 拿类型（npm registry 可达）。`obsidian` 运行时由 App 注入，npm 装的只是类型。
- **`openQueryNote` 路径转换**：`write_query_note` 返回绝对路径，需转 vault 相对路径才能 `openLinkText`。用 `adapter.getBasePath()` 取 vault 根，前缀剥离 + 正斜杠归一。
- **doc_id 不一致坑（已记录，非本次引入）**：现库 `/search` 返回的 `doc_id`（如 `659931b8-...`，来自 qdrant payload `metadata.doc_id`）与 SQLite `documents.doc_id`（`11bab3ec-...`，回填侧联合键派生）**不一致**——qdrant payload 的 `doc_id` 是旧引擎写入的 UUID v4，回填（P28）只重填了 SQLite/BM25/graph，没动 qdrant payload。故 `/documents/{qdrant_doc_id}` 会 404。本次插件**不依赖 `/documents/{doc_id}`**（跳转用 `note_slug` 不用 doc_id），故不受影响。但若未来插件要查单文档详情，需先解决 qdrant payload doc_id 与 SQLite 对齐（留待 P31）。`/query-note` 服务端用 `_STATE["mi"]`（SQLite）查 filename，结果与 `/search` 同源（都来自 hybrid.search 的 SearchResult），无此问题。
- **`write_query_note` 用 `mi.get_document(r.doc_id)`**：若 `r.doc_id` 是 qdrant 旧 UUID（不在 SQLite），`meta` 为 None，`slug_link` 与 `原文` 链接缺失——但 `source_file` 仍在标题。现库 GLP-1 查询验证显示 `daemon_test_note` 结果有标题无 `[[slug]]`/`📄原文`（因 doc_id 不匹配）。这是现库历史遗留，非本次引入；插件用户感知：保存的查询笔记里部分条目缺 wikilink。修法同上一条（对齐 doc_id）。

---

## 七、改动文件清单

| 文件 | 动作 |
|------|------|
| `api/app.py` | import slugify；`/search` 结果加 `note_slug`；新增 `POST /query-note` |
| `tests/test_api.py` | +`TestApiSearch`（2 用例：note_slug / query-note），71→73 |
| `vault/.obsidian/plugins/memex-search/*` | 新增：manifest/package/tsconfig/esbuild/styles/README/.gitignore + src/{main,settings,api,search-modal}.ts + main.js |
| `MEMEX2.0_Protocols/P30-*.md` | 本 Protocol |
| `MEMEX2.0/MEMEX2.0_会话交接文档_20260719_插件篇.md` | 交接文档 |

`memex/` 零改动。

---

## 八、待办更新（相对 P29 §7.2）

### 8.1 已完成（本次）

- ~~Phase 5b Web UI~~ ✅ → 改为 **Obsidian 插件接 API**（用户决策：Obsidian 就是 UI）。插件 + API `note_slug`/`/query-note`，73 测试全绿，现库验证通过。

### 8.2 下次接手（可选）

1. **对齐 qdrant payload doc_id 与 SQLite**（P31 候选）：`/search` 返回的 doc_id 是旧 UUID，`/documents/{doc_id}` 404。修法：回填时重写 qdrant payload 的 `metadata.doc_id` 为联合键 doc_id，或 API `/search` 时用 source_path 反查 SQLite doc_id。修后 `/query-note` 的 `[[slug]]`/`📄原文` 链接才完整。
2. **接 LLM 回答**（移植 `retrieve_and_chat`）—— 需网络/密钥就绪（本机 Ollama 离线、Gemini 连不通，仅 DeepSeek 可达）。可加 `POST /chat` 端点 + 插件结果区下方加「问 AI」按钮。
3. **PDF 表格 / OCR / ASR**（Phase 5 多模态剩余）。
4. **插件增强**：结果区右键菜单（复制片段/打开原文/查关联）；FuzzySuggestModal 做历史查询补全；backfill 按钮进设置页。

---

## 九、相关 Protocol

- [P29-FastAPI_REST_API.md]：API 层（本次加 `note_slug` + `/query-note`，memex/ 零改动）
- [P23-Obsidian驱动架构.md]：vault 结构 / slugify / write_query_note / 40_Queries（插件复用的权威实现）
- [P28-跨域诊断推翻P25假设与联合doc_id回填.md]：现库 636 文档（doc_id 不一致坑的根源）

---

*本 Protocol 记录 Phase 5b Obsidian 插件接 FastAPI 的设计与实现。核心决策：Obsidian 就是 UI（不做独立 Web UI）；slug/链接逻辑不复刻到 TS，由 API 算 note_slug + /query-note 复用 Python 权威实现；memex/ 零改动。下一步可选：对齐 doc_id / 接 LLM / 多模态。*
