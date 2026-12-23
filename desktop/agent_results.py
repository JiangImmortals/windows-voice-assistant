"""Read-only Codex results, explicitly bound to one App Server and thread."""
import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from uuid import UUID

from websockets.asyncio.client import connect


def codex_binding(target):
    url = os.getenv('VOICE_CODEX_APP_SERVER', '')
    thread = os.getenv('VOICE_CODEX_THREAD_ID', '')
    if target.casefold() != 'codex.exe' or not url or not thread:
        return None
    try:
        address = urlsplit(url)
        if (address.scheme != 'ws' or address.hostname not in ('127.0.0.1', '::1') or not address.port
                or address.username or address.password or address.fragment or address.query):
            return None
        return url, str(UUID(thread))
    except ValueError:
        return None


@asynccontextmanager
async def codex_reader(binding):
    url, thread = binding
    async with connect(url, proxy=None, open_timeout=3, close_timeout=0.5, max_size=4 * 1024 * 1024) as socket:
        count = 0

        async def request(method, params):
            nonlocal count
            count += 1
            await socket.send(json.dumps({'id': count, 'method': method, 'params': params}))
            async with asyncio.timeout(4):
                while True:
                    response = json.loads(await socket.recv())
                    if response.get('id') == count and 'method' not in response:
                        if 'error' in response:
                            raise ValueError('Codex 未提供此会话的轮次结果。')
                        return response['result']

        await request('initialize', {'clientInfo': {'name': 'windows_voice', 'version': '1.0'}})
        await socket.send(json.dumps({'method': 'initialized'}))

        async def recent():
            result = await request('thread/turns/list', {'threadId': thread, 'limit': 5, 'itemsView': 'full'})
            return result['data']

        yield recent


async def baseline(binding):
    async with codex_reader(binding) as read:
        return {turn['id'] for turn in await read()}


def has_utterance(turn, text):
    users = [item for item in turn.get('items', []) if item.get('type') == 'userMessage']
    return (len(users) == 1 and len(users[0].get('content', [])) == 1
            and users[0]['content'][0].get('type') == 'text' and users[0]['content'][0].get('text') == text)


def short_prose(text):
    fenced = re.sub(r'```[\s\S]*?(?:```|$)|`[^`]*`', '', text)
    for line in fenced.splitlines():
        if line.startswith(('    ', '\t', 'diff ', 'Traceback ', '{', '[', '$ ')):
            continue
        line = line.strip(' \t#>-*')
        if not re.search(r'[\u3400-\u9fff]', line) or re.search(r'[/\\{}<>=]|\b(INFO|ERROR|DEBUG|WARN)\b', line):
            continue
        sentence = re.split(r'[。！？]', line, maxsplit=1)[0].strip()
        if 5 <= len(sentence) <= 72:
            return sentence + '。'
    return ''


def format_result(turn):
    state = turn['status']
    replies = [item['text'] for item in turn.get('items', []) if item.get('type') == 'agentMessage' and item.get('text')]
    reply = '\n\n'.join(replies)
    if state == 'inProgress':
        return reply, 'Codex 正在处理这条口述。' + (short_prose(replies[-1]) if replies else '尚无可播报的进度。')
    if state == 'completed':
        prose = short_prose(replies[-1]) if replies else ''
        return reply, 'Codex 已结束这轮任务。' + ('它报告，' + prose if prose else '请查看文字结果。')
    if state == 'interrupted':
        return reply, 'Codex 的任务已中断，请查看会话决定是否继续。'
    error = (turn.get('error') or {}).get('message') or ''
    return '\n\n'.join(part for part in (reply, error) if part), 'Codex 报告任务失败。' + (short_prose(error) or '请在会话里查看错误。')


async def results(binding, old_turns, transcript):
    turn_id = None
    seen = set()
    async with codex_reader(binding) as read:
        for _ in range(150):
            turns = await read()
            if turn_id is None:
                candidates = [t for t in turns if t['id'] not in old_turns and has_utterance(t, transcript)]
                if len(candidates) > 1:
                    raise ValueError('出现多轮相同文字，无法确认对应任务。')
                if candidates:
                    turn_id = candidates[0]['id']
            turn = next((t for t in turns if t['id'] == turn_id), None)
            if turn and turn.get('status') in ('inProgress', 'completed', 'failed', 'interrupted'):
                state = turn['status']
                if state not in seen:
                    seen.add(state)
                    yield turn_id, state, *format_result(turn)
                if state != 'inProgress':
                    return
            await asyncio.sleep(2)
    raise TimeoutError('未能读取到对应任务的新状态。')
