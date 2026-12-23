"""User-managed Markdown skills and explicitly invoked MCP tools."""
import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx2
import yaml
from fastapi import APIRouter, HTTPException
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from . import model_settings, store

router = APIRouter(prefix="/api")
for name in ("mcp", "httpx2", "httpcore2"):
    logging.getLogger(name).disabled = True
    logging.getLogger(name).addHandler(logging.NullHandler())
    logging.getLogger(name).propagate = False

# The backend never sends exception bodies, provider URLs or secrets to its logs.
results = {}


class SkillInput(BaseModel):
    source: str = Field(min_length=1, max_length=256)
    markdown: str = Field(min_length=10, max_length=24000)


class Enabled(BaseModel):
    enabled: bool


class MCPDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    transport: str = "http"
    address: str = Field(min_length=1, max_length=2048)
    args: list[str] = Field(default_factory=list, max_length=30)


class MCPInput(MCPDocument):
    token: SecretStr | None = None
    environment: SecretStr | None = None


class FileEdit(BaseModel):
    text: str = Field(min_length=1, max_length=96000)
    revision: str = Field(default="", max_length=64)
    secret: SecretStr | None = None


class ToolCall(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    arguments: dict


def rows(table):
    query = {"skills": "SELECT * FROM skills ORDER BY name",
             "mcp": "SELECT * FROM mcp_connections ORDER BY name"}[table]
    with store.db() as db:
        return [dict(row) for row in db.execute(query)]


def managed_path(kind, id_):
    if not re.fullmatch(r"[a-f0-9]{32}", id_):
        raise HTTPException(404, "找不到配置文件。")
    root = store.DATA / "extensions"
    return root / "skills" / id_ / "SKILL.md" if kind == "skills" else root / "mcp" / f"{id_}.json"


def write_file(path, content):
    name = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as file:
            name = file.name
            file.write(content)
        os.replace(name, path)
    except OSError as error:
        raise HTTPException(409, "无法写入本机配置文件，请检查权限或文件占用。") from error
    finally:
        if name:
            with suppress(OSError):
                os.unlink(name)


def remove_file(path):
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        raise HTTPException(409, "无法移除配置文件，请先关闭占用它的编辑器。") from error


def read_file(path):
    try:
        with path.open(encoding="utf-8-sig") as file:
            content = file.read(96001)
        if len(content) > 96000:
            raise HTTPException(409, "配置文件超过编辑器支持的大小。")
        return content
    except FileNotFoundError:
        raise
    except (OSError, UnicodeError) as error:
        raise HTTPException(409, "无法读取配置文件，请使用 UTF-8 保存。") from error


def revision(content):
    return hashlib.sha256(content.encode()).hexdigest()


def document(path, default):
    try:
        content = read_file(path)
    except FileNotFoundError:
        write_file(path, default)
        content = default
    return {"path": str(path), "text": content, "revision": revision(content)}


def check_revision(path, draft):
    try:
        current = read_file(path)
    except FileNotFoundError:
        current = ""
    if draft.revision != revision(current):
        raise HTTPException(409, "磁盘文件已有变更，请重新读取后再保存。")


def open_editor(path):
    try:
        notepad = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "notepad.exe"
        subprocess.Popen([str(notepad), str(path)], cwd=path.parent)
    except OSError as error:
        raise HTTPException(409, "无法打开系统记事本。") from error


def active_instructions():
    return [(row["name"], row["body"]) for row in rows("skills") if row["enabled"]]


def public_skills():
    return [{k: v for k, v in row.items() if k != "body"} for row in rows("skills")]


@router.get("/skills")
async def skills():
    return public_skills()


def skill_parts(markdown):
    if len(markdown) > 24000:
        raise HTTPException(422, "SKILL.md 超过 24000 字符。")
    parts = markdown.lstrip("\ufeff").splitlines()
    if not parts or parts[0].strip() != "---":
        raise HTTPException(422, "SKILL.md 需要包含 name 和 description。")
    try:
        end = parts.index("---", 1)
        header = yaml.safe_load("\n".join(parts[1:end]))
        name, description = header["name"], header["description"]
        body = "\n".join(parts[end + 1:]).strip()
        if (not isinstance(name, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name)
                or len(name) > 64 or not isinstance(description, str) or not 1 <= len(description.strip()) <= 1024
                or not body):
            raise ValueError
    except (KeyError, TypeError, ValueError, yaml.YAMLError) as error:
        raise HTTPException(422, "请检查 SKILL.md 的名称、说明和正文。") from error
    return name, description.strip(), body


def skill(id_):
    with store.db() as db:
        row = db.execute("SELECT * FROM skills WHERE id=?", (id_,)).fetchone()
    if row is None:
        raise HTTPException(404, "找不到该 Skill。")
    return dict(row)


@router.post("/skills")
async def add_skill(payload: SkillInput):
    name, description, body = skill_parts(payload.markdown)
    if not payload.source.strip():
        raise HTTPException(422, "请填写 Skill 来源。")
    id_ = uuid4().hex
    with store.db() as db:
        db.execute("INSERT INTO skills VALUES (?,?,?,?,?,0)", (id_, name, payload.source.strip(), description, body))
        write_file(managed_path("skills", id_), payload.markdown)
    return public_skills()


@router.get("/skills/{id_}/file")
async def skill_file(id_: str):
    row = skill(id_)
    header = yaml.safe_dump({"name": row["name"], "description": row["description"]}, allow_unicode=True)
    path = managed_path("skills", id_)
    return document(path, f"---\n{header}---\n\n{row['body']}\n")


@router.put("/skills/{id_}/file")
async def save_skill_file(id_: str, payload: FileEdit):
    skill(id_)
    path = managed_path("skills", id_)
    check_revision(path, payload)
    name, description, body = skill_parts(payload.text)
    with store.db() as db:
        db.execute("UPDATE skills SET name=?,description=?,body=? WHERE id=?", (name, description, body, id_))
        write_file(path, payload.text)
    return await skill_file(id_)


@router.post("/skills/{id_}/file/open")
async def open_skill_file(id_: str):
    await skill_file(id_)
    open_editor(managed_path("skills", id_))
    return {"ok": True}


@router.put("/skills/{id_}")
async def toggle_skill(id_: str, payload: Enabled):
    with store.db() as db:
        if not db.execute("UPDATE skills SET enabled=? WHERE id=?", (int(payload.enabled), id_)).rowcount:
            raise HTTPException(404, "找不到该 Skill。")
    return public_skills()


@router.delete("/skills/{id_}")
async def remove_skill(id_: str):
    with store.db() as db:
        if not db.execute("DELETE FROM skills WHERE id=?", (id_,)).rowcount:
            raise HTTPException(404, "找不到该 Skill。")
        remove_file(managed_path("skills", id_))
    return public_skills()


def encrypt(secret):
    return base64.b64encode(model_settings.dpapi(secret.encode(), True)).decode() if secret else ""


def decrypt(secret):
    return model_settings.dpapi(base64.b64decode(secret), False).decode() if secret else ""


def connection(id_):
    with store.db() as db:
        row = db.execute("SELECT * FROM mcp_connections WHERE id=?", (id_,)).fetchone()
    if row is None:
        raise HTTPException(404, "找不到该 MCP 连接。")
    return dict(row)


def public_mcp():
    return [{"id": row["id"], "name": row["name"], "transport": row["transport"],
             "address": row["address"], "args": json.loads(row["args"]), "enabled": bool(row["enabled"]),
             "has_secret": bool(row["secret"]), "status": results.get(row["id"], {})}
            for row in rows("mcp")]


def save_connection(payload, id_=None, file_text=None, *, create=False):
    address = payload.address.strip()
    name = payload.name.strip()
    if not address or not name or any(ord(c) < 32 for c in address):
        raise HTTPException(422, "请填写连接名称和地址。")
    if payload.transport == "http":
        try:
            parsed = urlsplit(address)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
                    or parsed.query or parsed.fragment or any(c.isspace() or c == "\\" for c in address)):
                raise ValueError
            _ = parsed.port
        except ValueError as error:
            raise HTTPException(422, "请输入 Streamable HTTP 地址，密钥请填在单独的字段。") from error
        args = []
        new_secret = payload.token
    elif payload.transport == "stdio":
        args = payload.args
        if any("\x00" in arg or len(arg) > 2048 for arg in args):
            raise HTTPException(422, "启动参数过长或含无效字符。")
        new_secret = payload.environment
    else:
        raise HTTPException(422, "请选择 Streamable HTTP 或本地 stdio。")
    existing = connection(id_) if id_ and not create else None
    same_destination = existing and (existing["transport"], existing["address"], existing["args"]) == (
        payload.transport, address, json.dumps(args))
    secret = existing["secret"] if same_destination else ""
    if new_secret is not None:
        value = new_secret.get_secret_value()
        try:
            if len(value) > 8192:
                raise ValueError
            if value and payload.transport == "stdio":
                env = json.loads(value)
                if not isinstance(env, dict) or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)
                        and isinstance(v, str) and "\x00" not in v for k, v in env.items()):
                    raise ValueError
            elif any(not 33 <= ord(c) <= 126 for c in value):
                raise ValueError
            secret = encrypt(value)
        except (ValueError, OSError) as error:
            raise HTTPException(422, "密钥或环境变量格式有误，或无法使用 Windows 加密保存。") from error
    id_ = id_ or uuid4().hex
    enabled = int(existing["enabled"]) if same_destination else 0
    with store.db() as db:
        db.execute("""INSERT INTO mcp_connections VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET name=excluded.name, transport=excluded.transport,
                   address=excluded.address, args=excluded.args, secret=excluded.secret, enabled=excluded.enabled""",
                   (id_, name, payload.transport, address, json.dumps(args), secret, enabled))
        content = file_text if file_text is not None else json.dumps(
            {"name": name, "transport": payload.transport, "address": address, "args": args},
            ensure_ascii=False, indent=2,
        ) + "\n"
        write_file(managed_path("mcp", id_), content)
    results.pop(id_, None)
    return public_mcp()


@router.get("/mcp")
async def mcp_connections():
    return public_mcp()


@router.post("/mcp")
async def add_connection(payload: MCPInput):
    return save_connection(payload)


@router.put("/mcp/{id_}")
async def edit_connection(id_: str, payload: MCPInput):
    return save_connection(payload, id_)


@router.get("/mcp/{id_}/file")
async def mcp_file(id_: str):
    row = connection(id_)
    values = {key: row[key] for key in ("name", "transport", "address")}
    values["args"] = json.loads(row["args"])
    path = managed_path("mcp", id_)
    return document(path, json.dumps(values, ensure_ascii=False, indent=2) + "\n")


def parse_mcp_file(payload):
    try:
        values = MCPDocument.model_validate_json(payload.text)
        return MCPInput(name=values.name, transport=values.transport, address=values.address, args=values.args,
                        token=payload.secret if values.transport == "http" else None,
                        environment=payload.secret if values.transport == "stdio" else None)
    except ValidationError as error:
        raise HTTPException(422, "请检查 JSON。配置文件只使用 name、transport、address 和 args，密钥请单独填写。") from error


@router.post("/mcp/file")
async def add_mcp_file(payload: FileEdit):
    id_ = uuid4().hex
    save_connection(parse_mcp_file(payload), id_, file_text=payload.text, create=True)
    return {"id": id_, **await mcp_file(id_)}


@router.put("/mcp/{id_}/file")
async def save_mcp_file(id_: str, payload: FileEdit):
    connection(id_)
    check_revision(managed_path("mcp", id_), payload)
    save_connection(parse_mcp_file(payload), id_, file_text=payload.text)
    return await mcp_file(id_)


@router.post("/mcp/{id_}/file/open")
async def open_mcp_file(id_: str):
    await mcp_file(id_)
    open_editor(managed_path("mcp", id_))
    return {"ok": True}


@router.put("/mcp/{id_}/enabled")
async def toggle_connection(id_: str, payload: Enabled):
    with store.db() as db:
        if not db.execute("UPDATE mcp_connections SET enabled=? WHERE id=?", (int(payload.enabled), id_)).rowcount:
            raise HTTPException(404, "找不到该 MCP 连接。")
    return public_mcp()


@router.delete("/mcp/{id_}")
async def remove_connection(id_: str):
    with store.db() as db:
        if not db.execute("DELETE FROM mcp_connections WHERE id=?", (id_,)).rowcount:
            raise HTTPException(404, "找不到该 MCP 连接。")
        remove_file(managed_path("mcp", id_))
    results.pop(id_, None)
    return public_mcp()


@asynccontextmanager
async def connect(row):
    secret = decrypt(row["secret"])
    if row["transport"] == "stdio":
        params = StdioServerParameters(command=row["address"], args=json.loads(row["args"]),
                                      env=json.loads(secret) if secret else {})
        with open(os.devnull, "w", encoding="utf-8") as stderr:
            async with Client(stdio_client(params, errlog=stderr), read_timeout_seconds=8) as client:
                yield client
    else:
        headers = {"Authorization": f"Bearer {secret}"} if secret else {}
        async with httpx2.AsyncClient(headers=headers, trust_env=False, timeout=8) as http:
            async with Client(streamable_http_client(row["address"], http_client=http), read_timeout_seconds=8) as client:
                yield client


def require_enabled(id_, expected=None):
    row = connection(id_)
    if not row["enabled"]:
        raise HTTPException(409, "MCP 连接已停用，请先启用。")
    if expected is not None and row != expected:
        raise HTTPException(409, "MCP 配置已变更，请重新测试。")
    return row


def describe_error(error):
    if isinstance(error, BaseExceptionGroup) and error.exceptions:
        return describe_error(error.exceptions[0])
    if isinstance(error, (TimeoutError, httpx2.TimeoutException)):
        return "MCP 连接或工具响应超时。"
    if isinstance(error, (FileNotFoundError, PermissionError)):
        return "无法启动 MCP 程序，请检查路径和权限。"
    if isinstance(error, httpx2.HTTPStatusError):
        return f"MCP 端点返回 HTTP {error.response.status_code}。请检查地址和密钥。"
    return "MCP 握手或协议请求失败，请检查服务、传输方式和密钥。"


@router.post("/mcp/{id_}/test")
async def test_connection(id_: str):
    row = require_enabled(id_)
    try:
        tools = []
        async with asyncio.timeout(12), connect(row) as client:
            cursor = None
            while len(tools) < 200:
                page = await client.list_tools(cursor=cursor)
                tools.extend({"name": tool.name, "description": (tool.description or "")[:2000],
                              "schema": tool.input_schema} for tool in page.tools)
                cursor = page.next_cursor
                if not cursor:
                    break
        require_enabled(id_, row)
    except HTTPException:
        raise
    except Exception as error:
        require_enabled(id_, row)
        results[id_] = {"error": describe_error(error)}
        raise HTTPException(409, results[id_]["error"]) from None
    results[id_] = {"ok": True, "tools": tools[:200]}
    return public_mcp()


@router.post("/mcp/{id_}/call")
async def call_tool(id_: str, payload: ToolCall):
    row = require_enabled(id_)
    if payload.name not in {tool["name"] for tool in results.get(id_, {}).get("tools", [])}:
        raise HTTPException(409, "请先测试连接并从可用工具中选择。")
    if len(json.dumps(payload.arguments)) > 32000:
        raise HTTPException(422, "工具参数过长。")
    try:
        async with asyncio.timeout(12), connect(row) as client:
            require_enabled(id_, row)
            result = await client.call_tool(payload.name, payload.arguments)
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(409, describe_error(error)) from None
    require_enabled(id_, row)
    if result.is_error:
        raise HTTPException(409, "MCP 服务报告工具执行失败。")
    text = "\n".join(item.text for item in result.content if item.type == "text")
    secret = decrypt(row["secret"])
    values = [secret] if row["transport"] == "http" else (json.loads(secret).values() if secret else [])
    for value in values:
        if value:
            text = text.replace(value, "[已隐藏]")
    return {"text": text[:8000], "has_non_text": any(item.type != "text" for item in result.content)}
