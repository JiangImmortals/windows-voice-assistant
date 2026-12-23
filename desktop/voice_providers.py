"""Registry and contracts for the voice providers available on this installation."""
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from . import store, voice_trials

ASR_DEFAULT = "sensevoice-fp32"
TTS_DEFAULT = "paddlespeech"
SENSEVOICE_ROOT = store.ROOT / "upstream/xiaozhi-esp32-server/main/xiaozhi-server/models/SenseVoiceSmall"
VOICE_ROOT = store.ROOT / "runtime/voice-models"
SENSEVOICE_INT8_ROOT = VOICE_ROOT / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
PARAFORMER_ROOT = VOICE_ROOT / "sherpa-onnx-paraformer-zh-int8-2025-10-07"
DOLPHIN_ROOT = VOICE_ROOT / "sherpa-onnx-dolphin-small-ctc-multi-lang-int8-2025-04-02"


@dataclass(frozen=True)
class Provider:
    label: str
    precision: str
    files: tuple[Path, ...]
    local: bool = True

    def missing(self):
        return [file.name for file in self.files if not file.is_file() or file.stat().st_size == 0]

    def check(self):
        missing = self.missing()
        if missing:
            raise ValueError(f"{self.label} 缺少本地文件：{', '.join(missing[:4])}")

    def describe(self):
        missing = self.missing()
        return {"label": self.label, "precision": self.precision, "local": self.local,
                "installed": not missing, "missing": missing}


@dataclass(frozen=True)
class ASRProvider(Provider):
    upstream_type: str = ""
    model_dir: Path | None = None
    model_type: str = "sense_voice"

    def load(self, upstream, config, factory):
        self.check()
        if self.model_dir:
            config = config | {"model_dir": str(self.model_dir), "model_type": self.model_type}
        elif upstream and type(upstream).__module__.rsplit(".", 1)[-1] == self.upstream_type:
            return upstream
        return factory(self.upstream_type, config, True)


class DolphinProvider(ASRProvider):
    def load(self, upstream, config, factory):
        self.check()
        return load_dolphin(config["output_dir"])


@lru_cache(maxsize=1)
def load_dolphin(output_dir):
    import asyncio
    import numpy as np
    import sherpa_onnx
    from core.providers.asr.base import ASRProviderBase
    from core.providers.asr.dto.dto import InterfaceType

    recognizer = sherpa_onnx.OfflineRecognizer.from_dolphin_ctc(
        model=str(DOLPHIN_ROOT / "model.int8.onnx"), tokens=str(DOLPHIN_ROOT / "tokens.txt"),
        num_threads=2, provider="cpu")
    Path(output_dir).mkdir(parents=True, exist_ok=True)

    def decode(pcm):
        stream = recognizer.create_stream()
        stream.accept_waveform(16000, np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768)
        recognizer.decode_stream(stream)
        return stream.result.text.strip()

    class DolphinASR(ASRProviderBase):
        def __init__(self):
            super().__init__()
            self.output_dir = output_dir
            self.interface_type = InterfaceType.LOCAL

        async def speech_to_text(self, opus_data, session_id, artifacts=None):
            return (await asyncio.to_thread(decode, artifacts.pcm_bytes) if artifacts else ""), None

    return DolphinASR()


@dataclass(frozen=True)
class TTSProvider(Provider):
    key: str = ""

    def describe(self):
        return super().describe() | {
            "voices": self.voices, "rate": True, "pitch": True,
        }

    @property
    def voices(self):
        return voice_trials.speaker_names(self.key)

    def select_voice(self, name):
        return voice_trials.selected_voice(self.key, name)

    def load(self, config, rate, voice):
        self.check()
        return voice_trials.local_tts(self.key, voice_trials.engine(self.key), config, rate, voice)


ASR = {
    ASR_DEFAULT: ASRProvider("SenseVoiceSmall", "FP32", tuple(SENSEVOICE_ROOT / name for name in (
        "model.pt", "config.yaml", "chn_jpn_yue_eng_ko_spectok.bpe.model")), upstream_type="fun_local"),
    "sensevoice-int8": ASRProvider("SenseVoiceSmall", "INT8 ONNX", (
        SENSEVOICE_INT8_ROOT / "model.int8.onnx", SENSEVOICE_INT8_ROOT / "tokens.txt"),
        upstream_type="sherpa_onnx_local", model_dir=SENSEVOICE_INT8_ROOT),
    "paraformer-int8": ASRProvider("阿里 Paraformer 中文", "INT8 ONNX", (
        PARAFORMER_ROOT / "model.int8.onnx", PARAFORMER_ROOT / "tokens.txt"),
        upstream_type="sherpa_onnx_local", model_dir=PARAFORMER_ROOT, model_type="paraformer"),
    "dolphin-int8": DolphinProvider("海天瑞声 × 清华 Dolphin Small CTC", "INT8 ONNX", (
        DOLPHIN_ROOT / "model.int8.onnx", DOLPHIN_ROOT / "tokens.txt")),
}

MOSS = "MOSS-TTS-Nano/models/"
TTS_FILES = {
    "melo": tuple("vits-melo-tts-zh_en/" + name for name in (
        "model.onnx", "tokens.txt", "lexicon.txt", "date.fst", "number.fst", "phone.fst", "new_heteronym.fst")),
    "zipvoice": tuple(voice_trials.ZIPVOICE_DIR + "/" + name for name in (
        "encoder.int8.onnx", "decoder.int8.onnx", "vocos_24khz.onnx", "tokens.txt", "lexicon.txt",
        "espeak-ng-data/phondata", "espeak-ng-data/en_dict", "test_wavs/news-female-2.wav", "test_wavs/prompt.txt")),
    "paddlespeech": ("paddlespeech/fastspeech2_csmsc_onnx_0.2.0/fastspeech2_csmsc.onnx",
                     "paddlespeech/hifigan_csmsc_onnx_0.2.0/hifigan_csmsc.onnx"),
    "piper": tuple("vits-piper-zh_CN-huayan-medium/" + name for name in (
        "zh_CN-huayan-medium.onnx", "tokens.txt", "espeak-ng-data/cmn_dict",
        "espeak-ng-data/phondata", "espeak-ng-data/phonindex", "espeak-ng-data/phontab")),
    "kokoro": tuple("kokoro-int8-multi-lang-v1_1/" + name for name in (
        "model.int8.onnx", "voices.bin", "tokens.txt", "lexicon-us-en.txt", "lexicon-zh.txt",
        "espeak-ng-data/phondata")),
    "moss": (
        "MOSS-TTS-Nano/onnx_tts_runtime.py", "MOSS-TTS-Nano/assets/audio/zh_1.wav",
        *(MOSS + "MOSS-TTS-Nano-100M-ONNX/" + name for name in (
            "browser_poc_manifest.json", "moss_tts_global_shared.data", "moss_tts_local_shared.data",
            "moss_tts_prefill.onnx", "moss_tts_decode_step.onnx", "moss_tts_local_decoder.onnx",
            "moss_tts_local_cached_step.onnx", "moss_tts_local_fixed_sampled_frame.onnx")),
        *(MOSS + "MOSS-Audio-Tokenizer-Nano-ONNX/" + name for name in (
            "codec_browser_onnx_meta.json", "moss_audio_tokenizer_decode_full.onnx",
            "moss_audio_tokenizer_decode_shared.data", "moss_audio_tokenizer_decode_step.onnx",
            "moss_audio_tokenizer_encode.onnx", "moss_audio_tokenizer_encode.data")),
    ),
}
TTS = {key: TTSProvider(voice_trials.OPTIONS[key][1], voice_trials.LOCAL_VOICES[key][1],
                        tuple(VOICE_ROOT / path for path in paths), key=key)
       for key, paths in TTS_FILES.items()}


def select(asr, tts):
    try:
        return ASR[asr], TTS[tts]
    except KeyError as error:
        raise ValueError("所选语音提供器不存在，请重新选择。") from error
