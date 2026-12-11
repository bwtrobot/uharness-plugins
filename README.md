# uharness-plugins

`uHarness` 官方独立扩展市场仓库（上游：`git@github.com:bwtrobot/uharness-plugins.git`），统一承载 `uHarness` 的四类标准扩展：**模型/综合插件（`plugins/`）**、**Tool-Calling 工具（`tools/`）**、**MCP 服务器（`mcps/`）** 与 **纯数据渐进式技能（`skills/`）**。

## 仓库目录结构（四类扩展兼容）

```text
uharness-plugins/
├── plugins/                     extensionKind="plugin"（本地决策模型/多模态/领域综合插件）
│   ├── laya-multilingual/
│   ├── laya-0.5-plus/
│   ├── audio8-asr/
│   └── audio8-tts/
├── tools/                       extensionKind="tool"（Tool-Calling 工具扩展，声明 capabilities + capabilitySchemas）
├── mcps/                        extensionKind="mcp"（MCP 服务器扩展，支持 stdio 沙箱与远端 HTTPS sse/streamable_http）
├── skills/                      extensionKind="skill"（纯数据渐进式技能包，executionMode="none_data_only"）
│   └── uharness-decision-guide/
├── templates/                   四类扩展标准清单模板（build_index.py --validate-templates 强校验）
├── scripts/
│   ├── build_index.py           扫描四类目录、校验清单、生成轻量 dist/*.zip 与统一 index.json
│   └── build_release_bundle.py  流式打包含 weights/ 与可选 wheels/ 的大体积 Release zip
├── dist/                        轻量索引制品包（大权重 *-bundle.zip 请上传至 GitHub Release，勿入 git）
└── index.json                   官方市场统一索引
```

## 当前上架条目与宿主生效边界

| 扩展 ID | 分类（`extensionKind`） | 执行模式 | 当前宿主生效状态 | 说明 |
| --- | --- | --- | --- | --- |
| `laya-multilingual` | `plugin` | `sandboxed_subprocess` | **即装即用**（`0241`/`0242`） | 322M 多语言 System 1 决策插件，默认 `fp8_auto`，只读无网 OS 沙箱 |
| `laya-0.5-plus` | `plugin` | `sandboxed_subprocess` | **即装即用**（`0241`/`0242`） | 多步路由 System 1 决策插件，默认 `fp8_auto`，只读无网 OS 沙箱 |
| `audio8-asr` | `plugin` | `sandboxed_subprocess` | **沙箱识别就绪**（`025`，真机权重按需装配） | Audio8 本地语音识别（`speech.recognize`），只读挂载 `audio-artifacts/`，默认 `fp8_auto` |
| `audio8-tts` | `plugin` | `sandboxed_subprocess` | **沙箱合成就绪**（`025`，真机权重按需装配） | Audio8 显式语音合成（`speech.synthesize`），仅挂 `writable_staging_dir`，默认 `fp8_auto` |
| `uharness-decision-guide` | `skill` | `none_data_only` | 可安装校验入库；外部纯数据 Skill 生效门由 **`027`** 放开 | 纯数据决策与插件排障指南 Skill，验证 `skills/` 目录清单、摘要与市场安装闭环 |
| `tools/*`（模板见 `templates/tool-example`） | `tool` | `sandboxed_subprocess` | 可安装入库；运行期 `ToolExecutionPipeline` 由 **`027`** 打通 | Tool-Calling 工具扩展（须声明根 `type: "object"` 的 `capabilitySchemas`） |
| `mcps/*`（模板见 `templates/mcp-*-example`） | `mcp` | `sandboxed_subprocess`（`stdio`）/ `remote_mcp`（HTTPS） | 可安装入库；运行期 MCP 执行由 **`027`** 打通 | 能力名强制 `mcp.<serverId>.<toolName>`，远端 URL 禁 `userinfo` |

> **安全红线**：全仓库禁止夹带 `.py`/`.sh`/`.so`/`.dylib`/`.dll`/`.exe` 等可执行脚本或原生库；Python 运行时依赖一律通过白名单 `runtimeDeps` 或 `wheels/` 由宿主受控 Provisioner 装入 `~/.uharness/plugins/runtimes/<id>/<ver>/venv/`。

## 统一本机安装目录约定（`~/.uharness/`）

```text
~/.uharness/
├── config/                                全局配置
├── workbench/                             默认工作台运行根
├── plugins/
│   ├── state.json                         安装与启停状态
│   ├── installed/<extensionId>/<version>/ 扩展清单、技能/描述与自带 weights/
│   └── runtimes/<extensionId>/<version>/  扩展专属隔离 venv/ 与 provision.json
└── cache/                                 流式下载临时缓存（自动清理）
```

## 多硬件加速与 `fp8_auto` 工程精度策略

- **设备模式集**（`UHARNESS_LAYA_DEVICE`）：`auto`（默认，`cuda` → `rocm` → `mps` → `tpu` → `cpu`）、`cuda`、`rocm`、`mps`（Apple Silicon M 系列）、`tpu`、`cpu`。
- **精度模式集**（`UHARNESS_LAYA_PRECISION`）：`fp8_auto`（默认）、`fp8`、`int8`、`fp16`、`bf16`、`fp32`。全加速后端（含 Apple M 系列 MPS）优先实测原生 FP8，不支持时平滑回退（CUDA/ROCm/MPS → `fp16`，TPU → `bf16`，CPU → `int8`/`fp32`）并如实上报。

## 构建索引、校验模板与打大权重 Release 包

```bash
# 1. 扫描 plugins/tools/mcps/skills 四类目录 + 校验 templates/ 清单 + 更新 dist/*.zip 与 index.json
python3 scripts/build_index.py --index-version 3 --valid-days 365 --validate-templates

# 2. 流式打包含本地模型权重的自包含 Release zip（上传至 GitHub Release / HTTPS 对象存储，勿提交 git）
python3 scripts/build_release_bundle.py \
  --kind plugin \
  --plugin laya-multilingual \
  --weights-dir /path/to/local/laya-multilingual-weights \
  --release-base-url https://github.com/bwtrobot/uharness-plugins/releases/download/v0.1.0 \
  --output-index dist/release-index.json
```

## 首次初始化推送（人工核对后执行）

```bash
git init -b main
git remote add origin git@github.com:bwtrobot/uharness-plugins.git
git add README.md index.json plugins tools mcps skills templates scripts dist/laya-multilingual-0.1.0.zip dist/laya-0.5-plus-0.1.0.zip dist/uharness-decision-guide-0.1.0.zip
git commit -m "chore: initialize uharness-plugins marketplace (plugins, tools, mcps, skills)"
git push -u origin main
```
