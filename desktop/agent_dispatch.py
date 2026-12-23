"""Send one voice task to an explicitly selected, existing Agent session."""
import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from uuid import UUID

from websockets.asyncio.client import connect

from .agent_results import codex_binding, short_prose

NAMES = ('Codex', 'Pi', 'Claude')
ADDRESS = re.compile(r'^(?:请(?:让)?\s*|让\s*)?(Code\s*X|Pi|Claude)', re.I)
CONTINUE = {'接着做', '继续做', '接着继续'}
STATUS_QUESTION = re.compile(r'^(?:(?:请|帮我|给我)\s*)?(?:(?:看|查|读)(?:看|一下)?\s*)?'
    r'(?:(?:你|它|Codex)(?:之前|刚才|正在|现在|目前)?|之前|刚才|正在|现在|目前)?'
    r'(?:在?干(?:什么|嘛)(?:呢|了)?|在?做(?:什么|啥)(?:呢|了)?|(?:最新|上次|当前|这轮|上一轮|任务)?'
    r'(?:做了什么|进度(?:怎么样|如何|到哪了)?|状态(?:怎么样|如何)?|结果|做完了吗?|做到哪了|完成了吗?)|会话(?:信息|进度)|最近(?:任务|一轮))$', re.I)
CODEX_WORD = re.compile(r'(?<![a-z0-9])code\s*x(?![a-z0-9])', re.I)
HISTORY_REQUEST = re.compile(r'^(?:(?:请|麻烦|能不能)\s*)?(?:帮我|把|将|给我|告诉我|整理|汇总|总结|发我|发给我|转述|念|读|看看|查)')
HISTORY_DELIVERY = re.compile(r'发(?:送)?给我|发我|给我|告诉我|转述|汇总|总结|整理|念|读|查|看看')
REPORT_REQUEST = re.compile(r'^(?:请|麻烦|能不能)?(?:你|帮我|给我)?(?:汇报|报告|回顾|梳理|汇总|总结|说说|说一下|讲讲|告诉我)(?:一下)?')
PAST_WORK = r'(?:你|它)?(?:最近|刚才|今天|之前|此前|这几天)?(?:(?:叫|让)你|你|它)?(?:都)?(?:干|做|完成|处理)(?:了|过|的|完|好了)(?:哪些|什么|啥)(?:活|事|任务|工作)?'


def is_status_question(text):
    return STATUS_QUESTION.fullmatch(text) is not None


def history_intent(text):
    """Recognize requests to return stored history, including Codex named mid-sentence."""
    named = bool(CODEX_WORD.search(text))
    subject = CODEX_WORD.sub('', text).strip(' ，,：:。！？?')
    colloquial = re.sub(r'[\s，,、：:呢呀啊吧]', '', subject)
    report = REPORT_REQUEST.match(colloquial)
    if re.fullmatch(PAST_WORK, colloquial) or report and re.search(PAST_WORK, colloquial[report.end():]):
        return 'completed', 'Codex' if named else None
    if report:
        topic = colloquial[report.end():]
        if re.search(r'(?:已完成|做完|干完|完成了).{0,12}(?:活|事|任务|工作|结果)', topic):
            return 'completed', 'Codex' if named else None
        if re.fullmatch(r'(?:最近|最新|当前|任务|项目|这轮|上一轮|一下|的)*(?:进度|状态|做到哪了)', topic):
            return 'status', 'Codex' if named else None
    if re.fullmatch(r'(?:最近|之前|刚才)?(?:完成了?|做完了?|做过|做了|干完了?|干了)(?:哪些|什么|啥)(?:任务|工作|活)?', subject):
        return 'completed', 'Codex' if named else None
    if not HISTORY_DELIVERY.search(text) or not (HISTORY_REQUEST.match(text) or CODEX_WORD.match(text)):
        return None, None
    if re.search(r'(?:干完|做完|完成|结束|做过|干过).{0,10}(?:活|任务|结果|消息|工作)|(?:活|任务|工作).{0,10}(?:完成|干完|做完)', text):
        return 'completed', 'Codex' if named else None
    if re.search(r'(?:最近|最新|刚才|上一[轮条次]|之前|历史).{0,10}(?:消息|回复|回答|结果|记录|任务|工作|活|内容)', text):
        return 'latest', 'Codex' if named else None
    return None, None


class Rejected(ValueError):
    pass


def codex_thread_link(thread_id):
    return f'codex://threads/{UUID(thread_id)}'


def open_codex_thread(link):
    # Standalone Windows builds can handle the URI in the desktop executable
    # even when they have no Windows URL association. Never use the CLI here.
    local = Path(os.getenv('LOCALAPPDATA', '')) / 'Programs' / 'Codex' / 'app'
    if local.is_absolute():
        for name in ('ChatGPT.exe', 'Codex.exe'):
            executable = local / name
            if executable.is_file():
                subprocess.Popen([str(executable), link], creationflags=subprocess.CREATE_NO_WINDOW)
                return
    os.startfile(link)


CONVERSATION_OPENERS = {'Codex': (codex_thread_link, open_codex_thread)}


def parse(text):
    match = ADDRESS.match(text)
    if not match:
        return None, text.strip(' ，,。！!：:、？?')
    suffix = text[match.end():]
    if suffix and suffix[0].isascii() and suffix[0].isalnum():
        return None, text
    suffix = suffix.lstrip()
    task = suffix.strip(' ，,。！!：:、？?')
    if task and suffix[0] not in '，,：:、' and not is_status_question(task) and not re.match(
            r'帮|请|把|在|接着|继续|检查|修复|修改|运行|打开|看看|完成|删除|新增|添加|写|重构|搜索|查询|执行', task):
        return None, text
    return next(name for name in NAMES if name.lower() == re.sub(r'\s+', '', match[1].lower())), task


def executable(agent):
    command = shutil.which(agent.lower() + '.exe')
    if command:
        return [command]
    node = shutil.which('node.exe')
    npm = Path(os.environ.get('APPDATA', '')) / 'npm/node_modules'
    paths = {'Claude': ['@anthropic-ai/claude-code/cli-wrapper.cjs', '@anthropic-ai/claude-code/cli.js'],
             'Pi': ['@earendil-works/pi-coding-agent/dist/cli.js', '@mariozechner/pi-coding-agent/dist/cli.js']}
    for relative in paths.get(agent, []):
        entry = npm / relative
        if node and entry.is_file():
            return [node, str(entry)]
    raise ValueError(f'本机未找到可用的 {agent} 命令。')


def codex_connection_id():
    configured = codex_binding('codex.exe')
    profile = os.path.normcase(str(Path(os.getenv('CODEX_HOME') or Path.home() / '.codex').resolve()))
    location = configured[0] if configured else os.path.normcase(executable('Codex')[0])
    return hashlib.sha256(f'{profile}\n{location}'.encode()).hexdigest()


@asynccontextmanager
async def process_channel(command, cwd=None):
    process = await asyncio.create_subprocess_exec(*command, cwd=cwd, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    async def send(data):
        process.stdin.write(json.dumps(data, ensure_ascii=False).encode() + b'\n')
        await process.stdin.drain()

    async def receive():
        while line := await process.stdout.readline():
            try:
                return json.loads(line)
            except (UnicodeError, json.JSONDecodeError):
                continue
        raise ConnectionError('Agent 已关闭连接。')

    try:
        yield send, receive, process.stdin
    finally:
        process.stdin.close()
        with suppress(OSError):
            await process.stdin.wait_closed()

        async def drain_output():
            while await process.stdout.read(65536):
                pass

        drain = asyncio.create_task(drain_output())
        if process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), 1)
            except TimeoutError:
                pass
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
        await process.wait()
        try:
            await asyncio.wait_for(drain, 1)
        except TimeoutError:
            # On Windows a descendant may hold its inherited stdout after the App Server exits.
            process._transport.get_pipe_transport(1).close()


@asynccontextmanager
async def codex_transport():
    configured = codex_binding('codex.exe')
    if configured:
        async with connect(configured[0], proxy=None, open_timeout=4, close_timeout=1,
                           max_size=4 * 1024 * 1024) as socket:
            async def send(data):
                await socket.send(json.dumps(data, ensure_ascii=False))
            async def receive():
                return json.loads(await socket.recv())
            yield send, receive
    else:
        async with process_channel([*executable('Codex'), 'app-server', '--listen', 'stdio://']) as (send, receive, _):
            yield send, receive


@asynccontextmanager
async def codex_api():
    async with codex_transport() as (send, receive):
        serial = 0

        async def call(method, params, *, submitting=False):
            nonlocal serial
            serial += 1
            async with asyncio.timeout(12):
                await send({'id': serial, 'method': method, 'params': params})
                while True:
                    result = await receive()
                    if 'method' in result or result.get('id') != serial:
                        continue
                    if 'error' in result:
                        if submitting:
                            raise Rejected('Codex 拒绝了这次提交。')
                        raise ValueError('Codex 无法打开已绑定的会话。')
                    return result['result']

        await call('initialize', {'clientInfo': {'name': 'windows_voice', 'version': '1.0'}})
        await send({'method': 'initialized'})
        yield call, receive


async def discover_codex():
    async with codex_api() as (call, _):
        result = await call('thread/list', {'limit': 50, 'currentAccountOnly': True})
        return [{'id': row['id'], 'name': row.get('name') or row.get('preview', '')[:80] or '未命名会话',
                 'cwd': row.get('cwd', '')} for row in result['data']]


async def check_codex(id_):
    async with codex_api() as (call, _):
        thread = (await call('thread/read', {'threadId': id_}))['thread']
        if thread['id'] != id_:
            raise ValueError('Codex 返回了不同的会话。')
        return {'id': id_, 'name': thread.get('name') or thread.get('preview', '')[:80] or '未命名会话',
                'cwd': thread.get('cwd', ''), 'connection': codex_connection_id()}


def verify_codex_target(thread, binding):
    if thread['id'] != binding['id'] or os.path.normcase(thread.get('cwd', '')) != os.path.normcase(binding['cwd']):
        raise ValueError('Codex 会话或项目已变化，请重新绑定。')


async def codex_status(binding, mode='status'):
    id_ = binding['id']
    async with codex_api() as (call, _):
        thread = (await call('thread/read', {'threadId': id_}))['thread']
        verify_codex_target(thread, binding)
        turns = (await call('thread/turns/list', {'threadId': id_, 'limit': 10 if mode == 'completed' else 1,
                                                 'itemsView': 'summary'}))['data']
    if not turns:
        return None, '已读取绑定的 Codex 会话，里面还没有任务。'
    if mode == 'completed':
        completed = [turn for turn in turns if turn.get('status') == 'completed'][:3]
        if not completed:
            return None, '已读取绑定的 Codex 会话，最近记录里没有已结束的任务。'
        lines = ['Codex 最近结束的 {} 轮任务'.format(len(completed))]
        for index, turn in enumerate(completed, 1):
            task, result = codex_turn_text(turn)
            lines.append(f'{index}. {task or "任务原文不可读"}\n   {result or "Codex 没有留下文字回复。"}')
        return completed[0]['id'], '\n\n'.join(lines)
    turn = turns[0]
    task, result = codex_turn_text(turn)
    state = {'inProgress': '最近一轮正在进行', 'completed': '最近一轮已结束',
             'failed': '最近一轮失败', 'interrupted': '最近一轮已中断'}.get(turn.get('status'), '最近一轮状态未知')
    if mode == 'latest':
        return turn['id'], '\n\n'.join((f'Codex {state}。', '任务原话 · ' + (task or '没有可读的文字任务。'),
                                       'Codex 回复 · ' + (result or '暂时没有文字回复。')))
    return turn['id'], f'已读取绑定的 Codex 会话，{state}。' + (result or task)


def codex_turn_text(turn):
    items = turn.get('items', [])
    task = next((part.get('text', '') for item in reversed(items) if item.get('type') == 'userMessage'
                 for part in item.get('content', []) if part.get('type') == 'text'), '')
    result = next((item.get('text', '') for item in reversed(items) if item.get('type') == 'agentMessage'), '')
    return excerpt(task, 100), excerpt(result, 190)


def excerpt(text, limit):
    text = re.sub(r'```[\s\S]*?(?:```|$)', '', text)
    text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)
    lines = [row.strip(' #>*-_\t').replace('**', '').replace('`', '') for row in text.splitlines()]
    prose = ' '.join(filter(None, lines))
    return prose if len(prose) <= limit else prose[:limit].rstrip() + '…'


async def run_codex(binding, text, update):
    if binding.get('connection') != codex_connection_id():
        raise Rejected('Codex 的连接未经确认或已变化。请从当前连接的会话列表重新绑定。')
    id_ = binding['id']
    async with codex_api() as (call, receive):
        thread = (await call('thread/resume', {'threadId': id_}))['thread']
        verify_codex_target(thread, binding)
        if thread.get('status', {}).get('type') == 'active':
            raise ValueError('Codex 原会话正在处理任务，请等它结束。')
        update('submitting')
        result = await call('turn/start', {'threadId': id_, 'input': [{'type': 'text', 'text': text}]}, submitting=True)
        turn = result['turn']['id']
        update('running', turn=turn)
        reply = ''
        progress_reported = False
        while True:
            event = await receive()
            params = event.get('params', {})
            if params.get('threadId') != id_:
                continue
            method = event.get('method', '')
            if method == 'thread/status/changed' and params.get('status', {}).get('activeFlags'):
                update('waiting', turn=turn, reply='请查看原 Codex 会话是否需要批准或补充信息。')
            if method == 'item/completed' and params.get('turnId') == turn:
                item = params.get('item', {})
                if item.get('type') == 'agentMessage':
                    reply = item.get('text', '')
                    if item.get('phase') == 'commentary' and not progress_reported and short_prose(reply):
                        progress_reported = True
                        update('running', turn=turn, reply=reply)
            if method == 'turn/completed' and params['turn']['id'] == turn:
                row = params['turn']
                final = next((item.get('text', '') for item in reversed(row.get('items', []))
                              if item.get('type') == 'agentMessage'), reply)
                status = {'completed': 'completed', 'interrupted': 'interrupted'}.get(row['status'], 'failed')
                update(status, turn=turn, reply=final)
                return


def assistant_text(message):
    return '\n'.join(item['text'] for item in message.get('content', [])
                     if item.get('type') == 'text' and isinstance(item.get('text'), str))


async def run_pi(binding, text, update):
    path = Path(binding['id']).resolve(strict=True)
    async with process_channel([*executable('Pi'), '--mode', 'rpc', '--session', str(path)],
                               binding['cwd']) as (send, receive, _):
        async def response(id_):
            async with asyncio.timeout(12):
                while event := await receive():
                    if event.get('type') == 'response' and event.get('id') == id_:
                        if not event.get('success'):
                            raise ValueError('Pi 拒绝了请求。')
                        return event.get('data') or {}
        await send({'id': 'binding', 'type': 'get_state'})
        state = await response('binding')
        if Path(state.get('sessionFile') or '.').resolve() != path or state.get('isStreaming'):
            raise ValueError('无法确认 Pi 已打开指定会话，或会话正忙。')
        update('submitting')
        await send({'id': 'task', 'type': 'prompt', 'message': text})
        await response('task')
        update('running')
        while event := await receive():
            if event.get('type') == 'extension_ui_request':
                await send({'type': 'extension_ui_response', 'id': event['id'], 'cancelled': True})
                update('waiting', reply='Pi 需要交互，请查看原会话。')
            if event.get('type') == 'agent_end':
                last = next((m for m in reversed(event.get('messages', [])) if m.get('role') == 'assistant'), {})
                reason = last.get('stopReason')
                update({'error': 'failed', 'aborted': 'interrupted'}.get(reason, 'completed'), reply=assistant_text(last))
                return


async def run_claude(binding, text, update):
    command = [*executable('Claude'), '--resume', binding['id'], '--print', '--verbose',
               '--output-format', 'stream-json', '--permission-mode', 'default']
    async with process_channel(command, binding['cwd']) as (_, receive, stdin):
        update('submitting')
        stdin.write(text.encode('utf-8'))
        await stdin.drain()
        stdin.close()
        acknowledged = False
        while event := await receive():
            if event.get('session_id') != binding['id']:
                if event.get('type') in ('system', 'result'):
                    raise ConnectionError('Claude 未确认绑定的会话。')
                continue
            if event.get('type') == 'assistant' and not acknowledged:
                acknowledged = True
                update('running')
            if event.get('type') == 'result':
                if event.get('permission_denials'):
                    update('blocked', reply='有操作未获权限，请在 Claude 原会话里查看。')
                else:
                    update('failed' if event.get('is_error') else 'completed', reply=event.get('result') or '')
                return


RUNNERS = {'Codex': run_codex, 'Pi': run_pi, 'Claude': run_claude}
SESSION_ADAPTERS = {'Codex': {'list': discover_codex, 'resolve': check_codex, 'connection': codex_connection_id}}


def connections():
    rows = []
    for agent in dict.fromkeys((*NAMES, *SESSION_ADAPTERS)):
        adapter = SESSION_ADAPTERS.get(agent)
        available = False
        if adapter:
            try:
                available = bool(adapter['connection']())
            except (OSError, ValueError):
                pass
        rows.append({'agent': agent, 'available': available})
    return rows


def summary(agent, status, reply=''):
    label = {'running': '已接单，正在处理。', 'waiting': '等待你确认。', 'completed': '已结束这轮任务。',
             'interrupted': '这轮任务中断。', 'failed': '报告任务失败。', 'blocked': '遇到了权限限制。',
             'unconfirmed': '的发送或结果未能确认，请查看原会话。', 'retained': '未接单。'}[status]
    detail = concise_text(reply)
    return agent + ' ' + label + (detail or ('详情请查看原会话。' if status == 'completed' else ''))


def agent_report(agent, status, reply):
    if status != 'completed':
        return summary(agent, status, reply)
    prose = excerpt(reply, 1000)
    sentences = [part.strip() for part in re.split(r'(?<=[。！？!?])\s*|(?<=\.)\s+', prose) if part.strip()]
    evidence = re.compile(r'已|完成|修复|新增|验证|通过|失败|需要|待|blocked|completed|fixed|tests?', re.I)
    selected = [part for part in sentences if evidence.search(part)][:2] or sentences[:1]
    detail = excerpt(' '.join(selected), 135)
    return agent + ' 这轮已结束。' + (detail or '这轮没有可播报的文字结果。')


def concise_text(reply):
    detail = short_prose(reply)
    if not detail and reply:
        prose = re.sub(r'```[\s\S]*?(?:```|$)|`[^`]*`', '', reply).strip()
        first = re.split(r'(?<=[.!?])\s|\n', prose, maxsplit=1)[0].strip(' -#')
        if 8 <= len(first) <= 120 and re.fullmatch(r"[A-Za-z][A-Za-z0-9 .,:'!?()%-]+", first):
            detail = first
    return detail
