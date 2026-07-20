# MEMEX Vault

个人知识库可视化层。本 vault 由 MEMEX2.0 引擎派生,不是主存储——主存储在 Qdrant + Archive。

## 结构
- `00_Inbox/` — 新捕获待整理
- `10_Notes/` — 你的笔记/原子化卡片
- `20_Sources/` — 从 Archive 文档派生的源笔记(每篇文档一篇 md)
- `30_Index/` — 索引页(MOC,Map of Content)
- `40_Queries/` — 保存的查询/对话

## 与引擎的关系
- vault 是**只读视图**,从 `ingested_manifest.json` + Qdrant 导出。
- 重建索引不会动 vault;vault 可随时重新生成。
- graph view 自动呈现 `[[双链]]` 和 frontmatter tags 的关系。
