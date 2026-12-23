import argparse
import contextlib
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser

from . import store


def open_ui():
    url = "http://127.0.0.1:18780/"
    for _ in range(60):
        try:
            with urllib.request.urlopen(url, timeout=1):
                webbrowser.open(url)
                return
        except (OSError, ValueError):
            time.sleep(0.35)


def spawn(command, env, desktop):
    streams = {"stdin": subprocess.DEVNULL, "stdout": sys.stdout, "stderr": sys.stderr,
               "creationflags": subprocess.CREATE_NO_WINDOW} if desktop else {}
    return subprocess.Popen(command, cwd=store.ROOT, env=env, **streams)


def launch_child(environment, module, env, desktop=False):
    executable = store.ROOT / environment / "Scripts/python.exe"
    if not executable.is_file():
        print(f"缺少 {environment}，请检查 setup.ps1 的安装结果。", flush=True)
        return None
    return spawn([str(executable), "-X", "utf8", "-m", module], env, desktop)


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--probe", action="store_true")
    mode.add_argument("--headless", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--settings", action="store_true")
    parser.add_argument("--no-voiceprint", action="store_true")
    parser.add_argument("--desktop-session", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    env = os.environ.copy()
    env["PATH"] = str(store.ROOT / "runtime/bin") + os.pathsep + env["PATH"]
    processes = []
    try:
        backend = launch_child(".backend-venv", "desktop.upstream_server", env, args.desktop_session)
        if backend:
            processes.append(backend)
        if not args.probe and not args.no_voiceprint:
            voiceprint = launch_child(".voice-venv", "desktop.voiceprint", env, args.desktop_session)
            if voiceprint:
                processes.append(voiceprint)
        command = [sys.executable, "-X", "utf8", "-m", "desktop.main"]
        if args.probe or args.headless:
            if not backend:
                return 1
            import socket
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                if backend.poll() is not None:
                    print("小智后端启动失败。", file=sys.stderr)
                    return backend.returncode or 1
                try:
                    with socket.create_connection(("127.0.0.1", 18000), timeout=0.5):
                        break
                except OSError:
                    time.sleep(0.35)
            else:
                print("等待小智后端启动超时。", file=sys.stderr)
                return 1
            command.append("--probe" if args.probe else "--headless")
        elif args.settings and not args.no_browser:
            threading.Thread(target=open_ui, daemon=True).start()
        if args.desktop_session:
            gateway = spawn(command, env, args.desktop_session)
            processes.insert(0, gateway)
            parent_closed = threading.Event()

            def wait_for_parent():
                sys.stdin.buffer.read()
                parent_closed.set()

            threading.Thread(target=wait_for_parent, daemon=True).start()
            while gateway.poll() is None and not parent_closed.wait(0.25):
                pass
            return gateway.returncode or 0
        return subprocess.call(command, cwd=store.ROOT, env=env)
    finally:
        for process in processes:
            if process.poll() is None:
                with contextlib.suppress(OSError):
                    process.terminate()
        for process in processes:
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=2)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)

