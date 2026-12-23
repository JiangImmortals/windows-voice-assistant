import asyncio
from functools import lru_cache
import io
import subprocess
import sys
import tempfile
from pathlib import Path
import wave

from desktop.store import ROOT

OPTIONS = {
    "baseline": ("", "小智基准"),
    "piper": ("tts", "Piper 华妍 Medium"),
    "paddlespeech": ("tts", "PaddleSpeech 普通话"),
    "kokoro": ("tts", "Kokoro 中英 v1.1"),
    "moss": ("tts", "MOSS-TTS-Nano 100M ONNX"),
    "melo": ("tts", "MyShell MeloTTS 中英"),
    "zipvoice": ("tts", "小米 ZipVoice Distill 中英"),
}

LOCAL_VOICES = {
    "paddlespeech": ("CSMSC 普通话女声", "FP32 ONNX"),
    "piper": ("华妍", "FP32 ONNX"),
    "kokoro": ("zf_001", "INT8 ONNX"),
    "moss": ("上游参考音色 zh_1", "ONNX（精度未核实）"),
    "melo": ("中英女声", "FP32 ONNX"),
    "zipvoice": ("上游新闻女声", "INT8 编解码器 · ONNX"),
}
ZIPVOICE_DIR = "sherpa-onnx-zipvoice-distill-int8-zh-en-emilia"
KOKORO_SPEAKERS = {"zf_001": 3, "zf_002": 4, "zm_010": 59}


def speaker_names(choice):
    return list(KOKORO_SPEAKERS) if choice == "kokoro" else [LOCAL_VOICES[choice][0]]


def selected_voice(choice, requested):
    names = speaker_names(choice)
    if not requested:
        return names[0]
    if requested not in names:
        raise ValueError("所选音色不属于当前合成模型。")
    return requested

MODEL_DIRS = {
    "kokoro": "kokoro-int8-multi-lang-v1_1",
}


def require(model, *items):
    for item in items:
        if not (model / item).is_file():
            raise ValueError(f"本机模型未安装齐全：{item}")


@lru_cache(maxsize=1)
def engine(choice):
    if choice == "baseline":
        return None
    root = ROOT / "runtime/voice-models"
    if choice == "paddlespeech":
        from desktop.paddle_tts import PaddleSpeechTTS
        return PaddleSpeechTTS(root / "paddlespeech")
    if choice == "melo":
        import sherpa_onnx as s
        model = root / "vits-melo-tts-zh_en"
        vits = s.OfflineTtsVitsModelConfig(model=str(model / "model.onnx"),
            tokens=str(model / "tokens.txt"), lexicon=str(model / "lexicon.txt"))
        rules = ",".join(str(model / name) for name in ("date.fst", "number.fst", "phone.fst", "new_heteronym.fst"))
        config = s.OfflineTtsConfig(
            model=s.OfflineTtsModelConfig(vits=vits, num_threads=4, provider="cpu"), rule_fsts=rules)
        return s.OfflineTts(config)
    if choice == "zipvoice":
        import sherpa_onnx as s
        model = root / ZIPVOICE_DIR
        zipvoice = s.OfflineTtsZipvoiceModelConfig(
            tokens=str(model / "tokens.txt"), encoder=str(model / "encoder.int8.onnx"),
            decoder=str(model / "decoder.int8.onnx"), vocoder=str(model / "vocos_24khz.onnx"),
            lexicon=str(model / "lexicon.txt"), data_dir=str(model / "espeak-ng-data"))
        config = s.OfflineTtsConfig(model=s.OfflineTtsModelConfig(zipvoice=zipvoice, num_threads=4, provider="cpu"))
        if not config.validate():
            raise ValueError("ZipVoice 权重或词典配置不完整。")
        return s.OfflineTts(config)
    if choice == "piper":
        model = root / "vits-piper-zh_CN-huayan-medium"
        if not all((model / item).is_file() for item in ("zh_CN-huayan-medium.onnx", "tokens.txt",
                "espeak-ng-data/cmn_dict", "espeak-ng-data/phondata", "espeak-ng-data/phonindex",
                "espeak-ng-data/phontab")):
            raise ValueError("Piper 华妍权重或发音字典尚未完整安装。")
        import sherpa_onnx as s
        vits = s.OfflineTtsVitsModelConfig(model=str(model / "zh_CN-huayan-medium.onnx"),
            tokens=str(model / "tokens.txt"), data_dir=str(model / "espeak-ng-data"))
        config = s.OfflineTtsConfig(model=s.OfflineTtsModelConfig(vits=vits, num_threads=4, provider="cpu"))
        return s.OfflineTts(config)
    if choice == "kokoro":
        import sherpa_onnx as s
        model = root / MODEL_DIRS[choice]
        require(model, "model.int8.onnx", "voices.bin", "tokens.txt", "lexicon-us-en.txt", "lexicon-zh.txt")
        lexicon = ",".join(str(model / name) for name in ("lexicon-us-en.txt", "lexicon-zh.txt"))
        kokoro = s.OfflineTtsKokoroModelConfig(model=str(model / "model.int8.onnx"),
            voices=str(model / "voices.bin"), tokens=str(model / "tokens.txt"),
            data_dir=str(model / "espeak-ng-data"), lexicon=lexicon)
        rule_fsts = ",".join(str(model / name) for name in ("date-zh.fst", "number-zh.fst", "phone-zh.fst")
                             if (model / name).is_file())
        config = s.OfflineTtsConfig(
            model=s.OfflineTtsModelConfig(kokoro=kokoro, num_threads=4, provider="cpu"), rule_fsts=rule_fsts)
        return s.OfflineTts(config)
    if choice == "moss":
        source = root / "MOSS-TTS-Nano"
        models = source / "models"
        require(models / "MOSS-TTS-Nano-100M-ONNX", "browser_poc_manifest.json",
                "moss_tts_global_shared.data", "moss_tts_local_shared.data")
        require(models / "MOSS-Audio-Tokenizer-Nano-ONNX", "codec_browser_onnx_meta.json")
        sys.path.insert(0, str(source))
        try:
            from onnx_tts_runtime import OnnxTtsRuntime
        finally:
            sys.path.remove(str(source))
        return OnnxTtsRuntime(model_dir=models, thread_count=4, execution_provider="cpu")
    raise ValueError("该候选尚未接入本机测试。")


def local_tts(choice, synthesizer, config, rate, requested_voice=""):
    import numpy as np
    from core.providers.tts.base import TTSProviderBase

    speed = 1 + rate / 100
    selected = selected_voice(choice, requested_voice)

    def adjust_speed(data):
        if speed == 1:
            return data
        return subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0",
            "-af", f"atempo={speed}", "-f", "wav", "pipe:1"],
            input=data, capture_output=True, check=True).stdout

    def synthesize(text):
        if choice == "moss":
            source = ROOT / "runtime/voice-models/MOSS-TTS-Nano"
            with tempfile.TemporaryDirectory(dir=ROOT / "runtime") as tmp:
                result = synthesizer.synthesize(text=text, prompt_audio_path=source / "assets/audio/zh_1.wav",
                    output_audio_path=Path(tmp) / "moss.wav", seed=42, enable_wetext=False)
                data = Path(result["audio_path"]).read_bytes()
            return adjust_speed(data)
        if choice == "paddlespeech":
            samples, sample_rate = synthesizer.synthesize(text), synthesizer.sample_rate
        elif choice == "zipvoice":
            audio = synthesizer.generate(text, zipvoice_reference(speed))
            samples, sample_rate = audio.samples, audio.sample_rate
        else:
            audio = synthesizer.generate(text, KOKORO_SPEAKERS.get(selected, 0), speed)
            samples, sample_rate = audio.samples, audio.sample_rate
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            wav.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
            pcm = np.clip(np.asarray(samples) * 32768, -32768, 32767)
            wav.writeframes(pcm.astype("<i2").tobytes())
        data = buffer.getvalue()
        return adjust_speed(data) if choice == "paddlespeech" else data

    class LocalTTS(TTSProviderBase):
        voice = selected

        async def text_to_speak(self, text, output_file):
            return await asyncio.to_thread(synthesize, text)

    return LocalTTS(config, True)


@lru_cache(maxsize=4)
def zipvoice_reference(speed):
    import numpy as np
    from sherpa_onnx import GenerationConfig

    # Use the public reference packaged with this model for every synthesis.
    samples = ROOT / "runtime/voice-models" / ZIPVOICE_DIR / "test_wavs"
    filename = "news-female-2.wav"
    reference = GenerationConfig()
    with wave.open(str(samples / filename), "rb") as wav:
        if wav.getsampwidth() != 2:
            raise ValueError("ZipVoice 自带参考音频格式无效。")
        pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
        reference.reference_audio = pcm[::wav.getnchannels()].astype(np.float32) / 32768
        reference.reference_sample_rate = wav.getframerate()
    prompts = dict(line.split(maxsplit=1) for line in (samples / "prompt.txt").read_text(encoding="utf-8").splitlines() if line)
    reference.reference_text = prompts[filename]
    reference.num_steps = 4
    reference.speed = speed
    return reference
