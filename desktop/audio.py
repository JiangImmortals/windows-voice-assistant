from collections import deque
from dataclasses import dataclass
import asyncio
import threading

import numpy as np
import sounddevice as sd
from pywebrtc_audio import EchoCanceller
from scipy import signal

DEVICE_RATE = 48000
BLOCK = DEVICE_RATE // 100
MIC_RATE = 16000
FRAME_MS = 60
MIC_FRAME = MIC_RATE * FRAME_MS // 1000 * 2
SILENCE = np.zeros(BLOCK, dtype=np.int16)
LOW_PASS = signal.firwin(63, 7200, fs=DEVICE_RATE)


def devices():
    host, = [item for item in sd.query_hostapis() if item["name"] == "Windows WASAPI"]
    listed = sd.query_devices()
    return {
        kind: [
            {"id": f"{listed[index]['name']}#{index}", "name": listed[index]["name"],
             "index": index, "channels": listed[index][f"max_{kind}_channels"]}
            for index in host["devices"] if listed[index][f"max_{kind}_channels"]
        ]
        for kind in ("input", "output")
    }, host


def resolve(settings):
    available, host = devices()
    selected = []
    for kind in ("input", "output"):
        key = settings[kind]
        matches = [device for device in available[kind] if device["id"] == key]
        if not matches and key:
            previous_name = key.rsplit("#", 1)[0]
            matches = [device for device in available[kind] if device["name"] == previous_name]
        if not key:
            matches = [d for d in available[kind] if d["index"] == host[f"default_{kind}_device"]]
        if len(matches) != 1:
            raise ValueError(f"{'麦克风' if kind == 'input' else '扬声器'}不可用")
        selected.append(matches[0])
    return selected


@dataclass
class RenderFrame:
    dac_time: float
    samples: np.ndarray


class RenderReference:
    """Track the acoustic delay when WASAPI timestamps share a host estimate."""

    def __init__(self):
        self.playback = deque(maxlen=32)
        self.capture = deque(maxlen=9)
        self.estimated_delay = None
        self.next_estimate = 0

    def reset(self):
        self.playback.clear()
        self.capture.clear()
        self.estimated_delay = None
        self.next_estimate = 0

    def align(self, near, played, timing):
        self.playback.append(RenderFrame(timing.outputBufferDacTime, played.copy()))
        self.capture.append(near.copy())
        self.next_estimate -= 1
        if self.next_estimate <= 0 and len(self.capture) == self.capture.maxlen:
            self.update_delay()
            self.next_estimate = 3

        if self.estimated_delay is not None:
            # Keep a short causal tail for AEC3. Sample positions remain
            # contiguous across callback jitter and don't duplicate samples.
            delay = max(0, self.estimated_delay - DEVICE_RATE * 5 // 1000)
            blocks, remainder = divmod(delay, BLOCK)
            if len(self.playback) > blocks + 1:
                right = self.playback[-blocks - 1].samples
                if not remainder:
                    return right
                left = self.playback[-blocks - 2].samples
                return np.concatenate((left[-remainder:], right[:-remainder]))

        reference = np.zeros(BLOCK, dtype=np.int16)
        for frame in reversed(self.playback):
            start = round((frame.dac_time - timing.inputBufferAdcTime) * DEVICE_RATE)
            if start <= -BLOCK:
                break
            if start < BLOCK:
                left, right = max(0, start), min(BLOCK, start + BLOCK)
                reference[left:right] = frame.samples[left - start:right - start]
        return reference

    def update_delay(self):
        if len(self.playback) < len(self.capture) + 2:
            return
        capture = np.concatenate(self.capture).astype(np.float32)
        render = np.concatenate([frame.samples for frame in self.playback]).astype(np.float32)
        if not np.any(render):
            return
        capture -= capture.mean()
        render -= render.mean()
        correlation = signal.correlate(render, capture, mode="valid", method="fft")
        energy = np.concatenate(([0], np.cumsum(render * render, dtype=np.float64)))
        powers = energy[capture.size:] - energy[:-capture.size]
        norm = np.maximum(powers * float(capture @ capture), 1.0)
        confidence = np.abs(correlation) / np.sqrt(norm)
        maximum_delay = DEVICE_RATE // 5
        first = max(0, confidence.size - maximum_delay)
        peak = first + int(np.argmax(confidence[first:]))
        delay = len(render) - len(capture) - peak
        if confidence[peak] >= 0.32:
            if self.estimated_delay is None or abs(delay - self.estimated_delay) > 96:
                self.estimated_delay = delay


class DuplexAudio:
    def __init__(self, settings, loop):
        input_device, output_device = resolve(settings)
        self.loop = loop
        self.playback = deque()
        self.lock = threading.Lock()
        self.pending = np.empty(0, dtype=np.int16)
        self.reference = RenderReference()
        self.canceller = EchoCanceller(sample_rate=DEVICE_RATE, num_channels=1)
        self.filter_state = np.zeros(len(LOW_PASS) - 1)
        self.microphone = asyncio.Queue(maxsize=40)
        self.mic_frame = bytearray()
        self.failure = None
        self.closed = False
        self.stream = sd.Stream(
            samplerate=DEVICE_RATE, blocksize=BLOCK, device=(input_device["index"], output_device["index"]),
            dtype="int16", channels=(1, min(2, output_device["channels"])),
            latency="low", callback=self.callback, finished_callback=self.finished,
        )

    def start(self):
        self.stream.start()

    def finished(self):
        if not self.closed:
            self.failure = "Windows 音频流已停止，请检查麦克风和扬声器"
            self.loop.call_soon_threadsafe(self.deliver, None)

    def clear(self):
        with self.lock:
            self.pending = np.empty(0, dtype=np.int16)
            self.playback.clear()

    def close(self):
        self.closed = True
        try:
            self.stream.abort()
        finally:
            self.stream.close()

    def enqueue(self, data, sample_rate):
        pcm = np.frombuffer(data, dtype="<i2")
        if sample_rate != DEVICE_RATE:
            import math
            divisor = math.gcd(sample_rate, DEVICE_RATE)
            pcm = signal.resample_poly(
                pcm.astype(np.float32), DEVICE_RATE // divisor, sample_rate // divisor
            ).round().clip(-32768, 32767).astype(np.int16)
        with self.lock:
            if len(self.playback) >= 16:
                raise RuntimeError("扬声器播放缓冲区溢出")
            self.playback.append(pcm)

    def pull(self):
        with self.lock:
            while len(self.pending) < BLOCK and self.playback:
                self.pending = np.concatenate((self.pending, self.playback.popleft()))
            if len(self.pending) >= BLOCK:
                output = self.pending[:BLOCK]
                self.pending = self.pending[BLOCK:]
                return output
            if self.pending.size:
                output = np.pad(self.pending, (0, BLOCK - len(self.pending)))
                self.pending = np.empty(0, dtype=np.int16)
                return output
        return SILENCE

    def callback(self, capture, out, frames, timing, status):
        try:
            if frames != BLOCK or not timing.inputBufferAdcTime or not timing.outputBufferDacTime:
                raise RuntimeError("WASAPI 未提供可对齐的 10 毫秒采集和播放时间戳")
            if status.input_overflow or status.output_underflow:
                self.canceller.reset()
                self.reference.reset()
                self.mic_frame.clear()
            played = self.pull()
            out[:] = played[:, None]
            near = np.ascontiguousarray(capture[:, 0])
            far = self.reference.align(near, played, timing)
            cleaned = self.canceller.process(near, far)
            filtered, self.filter_state = signal.lfilter(LOW_PASS, [1.0], cleaned, zi=self.filter_state)
            self.mic_frame.extend(filtered[::3].round().clip(-32768, 32767).astype("<i2").tobytes())
            if len(self.mic_frame) == MIC_FRAME:
                self.loop.call_soon_threadsafe(self.deliver, bytes(self.mic_frame))
                self.mic_frame.clear()
        except Exception as error:
            out.fill(0)
            self.failure = str(error)
            self.loop.call_soon_threadsafe(self.deliver, None)
            raise sd.CallbackAbort from error

    def deliver(self, packet):
        if self.microphone.full():
            self.failure = "麦克风处理超时"
            while not self.microphone.empty():
                self.microphone.get_nowait()
            packet = None
        self.microphone.put_nowait(packet)

    async def frame(self):
        result = await asyncio.wait_for(self.microphone.get(), timeout=5)
        if result is None:
            raise RuntimeError(self.failure or "无法读取麦克风")
        return result


async def record(settings, seconds):
    audio = DuplexAudio(settings, asyncio.get_running_loop())
    try:
        audio.start()
        frames = [await audio.frame() for _ in range(round(seconds * 1000 / FRAME_MS))]
        return b"".join(frames)
    finally:
        audio.close()

