# Laya Multilingual 决策插件（`laya-multilingual`，官方参考模板）

- 模型仓库：`convaiinnovations/laya-multilingual`（322M `mmBERT-base` 非自回归 System 1 决策模型，通过标准无网 OS 沙箱 `uharness.extensions.laya_worker` JSON-RPC 契约与 `laya` / ONNX / 离线 Transformers 推理；插件分发包本身零 `.py` 脚本）
- 能力：`decision.route`（与同类决策插件通过通用描述符与沙箱工人契约平等可替换）
- 执行隔离：本机 OS 沙箱（Linux bubblewrap+Landlock / macOS seatbelt）无网络常驻子进程（停用或关闭宿主时同步终止）
- 精度与硬件：`fp4_auto` + `auto`（支持 `cuda` / `rocm` / `mps` / `tpu` / `cpu`；非严格模式按硬件能力安全降级并如实上报，严格模式 fail-closed）
- 初始化下载：激活时由宿主在锁外按 `ModelScope -> HuggingFace` 拉取权重至 `~/.uharness/plugins/runtimes/laya-multilingual/<version>/weights/`，**不污染核心 `requirements.txt`**，**不修改 `installed/` SHA-256**
