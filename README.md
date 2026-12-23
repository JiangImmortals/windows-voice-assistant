# Windows Voice Assistant | 语音助手

面向 Windows 的中文语音助手，以及免按键的 Codex 会话入口。使用笔记本内置麦克风和扬声器即可体验。本地语音链路面向 CPU 部署，普通聊天可连接自选的 OpenAI 兼容 API。

## 项目亮点

- **本地听写与播报**。默认使用 SenseVoiceSmall FP32 和 PaddleSpeech 普通话。识别与合成独立切换。支持音色试听、语速和音高调节。
- **边听边播与真人插话**。回声消除参考实际送往扬声器的音频，处理后的收音进入人声检测、识别和声纹。可暂停或结束语音，托盘显示麦克风状态。
- **接续已有 Codex 会话**。给语音对话取名后绑定已有会话，按稳定会话 ID 路由。结果简报回到发起对话，支持回听和打开 Codex 原会话。普通聊天可用自配 API。
- **本地历史与说话人管理**。每条对话有独立标题、备注和助理名称。声纹可用近期对话片段录入，未知说话人同样可以交谈。设置提供提示词、记忆、Skill 与 MCP 管理。

## Windows 快速开始

准备 Windows 10/11 x64、Git、Python Launcher、uv、Node.js/npm、FFmpeg（含 ffprobe）和 Microsoft Edge WebView2。安装需要联网获取依赖和模型文件。

1. 克隆后进入项目目录，在 PowerShell 运行 `.scriptssetup.ps1`。脚本按 [upstream.lock.json](upstream.lock.json) 下载和固定上游版本，建立 Python 环境、构建 Vue 前端，并获取 SenseVoiceSmall 基准权重。
2. 从 PaddleSpeech [官方模型表](https://paddlespeech.readthedocs.io/en/latest/released_model.html#text-to-speech-models) 取得 **CSMSC** 的 `fastspeech2_csmsc_onnx_0.2.0.zip` 和 `hifigan_csmsc_onnx_0.2.0.zip`，解压至 `runtime/voice-models/paddlespeech/`，保留两个归档内的目录结构。FastSpeech2 目录需同时有 `phone_id_map.txt`。这些是默认离线播报所需权重。
3. 双击 `语音助手.cmd`。开发时也可用 `.scriptsstart.ps1 -Settings` 打开 [本机网页](http://127.0.0.1:18780/)。
4. 普通聊天在「设置 → 大模型处理」填写 API 地址、模型名和密钥，再测试连接并保存。系统 `BASE_URL` 与表单地址一致时，测试可以使用系统 `API_KEY`。Codex 模式则安装并登录 Codex，先在「会话与助理 → 语音派活」绑定同一台电脑上已经存在的会话，再点击「连接 Codex」。

关闭或最小化主窗口会收进托盘。右键托盘图标可开始或停止语音、打开设置或退出。

## 离线模型

可选权重解压至 `runtime/voice-models/`，请保留官方归档目录名。设置页会显示文件是否齐备，实际加载成功后再显示生效的模型。新候选从同一入口手动切换。

| 模块 | 默认 | 本轮可选离线候选 |
| --- | --- | --- |
| 语音转文本 | SenseVoiceSmall FP32 | [阿里 Paraformer 中文 INT8](https://k2-fsa.github.io/sherpa/onnx/pretrained_models/offline-paraformer/paraformer-models.html)，选 `sherpa-onnx-paraformer-zh-int8-2025-10-07`；[海天瑞声 × 清华 Dolphin Small CTC INT8](https://k2-fsa.github.io/sherpa/onnx/Dolphin/pretrained.html)，选 `sherpa-onnx-dolphin-small-ctc-multi-lang-int8-2025-04-02` |
| 文本转语音 | PaddleSpeech CSMSC FastSpeech2 + HiFi-GAN | [MyShell MeloTTS 中英 FP32](https://k2-fsa.github.io/sherpa/onnx/tts/pretrained_models/vits.html)，选 `vits-melo-tts-zh_en`；[小米 ZipVoice Distill 中英](https://k2-fsa.github.io/sherpa/onnx/tts/zipvoice.html)，选 `sherpa-onnx-zipvoice-distill-int8-zh-en-emilia`，将配套 `vocos_24khz.onnx` 放进归档解包目录 |

ZipVoice 使用发布包自带的固定新闻女声参考样本。模型权重、推理数据和用户数据保存在本机，模型及词典的许可见各自项目。

## 开发入口

| 目录或文件 | 职责 |
| --- | --- |
| [frontend/src/](frontend/src/) | Vue 聊天窗口、会话与设置界面 |
| [desktop/main.py](desktop/main.py) | FastAPI、本地对话、设置、任务路由 |
| [desktop/audio.py](desktop/audio.py) 与 [desktop/transport.py](desktop/transport.py) | Windows 音频采集、播放、回声处理与小智协议 |
| [desktop/upstream_server.py](desktop/upstream_server.py) | 固定上游语音链路的 Windows 适配 |
| [desktop/voice_providers.py](desktop/voice_providers.py) 与 [desktop/voice_trials.py](desktop/voice_trials.py) | 识别与合成提供器、模型文件检查和装载 |
| [desktop/agent_dispatch.py](desktop/agent_dispatch.py) | Codex App Server 会话续接、状态和结果 |

前端改动后可执行 `npm run build --prefix frontend`。后端改动后从托盘退出并重开。当前可绑定实际会话的 Agent 为 Codex，其他 Agent 管理入口预留。Skill 与 MCP 由用户在设置中管理，MCP 工具由用户显式调用。

## 数据边界

历史与设置默认存于 `%LOCALAPPDATA%\XiaozhiWindows`。声纹录入片段及模板在本机处理，待选音频片段最多保留 24 小时。模型 API 配置可能把对话文字、提示词及启用的记忆发送到选定服务，Codex 对接会将用户指令发送给绑定会话。保存的 API 密钥使用 Windows DPAPI。

## 验证状态

已在 Windows 上用同一段普通话录音验证 Paraformer 和 Dolphin 实际出字，并用正式播报预览接口验证 MeloTTS 和 ZipVoice 生成音频。候选的真人字错率、首音延迟和主观听感仍待比较。见 [验收记录](VERIFICATION.md) 和 [历史模型对照](VOICE-BENCHMARK.md)。

## 开源许可与上游版本

本仓库自有代码和文档采用 [MIT 许可证](LICENSE)。Windows 客户端复用以下固定版本的上游组件。第三方代码、词典和模型各自适用其原有许可。

| 项目 | 固定提交 | 上游许可证 |
| --- | --- | --- |
| [小智 ESP32](https://github.com/78/xiaozhi-esp32) | `aef367f23bea76b31ba5e95ce29efd8ed9a81a8c` | MIT |
| [小智开源后端](https://github.com/xinnan-tech/xiaozhi-esp32-server) | `f7374a34765c994c5532e5b4141bb34117f19967` | MIT |
| [声纹服务](https://github.com/xinnan-tech/voiceprint-api) | `9ffadb1854900b2f7fa7e78978a363457083754f` | Apache-2.0 |
