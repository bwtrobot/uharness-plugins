# Audio8 语音识别插件（`audio8-asr`，官方参考模板）

- 模型仓库：`Edge0/ark-asr-0.6b-int8-onnx`（优先在无网 OS 沙箱内经 `onnxruntime` 低内存 mmap 运行，兼容 `Edge0/ARK-ASR-0.6B` `transformers>=4.57.0,<5` 与第三方 `speech_local_sandbox` 替换插件；插件分发包本身零 `.py` 脚本）
- 能力：`speech.recognize`（单活识别槽位，与同角色其它识别插件互斥并触发 `409 SPEECH_PLUGIN_CONFLICT`）
- 执行模式：`sandboxed_subprocess`（OS 沙箱无网络子进程，仅以只读方式挂载 `<root>/audio-artifacts/`，不挂载任何写暂存目录）
- 精度与硬件：`fp4_auto` + `auto`（支持 `cuda` / `rocm` / `mps` / `tpu` / `cpu`），初始化由宿主在锁外按 `ModelScope -> HuggingFace` 落盘至 `~/.uharness/plugins/runtimes/audio8-asr/<version>/weights/`，**不污染核心 `requirements.txt`**，**不修改 `installed/` SHA-256**

## 工人 JSON-RPC 协议（stdio 单行 JSON，宿主侧由 `uharness.extensions.speech_worker` 托管）

1. `{"op": "health"}`
   - 返回：`{"ok": true, "role": "asr", "modelSlug": "audio8-asr", "resolvedDevice": "...", "resolvedPrecision": "...", "cpuThreads": 2, "rssMb": ...}`
2. `{"op": "recognize", "audioPath": "<readonly audio-artifacts path>", "mimeType": "audio/wav"}`
   - 成功：`{"ok": true, "text": "<识别文本>"}`（空白文本由宿主按失败事件 fail-closed 处理，绝不混入用户输入正文）
   - 失败：`{"ok": false, "errorCode": "AUDIO_ARTIFACT_REJECTED" | "SPEECH_OUTPUT_REJECTED" | "SPEECH_RECOGNIZER_UNAVAILABLE" | "SPEECH_PROVIDER_ERROR"}`
3. `{"op": "shutdown"}`
