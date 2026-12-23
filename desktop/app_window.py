"""Windows window and notification-area controls for the local Xiaozhi app."""
import ctypes
from ctypes import wintypes
import html
import json
import logging
import os
import subprocess
import threading
import time
from urllib.request import ProxyHandler, Request, build_opener
from urllib.parse import urlencode

from . import store

TITLE = "语音助手"
URL = "http://127.0.0.1:18780"
LOCAL_HTTP = build_opener(ProxyHandler({}))


def local_request(path, method="GET", body=None, *, timeout=None, native=False):
    headers = {'X-Voice-Desktop': store.protocol_token()} if native else {}
    if body is not None:
        headers['Content-Type'] = 'application/json'
        body = json.dumps(body).encode('utf-8')
    with LOCAL_HTTP.open(Request(URL + path, data=body, headers=headers, method=method),
                         timeout=timeout or (10 if method == 'POST' else 1.5)) as response:
        return json.load(response)


def backend_ready():
    try:
        state = local_request("/api/state")
        return isinstance(state.get("sessions"), list) and "model_configured" in state
    except (OSError, ValueError):
        return False


def window_page(message):
    return ('<!doctype html><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<style>body{font:16px "Segoe UI","Microsoft YaHei",sans-serif;background:#f8faf7;'
            'color:#21352e;padding:32px}h1{font-size:24px}</style>'
            f'<h1>{TITLE}</h1><p>{html.escape(message)}</p>')


class DesktopWindow:
    def __init__(self, webview, pystray, image, log_path):
        self.log_path = log_path
        self.shutdown = threading.Event()
        self.ready = threading.Event()
        self.service = None
        self.settings_requested = False
        self.voice_status = {}
        self.indicators = {False: image, True: microphone_icon(True)}
        self.page_ready = False
        self.window = webview.create_window(TITLE, html=window_page("正在连接本机语音服务…"),
                                            width=1040, height=740, min_size=(460, 380))
        self.tray = pystray.Icon("XiaozhiWindows", image, TITLE, pystray.Menu(
            pystray.MenuItem("打开语音助手", self.show, default=True),
            pystray.MenuItem(self.voice_status_label, None, enabled=False),
            pystray.MenuItem(self.start_voice_label, self.start_voice, enabled=self.can_start),
            pystray.MenuItem("停止语音", self.stop_voice, enabled=self.can_stop),
            pystray.MenuItem("打开设置", self.open_settings),
            pystray.MenuItem("语音输入记录 · Ctrl+Alt+Space", self.open_dictations),
            pystray.MenuItem("退出", self.quit),
        ))
        self.window.events.closing += self.close_to_tray
        self.window.events.minimized += self.window.hide
        self.window.events.loaded += self.page_loaded
        self.window.events.before_show += lambda: self.ready.set()

    def start(self):
        self.tray.run_detached()
        threading.Thread(target=self.monitor_voice, daemon=True).start()
        try:
            if not backend_ready():
                python = store.ROOT / ".desktop-venv/Scripts/python.exe"
                env = os.environ.copy()
                env["LOCALAPPDATA"] = str(store.DATA.parent)
                with self.log_path.open("ab") as output:
                    self.service = subprocess.Popen(
                        [str(python), "-X", "utf8", "-m", "desktop.launch", "--desktop-session"],
                        cwd=store.ROOT, env=env, stdin=subprocess.PIPE, stdout=output, stderr=output,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
            deadline = time.monotonic() + 50
            while not self.shutdown.is_set():
                if backend_ready():
                    self.window.load_url(URL + "/")
                    from .windows_dictation import hotkey_loop
                    def request(*args, **kwargs):
                        return local_request(*args, native=True, **kwargs)
                    threading.Thread(target=hotkey_loop, args=(self.shutdown, request, self.tray.notify), daemon=True).start()
                    return
                if time.monotonic() >= deadline or (self.service and self.service.poll() is not None):
                    raise RuntimeError("本机语音服务启动失败。可退出后重试。")
                self.shutdown.wait(0.4)
        except (OSError, RuntimeError) as error:
            logging.exception("Desktop service startup failed")
            if not self.shutdown.is_set():
                self.window.load_html(window_page(str(error)))

    def show(self, *_):
        if self.ready.is_set() and not self.shutdown.is_set():
            self.window.show()
            self.window.restore()

    def close_to_tray(self):
        if not self.shutdown.is_set():
            self.window.hide()
            return False

    def page_loaded(self):
        self.page_ready = bool((self.window.get_current_url() or "").startswith(URL + "/"))
        if self.page_ready and self.settings_requested:
            self.open_settings()

    def open_settings(self, *_):
        self.settings_requested = True
        self.show()
        if self.page_ready:
            self.window.evaluate_js("window.postMessage('xiaozhi-open-settings', window.location.origin)")
            self.settings_requested = False

    def voice_status_label(self, _item):
        if not self.voice_status:
            return "语音服务未连接"
        if self.voice_status.get('dictating'):
            return 'Windows 口述模式'
        if self.voice_status.get("enrolling"):
            return "正在录入声纹"
        if self.voice_status.get("listening"):
            return "正在听 · 麦克风已开启"
        if self.voice_status.get("status") == "connecting":
            return "正在连接语音"
        if self.voice_status.get("status") == "paused":
            return "语音已暂停"
        return "麦克风已关闭"

    def open_dictations(self, *_):
        self.show()
        if self.page_ready:
            self.window.evaluate_js("window.postMessage('voice-open-dictations', window.location.origin)")

    def can_start(self, _item):
        return self.voice_status.get("status") in {"idle", "paused"} and not self.voice_status.get("listening")

    def can_stop(self, _item):
        return bool(self.voice_status) and (self.voice_status.get("status") == "paused" or not self.can_start(_item))

    def start_voice_label(self, _item):
        return "继续语音" if self.voice_status.get("paused_session") else "开始语音"

    def monitor_voice(self):
        while not self.shutdown.is_set():
            try:
                status = local_request("/api/voice/status")
            except (OSError, ValueError):
                status = {}
            if status != self.voice_status:
                self.voice_status = status
                self.tray.title = status.get("assistant_name", TITLE) + " · " + self.voice_status_label(None)
                self.tray.icon = self.indicators[bool(status.get("listening"))]
                self.tray.update_menu()
            self.shutdown.wait(0.6)

    def voice_action(self, action):
        try:
            local_request("/api/" + action, "POST")
        except (OSError, ValueError):
            self.show()
            self.tray.notify("语音操作失败，请在语音助手窗口检查连接和设置。", TITLE)

    def start_voice(self, *_):
        session = self.voice_status.get("paused_session")
        self.voice_action("start?" + urlencode({"resume_session": session}) if session else "start")

    def stop_voice(self, *_):
        self.voice_action("stop")

    def quit(self, *_):
        self.shutdown.set()
        self.stop_voice()
        self.window.destroy()

    def clean_up(self):
        self.shutdown.set()
        self.tray.stop()
        if self.service:
            self.service.stdin.close()
            try:
                self.service.wait(timeout=12)
            except subprocess.TimeoutExpired:
                self.service.terminate()


def microphone_icon(listening=False):
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (64, 64))
    draw = ImageDraw.Draw(image)
    draw.ellipse((2, 2, 62, 62), fill="#185b46" if listening else "#53645c")
    draw.rounded_rectangle((26, 14, 38, 36), radius=6, fill="white")
    draw.arc((20, 21, 44, 43), 0, 180, fill="white", width=3)
    draw.line((32, 42, 32, 49), fill="white", width=3)
    draw.line((26, 49, 38, 49), fill="white", width=3)
    return image


def main():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    mutex = kernel.CreateMutexW(None, False, "Local\\XiaozhiWindows.Desktop")
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    already_open = ctypes.get_last_error() == 183
    user = ctypes.windll.user32
    try:
        if already_open:
            user.FindWindowW.restype = wintypes.HWND
            user.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)
            user.SetForegroundWindow.argtypes = (wintypes.HWND,)
            handle = user.FindWindowW(None, TITLE)
            if handle:
                user.ShowWindowAsync(handle, 9)
                user.SetForegroundWindow(handle)
            return
        store.DATA.mkdir(parents=True, exist_ok=True)
        log_path = store.DATA / "desktop-app.log"
        logging.basicConfig(filename=log_path, encoding="utf-8", level=logging.INFO)
        import pystray
        import webview

        app = DesktopWindow(webview, pystray, microphone_icon(), log_path)
        try:
            webview.start(app.start, gui="edgechromium")
        finally:
            app.clean_up()
    except Exception:
        logging.exception("Desktop window failed")
        user.MessageBoxW(None, "语音助手桌面窗口未能启动。请检查 WebView2 和桌面依赖。", TITLE, 0x10)
    finally:
        kernel.CloseHandle(mutex)


if __name__ == "__main__":
    main()
