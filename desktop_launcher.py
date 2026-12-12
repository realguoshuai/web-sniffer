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
from typing import Mapping

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse


def _get_exe_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _resolve_cookie_file(exe_dir: Path | None = None) -> Path:
    """cookie.txt lives next to SaveFlow.exe so the user just drops the file there."""
    return (exe_dir or _get_exe_dir()) / "cookie.txt"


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


def _clean_browser_env(
    base_env: Mapping[str, str] | None = None,
    exe_dir: Path | None = None,
    meipass: Path | None = None,
) -> dict[str, str]:
    """Strip PyInstaller _internal / _MEI paths so child Chrome/Edge processes never load bundled Python DLLs."""
    env = dict(os.environ if base_env is None else base_env)
    for key in ("_MEIPASS2", "PYTHONHOME", "PYTHONPATH"):
        env.pop(key, None)

    resolved_exe = str((exe_dir or _get_exe_dir())).lower()
    raw_meipass = meipass if meipass is not None else getattr(sys, "_MEIPASS", None)
    resolved_mei = str(raw_meipass).lower() if raw_meipass else ""

    raw_path = env.get("PATH", "")
    clean_parts: list[str] = []
    for entry in raw_path.split(os.pathsep):
        low = entry.strip().lower()
        if not low:
            continue
        if resolved_exe and low.startswith(resolved_exe):
            continue
        if resolved_mei and low.startswith(resolved_mei):
            continue
        clean_parts.append(entry)
    env["PATH"] = os.pathsep.join(clean_parts)
    return env


def _probe_writable_dir(target: Path) -> bool:
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe = target / f".write_probe_{os.getpid()}"
        probe.write_bytes(b"ok")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _resolve_profile_dir(
    local_app_data: str | None = None,
    temp_dir: str | None = None,
    exe_dir: Path | None = None,
) -> tuple[Path, bool]:
    """
    Pick a writable Chromium user-data-dir.
    Returns (chosen_dir, fell_back_to_exe_dir). Falling back to exe_dir signals restricted OS/AV sandboxing.
    """
    local_app = (os.environ.get("LOCALAPPDATA", "") if local_app_data is None else local_app_data).strip()
    temp_base = (tempfile.gettempdir() if temp_dir is None else temp_dir).strip()
    fallback_base = exe_dir or _get_exe_dir()

    candidates: list[tuple[Path, bool]] = []
    if local_app:
        candidates.append((Path(local_app) / "SaveFlow" / "AppProfile", False))
    if temp_base:
        temp_path = Path(temp_base)
        # tempfile.gettempdir() itself falls back to cwd when %TEMP% is unwritable.
        is_cwd_fallback = temp_path.resolve() == fallback_base.resolve()
        candidates.append((temp_path / "SaveFlow-AppProfile", is_cwd_fallback))
    candidates.append((fallback_base / "SaveFlow-AppProfile", True))

    for cand, is_fallback in candidates:
        if _probe_writable_dir(cand):
            return cand, is_fallback

    last = fallback_base / "SaveFlow-AppProfile"
    return last, True


class DesktopSessionTracker:
    """
    Tracks active desktop UI heartbeat connections so early browser PID handoff
    (e.g. Edge Startup Boost / single-instance delegation) never kills Uvicorn prematurely.
    """

    def __init__(self, started_at: float | None = None) -> None:
        self._lock = threading.Lock()
        self.started_at = time.monotonic() if started_at is None else started_at
        self.active_clients = 0
        self.ever_connected = False
        self.last_disconnect_at: float | None = None

    def connect(self) -> None:
        with self._lock:
            self.active_clients += 1
            self.ever_connected = True
            self.last_disconnect_at = None

    def disconnect(self, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        with self._lock:
            self.active_clients = max(0, self.active_clients - 1)
            if self.active_clients == 0:
                self.last_disconnect_at = ts

    def should_shutdown(
        self,
        now: float | None = None,
        *,
        app_proc_alive: bool,
        disconnect_grace_sec: float = 4.0,
        startup_timeout_sec: float = 25.0,
    ) -> bool:
        ts = time.monotonic() if now is None else now
        with self._lock:
            if self.active_clients > 0:
                return False
            if self.ever_connected:
                return (
                    self.last_disconnect_at is not None
                    and (ts - self.last_disconnect_at) >= disconnect_grace_sec
                )
            if app_proc_alive:
                return False
            return (ts - self.started_at) >= startup_timeout_sec


def _attach_desktop_heartbeat(
    app: FastAPI,
    tracker: DesktopSessionTracker,
    stop_event: threading.Event,
) -> None:
    @app.get("/api/desktop/heartbeat")
    async def desktop_heartbeat(request: Request) -> StreamingResponse:
        async def event_stream():
            tracker.connect()
            try:
                yield ": connected\n\n"
                ticks = 0
                while not stop_event.is_set():
                    if await request.is_disconnected():
                        break
                    await asyncio.sleep(0.5)
                    ticks += 1
                    if ticks % 4 == 0:
                        yield ": ping\n\n"
            finally:
                tracker.disconnect()

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-store",
                "X-Accel-Buffering": "no",
            },
        )


def _launch_isolated_app_window(
    app_url: str,
    profile_dir: Path,
) -> tuple[subprocess.Popen, Path] | None:
    """
    Launch Chrome (preferred) or Edge in standalone App window mode (--app=) with a dedicated
    user-data-dir, clean PATH, disabled background mode, and loopback proxy bypass.
    """
    candidates = [
        Path(os.environ.get("PROGRAMFILES", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    ]
    clean_env = _clean_browser_env()

    for exe in candidates:
        if not exe.is_file():
            continue
        try:
            proc = subprocess.Popen(
                [
                    str(exe),
                    f"--app={app_url}",
                    f"--user-data-dir={profile_dir}",
                    "--window-size=540,860",
                    "--proxy-bypass-list=127.0.0.1;localhost",
                    "--disable-background-mode",
                    "--disable-features=EdgeStartupBoost",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-extensions",
                ],
                cwd=str(exe.parent),
                env=clean_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return proc, exe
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
    # Built-in login cookie: drop cookie.txt next to SaveFlow.exe and it is picked up automatically.
    os.environ.setdefault("COOKIE_FILE", str(_resolve_cookie_file()))

    from backend.config import get_settings
    from backend.main import create_app

    base_url = f"http://127.0.0.1:{port}"
    desktop_url = f"{base_url}/?desktop=1"
    logger.info("Starting SaveFlow Desktop on %s (ffmpeg=%s)", base_url, ffmpeg_bin)

    app = create_app(get_settings())
    tracker = DesktopSessionTracker()
    stop_event = threading.Event()
    _attach_desktop_heartbeat(app, tracker, stop_event)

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

    if not _wait_until_healthy(base_url):
        logger.error("Local backend failed to become ready within timeout.")
        stop_event.set()
        server.should_exit = True
        return

    profile_dir, fell_back_to_exe = _resolve_profile_dir()
    if fell_back_to_exe:
        logger.warning(
            "Unable to write to LOCALAPPDATA/TEMP; using %s. "
            "If the App window appears blank, move SaveFlow to a regular folder (e.g. D:\\SaveFlow) "
            "and unblock SaveFlow.exe in Windows/antivirus settings.",
            profile_dir,
        )

    launched = _launch_isolated_app_window(desktop_url, profile_dir)
    app_proc: subprocess.Popen | None = None
    if launched is not None:
        app_proc, browser_exe = launched
        logger.info(
            "Opened isolated desktop App window (PID=%s, browser=%s, profile=%s)",
            app_proc.pid,
            browser_exe.name,
            profile_dir,
        )
    else:
        logger.warning("Neither Chrome nor Edge found; falling back to default browser.")
        webbrowser.open(desktop_url)

    try:
        while server_thread.is_alive():
            proc_alive = app_proc is not None and app_proc.poll() is None
            if tracker.should_shutdown(app_proc_alive=proc_alive):
                logger.info(
                    "Desktop window closed (ever_connected=%s); shutting down SaveFlow server.",
                    tracker.ever_connected,
                )
                break
            time.sleep(0.4)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.should_exit = True
        server_thread.join(timeout=4.0)


if __name__ == "__main__":
    main()
