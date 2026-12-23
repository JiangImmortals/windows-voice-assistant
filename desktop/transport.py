import asyncio
import json

from sounddevice import PortAudioError
from websockets.exceptions import ConnectionClosed
from websockets.asyncio.client import connect

from . import store
from .audio import DuplexAudio, FRAME_MS, MIC_RATE

DEVICE_ID = "02:00:00:00:00:01"
HELLO = {"type": "hello", "version": 1, "transport": "websocket", "features": {"emoji": False},
         "audio_params": {"format": "pcm", "channels": 1, "sample_rate": MIC_RATE,
                          "frame_duration": FRAME_MS}}


async def negotiate(socket, *, models=False):
    await socket.send(json.dumps(HELLO))
    hello = runtime = None
    async with asyncio.timeout(30 if models else 8):
        while hello is None or (models and runtime is None):
            packet = await socket.recv()
            if isinstance(packet, bytes):
                continue
            message = json.loads(packet)
            if message.get("type") == "hello":
                params = message.get("audio_params", {})
                rate = params.get("sample_rate")
                if (params.get("format") != "pcm" or params.get("channels") != 1
                        or params.get("frame_duration") != FRAME_MS
                        or rate not in (8000, 12000, 16000, 24000, 48000)):
                    raise RuntimeError("小智 WebSocket PCM 协商失败")
                hello = message["session_id"], rate
            elif message.get("event") == "voice_runtime":
                runtime = message
            elif message.get("event") == "voice_load_error":
                raise ValueError(message["text"])
    return (*hello, runtime)


def channel(session, settings=None, max_size=65536):
    headers = {"Device-Id": DEVICE_ID, "Client-Id": session,
               "Authorization": f"Bearer {store.protocol_token()}", "Protocol-Version": "1"}
    if settings is not None:
        headers.update({"Voice-ASR": settings["asr"], "Voice-TTS": settings["tts"],
                        "Voice-Name": json.dumps(settings["tts_voice"]),
                        "Voice-Speech-Rate": str(settings["speech_rate"]),
                        "Voice-Speech-Pitch": str(settings["speech_pitch"])})
    return connect(store.WS_URL, additional_headers=headers, open_timeout=4, close_timeout=0.5,
                   proxy=None, max_size=max_size)


async def enrollment_voice_ms(pcm):
    async with channel("enrollment-vad") as socket:
        await socket.send(pcm)
        result = json.loads(await asyncio.wait_for(socket.recv(), 4))
        return result["voice_ms"]


class VoiceChat:
    def __init__(self, on_event):
        self.on_event = on_event
        self.task = None
        self.audio = None
        self.session = None
        self.reply = None
        self.epoch = 0
        self.phase = "idle"
        self.error = ""
        self.partial = ""
        self.voice_active = False
        self.last_played_reply = None
        self.barge_reply = None
        self.voice_runtime = None
        self.ready = asyncio.Event()
        self.commands = asyncio.Queue()

    @property
    def live(self):
        return bool(self.task and not self.task.done())

    async def start(self, session, settings):
        await self.stop()
        self.ready.clear()
        self.session = session
        self.phase = "connecting"
        self.error = ""
        self.task = asyncio.create_task(self.run(session, settings))

    async def wait_started(self):
        try:
            await asyncio.wait_for(self.ready.wait(), 40)
        except TimeoutError:
            await self.stop()
            raise ValueError("启动语音超时。")
        if not self.audio:
            raise ValueError(self.error or "麦克风未打开。")

    async def stop(self):
        self.epoch += 1
        self.clear()
        if self.live:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.task = None
        self.phase = "idle"
        self.partial = ""
        self.voice_active = False
        self.last_played_reply = None
        self.session = None
        self.barge_reply = None
        self.voice_runtime = None
        self.commands = asyncio.Queue()

    def clear(self):
        self.reply = None
        if self.audio:
            self.audio.clear()

    def begin(self, session, reply):
        if not self.live or not self.voice_runtime or self.session != session or self.reply:
            return None
        self.reply = reply
        self.phase = "thinking"
        self.command("start", reply)
        return self.epoch

    def command(self, state, reply, text=None):
        self.commands.put_nowait({"type": "xiaozhi-tts", "state": state, "session": self.session,
                                  "reply": reply, "text": text})

    def speech(self, session, reply, epoch, state, text=None):
        if self.session != session or self.reply != reply or self.epoch != epoch:
            return
        self.command(state, reply, text)
        if state == "abort":
            self.clear()
            self.phase = "listening"

    async def run(self, session, settings):
        try:
            async with channel("xiaozhi-voice:" + session, settings, max_size=256 * 1024) as socket:
                protocol_id, sample_rate, self.voice_runtime = await negotiate(socket, models=True)
                await socket.send(json.dumps({"type": "listen", "state": "start",
                                              "mode": "realtime", "session_id": protocol_id}))
                self.audio = DuplexAudio(settings, asyncio.get_running_loop())
                self.audio.start()
                self.phase = "listening"
                self.ready.set()
                tasks = [asyncio.create_task(coroutine) for coroutine in (
                    self.send_audio(socket), self.send_speech(socket), self.receive(socket, sample_rate))]
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                    raise RuntimeError("与小智语音后端的连接已结束")
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except ConnectionClosed as error:
            code = error.rcvd.code if error.rcvd else None
            self.error = {1008: "小智语音服务拒绝了当前会话，请刷新页面后重试。",
                          1011: "小智语音服务未能加载所选模型。"}.get(code, "小智语音服务连接已断开，请重新开始交谈。")
        except (OSError, TimeoutError, RuntimeError, ValueError, PortAudioError) as error:
            self.error = str(error) or "小智本地语音服务响应超时"
        except Exception as error:
            self.error = f"语音连接失败（{type(error).__name__}）"
        finally:
            self.clear()
            if self.audio:
                self.audio.close()
                self.audio = None
            self.partial = ""
            self.voice_runtime = None
            self.phase = "idle"
            self.ready.set()

    async def send_audio(self, socket):
        while True:
            await socket.send(await self.audio.frame())

    async def send_speech(self, socket):
        while True:
            command = await self.commands.get()
            if command["reply"] == self.reply or command["state"] == "abort":
                await socket.send(json.dumps(command, ensure_ascii=False))

    async def receive(self, socket, sample_rate):
        async for payload in socket:
            if isinstance(payload, bytes):
                if self.reply and payload[:16].hex() == self.reply:
                    self.phase = "speaking"
                    self.audio.enqueue(payload[16:], sample_rate)
                continue
            message = json.loads(payload)
            if message.get("type") == "desktop" and message.get("session") == self.session:
                event = message["event"]
                if event == "voice_runtime":
                    self.voice_runtime = message
                elif event == "partial":
                    self.partial = message["text"]
                elif event == 'voice_activity':
                    self.voice_active = bool(message['active'])
                    if self.voice_active:
                        self.on_event(self.session, self.epoch, {'event': 'voice_started'})
                elif event == "transcript":
                    self.partial = ""
                    self.on_event(self.session, self.epoch, message)
                elif event == "aborted" and message["reply"] == self.reply:
                    self.clear()
                    self.phase = "listening"
                    self.on_event(self.session, self.epoch, message)
                elif event == "error":
                    self.error = message["text"]
            elif (message.get("type") == "tts" and message.get("state") == "stop"
                  and message.get("reply") == self.reply):
                self.last_played_reply = self.reply
                self.reply = None
                self.phase = "listening"


