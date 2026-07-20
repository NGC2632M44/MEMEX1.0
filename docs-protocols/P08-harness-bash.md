# P-harness-bash：Windows MSYS 兼容

> 来源：MEMEX2.0 会话一 | 难度：低 | 类型：harness 问题

---

## 症状

`taskkill /F /PID` 报 "Invalid argument - F:/"。

## 根因

MSYS bash 把 `/F` 当 Unix 路径转义。

## Protocol

1. taskkill 用 `//F //T //PID` 双斜杠
2. 或用绝对路径 `"/c/Windows/System32/taskkill.exe"`
3. python 输出中文用 `sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')`（默认 GBK 报错）
4. 路径用正斜杠 `C:/Users/...` 或双反斜杠

## 验收

命令执行无转义错误。
