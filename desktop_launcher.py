from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

import uvicorn


def _get_base_dirs() -> list[Path]:
    dirs: list[Path] = []
    if getattr(sys, "frozen", False):
        dirs.append(Path(sys.executable).resolve().parent)
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            dirs.append(Path(meipass))
    else:
        dirs.append(Path(__file__).resolve().parent)
    return dirs


def _locate_ffmpeg() -> str:
    for base in _get_base_dirs():
        for rel in (Path("bin") / "ffmpeg.exe", Path("ffmpeg.exe"), Path("bin") / "ffmpeg"):
            cand = base / rel
            if cand.is_file():
                return str(cand)
    found = shutil.which("ffmpeg")
    return found or "ffmpeg"


def _find_free_port(preferred: int = 7860) -> int:
    for port in [preferred, *range(preferred + 1, preferred + 25)]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _open_desktop_window(url: str) -> None:
    """Open SaveFlow in a standalone Edge/Chrome App window (no address bar), fallback to default browser."""
    browser_candidates = [
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    for exe in browser_candidates:
        if exe.is_file():
            try:
                subprocess.Popen(
                    [str(exe), f"--app={url}", "--window-size=520,880"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            except OSError:
                continue
    webbrowser.open(url)


def _wait_and_open(url: str, *, open_browser: bool) -> None:
    health_url = f"{url}/api/health"
    for _ in range(80):
        try:
            with urllib.request.urlopen(health_url, timeout=1.0) as resp:
                if resp.status == 200:
                    break
        except Exception:
            time.sleep(0.2)
    else:
        return
    if open_browser:
        _open_desktop_window(url)


def main() -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    no_browser = "--no-browser" in sys.argv
    port = _find_free_port(int(os.environ.get("PORT", "7860")))
    ffmpeg_bin = _locate_ffmpeg()

    # Configure local-only desktop mode before importing FastAPI app.
    os.environ["HOST"] = "127.0.0.1"
    os.environ["PORT"] = str(port)
    os.environ["FFMPEG_BIN"] = ffmpeg_bin
    os.environ.setdefault("ACCESS_PIN", "")
    # Allow Windows local proxy Fake-IP DNS (e.g. 198.18.x.x); scheme whitelist still blocks file:// etc.
    os.environ.setdefault("ALLOW_PRIVATE_URLS", "1")
    os.environ.setdefault("MAX_CONCURRENT_SNIFFS", "2")

    # Import after env setup so Settings picks up desktop defaults.
    from backend.config import get_settings
    from backend.main import create_app

    url = f"http://127.0.0.1:{port}"
    print("=" * 54)
    print("  SaveFlow 桌面便携版已启动")
    print(f"  本地访问地址: {url}")
    print(f"  FFmpeg 路径:  {ffmpeg_bin}")
    print("  提示: 仅本机 127.0.0.1 可访问；关闭此窗口即退出服务")
    print("=" * 54)

    threading.Thread(
        target=_wait_and_open,
        args=(url,),
        kwargs={"open_browser": not no_browser},
        daemon=True,
    ).start()

    app = create_app(get_settings())
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    try:
        server.run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
