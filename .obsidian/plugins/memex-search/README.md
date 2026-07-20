# memex-search — MEMEX2.0 Obsidian 插件

把 MEMEX2.0 的「向量 + BM25 + 关联」混合检索 + 文档库图谱可视化 + RAG 通路问答补进 Obsidian。
Obsidian 原生搜索只做全文匹配；本插件调本地 FastAPI REST API（Phase 5a），在 Obsidian 内弹检索框、
浏览结果、**点结果在图谱高亮居中节点 + 打开原文件/源笔记**、**逻辑链批量高亮**、**可选 LLM 通路问答**，
并可选「保存为查询笔记」写 `40_Queries/`（复用 Python 端 `write_query_note` 权威格式）。

## 前置

1. **API 必须运行**：在项目根目录执行 `python -m api`（默认 127.0.0.1:8787）。
   首次检索会惰性加载 bge 模型（~5s），后续秒级。
2. **源笔记须已生成**：结果点击「📝 笔记」靠 `note_slug` 跳 `20_Sources/{域中文}/{slug}.md`。
   daemon 增量索引时自动生成；未生成时点击会 Notice 提示，不创建空笔记。
3. **（可选）LLM 通路问答**：要「🤖 问 AI」按钮可用，需本地 Ollama 跑 `qwen3:8b-q4_K_M`（11434 端口）。
   `ollama serve` + `ollama pull qwen3:8b-q4_K_M`。设置里可关 enableLLM 禁用此按钮。
   Ollama 不可用时 /answer 自动回退 extractive（拼接检索片段，不调 LLM）。

## 构建

```bash
cd .obsidian/plugins/memex-search
npm install
npm run build          # 产出 main.js（Obsidian 加载的就是它）
# 开发热更新：
npm run dev            # watch 模式，改 .ts 自动重建 main.js
```

## 启用

1. Obsidian → 设置 → 社区插件 → 关闭安全模式（首次需手动确认）。
2. 在「已安装插件」里找「MEMEX2.0 混合检索」→ 启用。
3. 设置 → MEMEX2.0：确认 API 地址 `http://127.0.0.1:8787`、默认域、条数、超时、是否启用 LLM。
4. 左侧 ribbon 出现搜索图标。命令面板搜「MEMEX」可看到两个命令：
   - `MEMEX: 混合检索`（可在 设置→热键 绑快捷键）
   - `MEMEX: 检索并保存查询笔记`

## 用法

- 点 ribbon 图标或触发命令 → 弹检索框 → 输入查询（如「GLP1 通路」）→ 回车/点检索。
- 结果列表每条：分数 badge + 域 badge + 文件名 + 内容片段 + 三个操作按钮：
  - **📍 图谱**：在文档库知识图谱里高亮居中该节点 + 显示其 same_topic 邻居
  - **📄 原文**：用 `file:///` 协议打开本地原文件（Archive/xxx.pdf）
  - **📝 笔记**：跳到对应源笔记（`20_Sources/{域中文}/{slug}.md`）
  - 整行点击也跳源笔记（保留原行为）。
- **🔗 在图谱高亮全部结果**：把当前检索返回的所有 doc_id 在图谱里多节点高亮 + 连接边加粗（逻辑链操作）。
- **🤖 问 AI（通路问答）**：调 `POST /answer` SSE 流式 RAG，AI 基于检索到的文档生成通路描述
  （含 `[引用编号:N]` 标注），答案下方「📍 在图谱高亮引用文档」按钮用 cited_doc_ids 高亮引用文档链路。
- 底部「💾 保存为查询笔记」→ 服务端跑一次检索并写 `40_Queries/{ts}-{slug}.md`，含 `[[源slug]]` + `📄 [原文]` 链接，
  写完自动打开。

## 文档库知识图谱（graph-view.html）

`vault/.obsidian/plugins/memex-search/graph-view.html` 是独立的 vis-network 可视化（数据来自 `GET /graph`，
636 文档节点 + same_topic 关系边）。支持 URL 参数：
- `?focus=<doc_id>` — 加载后聚焦+高亮单节点 + 显示其邻居
- `?highlight=<id1,id2,...>` — 多节点高亮（逻辑链），其余节点淡化，它们间的边加粗
- `?api=<base>` — 覆盖 API 地址（默认 127.0.0.1:8787）

节点点击侧栏有「📄 打开原文件」（file://）+「📝 打开源笔记」（obsidian:// 协议）按钮。
插件「📍 图谱」「🔗 高亮全部」「🤖 问 AI 后高亮引用」按钮都通过 `window.open(graph-view.html?...)` 打开此页面。

## 端点依赖（API 侧）

| 方法 | 路径 | 插件用途 |
|------|------|----------|
| GET  | `/health` | onload 探活，失败 Notice 提示启 API |
| GET  | `/search?q=&domain=&top=` | 检索主路径，结果含 `note_slug` + 对齐后的 `doc_id` |
| GET  | `/documents/{doc_id}` | 「📄 原文」按钮查 raw_store_path |
| GET  | `/graph` | 文档库知识图谱节点边（graph-view.html 数据源） |
| POST | `/answer` | RAG 通路问答 SSE 流式 |
| POST | `/query-note` | 保存查询笔记，服务端复用 `write_query_note` |

`memex/` 零改动（P31 新增 `memex/llm.py`，API 层调）。`note_slug`/`doc_id` 对齐/`40_Queries` 链接格式由
Python 权威实现（`memex/export/obsidian.py:slugify`、`memex/cli.py:write_query_note`、`api/app.py:_resolve_doc_id`），
插件不在 TS 里复刻，避免双份实现漂移。

## 相关 Protocol

- P31-清理与检索图谱增强（本次：doc_id 对齐 + /graph + graph-view + /answer + same_topic 边重建）
- P30-Obsidian_插件（插件初始设计与决策）
- P29-FastAPI_REST_API（API 层）
- P23-Obsidian 驱动架构（vault 结构 / slugify / write_query_note / 40_Queries）

## 排错

- **点击「📝 笔记」Notice「源笔记未生成」**：旧库文档未跑过 daemon，跑 `python -m memex.daemon --once` 生成。
- **「📄 原文」打不开**：检查 file:// 链接（Obsidian 桌面端支持）。raw_store_path 在 SQLite 若空则提示。
- **「🤖 问 AI」报错**：确认 Ollama 在 11434 跑（`curl http://127.0.0.1:11434/api/tags`），模型 qwen3:8b-q4_K_M 已 pull。
  不可用时 API 自动回退 extractive（不阻塞）。
- **图谱空白**：确认 `python -m api` 跑着且 `/graph` 返回 636 节点。same_topic 边需跑过 `tools/rebuild_topic_edges.py --apply`。
- **检索超时**：首检索 ~5s 加载 bge；若仍超时，设置里把「请求超时」调大到 60000。
- **main.js 不更新**：Obsidian 需重启或禁用→启用插件才重新加载 main.js。
