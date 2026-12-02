from __future__ import annotations

import asyncio
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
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


def _launch_isolated_app_window(url: str) -> subprocess.Popen | None:
    """
    Launch Edge/Chrome in standalone App window mode (--app=) with a dedicated --user-data-dir.
    Using an isolated user-data-dir guarantees:
      1. Zero conflict with any existing elevated/normal Edge browser process;
      2. Pure desktop software window (no tabs, no address bar);
      3. Process stays attached until the user closes the SaveFlow window.
    """
    profile_dir = Path(tempfile.gettempdir()) / "SaveFlow-AppProfile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    candidates = [
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]

    for exe in candidates:
        if not exe.is_file():
            continue
        try:
            return subprocess.Popen(
                [
                    str(exe),
                    f"--app={url}",
                    f"--user-data-dir={profile_dir}",
                    "--window-size=540,860",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-extensions",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            continue
    return None


def main() -> None:
    _setup_windowed_logging()
    logger = logging.getLogger("saveflow.desktop")

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    no_window = "--no-browser" in sys.argv or "--no-window" in sys.argv
    port = _find_free_port(int(os.environ.get("PORT", "7860")))
    ffmpeg_bin = _locate_ffmpeg()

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

    app_proc = _launch_isolated_app_window(url)
    if app_proc is not None:
        logger.info("Opened isolated desktop App window (PID=%s)", app_proc.pid)
        try:
            app_proc.wait()
        finally:
            logger.info("App window closed; shutting down SaveFlow server.")
            server.should_exit = True
            server_thread.join(timeout=4.0)
    else:
        logger.warning("Neither Edge nor Chrome found; falling back to default browser.")
        webbrowser.open(url)
        try:
            server_thread.join()
        except KeyboardInterrupt:
            server.should_exit = True


if __name__ == "__main__":
    main()
