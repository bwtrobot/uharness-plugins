# Audio8 语音合成插件（`audio8-tts`，官方参考模板）

- 模型仓库：`stephvax/audio8-tts-realistic-0.6b-onnx-int4`（纯合成核心 ~587 MB，优先在无网 OS 沙箱内经 `onnxruntime` INT4 低内存 mmap 运行，兼容 `Edge0/Audio8-TTS-Realistic-0.6b` `transformers>=4.57.0,<5` 与第三方 `speech_local_sandbox` 替换插件；插件分发包本身零 `.py` 脚本）
- 能力：`speech.synthesize`（单活合成槽位，仅由助手已完成消息的显式「朗读」请求按 `requestKey` 触发，绝不自动在每轮回放）
- 执行模式：`sandboxed_subprocess`（OS 沙箱无网络子进程，**不挂载 `<root>/audio-artifacts/`**，仅挂载宿主分配的 `writable_staging_dir` 临时写目录）
- 精度与硬件：`fp4_auto` + `auto`（支持 `cuda` / `rocm` / `mps` / `tpu` / `cpu`），初始化由宿主在锁外按 `ModelScope -> HuggingFace` 落盘至 `~/.uharness/plugins/runtimes/audio8-tts/<version>/weights/`，**不污染核心 `requirements.txt`**，**不修改 `installed/` SHA-256**

## 工人 JSON-RPC 协议（stdio 单行 JSON，宿主侧由 `uharness.extensions.speech_worker` 托管）

1. `{"op": "health"}`
   - 返回：`{"ok": true, "role": "tts", "modelSlug": "audio8-tts", "resolvedDevice": "...", "resolvedPrecision": "...", "cpuThreads": 2, "rssMb": ...}`
2. `{"op": "synthesize", "text": "<已确认助手原文>", "outputFile": "tts-<uuid>.wav"}`
   - 成功：`{"ok": true, "outputFile": "tts-<uuid>.wav", "mimeType": "audio/wav"}`（文件写入 `writable_staging_dir`，由宿主校验常规文件与波形头部后迁入 `<root>/audio-artifacts/` 并提交 `audio/stored` + `speech/rendered`）
   - 失败：`{"ok": false, "errorCode": "SPEECH_OUTPUT_REJECTED" | "SPEECH_SYNTHESIZER_UNAVAILABLE" | "SPEECH_PROVIDER_ERROR"}`（失败写入 `speech/failed`，绝不改写原助手消息文本）
3. `{"op": "shutdown"}`
