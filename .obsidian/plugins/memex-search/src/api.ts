// MEMEX2.0 API 客户端：调本地 FastAPI，错误用 Notice 反馈
import { Notice, requestUrl } from "obsidian";
import { MEMEXSettings, LLMNode } from "./settings";

export interface SearchHit {
	doc_id: string;
	chunk_id: string | null;
	source_file: string;
	score: number;
	domain: string;
	content: string;
	page: number | null;
	note_slug: string;
	topics?: string[];   // same_topic 共享关键词（逻辑链证据）
}

export interface SearchResponse {
	query: string;
	intent: Record<string, any>;
	stats: {
		semantic: number;
		keyword: number;
		relation_boost: number;
		final: number;
	};
	results: SearchHit[];
}

export interface QueryNoteResponse {
	path: string;
	query: string;
	result_count: number;
	intent: Record<string, any>;
}

export interface HealthResponse {
	status: string;
	vector_ready: boolean;
	components: { metadata: boolean; keyword: boolean; graph: boolean };
}

export interface AnswerSseDone {
	_done: boolean;
	cited_doc_ids: string[];
	answer: string;
}

type JsonMap = Record<string, any>;

/** 当前选中的 LLM 节点（供 /answer 用）。 */
export function currentLLMNode(s: MEMEXSettings): LLMNode | undefined {
	return s.llmNodes.find((n) => n.id === s.currentLLMNodeId);
}

export class MemexApi {
	constructor(public settings: MEMEXSettings) {}

	private url(path: string): string {
		return this.settings.apiBase.replace(/\/+$/, "") + path;
	}

	private async req<T>(
		method: "GET" | "POST",
		path: string,
		body?: any
	): Promise<T> {
		try {
			const res = await requestUrl({
				url: this.url(path),
				method,
				headers: { "Content-Type": "application/json" },
				body: body ? JSON.stringify(body) : undefined,
				throw: false,
			});
			if (res.status >= 400) {
				const detail = (() => {
					try {
						return JSON.parse(res.text).detail || res.text;
					} catch {
						return res.text;
					}
				})();
				throw new Error(`HTTP ${res.status}: ${detail}`);
			}
			return res.json as T;
		} catch (e: any) {
			// requestUrl 在连接失败时抛 "Request failed, ..." 或 NetworkError
			const msg = e?.message || String(e);
			if (/Failed to connect|NetworkError|ECONN|fetch/i.test(msg)) {
				throw new Error(
					`无法连接 MEMEX API (${this.settings.apiBase})。请确认已运行 \`python -m api\`。\n${msg}`
				);
			}
			throw e;
		}
	}

	async health(): Promise<HealthResponse> {
		return this.req<HealthResponse>("GET", "/health");
	}

	async search(
		q: string,
		domain?: string,
		top?: number
	): Promise<SearchResponse> {
		const params = new URLSearchParams();
		params.set("q", q);
		if (domain && domain !== "HYBRID") params.set("domain", domain);
		params.set("top", String(top ?? this.settings.defaultTop));
		return this.req<SearchResponse>("GET", `/search?${params.toString()}`);
	}

	async queryNote(
		q: string,
		domain?: string,
		top?: number
	): Promise<QueryNoteResponse> {
		const body: any = { q, top: top ?? this.settings.defaultTop };
		if (domain && domain !== "HYBRID") body.domain = domain;
		return this.req<QueryNoteResponse>("POST", "/query-note", body);
	}

	async backfill(): Promise<{ backfilled: number }> {
		return this.req<{ backfilled: number }>("POST", "/backfill");
	}

	async stats(): Promise<JsonMap> {
		return this.req<JsonMap>("GET", "/stats");
	}

	/** 单文档元数据（拿 raw_store_path 用于「📄 打开原文件」）。 */
	async document(docId: string): Promise<Record<string, any>> {
		return this.req<any>("GET", `/documents/${encodeURIComponent(docId)}`);
	}

	/**
	 * RAG 通路问答（SSE 流式）。传当前 LLM 节点配置给服务端。
	 * onToken 收到每个 token；onDone 收到末尾 {cited_doc_ids, answer}。
	 * Obsidian 1.4+ 支持 fetch ReadableStream。
	 */
	async answerStream(
		q: string,
		domain: string | undefined,
		top: number,
		onToken: (t: string) => void,
		onDone: (d: AnswerSseDone) => void
	): Promise<void> {
		const body: any = {
			q, top,
			llm: currentLLMNode(this.settings),
			num_ctx: this.settings.numCtx,
			max_context_chars: this.settings.maxContextChars,
			max_chunk_chars: this.settings.maxChunkChars,
			disable_thinking: this.settings.disableThinking,
		};
		if (domain && domain !== "HYBRID") body.domain = domain;
		const res = await fetch(this.url("/answer"), {
			method: "POST",
			headers: { "Content-Type": "application/json" },
			body: JSON.stringify(body),
		});
		if (!res.ok || !res.body) {
			throw new Error(`HTTP ${res.status}`);
		}
		const reader = res.body.getReader();
		const decoder = new TextDecoder("utf-8");
		let buf = "";
		while (true) {
			const { done, value } = await reader.read();
			if (done) break;
			buf += decoder.decode(value, { stream: true });
			let idx: number;
			while ((idx = buf.indexOf("\n\n")) >= 0) {
				const raw = buf.slice(0, idx).trim();
				buf = buf.slice(idx + 2);
				if (!raw.startsWith("data: ")) continue;
				const data = raw.slice(6);
				if (data.startsWith("{") && data.includes('"_done"')) {
					try {
						onDone(JSON.parse(data));
					} catch {
						/* ignore */
					}
				} else {
					onToken(data);
				}
			}
		}
	}
}

export function noticeError(e: any, prefix = "MEMEX 检索失败"): void {
	const msg = e?.message || String(e);
	console.error(prefix, e);
	new Notice(`${prefix}：${msg.slice(0, 200)}`, 8000);
}
