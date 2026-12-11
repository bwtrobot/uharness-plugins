# Audio8 语音识别插件（`audio8-asr`）

- 能力：`speech.recognize`（单活识别槽位，与同角色其它识别插件互斥并触发 `409 SPEECH_PLUGIN_CONFLICT`）
- 执行模式：`sandboxed_subprocess`（OS 沙箱无网络子进程，仅以只读方式挂载 `<root>/audio-artifacts/`，不挂载任何写暂存目录）
- 精度与硬件：`fp8_auto` + `auto`（支持 `cuda` / `rocm` / `mps` / `tpu` / `cpu`），复用宿主独立 Provisioner（`~/.uharness/plugins/runtimes/audio8-asr/<version>/venv/`），**不污染核心 `requirements.txt`**，**不内置模型权重**

## 工人 JSON-RPC 协议（stdio 单行 JSON，宿主侧由 `uharness.extensions.speech_worker` 托管）

1. `{"method": "health", "params": {}}`
   - 返回：`{"ok": true, "role": "asr", "modelSlug": "audio8-asr", "device": "...", "precision": "..."}`
2. `{"method": "recognize", "params": {"audioPath": "<readonly audio-artifacts path>", "mimeType": "audio/wav"}}`
   - 成功：`{"ok": true, "text": "<识别文本>"}`（空白文本由宿主按失败事件 fail-closed 处理，绝不混入用户输入正文）
   - 失败：`{"ok": false, "errorCode": "AUDIO_ARTIFACT_REJECTED" | "SPEECH_RECOGNIZER_UNAVAILABLE" | "SPEECH_PROVIDER_ERROR"}`

> 注意：离线 CI 仅通过 `stub` 工人与假 JSON-RPC 验证，尚未对真实 Audio8 ASR 权重与推理包完成真机全量验证。
