# legacy/ — deprecated 旧单体引擎

> ⚠️ **DEPRECATED**：仅作历史参考，不在主流程调用。
> 见 [../docs-protocols/P32-deprecated_engine未移植能力.md](../docs-protocols/P32-deprecated_engine未移植能力.md) 了解未移植能力清单。

## 内容

- `memex_engine.py` — 旧单体引擎（2115 行，76 方法）。P31 后 LLM/检索/索引/意图/导出均已沉淀到 `memex/` 包，engine 从主仓库删除。此副本仅保留未移植能力的实现细节供参考。

## 不要用它

- ❌ 不要 `import memex_engine`（主流程已无依赖，`memex/` `api/` `tests/` 零 import）
- ❌ 不要尝试运行（config 路径/Qdrant 锁/已删依赖会让它跑不通）
- ✅ 从里面抄未移植能力的实现（多轮 history 摘要压缩、Tavily web 搜索、VLM 双 prompt 图像分析）

## 已被 memex/ 包替代的对应关系

详见 [P31-清理与检索图谱增强.md](../docs-protocols/P31-清理与检索图谱增强.md) §五 + [P32-deprecated_engine未移植能力.md](../docs-protocols/P32-deprecated_engine未移植能力.md)。

核心等价：
- LLM chat/stream → `memex/llm.py:LocalLLM`
- RAG → `memex/llm.py:rag_answer/rag_answer_stream`
- 检索 → `memex/search/semantic.py`
- 索引 → `memex/index/`
- 意图 → `memex/extract/intent.py`
- 导出 → `memex/export/obsidian.py`
- 守护 → `memex/daemon.py`
- 注册 → `memex/registry.py`（替代 engine 的 manifest）

## 隐私

源码已去密钥/去用户名/去 AI 署名痕迹（全量扫描敏感模式 0 命中）。路径用 `os.getcwd()`/config 读，无硬编码。
