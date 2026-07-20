// MEMEX2.0 插件设置 + 设置面板（含多 LLM 节点配置，对齐旧 memex ui 的 ModelManagerDialog）
import { App, Notice, PluginSettingTab, Setting } from "obsidian";
import type MemexSearchPlugin from "./main";

// 单个 LLM 节点配置（对齐 config.json api_nodes + local_model）
export interface LLMNode {
	id: string;            // 节点 id（local / qwen_omni / deepseek-v4-pro ...）
	displayName: string;
	kind: "local" | "cloud";   // local=Ollama /cloud=OpenAI 兼容
	host?: string;         // local: ollama_host（如 http://127.0.0.1:11434）
	modelName: string;     // 模型名
	apiBase?: string;      // cloud: BASE_URL
	apiKey?: string;       // cloud: API_KEY
}

export interface MEMEXSettings {
	apiBase: string;
	defaultTop: number;
	defaultDomain: string; // HYBRID | SCIENCE | HUMANITIES | NOTEBOOK
	openNoteOnSelect: boolean;
	requestTimeoutMs: number;
	// LLM
	enableLLM: boolean;
	llmNodes: LLMNode[];       // 多节点列表
	currentLLMNodeId: string;  // 当前激活节点 id
	numCtx: number;            // Ollama num_ctx（默认 8192，减小加速首 token）
	maxContextChars: number;    // RAG context 总字符上限
	maxChunkChars: number;       // 每块截断
	disableThinking: boolean;   // qwen3 关闭 thinking 加速
	// 逻辑链
	showLogicChain: boolean;     // 检索后侧边显示逻辑链
}

export const DEFAULT_SETTINGS: MEMEXSettings = {
	apiBase: "http://127.0.0.1:8787",
	defaultTop: 20,
	defaultDomain: "HYBRID",
	openNoteOnSelect: true,
	requestTimeoutMs: 30000,
	enableLLM: true,
	llmNodes: [
		{
			id: "local",
			displayName: "本地 Ollama (qwen3:8b)",
			kind: "local",
			host: "http://127.0.0.1:11434",
			modelName: "qwen3:8b-q4_K_M",
		},
		{
			id: "deepseek-v4-pro",
			displayName: "DeepSeek V4 Pro",
			kind: "cloud",
			apiBase: "https://api.deepseek.com",
			apiKey: "",
			modelName: "deepseek-v4-pro",
		},
	],
	currentLLMNodeId: "local",
	numCtx: 8192,
	maxContextChars: 12000,
	maxChunkChars: 600,
	disableThinking: true,
	showLogicChain: true,
};

export const DOMAIN_OPTIONS = ["HYBRID", "SCIENCE", "HUMANITIES", "NOTEBOOK"];

export class MEMEXSettingTab extends PluginSettingTab {
	plugin: MemexSearchPlugin;

	constructor(app: App, plugin: MemexSearchPlugin) {
		super(app, plugin);
		this.plugin = plugin;
	}

	get settings(): MEMEXSettings {
		return this.plugin.settings;
	}

	display(): void {
		const { containerEl } = this;
		containerEl.empty();

		// ── API ──
		containerEl.createEl("h3", { text: "MEMEX API" });
		new Setting(containerEl)
			.setName("API 地址")
			.setDesc("MEMEX2.0 FastAPI 根地址。先 `python -m api` 启动，默认 127.0.0.1:8787。")
			.addText((t) =>
				t.setValue(this.settings.apiBase).onChange(async (v) => {
					this.settings.apiBase = v.trim().replace(/\/+$/, "");
					await this.plugin.saveSettings();
				})
			);

		new Setting(containerEl)
			.setName("默认返回数")
			.setDesc("检索结果条数上限（1-100）。")
			.addText((t) =>
				t.setValue(String(this.settings.defaultTop)).onChange(async (v) => {
					const n = Math.min(100, Math.max(1, parseInt(v, 10) || 20));
					this.settings.defaultTop = n;
					t.setValue(String(n));
					await this.plugin.saveSettings();
				})
			);

		new Setting(containerEl)
			.setName("默认域")
			.setDesc("HYBRID=按意图分类路由。")
			.addDropdown((d) => {
				for (const o of DOMAIN_OPTIONS) d.addOption(o, o);
				d.setValue(this.settings.defaultDomain).onChange(async (v) => {
					this.settings.defaultDomain = v;
					await this.plugin.saveSettings();
				});
			});

		new Setting(containerEl)
			.setName("点击结果跳源笔记")
			.setDesc("关闭则只提示不跳。")
			.addToggle((t) =>
				t.setValue(this.settings.openNoteOnSelect).onChange(async (v) => {
					this.settings.openNoteOnSelect = v;
					await this.plugin.saveSettings();
				})
			);

		new Setting(containerEl)
			.setName("检索后显示逻辑链")
			.setDesc("右侧面板列出检索结果链 + same_topic 共享关键词证据。")
			.addToggle((t) =>
				t.setValue(this.settings.showLogicChain).onChange(async (v) => {
					this.settings.showLogicChain = v;
					await this.plugin.saveSettings();
				})
			);

		// ── LLM 节点 ──
		containerEl.createEl("h3", { text: "LLM 节点（RAG 通路问答）" });

		new Setting(containerEl)
			.setName("启用 RAG 通路问答")
			.setDesc("「🤖 问 AI」按钮调 LLM 生成通路答案。关闭则隐藏按钮。")
			.addToggle((t) =>
				t.setValue(this.settings.enableLLM).onChange(async (v) => {
					this.settings.enableLLM = v;
					await this.plugin.saveSettings();
					this.display();
				})
			);

		if (this.settings.enableLLM) {
			// 当前节点下拉
			new Setting(containerEl)
				.setName("当前 LLM 节点")
				.setDesc("选择 /answer 使用的 LLM 节点。")
				.addDropdown((d) => {
					for (const n of this.settings.llmNodes) {
						d.addOption(n.id, n.displayName);
					}
					d.setValue(this.settings.currentLLMNodeId).onChange(async (v) => {
						this.settings.currentLLMNodeId = v;
						await this.plugin.saveSettings();
						this.renderNodeEditors(containerEl);
					});
				});

			// 速度优化
			new Setting(containerEl)
				.setName("Ollama num_ctx")
				.setDesc("上下文窗口长度。越小首 token 越快（默认 8192，qwen3 默认 4096 太小易截断）。")
				.addText((t) =>
					t.setValue(String(this.settings.numCtx)).onChange(async (v) => {
						const n = Math.min(32768, Math.max(2048, parseInt(v, 10) || 8192));
						this.settings.numCtx = n;
						t.setValue(String(n));
						await this.plugin.saveSettings();
					})
				);

			new Setting(containerEl)
				.setName("RAG context 总字符")
				.setDesc("喂给 LLM 的参考资料总字符上限。越小越快（默认 12000）。")
				.addText((t) =>
					t.setValue(String(this.settings.maxContextChars)).onChange(async (v) => {
						const n = Math.min(32000, Math.max(2000, parseInt(v, 10) || 12000));
						this.settings.maxContextChars = n;
						t.setValue(String(n));
						await this.plugin.saveSettings();
					})
				);

			new Setting(containerEl)
				.setName("每块截断字符")
				.setDesc("单个检索片段截断长度（默认 600）。")
				.addText((t) =>
					t.setValue(String(this.settings.maxChunkChars)).onChange(async (v) => {
						const n = Math.min(2000, Math.max(200, parseInt(v, 10) || 600));
						this.settings.maxChunkChars = n;
						t.setValue(String(n));
						await this.plugin.saveSettings();
					})
				);

			new Setting(containerEl)
				.setName("关闭 qwen3 thinking")
				.setDesc("qwen3 模型的 thinking 模式会显著拖慢首 token。开启此项强制关闭。")
				.addToggle((t) =>
					t.setValue(this.settings.disableThinking).onChange(async (v) => {
						this.settings.disableThinking = v;
						await this.plugin.saveSettings();
					})
				);

			// 节点编辑（当前选中节点）
			this.renderNodeEditors(containerEl);

			// 新增节点
			new Setting(containerEl)
				.setName("新增 LLM 节点")
				.setDesc("添加一个云端或本地节点。")
				.addButton((b) =>
					b.setButtonText("＋ 新增").onClick(async () => {
						const id = "node-" + Date.now();
						this.settings.llmNodes.push({
							id, displayName: "新节点", kind: "cloud",
							apiBase: "", apiKey: "", modelName: "",
						});
						this.settings.currentLLMNodeId = id;
						await this.plugin.saveSettings();
						this.display();
					})
				);
		}
	}

	/** 渲染当前选中节点的字段编辑器。 */
	private nodeEditorsEl?: HTMLElement;
	private renderNodeEditors(containerEl: HTMLElement) {
		if (!this.nodeEditorsEl || !this.nodeEditorsEl.isConnected) {
			this.nodeEditorsEl = containerEl.createDiv({ cls: "memex-llm-node-editors" });
		} else {
			this.nodeEditorsEl.empty();
		}
		const node = this.settings.llmNodes.find((n) => n.id === this.settings.currentLLMNodeId);
		if (!node) return;

		const el = this.nodeEditorsEl;
		el.createEl("h4", { text: `编辑节点：${node.displayName}` });

		new Setting(el)
			.setName("显示名")
			.addText((t) => t.setValue(node.displayName).onChange(async (v) => {
				node.displayName = v;
				await this.plugin.saveSettings();
			}));

		new Setting(el)
			.setName("类型")
			.addDropdown((d) => {
				d.addOption("local", "本地 Ollama");
				d.addOption("cloud", "云端 OpenAI 兼容");
				d.setValue(node.kind).onChange(async (v) => {
					node.kind = v as "local" | "cloud";
					await this.plugin.saveSettings();
					this.renderNodeEditors(containerEl);
				});
			});

		if (node.kind === "local") {
			new Setting(el)
				.setName("Ollama Host")
				.setDesc("如 http://127.0.0.1:11434")
				.addText((t) => t.setValue(node.host || "").onChange(async (v) => {
					node.host = v.trim();
					await this.plugin.saveSettings();
				}));
		} else {
			new Setting(el)
				.setName("API Base URL")
				.setDesc("如 https://api.deepseek.com")
				.addText((t) => t.setValue(node.apiBase || "").onChange(async (v) => {
					node.apiBase = v.trim();
					await this.plugin.saveSettings();
				}));
			new Setting(el)
				.setName("API Key")
				.addText((t) => t.setValue(node.apiKey || "").onChange(async (v) => {
					node.apiKey = v.trim();
					await this.plugin.saveSettings();
				}));
		}

		new Setting(el)
			.setName("模型名")
			.setDesc("local 如 qwen3:8b-q4_K_M；cloud 如 deepseek-v4-pro")
			.addText((t) => t.setValue(node.modelName).onChange(async (v) => {
				node.modelName = v.trim();
				await this.plugin.saveSettings();
			}));

		// 删除节点（至少留 1 个）
		if (this.settings.llmNodes.length > 1) {
			new Setting(el)
				.setName("删除此节点")
				.addButton((b) => b.setButtonText("删除").setWarning().onClick(async () => {
					this.settings.llmNodes = this.settings.llmNodes.filter((n) => n.id !== node.id);
					if (this.settings.currentLLMNodeId === node.id) {
						this.settings.currentLLMNodeId = this.settings.llmNodes[0].id;
					}
					await this.plugin.saveSettings();
					this.display();
				}));
		}
	}
}
