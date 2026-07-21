# P32 - deprecated：memex_engine.py 未移植能力清单

> 创建：2026-07-21
> 状态：deprecated（仅作历史参考，不在主流程调用）
> 用途：记录 `memex_engine.py`（旧单体引擎，2115 行，已从主仓库删除）中**未移植到 `memex/` 包**的能力，供未来需要时参考。完整源码见 `legacy/memex_engine.py`（deprecated 副本）。

---

## 背景

P31 把 `memex_engine.py` 的 LLM 能力提炼到 `memex/llm.py`，检索/索引/意图/导出早已沉淀到 `memex/` 包。engine 删除前确认 `memex/` `api/` `tests/` 零 import 依赖（仅注释/docstring 提及「移植自」）。

engine 共 76 个方法，其中**已被 `memex/` 等价覆盖**的 27 项核心能力（检索/索引/LLM/意图/导出/解析/切分）见 P31 §五「改动文件清单」。本文档只记录**未移植**的部分。

---

## 未移植能力清单

### 1. 多轮对话历史（`_compose_history_messages` 系列）

engine 维护 `self.history`（多轮对话记忆），含：

| 方法 | 行号 | 功能 | memex/ 等价 |
|------|------|------|------|
| `_compose_history_messages` | 1391 | 把 history 组装成 LLM messages | ❌ 无 |
| `clear_history` / `set_history` / `get_serializable_history` | 1334-1358 | 历史管理 | ❌ 无 |
| `_estimate_token_count` / `_estimate_history_memory` | 1358-1376 | token/内存估算 | ❌ 无 |
| `_build_history_summary` | 1376 | 旧消息摘要压缩（防 context 爆炸） | ❌ 无 |

**现状**：`api/app.py` 的 `/answer` 是**单轮**——每次请求独立检索+生成，无对话记忆。config 有 `local_model.history_limit:8` / `recent_turn_window:6` / `max_history_messages:120` / `history_summary_chars:2400`，但 `memex/llm.py` 不读这些。

**移植必要性**：中。用户当前每次搜是独立查询（通路问答），但若要做「追问上一条结果」「基于刚才的 GLP-1 答案展开胰岛素抵抗」就需要多轮。移植时建议在 `/answer` 加 `session_id` + 服务端 history 存储（不塞 client），复用 engine 的摘要压缩策略。

### 2. Web 联网搜索（`_web_search` / Tavily 集成）

| 方法 | 行号 | 功能 | memex/ 等价 |
|------|------|------|------|
| `_init_tavily` | 545 | 初始化 TavilyClient | ❌ 无 |
| `_web_search` | 564 | 调 Tavily 搜索，结果标注 [Web] | ❌ 无 |
| `toggle_web_search` | 492 | 开关联网 | ❌ 无 |

**现状**：config `web_search.enabled:false`，未启用。`memex/llm.py` 无 web 路径。engine 的 `_query_llm_stream` 在 `web_search_enabled` 时给 system_rules 追加「联网搜索已启用，[Web] 条目来自互联网」指令。

**移植必要性**：低-中。知识库已 636 文档覆盖主要场景，联网是补充。若做，加 `memex/llm.py:WebSearch` 类 + `/answer` 支持 `web:true` 参数，结果混入 context_blocks。需 Tavily API key（环境变量 `TAVILY_API_KEY`）。

### 3. VLM 图像分析（`_analyze_image` 系列）

| 方法 | 行号 | 功能 | memex/ 等价 |
|------|------|------|------|
| `_extract_media` | 796 | 从文件抽图 | ❌ 无 |
| `_analyze_image` | 818 | 调 qwen-omni VLM 分析图（科研/文哲两套 prompt） | ❌ 无 |
| `_summarize_embedded_images` | 852 | 批量图摘要 | ❌ 无 |
| `_append_image_context` | 955 | 图描述拼回全文 | ❌ 无 |

**现状**：config `parsers.image.enabled:false` + `local_model.max_visual_summaries:0`，未启用。engine 用 qwen3.5-omni-plus（DashScope）做 VLM，config 的 `prompts.image_science` / `prompts.image_humanities` 两套 prompt 已就绪但 `memex/` 无调用方。

**移植必要性**：低。属 Phase 5 多模态剩余。移植需：① `memex/parsers/image.py`（现无此文件，`parsers/` 只有 pdf/docx/epub/markdown/text/code）② `memex/llm.py` 加 `VisionLLM` 类（调 DashScope multimodal API）③ `_analyze_image` 的双 prompt 分支（科研提取参数/文哲提取构图）④ 入库时 image.enabled 开启才抽图。依赖 qwen-omni 额度。

### 4. 模型路由（`auto_route_model` / `smart_switch_api`）

| 方法 | 行号 | 功能 | memex/ 等价 |
|------|------|------|------|
| `auto_route_model` | 495 | 按查询/context_type 路由模型 | ❌ 无（插件 settings 手动切节点） |
| `smart_switch_api` | 533 | 智能切（含回退逻辑） | ❌ 无 |
| `switch_api` / `disable_external_api` / `get_active_mode` | 465-488 | 节点切换 | ❌ 无 |

**现状**：P31 在插件 settings.ts 加了 `llmNodes` 多节点 + `currentLLMNodeId` 下拉**手动**切换，`/answer` 传当前节点覆盖。engine 是**自动**按 query 类型路由（如视觉任务→qwen-omni、文本→local）。

**移植必要性**：低。手动切已够用，自动路由是锦上添花。若做，把 `auto_route_model` 的路由表（context_type→node）迁到 `memex/llm.py`，`/answer` 自动选节点（用户不传 llm 时）。

### 5. 运行时统计（`get_runtime_stats`）

| 方法 | 行号 | 功能 | memex/ 等价 |
|------|------|------|------|
| `get_runtime_stats` | 1412 | 返回 retrieved_sources/context_chars/历史长度等 | 部分（`/stats` 端点有文档/向量规模，无 runtime） |

**移植必要性**：低。调试用，非用户功能。若做，加 `GET /runtime-stats` 端点。

### 6. Manifest 文件清单（`_load_manifest` / `_save_manifest` 系列）

| 方法 | 行号 | 功能 | memex/ 等价 |
|------|------|------|------|
| `_load_manifest` / `_save_manifest` / `_build_manifest_key` / `_build_file_record` / `_is_same_version` | 333-391 | 文件级 manifest（去重/版本判断） | ❌ 无（`memex/registry.py` 用 SQLite+JSONL 替代） |

**现状**：`memex/registry.py:FileRegistry` 用 `data/registry.jsonl` + `data/memex.db` 替代了 engine 的 manifest 机制，功能等价（注册/去重/状态）。manifest 是旧实现，**不需要移植**——registry 已是更好的方案。

**移植必要性**：无。registry.py 已覆盖。

### 7. Reranker 初始化（`_init_reranker`）

| 方法 | 行号 | 功能 | memex/ 等价 |
|------|------|------|------|
| `_init_reranker` | 298 | 加载 bge-reranker-v2-m3 CrossEncoder | ✅ `memex/search/semantic.py:_rerank`（已移植，但 reranker 实例由外部注入） |

**现状**：`memex/search/semantic.py` 的 `SemanticSearch.__init__` 接受 `reranker` 参数（外部注入），但不自己初始化。engine 自己 `_init_reranker` 加载模型。

**移植必要性**：无（已等价，注入式更灵活）。

---

## 移植优先级总览

| 能力 | 必要性 | 依赖 | 建议 |
|------|--------|------|------|
| 多轮对话历史 | 中 | session 存储 | 未来加 `/answer` 多轮时移植 |
| Web 搜索 | 低-中 | Tavily key + 网络 | 联网 RAG 时移植 |
| VLM 图像分析 | 低 | qwen-omni 额度 | Phase 5 多模态时移植 |
| 模型自动路由 | 低 | 无 | 手动切够用，锦上添花 |
| runtime stats | 低 | 无 | 调试用，非必需 |
| manifest | 无 | — | registry.py 已替代 |
| reranker init | 无 | — | 注入式已等价 |

---

## legacy/memex_engine.py 使用须知

`legacy/memex_engine.py` 是 deprecated 副本，**仅作参考**：

- ❌ 不要 import 它（主流程已无依赖）
- ❌ 不要用它跑（config 路径/Qdrant 锁/已删的依赖如 ui_main 会让它跑不通）
- ✅ 从里面抄未移植能力的实现细节（多轮 history 摘要、Tavily 集成、VLM 双 prompt）
- ✅ 对照 `memex/llm.py` 确认等价性

源码已去密钥/去 AI 署名痕迹（全量扫描敏感模式 0 命中），路径用 `os.getcwd()`/config 读，无硬编码用户名。

---

## 相关 Protocol

- [P31-清理与检索图谱增强.md]：engine 删除 + memex/llm.py 移植记录
- [P29-FastAPI_REST_API.md]：/answer SSE 端点（单轮）
- [P24-经验沉淀与工程交接手册.md]：旧引擎时代的能力全景
