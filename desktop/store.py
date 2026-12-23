import os
import json
import secrets
import sqlite3
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.getenv("LOCALAPPDATA", ROOT / "runtime")) / "XiaozhiWindows"
WS_URL = "ws://127.0.0.1:18000/xiaozhi/v1/"
VOICE_URL = "http://127.0.0.1:18005/voiceprint"
RATES = {"normal": 0, "fast": 35}
UNKNOWN = "未知说话人"
APP_NAME = "语音助手"


def assistant_name_key(text):
    return unicodedata.normalize('NFKC', text).strip(' ，,。.！？!?：:').casefold()
CHAT_CLIP_TTL = 24 * 60 * 60
CHAT_CLIP_LIMIT = 50
CHAT_CLIP_BYTES = 1920 * 83  # 83 PCM frames at 16 kHz, up to five seconds.
ENROLLMENT_CLIP_LIMIT = 3
DICTATION_SECONDS = 25


@contextmanager
def db():
    DATA.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATA / "chat.sqlite3")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA secure_delete = ON")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize():
    with db() as connection:
        connection.executescript("""
        CREATE TABLE IF NOT EXISTS options (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '新对话',
            updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        );
        CREATE TABLE IF NOT EXISTS session_options (
            session TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(session, key)
        );
        CREATE TABLE IF NOT EXISTS messages (
            seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
            session TEXT REFERENCES sessions(id) ON DELETE CASCADE,
            role TEXT NOT NULL, text TEXT NOT NULL, speaker TEXT,
            owner INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chat_voice_clips (
            message TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
            captured_at INTEGER NOT NULL, pcm BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS corrections (
            session TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
            text TEXT NOT NULL, speaker TEXT, owner INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS session_memory (
            session TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
            summary TEXT NOT NULL DEFAULT '', after_seq INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS long_memory (
            id TEXT PRIMARY KEY, text TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS skills (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, source TEXT NOT NULL,
            description TEXT NOT NULL, body TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS mcp_connections (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, transport TEXT NOT NULL, address TEXT NOT NULL,
            args TEXT NOT NULL, secret TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS speakers (
            id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, owner INTEGER NOT NULL DEFAULT 0
        );
        CREATE UNIQUE INDEX IF NOT EXISTS one_owner ON speakers(owner) WHERE owner = 1;
        CREATE TABLE IF NOT EXISTS dictations (
            id TEXT PRIMARY KEY, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            target TEXT NOT NULL, transcript TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
            agent TEXT, conversation TEXT, turn TEXT, reply TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
            agent_state TEXT NOT NULL DEFAULT '', spoken TEXT NOT NULL DEFAULT ''
        );
        """)
        connection.execute('BEGIN IMMEDIATE')
        correction_columns = {column['name'] for column in connection.execute('PRAGMA table_info(corrections)')}
        if 'agent_context' not in correction_columns:
            connection.execute('ALTER TABLE corrections ADD COLUMN agent_context TEXT')
        session_columns = {column['name'] for column in connection.execute('PRAGMA table_info(sessions)')}
        if 'note' not in session_columns:
            connection.execute("ALTER TABLE sessions ADD COLUMN note TEXT NOT NULL DEFAULT ''")
        if 'custom_title' not in session_columns:
            connection.execute('ALTER TABLE sessions ADD COLUMN custom_title INTEGER NOT NULL DEFAULT 0')
        if 'voice_session' not in {column['name'] for column in connection.execute('PRAGMA table_info(dictations)')}:
            connection.execute('ALTER TABLE dictations ADD COLUMN voice_session TEXT')
        if not connection.execute("SELECT 1 FROM options WHERE key='session_options_migrated'").fetchone():
            connection.execute("""INSERT OR IGNORE INTO session_options
                SELECT sessions.id, options.key, options.value FROM sessions CROSS JOIN options
                WHERE options.key='assistant_name'""")
            connection.execute("""INSERT OR IGNORE INTO session_options
                SELECT sessions.id, 'agent_bindings', binding.value FROM sessions
                JOIN options active ON active.key='active_session' AND active.value=sessions.id
                JOIN options binding ON binding.key='agent_bindings'""")
            connection.execute("""INSERT OR IGNORE INTO session_options
                SELECT sessions.id, 'last_dispatch', options.value FROM sessions
                JOIN options ON options.key='last_dispatch:' || sessions.id""")
            connection.execute("INSERT INTO options VALUES ('session_options_migrated', '1')")
        if not connection.execute("SELECT 1 FROM options WHERE key='assistant_names_unique'").fetchone():
            rows = connection.execute("""SELECT session,value FROM session_options WHERE key='assistant_name'
                ORDER BY rowid""").fetchall()
            occupied = {assistant_name_key(row['value']) for row in rows}
            used = {assistant_name_key(APP_NAME)}
            for row in rows:
                original = row['value']
                name = original
                suffix = 2
                if assistant_name_key(name) in used or not assistant_name_key(name):
                    while True:
                        ending = str(suffix)
                        name = (original.strip() or '助理')[:32-len(ending)] + ending
                        suffix += 1
                        if assistant_name_key(name) not in used | occupied:
                            break
                used.add(assistant_name_key(name))
                if original != name:
                    connection.execute("UPDATE session_options SET value=? WHERE session=? AND key='assistant_name'",
                                       (name, row['session']))
            connection.execute("INSERT INTO options VALUES ('assistant_names_unique', '1')")
        connection.execute(
            "INSERT OR IGNORE INTO options VALUES ('voice_token', ?)", (secrets.token_hex(32),)
        )
        connection.execute(
            "INSERT OR IGNORE INTO options VALUES ('protocol_token', ?)", (secrets.token_hex(32),)
        )


def settings():
    with db() as connection:
        values = dict(connection.execute("SELECT key,value FROM options").fetchall())
    rate = values.get("rate", "normal")
    return {"input": values.get("input", ""), "output": values.get("output", ""),
            "rate": rate, "speech_rate": int(values.get("speech_rate", RATES[rate])),
            "speech_pitch": int(values.get("speech_pitch", 0)),
            "asr": values.get("asr", "sensevoice-fp32"), "tts": values.get("tts", "paddlespeech"),
            "tts_voice": values.get("tts_voice", "")}


def dictations(session=None):
    with db() as connection:
        if session is None:
            rows = connection.execute('SELECT * FROM dictations ORDER BY rowid DESC LIMIT 100')
        else:
            rows = connection.execute('SELECT * FROM dictations WHERE voice_session=? ORDER BY rowid DESC LIMIT 100', (session,))
        return [dict(row) for row in rows]


def dictation_record(id_, target, status, session=None):
    with db() as connection:
        connection.execute("INSERT INTO dictations (id, target, status, voice_session) VALUES (?, ?, ?, ?)",
                           (id_, target, status, session))


def dictation_result(id_, *, status, detail='', transcript=None):
    with db() as connection:
        connection.execute("""UPDATE dictations SET status=?, detail=?, transcript=coalesce(?, transcript) WHERE id=?""",
                           (status, detail, transcript, id_))


def dispatch_record(id_, session, text, agent, conversation, status, summary):
    with db() as connection:
        connection.execute('''INSERT INTO dictations (id,target,voice_session,transcript,agent,conversation,status,agent_state,summary)
            VALUES (?, '语音派活', ?, ?, ?, ?, ?, ?, ?)''', (id_, session, text, agent, conversation, status, status, summary))


def latest_dispatch(session):
    with db() as connection:
        row = connection.execute('''SELECT status, summary, transcript FROM dictations
            WHERE voice_session=? AND target='语音派活' ORDER BY rowid DESC LIMIT 1''', (session,)).fetchone()
    return dict(row) if row else None


def dispatch_status(id_):
    with db() as connection:
        row = connection.execute('SELECT status FROM dictations WHERE id=?', (id_,)).fetchone()
    return row['status'] if row else None


def dictation_agent(id_, *, thread, turn, state, reply, summary, agent='Codex', status=None):
    with db() as connection:
        connection.execute('''UPDATE dictations SET agent=?, conversation=?, turn=?, agent_state=?, reply=?, summary=?,
            status=coalesce(?,status) WHERE id=?''', (agent, thread, turn, state, reply, summary, status, id_))


def interrupt_dispatches():
    with db() as connection:
        connection.execute("""UPDATE dictations SET status='retained', agent_state='retained',
            summary='语音助手已重启，排队任务尚未发送。' WHERE target='语音派活' AND status='queued'""")
        connection.execute("""UPDATE dictations SET status='unconfirmed', agent_state='unconfirmed',
            summary='语音助手已重启，请在原 Agent 会话确认任务状态。' WHERE target='语音派活'
            AND status IN ('preparing','submitting','running','waiting','reading')""")


def dictation_spoken(id_, summary):
    with db() as connection:
        connection.execute('UPDATE dictations SET spoken=? WHERE id=?', (summary, id_))


def set_settings(values):
    with db() as connection:
        connection.executemany(
            "INSERT INTO options VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            values.items(),
        )


def session_options(session):
    with db() as connection:
        return dict(connection.execute('SELECT key,value FROM session_options WHERE session=?', (session,)))


def set_session_options(session, values):
    with db() as connection:
        connection.executemany("""INSERT INTO session_options(session,key,value)
            SELECT id, ?, ? FROM sessions WHERE id=?
            ON CONFLICT(session,key) DO UPDATE SET value=excluded.value""",
                               ((key, value, session) for key, value in values.items()))


def assistant_name(session):
    return session_options(session).get('assistant_name', APP_NAME)


def named_sessions():
    with db() as connection:
        return list(connection.execute("SELECT session,value AS name FROM session_options WHERE key='assistant_name'"))


def voice_token():
    return local_token("voice_token")


def protocol_token():
    return local_token("protocol_token")


def local_token(key):
    with db() as connection:
        return connection.execute("SELECT value FROM options WHERE key=?", (key,)).fetchone()[0]


def sessions():
    with db() as connection:
        rows = connection.execute("""SELECT s.id,s.title,s.updated_at,n.value AS assistant_name,b.value AS bindings
            FROM sessions s LEFT JOIN session_options n ON n.session=s.id AND n.key='assistant_name'
            LEFT JOIN session_options b ON b.session=s.id AND b.key='agent_bindings'
            ORDER BY s.updated_at DESC,s.rowid DESC""")
        result = []
        for row in rows:
            item = dict(row)
            bindings = json.loads(item.pop('bindings') or '{}')
            item['target_labels'] = [f'{agent} · {binding.get("name") or binding["id"]}' for agent, binding in bindings.items()]
            result.append(item)
        return result


def new_session():
    id_ = str(uuid4())
    with db() as connection:
        connection.execute("INSERT INTO sessions(id) VALUES (?)", (id_,))
    return id_


def active_session(id_=None):
    if id_ is not None:
        set_settings({"active_session": id_})
    with db() as connection:
        current = connection.execute("SELECT value FROM options WHERE key='active_session'").fetchone()
    return current[0] if current else None


def exists(id_):
    with db() as connection:
        return connection.execute("SELECT 1 FROM sessions WHERE id=?", (id_,)).fetchone() is not None


def messages(id_):
    with db() as connection:
        return [dict(row) for row in connection.execute(
            "SELECT id,role,text,speaker,owner,state FROM messages WHERE session=? ORDER BY seq", (id_,))]


def agent_report_targets(session):
    with db() as connection:
        rows = connection.execute("""SELECT m.id, d.agent, d.conversation
            FROM messages m JOIN dictations d ON d.voice_session=m.session
              AND d.id=substr(m.id, 1, length(m.id)-7)
            WHERE m.session=? AND m.role='agent_result' AND d.conversation IS NOT NULL
              AND substr(m.id, -7) IN ('-report', '-result')
              AND d.status IN ('running', 'waiting', 'completed', 'failed', 'blocked', 'interrupted',
                               'unconfirmed', 'reading', 'read', 'read_failed')""", (session,))
        return {row['id']: (row['agent'], row['conversation']) for row in rows}


def session_details(id_):
    with db() as connection:
        row = connection.execute("""SELECT s.id, s.title, s.note, coalesce(o.value, ?) AS assistant_name
            FROM sessions s LEFT JOIN session_options o ON o.session=s.id AND o.key='assistant_name'
            WHERE s.id=?""", (APP_NAME, id_)).fetchone()
    return dict(row) if row else None


def update_session_details(id_, title, note):
    with db() as connection:
        return connection.execute('UPDATE sessions SET title=?, note=?, custom_title=1 WHERE id=?',
                                  (title, note, id_)).rowcount > 0


def save_message(session, id_, role, text, state, speaker=None, owner=False, *, finish_correction=False):
    with db() as connection:
        connection.execute("""INSERT INTO messages(seq,id,session,role,text,speaker,owner,state)
            VALUES (1+max(coalesce((SELECT max(seq) FROM messages),0),
                          coalesce((SELECT max(after_seq) FROM session_memory),0)),?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET text=excluded.text,state=excluded.state""",
                           (id_, session, role, text, speaker, int(owner), state))
        connection.execute("""UPDATE sessions SET
            title=CASE WHEN custom_title=0 AND title='新对话' AND ?='user' THEN ? ELSE title END,
            updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?""",
                           (role, " ".join(text.split())[:36], session))
        if finish_correction:
            connection.execute('DELETE FROM corrections WHERE session=?', (session,))


def correction(session):
    with db() as connection:
        row = connection.execute('SELECT text, speaker, owner, agent_context FROM corrections WHERE session=?', (session,)).fetchone()
    return dict(row) if row else None


def agent_correction_source(session, message):
    record, _, kind = message.rpartition('-')
    if kind not in {'task', 'query'}:
        return None
    with db() as connection:
        row = connection.execute("""SELECT m.text,d.id,d.agent,d.conversation,d.status
            FROM messages m JOIN dictations d ON d.id=? AND d.voice_session=m.session
            WHERE m.session=? AND m.id=? AND m.role='agent_query'""", (record, session, message)).fetchone()
    return dict(row) | {'kind': kind} if row else None


def save_agent_correction(session, message, source, context, *, cancelled):
    with db() as connection:
        connection.execute('INSERT INTO corrections(session,text,owner,agent_context) VALUES (?,?,0,?)',
                           (session, source['text'], json.dumps(context, ensure_ascii=False) if context is not None else None))
        if cancelled:
            connection.execute("""UPDATE dictations SET status='edited', agent_state='edited',
                summary='原任务在发送前已撤下，转写已回到输入框。' WHERE id=? AND voice_session=?""",
                               (source['id'], session))
            connection.execute('DELETE FROM messages WHERE session=? AND id IN (?,?)',
                               (session, message, source['id'] + '-report'))


def correction_target(session, message):
    with db() as connection:
        target = connection.execute("SELECT seq FROM messages WHERE session=? AND id=? AND role='user'",
                                    (session, message)).fetchone()
        if target is None:
            return None
        next_user = connection.execute("SELECT min(seq) FROM messages WHERE session=? AND role='user' AND seq>?",
                                       (session, target['seq'])).fetchone()[0]
        replies = connection.execute("""SELECT id FROM messages WHERE session=? AND role='assistant'
            AND seq>? AND (? IS NULL OR seq<?)""", (session, target['seq'], next_user, next_user))
        return {'latest': next_user is None, 'replies': [row['id'] for row in replies]}


def retract_message(session, message):
    with db() as connection:
        first = connection.execute("SELECT id FROM messages WHERE session=? AND role='user' ORDER BY seq LIMIT 1",
                                   (session,)).fetchone()
        connection.execute("""INSERT INTO corrections (session,text,speaker,owner)
            SELECT session,text,speaker,owner FROM messages WHERE session=? AND id=? AND role='user'""",
                           (session, message))
        connection.execute("""DELETE FROM messages WHERE session=? AND role='assistant'
            AND seq > (SELECT seq FROM messages WHERE id=?)
            AND NOT EXISTS (SELECT 1 FROM messages AS later_user
                WHERE later_user.session=messages.session AND later_user.role='user'
                AND later_user.seq>(SELECT seq FROM messages WHERE id=?) AND later_user.seq<messages.seq)""",
                           (session, message, message))
        connection.execute('DELETE FROM messages WHERE session=? AND id=?', (session, message))
        if first and first['id'] == message:
            first_remaining = connection.execute("SELECT text FROM messages WHERE session=? AND role='user' ORDER BY seq LIMIT 1",
                                                 (session,)).fetchone()
            title = ' '.join(first_remaining['text'].split())[:36] if first_remaining else '新对话'
            connection.execute('UPDATE sessions SET title=? WHERE id=? AND custom_title=0', (title, session))


def discard_correction(session):
    with db() as connection:
        connection.execute('DELETE FROM corrections WHERE session=?', (session,))


def remove_session(id_):
    with db() as connection:
        connection.execute("DELETE FROM sessions WHERE id=?", (id_,))


def prune_chat_voice_clips():
    with db() as connection:
        connection.execute("DELETE FROM chat_voice_clips WHERE captured_at <= unixepoch() - ?", (CHAT_CLIP_TTL,))


def save_chat_voice_clip(message, pcm):
    if not 0 < len(pcm) <= CHAT_CLIP_BYTES or len(pcm) % 1920:
        return
    with db() as connection:
        connection.execute("INSERT INTO chat_voice_clips VALUES (?, unixepoch(), ?)", (message, pcm))
        connection.execute("""DELETE FROM chat_voice_clips WHERE captured_at <= unixepoch() - ? OR message IN (
            SELECT message FROM chat_voice_clips ORDER BY rowid DESC LIMIT -1 OFFSET ?
        )""", (CHAT_CLIP_TTL, CHAT_CLIP_LIMIT))


def chat_voice_clips():
    with db() as connection:
        return [dict(row) for row in connection.execute("""SELECT m.id, m.session, m.text, m.speaker,
            c.captured_at * 1000 AS captured_at, round(length(c.pcm) / 32000.0, 1) AS seconds
            FROM chat_voice_clips c JOIN messages m ON m.id = c.message
            WHERE m.role = 'user' AND c.captured_at > unixepoch() - ? ORDER BY m.seq DESC""", (CHAT_CLIP_TTL,))]


def chat_voice_pcm(ids):
    placeholders = ",".join("?" for _ in ids)
    with db() as connection:
        return list(connection.execute(f"""SELECT c.pcm FROM chat_voice_clips c JOIN messages m ON m.id = c.message
            WHERE m.role = 'user' AND c.captured_at > unixepoch() - ? AND c.message IN ({placeholders})
            ORDER BY m.seq""", (CHAT_CLIP_TTL, *ids)))


def interrupt_pending():
    with db() as connection:
        connection.execute("UPDATE messages SET state='interrupted' WHERE state='streaming'")
        connection.execute("""UPDATE messages SET state='complete', text='读取被中断，请重新查询 Codex 会话。'
            WHERE role='agent_result' AND state='loading'""")


def interrupt_reply(session, reply):
    with db() as connection:
        connection.execute("""UPDATE messages SET state='interrupted'
            WHERE session=? AND id=? AND role='assistant' AND state='complete'""", (session, reply))


def speakers():
    with db() as connection:
        return [dict(row) for row in connection.execute(
            "SELECT id,name,owner FROM speakers ORDER BY owner DESC, name"
        )]


def save_speaker(id_, name, owner, clip_ids=()):
    with db() as connection:
        if owner:
            connection.execute("UPDATE speakers SET owner=0 WHERE owner=1")
        connection.execute(
            """INSERT INTO speakers VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name, owner=excluded.owner""",
            (id_, name, owner),
        )
        connection.executemany("UPDATE messages SET speaker=?, owner=? WHERE id=? AND role='user'",
                               ((name, owner, clip) for clip in clip_ids))


def remove_speaker(id_):
    with db() as connection:
        connection.execute("DELETE FROM speakers WHERE id=?", (id_,))

