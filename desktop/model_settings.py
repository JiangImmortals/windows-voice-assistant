"""Local OpenAI-compatible model configuration and Windows user-scoped key storage."""
import base64
import ctypes
import os
from ctypes import wintypes
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit

from . import store

NOT_CONFIGURED = "请先在设置中填写大模型 API 地址和模型名。"
KEY_UNAVAILABLE = "无法读取本机保存的 API 密钥，请在设置中重新填写。"


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def dpapi(data, encrypt):
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buffer))
    output = Blob()
    library = ctypes.WinDLL("crypt32", use_last_error=True)
    function = library.CryptProtectData if encrypt else library.CryptUnprotectData
    function.argtypes = (
        ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob),
    )
    function.restype = wintypes.BOOL
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes, free.restype = (ctypes.c_void_p,), ctypes.c_void_p
        free(output.data)


@dataclass(frozen=True)
class Model:
    base_url: str
    model_name: str
    api_key: str = field(default="", repr=False)

    @property
    def configured(self):
        return bool(self.base_url and self.model_name)


def current_values():
    with store.db() as connection:
        return dict(connection.execute("SELECT key, value FROM options WHERE key LIKE 'model.%'"))


def public_settings():
    values = current_values()
    base_url, model_name = values.get("model.base_url", ""), values.get("model.name", "")
    return {"base_url": base_url, "model_name": model_name, "configured": bool(base_url and model_name),
            "has_api_key": bool(values.get("model.key")), "environment_key": bool(environment_key(base_url))}


def saved_key(values):
    try:
        encrypted = values.get("model.key", "")
        return dpapi(base64.b64decode(encrypted, validate=True), encrypt=False).decode() if encrypted else ""
    except (OSError, ValueError) as error:
        raise ValueError(KEY_UNAVAILABLE) from error


def saved_model():
    values = current_values()
    base_url = values.get("model.base_url", "")
    return Model(base_url, values.get("model.name", ""), saved_key(values) or environment_key(base_url))


def validate(base_url, model_name, api_key):
    base_url, model_name, api_key = base_url.strip(), model_name.strip(), api_key.strip()
    try:
        parsed = urlsplit(base_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
                or parsed.query or parsed.fragment or (parsed.port is not None and not 1 <= parsed.port <= 65535)
                or "\\" in base_url or any(c.isspace() or ord(c) < 32 for c in base_url)):
            raise ValueError
    except ValueError as error:
        raise ValueError("请输入有效的 HTTP 或 HTTPS API 地址。地址中请勿填写密钥或查询参数。") from error
    if not model_name or any(ord(c) < 32 for c in model_name):
        raise ValueError("请填写服务商提供的模型名。")
    if any(not 33 <= ord(c) <= 126 for c in api_key):
        raise ValueError("API 密钥不能含空格或换行。")
    path = parsed.path.rstrip("/").removesuffix("/chat/completions").rstrip("/")
    return Model(urlunsplit((parsed.scheme, parsed.netloc, path, "", "")), model_name, api_key)


def environment_key(base_url):
    try:
        env = validate(os.environ.get("BASE_URL", ""), "environment", os.environ.get("API_KEY", ""))
    except ValueError:
        return ""
    return env.api_key if env.base_url == base_url else ""


def edited_model(base_url, model_name, new_key, *, for_test=False):
    model = validate(base_url, model_name, new_key or "")
    if new_key is None:
        if for_test and (key := environment_key(model.base_url)):
            return Model(model.base_url, model.model_name, key)
        values = current_values()
        if values.get("model.base_url") == model.base_url:
            return Model(model.base_url, model.model_name, saved_key(values))
    return model


def save(model):
    secret = base64.b64encode(dpapi(model.api_key.encode(), encrypt=True)).decode() if model.api_key else ""
    store.set_settings({"model.base_url": model.base_url, "model.name": model.model_name, "model.key": secret})
