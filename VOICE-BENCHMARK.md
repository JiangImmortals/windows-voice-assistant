# 早期语音对照记录

本页保留早期实验配置和测量记录。当前设置入口、默认模型和候选见 [README](README.md)，近期验证见 [Windows 验收记录](VERIFICATION.md)。

## 运行基准

正式入口的 WebSocket 实际返回 SenseVoiceSmall，CPU，4 个 ASR 推理线程。当前 SenseVoiceSmall 模型目录顶层文件共 936,671,687 字节。检查当前加载的 PyTorch 检查点，917 个张量均为 FP32，未量化。合成实际加载 EdgeTTS，音色为 `zh-CN-XiaoxiaoNeural`，当前速率为 `+0%`。EdgeTTS 是在线合成服务，本机合成线程数不适用。

## 候选和成绩

公开归档体积与完整解包权重分别记录。成绩只填同一台 Windows 的实际测量。听感以用户在正式界面的匿名试听为准。

| 模块 | 版本 | 文件大小 | 准确度或听感 | 中位数 / P90 | CPU / 峰值内存 | 语速 | 是否通过 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| ASR 基准 | SenseVoiceSmall 原版 PyTorch | 936,671,687 字节 | 本轮语料未验证 | 未验证 | 未验证 | 不适用 | 基准 |
| ASR | [X-ASR 中英 160 ms 流式有标点 INT8](https://k2-fsa.github.io/sherpa/onnx/x-asr/index.html) | 169,354,576 字节 | 单条真录音跑通，CER 未验证 | 未验证 | 未验证 | 不适用 | 未验证 |
| ASR | [FireRedASR2-CTC 中英 INT8 2026-02-25](https://k2-fsa.github.io/sherpa/onnx/FireRedAsr/v2-ctc.html) | 775,940,782 字节 | 单条真录音跑通，CER 未验证 | 未验证 | 未验证 | 不适用 | 未验证 |
| ASR | [Qwen3-ASR 0.6B sherpa-onnx INT8 2026-03-25](https://k2-fsa.github.io/sherpa/onnx/qwen3-asr/pretrained.html) | 987,015,675 字节，含前端、编码器、解码器和词表 | 单条真录音跑通，CER 未验证 | 未验证 | 未验证 | 不适用 | 未验证 |
| TTS 基准 | EdgeTTS 在线晓晓 | 在线服务，本机权重不适用 | 本轮盲听未验证 | 未验证 | 未验证 | 后端常速与 +35% | 基准 |
| TTS | [Piper Huayan Medium](https://huggingface.co/rhasspy/piper-voices/tree/main/zh/zh_CN/huayan/medium) | 含发音资源 81,193,981 字节 | 听感未验证 | 未验证 | 未验证 | 常速和快档已生成音频 | 未验证 |
| TTS | [Kokoro 中英 v1.1 INT8](https://k2-fsa.github.io/sherpa/onnx/tts/pretrained_models/kokoro.html) | 含音色及词典 215,227,172 字节 | 使用固定中文女声 zf_001，听感未验证 | 未验证 | 未验证 | 常速和快档已生成音频 | 未验证 |
| TTS | [MOSS-TTS-Nano 100M ONNX](https://github.com/OpenMOSS/MOSS-TTS-Nano) | TTS 和音频编解码器文件共 763,191,513 字节，包含元数据 | 使用上游提供的参考音色 zh_1，听感未验证 | 未验证 | 未验证 | 常速和保持音高的快档已生成音频 | 未验证 |

## 测量口径

- 先在正式入口预热基准，再按各模块完整权重体积排序。每轮只启用一个候选。基准 ASR 的 4 线程用于制定统一 CPU 推理预算，EdgeTTS 的在线服务单列。
- ASR 用相同的 30 条左右真人录音与人工参考文本。最终转写与真实发言结束对齐，记录 CER、关键项错误、无输出和虚构文字。只有准确度提高、延迟中位数下降且 P90 不上升才考虑更换。
- TTS 用约 20 条固定文本。每条从首句提交到实际扬声器首音记录时间。对等响度的匿名样本听清晰度、自然度与信息完整性，再看中位数、P90 及常速和快档。候选在断网条件下测试。
- 只有过线候选做外放与真人插话回归。记录空闲和对话 CPU、整机峰值内存、冷启动，以及发言结束到第一段有效回答的时间。

正式界面底部有「切换语音合成」和「恢复小智基准」。播报候选以临时配置运行，重启后恢复基准。加载失败时保留原配置。

X-ASR、FireRedASR2、Qwen3-ASR 和 Kokoro 官方归档及 Piper 主权重均核对了上游 SHA-256。MOSS 代码为 `dc75ef90620157bc73cd2950614c79b4eba3ee01`，使用 OpenMOSS 发布的 TTS 权重 `1a901c370ea95b087bb36ed0b6e227c51c9801ef` 与音频编解码器 `ceff0d0749bfb3fa2d61149794ec6feef0d1e1ae`。上述功能检查与正式准确率、听感、实听首音和整机验收分别记录。

六款均通过正式入口的切换接口和运行状态检查。三款 ASR 经正式 WebSocket 收到真实录音并出字。三款本机 TTS 已生成常速和快档音频。检查结束后恢复小智基准。

## 新增试用项

[PaddleSpeech 普通话](https://github.com/PaddlePaddle/PaddleSpeech/blob/develop/docs/source/released_model.md) 使用官方 CSMSC FastSpeech2 和 HiFi-GAN ONNX 0.2.0，部署文件共 201,351,964 字节。Windows CPU 4 线程实测生成 24 kHz 的常速与快档音频。普通话转音素在本机处理，快档用 FFmpeg 保持音高变速。实听首音和主观听感仍待对照。

[Qwen3-ASR 1.7B ONNX INT8](https://modelscope.cn/models/zengshuishui/Qwen3-ASR-onnx/tree/master/model_1.7B) 单独列在识别选项中。使用 ModelScope 上的导出权重和配套词表，CPU 推理使用 4 个线程。仅下载 INT8 所需文件，实际约 2.40 GB，已逐文件校验 SHA-256。真实普通话样本可出字，单条解码耗时约 2.81 秒，识别中将「开放」转为了「开饭」。该耗时仅覆盖解码，准确度和端到端延迟仍待对照验收。
