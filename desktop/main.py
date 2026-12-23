import argparse
import asyncio
import base64
import io
import json
import math
import ntpath
import re
import secrets
import shutil
import sqlite3
import time
import wave
from collections import deque
from contextlib import aclosing, asynccontextmanager
from typing import Literal
from uuid import uuid4

import httpx
import numpy as np
import sounddevice as sd
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr, field_validator
from scipy import signal

from . import agent_dispatch, agent_results, conversation_context, extensions, model_settings, store, voice_providers
from .audio import DEVICE_RATE, MIC_RATE, devices, record, resolve
from .dictation import Capture
from .transport import VoiceChat, channel, enrollment_voice_ms, negotiate

PORT = 18780
URL = f"http://127.0.0.1:{PORT}"
operation = asyncio.Lock()
enrolling = False
enrollment_capture = None
dictation = None
result_watch = None
dispatches = {}
dispatch_speech = set()
takeover_workers = {}
takeover_report_lock = asyncio.Lock()
discussion_sessions = set()
agent_mode = False
paused_session = None
resumed_voice_epochs = set()
uncertain_utterance = None
voice_capture_target = None
last_utterance = None


@asynccontextmanager
async def lifespan(_app):
    store.initialize()
    store.interrupt_pending()
    store.interrupt_dispatches()
    store.prune_chat_voice_clips()
    if not store.exists(store.active_session()):
        rows = store.sessions()
        store.active_session(rows[0]["id"] if rows else store.new_session())
    warm = asyncio.create_task(warm_voices())
    cleanup = asyncio.create_task(cleanup_expired_clips())
    try:
        yield
    finally:
        warm.cancel()
        cleanup.cancel()
        await asyncio.gather(warm, cleanup, return_exceptions=True)
        await abort_dictation()
        await stop_result_watch()
        tasks = [*dispatches.values(), *dispatch_speech, *(task for _, task in takeover_workers.values())]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await chat.stop()
        await cancel_turn()


async def cleanup_expired_clips():
    while True:
        await asyncio.sleep(60)
        store.prune_chat_voice_clips()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def local_requests(request: Request, call_next):
    if request.headers.get("host") not in {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}:
        return JSONResponse({"detail": "请从本机正式入口打开。"}, status_code=403)
    path = request.url.path
    static_page = request.method in {"GET", "HEAD"} and (path == "/" or path.startswith("/assets/"))
    if request.headers.get("sec-fetch-site") == "cross-site" and not static_page:
        return JSONResponse({"detail": "跨站请求被拒绝。"}, status_code=403)
    if request.method in {"POST", "PUT", "DELETE", "PATCH"}:
        origin = request.headers.get("origin")
        if origin and origin != f"http://{request.headers['host']}":
            return JSONResponse({"detail": "请求来源不匹配。"}, status_code=403)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


class Settings(BaseModel):
    input: str
    output: str
    rate: Literal["normal", "fast"]
    speech_rate: int | None = Field(default=None, ge=-25, le=60)
    speech_pitch: int | None = Field(default=None, ge=-6, le=6)
    asr: str = Field(default=voice_providers.ASR_DEFAULT, max_length=80)
    tts: str = Field(default=voice_providers.TTS_DEFAULT, max_length=80)
    tts_voice: str = Field(default="", max_length=80)


class Speaker(BaseModel):
    name: str
    owner: bool = False

    @field_validator("name")
    @classmethod
    def valid_name(cls, value):
        value = value.strip()
        if not 1 <= len(value) <= 24 or any(c in value for c in ",，<>\r\n\t"):
            raise ValueError("请填写 1–24 个字符的称呼，避免逗号、尖括号和换行。")
        return value


class ChatClipSelection(BaseModel):
    clip_ids: list[str] = Field(min_length=1, max_length=store.ENROLLMENT_CLIP_LIMIT)


class ChatSpeaker(Speaker, ChatClipSelection):
    pass


class ModelSettings(BaseModel):
    base_url: str = Field(max_length=2048)
    model_name: str = Field(max_length=256)
    api_key: SecretStr | None = None

    def validated(self, *, for_test=False):
        key = self.api_key.get_secret_value() if self.api_key is not None else None
        if key is not None and len(key) > 4096:
            raise ValueError("API 密钥长度超过限制。")
        return model_settings.edited_model(self.base_url, self.model_name, key, for_test=for_test)


loaded_voice = None
turn = None


def queue_voice_event(session, epoch, event):
    global voice_capture_target
    if event['event'] == 'voice_started':
        voice_capture_target = session, epoch, single_binding(session)
        return
    if event['event'] == 'transcript' and voice_capture_target and voice_capture_target[:2] == (session, epoch):
        event = event | {'locked_target': voice_capture_target[2]}
        voice_capture_target = None
    asyncio.create_task(route_voice_event(session, epoch, event))


chat = VoiceChat(queue_voice_event)


def require_session(id_):
    if not store.exists(id_):
        raise HTTPException(404, "找不到这条对话。")


async def stream_model(model, messages):
    headers = {"Authorization": f"Bearer {model.api_key}"} if model.api_key else {}
    request = {"model": model.model_name, "messages": messages, "stream": True}
    async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=12)) as client:
        async with client.stream("POST", model.base_url + "/chat/completions", headers=headers, json=request) as response:
            if response.status_code in {401, 403}:
                raise ValueError("大模型拒绝鉴权，请检查 API 密钥和模型权限。")
            if response.status_code >= 400:
                raise ValueError(f"大模型请求失败（HTTP {response.status_code}），请检查接口地址和模型。")
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    return
                item = json.loads(payload)
                if item.get("error"):
                    raise ValueError("大模型服务在生成时返回错误。")
                for choice in item.get("choices", ()):
                    if choice.get("index", 0) == 0:
                        content = choice.get("delta", {}).get("content")
                        if isinstance(content, str) and content:
                            yield content


async def respond(session, reply, epoch, model, context):
    global turn
    text = ""
    saved_at = 0.0
    result = "complete"
    clock = asyncio.get_running_loop()
    try:
        async for delta in stream_model(model, context):
            text += delta
            if clock.time() - saved_at >= 0.18:
                store.save_message(session, reply, "assistant", text, "streaming")
                saved_at = clock.time()
            chat.speech(session, reply, epoch, "text", delta)
        if not text.strip():
            raise ValueError("大模型没有返回文字。")
        chat.speech(session, reply, epoch, "end")
    except asyncio.CancelledError:
        result = "interrupted"
        raise
    except (ValueError, httpx.HTTPError) as error:
        result = "error"
        chat.error = str(error) if isinstance(error, ValueError) and not isinstance(error, json.JSONDecodeError) else "大模型接口响应异常，请检查网络和配置。"
        chat.speech(session, reply, epoch, "abort")
    finally:
        if text.strip():
            store.save_message(session, reply, "assistant", text, result)
        if turn and turn[0] == reply:
            turn = None


async def cancel_turn():
    global turn
    if turn:
        _, task = turn
        turn = None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def dispatch_bindings(session):
    return json.loads(store.session_options(session).get('agent_bindings', '{}'))


def voice_name_key(text):
    return store.assistant_name_key(text)


def named_targets():
    return [(row['session'], row['name']) for row in store.named_sessions() if row['name'] != store.APP_NAME]


def single_binding(session):
    bindings = dispatch_bindings(session)
    if len(bindings) == 1:
        return next(iter(bindings.items()))
    return None, None


TASK_START = re.compile(r'^(?:(?:麻烦你|麻烦|能不能|可以|请|帮我|再|先|接着|继续)\s*)*(?:把|给|为|在|对|新增|添加|加|改|调|修|重构|检查|测试|运行|执行|写|做|实现|完善|删除|移除|打开|部署|提交|更新|优化|看一下|继续|接着)')
DISCUSSION = re.compile(r'^(?:先聊(?:一)?下|先聊聊|先别派(?:活)?|先别动|只讨论)')


def project_conflict(text, binding):
    cwd = ntpath.normcase(ntpath.normpath(binding.get('cwd', '')))
    for path in re.findall(r'[A-Za-z]:[\\/][^，。！？,\s]+', text):
        requested = ntpath.normcase(ntpath.normpath(path))
        if requested != cwd and not requested.startswith(cwd + '\\'):
            return True
    project = re.match(r'^(?:请|帮我)?(?:在|给|对|为)\s*([^，,。\s]{1,25}?)(?:项目|仓库)', text)
    if project and voice_name_key(project[1]) not in {voice_name_key(ntpath.basename(cwd)), '这个', '当前', '本'}:
        return True
    return False


def retain_utterance(session, epoch, text, reason, agent=None, binding=None):
    id_ = uuid4().hex
    store.dispatch_record(id_, session, text, agent or '待确认', binding and binding['id'], 'retained', reason)
    store.save_message(session, id_ + '-task', 'agent_query', text, 'complete', '你 · 派活')
    store.save_message(session, id_ + '-report', 'agent_result', reason, 'complete', store.APP_NAME)
    queue_dispatch_speech(session, epoch, reason)


async def route_named_dispatch(session, epoch, text, *, voice, locked_target=None):
    cleaned = text.strip(' ，,。！？!?')
    if DISCUSSION.match(cleaned):
        if agent_mode:
            retain_utterance(session, epoch, text, '已保留这句话。要转回本地讨论，请先停止 Agent 对接。')
            return True
        discussion_sessions.add(session)
        return False
    if cleaned in {'开始派活', '继续派活'}:
        discussion_sessions.discard(session)
        queue_dispatch_speech(session, epoch, '可以直接说要做的任务。')
        return True
    prefix = next((word for word in ('切换到', '切到', '切换至') if cleaned.startswith(word)), '')
    addressed = cleaned[len(prefix):].lstrip(' ，,：:')
    parts = re.split(r'[，,：:、]|\s+', addressed, maxsplit=1)
    candidate = parts[0]
    tail = parts[1].strip(' ，,：:') if len(parts) > 1 else ''
    targets = named_targets()
    exact = [row for row in targets if voice_name_key(row[1]) == voice_name_key(addressed)]
    matches = exact or [row for row in targets if voice_name_key(row[1]) == voice_name_key(candidate)]
    if exact:
        tail = ''
    if not matches and len(parts) == 1 and not prefix:
        # ASR sometimes omits the pause between the name and the task.
        prefixed = [(row, addressed[len(row[1]):]) for row in targets if addressed.startswith(row[1])]
        prefixed = [(row, rest) for row, rest in prefixed
                    if TASK_START.match(rest) or agent_dispatch.history_intent(rest)[0] or agent_dispatch.is_status_question(rest)]
        if len(prefixed) == 1:
            matches, tail = [prefixed[0][0]], prefixed[0][1]
        elif prefixed:
            matches = [row for row, _ in prefixed]
    explicitly_addressed = bool(prefix or matches)
    if len(matches) > 1 or prefix and not matches:
        retain_utterance(session, epoch, text, '没有确认唯一的助理，请再说一次名字。任务未发送。')
        return True
    unclear = tail and TASK_START.match(tail) and re.fullmatch(r'[\u3400-\u9fff]{2,6}', candidate) and candidate not in {'好的','好吧','好的呀','那么','接下来','然后','现在','另外','顺便','还有','接着','还有就是'}
    if agent_mode:
        unclear = unclear and bool(re.fullmatch(r'[小阿][\u3400-\u9fff]{1,2}', candidate))
    if not matches and (unclear or re.match(r'^小[\u3400-\u9fff]{1,2}(?=给|把|帮我|请|检查|修改)', addressed)):
        retain_utterance(session, epoch, text, '开头的名字没有听清。你想交给哪个助理？任务未发送。')
        return True

    destination, label = matches[0] if matches else (session, store.assistant_name(session))
    task = tail if matches else text
    agent, binding = locked_target if locked_target is not None and not explicitly_addressed else single_binding(destination)
    if explicitly_addressed:
        if destination != session:
            if store.correction(destination):
                retain_utterance(session, epoch, text, '目标对话还有未处理的转写，任务未发送。')
                return True
            await activate_session(destination, keep_listening=voice or agent_mode)
            epoch = chat.epoch
        discussion_sessions.discard(destination)
        if not task:
            queue_dispatch_speech(destination, epoch, f'已切到{label}。')
            return True
    if DISCUSSION.match(task.strip(' ，,。！？!?')):
        if agent_mode:
            retain_utterance(destination, epoch, text, '已保留这句话。要转回本地讨论，请先停止 Agent 对接。')
            return True
        discussion_sessions.add(destination)
        if destination == session:
            return False
        submit_ordinary_voice(destination, task, {})
        return True
    mode, _ = agent_dispatch.history_intent(task)
    query = bool(mode or agent_dispatch.is_status_question(task.strip(' ，,。！？!?')))
    if binding and agent == 'Codex' and query and not agent_mode and (explicitly_addressed or destination not in discussion_sessions):
        queue_codex_read(destination, epoch, text, binding, mode or 'status', announce=voice)
        return True
    if not agent_mode and not explicitly_addressed and (destination in discussion_sessions or not TASK_START.match(task)):
        return False
    if not agent_mode and not voice and not explicitly_addressed:
        return False
    if not binding:
        if agent_mode or explicitly_addressed or dispatch_bindings(destination):
            retain_utterance(destination, epoch, task, '这个助理还没有唯一的 Agent 会话绑定。任务未发送。')
            return True
        return False
    if agent not in agent_dispatch.SESSION_ADAPTERS:
        retain_utterance(destination, epoch, task, '这个 Agent 的真实会话列表尚未接入，任务未发送。', agent, binding)
        return True
    if project_conflict(task, binding):
        retain_utterance(destination, epoch, task, '任务里提到的项目与当前绑定不一致。要发给哪个项目？任务未发送。', agent, binding)
        return True
    if not agent_mode and not TASK_START.match(task):
        retain_utterance(destination, epoch, task, '没有听清要执行的任务，请再说一次。任务未发送。', agent, binding)
        return True
    queue_takeover(destination, epoch, agent, binding, task, original=text, announce=voice, query=query)
    return True


async def speak_dispatch(session, epoch, text, *, wait_for_quiet=False, pending_id=None, allow_resumed=False):
    # The normal full-duplex TTS queue keeps the rendered PCM in the AEC reference.
    deadline = time.monotonic() + (120 if wait_for_quiet else 10)
    playing = None
    playback_epoch = None
    attempts = 0
    while time.monotonic() < deadline:
        async with operation:
            if chat.session != session or not chat.live:
                return
            if chat.epoch != epoch and not (allow_resumed and epoch in resumed_voice_epochs):
                return
            if playing and playback_epoch != chat.epoch:
                return
            if playing and chat.reply != playing:
                if chat.last_played_reply == playing or attempts >= 2:
                    return
                playing = None
            if not playing and not chat.reply and not chat.voice_active and not chat.partial and chat.phase == 'listening':
                if pending_id and store.dispatch_status(pending_id) not in {'queued', 'preparing', 'submitting', 'running', 'reading'}:
                    return
                reply = uuid4().hex
                if chat.begin(session, reply) is not None:
                    chat.speech(session, reply, chat.epoch, 'text', text)
                    chat.speech(session, reply, chat.epoch, 'end')
                    if not wait_for_quiet:
                        return
                    playing = reply
                    playback_epoch = chat.epoch
                    attempts += 1
        await asyncio.sleep(.25)


def queue_dispatch_speech(session, epoch, text, *, wait_for_quiet=False, pending_id=None, allow_resumed=False):
    if paused_session == session:
        return

    async def play():
        if wait_for_quiet:
            async with takeover_report_lock:
                await speak_dispatch(session, epoch, text, wait_for_quiet=True, allow_resumed=allow_resumed)
        else:
            await speak_dispatch(session, epoch, text, pending_id=pending_id)

    task = asyncio.create_task(play())
    dispatch_speech.add(task)
    task.add_done_callback(dispatch_speech.discard)


async def run_dispatch(id_, session, epoch, agent, binding, task_text, *, takeover=False):
    status, turn_id = 'preparing', None
    acknowledged = False
    last_spoken = None

    def update(next_status, *, turn=None, reply=''):
        nonlocal status, turn_id, acknowledged, last_spoken
        status = next_status
        turn_id = turn or turn_id
        sent = status in {'running', 'waiting', 'completed', 'blocked', 'interrupted'}
        if sent and not acknowledged:
            store.set_session_options(session, {'last_dispatch': json.dumps({'agent': agent, 'binding': binding})})
            acknowledged = True
        spoken = '正在提交，等待目标确认。' if status == 'submitting' else agent_dispatch.summary(agent, status, reply)
        if takeover and status in {'completed', 'failed', 'interrupted', 'blocked'}:
            spoken = agent_dispatch.agent_report(agent, status, reply)
        store.dictation_agent(id_, agent=agent, thread=binding['id'], turn=turn_id, state=status, reply='',
                              summary=spoken, status=status)
        if takeover and store.exists(session):
            terminal = status in {'completed', 'failed', 'interrupted', 'blocked', 'unconfirmed', 'retained'}
            store.save_message(session, id_ + '-report', 'agent_result', spoken,
                               'complete' if terminal else 'loading', agent + ' 会话')
        if takeover and spoken != last_spoken and status in {'completed', 'failed', 'interrupted', 'blocked', 'unconfirmed', 'retained', 'waiting'}:
            last_spoken = spoken
            queue_dispatch_speech(session, epoch, spoken, wait_for_quiet=True, allow_resumed=True)
        elif not takeover and status != 'submitting':
            queue_dispatch_speech(session, epoch, spoken)

    try:
        current = dispatch_bindings(session).get(agent)
        if not current or any(current.get(key) != binding.get(key) for key in ('id', 'connection', 'cwd')):
            raise agent_dispatch.Rejected('保存的绑定已变化，这条任务未发送。')
        async with asyncio.timeout(1800):
            await agent_dispatch.RUNNERS[agent](binding, task_text, update)
    except agent_dispatch.Rejected as error:
        update('retained', reply=str(error))
    except Exception as error:
        explanation = str(error) if type(error) is ValueError else f'{agent} 连接中断或无响应。'
        update('unconfirmed' if status in {'submitting', 'running', 'waiting'} else 'retained', reply=explanation)
    finally:
        if not takeover:
            dispatches.pop((agent, binding['id']), None)


async def run_takeover_queue(target, pending):
    agent, _ = target
    try:
        existing = dispatches.get(target)
        if existing:
            await asyncio.shield(existing)
        while pending:
            id_, session, epoch, binding, text = pending.popleft()
            if not store.exists(session):
                store.dictation_result(id_, status='retained', detail='原对话已删除，任务未发送。')
                continue
            await run_dispatch(id_, session, epoch, agent, binding, text, takeover=True)
    finally:
        takeover_workers.pop(target, None)


def queue_takeover(session, epoch, agent, binding, text, *, original=None, announce=False, query=False):
    id_ = uuid4().hex
    thread = binding['id']
    target = (agent, thread)
    worker = takeover_workers.get(target)
    status = 'queued' if worker or target in dispatches else 'preparing'
    detail = f'上一条 {agent} 任务结束后发送。' if status == 'queued' else f'正在发送到绑定的 {agent} 会话。'
    store.dispatch_record(id_, session, original or text, agent, thread, status, detail)
    store.save_message(session, id_ + '-task', 'agent_query', original or text, 'complete',
                       f'你 → {agent} · {binding.get("name") or thread}')
    store.save_message(session, id_ + '-report', 'agent_result', detail, 'loading', agent + ' 会话')
    if announce:
        if status == 'queued':
            spoken = f'这条已排队，我会按顺序发给 {agent}。'
        elif query:
            spoken = f'我正在把问题发给 {agent}，等它回复后我会简短汇报。'
        else:
            spoken = f'正在发给 {agent}，有结果我会告诉你。'
        queue_dispatch_speech(session, epoch, spoken, pending_id=id_)
    entry = (id_, session, epoch, binding, text)
    if worker:
        worker[0].append(entry)
    else:
        pending = deque([entry])
        takeover_workers[target] = pending, asyncio.create_task(run_takeover_queue(target, pending))


def queue_codex_read(session, epoch, text, binding, mode, *, announce=False):
    key = ('status', session, mode)
    if key in dispatches:
        return False
    id_ = uuid4().hex
    detail = '正在读取绑定的 Codex 会话。'
    store.dispatch_record(id_, session, text, 'Codex', binding['id'], 'reading', detail)
    store.save_message(session, id_ + '-query', 'agent_query', text, 'complete', '你 · 查询 Codex')
    store.save_message(session, id_ + '-result', 'agent_result', detail, 'loading', 'Codex 会话')
    if announce:
        queue_dispatch_speech(session, epoch, '我正在查询绑定的 Codex 会话，稍等一下。', pending_id=id_)
    dispatches[key] = asyncio.create_task(read_dispatch_status(id_, session, binding, epoch, mode))
    return True


async def read_dispatch_status(id_, session, binding, epoch=None, mode='status'):
    turn_id = None
    try:
        turn_id, result = await agent_dispatch.codex_status(binding, mode)
        status = 'read'
    except Exception as error:
        status = 'read_failed'
        result = str(error) if type(error) is ValueError else '连接 Codex 失败，无法读取已绑定的会话。'
    finally:
        if epoch is not None:
            dispatches.pop(('status', session, mode), None)
    store.dictation_agent(id_, agent='Codex', thread=binding['id'], turn=turn_id, state=status, reply='',
                          summary=result, status=status)
    if epoch is not None and store.exists(session):
        store.save_message(session, id_ + '-result', 'agent_result', result, 'complete', 'Codex 会话')
        sections = result.split('\n\n')
        spoken = result
        if len(result) > 140 and mode == 'completed' and len(sections) > 1:
            latest = sections[1].splitlines()[-1].strip()
            spoken = sections[0] + '。最近一轮，' + agent_dispatch.excerpt(latest, 85)
        elif len(result) > 140:
            spoken = agent_dispatch.excerpt(result, 130)
        queue_dispatch_speech(session, epoch, spoken, wait_for_quiet=True, allow_resumed=True)
    return {'status': status, 'summary': result}


async def route_voice_event(session, epoch, event):
    global turn, last_utterance, uncertain_utterance
    async with operation:
        if session != chat.session or epoch != chat.epoch:
            if event.get('event') == 'transcript' and store.exists(session) and event.get('text', '').strip():
                reason = '收音期间暂停了语音，这句话未发送。' if epoch in resumed_voice_epochs else '收音期间切换了会话，这句话未发送。'
                retain_utterance(session, epoch, event['text'], reason)
            return
        if event["event"] == "aborted":
            if turn and turn[0] == event["reply"]:
                await cancel_turn()
            store.interrupt_reply(session, event["reply"])
            return
        text = event["text"].strip()
        if not text:
            return
        if store.correction(session):
            return
        if event.get('utterance') is not None:
            utterance = (session, epoch, event['utterance'])
            if last_utterance and utterance[:2] == last_utterance[:2] and utterance[2] <= last_utterance[2]:
                return
            last_utterance = utterance
        if agent_mode and re.fullmatch(r'[嗯呃额唔]+', text.strip(' ，,。！？!?…')):
            return
        await cancel_turn()
        if chat.reply:
            chat.speech(session, chat.reply, epoch, "abort")
        if uncertain_utterance == (session, epoch):
            uncertain_utterance = None
            retain_utterance(session, epoch, text, '刚才收音时要切换到哪个会话？这句话未发送。')
            return
        if await route_named_dispatch(session, epoch, text, voice=True, locked_target=event.get('locked_target')):
            return
        submit_ordinary_voice(session, text, event)


def submit_ordinary_voice(session, text, event):
    message = uuid4().hex
    store.save_message(session, message, 'user', text, 'complete', event.get('speaker') or store.UNKNOWN,
                       event.get('owner', False))
    if event.get('clip'):
        try:
            store.save_chat_voice_clip(message, base64.b64decode(event['clip'], validate=True))
        except (ValueError, sqlite3.Error):
            pass
    try:
        model = model_settings.saved_model()
        if not model.configured:
            raise ValueError(model_settings.NOT_CONFIGURED)
    except ValueError as error:
        chat.error = str(error)
        return
    start_model_reply(session, model)


def start_model_reply(session, model):
    global turn
    context = conversation_context.build_messages(session, extensions.active_instructions())
    chat.error = ''
    reply = uuid4().hex
    voice_epoch = chat.begin(session, reply)
    turn = (reply, asyncio.create_task(respond(session, reply, voice_epoch, model, context)))


async def reconnect():
    if chat.live:
        await cancel_turn()
        await chat.start(chat.session, store.settings())


def guard_switch_during_speech():
    global uncertain_utterance
    if chat.live and (chat.voice_active or chat.partial):
        uncertain_utterance = (chat.session, chat.epoch)
        raise HTTPException(409, '正在听这句话。请说完后再切换，这句话不会派发。')


async def activate_session(id_, *, keep_listening=True):
    global paused_session, agent_mode
    await cancel_turn()
    live = chat.live and keep_listening
    await chat.stop()
    resumed_voice_epochs.clear()
    if paused_session is not None:
        paused_session = None
        agent_mode = False
    store.active_session(id_)
    if live:
        await chat.start(id_, store.settings())


@app.get("/api/state")
async def state():
    active = store.active_session()
    targets = dispatch_bindings(active)
    agent, binding = single_binding(active)
    return {"sessions": store.sessions(), "active": active, "latest_dispatch": store.latest_dispatch(active),
            "correction": store.correction(active),
            "dispatch_enabled": bool(targets), "discussion": active in discussion_sessions, "agent_mode": agent_mode,
            "dispatch_target": {'agent': agent, 'id': binding['id'], 'name': binding['name']} if binding else None,
            "status": "paused" if paused_session and paused_session == active else chat.phase, "error": chat.error, "enrolling": enrolling,
            "partial": chat.partial, "assistant_name": store.assistant_name(active), "voice_runtime": chat.voice_runtime or loaded_voice,
            "model_configured": model_settings.public_settings()["configured"]}


@app.get("/api/voice/status")
async def voice_status():
    return {"status": "paused" if paused_session else chat.phase, "paused_session": paused_session,
            "listening": chat.audio is not None or enrolling or bool(dictation and not dictation.task.done()),
            "dictating": dictation is not None,
            "enrolling": enrolling, "error": chat.error, "assistant_name": store.APP_NAME}


@app.get("/api/sessions/{id_}")
async def messages(id_: str):
    require_session(id_)
    rows = store.messages(id_)
    targets = store.agent_report_targets(id_) if any(row['role'] == 'agent_result' for row in rows) else {}
    for row in rows:
        if (target := targets.get(row['id'])) and report_link(*target):
            row['open_agent'] = target[0]
    return rows


def report_link(agent, thread_id):
    if agent in agent_dispatch.CONVERSATION_OPENERS:
        try:
            return agent_dispatch.CONVERSATION_OPENERS[agent][0](thread_id)
        except ValueError:
            pass
    return None


@app.post('/api/sessions/{id_}/messages/{message}/open-agent')
async def open_agent_report(id_: str, message: str):
    require_session(id_)
    target = store.agent_report_targets(id_).get(message)
    if not target or not (link := report_link(*target)):
        raise HTTPException(404, '这条简报没有可打开的 Agent 原会话。')
    agent, _ = target
    try:
        agent_dispatch.CONVERSATION_OPENERS[agent][1](link)
    except OSError as error:
        raise HTTPException(409, f'无法打开 {agent} 桌面应用，请检查应用是否已安装。') from error
    return {'ok': True}


@app.post('/api/sessions/{id_}/messages/{message}/replay')
async def replay_report(id_: str, message: str):
    require_session(id_)
    row = next((item for item in store.messages(id_) if item['id'] == message and item['role'] == 'agent_result'
                and item['state'] == 'complete'), None)
    if not row:
        raise HTTPException(404, '没有可回听的结果。')
    content = agent_dispatch.excerpt(row['text'], 150)
    async with operation:
        if chat.live:
            if chat.session != id_:
                raise HTTPException(409, '请先打开这条对话再回听。')
            queue_dispatch_speech(id_, chat.epoch, content, wait_for_quiet=True)
            return {'ok': True}
    if not await speak_agent_result(None, content):
        raise HTTPException(409, '当前无法通过扬声器回听。')
    return {'ok': True}


class SessionDetails(BaseModel):
    title: str = Field(max_length=80)
    note: str = Field(default='', max_length=4000)

    @field_validator('title')
    @classmethod
    def title_is_single_line(cls, value):
        value = value.strip()
        if not value or any(ord(character) < 32 for character in value):
            raise ValueError('请填写一行对话名称。')
        return value


@app.get('/api/sessions/{id_}/details')
async def get_session_details(id_: str):
    details = store.session_details(id_)
    if not details:
        raise HTTPException(404, '找不到这条对话。')
    return details


@app.put('/api/sessions/{id_}/details')
async def change_session_details(id_: str, payload: SessionDetails):
    if not store.update_session_details(id_, payload.title, payload.note):
        raise HTTPException(404, '找不到这条对话。')
    return store.session_details(id_)


class WrittenMessage(BaseModel):
    text: str = Field(max_length=12000)


@app.post('/api/sessions/{id_}/messages')
async def send_written_message(id_: str, payload: WrittenMessage):
    text = payload.text.strip()
    if not text:
        raise HTTPException(422, '请输入要发送的文字。')
    async with operation:
        require_session(id_)
        if id_ != store.active_session():
            raise HTTPException(409, '当前会话已切换，请重新打开这条对话。')
        draft = store.correction(id_) or {}
        if draft.get('agent_context'):
            send_agent_correction(id_, text, json.loads(draft['agent_context']))
            store.discard_correction(id_)
            return {'routed': True}
        if await route_named_dispatch(id_, chat.epoch, text, voice=False):
            await cancel_turn()
            if chat.reply:
                chat.speech(id_, chat.reply, chat.epoch, 'abort')
            store.discard_correction(id_)
            return {'routed': True}
        try:
            model = model_settings.saved_model()
            if not model.configured:
                raise ValueError(model_settings.NOT_CONFIGURED)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        await cancel_turn()
        if chat.reply:
            chat.speech(id_, chat.reply, chat.epoch, 'abort')
        message = uuid4().hex
        store.save_message(id_, message, 'user', text, 'complete', draft.get('speaker') or store.UNKNOWN,
                           draft.get('owner', False), finish_correction=True)
        start_model_reply(id_, model)
    return {'id': message}


def send_agent_correction(session, text, context):
    agent = context['agent']
    binding = dispatch_bindings(session).get(agent)
    if not binding or any(binding.get(key) != context[key] for key in ('id', 'connection', 'cwd')):
        raise HTTPException(409, '原 Agent 目标已变化，修正稿仍在输入框。请恢复原绑定后发送。')
    mode, _ = agent_dispatch.history_intent(text)
    if agent == 'Codex' and (context['kind'] == 'query' or not agent_mode and (
            mode or agent_dispatch.is_status_question(text.rstrip('？?。！!')))):
        if not queue_codex_read(session, chat.epoch, text, binding, mode or 'status'):
            raise HTTPException(409, '上一条查询还在读取，修正稿已保留。')
        return
    if agent not in agent_dispatch.SESSION_ADAPTERS or project_conflict(text, binding):
        raise HTTPException(409, '请确认修正内容与原 Agent 项目一致。修正稿已保留。')
    task = ('更正这条语音转写。\n原转写：' + context['original'] + '\n修正内容：' + text
            if context['follow_up'] else text)
    queue_takeover(session, chat.epoch, agent, binding, task, original=text)


@app.post('/api/sessions/{id_}/messages/{message}/edit-transcript')
async def edit_agent_transcript(id_: str, message: str):
    async with operation:
        if id_ != store.active_session():
            raise HTTPException(409, '当前会话已切换，请重新打开这条对话。')
        if store.correction(id_):
            raise HTTPException(409, '请先处理输入框里已有的修正稿。')
        source = store.agent_correction_source(id_, message)
        if not source:
            raise HTTPException(404, '这条转写已删除或不存在。')
        if not source['conversation'] and source['status'] == 'retained':
            store.save_agent_correction(id_, message, source, None, cancelled=False)
            return {'text': source['text'], 'follow_up': False, 'cancelled': False}
        agent = source['agent']
        binding = dispatch_bindings(id_).get(agent)
        if not binding or binding['id'] != source['conversation']:
            raise HTTPException(409, '原 Agent 目标已变化，请恢复原绑定后再改写。')
        worker = takeover_workers.get((agent, binding['id']))
        pending = next((entry for entry in worker[0] if entry[0] == source['id']), None) if worker else None
        follow_up = not pending and source['kind'] == 'task' and source['status'] not in {'retained', 'edited'}
        context = {key: binding.get(key) for key in ('id', 'connection', 'cwd')}
        context.update(agent=agent, kind=source['kind'], follow_up=follow_up, original=source['text'])
        store.save_agent_correction(id_, message, source, context, cancelled=pending is not None)
        if pending is not None:
            worker[0].remove(pending)
        return {'text': source['text'], 'follow_up': follow_up, 'cancelled': pending is not None}


@app.post('/api/sessions/{id_}/messages/{message}/retract')
async def retract_voice_message(id_: str, message: str):
    async with operation:
        if id_ != store.active_session():
            raise HTTPException(409, '当前会话已切换，请重新打开这条对话。')
        if store.correction(id_):
            raise HTTPException(409, '请先处理输入框里已撤回的文字。')
        target = store.correction_target(id_, message)
        if not target:
            raise HTTPException(404, '这条消息已撤回或不存在。')
        active_reply = turn[0] if turn and target['latest'] else None
        if active_reply:
            await cancel_turn()
        if chat.reply and (chat.reply == active_reply or chat.reply in target['replies']):
            chat.speech(id_, chat.reply, chat.epoch, 'abort')
        store.retract_message(id_, message)
        return store.correction(id_)


@app.delete('/api/sessions/{id_}/correction')
async def drop_correction(id_: str):
    async with operation:
        require_session(id_)
        store.discard_correction(id_)
    return {'ok': True}


class AssistantName(BaseModel):
    name: str = Field(max_length=32)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value):
        value = value.strip()
        if not voice_name_key(value) or value == store.APP_NAME or any(ord(c) < 32 or c in '，,：:、' for c in value):
            raise ValueError("请输入 1–32 个字符的助理名称。")
        return value


def require_unique_name(name, session=None):
    if any(other != session and voice_name_key(label) == voice_name_key(name) for other, label in named_targets()):
        raise HTTPException(409, '这个助理名称已被使用，请换一个。')


@app.post("/api/sessions")
async def create_session(payload: AssistantName | None = None):
    async with operation:
        guard_switch_during_speech()
        if payload:
            require_unique_name(payload.name)
        id_ = store.new_session()
        if payload:
            store.set_session_options(id_, {'assistant_name': payload.name})
        await activate_session(id_)
    return {"id": id_}


@app.post("/api/sessions/{id_}/activate")
async def activate(id_: str):
    async with operation:
        require_session(id_)
        if id_ != store.active_session():
            guard_switch_during_speech()
            await activate_session(id_)
    return {"id": id_}


@app.delete("/api/sessions/{id_}")
async def delete(id_: str):
    async with operation:
        require_session(id_)
        if id_ == store.active_session():
            guard_switch_during_speech()
            remaining = [row for row in store.sessions() if row["id"] != id_]
            await activate_session(remaining[0]["id"] if remaining else store.new_session())
        store.remove_session(id_)
    return {"id": store.active_session()}


@app.post("/api/start")
async def start(direct_agent: bool = False, resume_session: str | None = None, ordinary_chat: bool = False):
    global agent_mode, paused_session
    async with operation:
        if dictation or enrolling:
            raise HTTPException(409, '请先结束 Windows 口述或声纹录入。')
        session = store.active_session()
        if resume_session is not None:
            if resume_session != session or paused_session != session:
                raise HTTPException(409, '这条对话已切换或已停止，请重新打开语音。')
            direct_agent = agent_mode
        try:
            if direct_agent:
                agent, binding = single_binding(session)
                if not binding or agent not in agent_dispatch.SESSION_ADAPTERS:
                    raise ValueError('请先为这个对话绑定一个可用的 Agent 会话。')
                if not agent_mode or not chat.live:
                    guard_switch_during_speech()
                    resolved = await agent_dispatch.SESSION_ADAPTERS[agent]['resolve'](binding['id'])
                    saved_project = ntpath.normcase(ntpath.normpath(binding.get('cwd', '')))
                    resolved_project = ntpath.normcase(ntpath.normpath(resolved.get('cwd', '')))
                    if (binding['id'] != resolved['id'] or saved_project != resolved_project
                            or binding.get('connection') and binding['connection'] != resolved.get('connection')):
                        raise ValueError('Agent 会话或连接已变化，请重新绑定。')
                    if not resolved.get('connection'):
                        raise ValueError('无法确认 Agent 的连接标识。')
                    store.set_session_options(session, {'agent_bindings': json.dumps({agent: resolved})})
            elif not model_settings.saved_model().configured and (ordinary_chat or not dispatch_bindings(session)):
                raise ValueError(model_settings.NOT_CONFIGURED)
            values = store.settings()
            resolve(values)
            if not chat.live or agent_mode != direct_agent:
                guard_switch_during_speech()
                if resume_session is None:
                    await cancel_turn()
                    resumed_voice_epochs.clear()
                await chat.start(session, values)
            agent_mode = direct_agent
            paused_session = None
            if direct_agent:
                discussion_sessions.discard(session)
            elif ordinary_chat:
                discussion_sessions.add(session)
        except (OSError, ValueError, RuntimeError, sd.PortAudioError) as error:
            raise HTTPException(409, str(error)) from error
    return {"status": chat.phase}


@app.post("/api/stop")
async def stop():
    global agent_mode, paused_session
    if enrollment_capture and not enrollment_capture.done():
        enrollment_capture.cancel()
    async with operation:
        await abort_dictation()
        await cancel_turn()
        await chat.stop()
        agent_mode = False
        paused_session = None
        resumed_voice_epochs.clear()
    return {"status": chat.phase}


@app.post("/api/sessions/{id_}/pause")
async def pause(id_: str):
    global paused_session
    async with operation:
        if id_ != store.active_session() or id_ != chat.session or not chat.live:
            raise HTTPException(409, '这条对话当前没有开启语音。')
        resumed_voice_epochs.add(chat.epoch)
        await chat.stop()
        paused_session = id_
    return {"status": "paused"}


def native_request(request: Request):
    token = request.headers.get('x-voice-desktop', '').encode()
    if not secrets.compare_digest(token, store.protocol_token().encode()):
        raise HTTPException(403, '此操作只接受桌面入口。')


class DictationTarget(BaseModel):
    target: str = Field(max_length=180)


class DictationDelivery(BaseModel):
    status: Literal['inserted', 'retained', 'unconfirmed']
    detail: str = Field(max_length=220)


async def abort_dictation():
    global dictation
    if dictation:
        capture, dictation = dictation, None
        capture.task.cancel()
        await asyncio.gather(capture.task, return_exceptions=True)
        if capture.snapshot:
            capture.snapshot.cancel()
            await asyncio.gather(capture.snapshot, return_exceptions=True)
        store.dictation_result(capture.id, status='retained', detail='口述已停止。')


async def resume_after_dictation(capture):
    global dictation
    dictation = None
    if capture.previous_session and capture.previous_session == store.active_session():
        await chat.start(capture.previous_session, store.settings())


def current_capture(id_):
    if not dictation or dictation.id != id_:
        raise HTTPException(409, '这次口述已经结束。')
    return dictation


@app.get('/api/dictations')
async def dictation_history(session: str | None = None):
    if session is not None:
        require_session(session)
    return store.dictations(session)


class AgentBinding(BaseModel):
    id: str = Field(min_length=1, max_length=1024)


def settings_session(session):
    session = store.active_session() if session is None else session
    require_session(session)
    return session


@app.get('/api/agent-bindings')
async def get_agent_bindings(session: str | None = None):
    return dispatch_bindings(settings_session(session))


@app.get('/api/agent-connections')
async def agent_connections():
    return agent_dispatch.connections()


@app.post('/api/agent-bindings/codex/status')
async def check_bound_codex(session: str | None = None):
    session = settings_session(session)
    binding = dispatch_bindings(session).get('Codex')
    if not binding:
        raise HTTPException(409, '这条对话尚未绑定 Codex 会话。')
    id_ = uuid4().hex
    store.dispatch_record(id_, session, '读取已绑定的 Codex 会话', 'Codex', binding['id'], 'reading',
                          '正在读取绑定的 Codex 会话。')
    return await read_dispatch_status(id_, session, binding)


@app.get('/api/agent-bindings/{agent}/sessions')
async def agent_sessions(agent: str):
    adapter = next((item for name, item in agent_dispatch.SESSION_ADAPTERS.items() if name.casefold() == agent.casefold()), None)
    if not adapter:
        raise HTTPException(409, '该 Agent 的真实会话列表尚未接入。')
    try:
        return await adapter['list']()
    except Exception as error:
        raise HTTPException(503, '未能连接 Agent，无法读取已有会话。') from error


@app.put('/api/agent-bindings/{agent}')
async def bind_agent(agent: str, payload: AgentBinding, session: str | None = None):
    session = settings_session(session)
    try:
        adapter = agent_dispatch.SESSION_ADAPTERS.get(agent)
        if not adapter:
            raise ValueError(f'{agent} 的会话列表尚未接入。')
        binding = await adapter['resolve'](payload.id)
        if not binding['cwd']:
            raise ValueError('该会话没有可绑定的项目目录。')
    except (ValueError, OSError, TimeoutError) as error:
        detail = str(error) if type(error) is ValueError and str(error) else '无法验证会话，请检查目录、会话 ID 或 Agent 连接。'
        raise HTTPException(409, detail) from error
    async with operation:
        require_session(session)
        if chat.session == session:
            guard_switch_during_speech()
        bindings = {agent: binding}
        store.set_session_options(session, {'agent_bindings': json.dumps(bindings)})
    return bindings


@app.delete('/api/agent-bindings/{agent}')
async def unbind_agent(agent: str, session: str | None = None):
    async with operation:
        session = settings_session(session)
        if chat.session == session:
            guard_switch_during_speech()
        bindings = dispatch_bindings(session)
        bindings.pop(agent, None)
        store.set_session_options(session, {'agent_bindings': json.dumps(bindings)})
    return bindings


@app.post('/api/dictation', dependencies=[Depends(native_request)])
async def start_dictation(payload: DictationTarget):
    global dictation
    async with operation:
        if dictation or enrolling:
            raise HTTPException(409, '当前正在使用口述或声纹录入。')
        await stop_result_watch()
        settings = store.settings()
        previous_session = chat.session if chat.live else None
        await cancel_turn()
        await chat.stop()
        capture = Capture(uuid4().hex, settings, previous_session)
        store.dictation_record(capture.id, payload.target, 'recording', store.active_session())
        capture.task = asyncio.create_task(capture.pcm())
        capture.binding = agent_results.codex_binding(payload.target)
        if capture.binding:
            capture.snapshot = asyncio.create_task(agent_results.baseline(capture.binding))
        dictation = capture
        return {'id': capture.id}


@app.post('/api/dictation/{id_}/finish', dependencies=[Depends(native_request)])
async def finish_dictation(id_: str):
    async with operation:
        capture = current_capture(id_)
        if capture.text is not None:
            raise HTTPException(409, '口述结果已读取。')
        try:
            capture.text = await capture.finish()
        except Exception as error:
            store.dictation_result(id_, status='retained', detail='本地录音或识别失败。')
            if capture.snapshot:
                capture.snapshot.cancel()
                await asyncio.gather(capture.snapshot, return_exceptions=True)
            await resume_after_dictation(capture)
            raise HTTPException(409, '本地录音或识别失败，请检查设备。') from error
        store.dictation_result(id_, status='retained', transcript=capture.text, detail='转写已保留，尚未确认输入。')
        return {'text': capture.text}


@app.put('/api/dictation/{id_}', dependencies=[Depends(native_request)])
async def complete_dictation(id_: str, payload: DictationDelivery):
    global result_watch
    async with operation:
        capture = current_capture(id_)
        if capture.text is None:
            raise HTTPException(409, '本次转写尚未完成。')
        watching = capture.binding is not None and payload.status == 'inserted'
        detail = '已写入文本框，等待在指定 Codex 会话手动发送。' if watching else payload.detail
        store.dictation_result(id_, status=payload.status, detail=detail)
        if watching:
            result_watch = asyncio.create_task(watch_agent_result(capture))
        elif capture.snapshot:
            capture.snapshot.cancel()
            await asyncio.gather(capture.snapshot, return_exceptions=True)
        await resume_after_dictation(capture)
    return {'ok': True, 'detail': detail}


async def stop_result_watch():
    global result_watch
    if result_watch and not result_watch.done():
        result_watch.cancel()
        await asyncio.gather(result_watch, return_exceptions=True)
    result_watch = None


async def watch_agent_result(capture):
    turn_id = None
    reply = ''
    try:
        original = await capture.snapshot
        async with aclosing(agent_results.results(capture.binding, original, capture.text)) as events:
            async for turn_id, state, reply, summary in events:
                store.dictation_agent(capture.id, thread=capture.binding[1], turn=turn_id,
                                      state=state, reply=reply, summary=summary)
                await speak_agent_result(capture.id, summary)
    except Exception:
        summary = '读不到这次口述对应的 Codex 状态或结果。请在原会话确认。'
        store.dictation_agent(capture.id, thread=capture.binding[1], turn=turn_id,
                              state='unavailable', reply=reply, summary=summary)
        await speak_agent_result(capture.id, summary)


async def speak_agent_result(id_, summary):
    async with operation:
        if chat.live or dictation or enrolling:
            return  # Independent playback has no echo reference while the assistant is listening.
        try:
            values = voice_settings(store.settings())
            async with channel('voice-result', values, max_size=2 * 1024 * 1024) as socket:
                await socket.send(summary)
                wav = await asyncio.wait_for(socket.recv(), 20)
            if isinstance(wav, bytes):
                await asyncio.to_thread(render_preview, wav, values)
                if id_ is not None:
                    store.dictation_spoken(id_, summary)
                return True
        except Exception:
            return


@app.put("/api/assistant-name")
async def set_name(payload: AssistantName, session: str | None = None):
    async with operation:
        session = settings_session(session)
        require_unique_name(payload.name, session)
        store.set_session_options(session, {'assistant_name': payload.name})
    return {"assistant_name": payload.name}


class PromptText(BaseModel):
    text: str = Field(max_length=12000)


class SummaryText(BaseModel):
    text: str = Field(max_length=8000)


class MemoryText(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    enabled: bool = True

    @field_validator("text")
    @classmethod
    def nonempty(cls, value):
        if not (value := value.strip()):
            raise ValueError("请输入记忆内容。")
        return value


class Enabled(BaseModel):
    enabled: bool


@app.get("/api/prompt")
async def current_prompt():
    return conversation_context.prompt()


@app.put("/api/prompt")
async def save_prompt(payload: PromptText):
    return conversation_context.set_prompt(payload.text)


@app.delete("/api/prompt")
async def reset_prompt():
    return conversation_context.set_prompt(None)


@app.get("/api/sessions/{id_}/memory")
async def get_short_memory(id_: str):
    require_session(id_)
    return conversation_context.short_memory(id_)


@app.put("/api/sessions/{id_}/memory")
async def edit_short_memory(id_: str, payload: SummaryText):
    require_session(id_)
    return conversation_context.set_summary(id_, payload.text.strip())


@app.delete("/api/sessions/{id_}/memory")
async def clear_short_memory(id_: str):
    require_session(id_)
    return conversation_context.clear_short(id_)


@app.get("/api/memory")
async def get_long_memory():
    return conversation_context.long_memory()


@app.put("/api/memory")
async def enable_long_memory(payload: Enabled):
    store.set_settings({"long_memory_enabled": str(int(payload.enabled))})
    return conversation_context.long_memory()


@app.post("/api/memory")
async def add_long_memory(payload: MemoryText):
    return conversation_context.save_long(payload.text, payload.enabled)


@app.put("/api/memory/{id_}")
async def edit_long_memory(id_: str, payload: MemoryText):
    try:
        return conversation_context.save_long(payload.text, payload.enabled, id_)
    except KeyError as error:
        raise HTTPException(404, "找不到这条记忆。") from error


@app.delete("/api/memory/{id_}")
async def delete_long_memory(id_: str):
    try:
        return conversation_context.remove_long(id_)
    except KeyError as error:
        raise HTTPException(404, "找不到这条记忆。") from error


@app.put("/api/model")
async def save_model(payload: ModelSettings):
    async with operation:
        try:
            model_settings.save(payload.validated())
        except (ValueError, OSError, sqlite3.Error) as error:
            raise HTTPException(409, str(error)) from error
        chat.error = ""
    return model_settings.public_settings()


@app.post("/api/model/test")
async def check_model(payload: ModelSettings):
    try:
        model = payload.validated(for_test=True)
        async with aclosing(stream_model(model, [{"role": "user", "content": "请只回复：你好"}])) as stream:
            if not await anext(stream, None):
                raise ValueError("大模型没有返回文字。")
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except httpx.ConnectTimeout as error:
        raise HTTPException(409, "连接大模型接口超时，请检查 API 地址和网络。") from error
    except httpx.ReadTimeout as error:
        raise HTTPException(409, "大模型接口 30 秒内没有返回数据。") from error
    except httpx.RemoteProtocolError as error:
        raise HTTPException(409, "大模型接口提前断开了连接，请重试。") from error
    except httpx.HTTPError as error:
        raise HTTPException(409, "无法连接大模型接口，请检查 API 地址和网络。") from error
    return {"ok": True}


async def voice_request(method, path, *, binary=False, **kwargs):
    async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
        try:
            response = await client.request(method, f"{store.VOICE_URL}/{path}",
                                            headers={"Authorization": f"Bearer {store.voice_token()}"},
                                            **kwargs)
            response.raise_for_status()
            return response.content if binary else response.json()
        except httpx.HTTPStatusError as error:
            if method == "DELETE" and error.response.status_code == 404:
                return {"success": True}
            if binary and error.response.status_code == 404:
                raise HTTPException(404, "没有试听样本，请重录。") from error
            raise HTTPException(503, "本机声纹服务未完成操作。") from error
        except httpx.RequestError as error:
            raise HTTPException(503, "本机声纹服务暂不可用。") from error


@app.get("/api/settings")
async def settings():
    try:
        available, _ = devices()
        audio_error = ""
        resolve(store.settings())
    except (ValueError, OSError, sd.PortAudioError) as error:
        available = locals().get("available", {"input": [], "output": []})
        audio_error = str(error)
    try:
        await voice_request("GET", "health", params={"key": store.voice_token()}, timeout=1.5)
        samples = set((await voice_request("GET", "windows/samples", timeout=1.5))["ids"])
        voice_ready = True
    except HTTPException:
        samples = set()
        voice_ready = False
    speakers = [person | {"has_sample": person["id"] in samples} for person in store.speakers()]
    return {"settings": store.settings(), "assistantName": store.assistant_name(store.active_session()), "devices": available, "speakers": speakers,
            "voiceReady": voice_ready, "audioError": audio_error, "model": model_settings.public_settings(),
            "asrChoices": {name: provider.describe() for name, provider in voice_providers.ASR.items()},
            "ttsChoices": {name: provider.describe() | {"pitch": bool(shutil.which("ffmpeg"))}
                           for name, provider in voice_providers.TTS.items()}}


def voice_settings(values):
    asr, tts = voice_providers.select(values["asr"], values["tts"])
    asr.check()
    tts.check()
    if values["speech_pitch"] and not shutil.which("ffmpeg"):
        raise ValueError("缺少 FFmpeg，音高调节不可用。")
    return values | {"tts_voice": tts.select_voice(values["tts_voice"])}


async def voice_runtime(values):
    async with channel("xiaozhi-voice:" + str(uuid4()), values) as socket:
        _, _, runtime = await negotiate(socket, models=True)
        if (runtime["asr_id"], runtime["tts_id"], runtime["tts_voice"]) != (
                values["asr"], values["tts"], values["tts_voice"]):
            raise ValueError("语音服务加载的提供器与所选配置不一致。")
        return runtime


async def warm_voices():
    global loaded_voice
    for _ in range(15):
        try:
            settings = store.settings()
            result = await voice_runtime(voice_settings(settings))
            if store.settings() == settings:
                loaded_voice = result
            return
        except Exception:
            await asyncio.sleep(2)


def render_preview(wav, settings):
    output = resolve(settings)[1]
    with wave.open(io.BytesIO(wav), "rb") as clip:
        rate = clip.getframerate()
        pcm = np.frombuffer(clip.readframes(min(clip.getnframes(), rate * 15)), dtype="<i2")
    if rate != DEVICE_RATE:
        divisor = math.gcd(rate, DEVICE_RATE)
        pcm = signal.resample_poly(pcm.astype(np.float32), DEVICE_RATE // divisor, rate // divisor)
        pcm = pcm.round().clip(-32768, 32767).astype(np.int16)
    channels = min(2, output["channels"])
    with sd.OutputStream(device=output["index"], channels=channels, samplerate=DEVICE_RATE, dtype="int16") as stream:
        stream.write(np.repeat(pcm[:, None], channels, axis=1))


@app.post("/api/preview")
async def preview(payload: Settings):
    async with operation:
        if chat.live:
            raise HTTPException(409, "请先关掉语音，再试听设置。")
        values = store.settings() | payload.model_dump(exclude_none=True)
        try:
            values = voice_settings(values)
            async with channel("voice-preview", values, max_size=2 * 1024 * 1024) as socket:
                wav = await asyncio.wait_for(socket.recv(), 30)
            if isinstance(wav, str):
                raise ValueError(json.loads(wav)["error"])
            await asyncio.to_thread(render_preview, wav, values)
        except Exception as error:
            raise HTTPException(409, f"试听失败。{error}") from error
    return {"ok": True}


@app.put("/api/settings")
async def update_settings(payload: Settings):
    global loaded_voice
    async with operation:
        previous = store.settings()
        values = previous | payload.model_dump(exclude_none=True)
        if payload.speech_rate is None:
            values["speech_rate"] = store.RATES[payload.rate]
        session = chat.session if chat.live else None
        previous_runtime = loaded_voice
        reopened = False
        try:
            values = voice_settings(values)
            input_device, output_device = resolve(values)
            candidate = chat.voice_runtime or loaded_voice
            if any(values[key] != previous[key] for key in ("asr", "tts", "tts_voice")) or not candidate:
                candidate = await voice_runtime(values)
            if (values["input"], values["output"]) != (previous["input"], previous["output"]):
                sd.check_input_settings(device=input_device["index"], channels=1, dtype="int16", samplerate=DEVICE_RATE)
                sd.check_output_settings(device=output_device["index"], channels=min(2, output_device["channels"]),
                                         dtype="int16", samplerate=DEVICE_RATE)
            if session and values != previous:
                reopened = True
                await cancel_turn()
                await chat.start(session, values)
                await chat.wait_started()
            store.set_settings(values)
            loaded_voice = candidate | {"tts_rate": values["speech_rate"], "tts_pitch": values["speech_pitch"]}
        except Exception as error:
            loaded_voice = previous_runtime
            if reopened:
                await chat.start(session, previous)
            reason = str(error) if isinstance(error, (ValueError, OSError, sd.PortAudioError)) else ""
            raise HTTPException(409, f"设置未切换，仍保留上一次配置。{reason or '本机语音模型加载失败。'}") from error
    return {"settings": store.settings()}


def wave_bytes(pcm):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(MIC_RATE)
        wav.writeframes(pcm)
    return buffer.getvalue()


async def register_speaker_sample(id_, pcm):
    try:
        voice_ms = await enrollment_voice_ms(pcm)
    except Exception as error:
        raise HTTPException(503, "本机语音检测暂不可用，请等待后端启动。") from error
    if voice_ms < 1200:
        raise HTTPException(409, "所选样本的人声太短，请使用更长的语音。原有声纹已保留。")
    result = await voice_request(
        "POST", f"windows/register/{id_}",
        files={"file": ("enrollment.wav", wave_bytes(pcm), "audio/wav")},
    )
    if not result.get("success"):
        raise HTTPException(503, "声纹录入失败。原有声纹已保留。")


def selected_chat_pcm(ids):
    if len(set(ids)) != len(ids):
        raise HTTPException(422, "请勿重复选择同一条语音。")
    rows = store.chat_voice_pcm(ids)
    if len(rows) != len(ids):
        raise HTTPException(404, "有语音已过期或被删除，请返回重新选择。")
    return b"".join(row["pcm"] for row in rows)


@app.get("/api/chat-voice-clips")
async def chat_clip_list():
    return {"clips": store.chat_voice_clips(), "limit": store.ENROLLMENT_CLIP_LIMIT,
            "retention_hours": store.CHAT_CLIP_TTL // 3600, "retention_limit": store.CHAT_CLIP_LIMIT}


@app.post("/api/chat-voice-clips/{id_}/preview")
async def chat_clip_preview(id_: str):
    async with operation:
        if chat.live:
            raise HTTPException(409, "请先停止语音，再试听聊天样本。")
        wav = wave_bytes(selected_chat_pcm([id_]))
        try:
            await asyncio.to_thread(render_preview, wav, store.settings())
        except (ValueError, OSError, sd.PortAudioError) as error:
            raise HTTPException(409, "无法在当前扬声器试听。") from error
    return {"ok": True}


@app.post("/api/speakers/from-chat")
async def enroll_from_chat(payload: ChatSpeaker):
    async with operation:
        if any(person["name"] == payload.name for person in store.speakers()):
            raise HTTPException(409, "该称呼已存在。若是同一个人，请打开已有的声纹并更换样本。")
        id_ = uuid4().hex
        await register_speaker_sample(id_, selected_chat_pcm(payload.clip_ids))
        try:
            store.save_speaker(id_, payload.name, payload.owner, payload.clip_ids)
        except sqlite3.Error:
            await voice_request("DELETE", id_)
            raise
        await reconnect()
    return {"id": id_}


@app.post("/api/speakers/{id_}/replace-from-chat")
async def replace_from_chat(id_: str, payload: ChatClipSelection):
    async with operation:
        person = next((person for person in store.speakers() if person["id"] == id_), None)
        if person is None:
            raise HTTPException(404, "该声纹已删除。")
        await register_speaker_sample(id_, selected_chat_pcm(payload.clip_ids))
        store.save_speaker(id_, person["name"], person["owner"], payload.clip_ids)
        await reconnect()
    return {"id": id_}


async def record_speaker(id_):
    global enrolling, enrollment_capture
    try:
        enrollment_capture = asyncio.create_task(record(store.settings(), 5))
        try:
            pcm = await enrollment_capture
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise HTTPException(409, "录入已停止。")
        except (OSError, RuntimeError, ValueError, TimeoutError, sd.PortAudioError) as error:
            raise HTTPException(409, str(error)) from error
        finally:
            enrollment_capture = None
            enrolling = False
        await register_speaker_sample(id_, pcm)
    finally:
        enrolling = False


async def prepare_enrollment():
    global enrolling
    await voice_request("GET", "health", params={"key": store.voice_token()}, timeout=2)
    await cancel_turn()
    await chat.stop()
    enrolling = True


@app.post("/api/speakers")
async def enroll(payload: Speaker):
    async with operation:
        if any(person["name"] == payload.name for person in store.speakers()):
            raise HTTPException(409, "该称呼已存在。")
        id_ = uuid4().hex
        await prepare_enrollment()
        await record_speaker(id_)
        try:
            store.save_speaker(id_, payload.name, payload.owner)
        except sqlite3.Error:
            await voice_request("DELETE", id_)
            raise
    return {"id": id_}


def require_speaker(id_):
    if not any(person["id"] == id_ for person in store.speakers()):
        raise HTTPException(404, "该声纹已删除。")


@app.post("/api/speakers/{id_}/record")
async def rerecord(id_: str):
    async with operation:
        require_speaker(id_)
        await prepare_enrollment()
        await record_speaker(id_)
    return {"id": id_}


@app.post("/api/speakers/{id_}/preview")
async def speaker_preview(id_: str):
    async with operation:
        require_speaker(id_)
        if chat.live:
            raise HTTPException(409, "请先停止语音，再试听声纹样本。")
        wav = await voice_request("GET", f"windows/samples/{id_}", binary=True)
        try:
            await asyncio.to_thread(render_preview, wav, store.settings())
        except (ValueError, OSError, sd.PortAudioError) as error:
            raise HTTPException(409, "无法在当前扬声器试听。") from error
    return {"ok": True}


@app.put("/api/speakers/{id_}")
async def update_speaker(id_: str, payload: Speaker):
    async with operation:
        require_speaker(id_)
        try:
            store.save_speaker(id_, payload.name, payload.owner)
        except sqlite3.IntegrityError as error:
            raise HTTPException(409, "该称呼已存在。") from error
        await reconnect()
    return {"id": id_}


@app.delete("/api/speakers/{id_}")
async def remove_speaker(id_: str):
    async with operation:
        require_speaker(id_)
        await voice_request("DELETE", id_)
        store.remove_speaker(id_)
        await reconnect()
    return {"id": id_}


app.include_router(extensions.router)


frontend = store.ROOT / "frontend/dist"
if frontend.is_dir():
    app.mount("/", StaticFiles(directory=frontend, html=True), name="vue")


async def run_probe():
    store.initialize()
    async with channel("probe") as socket:
        _, rate, _ = await negotiate(socket)
        print(f"上游 WebSocket 已完成 hello 协商，16 kHz PCM 上行、{rate} Hz PCM 下行、60 ms/帧。")


async def run_headless():
    raise RuntimeError("请从正式网页开启语音对话。")


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--probe", action="store_true")
    group.add_argument("--headless", action="store_true")
    args = parser.parse_args()
    if args.probe:
        asyncio.run(run_probe())
    elif args.headless:
        asyncio.run(run_headless())
    else:
        if not frontend.is_dir():
            raise RuntimeError("Vue 前端尚未构建，请先运行 setup.ps1。")
        print(f"语音助手 Windows   {URL}", flush=True)
        uvicorn.run(app, host="127.0.0.1", port=PORT, access_log=False)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass

