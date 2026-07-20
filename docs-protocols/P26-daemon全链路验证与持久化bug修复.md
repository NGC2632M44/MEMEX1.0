# P26 - daemon 全链路验证与两个持久化 bug 修复

> 创建时间：2026-07-15
> 状态：✅ 完成
> 用途：记录 daemon 端到端验证过程，及验证中挖出的两个「真实环境触发、测试暴露不了」的持久化 bug 及修复
> 上一篇：[P25-回填执行与doc_id碰撞坑.md]

---

## 一、背景

P25 完成回填后，剩余高优待办是「手工验证 daemon 全链路」：拖文件进 `vault/00_Inbox/` → watchdog 监听 → 解析 → 域分类 → 四路索引 → 生成 `20_Sources` 笔记 + 双链。

本次按此验证，结果**一触即发两个 bug**——都是「单测用临时空目录暴露不了，真实环境的空/旧持久化文件才命中」的类型。修完后 daemon 端到端全绿。

---

## 二、验证过程

投递 3 个测试 md 到 `00_Inbox/`，`python -m memex.daemon --once` 处理：

| 文件 | 域分类 | 结果 |
|------|--------|------|
| daemon_test_note.md（GLP-1 胰岛素） | SCIENCE | 首次投递即被「跳过（已存在）」→ bug 1 |
| daemon_test_note2.md（尼采） | HUMANITIES | bug 1 修后入库，但 graph 节点丢 → bug 2 |
| daemon_test_note3.md（糖尿病模型） | SCIENCE | 两 bug 修后四路全绿 + graph 增量正常 |

修完后最终验证：检索「GLP-1 胰岛素信号通路」→ daemon_test_note 排第一，旧库 GLP-1 文档正常召回，意图正确路由 SCIENCE 域。

---

## 三、Bug 1：registry/jobs 空行 `json.loads` 崩

### 3.1 现象

`daemon --once` 投递测试文件，日志报：
```
backfill: daemon_test_note.md
跳过（已存在）：daemon_test_note.md   ← 但 registry.jsonl 是空的！
```

### 3.2 根因

`data/registry.jsonl` 初始内容是单个 `\n`（1 字节空行）。

`FileRegistry._find_by_hash`（去重检查）读 registry：
```python
for line in f:
    doc_data = json.loads(line)   # ← 空行抛 JSONDecodeError
```

`json.loads("")` 抛 `JSONDecodeError`，而 `JSONDecodeError` 是 **`ValueError` 的子类**。`register_inplace` 的去重逻辑：
```python
existing_doc = self._find_by_hash(file_hash)
if existing_doc:
    raise ValueError(...)
```
异常冒泡到 daemon `_process_one`：
```python
except ValueError:   # ← 把 JSONDecodeError 当成「文件已存在」静默跳过
    logger.info(f"跳过（已存在）：{...}")
    return False
```

**结果**：daemon 从来没能成功注册任何新文件，所有新文件都被当重复跳过。

### 3.3 为何测试没暴露

`test_daemon.py` 用 `tempfile.mkdtemp` 建临时 base，registry.jsonl 一开始**根本不存在**。`_find_by_hash` 开头 `if not self.registry_path.exists(): return None` 早返回，走不到读空行那步。只有真实环境「文件存在但只有空行」才命中。

### 3.4 修复

registry.py 5 处 + worker.py 3 处，所有 `for line in f: json.loads(line)` 改为：
```python
for line in f:
    line = line.strip()
    if not line:
        continue          # 跳空行
    try:
        doc_data = json.loads(line)
    except json.JSONDecodeError:
        continue          # 跳损坏行，不阻塞整个读
```

涉及方法：`_find_by_hash` / `get_document` / `list_documents` / `update_status` / `delete_document`（registry），`get_job` / `list_jobs` / `_update_job_status`（worker）。

graph.py 的 `_load` / `_remove_edges_for_doc` 本来就有空行跳过 + try，不受影响。

---

## 四、Bug 2：GraphIndex 孤立节点不持久化 + features 跨进程丢失

### 4.1 现象

bug 1 修后，daemon_test_note 成功入库（SQLite/BM25/Qdrant 都有），但：
```python
graph 总节点: 0    ← relations.jsonl 被清空了
daemon_test_note 在图里: False
```

继续投第二个文件后更严重：
```python
graph 总节点: 465 边: 0    ← 节点在，但边全没了！
```

### 4.2 根因 A：save 只写边不写节点

原 `save()`：
```python
for u, v, d in self.graph.edges(data=True):   # 只遍历边
    f.write(...)                                # 孤立节点（无边的）一个都不写
```

`_load()` 只 `add_edge`，从不 `add_node`。

后果：新文档刚 `add_document` 时还没派生出边（daemon 增量单文档场景），`save()` 啥也不写 → 进程退出节点全丢。即使有边，孤立节点也永远不落盘。

### 4.3 根因 B：_doc_features 纯内存，跨进程丢失

`_doc_features`（authors/tags/wikilinks/created_month）只存内存，`_load` 不重建。`derive_relations` 依赖它：
```python
docs = list(self._doc_features.items())   # ← 重载后是空的
for doc_a, feat_a in docs:
    for doc_b, feat_b in docs[i+1:]:      # ← 空列表，一个关系都派生不出
```

后果链：
1. daemon 进程 A：add 633 文档 + derive（same_time 全连接 107416 边）+ save（**只写边**）
2. daemon 进程 B（下次 --once）：`_load` 读回边（107416），但 `_doc_features` 空
3. B add 1 新文档，`_doc_features` 只有这 1 个
4. B `derive_relations`：先清旧 auto 关系（107416 边全清），再用只含 1 文档的 `_doc_features` 重派生 → **0 边**
5. B `save`：0 边落盘 → **边数从 107416 骤降到 0**

### 4.4 为何测试没暴露

`test_index` 的 graph 测试是**单进程**：add → derive → save → 同进程内存 features 还在。从不跨进程重载验证 features 恢复。`test_daemon` 的 backfill 测试只查 SQLite 笔记，不查 graph 节点/边数。

### 4.5 修复

**save 改为写节点行 + 边行**：
```python
for node_id, nd in self.graph.nodes(data=True):
    rec = {"_node": True, "node_id": node_id}
    rec.update(nd)                    # features 一起落盘
    f.write(json.dumps(rec) + "\n")
for u, v, d in self.graph.edges(data=True):
    e = {"source_id": u, "target_id": v, "relations": d.get("relations", {})}
    f.write(json.dumps(e) + "\n")
```

**add_document 把 features 存进节点属性**（否则 save 时 nd 里没有）：
```python
self.graph.add_node(doc.doc_id,
    node_type="doc", filename=..., domain=...,
    authors=authors, tags=tags, wikilinks=wikilinks, created_month=created_month,
)
```

**_load 末尾重建 _doc_features**：
```python
def _rebuild_features_from_nodes(self):
    if self._doc_features:
        return   # 同进程内 add 过，不覆盖
    for node_id, nd in self.graph.nodes(data=True):
        self._doc_features[node_id] = {
            "authors": set(_as_list(nd.get("authors"))),
            "tags": set(_as_list(nd.get("tags"))),
            "wikilinks": set(_as_list(nd.get("wikilinks"))),
            "created_month": nd.get("created_month"),
        }
```
`_load` 末尾调用。`_remove_edges_for_doc` 同步跳该 doc 的节点行。

### 4.6 验证

- 重载后 `_doc_features` 数 = 节点数 = 467，`created_month` 正确恢复为 `2026-07`
- 第三个文件跨进程增量入库：节点 466→467，边 107880→108345（新文档 same_time 连全部 465 旧文档），旧节点全在
- daemon_test_note3 邻居数 465（与所有旧文档 same_time 连接）

---

## 五、修复后数据状态

| 索引 | 值 |
|------|-----|
| Qdrant 三 collection 总点 | 59631（SCIENCE 25464 + HUMANITIES 15188 + NOTEBOOK 18979）|
| SQLite documents | 466（463 旧 + 3 测试，测试文件已删但索引保留）|
| SQLite chunks | 59631 |
| BM25 chunks | 42409 |
| Graph nodes | 467 |
| Graph edges | 108345（same_time，新格式含节点行）|
| relations.jsonl 行 | 108812（467 节点行 + 108345 边行）|
| registry.jsonl | 3 条（3 个测试文档）|

48 测试全绿，无回归。

---

## 六、经验教训（关键）

### 6.1 空文件/空行的 json.loads 是地雷

`jsonl` 约定每行一条 JSON，但**初始文件常有单个 `\n` 或空行**。任何 `for line in f: json.loads(line)` 必须先 `line.strip()` + 跳空行 + try/except。这是 jsonl 读写的铁律，违反即崩。

且 `JSONDecodeError` 是 `ValueError` 子类——若上游用 `except ValueError` 捕「已存在」，会把解析错当业务异常吞掉，**最难排查**。业务异常应尽量用专用异常类或更精确的判断，别依赖 ValueError。

### 6.2 纯内存状态不能依赖跨进程存活

`_doc_features` 这类「派生用的中间状态」只存内存，重载就丢。要么：
- 持久化进节点属性（本次做法），重载时重建
- 或 derive 时直接从主数据（SQLite/源文件）重算，不存中间态

NetworkX 图的孤立节点也要显式 save（只遍历 `edges` 会漏）。

### 6.3 测试隔离反成盲区

临时目录里持久化文件**一开始不存在**，走的是 `if not exists: return None/[]` 早返回分支，**碰不到「文件存在但内容异常」的路径**。真实环境的旧/空文件才暴露。

对策：测试应补「文件存在但为空/损坏」的用例。本次未补（属可选改进），靠手工验证兜底。

### 6.4 跨进程增量是真实场景，单进程测试覆盖不到

daemon 每次 `--once` 是独立进程，`_load` → add → derive → save 跨进程。单进程测试的 save→load 不算真跨进程（同进程内存还在）。GraphIndex 的 features 丢失正是这种盲区。daemon 类的持久化测试应模拟「进程 A 存、进程 B 读」。

---

## 七、待办更新（相对 P25 §4.2）

### 7.1 已完成（本次）

- ~~手工验证 daemon 全链路~~ ✅（3 个测试文件端到端，四路索引+笔记+graph 全绿）
- ~~registry/worker 空行 json.loads 崩~~ ✅ 修复
- ~~GraphIndex 孤立节点+features 跨进程丢失~~ ✅ 修复

### 7.2 下次接手（可选）

1. **清 Qdrant 跨域重复点**（P25 §3）：170 个 source_path 跨多 collection，Nietzsche 一文档 28346 点。低优，向量检索不受影响。
2. **补「空/损坏持久化文件」测试用例**（P26 §6.3）：防 registry/graph 空 jsonl 回归。
3. **接 LLM 回答**（移植 `retrieve_and_chat`）—— 用户暂选纯规则。
4. PDF 表格 / OCR / ASR / FastAPI（Phase 5）。

---

## 八、相关 Protocol

- [P25-回填执行与doc_id碰撞坑.md]：回填执行 + doc_id 跨域碰撞（本次验证的前提）
- [P23-Obsidian驱动架构.md]：daemon 架构设计（bug 所在模块）
- [P20-索引层实现.md]：GraphIndex 原始设计（save/load 改动）
- [P08-harness-bash.md]：Windows 编码坑（同属「真实环境才暴露」类）
- [P09-进程残留.md]：qdrant `.lock` 清理（每次 daemon 前手动清，VectorIndex 自动清）

---

*本 Protocol 记录 daemon 全链路验证中两个持久化 bug 的根因与修复，及「测试隔离成盲区」的教训，供下次维护 daemon/索引层时复用。*
