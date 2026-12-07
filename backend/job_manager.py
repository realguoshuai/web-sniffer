from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import urljoin

import httpx
import yt_dlp

from backend.config import Settings
from backend.media_service import (
    HLS_CONCURRENCY,
    MAX_REDIRECTS,
    STREAM_CHUNK_SIZE,
    _format_ffmpeg_headers,
    download_hls_to_local_dir,
)
from backend.novel_engine import (
    ChapterLink,
    MAX_NOVEL_CHAPTERS,
    build_epub_file,
    build_txt_file,
    crawl_novel_chapters,
)
from backend.security import validate_public_url
from backend.sniffer import StoredMedia
from backend.ytdlp_engine import apply_cookie_header_to_ydl

logger = logging.getLogger(__name__)

VALID_JOB_KINDS = {"hls_mp4", "ytdlp_mp4", "dash_mux", "extract_mp3", "novel_txt", "novel_epub"}


def _resolve_ytdlp_ffmpeg_location(ffmpeg_bin: str) -> str | None:
    """
    Resolve ffmpeg to an absolute path for yt-dlp's `ffmpeg_location`.
    Passing bare "ffmpeg" makes yt-dlp check `./ffmpeg` instead of `$PATH` and fail on Linux/Docker.
    """
    raw = (ffmpeg_bin or "").strip()
    if not raw:
        return None
    cand = Path(raw)
    if cand.exists():
        return str(cand.resolve())
    found = shutil.which(raw)
    return str(Path(found).resolve()) if found else None


class _JobCancelled(Exception):
    """Internal signal to abort an in-progress yt-dlp/ffmpeg job."""


@dataclass
class JobState:
    id: str
    media_id: str
    kind: str  # "hls_mp4" | "ytdlp_mp4" | "extract_mp3"
    filename: str
    mime: str
    status: str = "pending"  # "pending" | "running" | "done" | "error" | "cancelled"
    progress: int | None = 0  # 0..100, or None when indeterminate
    message: str = "等待处理..."
    size: int | None = None
    output_path: Path | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    cancelled: bool = False
    process: asyncio.subprocess.Process | None = None
    task: asyncio.Task[None] | None = None
    subscribers: list[asyncio.Queue[dict[str, Any]]] = field(default_factory=list)

    def snapshot(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "media_id": self.media_id,
            "kind": self.kind,
            "status": self.status,
            "progress": self.progress,
            "message": self.message,
            "filename": self.filename,
            "mime": self.mime,
            "size": self.size,
            "error": self.error,
            "download_url": f"/api/jobs/{self.id}/file" if self.status == "done" else None,
        }


def _format_mmss(seconds: float) -> str:
    total = max(0, int(seconds))
    m, s = divmod(total, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _format_mb(byte_count: int) -> str:
    if byte_count < 1024 * 1024:
        return f"{byte_count / 1024:.0f} KB"
    return f"{byte_count / (1024 * 1024):.1f} MB"


class JobManager:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._jobs: dict[str, JobState] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._job_semaphore = asyncio.Semaphore(max(1, settings.max_concurrent_jobs))

    def _prune(self) -> None:
        cutoff = time.time() - self._settings.media_ttl_seconds
        expired = [
            jid
            for jid, j in self._jobs.items()
            if j.status in {"done", "error", "cancelled"} and j.created_at < cutoff
        ]
        for jid in expired:
            self._jobs.pop(jid, None)

    def get(self, job_id: str) -> JobState | None:
        self._prune()
        return self._jobs.get(job_id)

    def _notify(self, job: JobState) -> None:
        snap = job.snapshot()
        for q in list(job.subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(snap)
            except asyncio.QueueFull:
                pass

    def _notify_threadsafe(self, job: JobState) -> None:
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._notify, job)

    def create_job(self, stored: StoredMedia, kind: str, *, force: bool = False) -> JobState:
        self._prune()
        if kind not in VALID_JOB_KINDS:
            raise ValueError(f"不支持的任务类型: {kind}")

        self._loop = asyncio.get_running_loop()
        base_stem = Path(stored.item.filename or "media").stem
        if kind == "extract_mp3":
            filename = f"{base_stem}.mp3"
            mime = "audio/mpeg"
        else:
            filename = f"{base_stem}.mp4"
            mime = "video/mp4"

        # Reuse already completed job for same (media_id, kind) unless caller forced a fresh download.
        for existing_id, existing in list(self._jobs.items()):
            if (
                existing.media_id == stored.item.id
                and existing.kind == kind
                and existing.status == "done"
            ):
                if force:
                    if existing.output_path:
                        existing.output_path.unlink(missing_ok=True)
                    self._jobs.pop(existing_id, None)
                elif existing.output_path and existing.output_path.exists():
                    return existing

        job = JobState(
            id=secrets.token_urlsafe(10),
            media_id=stored.item.id,
            kind=kind,
            filename=filename,
            mime=mime,
            status="running",
            progress=0,
            message="任务已启动...",
        )
        self._jobs[job.id] = job
        job.task = asyncio.create_task(self._run_job(job, stored))
        return job

    def create_novel_job(
        self,
        *,
        book_title: str,
        page_url: str,
        chapters: list[ChapterLink],
        export_format: str,
        custom_cookie: str | None = None,
    ) -> JobState:
        self._prune()
        if export_format not in {"txt", "epub"}:
            raise ValueError("仅支持导出 txt 或 epub 格式")
        if not chapters:
            raise ValueError("章节列表为空")
        if len(chapters) > MAX_NOVEL_CHAPTERS:
            raise ValueError(f"单次最多打包 {MAX_NOVEL_CHAPTERS} 章，请缩小起止范围")

        self._loop = asyncio.get_running_loop()
        safe_name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", book_title).strip("._ ")[:48] or "novel"
        ext = "epub" if export_format == "epub" else "txt"
        mime = "application/epub+zip" if ext == "epub" else "text/plain; charset=utf-8"

        job = JobState(
            id=secrets.token_urlsafe(10),
            media_id=f"novel_{secrets.token_hex(4)}",
            kind=f"novel_{ext}",
            filename=f"{safe_name}.{ext}",
            mime=mime,
            status="running",
            progress=0,
            message=f"准备抓取 {len(chapters)} 章...",
        )
        self._jobs[job.id] = job
        job.task = asyncio.create_task(
            self._run_novel_job(job, book_title, page_url, chapters, ext, custom_cookie)
        )
        return job

    async def _run_novel_job(
        self,
        job: JobState,
        book_title: str,
        page_url: str,
        chapters: list[ChapterLink],
        ext: str,
        custom_cookie: str | None,
    ) -> None:
        try:
            def on_progress(done: int, total: int, ch_title: str) -> None:
                pct = min(94, max(1, int((done / max(total, 1)) * 94)))
                job.progress = pct
                short_title = ch_title[:20]
                job.message = f"已抓 {done}/{total} 章 · {short_title}"
                self._notify(job)

            crawled = await crawl_novel_chapters(
                chapters,
                referer=page_url,
                custom_cookie=custom_cookie,
                allow_private=self._settings.allow_private_urls,
                on_progress=on_progress,
                is_cancelled=lambda: job.cancelled,
            )
            if job.cancelled:
                raise _JobCancelled()

            job.progress = 96
            job.message = f"正在生成 {ext.upper()} 文件..."
            self._notify(job)

            out_path = self._settings.temp_dir / f"{job.id}.{ext}"
            if ext == "epub":
                await asyncio.to_thread(build_epub_file, book_title, crawled, out_path)
            else:
                await asyncio.to_thread(build_txt_file, book_title, crawled, out_path)

            job.output_path = out_path
            job.size = out_path.stat().st_size
            job.progress = 100
            job.status = "done"
            job.message = f"打包完成 · 共 {len(crawled)} 章 ({_format_mb(job.size)})"
            self._notify(job)
        except (asyncio.CancelledError, _JobCancelled):
            job.status = "cancelled"
            job.message = "已取消抓取"
            self._notify(job)
        except Exception as exc:
            logger.warning("Novel job %s failed: %s", job.id, exc)
            job.status = "error"
            job.error = str(exc)
            job.message = f"失败：{exc}"
            self._notify(job)

    async def cancel(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if not job:
            return False
        if job.status in {"done", "error", "cancelled"}:
            return True
        job.cancelled = True
        job.status = "cancelled"
        job.message = "已取消任务"
        if job.process and job.process.returncode is None:
            try:
                job.process.kill()
            except ProcessLookupError:
                pass
        if job.task and not job.task.done():
            job.task.cancel()
        self._notify(job)
        return True

    async def shutdown(self) -> None:
        for job_id in list(self._jobs.keys()):
            await self.cancel(job_id)

    async def subscribe_sse(self, job_id: str) -> AsyncIterator[str]:
        job = self.get(job_id)
        if not job:
            yield f"data: {json.dumps({'status': 'error', 'error': '任务不存在或已过期'}, ensure_ascii=False)}\n\n"
            return

        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
        job.subscribers.append(queue)
        try:
            yield f"data: {json.dumps(job.snapshot(), ensure_ascii=False)}\n\n"
            if job.status in {"done", "error", "cancelled"}:
                return
            while True:
                try:
                    snap = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {json.dumps(snap, ensure_ascii=False)}\n\n"
                    if snap["status"] in {"done", "error", "cancelled"}:
                        break
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    if job.status in {"done", "error", "cancelled"}:
                        yield f"data: {json.dumps(job.snapshot(), ensure_ascii=False)}\n\n"
                        break
        finally:
            if queue in job.subscribers:
                job.subscribers.remove(queue)

    async def _run_job(self, job: JobState, stored: StoredMedia) -> None:
        try:
            if self._job_semaphore.locked():
                job.message = "云端队列等待中，前序任务完成后自动开始..."
                self._notify(job)
            async with self._job_semaphore:
                if job.cancelled:
                    raise _JobCancelled()
                if job.kind == "ytdlp_mp4" or (
                    job.kind == "extract_mp3" and stored.item.ytdlp_format
                ):
                    await self._run_ytdlp_job(job, stored)
                elif job.kind == "hls_mp4":
                    await self._run_ffmpeg_hls(job, stored)
                elif job.kind == "dash_mux":
                    await self._run_dash_mux(job, stored)
                elif job.kind == "extract_mp3":
                    await self._run_ffmpeg_mp3(job, stored)
        except (asyncio.CancelledError, _JobCancelled):
            job.status = "cancelled"
            job.message = "已取消任务"
            self._notify(job)
        except Exception as exc:
            if job.cancelled:
                job.status = "cancelled"
                job.message = "已取消任务"
            else:
                logger.warning("Job %s (%s) failed: %s", job.id, job.kind, exc)
                job.status = "error"
                job.error = str(exc)
                job.message = f"失败：{exc}"
            self._notify(job)

    async def _run_ffmpeg_with_progress(
        self,
        job: JobState,
        cmd: list[str],
        duration: float | None,
        phase_label: str,
        *,
        read_timeout: float = 60.0,
        total_timeout: float = 900.0,
    ) -> tuple[int, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("服务端未安装 ffmpeg，无法处理该媒体") from exc

        job.process = proc
        stderr_task = asyncio.create_task(proc.stderr.read()) if proc.stderr else None
        out_time_sec = 0.0
        total_size = 0
        last_push = 0.0
        deadline = time.monotonic() + total_timeout

        async def _kill_proc() -> None:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass
            if stderr_task and not stderr_task.done():
                stderr_task.cancel()
                try:
                    await stderr_task
                except BaseException:
                    pass

        try:
            assert proc.stdout is not None
            while True:
                if job.cancelled:
                    await _kill_proc()
                    raise _JobCancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    await _kill_proc()
                    raise RuntimeError(f"{phase_label}超时（任务总耗时超过上限）")
                step_timeout = min(read_timeout, remaining)
                try:
                    line_bytes = await asyncio.wait_for(
                        proc.stdout.readline(), timeout=step_timeout
                    )
                except asyncio.TimeoutError as exc:
                    await _kill_proc()
                    raise RuntimeError(f"{phase_label}超时（源流长时间无进度响应）") from exc
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="ignore").strip()
                if line.startswith("out_time_us="):
                    raw = line.split("=", 1)[1]
                    if raw.isdigit():
                        out_time_sec = int(raw) / 1_000_000.0
                elif line.startswith("total_size="):
                    raw = line.split("=", 1)[1]
                    if raw.isdigit():
                        total_size = int(raw)
                elif line.startswith("progress="):
                    now = time.monotonic()
                    if now - last_push >= 0.45:
                        last_push = now
                        if duration and duration > 0:
                            pct = min(98, max(1, int((out_time_sec / duration) * 100)))
                            job.progress = pct
                            size_hint = f" · {_format_mb(total_size)}" if total_size else ""
                            job.message = f"{phase_label} {pct}%{size_hint}"
                        else:
                            job.progress = None
                            size_hint = f" · {_format_mb(total_size)}" if total_size else ""
                            job.message = f"{phase_label} {_format_mmss(out_time_sec)}{size_hint}"
                        self._notify(job)

            rc = await asyncio.wait_for(proc.wait(), timeout=max(5.0, min(300.0, deadline - time.monotonic())))
            stderr_bytes = await stderr_task if stderr_task else b""
            return rc, stderr_bytes.decode("utf-8", errors="ignore").strip()
        finally:
            job.process = None

    async def _run_ffmpeg_hls(self, job: JobState, stored: StoredMedia) -> None:
        await validate_public_url(
            stored.item.url, allow_private=self._settings.allow_private_urls
        )
        target_path = self._settings.temp_dir / f"{job.id}.mp4"
        tmp_path = self._settings.temp_dir / f"{job.id}.tmp.mp4"
        seg_dir = self._settings.temp_dir / f"hls_job_{job.id}"
        header_arg = _format_ffmpeg_headers(stored.headers)

        local_m3u8: Path | None = None
        parsed_duration: float | None = stored.item.duration

        def on_hls_progress(done: int, total: int, total_bytes: int, speed_bps: float) -> None:
            pct = min(88, max(1, int((done / max(1, total)) * 88)))
            speed_str = f" · {_format_mb(int(speed_bps))}/s" if speed_bps > 0 else ""
            job.progress = pct
            job.message = f"{HLS_CONCURRENCY}线程拉片 {pct}% ({done}/{total}) · {_format_mb(total_bytes)}{speed_str}"
            self._notify(job)

        job.progress = 1
        job.message = "正在解析 HLS 切片列表..."
        self._notify(job)

        try:
            dl_res = await download_hls_to_local_dir(
                stored.item.url,
                dict(stored.headers),
                seg_dir,
                allow_private=self._settings.allow_private_urls,
                max_duration_seconds=self._settings.max_hls_duration_seconds,
                is_cancelled=lambda: job.cancelled,
                on_progress=on_hls_progress,
            )
            if dl_res is not None:
                local_m3u8, parsed_pl = dl_res
                if parsed_pl.total_duration > 0:
                    parsed_duration = parsed_pl.total_duration
                job.progress = 90
                job.message = "拉片完成，正在本地无损封装 MP4..."
                self._notify(job)
        except asyncio.CancelledError as exc:
            shutil.rmtree(seg_dir, ignore_errors=True)
            raise _JobCancelled() from exc
        except Exception as exc:
            if job.cancelled:
                shutil.rmtree(seg_dir, ignore_errors=True)
                raise _JobCancelled() from exc
            logger.info("Concurrent HLS download fallback to direct ffmpeg: %s", exc)
            shutil.rmtree(seg_dir, ignore_errors=True)
            local_m3u8 = None

        attempts: list[tuple[str, list[str]]] = [
            (
                "本地无损封装 MP4" if local_m3u8 else "无损封装 MP4",
                ["-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart"],
            ),
            (
                "本地直拷封装 MP4" if local_m3u8 else "直拷封装 MP4",
                ["-c", "copy", "-movflags", "+faststart"],
            ),
            (
                "兼容转码 MP4",
                [
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                ],
            ),
        ]

        last_err = ""
        try:
            for label, codec_args in attempts:
                tmp_path.unlink(missing_ok=True)
                job.message = f"正在{label}..."
                self._notify(job)

                if local_m3u8 is not None:
                    cmd = [
                        self._settings.ffmpeg_bin,
                        "-hide_banner",
                        "-loglevel", "error",
                        "-nostats",
                        "-progress", "pipe:1",
                        "-y",
                        "-allowed_extensions", "ALL",
                        "-protocol_whitelist", "file,crypto,data",
                        "-i", str(local_m3u8),
                        "-t", str(self._settings.max_hls_duration_seconds),
                        *codec_args,
                        str(tmp_path),
                    ]
                else:
                    cmd = [
                        self._settings.ffmpeg_bin,
                        "-hide_banner",
                        "-loglevel", "error",
                        "-nostats",
                        "-progress", "pipe:1",
                        "-y",
                        "-allowed_extensions", "ALL",
                        "-protocol_whitelist", "http,https,tcp,tls,crypto,data",
                        "-http_persistent", "1",
                        "-multiple_requests", "1",
                    ]
                    if header_arg:
                        cmd.extend(["-headers", header_arg])
                    cmd.extend([
                        "-i", stored.item.url,
                        "-t", str(self._settings.max_hls_duration_seconds),
                        *codec_args,
                        str(tmp_path),
                    ])

                rc, stderr = await self._run_ffmpeg_with_progress(
                    job, cmd, parsed_duration, label
                )
                if rc == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0:
                    tmp_path.replace(target_path)
                    job.output_path = target_path
                    job.size = target_path.stat().st_size
                    stored.item.size = job.size
                    job.progress = 100
                    job.status = "done"
                    job.message = f"封装完成 ({_format_mb(job.size)})"
                    self._notify(job)
                    return
                last_err = stderr

            tmp_path.unlink(missing_ok=True)
            raise RuntimeError(f"HLS 合并失败：{last_err[-180:] or '源流可能加密或已失效'}")
        finally:
            shutil.rmtree(seg_dir, ignore_errors=True)

    async def _run_dash_mux(self, job: JobState, stored: StoredMedia) -> None:
        audio_url = stored.item.audio_url
        if not audio_url:
            raise RuntimeError("当前视频未关联独立音轨，无需音画合并")

        await validate_public_url(
            stored.item.url, allow_private=self._settings.allow_private_urls
        )
        await validate_public_url(
            audio_url, allow_private=self._settings.allow_private_urls
        )

        target_path = self._settings.temp_dir / f"{job.id}.mp4"
        tmp_path = self._settings.temp_dir / f"{job.id}.tmp.mp4"
        work_dir = self._settings.temp_dir / f"dash_job_{job.id}"
        work_dir.mkdir(parents=True, exist_ok=True)
        video_track_path = work_dir / "video.mp4"
        audio_track_path = work_dir / "audio.m4a"

        headers = dict(stored.headers)
        allow_private = self._settings.allow_private_urls
        downloaded_bytes = 0
        total_expected = 0
        started_at = time.monotonic()
        last_report = 0.0

        async def _stream_track(client: httpx.AsyncClient, src_url: str, dst: Path) -> None:
            nonlocal downloaded_bytes, total_expected, last_report
            current_url = src_url
            for _ in range(MAX_REDIRECTS + 1):
                if job.cancelled:
                    raise _JobCancelled()
                await validate_public_url(current_url, allow_private=allow_private)
                async with client.stream("GET", current_url, headers=headers) as resp:
                    if resp.status_code in {301, 302, 303, 307, 308}:
                        loc = resp.headers.get("location")
                        if not loc:
                            raise RuntimeError("音视频轨道重定向无效")
                        current_url = urljoin(current_url, loc)
                        continue
                    if resp.status_code >= 400:
                        raise RuntimeError(f"轨道拉取失败 (HTTP {resp.status_code})，链接可能已过期请重新嗅探")
                    cl = int(resp.headers.get("content-length") or 0)
                    if cl > 0:
                        total_expected += cl
                    with dst.open("wb") as fh:
                        async for chunk in resp.aiter_bytes(STREAM_CHUNK_SIZE):
                            if job.cancelled:
                                raise _JobCancelled()
                            fh.write(chunk)
                            downloaded_bytes += len(chunk)
                            now = time.monotonic()
                            if now - last_report >= 0.35:
                                last_report = now
                                elapsed = max(0.05, now - started_at)
                                speed_str = f" · {_format_mb(int(downloaded_bytes / elapsed))}/s"
                                if total_expected > 0:
                                    pct = min(88, max(1, int((downloaded_bytes / total_expected) * 88)))
                                    job.progress = pct
                                    job.message = f"并行拉取音视频轨 {pct}% · {_format_mb(downloaded_bytes)}{speed_str}"
                                else:
                                    job.progress = None
                                    job.message = f"并行拉取音视频轨 · {_format_mb(downloaded_bytes)}{speed_str}"
                                self._notify(job)
                    return
            raise RuntimeError("音视频轨道重定向次数过多")

        try:
            job.progress = 1
            job.message = "正在并行拉取音视频轨..."
            self._notify(job)

            timeout = httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0)
            async with httpx.AsyncClient(
                timeout=timeout, follow_redirects=False, verify=False
            ) as client:
                await asyncio.gather(
                    _stream_track(client, stored.item.url, video_track_path),
                    _stream_track(client, audio_url, audio_track_path),
                )

            if job.cancelled:
                raise _JobCancelled()

            job.progress = 90
            job.message = "拉取完成，正在本地无损合成 MP4..."
            self._notify(job)

            attempts: list[tuple[str, list[str]]] = [
                (
                    "无损合成 MP4",
                    ["-c", "copy", "-movflags", "+faststart"],
                ),
                (
                    "兼容合成 MP4",
                    [
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                    ],
                ),
            ]
            last_err = ""
            for label, codec_args in attempts:
                tmp_path.unlink(missing_ok=True)
                cmd = [
                    self._settings.ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel", "error",
                    "-nostats",
                    "-progress", "pipe:1",
                    "-y",
                    "-i", str(video_track_path),
                    "-i", str(audio_track_path),
                    "-map", "0:v:0",
                    "-map", "1:a:0",
                    *codec_args,
                    str(tmp_path),
                ]
                rc, stderr = await self._run_ffmpeg_with_progress(
                    job, cmd, stored.item.duration, label
                )
                if rc == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0:
                    tmp_path.replace(target_path)
                    job.output_path = target_path
                    job.size = target_path.stat().st_size
                    stored.item.size = job.size
                    job.progress = 100
                    job.status = "done"
                    job.message = f"音画合成完成 ({_format_mb(job.size)})"
                    self._notify(job)
                    return
                last_err = stderr

            tmp_path.unlink(missing_ok=True)
            raise RuntimeError(f"音画合成失败：{last_err[-180:] or '未知错误'}")
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    async def _run_ffmpeg_mp3(self, job: JobState, stored: StoredMedia) -> None:
        source_url = stored.item.audio_url or stored.item.url
        await validate_public_url(
            source_url, allow_private=self._settings.allow_private_urls
        )
        target_path = self._settings.temp_dir / f"{job.id}.mp3"
        tmp_path = self._settings.temp_dir / f"{job.id}.tmp.mp3"
        header_arg = _format_ffmpeg_headers(stored.headers)

        job.message = "正在提取 MP3 音频..."
        self._notify(job)

        cmd = [
            self._settings.ffmpeg_bin,
            "-hide_banner",
            "-loglevel", "error",
            "-nostats",
            "-progress", "pipe:1",
            "-y",
            "-protocol_whitelist", "http,https,tcp,tls,crypto,data",
        ]
        if header_arg:
            cmd.extend(["-headers", header_arg])
        cmd.extend([
            "-i", source_url,
            "-t", str(self._settings.max_hls_duration_seconds),
            "-vn",
            "-c:a", "libmp3lame",
            "-q:a", "2",
            str(tmp_path),
        ])

        rc, stderr = await self._run_ffmpeg_with_progress(
            job, cmd, stored.item.duration, "提取 MP3"
        )
        if rc == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0:
            tmp_path.replace(target_path)
            job.output_path = target_path
            job.size = target_path.stat().st_size
            job.progress = 100
            job.status = "done"
            job.message = f"MP3 提取完成 ({_format_mb(job.size)})"
            self._notify(job)
            return

        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"音频提取失败：{stderr[-180:] or '源视频可能不含音轨'}")

    async def _run_ytdlp_job(self, job: JobState, stored: StoredMedia) -> None:
        target_url = stored.item.page_url or stored.item.url
        await validate_public_url(
            target_url, allow_private=self._settings.allow_private_urls
        )
        out_prefix = self._settings.temp_dir / f"{job.id}"
        is_mp3 = job.kind == "extract_mp3"
        expected_ext = "mp3" if is_mp3 else "mp4"
        expected_path = self._settings.temp_dir / f"{job.id}.{expected_ext}"

        last_push = 0.0

        def progress_hook(d: dict[str, Any]) -> None:
            nonlocal last_push
            if job.cancelled:
                raise _JobCancelled()
            status = d.get("status")
            now = time.monotonic()
            if status == "downloading" and now - last_push >= 0.45:
                last_push = now
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                speed = d.get("speed") or 0
                speed_str = f" · {_format_mb(int(speed))}/s" if speed > 0 else ""
                if total > 0:
                    pct = min(88, max(1, int((downloaded / total) * 88)))
                    job.progress = pct
                    job.message = f"服务端下载 {pct}% · {_format_mb(int(downloaded))}{speed_str}"
                else:
                    job.progress = None
                    job.message = f"服务端下载 · {_format_mb(int(downloaded))}{speed_str}"
                self._notify_threadsafe(job)
            elif status == "finished":
                job.progress = 90
                job.message = "正在转码 MP3..." if is_mp3 else "正在合并封装 MP4..."
                self._notify_threadsafe(job)

        def _download_sync() -> Path:
            opts: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "outtmpl": f"{out_prefix}.%(ext)s",
                "progress_hooks": [progress_hook],
                "socket_timeout": 20,
                "concurrent_fragment_downloads": 8,
                "http_chunk_size": 10 * 1024 * 1024,
            }
            ffmpeg_loc = _resolve_ytdlp_ffmpeg_location(self._settings.ffmpeg_bin)
            if ffmpeg_loc:
                opts["ffmpeg_location"] = ffmpeg_loc
            if stored.headers:
                opts["http_headers"] = dict(stored.headers)

            if is_mp3:
                opts["format"] = "bestaudio/best"
                opts["postprocessors"] = [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }
                ]
            else:
                opts["format"] = stored.item.ytdlp_format or "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best"
                opts["merge_output_format"] = "mp4"
                opts["postprocessor_args"] = {"merger": ["-movflags", "+faststart"]}

            with yt_dlp.YoutubeDL(opts) as ydl:
                cookie_val = (stored.headers or {}).get("Cookie") or (stored.headers or {}).get("cookie")
                if cookie_val:
                    apply_cookie_header_to_ydl(ydl, target_url, cookie_val)
                ydl.download([target_url])

            if expected_path.exists() and expected_path.stat().st_size > 0:
                return expected_path

            # Locate produced artifact if extension differed slightly.
            candidates = sorted(
                self._settings.temp_dir.glob(f"{job.id}.*"),
                key=lambda p: p.stat().st_size,
                reverse=True,
            )
            for cand in candidates:
                if cand.suffix not in {".part", ".ytdl"} and cand.stat().st_size > 0:
                    return cand
            raise RuntimeError("未能生成输出文件")

        result_path = await asyncio.to_thread(_download_sync)
        if job.cancelled:
            result_path.unlink(missing_ok=True)
            raise _JobCancelled()

        job.output_path = result_path
        job.size = result_path.stat().st_size
        job.progress = 100
        job.status = "done"
        job.message = f"准备完成 ({_format_mb(job.size)})"
        self._notify(job)
