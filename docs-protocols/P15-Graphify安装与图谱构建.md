# P-Graphify 安装与知识图谱构建

> 来源：MEMEX2.0 会话二 | 难度：低

---

## 目标

用 Graphify 将代码库转为可查询的知识图谱，减少后续对话中的 token 消耗（不需要反复读文件，查图谱即可）。

## 安装 Protocol

### 前置条件

- Python 3.10+
- pipx（推荐）或 uv
- 推荐：有 Gemini API key 用于文档语义提取（可选，代码 AST 提取不需要）

### 安装步骤

```bash
# 1. 安装 graphifyy（PyPI 包名双 y）
pipx install graphifyy

# 2. 注册为 Claude Code skill
graphify install

# 3. 验证
graphify --version
```

### 为项目建图谱

```bash
# 在项目根目录执行
cd <project_dir>
graphify .                    # 全量
graphify . --update           # 增量更新（仅变更文件）
graphify . --no-viz           # 跳过可视化
graphify . --obsidian         # 同时导出 Obsidian vault
```

### Gemini 语义提取（可选）

```bash
# 注入 Gemini 依赖到 pipx 环境
pipx inject graphifyy openai tiktoken

# 设置环境变量后运行
GEMINI_API_KEY="your-key" graphify .
```

> **注意**：代码文件用 tree-sitter AST 解析，完全本地、无需 LLM、无 token 消耗。只有文档/PDF/图片才需要语义提取。

## 关键输出

```
graphify-out/
├── graph.html       — 交互式图谱，浏览器打开
├── GRAPH_REPORT.md  — 审计报告（关键概念、意外关联、建议问题）
├── graph.json       — 完整图谱数据，后续查询用
└── cost.json        — 累计 token 消耗记录
```

## 查询（已有图谱时）

```bash
graphify query "问题"         # BFS 遍历
graphify query "问题" --dfs   # DFS 深度追踪
graphify query "问题" --budget 1500  # 限制回答 token 数
graphify path "A" "B"         # 两点间最短路径
graphify explain "某概念"      # 解释某节点及邻居
```

## MEMEX2.0 注意事项

1. **缩小范围**：Archive/InBox 是原始藏书（1400+ 文件），不是代码。建图谱时排除，只处理 root 级代码 + 文档
2. **编码问题**：Windows 下 `PYTHONIOENCODING=utf-8` 必须设置，否则中文文件名 GBK 编码崩溃
3. **pipx 解释器路径**：`pipx environment --value PIPX_LOCAL_VENVS` 找到 venv，Python 在 `venvs/graphifyy/Scripts/python.exe`
4. **config.json 等非代码 JSON**：AST 提取会产生 0 nodes 警告，正常现象

## 省 token 的原理

```
传统方式：用户提问 → Claude 读 20 个文件 → 理解 → 回答（每次消耗大量 token）
Graphify：用户提问 → 查 graph.json（几百 token）→ 精准读 1-2 个文件 → 回答
```

- 代码 AST 提取一次建好，后续查询不消耗 token
- `graphify query` 返回子图，比读全文件小 10-50 倍
- 跨文件关系（调用/导入/继承）一目了然，不用 grep

## 验收

- `graphify --version` 输出 0.9.14+
- `graphify install` 成功注册 skill
- `graph.json` 生成且包含 nodes/edges
- `graphify query` 能回答问题

## 首次构建结果 (2026-07-13)

| 指标 | 数值 |
|------|------|
| 输入文件 | 42 (30 代码 + 12 文档) |
| 节点数 | 346 |
| 边数 | 695 |
| 社区数 | 39 |
| Token 消耗 | 58,971 in / 1,295 out |
| EXTRACTED 比例 | 99% |
| INFERRED 比例 | 1% |

### God Nodes

1. `MemexEngine` — 85 edges (核心引擎)
2. `MemexMainWindow` — 54 edges (GUI 主窗口)
3. `EngineWorker` — 18 edges (后台工作线程)
4. `ConversationStore` — 10 edges
5. `main()` — 9 edges

### 社区分布

| 社区 | 名称 | 节点数 | 内聚度 |
|------|------|--------|--------|
| C0 | Desktop GUI Framework | 72 | 0.06 |
| C1 | Core Engine Orchestrator | 28 | 0.12 |
| C2 | Export & Configuration | 23 | 0.10 |
| C3 | Query & Intent Pipeline | 16 | 0.18 |
| C4 | Indexing & Classification | 14 | - |
| C5 | UI Worker Threads | 14 | - |
| C6-C13 | 各类 Downloader | 10-14 | 0.31-0.64 |
| C14 | UI Components | 10 | 0.22 |

### 健康检查

- 165 dangling-endpoint edges (正常：跨文件引用目标未被提取)
- 0 self-loop, 0 collapsed edges
- 13 edges 缺少 source_file 字段 (来自语义提取的超边)

### 关键发现

- `MemexEngine` 是最高介数中心性节点 (0.278)，连接 13 个社区
- `MemexMainWindow` 是第二桥梁 (0.157)
- 无 import cycles
- LightRAG 和 RAGFlow README 是孤立节点 (符合预期，是参考文档)

## 后续使用

```bash
# 增量更新（修改代码后）
graphify . --update

# 查询
graphify query "检索管线怎么工作"
graphify path "MemexEngine" "EngineWorker"
graphify explain "MemexEngine"
```
