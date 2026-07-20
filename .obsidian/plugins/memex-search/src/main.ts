// MEMEX2.0 Obsidian 插件入口
import { Notice, Plugin } from "obsidian";
import { MemexApi } from "./api";
import { DEFAULT_SETTINGS, MEMEXSettings, MEMEXSettingTab } from "./settings";
import { SearchModal } from "./search-modal";

export default class MemexSearchPlugin extends Plugin {
	settings!: MEMEXSettings;
	api!: MemexApi;

	async onload() {
		await this.loadSettings();

		this.api = new MemexApi(this.settings);

		// ribbon 图标
		this.addRibbonIcon("search", "MEMEX 混合检索", () => {
			new SearchModal(this.app, this.settings, this.api).open();
		});

		// 命令：混合检索（可配快捷键）
		this.addCommand({
			id: "memex-search",
			name: "MEMEX: 混合检索",
			callback: () => {
				new SearchModal(this.app, this.settings, this.api).open();
			},
		});

		// 命令：直接保存查询笔记
		this.addCommand({
			id: "memex-save-query-note",
			name: "MEMEX: 检索并保存查询笔记",
			callback: () => {
				new SearchModal(this.app, this.settings, this.api).open();
				new Notice("输入查询后点「💾 保存为查询笔记」");
			},
		});

		// 设置面板
		this.addSettingTab(new MEMEXSettingTab(this.app, this));

		// 探活 API
		this.checkHealth();
	}

	async loadSettings() {
		this.settings = Object.assign(
			{},
			DEFAULT_SETTINGS,
			await this.loadData()
		);
	}

	async saveSettings() {
		await this.saveData(this.settings);
	}

	private async checkHealth() {
		try {
			await this.api.health();
		} catch (e) {
			new Notice(
				"MEMEX API 未启动：请在项目根运行 `python -m api`（默认 127.0.0.1:8787）",
				10000
			);
		}
	}
}
