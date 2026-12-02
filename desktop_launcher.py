from __future__ import annotations

import asyncio
import logging
import os
import shutil
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

import uvicorn


def _get_exe_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _get_base_dirs() -> list[Path]:
    dirs: list[Path] = [_get_exe_dir()]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        dirs.append(Path(meipass))
    return dirs


def _setup_windowed_logging() -> Path:
    """Redirect stdout/stderr to saveflow.log when running under PyInstaller --windowed (no console)."""
    log_path = _get_exe_dir() / "saveflow.log"
    try:
        log_file = open(log_path, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_file
        if sys.stderr is None:
            sys.stderr = log_file
    except OSError:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8")],
        force=True,
    )
    return log_path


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


def _wait_until_healthy(url: str, timeout_sec: float = 15.0) -> bool:
    health_url = f"{url}/api/health"
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.15)
    return False


def main() -> None:
    _setup_windowed_logging()
    logger = logging.getLogger("saveflow.desktop")

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    no_window = "--no-browser" in sys.argv or "--no-window" in sys.argv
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

    from backend.config import get_settings
    from backend.main import create_app

    url = f"http://127.0.0.1:{port}"
    logger.info("Starting SaveFlow Desktop on %s (ffmpeg=%s)", url, ffmpeg_bin)

    app = create_app(get_settings())
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_config=None,
        access_log=False,
    )
    server = uvicorn.Server(config)

    if no_window:
        server.run()
        return

    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    if not _wait_until_healthy(url):
        logger.error("Local backend failed to become ready within timeout.")
        server.should_exit = True
        return

    import webview

    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.create_window(
        title="SaveFlow · 网页媒体与文件嗅探",
        url=url,
        width=540,
        height=860,
        min_size=(400, 620),
        resizable=True,
        text_select=True,
    )

    try:
        webview.start(gui="edgechromium", private_mode=False)
    except Exception:
        logger.exception("WebView2 failed; retrying with default GUI backend.")
        webview.start(private_mode=False)
    finally:
        logger.info("Desktop window closed; shutting down SaveFlow server.")
        server.should_exit = True
        server_thread.join(timeout=4.0)


if __name__ == "__main__":
    main()
