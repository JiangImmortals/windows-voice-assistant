"""CPU inference with PaddleSpeech's published CSMSC ONNX exports."""
import re


class PaddleSpeechTTS:
    sample_rate = 24000

    def __init__(self, root):
        import onnxruntime as ort

        acoustic = root / "fastspeech2_csmsc_onnx_0.2.0"
        vocoder = root / "hifigan_csmsc_onnx_0.2.0"
        paths = (acoustic / "fastspeech2_csmsc.onnx", vocoder / "hifigan_csmsc.onnx")
        vocab = acoustic / "phone_id_map.txt"
        if not all(path.is_file() for path in (*paths, vocab)):
            raise ValueError("PaddleSpeech FastSpeech2 或 HiFi-GAN 权重未安装齐全。")
        self.phones = {
            phone: int(index)
            for phone, index in (line.split() for line in vocab.read_text(encoding="utf-8").splitlines() if line.strip())
        }
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        options.inter_op_num_threads = 1
        self.acoustic, self.vocoder = (
            ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
            for path in paths
        )

    def synthesize(self, text):
        import cn2an
        import numpy as np
        from pypinyin import Style, lazy_pinyin

        text = cn2an.transform(text, "an2cn")
        phone_ids = []
        pause = self.phones["sp"]
        for run in re.findall(r"[\u3400-\u9fff]+|[^\u3400-\u9fff]+", text):
            if not re.match(r"[\u3400-\u9fff]", run):
                if phone_ids and phone_ids[-1] != pause:
                    phone_ids.append(pause)
                continue
            initials = lazy_pinyin(run, style=Style.INITIALS, neutral_tone_with_five=True)
            finals = lazy_pinyin(run, style=Style.FINALS_TONE3, neutral_tone_with_five=True)
            for initial, final in zip(initials, finals):
                if re.fullmatch(r"i[1-5]", final):
                    if initial in {"z", "c", "s"}:
                        final = "i" + final
                    elif initial in {"zh", "ch", "sh", "r"}:
                        final = "ii" + final
                for phone in (initial, final):
                    if phone in self.phones:
                        phone_ids.append(self.phones[phone])
        if not phone_ids:
            raise ValueError("PaddleSpeech 普通话音色未收到可播报的中文。")
        mel, = self.acoustic.run(None, {"text": np.asarray(phone_ids, dtype=np.int64)})
        waveform, = self.vocoder.run(None, {"logmel": mel})
        return waveform.reshape(-1)
