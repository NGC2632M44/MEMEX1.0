# P-epub 回退：zipfile 解析兜底

> 来源：MEMEX2.0 会话二 | 难度：中

---

## 症状

某些 epub 用 fitz 解析卡死或失败（如复杂 CSS 的 Nietzsche 全集）。

## 诊断

fitz 的 epub 解析对某些 HTML 结构支持不佳；epub 本质是 zip 包，内含 xhtml/html。

## Protocol

1. 新增 `_load_epub_with_zipfile()` 方法
2. 用 zipfile 直接读取 epub 内的 HTML/XHTML 文件
3. 用正则去标签：`<script>`, `<style>`, `<[^>]+>`
4. 用 `html.unescape()` 处理实体字符
5. 在 `_load_documents()` 中，fitz 失败后自动调用 zipfile 回退

## 验收

Jowett epub 成功解析 15 块 / 54万字符。

## 改动位置

memex_engine.py `_load_epub_with_zipfile()` 新方法 + `_load_documents()` 回退调用。

## 依赖

标准库 `zipfile` + `html`，无需额外安装。
