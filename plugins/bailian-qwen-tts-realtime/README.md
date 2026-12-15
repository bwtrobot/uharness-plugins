# 百炼 Qwen3 实时语音合成插件（参考模板）

纯声明式远端流式语音合成模板（零模型权重、零 `.py` 脚本），通过宿主 `speech_remote_ws` 通道对接阿里云百炼 `qwen3-tts-flash-realtime`。安装并启用后，请在「插件与扩展」中配置并绑定加密 `wss://` 端点的 `Authorization` 密钥，再于「设置 → Agent 预设」切换启用。
