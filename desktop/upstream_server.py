"""Windows connection adapter. Imports the locked upstream server directly."""
import asyncio
import base64
import contextlib
import json
import os
import secrets
import subprocess
import sys
from uuid import UUID, uuid4

from desktop import store, voice_providers

SOURCE = store.ROOT / "upstream/xiaozhi-esp32-server/main/xiaozhi-server"


async def shift_pitch(audio, semitones):
    sample_rate = 24000
    shifted_rate = round(sample_rate * 2 ** (semitones / 12))
    # Resampling shifts pitch and tempo together. Compensate for the tempo change.
    filters = (f"aresample={sample_rate},asetrate={shifted_rate},"
               f"aresample={sample_rate},atempo={sample_rate / shifted_rate}")
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-i", "pipe:0", "-af", filters,
        "-ac", "1", "-f", "wav", "pipe:1", stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        result, _ = await process.communicate(audio)
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise
    if process.returncode or not result:
        raise RuntimeError("播报音高处理失败，请检查 FFmpeg。")
    return result


def main():
    store.initialize()
    os.chdir(SOURCE)
    sys.path.insert(0, str(SOURCE))
    from config.config_loader import load_config
    from loguru import logger

    config = asyncio.run(load_config())
    config["server"].update(ip="127.0.0.1", port=18000, auth_key=uuid4().hex)
    config["server"]["auth"]["enabled"] = False
    config["selected_module"].pop("LLM", None)
    try:
        voice_providers.ASR[voice_providers.ASR_DEFAULT].check()
    except ValueError as error:
        raise RuntimeError(str(error)) from error
    config["selected_module"]["Intent"] = "nointent"
    config["voiceprint"]["speakers"] = []
    config["prompt"] = ""
    config["delete_audio"] = True
    config["end_prompt"] = {"enable": False}
    config["close_connection_no_voice_time"] = 86400
    config["enable_wakeup_words_response_cache"] = False

    # Upstream setup_logging installs a file sink and logs transcripts.
    # Keep only fixed status messages from this launcher.
    import config.logger as upstream_logger
    upstream_logger._logger_initialized = True
    logger.remove()
    from core import websocket_server
    from core.connection import ConnectionHandler
    from core.handle.abortHandle import handleAbortMessage
    from core.handle import sendAudioHandle
    from core.providers.asr import base as asr_base
    from core.utils.asr import create_instance as create_asr
    from core.providers.tts.dto.dto import ContentType, SentenceType, TTSMessageDTO

    original_audio = asr_base.handleAudioMessage
    original_stop = asr_base.ASRProviderBase.handle_voice_stop
    asr_lock = asyncio.Lock()

    async def final_recognition(provider, conn, audio):
        async with asr_lock:
            conn.final_audio = audio
            try:
                await original_stop(provider, conn, audio)
            finally:
                conn.final_audio = ()

    async def preview(conn, utterance, frames):
        if asr_lock.locked():
            return
        async with asr_lock:
            result, _ = await conn.asr.speech_to_text_wrapper(frames, conn.session_id)
        text = result.get("content", "") if isinstance(result, dict) else result
        if text and conn.utterance == utterance and conn.client_have_voice and not conn.stop_event.is_set():
            await conn.emit("partial", text=text)

    async def audio_input(conn, frame):
        had_voice = conn.client_have_voice
        await original_audio(conn, frame)
        if not conn.voice_session:
            return
        if not had_voice and conn.client_have_voice:
            conn.utterance += 1
            await conn.emit('voice_activity', active=True)
        elif had_voice and not conn.client_have_voice:
            await conn.emit('voice_activity', active=False)
            await conn.emit("partial", text="")
        frames = len(conn.asr_audio)
        if (conn.client_have_voice and frames >= 20 and frames % 20 == 0
                and (conn.preview is None or conn.preview.done())):
            conn.preview = asyncio.create_task(preview(conn, conn.utterance, conn.asr_audio[:]))
            conn.preview.add_done_callback(lambda task: None if task.cancelled() else task.exception())

    asr_base.handleAudioMessage = audio_input
    asr_base.ASRProviderBase.handle_voice_stop = final_recognition

    original_send = sendAudioHandle._do_send_audio

    async def tagged_audio(conn, packet, flow):
        if not conn.voice_session:
            await original_send(conn, packet, flow)
            return
        reply = flow["sentence_id"]
        if reply == conn.voice_reply == conn.sentence_id and not conn.client_abort:
            await conn.raw.send(bytes.fromhex(reply) + packet)
            flow["packet_count"] += 1
            flow["sequence"] += 1

    sendAudioHandle._do_send_audio = tagged_audio

    async def start_recognized_chat(conn, text, speaker=None):
        if conn.stop_event.is_set():
            return
        if conn.client_is_speaking:
            await handleAbortMessage(conn)
        conn.utterance += 1
        try:
            result = json.loads(text)
            if not isinstance(result, dict) or "content" not in result:
                result = {"content": text}
        except json.JSONDecodeError:
            result = {"content": text}
        identity = next((record for record in store.speakers()
                         if speaker and record["id"] == speaker.speaker_id), None)
        # Reuse the exact finalized, echo-cancelled microphone segment sent to ASR.
        pcm = b"".join(conn.final_audio)[:store.CHAT_CLIP_BYTES]
        pcm = pcm[:len(pcm) // 1920 * 1920]
        await conn.emit("transcript", text=result["content"],
                        utterance=conn.utterance,
                        speaker=identity["name"] if identity else store.UNKNOWN,
                        owner=bool(identity and identity["owner"]),
                        clip=base64.b64encode(pcm).decode("ascii"))

    asr_base.startToChat = start_recognized_chat

    class Socket:
        def __init__(self, raw, conn):
            self.raw, self.conn = raw, conn

        def __getattr__(self, name):
            return getattr(self.raw, name)

        def __aiter__(self):
            return self.raw.__aiter__()

        async def send(self, payload):
            if isinstance(payload, str):
                message = json.loads(payload)
                if message.get("type") == "tts" and message.get("state") == "stop":
                    if self.conn.client_abort:
                        await self.conn.emit("aborted", reply=self.conn.voice_reply)
                    elif self.conn.tts_failed_for == self.conn.sentence_id:
                        await self.conn.emit("error", text="播报生成失败，请检查语音合成服务或音频设置。")
                    if self.conn.voice_session:
                        message["reply"] = self.conn.voice_reply
                        payload = json.dumps(message)
            await self.raw.send(payload)

    class DesktopConnection(ConnectionHandler):
        def __init__(self, *args):
            self.generation = 0
            self.aborted = False
            self.tts_failed_for = False
            self.raw = None
            self.synthesis = None
            self.voice_load_error = ""
            self.voice_session = None
            self.voice_reply = None
            self.utterance = 0
            self.preview = None
            self.final_audio = ()
            super().__init__(*args)

        @property
        def client_abort(self):
            return self.aborted

        @client_abort.setter
        def client_abort(self, value):
            self.aborted = bool(value)
            if value:
                self.generation += 1
                self.sentence_id = uuid4().hex
                if self.synthesis:
                    loop, task = self.synthesis
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(task.cancel)

        async def emit(self, event, **payload):
            await self.raw.send(json.dumps({"type": "desktop", "event": event,
                                            "session": self.voice_session, **payload}, ensure_ascii=False))

        def thread_event(self, event, **payload):
            generation = self.generation

            async def send_if_current():
                if not self.stop_event.is_set() and self.generation == generation:
                    await self.emit(event, **payload)

            asyncio.run_coroutine_threadsafe(send_if_current(), self.loop)

        async def handle_connection(self, ws):
            key = ws.request.headers.get("client-id")
            if ws.request.path != "/xiaozhi/v1/" or ws.request.headers.get("device-id") != "02:00:00:00:00:01":
                await ws.close(code=1008)
                return
            authorization = ws.request.headers.get("authorization", "")
            if not secrets.compare_digest(authorization.encode(), f"Bearer {store.protocol_token()}".encode()):
                await ws.close(code=1008)
                return
            if key == "enrollment-vad":
                await self.check_enrollment(ws)
                return
            self.asr_key = ws.request.headers.get("voice-asr", voice_providers.ASR_DEFAULT)
            if key == "windows-dictation":
                await self.dictation(ws)
                return
            self.tts_key = ws.request.headers.get("voice-tts", voice_providers.TTS_DEFAULT)
            try:
                self.asr_spec, self.tts_spec = voice_providers.select(self.asr_key, self.tts_key)
                voice = json.loads(ws.request.headers.get("voice-name", '""'))
                self.tts_voice = self.tts_spec.select_voice(voice)
                self.output_settings = store.settings()
                for field, minimum, maximum in (("speech_rate", -25, 60), ("speech_pitch", -6, 6)):
                    header = ws.request.headers.get("voice-" + field.replace("_", "-"))
                    if header is not None:
                        self.output_settings[field] = max(minimum, min(maximum, int(header)))
                self.asr_spec.check()
                self.tts_spec.check()
            except (ValueError, OSError) as error:
                await ws.close(code=1011, reason="Voice provider unavailable")
                self.executor.shutdown(wait=False)
                return
            if key in ('voice-preview', 'voice-result'):
                try:
                    rate, pitch = (self.output_settings[field] for field in ("speech_rate", "speech_pitch"))
                    tts = await asyncio.to_thread(self.tts_spec.load, {"output_dir": "tmp"}, rate, self.tts_voice)
                    sentence = "你好，这是当前音色、语速和音高的试听。"
                    if key == 'voice-result':
                        sentence = await asyncio.wait_for(ws.recv(), 4)
                        if not isinstance(sentence, str) or not 0 < len(sentence) <= 140:
                            raise ValueError('无效的结果摘要。')
                    wav = await tts.text_to_speak(sentence, None)
                    await ws.send(await shift_pitch(wav, pitch) if pitch else wav)
                except Exception:
                    await ws.send(json.dumps({"error": "本机试听失败，请检查合成模型和音频设置。"}, ensure_ascii=False))
                finally:
                    self.executor.shutdown(wait=False)
                return
            if key != "probe":
                prefix, _, session = (key or "").partition(":")
                try:
                    parsed = UUID(session)
                except ValueError:
                    await ws.close(code=1008)
                    self.executor.shutdown(wait=False)
                    return
                if prefix != "xiaozhi-voice" or session not in {parsed.hex, str(parsed)}:
                    await ws.close(code=1008)
                    self.executor.shutdown(wait=False)
                    return
                self.voice_session = session
            self.raw = ws
            # Sound entering the upstream server has already passed through Windows AEC.
            self.client_aec = True
            people = store.speakers()
            self.config["voiceprint"].update(
                url=f"{store.VOICE_URL}?key={store.voice_token()}" if people else "",
                speakers=[f"{person['id']},{person['name']}," +
                          ("此人的身份标记为主人" if person["owner"] else "已录入声纹")
                          for person in people],
            )
            await super().handle_connection(Socket(ws, self))

        async def dictation(self, ws):
            try:
                pcm = await asyncio.wait_for(ws.recv(), 4)
                if not isinstance(pcm, bytes) or not 0 < len(pcm) <= store.DICTATION_SECONDS * 32000 or len(pcm) % 1920:
                    raise ValueError("口述音频无效。")
                self.asr_spec = voice_providers.ASR[self.asr_key]
                if not self.asr_spec.local:
                    raise ValueError("口述需要本地识别模型。")
                voiced = any(self._vad.is_vad(self, pcm[offset:offset + 1920])
                             for offset in range(0, len(pcm), 1920))
                result = ''
                if voiced:
                    async with asr_lock:
                        asr = await asyncio.to_thread(self._initialize_asr)
                        result, _ = await asr.speech_to_text_wrapper([pcm], self.session_id)
                await ws.send(json.dumps({'text': result.get('content', '') if isinstance(result, dict) else result or ''}, ensure_ascii=False))
            except Exception:
                await ws.send(json.dumps({'error': '本地口述识别失败，请检查语音模型。'}, ensure_ascii=False))
            finally:
                self._vad.release_conn_resources(self)
                self.executor.shutdown(wait=False)

        async def _route_message(self, message):
            if self.voice_session and isinstance(message, str):
                data = json.loads(message)
                kind = data.get("type")
                if kind == "xiaozhi-tts":
                    await self.route_speech(data)
                    return
            await super()._route_message(message)

        async def route_speech(self, data):
            reply, state = data.get("reply"), data.get("state")
            if data.get("session") != self.voice_session or not self.tts:
                return
            if not isinstance(reply, str) or len(reply) != 32 or UUID(reply).hex != reply:
                return
            if state == "start":
                if self.client_is_speaking or (self.client_have_voice and not self.client_voice_stop):
                    await self.emit("aborted", reply=reply)
                    return
                self.voice_reply = self.sentence_id = reply
                self.client_abort = False
                self.client_is_speaking = True
                sentence = SentenceType.FIRST
            elif reply != self.voice_reply or self.client_abort:
                return
            elif state == "abort":
                await handleAbortMessage(self)
                return
            elif state == "text":
                sentence = SentenceType.MIDDLE
            elif state == "end":
                sentence = SentenceType.LAST
            else:
                return
            self.tts.tts_text_queue.put(TTSMessageDTO(sentence_id=reply, sentence_type=sentence,
                content_type=ContentType.TEXT if state == "text" else ContentType.ACTION,
                content_detail=data.get("text", "")))

        async def check_enrollment(self, ws):
            frame_bytes = 1920
            try:
                pcm = await asyncio.wait_for(ws.recv(), 4)
                if (not isinstance(pcm, bytes) or not 0 < len(pcm) <= store.CHAT_CLIP_BYTES * store.ENROLLMENT_CLIP_LIMIT
                        or len(pcm) % frame_bytes):
                    await ws.close(code=1003)
                    return
                voiced = sum(
                    bool(self._vad.is_vad(self, pcm[offset:offset + frame_bytes]))
                    for offset in range(0, len(pcm), frame_bytes)
                )
                await ws.send(json.dumps({"voice_ms": voiced * 60}))
            finally:
                self._vad.release_conn_resources(self)
                self.executor.shutdown(wait=False)

        def _initialize_voiceprint(self):
            if self.config["voiceprint"]["speakers"]:
                super()._initialize_voiceprint()

        def _initialize_components(self):
            super()._initialize_components()
            asr = self.asr if self._asr_ready else None
            tts = self.tts
            if not asr or not tts or not getattr(tts, "voice", None):
                self.thread_event("voice_load_error", text=self.voice_load_error or "本机语音模型初始化失败。")
                return
            model_options = getattr(getattr(asr, "model", None), "kwargs", {})
            self.thread_event("voice_runtime", asr_id=self.asr_key, tts_id=self.tts_key,
                              asr=self.asr_spec.label, asr_precision=self.asr_spec.precision,
                              asr_online=not self.asr_spec.local, asr_device=str(model_options.get("device", "")),
                              asr_threads=model_options.get("ncpu"), tts=self.tts_spec.label,
                              tts_voice=tts.voice, tts_rate=self.output_settings["speech_rate"],
                              tts_precision=self.tts_spec.precision, tts_pitch=self.output_settings["speech_pitch"],
                              tts_online=not self.tts_spec.local)

        def _initialize_asr(self):
            config = self.config["ASR"][self.config["selected_module"]["ASR"]]
            return self.asr_spec.load(self._asr, config, create_asr)

        def _initialize_tts(self):
            try:
                tts = self.tts_spec.load({"output_dir": "tmp"}, self.output_settings["speech_rate"], self.tts_voice)
            except ValueError as error:
                self.voice_load_error = str(error)
                raise
            synthesize = tts.text_to_speak
            pitch = self.output_settings["speech_pitch"]
            if pitch:
                tts.audio_file_type = "wav"

            async def text_to_speak(text, path):
                sentence = getattr(tts, "current_sentence_id", None)
                if self.aborted or sentence != self.sentence_id:
                    return None
                self.synthesis = (asyncio.get_running_loop(), asyncio.current_task())
                try:
                    result = await synthesize(text, path)
                    if result and pitch:
                        result = await shift_pitch(result, pitch)
                except asyncio.CancelledError:
                    return None
                except Exception:
                    self.tts_failed_for = sentence
                    raise
                finally:
                    self.synthesis = None
                if self.aborted or sentence != self.sentence_id:
                    return None
                if self.tts_failed_for == sentence:
                    self.tts_failed_for = None
                return result

            tts.text_to_speak = text_to_speak
            return tts

        async def close(self, ws=None):
            self.client_abort = True
            await super().close(ws)

    websocket_server.ConnectionHandler = DesktopConnection
    print("正在加载上游 Silero VAD 和 SenseVoiceSmall（CPU）", flush=True)
    server = websocket_server.WebSocketServer(config)
    if server._asr is None:
        print("SenseVoiceSmall 未预载。首次连接将加载本地模型。", flush=True)
    print("小智上游 WebSocket 正在启动（本机 18000）", flush=True)
    asyncio.run(server.start())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass

