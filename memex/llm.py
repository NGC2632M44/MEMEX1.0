"""
MEMEX2.0 LLM 模块（P31）

把旧 memex_engine.py 的 LLM 能力提炼到模块化包，不再依赖旧引擎实例。
- LocalLLM：本地 Ollama 客户端（/api/chat stream + sync）
- rag_answer：检索增强生成，复用 SemanticSearch.format_context 拼 context

与 memex_engine.py 的对应关系（移植自，逻辑等价）：
- LocalLLM.chat            ← _query_local_messages（sync /api/chat）
- LocalLLM.stream_chat     ← _query_llm_stream 的 Ollama 流式分支（POST /api/chat stream）
- rag_answer               ← retrieve_and_chat 的检索→拼 context→LLM 主流程（1466-1538）
  context 拼接复用 memex/search/semantic.py:format_context（339-389），
  提示词复用 config.json prompts.system_rules_local（防幻觉 + [引用编号:N] 协议）

config（local_model）：
- model_name: ollama 模型名（默认 qwen3:8b-q4_K_M）
- ollama_host: ollama 地址（默认 http://127.0.0.1:11434）
- max_context_chars / max_chunk_chars：context 截断
"""

from __future__ import annotations

import json
import re
from typing import List, Dict, Any, Optional, Iterator, Tuple

import requests


class LocalLLM:
    """本地 Ollama 客户端（/api/chat）。"""

    def __init__(self, config: dict, node: Optional[dict] = None,
                 num_ctx: int = 8192, disable_thinking: bool = True):
        """Args:
            config: config.json（回退用 local_model）
            node: 节点配置（kind/host/model_name/api_base/api_key/model_name），
                  None 时用 config.local_model。允许 API 层传入插件 settings 的节点。
            num_ctx: Ollama 上下文窗口（默认 8192，比 qwen3 默认 4096 大但可控）
            disable_thinking: qwen3 关闭 thinking 加速首 token
        """
        local_cfg = config.get("local_model", {})
        if node:
            self.model_name = node.get("modelName") or node.get("model_name") or local_cfg.get("model_name", "qwen3:8b-q4_K_M")
            self.host = (node.get("host") or local_cfg.get("ollama_host", "http://127.0.0.1:11434")).rstrip("/")
            self.kind = node.get("kind", "local")
            self.api_base = node.get("apiBase")
            self.api_key = node.get("apiKey")
        else:
            self.model_name = local_cfg.get("model_name", "qwen3:8b-q4_K_M")
            self.host = local_cfg.get("ollama_host", "http://127.0.0.1:11434").rstrip("/")
            self.kind = "local"
            self.api_base = None
            self.api_key = None
        self.num_ctx = int(num_ctx) if num_ctx else 8192
        self.disable_thinking = bool(disable_thinking)
        self.timeout = 180
        self._session = requests.Session()
        self._session.trust_env = False  # 不读系统代理

    def is_available(self) -> bool:
        """探活。local=Ollama /api/tags + 模型名；cloud=OpenAI 兼容 /models 探活。"""
        try:
            if self.kind == "cloud":
                if not (self.api_base and self.api_key):
                    return False
                # OpenAI 兼容：GET /models（带 Bearer）
                r = self._session.get(
                    f"{self.api_base.rstrip('/')}/models",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    timeout=10,
                )
                return r.status_code == 200
            else:
                r = self._session.get(f"{self.host}/api/tags", timeout=5)
                if r.status_code != 200:
                    return False
                models = {m.get("name", "") for m in r.json().get("models", [])}
                return self.model_name in models
        except Exception:
            return False

    def _ollama_options(self) -> dict:
        """Ollama options：num_ctx + 关 thinking（qwen3 用 /no_think 或 options）。"""
        opts = {"num_ctx": self.num_ctx}
        return opts

    def chat(self, messages: List[Dict[str, str]]) -> str:
        """同步 chat，返回完整回答文本。失败返回 ''。"""
        try:
            if self.kind == "cloud":
                return self._cloud_chat(messages, stream=False)
            payload = {
                "model": self.model_name, "messages": messages,
                "stream": False, "options": self._ollama_options(),
            }
            # qwen3 关 thinking：在 system 末尾加 /no_think（Ollama qwen3 支持）
            if self.disable_thinking:
                payload = self._inject_no_think(payload)
            r = self._session.post(
                f"{self.host}/api/chat", json=payload, timeout=self.timeout,
            )
            if r.status_code == 200:
                return r.json().get("message", {}).get("content", "")
        except Exception:
            pass
        return ""

    def stream_chat(self, messages: List[Dict[str, str]]) -> Iterator[str]:
        """流式 chat，yield token。失败 yield 空串后 return。"""
        try:
            if self.kind == "cloud":
                for tok in self._cloud_chat(messages, stream=True):
                    yield tok
                return
            payload = {
                "model": self.model_name, "messages": messages,
                "stream": True, "options": self._ollama_options(),
            }
            if self.disable_thinking:
                payload = self._inject_no_think(payload)
            r = self._session.post(
                f"{self.host}/api/chat", json=payload,
                timeout=self.timeout, stream=True,
            )
            if r.status_code != 200:
                yield ""
                return
            for line in r.iter_lines(decode_unicode=True):
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    token = data.get("message", {}).get("content", "")
                    if token:
                        yield token
                    if data.get("done", False):
                        return
                except json.JSONDecodeError:
                    continue
        except Exception:
            yield ""

    def _inject_no_think(self, payload: dict) -> dict:
        """qwen3 关 thinking：在 user 消息末尾追加 /no_think 指令。"""
        msgs = payload.get("messages") or []
        if msgs:
            msgs[-1] = dict(msgs[-1])
            content = msgs[-1].get("content", "")
            if "/no_think" not in content:
                msgs[-1]["content"] = content + " /no_think"
        payload["messages"] = msgs
        return payload

    def _cloud_chat(self, messages: List[Dict[str, str]], stream: bool = False):
        """OpenAI 兼容云端节点（/v1/chat/completions）。stream=True 时 yield token。"""
        url = f"{self.api_base.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model_name, "messages": messages, "stream": stream,
        }
        if not stream:
            r = self._session.post(url, headers=headers, json=payload, timeout=self.timeout)
            if r.status_code == 200:
                return r.json().get("choices", [{}])[0].get("message", {}).get("content", "")
            return ""
        # 流式
        r = self._session.post(url, headers=headers, json=payload,
                               timeout=self.timeout, stream=True)
        if r.status_code != 200:
            return
            yield ""  # noqa
        for line in r.iter_lines(decode_unicode=True):
            if not line:
                continue
            if line.startswith("data: "):
                line = line[6:]
            if line.strip() == "[DONE]":
                return
            try:
                data = json.loads(line)
                choices = data.get("choices") or []
                if choices:
                    delta = choices[0].get("delta", {})
                    tok = delta.get("content", "")
                    if tok:
                        yield tok
            except json.JSONDecodeError:
                continue


def rag_answer(query: str, results, config: dict, llm: Optional[LocalLLM] = None,
               semantic=None, max_context_chars: Optional[int] = None,
               max_chunk_chars: Optional[int] = None) -> Tuple[str, List[str]]:
    """检索增强生成：results(SearchResult 列表) → context → LLM → (answer, cited_doc_ids)。

    Args:
        query: 用户问题
        results: HybridSearch.search 返回的 SearchResult 列表（已对齐 doc_id）
        config: config.json
        llm: LocalLLM 实例（None 时不调 LLM，只回 extractive）
        semantic: SemanticSearch 实例（用其 format_context 拼 context；None 时内联实现）
        max_context_chars / max_chunk_chars: context 截断（API 层可覆盖以加速）

    Returns:
        (answer, cited_doc_ids)
        - answer: LLM 回答（含 [引用编号:N]）或 extractive 兜底
        - cited_doc_ids: 答案中引用的文档 doc_id 列表（反查 source_trace_map）
    """
    # 拼 context_blocks + source_trace_map（[引用编号:N] → 来源 trace）
    context_blocks, source_trace_map = _format_context(
        results, config, semantic,
        max_context_chars=max_context_chars, max_chunk_chars=max_chunk_chars,
    )

    # 无 LLM 或不可用 → extractive 兜底
    if llm is None or not llm.is_available():
        return _extractive_answer(query, context_blocks, "本地 Ollama 不可用"), []

    # 提示词
    prompts = config.get("prompts", {})
    system_rules = prompts.get(
        "system_rules_local",
        "你是一个基于知识库的问答助手。回答必须基于【参考资料】，用 [引用编号: X] 标注来源。"
    )
    system_rules += "\n\n请直接输出答案，不要在开头添加标签、前缀或角色名。"
    context = "\n\n".join(context_blocks)
    user_content = f"【参考资料】\n{context}\n\n【当前问题】\n{query}" if context else query

    messages = [
        {"role": "system", "content": system_rules},
        {"role": "user", "content": user_content},
    ]
    answer = llm.chat(messages)
    if not answer:
        return _extractive_answer(query, context_blocks, "LLM 返回空"), []

    # 从答案反查引用的 doc_id
    cited_doc_ids = _extract_cited_doc_ids(answer, source_trace_map, results)
    return answer, cited_doc_ids


def rag_answer_stream(query: str, results, config: dict, llm: LocalLLM,
                      semantic=None, max_context_chars: Optional[int] = None,
                      max_chunk_chars: Optional[int] = None) -> Iterator[str]:
    """流式 RAG：yield token，末尾 yield 一个特殊 JSON 行 {done, cited_doc_ids}。

    失败兜底：yield extractive answer 全文 + {done, cited_doc_ids:[]}。
    """
    context_blocks, source_trace_map = _format_context(
        results, config, semantic,
        max_context_chars=max_context_chars, max_chunk_chars=max_chunk_chars,
    )

    if not llm.is_available():
        ans = _extractive_answer(query, context_blocks, "LLM 节点不可用")
        yield ans
        yield json.dumps({"_done": True, "cited_doc_ids": [], "answer": ans}, ensure_ascii=False)
        return

    prompts = config.get("prompts", {})
    system_rules = prompts.get(
        "system_rules_local",
        "你是一个基于知识库的问答助手。回答必须基于【参考资料】，用 [引用编号: X] 标注来源。"
    )
    system_rules += "\n\n请直接输出答案，不要在开头添加标签、前缀或角色名。"
    context = "\n\n".join(context_blocks)
    user_content = f"【参考资料】\n{context}\n\n【当前问题】\n{query}" if context else query
    messages = [
        {"role": "system", "content": system_rules},
        {"role": "user", "content": user_content},
    ]

    full = ""
    has_token = False
    for token in llm.stream_chat(messages):
        if not token:
            continue
        has_token = True
        full += token
        yield token

    if not has_token:
        ans = _extractive_answer(query, context_blocks, "LLM 流式返回空")
        yield ans
        full = ans

    cited = _extract_cited_doc_ids(full, source_trace_map, results)
    yield json.dumps({"_done": True, "cited_doc_ids": cited, "answer": full}, ensure_ascii=False)


# ── 内部 ──────────────────────────────────────────────

def _format_context(results, config: dict, semantic=None,
                    max_context_chars: Optional[int] = None,
                    max_chunk_chars: Optional[int] = None):
    """拼 context_blocks + source_trace_map。

    优先复用 SemanticSearch.format_context（memex/search/semantic.py:339），
    其返回的 source_trace_map 用 memex:// preview 链接，这里不依赖 UI 协议，
    只用其「编号→来源」映射。若无 semantic（API 层调），内联等价实现。

    max_context_chars / max_chunk_chars 可由 API 层覆盖（插件 settings 传入），
    减小这俩能显著加速首 token（少喂 context）。
    """
    if semantic is not None:
        return semantic.format_context(results)

    # 内联实现（与 semantic.format_context 等价，移植自 memex_engine._retrieve_context 尾段）
    import os
    import urllib.parse
    local_cfg = config.get("local_model", {})
    if max_context_chars is None:
        max_context_chars = int(local_cfg.get("max_context_chars", 32000))
    else:
        max_context_chars = int(max_context_chars)
    if max_chunk_chars is None:
        max_chunk_chars = int(local_cfg.get("max_chunk_chars", 900))
    else:
        max_chunk_chars = int(max_chunk_chars)
    retrieval_limit = int(local_cfg.get("retrieval_limit", 44))

    context_blocks: List[str] = []
    source_trace_map: Dict[str, str] = {}
    total_chars = 0
    import re as _re
    for idx, r in enumerate(results):
        page_num = int(r.metadata.get("page", 0))
        page_display = f" (第 {page_num + 1} 页)" if "page" in r.metadata else ""
        header_path = r.metadata.get("parent_header", "") or r.metadata.get("header_path", "")
        header_prefix = f"[所属章节: {header_path}]\n" if header_path else ""
        content = r.content or ""
        if len(content) > max_chunk_chars:
            content = content[:max_chunk_chars - 3] + "..."
        block = (
            f"[引用编号: {idx + 1}] 来源文件: {r.source_file}\n"
            f"{header_prefix}内容片段: {content}"
        )
        if total_chars + len(block) > max_context_chars:
            if not context_blocks:
                remaining = max(0, max_context_chars - 80)
                clipped = content[:remaining] + ("..." if len(content) > remaining else "")
                block = (f"[引用编号: 1] 来源文件: {r.source_file}\n"
                         f"{header_prefix}内容片段: {clipped}")
                context_blocks.append(block)
                source_trace_map["1"] = f"[1] {r.source_file}{page_display}"
            break
        context_blocks.append(block)
        total_chars += len(block)
        source_trace_map[str(idx + 1)] = f"[{idx + 1}] {r.source_file}{page_display}"
        if len(context_blocks) >= retrieval_limit:
            break
    return context_blocks, source_trace_map


def _extract_cited_doc_ids(answer: str, source_trace_map: Dict[str, str],
                           results) -> List[str]:
    """从答案里 [引用编号:N] 反查 results 拿 doc_id。"""
    nums = set(re.findall(r"\[引用编号:\s*(\d+)\]", answer))
    cited = []
    for n in sorted(nums, key=int):
        idx = int(n) - 1
        if 0 <= idx < len(results):
            doc_id = results[idx].doc_id
            if doc_id and doc_id not in cited:
                cited.append(doc_id)
    return cited


def _extractive_answer(query: str, context_blocks: List[str], failure_text: str) -> str:
    """LLM 不可用时的兜底：拼接检索片段（移植自 memex_engine._extractive_answer）。"""
    snippets = []
    for block in context_blocks[:5]:
        compact = re.sub(r"\s+", " ", block).strip()
        if len(compact) > 520:
            compact = compact[:517] + "..."
        snippets.append(f"- {compact}")
    return (
        f"（本地模型暂不可用，基于检索片段作答）\n\n"
        f"问题：{query}\n\n"
        + "\n".join(snippets)
        + f"\n\n模型状态：{failure_text}"
    )


__all__ = ["LocalLLM", "rag_answer", "rag_answer_stream"]
