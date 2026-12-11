# uHarness 决策与插件排障指南（Skill）

本技能为纯数据声明式技能包（`executionMode: "none_data_only"`），无需沙箱进程或额外依赖，可在当前 `uHarness` 扩展市场一键安装并立即启用生效。

## 使用场景

1. 检查 `~/.uharness/{config,workbench,plugins/{installed,runtimes},cache}` 主目录与插件落盘状态；
2. 排查本地 Laya 决策插件 `fp8_auto` 精度回退、只读无网沙箱与单活冲突诊断；
3. 校验新建 `plugins/`、`tools/`、`mcps/`、`skills/` 清单是否符合 `uHarness` 统一 `ExtensionManifest` 协议。
