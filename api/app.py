"""
MEMEX2.0 FastAPI REST API（Phase 5a）

只读为主的 HTTP 接口，暴露知识库检索 / 文档元数据 / 关联图 / 统计，
复用 memex/ 包现有组件（HybridSearch / MetadataIndex / GraphIndex / VectorIndex /
ExactSearch / RelationSearch），不重写检索逻辑。唯一写端点 /backfill 复用
daemon.VaultWatcher.backfill（单线程，勿与常驻 daemon 同时跑，会抢 qdrant 锁）。

不接 LLM（本机 Ollama 离线、Gemini 连不通；config 4 节点仅 DeepSeek 可达）。
LLM 移植留待网络/密钥就绪后再做。

注：P31 已验证本机 Ollama 可用（qwen3:8b-q4_K_M），新增 memex/llm.py + /answer 端点。

启动：
    python -m api                          # uvicorn 后台
    uvicorn api.app:app --host 127.0.0.1 --port 8787 --reload
"""

from __future__ import annotations

import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

# 路径解析：python -m api 时 __file__ 在 api/ 下，项目根是上一级
_MODULE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = _MODULE_DIR.parent if _MODULE_DIR.name == "api" else _MODULE_DIR
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from memex.index.metadata import MetadataIndex
from memex.index.keyword import KeywordIndex
from memex.index.graph import GraphIndex
from memex.index.vector import VectorIndex, COLLECTIONS
from memex.search import SemanticSearch, ExactSearch, RelationSearch, HybridSearch
from memex.export.obsidian import slugify
from memex.llm import LocalLLM, rag_answer_stream


# ── 组件状态：startup 构造轻量索引 + 检索层，VectorIndex 惰性 ──────────
_STATE: dict = {}


def _load_config() -> dict:
    cfg_path = PROJECT_ROOT / "config.json"
    with open(cfg_path, "r", encoding="utf-8") as f:
        return json.load(f)


def _resolve_doc_id(r, mi: MetadataIndex) -> str:
    """把 SearchResult 的 doc_id 对齐到 SQLite 联合键 doc_id。

    背景（P30 §6 / P31 §2.1）：qdrant payload metadata.doc_id 是旧引擎写入的
    UUID v4（如 659931b8-...），与 P28 联合 doc_id 回填后的 SQLite documents.doc_id
    （d8fdb168-...，由 source_path+chunk_hash 派生）不一致，导致 /documents/{doc_id}
    404、/query-note 的 [[slug]]/📄原文 链接缺失。

    本函数在 API 层兜底（memex/ 零改动）：
    1. 若 r.doc_id 在 SQLite 命中且 filename 匹配 → 直接用
    2. 否则用 source_file basename 反查 SQLite → 取 doc_id
    3. 都失败回退原 r.doc_id（可能为空，但不撒谎）
    """
    src = r.source_file or ""
    raw_doc_id = r.doc_id or ""
    # 快路径：payload doc_id 直接命中 SQLite 且 filename 对得上
    if raw_doc_id:
        meta = mi.get_document(raw_doc_id)
        if meta and src and src == meta.get("filename"):
            return raw_doc_id
    # 慢路径：按 source_file basename 反查
    if src:
        import os as _os
        basename = _os.path.basename(src)
        rows = mi.search_by_filename(basename, limit=5)
        for row in rows:
            if row.get("filename") == basename:
                return row.get("doc_id") or raw_doc_id
    return raw_doc_id


def _query_term_hits(query: str, content: str, limit: int = 8) -> list:
    """查询词在内容片段中的命中（逻辑链「为何相关」证据）。

    返回去重后的命中词列表（如 ['GLP', '胰岛素', 'GLP1R']）。
    比 same_topic 邻居更通用：same_topic 边可能为 0（某文档无同主题邻居），
    但查询词命中一定有（否则不会被检索召回）。
    """
    import re as _re
    if not query or not content:
        return []
    # ascii 3+ 字符词 + CJK 2+ 字符整段
    q_lower = query.lower()
    c_lower = (content or "").lower()
    ascii_terms = _re.findall(r"[a-z0-9_\-]{3,}", q_lower)
    cjk_terms = _re.findall(r"[一-鿿]{2,}", query)
    seen, hits = set(), []
    for term in ascii_terms + cjk_terms:
        if term in seen:
            continue
        if term in c_lower:
            seen.add(term)
            hits.append(term)
        if len(hits) >= limit:
            break
    return hits


def _ensure_vector_index():
    """惰性构造 VectorIndex（首次 /search 时加载 bge ~200MB ~5s）。

    与 daemon 的惰性 bge 策略一致（P24 §4.5）：服务进程长期跑，但首请求才付加载成本。
    """
    if _STATE.get("vi") is None:
        cfg = _STATE["config"]
        _STATE["vi"] = VectorIndex(cfg)
        _STATE["semantic"] = SemanticSearch(_STATE["vi"], cfg)
        _STATE["hybrid"].semantic = _STATE["semantic"]
    return _STATE["vi"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = _load_config()
    _STATE["config"] = cfg
    _STATE["mi"] = MetadataIndex(cfg)
    _STATE["ki"] = KeywordIndex(cfg)
    _STATE["gi"] = GraphIndex(cfg)
    # HybridSearch 持有 semantic 引用；vi 惰性，先建一个占位 semantic（vi=None 会出错，
    # 故 hybrid 在首个 /search 时通过 _ensure_vector_index 重建 semantic）
    _STATE["semantic"] = None
    _STATE["hybrid"] = HybridSearch(None, ExactSearch(_STATE["mi"], cfg),
                                    RelationSearch(_STATE["gi"], _STATE["mi"], cfg),
                                    config=cfg)
    _STATE["hybrid"].attach_keyword_index(_STATE["ki"])
    _STATE["exact"] = _STATE["hybrid"].exact
    _STATE["relation"] = _STATE["hybrid"].relation
    # LocalLLM 惰性（首 /answer 时构造 + 探活）
    _STATE["llm"] = None
    try:
        yield
    finally:
        vi = _STATE.get("vi")
        if vi is not None:
            try:
                vi.close()
            except Exception:
                pass
        mi = _STATE.get("mi")
        if mi is not None:
            try:
                mi.close()
            except Exception:
                pass


app = FastAPI(
    title="MEMEX2.0 API",
    description="多模态知识库检索 REST API（只读为主 + backfill 触发）",
    version="0.1.0",
    lifespan=lifespan,
)

# CORS：方便后续 Web UI 跨域调用（同源 localhost 也无害）
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
def health():
    """健康检查 + 组件就绪状态。vi 未加载时 vector_ready=False。"""
    return {
        "status": "ok",
        "vector_ready": _STATE.get("vi") is not None,
        "components": {
            "metadata": _STATE.get("mi") is not None,
            "keyword": _STATE.get("ki") is not None,
            "graph": _STATE.get("gi") is not None,
        },
    }


@app.get("/stats")
def stats():
    """知识库规模概览：SQLite 文档/状态分布、各 collection 点数、graph 节点/边、BM25 chunk 数。"""
    mi: MetadataIndex = _STATE["mi"]
    ki: KeywordIndex = _STATE["ki"]
    gi: GraphIndex = _STATE["gi"]
    cfg = _STATE["config"]

    # qdrant 点数：vi 未加载时用独立 QdrantClient 临时连（不加载 bge）
    qdrant_counts = {}
    try:
        from qdrant_client import QdrantClient
        lock = os.path.join(cfg.get("system_config", {}).get(
            "base_workspace", str(PROJECT_ROOT)), "qdrant_storage", ".lock")
        if os.path.exists(lock):
            try:
                os.remove(lock)
            except OSError:
                pass
        db_path = os.path.join(cfg.get("system_config", {}).get(
            "base_workspace", str(PROJECT_ROOT)), "qdrant_storage")
        client = QdrantClient(path=db_path)
        for coll in COLLECTIONS:
            try:
                info = client.get_collection(coll)
                qdrant_counts[coll] = info.points_count or 0
            except Exception:
                qdrant_counts[coll] = 0
        client.close()
    except Exception as exc:
        qdrant_counts = {"error": str(exc)}

    return {
        "documents_by_status": mi.count_by_status(),
        "bm25_chunks": ki.n_docs,
        "graph_nodes": gi.node_count(),
        "graph_edges": gi.edge_count(),
        "qdrant_points": qdrant_counts,
    }


@app.get("/search")
def search(q: str = Query(..., description="查询文本"),
           domain: Optional[str] = Query(None, description="SCIENCE/HUMANITIES/NOTEBOOK/HYBRID"),
           top: int = Query(20, ge=1, le=100)):
    """混合检索主入口。首次调用会惰性加载 bge（~5s）。"""
    if _STATE.get("hybrid") is None or _STATE["hybrid"].semantic is None:
        _ensure_vector_index()
    hybrid: HybridSearch = _STATE["hybrid"]
    mi: MetadataIndex = _STATE["mi"]
    gi: GraphIndex = _STATE["gi"]
    results, stats_info = hybrid.search(q, target_domain=domain, top_k=top)
    # 对齐 doc_id + 取 same_topic 关键词证据（逻辑链用）
    enriched = []
    for r in results:
        did = _resolve_doc_id(r, mi)
        r.doc_id = did
        enriched.append({
            "doc_id": did,
            "chunk_id": r.chunk_id,
            "source_file": r.source_file,
            "score": round(r.score, 4),
            "domain": r.metadata.get("domain", ""),
            "content": (r.content or "")[:500],
            "page": r.metadata.get("page"),
            "note_slug": slugify(r.source_file or ""),
            "topics": _query_term_hits(q, r.content or ""),
        })
    return {
        "query": q,
        "intent": stats_info.get("intent", {}),
        "stats": {
            "semantic": stats_info.get("semantic", 0),
            "keyword": stats_info.get("keyword", 0),
            "relation_boost": stats_info.get("relation_boost", 0),
            "final": stats_info.get("final", 0),
        },
        "results": enriched,
    }


@app.get("/graph")
def graph(domain: Optional[str] = None,
          edge_types: Optional[str] = Query(None,
              description="逗号分隔的关系类型，默认 same_topic；用 * 表示全部")):
    """文档库知识图谱（节点=doc_id，边=关系）。

    数据来自 GraphIndex（networkx，636 节点）+ relations.jsonl
    （same_time + same_topic，后者由 tools/rebuild_topic_edges.py 建于 P31）。

    用于插件 graph-view.html 可视化：?focus=<doc_id> 聚焦单节点，
    ?highlight=<id1,id2> 多节点高亮逻辑链。
    """
    gi: GraphIndex = _STATE["gi"]
    mi: MetadataIndex = _STATE["mi"]

    # 默认只取 same_topic（same_time 201930 条噪声大，可视化不友好）
    if edge_types and edge_types.strip() == "*":
        rel_filter = None
    else:
        types = set(t.strip() for t in (edge_types or "same_topic").split(",") if t.strip())
        rel_filter = types

    nodes = []
    edges = []
    seen_node_ids = set()
    import networkx as _nx
    with gi._lock:
        for node_id, nd in gi.graph.nodes(data=True):
            if nd.get("node_type") != "doc":
                continue
            if domain and nd.get("domain") != domain:
                continue
            filename = nd.get("filename") or ""
            nodes.append({
                "id": node_id,
                "label": slugify(filename) or node_id[:8],
                "source_file": filename,
                "domain": nd.get("domain") or "",
                "file_type": nd.get("file_type") or "",
                "degree": int(_nx.degree(gi.graph, node_id)),
            })
            seen_node_ids.add(node_id)

        for u, v, d in gi.graph.edges(data=True):
            rels = d.get("relations", {})
            for rtype, rdata in rels.items():
                if rel_filter and rtype not in rel_filter:
                    continue
                if u not in seen_node_ids or v not in seen_node_ids:
                    continue
                edges.append({
                    "source": u, "target": v,
                    "type": rtype,
                    "strength": rdata.get("strength", 0.5),
                    "evidence": rdata.get("evidence", ""),
                })

    # 节点 raw_store_path（给 graph-view 的「📄 打开原文件」按钮）
    raw_paths = {}
    if nodes:
        ids = [n["id"] for n in nodes]
        placeholders = ",".join("?" for _ in ids)
        with mi._lock:
            rows = mi.conn.execute(
                f"SELECT doc_id, raw_store_path FROM documents WHERE doc_id IN ({placeholders})",
                ids,
            ).fetchall()
        raw_paths = {r["doc_id"]: r["raw_store_path"] for r in rows}
    for n in nodes:
        n["raw_store_path"] = raw_paths.get(n["id"], "")

    return {
        "nodes": nodes,
        "edges": edges,
        "stats": {
            "node_count": len(nodes),
            "edge_count": len(edges),
            "edge_types": list({e["type"] for e in edges}),
        },
    }


@app.get("/documents")
def list_documents(status: Optional[str] = None,
                   file_type: Optional[str] = None,
                   domain: Optional[str] = None,
                   limit: int = Query(100, ge=1, le=500)):
    """文档列表过滤（走 SQLite，毫秒级）。"""
    mi: MetadataIndex = _STATE["mi"]
    return mi.list_documents(status=status, file_type=file_type,
                             domain=domain, limit=limit)


@app.get("/documents/by-filename")
def documents_by_filename(q: str = Query(..., description="文件名关键词"),
                          limit: int = Query(50, ge=1, le=200)):
    """按文件名模糊检索（LIKE）。注意路由顺序：在 /documents/{doc_id} 之前定义。"""
    exact: ExactSearch = _STATE["exact"]
    return exact.by_filename(q, limit=limit)


@app.get("/documents/{doc_id}")
def get_document(doc_id: str):
    """单文档元数据。"""
    mi: MetadataIndex = _STATE["mi"]
    doc = mi.get_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail=f"文档不存在：{doc_id}")
    return doc


@app.get("/documents/{doc_id}/related")
def related_documents(doc_id: str, limit: int = Query(20, ge=1, le=100)):
    """关联文档（同主题/同作者/同时间，走关系图）。"""
    mi: MetadataIndex = _STATE["mi"]
    if not mi.get_document(doc_id):
        raise HTTPException(status_code=404, detail=f"文档不存在：{doc_id}")
    relation: RelationSearch = _STATE["relation"]
    return relation.related_docs(doc_id, limit=limit)


@app.post("/query-note")
def query_note(body: dict):
    """服务端跑一次混合检索并写成 Obsidian 查询笔记（vault/40_Queries/），返回笔记路径。

    复用 memex.cli.write_query_note —— frontmatter / [[slug]] / 📄[原文] 链接格式与
    CLI 完全一致，避免在客户端（Obsidian 插件）复刻 slugify/相对链接逻辑而漂移。

    Body: {"q": "...", "domain": "SCIENCE"|None, "top": 5}
    """
    from memex.cli import write_query_note

    q = (body or {}).get("q") or ""
    if not q.strip():
        raise HTTPException(status_code=400, detail="q 不能为空")
    domain = (body or {}).get("domain")
    top = int((body or {}).get("top") or 20)

    if _STATE.get("hybrid") is None or _STATE["hybrid"].semantic is None:
        _ensure_vector_index()
    hybrid: HybridSearch = _STATE["hybrid"]
    mi: MetadataIndex = _STATE["mi"]
    cfg = _STATE["config"]
    vault_root = cfg.get("vault", {}).get("path", str(PROJECT_ROOT / "vault"))

    results, stats_info = hybrid.search(q, target_domain=domain, top_k=top)
    # 对齐 doc_id 到 SQLite 联合键（payload 旧 UUID 会让 write_query_note 查不到 meta，缺 [[slug]]/📄原文）
    for r in results:
        r.doc_id = _resolve_doc_id(r, mi)
    path = write_query_note(q, results, stats_info, vault_root, _STATE["mi"])
    return {
        "path": path,
        "query": q,
        "result_count": len(results),
        "intent": stats_info.get("intent", {}),
    }


@app.post("/backfill")
def backfill():
    """触发一次 daemon backfill（扫 vault/00_Inbox 未注册文件）。

    复用 memex.daemon.VaultWatcher.backfill（单线程串行）。注意：Qdrant 本地模式
    不支持并发写，勿与常驻 daemon 同时跑，会抢 qdrant_storage/.lock。
    """
    from memex.daemon import VaultWatcher
    cfg = _STATE["config"]
    watcher = VaultWatcher(cfg)
    try:
        n = watcher.backfill()
        return {"backfilled": n}
    finally:
        watcher.stop()


def _ensure_llm():
    """惰性构造 LocalLLM（首次 /answer）。失败不影响其他端点。"""
    if _STATE.get("llm") is None:
        try:
            _STATE["llm"] = LocalLLM(_STATE["config"])
        except Exception:
            _STATE["llm"] = None
    return _STATE.get("llm")


@app.post("/answer")
async def answer(body: dict):
    """RAG 通路问答：检索 → 拼 context → LLM 流式生成 → SSE。

    Body: {"q": "...", "domain": "SCIENCE"|None, "top": 5,
           "llm": {kind/host/modelName/apiBase/apiKey}|None,   # 节点覆盖
           "num_ctx": 8192, "max_context_chars": 12000, "max_chunk_chars": 600,
           "disable_thinking": true}

    返回 Server-Sent Events：
    - 每行 `data: {token}` —— LLM 流式 token
    - 末行 `data: {"_done": true, "cited_doc_ids": [...], "answer": "..."}`

    LLM 节点由请求体传入（插件 settings 当前节点），覆盖默认 config。
    LLM 不可用时兜底 extractive answer（拼接检索片段）。
    """
    from fastapi.responses import StreamingResponse
    from memex.llm import LocalLLM

    q = (body or {}).get("q") or ""
    if not q.strip():
        raise HTTPException(status_code=400, detail="q 不能为空")
    domain = (body or {}).get("domain")
    top = int((body or {}).get("top") or 10)
    node = (body or {}).get("llm")  # 节点覆盖（插件 settings 当前节点）
    num_ctx = (body or {}).get("num_ctx") or 8192
    max_ctx = (body or {}).get("max_context_chars")
    max_chunk = (body or {}).get("max_chunk_chars")
    disable_thinking = bool((body or {}).get("disable_thinking", True))

    if _STATE.get("hybrid") is None or _STATE["hybrid"].semantic is None:
        _ensure_vector_index()
    hybrid: HybridSearch = _STATE["hybrid"]
    mi: MetadataIndex = _STATE["mi"]
    semantic: SemanticSearch = _STATE.get("semantic")
    cfg = _STATE["config"]

    results, stats_info = hybrid.search(q, target_domain=domain, top_k=top)
    # 对齐 doc_id 到 SQLite 联合键
    for r in results:
        r.doc_id = _resolve_doc_id(r, mi)

    # 按请求节点构造 LLM（覆盖默认 config）；node=None 时用默认
    if node:
        llm = LocalLLM(cfg, node=node, num_ctx=num_ctx,
                       disable_thinking=disable_thinking)
    else:
        llm = _ensure_llm()

    def _sse_gen():
        for chunk in rag_answer_stream(
            q, results, cfg, llm, semantic=semantic,
            max_context_chars=max_ctx, max_chunk_chars=max_chunk,
        ):
            yield f"data: {chunk}\n\n"

    return StreamingResponse(_sse_gen(), media_type="text/event-stream")
