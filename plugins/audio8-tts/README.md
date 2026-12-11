# Audio8 语音合成插件（`audio8-tts`）

- 能力：`speech.synthesize`（单活合成槽位，仅由助手已完成消息的显式「朗读」请求按 `requestKey` 触发，绝不自动在每轮回放）
- 执行模式：`sandboxed_subprocess`（OS 沙箱无网络子进程，**不挂载 `<root>/audio-artifacts/`**，仅挂载宿主分配的 `writable_staging_dir` 临时写目录）
- 精度与硬件：`fp8_auto` + `auto`（支持 `cuda` / `rocm` / `mps` / `tpu` / `cpu`），复用宿主独立 Provisioner（`~/.uharness/plugins/runtimes/audio8-tts/<version>/venv/`），**不污染核心 `requirements.txt`**，**不内置模型权重**

## 工人 JSON-RPC 协议（stdio 单行 JSON，宿主侧由 `uharness.extensions.speech_worker` 托管）

1. `{"method": "health", "params": {}}`
   - 返回：`{"ok": true, "role": "tts", "modelSlug": "audio8-tts", "device": "...", "precision": "..."}`
2. `{"method": "synthesize", "params": {"text": "<已确认助手原文>", "outputFile": "tts-<uuid>.wav"}}`
   - 成功：`{"ok": true, "outputFile": "tts-<uuid>.wav", "mimeType": "audio/wav"}`（文件写入 `writable_staging_dir`，由宿主校验常规文件与波形头部后迁入 `<root>/audio-artifacts/` 并提交 `audio/stored` + `speech/rendered`）
   - 失败：`{"ok": false, "errorCode": "SPEECH_OUTPUT_REJECTED" | "SPEECH_SYNTHESIZER_UNAVAILABLE" | "SPEECH_PROVIDER_ERROR"}`（失败写入 `speech/failed`，绝不改写原助手消息文本）

> 注意：离线 CI 仅通过 `stub` 工人与假 JSON-RPC 验证，尚未对真实 Audio8 TTS 权重与推理包完成真机全量验证。
