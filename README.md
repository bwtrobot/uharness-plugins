# uharness-plugins

`uHarness` 官方独立扩展市场**开源制品与清单分发仓**（GitHub 上游：`git@github.com:bwtrobot/uharness-plugins.git`；国内官方镜像：`https://gitee.com/bwtrobot/uharness-plugins`），统一承载 `uHarness` 的四类标准扩展：**模型/综合插件（`plugins/`）**、**Tool-Calling 工具（`tools/`）**、**MCP 服务器（`mcps/`）** 与 **纯数据渐进式技能（`skills/`）**。

> **开源制品仓与私有源码边界**：
> - `bwtrobot/uharness` 主宿主仓保持私有，**严禁将任何主仓源码推入本仓**；uHarness 客户端运行时仅消费本仓发布的 `index.json` 与 `dist/*.zip`（并强制 64 位 SHA-256 校验与单调 `indexVersion` 防回滚）。
> - 本仓所有 `dist/*.zip` 严禁包含裸 `.py`/`.sh`/`.so`/`.dylib`/`.dll`/`.exe` 脚本或原生库；同时诚实声明：当前随包 `tools/*/wheels/*-py3-none-any.whl` 属于 PEP 427 纯 Python wheel，解压后可见对应工具封装的 `.py` 代码。若未来存在需闭源保护的商业插件，须走私有自定义索引或编译态二进制分发。
> - **开放插槽契约**：本仓中 `laya-*` 与 `audio8-*` 仅作为官方参考插件模板。uHarness 核心宿主与沙箱支持任意合规第三方插件通过标准 `decision-plugin.json`（`decision.route`）/ `speech-plugin.json`（`speech.recognize` / `speech.synthesize`）与 JSON-RPC v1 协议无缝替代。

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
│   ├── build_index.py           扫描四类目录、校验清单与描述符、生成轻量 dist/*.zip 与统一 index.json（v5）
│   └── build_release_bundle.py  流式打包含 weights/ 与可选 wheels/ 的大体积 Release zip（防重名去重）
├── dist/                        轻量索引制品包（大权重 *-bundle.zip 请上传至 GitHub Release，勿入 git）
└── index.json                   官方市场统一索引（当前 indexVersion=5）
```

## 当前上架条目与宿主生效边界（面向最低/最高 `2 核 CPU + 6 GiB 内存` 三模型同时常驻）

| 扩展 ID | 分类（`extensionKind`） | 执行模式 | 默认模型仓库 & 精度 | 说明 |
| --- | --- | --- | --- | --- |
| `laya-multilingual` | `plugin` | `sandboxed_subprocess` | `convaiinnovations/laya-multilingual` · `fp4_auto` | 多语言 System 1 决策模板（支持 ONNX/PyTorch），只读无网 OS 沙箱 |
| `laya-0.5-plus` | `plugin` | `sandboxed_subprocess` | `convaiinnovations/laya` · `fp4_auto` | 多步路由 System 1 决策模板，只读无网 OS 沙箱 |
| `audio8-asr` | `plugin` | `sandboxed_subprocess` | `Edge0/ark-asr-0.6b-int8-onnx` · `fp4_auto` | 本地语音识别模板（`speech.recognize`），优先 ORT INT8/INT4 mmap，只读挂载 `audio-artifacts/` |
| `audio8-tts` | `plugin` | `sandboxed_subprocess` | `stephvax/audio8-tts-realistic-0.6b-onnx-int4` · `fp4_auto` | 本地语音合成模板（`speech.synthesize`，纯核心 ~587 MB），优先 ORT INT4，仅挂 `writable_staging_dir` |
| `uharness-decision-guide` | `skill` | `none_data_only` | — | 纯数据决策与插件排障指南 Skill |
| `tools/*` | `tool` | `sandboxed_subprocess` | — | Tool-Calling 工具扩展（须声明根 `type: "object"` 的 `capabilitySchemas`） |
| `mcps/*` | `mcp` | `sandboxed_subprocess` / `remote_mcp` | — | 能力名强制 `mcp.<serverId>.<toolName>`，远端 URL 禁 `userinfo` |

> **安全红线**：全仓库禁止夹带 `.py`/`.sh`/`.so`/`.dylib`/`.dll`/`.exe` 等可执行脚本或原生库；Python 运行时依赖一律通过白名单 `runtimeDeps` 或 `wheels/` 由宿主受控 Provisioner 装入 `~/.uharness/plugins/runtimes/<id>/<ver>/venv/`；未内置权重时由宿主锁外经 `ModelScope -> HuggingFace` 下载至 `~/.uharness/plugins/runtimes/<id>/<ver>/weights/`（保持 `installed/` SHA-256 不可变）。

## 统一本机安装目录约定（`~/.uharness/`）

```text
~/.uharness/
├── config/                                全局配置
├── workbench/                             默认工作台运行根
├── plugins/
│   ├── state.json                         安装与启停状态
│   ├── installed/<extensionId>/<version>/ 扩展清单、技能/描述与可选自带 weights/
│   └── runtimes/<extensionId>/<version>/  扩展专属隔离 venv/、weights/ 与 provision.json
└── cache/                                 流式下载临时缓存（自动清理）
```

## 多硬件加速与 `fp4_auto` 工程精度策略

- **设备模式集**：`auto`（默认，`cuda` → `rocm` → `mps` → `tpu` → `cpu`）、`cuda`、`rocm`、`mps`（Apple Silicon M 系列）、`tpu`、`cpu`。
- **精度模式集**：`fp4_auto`（默认）、`fp4`、`fp8_auto`、`fp8`、`int8`、`fp16`、`bf16`、`fp32`。优先跨平台 ORT `MatMulNBits` 4-bit / `MatMulInteger` 8-bit 外部映射，保留 `fp16` 服务 CUDA `< SM8` 与 MPS，真实不支持时平滑回退并如实上报。

## 构建索引、校验模板与打大权重 Release 包

```bash
python3 scripts/build_index.py --index-version 5 --valid-days 365 --validate-templates

python3 scripts/build_release_bundle.py \
  --kind plugin \
  --plugin laya-multilingual \
  --weights-dir /path/to/local/laya-multilingual-weights \
  --release-base-url https://github.com/bwtrobot/uharness-plugins/releases/download/v1.0.0 \
  --output-index dist/release-index.json
```
