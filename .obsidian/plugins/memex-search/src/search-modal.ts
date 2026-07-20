// MEMEX2.0 检索 Modal：输入框 + 域下拉 + 结果列表 + 逻辑链 + 保存查询笔记 + 问 AI
// 窗口管理：可拖动 + 最小化 + 钉住置顶（不再永远前置）
import { App, Modal, Notice, debounce } from "obsidian";
import { MemexApi, SearchHit, SearchResponse, AnswerSseDone, noticeError } from "./api";
import { DOMAIN_OPTIONS, MEMEXSettings } from "./settings";

export class SearchModal extends Modal {
	api: MemexApi;
	settings: MEMEXSettings;

	// 当前检索状态
	query = "";
	domain: string;
	top: number;
	lastResponse: SearchResponse | null = null;

	// UI
	headerEl!: HTMLElement;
	inputEl!: HTMLInputElement;
	domainEl!: HTMLSelectElement;
	topEl!: HTMLInputElement;
	statusEl!: HTMLElement;
	resultsEl!: HTMLElement;
	saveBtn!: HTMLButtonElement;
	answerBtn!: HTMLButtonElement;
	logicChainBtn!: HTMLButtonElement;
	answerEl!: HTMLElement;
	chainEl!: HTMLElement;       // 逻辑链侧边面板
	bodyEl!: HTMLElement;        // 可最小化折叠的主体区

	// 窗口状态
	pinned = false;
	minimized = false;

	debouncedSearch: () => void;

	constructor(app: App, settings: MEMEXSettings, api: MemexApi) {
		super(app);
		this.settings = settings;
		this.api = api;
		this.domain = settings.defaultDomain;
		this.top = settings.defaultTop;
		this.debouncedSearch = debounce(() => this.runSearch(), 350, true);
	}

	onOpen() {
		const { contentEl, modalEl } = this;
		contentEl.empty();
		contentEl.addClass("memex-search-modal");
		modalEl.addClass("memex-modal-window");

		// ── 可拖动 header（含窗口控制按钮）──
		this.headerEl = contentEl.createDiv({ cls: "memex-win-header" });
		this.headerEl.createEl("span", { text: "🔍 MEMEX 混合检索", cls: "memex-win-title" });

		const winCtrl = this.headerEl.createDiv({ cls: "memex-win-ctrl" });
		// 钉住（置顶）：pinned 时高 z-index + 保留在 Obsidian 最上层
		const pinBtn = winCtrl.createEl("span", { cls: "memex-win-btn", text: "📌" });
		pinBtn.title = "钉住置顶（点击切换）";
		pinBtn.addEventListener("click", () => this.togglePin());
		// 最小化：折叠 body 只留 header
		const minBtn = winCtrl.createEl("span", { cls: "memex-win-btn", text: "—" });
		minBtn.title = "最小化（点击折叠）";
		minBtn.addEventListener("click", () => this.toggleMinimize());
		// 关闭
		const closeBtn = winCtrl.createEl("span", { cls: "memex-win-btn memex-win-close", text: "✕" });
		closeBtn.title = "关闭";
		closeBtn.addEventListener("click", () => this.close());

		this._enableDrag(this.headerEl);

		// ── 主体区（可最小化）──
		this.bodyEl = contentEl.createDiv({ cls: "memex-win-body" });

		// 输入区
		const inputRow = this.bodyEl.createDiv({ cls: "memex-input-row" });
		this.inputEl = inputRow.createEl("input", {
			type: "text",
			placeholder: "输入查询文本，回车检索（向量+BM25+关联）...",
			cls: "memex-query-input",
		});
		this.inputEl.value = this.query;
		this.inputEl.addEventListener("keydown", (e) => {
			if (e.key === "Enter") {
				e.preventDefault();
				this.runSearch();
			}
		});
		this.inputEl.addEventListener("input", () => {
			this.query = this.inputEl.value;
		});

		// 控制行
		const ctrlRow = this.bodyEl.createDiv({ cls: "memex-ctrl-row" });
		const domWrap = ctrlRow.createDiv({ cls: "memex-field" });
		domWrap.createEl("label", { text: "域" });
		this.domainEl = domWrap.createEl("select");
		for (const o of DOMAIN_OPTIONS) {
			const opt = this.domainEl.createEl("option", { value: o, text: o });
			if (o === this.domain) opt.selected = true;
		}
		this.domainEl.addEventListener("change", () => {
			this.domain = this.domainEl.value;
		});

		const topWrap = ctrlRow.createDiv({ cls: "memex-field" });
		topWrap.createEl("label", { text: "条数" });
		this.topEl = topWrap.createEl("input", { type: "number" });
		this.topEl.min = "1";
		this.topEl.max = "100";
		this.topEl.value = String(this.top);
		this.topEl.addEventListener("change", () => {
			const n = Math.min(100, Math.max(1, parseInt(this.topEl.value, 10) || this.settings.defaultTop));
			this.top = n;
			this.topEl.value = String(n);
		});

		const searchBtn = ctrlRow.createEl("button", { text: "检索", cls: "memex-search-btn" });
		searchBtn.addEventListener("click", () => this.runSearch());

		// 状态行
		this.statusEl = this.bodyEl.createDiv({ cls: "memex-status" });
		this.statusEl.setText("提示：首次检索需惰性加载 bge 模型（~5s）。");

		// 操作行
		const chainRow = this.bodyEl.createDiv({ cls: "memex-chain-row" });
		this.logicChainBtn = chainRow.createEl("button", {
			text: "🔗 显示逻辑链",
			cls: "memex-chain-btn",
		});
		this.logicChainBtn.disabled = true;
		this.logicChainBtn.addEventListener("click", () => this.toggleLogicChain());
		this.answerBtn = chainRow.createEl("button", {
			text: "🤖 问 AI（通路问答）",
			cls: "memex-answer-btn",
		});
		this.answerBtn.disabled = true;
		this.answerBtn.addEventListener("click", () => this.askAI());

		// AI 答案区
		this.answerEl = this.bodyEl.createDiv({ cls: "memex-answer" });

		// 结果区
		this.resultsEl = this.bodyEl.createDiv({ cls: "memex-results" });

		// 逻辑链侧边面板（默认隐藏）
		this.chainEl = contentEl.createDiv({ cls: "memex-logic-chain" });
		this.chainEl.style.display = "none";

		// 底部保存按钮
		const footer = this.bodyEl.createDiv({ cls: "memex-footer" });
		this.saveBtn = footer.createEl("button", {
			text: "💾 保存为查询笔记",
			cls: "memex-save-btn",
		});
		this.saveBtn.disabled = true;
		this.saveBtn.addEventListener("click", () => this.saveQueryNote());

		setTimeout(() => this.inputEl.focus(), 50);
	}

	onClose() {
		this.contentEl.empty();
	}

	// ── 窗口控制 ──────────────────────────────────────────
	_enableDrag(handle: HTMLElement) {
		// 拖动 modalEl：mousedown 在 handle → mousemove 改 modalEl left/top
		const modal = this.modalEl;
		let dragging = false;
		let startX = 0, startY = 0, origLeft = 0, origTop = 0;
		handle.addEventListener("mousedown", (e: MouseEvent) => {
			// 不拖按钮
			if ((e.target as HTMLElement).closest(".memex-win-btn")) return;
			dragging = true;
			startX = e.clientX;
			startY = e.clientY;
			const rect = modal.getBoundingClientRect();
			origLeft = rect.left;
			origTop = rect.top;
			// 切换为绝对定位（脱离 Obsidian 默认居中）
			modal.style.position = "fixed";
			modal.style.left = origLeft + "px";
			modal.style.top = origTop + "px";
			modal.style.transform = "none";
			modal.style.margin = "0";
			e.preventDefault();
		});
		document.addEventListener("mousemove", (e: MouseEvent) => {
			if (!dragging) return;
			modal.style.left = (origLeft + e.clientX - startX) + "px";
			modal.style.top = (origTop + e.clientY - startY) + "px";
		});
		document.addEventListener("mouseup", () => { dragging = false; });
	}

	togglePin() {
		this.pinned = !this.pinned;
		this.headerEl.toggleClass("is-pinned", this.pinned);
		this.modalEl.toggleClass("is-pinned", this.pinned);
		// pinned 时提高 z-index 到 Obsidian 之上
		this.modalEl.style.zIndex = this.pinned ? "9999" : "";
		new Notice(this.pinned ? "已钉住置顶" : "取消钉住", 1500);
	}

	toggleMinimize() {
		this.minimized = !this.minimized;
		this.bodyEl.style.display = this.minimized ? "none" : "";
		this.chainEl.style.display = (this.minimized || !this.settings.showLogicChain) ? "none" : "block";
		this.modalEl.toggleClass("is-minimized", this.minimized);
	}

	// ── 检索 ──────────────────────────────────────────────
	async runSearch() {
		const q = this.query.trim();
		if (!q) {
			new Notice("请输入查询文本");
			return;
		}
		this.statusEl.setText("检索中…");
		this.resultsEl.empty();
		this.answerEl.empty();
		this.saveBtn.disabled = true;
		this.logicChainBtn.disabled = true;
		this.answerBtn.disabled = true;
		this.chainEl.style.display = "none";
		try {
			const res = await this.api.search(q, this.domain, this.top);
			this.lastResponse = res;
			this.renderStatus(res);
			this.renderResults(res.results);
			const has = res.results.length > 0;
			this.saveBtn.disabled = !has;
			this.logicChainBtn.disabled = !has;
			this.answerBtn.disabled = !(has && this.settings.enableLLM);
			// 检索后自动展开逻辑链（若开启）
			if (has && this.settings.showLogicChain) {
				this.renderLogicChain(res.results);
				this.chainEl.style.display = this.minimized ? "none" : "block";
			}
		} catch (e) {
			this.statusEl.setText("");
			noticeError(e);
		}
	}

	renderStatus(res: SearchResponse) {
		const intent = res.intent?.target_domain || "HYBRID";
		const s = res.stats;
		this.statusEl.setText(
			`意图 ${intent} · 语义 ${s.semantic} · BM25 ${s.keyword} · 关联 ${s.relation_boost} · 返回 ${s.final}`
		);
	}

	renderResults(hits: SearchHit[]) {
		this.resultsEl.empty();
		if (hits.length === 0) {
			this.resultsEl.createEl("div", {
				cls: "memex-empty",
				text: "无检索结果。可换关键词或改用 Obsidian 原生搜索。",
			});
			return;
		}
		for (const h of hits) {
			const row = this.resultsEl.createDiv({ cls: "memex-hit" });

			const head = row.createDiv({ cls: "memex-hit-head" });
			head.createEl("span", { cls: "memex-badge memex-score", text: h.score.toFixed(3) });
			if (h.domain) {
				head.createEl("span", { cls: "memex-badge memex-domain", text: h.domain });
			}
			head.createEl("span", { cls: "memex-src", text: h.source_file || "未知文件", title: h.note_slug });

			// 操作按钮：打开原文件 / 跳源笔记
			const actions = row.createDiv({ cls: "memex-hit-actions" });
			const fileBtn = actions.createEl("button", { text: "📄 原文", cls: "memex-mini-btn" });
			fileBtn.addEventListener("click", (e) => { e.stopPropagation(); this.openRawFile(h); });
			const noteBtn = actions.createEl("button", {
				text: "📝 笔记", cls: "memex-mini-btn memex-mini-primary",
			});
			noteBtn.addEventListener("click", (e) => { e.stopPropagation(); this.openNote(h); });
			row.addEventListener("click", () => this.openNote(h));

			const content = (h.content || "").replace(/\s+/g, " ").slice(0, 200);
			row.createEl("div", { cls: "memex-snippet", text: content });
		}
	}

	// ── 逻辑链侧边面板 ────────────────────────────────────
	renderLogicChain(hits: SearchHit[]) {
		this.chainEl.empty();
		this.chainEl.createEl("div", { cls: "memex-chain-title", text: "🔗 逻辑链（检索结果链 + 相关性证据）" });
		if (hits.length === 0) {
			this.chainEl.createEl("div", { cls: "memex-empty", text: "无结果" });
			return;
		}
		hits.forEach((h, i) => {
			const item = this.chainEl.createDiv({ cls: "memex-chain-item" });
			item.addEventListener("click", () => this.openNote(h));

			const idx = item.createDiv({ cls: "memex-chain-idx", text: String(i + 1) });
			const body = item.createDiv({ cls: "memex-chain-body" });
			body.createEl("div", { cls: "memex-chain-file", text: h.source_file || "未知文件" });
			const meta = body.createDiv({ cls: "memex-chain-meta" });
			meta.createEl("span", { text: `分数 ${h.score.toFixed(3)}` });
			if (h.domain) meta.createEl("span", { text: ` · ${h.domain}` });

			// 为何相关：same_topic 共享关键词
			const topics = h.topics || [];
			if (topics.length) {
				const why = body.createDiv({ cls: "memex-chain-why" });
				why.createEl("span", { text: "相关关键词：", cls: "memex-chain-why-label" });
				for (const k of topics) {
					why.createEl("span", { cls: "memex-chain-kw", text: k });
				}
			}
			// 内容片段
			const snippet = (h.content || "").replace(/\s+/g, " ").slice(0, 120);
			body.createEl("div", { cls: "memex-chain-snippet", text: snippet });
		});
	}

	toggleLogicChain() {
		if (!this.lastResponse) return;
		const visible = this.chainEl.style.display !== "none";
		if (visible) {
			this.chainEl.style.display = "none";
		} else {
			this.renderLogicChain(this.lastResponse.results);
			this.chainEl.style.display = "block";
		}
	}

	// ── 打开原文件 / 源笔记 ───────────────────────────────
	openNote(h: SearchHit) {
		const slug = h.note_slug;
		if (!slug) {
			new Notice("该结果无 note_slug（旧库数据可能未生成源笔记）");
			return;
		}
		if (!this.settings.openNoteOnSelect) {
			new Notice(slug);
			return;
		}
		const dest = this.app.metadataCache.getFirstLinkpathDest(slug, "");
		if (!dest) {
			new Notice(`源笔记 ${slug} 未生成。可能为旧库文档，需先跑 daemon 生成笔记。`, 8000);
			return;
		}
		this.app.workspace.openLinkText(slug, "", false);
	}

	async openRawFile(h: SearchHit) {
		const docId = h.doc_id;
		if (!docId) {
			new Notice("该结果无 doc_id（无法查原文件路径）");
			return;
		}
		try {
			const doc = await this.api.document(docId);
			const raw = doc?.raw_store_path;
			if (!raw) {
				new Notice("该文档无 raw_store_path（旧库数据可能缺失）");
				return;
			}
			// 优先 Electron shell.openPath（系统原生打开，不经 file:// 协议解析）
			let opened = false;
			try {
				const electron = (window as any).require
					? (window as any).require("electron") : null;
				if (electron?.shell?.openPath) {
					await electron.shell.openPath(raw);
					opened = true;
				} else if (electron?.shell?.openExternal) {
					let p = raw.replace(/\\/g, "/");
					const fileUrl = p.startsWith("/") ? "file://" + p
						: /^[A-Za-z]:/.test(p) ? "file:///" + p : "file://" + p;
					await electron.shell.openExternal(fileUrl);
					opened = true;
				}
			} catch { /* electron 不可用，回退 window.open */ }
			if (!opened) {
				let p = raw.replace(/\\/g, "/");
				const fileUrl = p.startsWith("/") ? "file://" + p
					: /^[A-Za-z]:/.test(p) ? "file:///" + p : "file://" + p;
				window.open(fileUrl, "_blank");
			}
		} catch (e) {
			noticeError(e, "打开原文件失败");
		}
	}

	// ── 问 AI ─────────────────────────────────────────────
	async askAI() {
		const q = this.query.trim();
		if (!q) {
			new Notice("请先输入查询");
			return;
		}
		this.answerEl.empty();
		this.answerEl.createEl("div", { cls: "memex-answer-title", text: "🤖 AI 通路问答（流式）" });
		const body = this.answerEl.createEl("div", { cls: "memex-answer-body" });
		body.setText("思考中…");
		const actions = this.answerEl.createDiv({ cls: "memex-answer-actions" });
		let full = "";
		let done: AnswerSseDone | undefined;
		try {
			await this.api.answerStream(
				q, this.domain, this.top,
				(token) => {
					if (!full) body.setText("");
					full += token;
					body.setText(full);
				},
				(d) => { done = d; }
			);
			if (done && done.cited_doc_ids?.length) {
				const cited = done.cited_doc_ids;
				actions.createEl("span", { text: `AI 引用了 ${cited.length} 个文档`, cls: "memex-chain-why-label" });
				// 点击引用文档 → 跳源笔记
				cited.forEach((id) => {
					const hit = this.lastResponse?.results.find((r) => r.doc_id === id);
					if (!hit) return;
					const b = actions.createEl("button", { text: `📝 ${hit.source_file?.slice(0, 20) || id.slice(0, 8)}`, cls: "memex-mini-btn" });
					b.addEventListener("click", () => this.openNote(hit));
				});
			} else if (done) {
				actions.createEl("span", { cls: "memex-empty", text: "（AI 未引用具体文档）" });
			}
		} catch (e: any) {
			body.setText("");
			noticeError(e, "AI 问答失败");
		}
	}

	// ── 保存查询笔记 ──────────────────────────────────────
	async saveQueryNote() {
		if (!this.lastResponse) return;
		this.saveBtn.disabled = true;
		this.saveBtn.setText("保存中…");
		try {
			const res = await this.api.queryNote(this.query, this.domain, this.top);
			this.openQueryNote(res.path);
			new Notice(`查询笔记已保存：${res.result_count} 条结果`);
		} catch (e) {
			noticeError(e, "保存查询笔记失败");
		} finally {
			this.saveBtn.disabled = false;
			this.saveBtn.setText("💾 保存为查询笔记");
		}
	}

	openQueryNote(absPath: string) {
		const adapter = this.app.vault.adapter as any;
		const vaultRoot = adapter.getBasePath ? adapter.getBasePath() : null;
		let relPath = absPath.replace(/\\/g, "/");
		if (vaultRoot) {
			const vr = (vaultRoot as string).replace(/\\/g, "/");
			if (relPath.toLowerCase().startsWith(vr.toLowerCase())) {
				relPath = relPath.slice(vr.length).replace(/^\/+/, "");
			}
		}
		this.app.workspace.openLinkText(relPath, "", false);
	}
}
