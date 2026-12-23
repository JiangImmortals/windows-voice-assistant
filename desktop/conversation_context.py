"""System prompt and memory for the single local conversation store."""
import json
from uuid import uuid4

from . import store

DEFAULT_PROMPT = ""


def prompt():
    with store.db() as db:
        row = db.execute("SELECT value FROM options WHERE key='system_prompt'").fetchone()
    return {"source": "custom" if row else "default",
            "text": row[0] if row else DEFAULT_PROMPT, "default": DEFAULT_PROMPT}


def set_prompt(text):
    with store.db() as db:
        if text is None:
            db.execute("DELETE FROM options WHERE key='system_prompt'")
        else:
            db.execute("INSERT OR REPLACE INTO options VALUES ('system_prompt',?)", (text,))
    return prompt()


def short_memory(session):
    with store.db() as db:
        row = db.execute("SELECT summary, after_seq FROM session_memory WHERE session=?", (session,)).fetchone()
        summary, after = tuple(row) if row else ("", 0)
        count = db.execute("SELECT count(*) FROM messages WHERE session=? AND seq>? AND role IN ('user','assistant')",
                           (session, after)).fetchone()[0]
    return {"summary": summary, "messages_in_context": count}


def set_summary(session, text):
    with store.db() as db:
        db.execute("""INSERT INTO session_memory(session,summary) VALUES (?,?)
                   ON CONFLICT(session) DO UPDATE SET summary=excluded.summary""", (session, text))
    return short_memory(session)


def clear_short(session):
    with store.db() as db:
        db.execute("""INSERT INTO session_memory(session,summary,after_seq)
                   SELECT ?, '', coalesce(max(seq), 0) FROM messages WHERE session=?
                   ON CONFLICT(session) DO UPDATE SET summary='', after_seq=excluded.after_seq""",
                   (session, session))
    return short_memory(session)


def long_memory():
    with store.db() as db:
        flag = db.execute("SELECT value FROM options WHERE key='long_memory_enabled'").fetchone()
        rows = db.execute("SELECT id,text,enabled FROM long_memory ORDER BY rowid").fetchall()
    return {"enabled": bool(flag and flag[0] == "1"), "items": [dict(row) for row in rows]}


def save_long(text, enabled, id_=None):
    with store.db() as db:
        if id_ is None:
            id_ = uuid4().hex
            db.execute("INSERT INTO long_memory VALUES (?,?,?)", (id_, text, int(enabled)))
        elif not db.execute("UPDATE long_memory SET text=?,enabled=? WHERE id=?", (text, int(enabled), id_)).rowcount:
            raise KeyError(id_)
    return long_memory()


def remove_long(id_):
    with store.db() as db:
        if not db.execute("DELETE FROM long_memory WHERE id=?", (id_,)).rowcount:
            raise KeyError(id_)
    return long_memory()


def build_messages(session, skill_instructions=()):
    instruction = prompt()["text"]
    memory = long_memory()
    with store.db() as db:
        contextual = db.execute("SELECT summary,after_seq FROM session_memory WHERE session=?", (session,)).fetchone()
        summary, after = tuple(contextual) if contextual else ("", 0)
        history = db.execute("""SELECT role,text,speaker,owner FROM messages
                           WHERE session=? AND seq>? AND role IN ('user','assistant') AND trim(text)<>'' ORDER BY seq""",
                             (session, after)).fetchall()
    extra = {}
    name = store.assistant_name(session)
    if name != store.APP_NAME:
        extra["用户为助理设置的名称"] = name
    if summary:
        extra["当前会话摘要"] = summary
    if memory["enabled"]:
        items = [item["text"] for item in memory["items"] if item["enabled"]]
        if items:
            extra["用户保存的跨会话记忆"] = items
    if history and history[-1]["role"] == "user":
        speaker = history[-1]["speaker"]
        if speaker and speaker != store.UNKNOWN:
            extra["当前已匹配说话人"] = {"称呼": speaker, "主人": bool(history[-1]["owner"])}
    context = [{"role": "system", "content": instruction}] if instruction.strip() else []
    if extra:
        context.append({"role": "system", "content": "以下是本轮参考资料。\n" + json.dumps(extra, ensure_ascii=False)})
    for name, text in skill_instructions:
        context.append({"role": "system", "content": f"已启用 Skill {name}\n{text}"})
    return context + [{"role": message["role"], "content": message["text"]} for message in history]
