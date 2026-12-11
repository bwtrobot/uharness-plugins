# Laya Multilingual 决策插件

- 模型：`convaiinnovations/laya-multilingual`（322M `mmBERT-base` 非自回归 System 1 决策模型）
- 执行隔离：本机 OS 沙箱常驻只读无网子进程（停用或关闭宿主时同步终止）
- 支持硬件加速：`auto` / `cuda` / `rocm` / `mps` / `tpu` / `cpu`（缺失加速器时非严格模式安全降级 CPU 并如实上报，严格模式 fail-closed）
- 前提：需提前在本地预置独立 Python 推理环境与模型权重目录，不静默联网下载
