# P-vault 导出：Obsidian 兼容

> 来源：MEMEX2.0 会话一 | 难度：低

---

## 症状

双链断、孤立点、graph 无颜色。

## Protocol

1. 文件名 `slugify`：去括号内容、去 z-library 标记、去 hash 段、去 `_N` 副本后缀、限 80 字符
2. 同 slug 碰撞加 `-N` 后缀
3. 笔记间双链：抽关键词（词频/TF-IDF，去停用词）→ 建倒排 → 共享 ≥1 关键词的双链；孤立的 fallback 连域内最大篇，再 fallback 跨域
4. frontmatter 加 `tags: [domain, domain_cn]` + `color` 字段
5. graph 颜色组：query 用 `path:"20_Sources/科学文献"`，color 用 `{"a":1,"rgb":十进制}`（不是 `#hex` 字符串）
6. graph.json 不可靠 → 删 workspace.json 重初始化，或 UI 手动加颜色组（最稳）

## 验收

- 无断链
- 双链覆盖 ≥80%
- graph 四色分组可见

## 注意

Obsidian graph.json 只在首次打开读，之后锁在 workspace.json。
