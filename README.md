# MEMEX2.0

> 多模态个人知识库系统：向量 + BM25 + 关系图混合检索，Obsidian 作前端，本地 FastAPI + Ollama 做 RAG 通路问答。

[![Python](https://img.shields.io/badge/Python-3.11+-blue)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.110+-green)](https://fastapi.tiangolo.com/)
[![Obsidian](https://img.shields.io/badge/Obsidian-1.4+-7c3aed)](https://obsidian.md/)
[![License](https://img.shields.io/badge/License-MIT-yellow)](LICENSE)

## ✨ 特性

- **混合检索**：bge 向量语义 + 自建 BM25 + 关系图 same_topic 增强 + 时间衰减，按归一化加权融合
- **结构感知切分**：MarkdownHeaderSplitter 按章节切 + 代码块整块保留 + small-to-big 父段回取
- **意图路由**：规则正则分类（SCIENCE/HUMANITIES/NOTEBOOK/HYBRID/CHAT），0.3ms
- **多模态解析**：PDF/EPUB/DOCX/Markdown/Text，fitz + zipfile 回退
- **关系图**：NetworkX + JSONL 持久化，jieba TF-IDF 抽关键词建 same_topic 边
- **Obsidian 集成**：vault 驱动架构，daemon 监听 00_Inbox 自动入库 + 增量生成源笔记 + 双向双链
- **RAG 通路问答**：检索 → 拼 context → Ollama/云端 LLM 流式生成 → `[引用编号:N]` 反查引用文档
- **逻辑链**：检索结果按相关性顺序列出 + 查询词命中证据（为何相关）
- **窗口管理**：检索 Modal 可拖动 / 最小化 / 钉住置顶（不再永远前置）

## 🏗️ 架构

```
MEMEX2.0/
├── memex/                    # 模块化 Python 包
│   ├── parsers/              # 多格式解析器（pdf/epub/docx/markdown/text/code）
│   ├── index/                # 多级索引（vector/keyword/metadata/graph）
│   ├── search/               # 检索层（semantic/exact/relation/hybrid）
│   ├── extract/              # 实体/意图/域分类
│   ├── export/obsidian.py    # Obsidian 笔记生成（slugify/generate_note/update_moc）
│   ├── llm.py                # LLM 模块（LocalLLM + rag_answer，支持本地 Ollama + 云端节点）
│   ├── daemon.py             # vault 监听守护（watchdog + 惰性 bge + 串行队列）
│   ├── cli.py                # 命令行检索 + 查询笔记
│   ├── worker.py             # 异步处理队列
│   ├── registry.py           # 文件注册
│   └── models.py             # 数据模型
├── api/app.py                # FastAPI REST API（8787）
│   GET  /health /stats /search /documents /documents/{id} /documents/{id}/related /graph
│   POST /query-note /backfill /answer（SSE 流式 RAG）
├── vault/.obsidian/plugins/memex-search/   # Obsidian 插件（TypeScript）
│   ├── src/main.ts / settings.ts / api.ts / search-modal.ts
│   └── 可拖动 Modal + 逻辑链 + 多 LLM 节点设置 + 问 AI
├── tests/                    # 83 用例全绿
├── tools/                    # backfill_indexes / rebuild_topic_edges / dedupe_archive / diagnose
├── MEMEX2.0_Protocols/       # P01-P31 工程 Protocol 文档
├── config.example.json       # 配置示例（密钥已清空）
└── requirements.txt
```

## 🚀 快速开始

### 1. 安装依赖

```bash
pip install -r requirements.txt
# Obsidian 插件构建
cd vault/.obsidian/plugins/memex-search && npm install && npm run build
```

### 2. 配置

```bash
cp config.example.json config.json      # 填你的 API Key（或留空用本地 Ollama）
cp .env.example .env                    # 可选：环境变量
```

启动本地 LLM（可选，用于 RAG 问答）：

```bash
ollama serve
ollama pull qwen3:8b-q4_K_M
```

### 3. 初始化知识库

把文档丢进 `vault/00_Inbox/`，然后：

```bash
python -m memex.daemon --once          # 扫 inbox 入库（首次惰性加载 bge ~5s）
python tools/rebuild_topic_edges.py --apply   # 建 same_topic 关系边
```

### 4. 启动 API

```bash
python -m api                          # 127.0.0.1:8787
```

### 5. Obsidian 插件

1. Obsidian 打开 `vault/` 目录（或项目根）
2. 设置 → 社区插件 → 关闭安全模式 → 启用「MEMEX2.0 混合检索」
3. 设置 → MEMEX2.0：确认 API 地址、配置 LLM 节点（local/cloud）
4. ribbon 搜索图标 / 命令 `MEMEX: 混合检索`

## 📖 检索流程

```
用户查询
  → 意图分类（规则正则）→ 路由 target_domain
  → 语义检索（bge 向量 + small-to-big + 词频重排 + 可选 reranker）
  → BM25 关键词补召回
  → 关联增强（same_topic 邻居加成）
  → 时间衰减
  → 归一化加权排序 + 去重 + 截断
  → 返回结果（含 doc_id / note_slug / topics 证据）
```

可选 `🤖 问 AI`：检索结果拼 context → LLM 流式生成通路答案 → `[引用编号:N]` 反查引用文档。

## 🔧 配置项

`config.json` 关键项：

| 项 | 说明 |
|---|---|
| `system_config.embed_model_path` | bge 嵌入模型路径 |
| `vault.path` | Obsidian vault 路径 |
| `local_model.model_name` | Ollama 模型名 |
| `local_model.enable_reranker` | 是否启用 bge-reranker-v2-m3 |
| `api_nodes` | 云端 LLM 节点（DashScope/Gemini/DeepSeek） |
| `prompts.system_rules_local` | RAG 防幻觉提示词 |

Obsidian 插件设置：API 地址 / 默认域 / 条数 / enableLLM / LLM 节点列表 / num_ctx / 关闭 thinking / 显示逻辑链。

## 📚 Protocol 文档

`MEMEX2.0_Protocols/` 记录 P01-P31 工程决策与坑：

- **P19-P21**：解析器/索引/检索层实现
- **P23**：Obsidian 驱动架构
- **P28**：联合 doc_id 回填（修 qdrant payload 旧 UUID 不一致）
- **P29-P30**：FastAPI + Obsidian 插件
- **P31**：清理 + LLM 移植 + 逻辑链 + 多 LLM 节点

## 🧪 测试

```bash
python -m unittest discover -s tests   # 83 用例
```

## 📝 许可

MIT
