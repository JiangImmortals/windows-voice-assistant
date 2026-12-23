"""Local microphone capture and final transcription, independent of chat."""
import asyncio
import json

from . import store
from .audio import DuplexAudio, FRAME_MS
from .transport import channel


class Capture:
    def __init__(self, id_, settings, previous_session):
        self.id = id_
        self.settings = settings
        self.previous_session = previous_session
        self.done = asyncio.Event()
        self.task = None
        self.text = None
        self.binding = None
        self.snapshot = None

    async def pcm(self):
        audio = DuplexAudio(self.settings, asyncio.get_running_loop())
        frames = []
        try:
            audio.start()
            for _ in range(store.DICTATION_SECONDS * 1000 // FRAME_MS):
                if self.done.is_set():
                    break
                frames.append(await audio.frame())
        finally:
            audio.close()
        return b''.join(frames)

    async def finish(self):
        self.done.set()
        pcm = await self.task
        if not pcm:
            return ''
        async with channel('windows-dictation', self.settings) as socket:
            await socket.send(pcm)
            result = json.loads(await asyncio.wait_for(socket.recv(), 22))
        if result.get('error'):
            raise ValueError(result['error'])
        return result['text']
