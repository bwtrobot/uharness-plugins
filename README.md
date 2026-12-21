# uharness-plugins

`uHarness` 官方独立扩展市场**开源制品与清单分发仓**（GitHub 上游：`git@github.com:bwtrobot/uharness-plugins.git`；国内官方镜像：`https://gitee.com/bwtrobot/uharness-plugins`），统一承载 `uHarness` 的四类标准扩展：**模型/综合插件（`plugins/`）**、**Tool-Calling 工具（`tools/`）**、**MCP 服务器（`mcps/`）** 与 **纯数据渐进式技能（`skills/`）**。

> **开源制品仓与私有源码边界**：
> - `bwtrobot/uharness` 主宿主仓保持私有，**严禁将任何主仓源码推入本仓**；uHarness 客户端运行时仅消费本仓发布的 `index.json` 与 `dist/*.zip`（并强制 64 位 SHA-256 校验与单调 `indexVersion` 防回滚）。
> - 本仓所有 `dist/*.zip` 严禁包含裸 `.py`/`.sh`/`.so`/`.dylib`/`.dll`/`.exe` 脚本或原生库；同时诚实声明：当前随包 `tools/*/wheels/*-py3-none-any.whl` 属于 PEP 427 纯 Python wheel，解压后可见对应工具封装的 `.py` 代码。若未来存在需闭源保护的商业插件，须走私有自定义索引或编译态二进制分发。
> - **开放插槽契约（v1 兼容桥 + v2 插件自治双轨）**：本仓中 `laya-*` 与 `audio8-*` 仅作为官方参考插件模板。uHarness 核心宿主与沙箱支持任意合规第三方插件通过标准 `decision-plugin.json`（`decision.route`）/ `speech-plugin.json`（`speech.recognize` / `speech.synthesize`）无缝替代：
>   - **v1（`plugins/` + `index.json`）**：面向旧宿主与兼容桥，保持 `schemaVersion=1` 零破坏，旧宿主查询 `index.json` 绝不收到 v2 包；
>   - **v2（`plugins-v2/` + `index-v2.json`）**：面向 068+ 新宿主，插件自治交付独立纯 Python runtime wheel（零 `import uharness`）与 `providerEntry`，由宿主 `provider_v2_runner` 在无网隔离沙箱内校验 `.dist-info/RECORD` 归属、`wheelSha256s` 摘要与角色握手后拉起；
>   - **双仓上线顺序**：先发布包含 v1 兼容桥与 v2 加载器的 uHarness 新宿主与兼容 `index.json`（`indexVersion=11`），待目标端就绪后再通过 `index-v2.json` 灰度切流 v2 参考包与第三方独立引擎，支持随时回滚至 v1。

## 仓库目录结构（四类扩展兼容 + v2 能力接缝）

```text
uharness-plugins/
├── plugins/                     v1 兼容扩展（schemaVersion=1，供给 index.json）
│   ├── laya-multilingual/
│   ├── laya-0.5-plus/
│   ├── audio8-asr/
│   ├── audio8-tts/
│   └── bailian-qwen-{asr,tts}-realtime / funasr-remote-ws-asr
├── plugins-v2/                  068 v2 自治能力插件（schemaVersion=2 + wheels/*.whl，供给 index-v2.json）
│   ├── laya-multilingual/       参考 v2 Decision 包（uharness_laya_provider 0.2.0）
│   ├── laya-0.5-plus/           参考 v2 Decision 包（uharness_laya_provider 0.2.0）
│   ├── audio8-asr/              参考 v2 ASR 包（uharness_audio8_provider 0.2.0）
│   ├── audio8-tts/              参考 v2 TTS 包（uharness_audio8_provider 0.2.0）
│   ├── alt-decision-rule-v2/    独立非厂商 v2 Decision 引擎示例（alt_decision_engine 0.1.0）
│   ├── alt-asr-dsp-v2/          独立非厂商 v2 ASR 引擎示例（alt_asr_engine 0.1.0）
│   └── alt-tts-synth-v2/        独立非厂商 v2 TTS 引擎示例（alt_tts_engine 0.1.0）
├── provider-packages/           纯 Python 自治 wheel 源码树（零 import uharness，由 build_v2_providers.py 构建）
├── tools/                       extensionKind="tool"（Tool-Calling 工具扩展，声明 capabilities + capabilitySchemas）
├── mcps/                        extensionKind="mcp"（MCP 服务器扩展，支持 stdio 沙箱与远端 HTTPS sse/streamable_http）
├── skills/                      extensionKind="skill"（纯数据渐进式技能包，executionMode="none_data_only"）
│   └── uharness-decision-guide/
├── templates/                   四类扩展与 v2 三槽标准清单模板（build_index.py --validate-templates 强校验 8 项）
├── scripts/
│   ├── build_v2_providers.py    构建确定性 v2 纯 Python wheel、plugins-v2/*、v2 模板与 index-v2.json
│   ├── build_index.py           扫描四类目录、校验清单与描述符、生成轻量 dist/*.zip 与统一 v1 兼容 index.json
│   └── build_release_bundle.py  流式打包含 weights/ 与可选 wheels/ 的大体积 Release zip（防重名去重）
├── tests/                       索引与 v2 自治提供方离线单测（test_v2_providers.py 等）
├── dist/                        轻量索引制品包（大权重 *-bundle.zip 请上传至 GitHub Release，勿入 git）
├── index.json                   官方市场 v1 兼容索引（当前 indexVersion=11，仅含 v1 包）
└── index-v2.json                官方市场 v2 能力接缝索引（当前 indexVersion=11，含三槽 v2 参考与独立替代包）
```

## 当前上架条目与宿主生效边界（面向生产弹性基线：启动 `2C / 4 GiB` → 按需扩容上限 `4C / 8 GiB`）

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
