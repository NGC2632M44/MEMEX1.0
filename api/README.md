# api/ — MEMEX2.0 FastAPI REST API（Phase 5a）

只读为主的 HTTP 接口，暴露知识库检索 / 文档元数据 / 关联图 / 统计，复用 `memex/` 包
现有组件，不重写检索逻辑。唯一写端点 `/backfill` 复用 daemon 单线程逻辑。

**不接 LLM**（本机 Ollama 离线、Gemini 连不通；LLM 移植留待网络就绪）。

## 启动

```bash
pip install fastapi uvicorn[standard]          # 已加 requirements.txt
python -m api                                   # uvicorn 后台，127.0.0.1:8787
# 或
uvicorn api.app:app --host 127.0.0.1 --port 8787 --reload
```

VectorIndex（bge ~200MB）惰性加载：首个 `/search` 请求触发，约 5s。`/health` 在
vi 就绪前 `vector_ready=false`。元数据/统计/文档端点不需 vi，启动即用。

## 端点

| 方法 | 路径 | 参数 | 说明 |
|------|------|------|------|
| GET | `/health` | - | 健康检查 + 组件就绪状态 |
| GET | `/stats` | - | 文档状态分布 / 各 collection 点数 / graph 节点边 / BM25 chunk 数 |
| GET | `/search` | `q`（必填）`domain`?`top`? | 混合检索主入口（语义+BM25+关联） |
| GET | `/documents` | `status`?`file_type`?`domain`?`limit`? | 文档列表过滤（SQLite） |
| GET | `/documents/by-filename` | `q`（必填）`limit`? | 文件名模糊检索 |
| GET | `/documents/{doc_id}` | - | 单文档元数据 |
| GET | `/documents/{doc_id}/related` | `limit`? | 关联文档（同主题/作者/时间） |
| POST | `/backfill` | - | 触发一次 daemon backfill（扫 00_Inbox） |

`/search` 返回：`{query, intent, stats, results:[{doc_id,chunk_id,source_file,score,domain,content,page}]}`

## curl 示例

```bash
curl 'http://127.0.0.1:8787/health'
curl 'http://127.0.0.1:8787/stats'
curl 'http://127.0.0.1:8787/search?q=GLP-1%20胰岛素信号通路&top=5'
curl 'http://127.0.0.1:8787/search?q=Nietzsche%20Zarathustra&domain=HYBRID&top=8'
curl 'http://127.0.0.1:8787/documents?domain=SCIENCE&limit=10'
curl 'http://127.0.0.1:8787/documents/by-filename?q=Nietzsche'
curl 'http://127.0.0.1:8787/documents/<doc_id>/related'
curl -X POST 'http://127.0.0.1:8787/backfill'
```

## 注意

- **Qdrant 本地模式不支持并发写**（P24 §4.2）：`/backfill` 与常驻 daemon 同时跑会抢
  `qdrant_storage/.lock`，勿并发。API 其余端点只读，可并发。
- **VectorIndex 惰性**：首 `/search` 约 5s 加载 bge，后续请求秒级。
- 测试：`python tests/test_api.py`（TestClient，临时库隔离，不碰现库）。

## 与主项目的关系

- 复用 `memex/cli.py:_build_components` 模式构造组件
- 复用 `memex/search/{hybrid,exact,relation,semantic}.py` 检索层
- 复用 `memex/index/{metadata,keyword,graph,vector}.py` 索引层
- 复用 `memex/daemon.py:VaultWatcher.backfill` 写逻辑
- 不改动 `memex/` 任何代码，纯新增 `api/` 包

## 相关 Protocol

- P29-FastAPI_REST_API（本模块设计与决策）
- P24-经验沉淀与工程交接手册（组件构造模式 / Qdrant 并发约束 / 惰性 bge）
