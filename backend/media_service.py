from __future__ import annotations

import asyncio
import logging
import re
import secrets
import shutil
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Callable
from urllib.parse import quote, urljoin, urlparse

import httpx
from fastapi import HTTPException
from fastapi.responses import FileResponse, Response, StreamingResponse

from backend.config import Settings
from backend.novel_engine import decode_text_bytes
from backend.security import SSRFBlockedError, validate_public_url
from backend.sniffer import StoredMedia

logger = logging.getLogger(__name__)

MAX_REDIRECTS = 5
STREAM_CHUNK_SIZE = 256 * 1024
SINGLE_IMAGE_MAX_BYTES = 50 * 1024 * 1024
HLS_CONCURRENCY = 16
HLS_STREAM_WINDOW = 24
HEADER_CRLF_RE = re.compile(r"[\r\n]+")
HLS_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')
HLS_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)")
HLS_METHOD_RE = re.compile(r"METHOD=([A-Za-z0-9_-]+)")


@dataclass
class HLSSegmentEntry:
    index: int
    url: str
    local_name: str
    duration: float


@dataclass
class ParsedHLSPlaylist:
    media_url: str
    segments: list[HLSSegmentEntry]
    lines: list[str]
    key_urls: dict[str, str]
    map_urls: dict[str, str]
    total_duration: float
    has_key: bool = False
    has_map: bool = False
    has_discontinuity: bool = False

    @property
    def is_plain_mpegts(self) -> bool:
        if not self.segments or self.has_key or self.has_map or self.has_discontinuity:
            return False
        sample = self.segments[:5]
        for seg in sample:
            path = urlparse(seg.url).path.lower()
            if path.endswith((".m4s", ".mp4", ".m4a", ".m4v", ".aac", ".vtt")):
                return False
        return True


def _pick_master_variant_url(text: str, base_url: str) -> tuple[str | None, bool]:
    """
    If `text` is an HLS Master Playlist, return (best_variant_url, has_separate_audio).
    Otherwise return (None, False).
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not any(ln.startswith("#EXT-X-STREAM-INF") for ln in lines):
        return None, False

    has_separate_audio = any(
        ln.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in ln and "URI=" in ln
        for ln in lines
    )
    if has_separate_audio:
        return None, True

    best_bw = -1
    best_url: str | None = None
    pending_bw: int | None = None
    for ln in lines:
        if ln.startswith("#EXT-X-STREAM-INF"):
            m = HLS_BANDWIDTH_RE.search(ln)
            pending_bw = int(m.group(1)) if m else 0
            continue
        if pending_bw is not None and not ln.startswith("#"):
            if pending_bw >= best_bw:
                best_bw = pending_bw
                best_url = urljoin(base_url, ln)
            pending_bw = None
    return best_url, False


def parse_hls_media_playlist(
    text: str,
    base_url: str,
    *,
    max_duration_seconds: float | None = None,
) -> ParsedHLSPlaylist | None:
    """
    Parse an HLS Media Playlist into segment URLs + rewritten local.m3u8 lines.
    Returns None for unsupported directives (BYTERANGE, SAMPLE-AES) so caller falls back to ffmpeg.
    """
    raw_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not raw_lines or not any(ln.startswith("#EXTM3U") for ln in raw_lines[:3]):
        return None

    segments: list[HLSSegmentEntry] = []
    out_lines: list[str] = []
    key_urls: dict[str, str] = {}
    map_urls: dict[str, str] = {}
    has_key = False
    has_map = False
    has_discontinuity = False
    total_duration = 0.0
    pending_duration = 0.0
    seen_endlist = False

    for ln in raw_lines:
        if ln.startswith("#EXT-X-BYTERANGE"):
            return None
        if ln.startswith("#EXT-X-DISCONTINUITY"):
            has_discontinuity = True
            out_lines.append(ln)
            continue
        if ln.startswith("#EXT-X-KEY"):
            method_m = HLS_METHOD_RE.search(ln)
            method = method_m.group(1).upper() if method_m else "NONE"
            if method == "NONE":
                out_lines.append(ln)
                continue
            if method != "AES-128":
                return None
            uri_m = HLS_URI_ATTR_RE.search(ln)
            if not uri_m:
                return None
            has_key = True
            abs_key_url = urljoin(base_url, uri_m.group(1))
            if abs_key_url not in key_urls:
                key_urls[abs_key_url] = f"key_{len(key_urls)}.key"
            local_key = key_urls[abs_key_url]
            out_lines.append(HLS_URI_ATTR_RE.sub(f'URI="{local_key}"', ln, count=1))
            continue
        if ln.startswith("#EXT-X-MAP"):
            if "BYTERANGE=" in ln.upper():
                return None
            uri_m = HLS_URI_ATTR_RE.search(ln)
            if not uri_m:
                return None
            has_map = True
            abs_map_url = urljoin(base_url, uri_m.group(1))
            if abs_map_url not in map_urls:
                map_urls[abs_map_url] = f"init_{len(map_urls)}.mp4"
            local_map = map_urls[abs_map_url]
            out_lines.append(HLS_URI_ATTR_RE.sub(f'URI="{local_map}"', ln, count=1))
            continue
        if ln.startswith("#EXTINF:"):
            try:
                dur_str = ln.split(":", 1)[1].split(",", 1)[0].strip()
                pending_duration = max(0.0, float(dur_str))
            except ValueError:
                pending_duration = 0.0
            out_lines.append(ln)
            continue
        if ln.startswith("#EXT-X-ENDLIST"):
            seen_endlist = True
            out_lines.append(ln)
            continue
        if ln.startswith("#"):
            out_lines.append(ln)
            continue

        abs_seg_url = urljoin(base_url, ln)
        path_lower = urlparse(abs_seg_url).path.lower()
        ext = ".m4s" if path_lower.endswith(".m4s") else (".mp4" if path_lower.endswith(".mp4") else ".ts")
        local_name = f"seg_{len(segments):05d}{ext}"
        segments.append(
            HLSSegmentEntry(
                index=len(segments),
                url=abs_seg_url,
                local_name=local_name,
                duration=pending_duration,
            )
        )
        out_lines.append(local_name)
        total_duration += pending_duration
        pending_duration = 0.0
        if max_duration_seconds and total_duration >= max_duration_seconds:
            break

    if not segments:
        return None
    if not seen_endlist:
        out_lines.append("#EXT-X-ENDLIST")

    return ParsedHLSPlaylist(
        media_url=base_url,
        segments=segments,
        lines=out_lines,
        key_urls=key_urls,
        map_urls=map_urls,
        total_duration=total_duration,
        has_key=has_key,
        has_map=has_map,
        has_discontinuity=has_discontinuity,
    )


async def _fetch_bytes_with_retries(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    *,
    allow_private: bool,
    retries: int = 2,
) -> tuple[bytes, str]:
    """Fetch URL bytes with SSRF redirect checks and transient retry backoff."""
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        current_url = url
        try:
            for _ in range(MAX_REDIRECTS + 1):
                await validate_public_url(current_url, allow_private=allow_private)
                resp = await client.get(current_url, headers=headers)
                if resp.status_code in {301, 302, 303, 307, 308}:
                    location = resp.headers.get("location")
                    if not location:
                        raise RuntimeError("目标资源返回无效重定向")
                    current_url = urljoin(current_url, location)
                    continue
                if resp.status_code in {429, 500, 502, 503, 504} and attempt < retries:
                    raise httpx.HTTPStatusError(
                        f"HTTP {resp.status_code}", request=resp.request, response=resp
                    )
                if resp.status_code >= 400:
                    raise RuntimeError(f"HLS 资源请求失败 (HTTP {resp.status_code})")
                return resp.content, current_url
            raise RuntimeError("目标资源重定向次数过多")
        except (httpx.HTTPError, asyncio.TimeoutError) as exc:
            last_exc = exc
            if attempt < retries:
                await asyncio.sleep(0.35 * (attempt + 1))
                continue
            raise RuntimeError(f"HLS 拉取失败: {exc}") from exc
    raise RuntimeError(f"HLS 拉取失败: {last_exc}")


async def resolve_hls_media_playlist(
    client: httpx.AsyncClient,
    playlist_url: str,
    headers: dict[str, str],
    *,
    allow_private: bool,
    max_duration_seconds: float | None = None,
) -> ParsedHLSPlaylist | None:
    """Fetch and parse an HLS playlist (resolving Master -> highest-bandwidth Variant)."""
    raw_bytes, final_url = await _fetch_bytes_with_retries(
        client, playlist_url, headers, allow_private=allow_private
    )
    text = raw_bytes.decode("utf-8", errors="ignore")
    variant_url, has_separate_audio = _pick_master_variant_url(text, final_url)
    if has_separate_audio:
        return None
    if variant_url:
        raw_bytes, final_url = await _fetch_bytes_with_retries(
            client, variant_url, headers, allow_private=allow_private
        )
        text = raw_bytes.decode("utf-8", errors="ignore")
    return parse_hls_media_playlist(
        text, final_url, max_duration_seconds=max_duration_seconds
    )


async def download_hls_to_local_dir(
    playlist_url: str,
    headers: dict[str, str],
    work_dir: Path,
    *,
    allow_private: bool,
    max_duration_seconds: float | None = None,
    concurrency: int = HLS_CONCURRENCY,
    is_cancelled: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int, int, float], None] | None = None,
) -> tuple[Path, ParsedHLSPlaylist] | None:
    """
    Download all HLS segments/keys/init maps concurrently into `work_dir` and emit `local.m3u8`.
    Returns (local_m3u8_path, parsed_playlist) or None if playlist requires direct ffmpeg fallback.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    limits = httpx.Limits(
        max_connections=concurrency + 4,
        max_keepalive_connections=concurrency,
    )
    timeout = httpx.Timeout(connect=12.0, read=30.0, write=15.0, pool=15.0)
    async with httpx.AsyncClient(
        timeout=timeout, follow_redirects=False, verify=False, limits=limits
    ) as client:
        parsed = await resolve_hls_media_playlist(
            client,
            playlist_url,
            headers,
            allow_private=allow_private,
            max_duration_seconds=max_duration_seconds,
        )
        if not parsed:
            return None

        # Fetch deduplicated AES-128 keys and EXT-X-MAP init segments first.
        for extra_url, local_name in [*parsed.key_urls.items(), *parsed.map_urls.items()]:
            if is_cancelled and is_cancelled():
                raise asyncio.CancelledError()
            data, _ = await _fetch_bytes_with_retries(
                client, extra_url, headers, allow_private=allow_private
            )
            (work_dir / local_name).write_bytes(data)

        total = len(parsed.segments)
        done = 0
        downloaded_bytes = 0
        started_at = time.monotonic()
        last_report = 0.0
        sem = asyncio.Semaphore(concurrency)

        async def fetch_segment(seg: HLSSegmentEntry) -> None:
            nonlocal done, downloaded_bytes, last_report
            async with sem:
                if is_cancelled and is_cancelled():
                    raise asyncio.CancelledError()
                data, _ = await _fetch_bytes_with_retries(
                    client, seg.url, headers, allow_private=allow_private
                )
                if is_cancelled and is_cancelled():
                    raise asyncio.CancelledError()
                (work_dir / seg.local_name).write_bytes(data)
                done += 1
                downloaded_bytes += len(data)
                now = time.monotonic()
                if on_progress and (done == total or now - last_report >= 0.3):
                    last_report = now
                    elapsed = max(0.05, now - started_at)
                    on_progress(done, total, downloaded_bytes, downloaded_bytes / elapsed)

        tasks = [asyncio.create_task(fetch_segment(seg)) for seg in parsed.segments]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        local_m3u8 = work_dir / "local.m3u8"
        local_m3u8.write_text("\n".join(parsed.lines) + "\n", encoding="utf-8")
        return local_m3u8, parsed


def build_content_disposition(filename: str, *, attachment: bool) -> str:
    safe_ascii = re.sub(r"[^A-Za-z0-9._-]+", "_", filename).strip("_") or "download"
    encoded = quote(filename, safe="")
    kind = "attachment" if attachment else "inline"
    return f"{kind}; filename=\"{safe_ascii}\"; filename*=UTF-8''{encoded}"


def _format_ffmpeg_headers(headers: dict[str, str]) -> str:
    lines: list[str] = []
    for k, v in headers.items():
        clean_k = HEADER_CRLF_RE.sub("", k).strip()
        clean_v = HEADER_CRLF_RE.sub("", v).strip()
        if clean_k and clean_v:
            lines.append(f"{clean_k}: {clean_v}")
    return "\r\n".join(lines) + ("\r\n" if lines else "")


class MediaService:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0),
            follow_redirects=False,
            verify=False,
        )
        self._hls_locks: dict[str, asyncio.Lock] = {}

    async def close(self) -> None:
        await self._client.aclose()

    def cleanup_temp_files(self, max_age_seconds: int | None = None) -> int:
        ttl = max_age_seconds if max_age_seconds is not None else self._settings.media_ttl_seconds
        cutoff = time.time() - ttl
        removed = 0
        if not self._settings.temp_dir.exists():
            return 0
        for path in self._settings.temp_dir.iterdir():
            if not path.is_file():
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
        return removed

    async def _send_safe_request(
        self, url: str, headers: dict[str, str], *, stream: bool = True
    ) -> httpx.Response:
        current_url = url
        for _ in range(MAX_REDIRECTS + 1):
            await validate_public_url(
                current_url, allow_private=self._settings.allow_private_urls
            )
            req = self._client.build_request("GET", current_url, headers=headers)
            resp = await self._client.send(req, stream=stream)
            if resp.status_code in {301, 302, 303, 307, 308}:
                location = resp.headers.get("location")
                await resp.aclose()
                if not location:
                    raise HTTPException(status_code=502, detail="目标资源返回无效重定向")
                current_url = urljoin(current_url, location)
                continue
            return resp
        raise HTTPException(status_code=502, detail="目标资源重定向次数过多")

    async def stream_media(
        self,
        stored: StoredMedia,
        *,
        range_header: str | None = None,
        download: bool = False,
        utf8: bool = False,
    ) -> StreamingResponse | FileResponse | Response:
        if stored.item.source == "magnet":
            raise HTTPException(status_code=400, detail="磁力链接请直接复制使用")

        if stored.item.local_path:
            local_file = Path(stored.item.local_path)
            if not local_file.exists():
                raise HTTPException(status_code=404, detail="临时文件已清理，请重新生成")
            return FileResponse(
                path=local_file,
                media_type=stored.item.mime,
                headers={
                    "Content-Disposition": build_content_disposition(
                        stored.item.filename, attachment=download
                    ),
                    "Cache-Control": "private, max-age=600",
                },
            )

        if stored.item.is_hls:
            mp4_path = await self.remux_hls_to_mp4(stored)
            return FileResponse(
                path=mp4_path,
                media_type="video/mp4",
                headers={
                    "Content-Disposition": build_content_disposition(
                        stored.item.filename, attachment=download
                    ),
                    "Cache-Control": "private, max-age=600",
                },
            )

        if utf8 and stored.item.ext.lower() == "txt":
            try:
                upstream = await self._send_safe_request(
                    stored.item.url, dict(stored.headers), stream=False
                )
            except SSRFBlockedError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except httpx.HTTPError as exc:
                raise HTTPException(status_code=502, detail=f"拉取源文本失败: {exc}") from exc
            if upstream.status_code >= 400:
                raise HTTPException(
                    status_code=502, detail=f"源站拒绝访问 (HTTP {upstream.status_code})"
                )
            if len(upstream.content) > 30 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="TXT 文件超过 30MB，请直接下载原文件")
            utf8_bytes = decode_text_bytes(upstream.content).encode("utf-8")
            return Response(
                content=utf8_bytes,
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": build_content_disposition(
                        stored.item.filename, attachment=download
                    ),
                    "Cache-Control": "private, max-age=600",
                },
            )

        req_headers = dict(stored.headers)
        if range_header:
            req_headers["Range"] = range_header

        try:
            upstream = await self._send_safe_request(
                stored.item.url, req_headers, stream=True
            )
        except SSRFBlockedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"拉取源资源失败: {exc}") from exc

        if upstream.status_code >= 400:
            status = upstream.status_code
            await upstream.aclose()
            raise HTTPException(
                status_code=502, detail=f"源站拒绝访问 (HTTP {status})"
            )

        resp_headers: dict[str, str] = {
            "Content-Disposition": build_content_disposition(
                stored.item.filename, attachment=download
            ),
            "Accept-Ranges": upstream.headers.get("accept-ranges", "bytes"),
            "Cache-Control": "private, max-age=600",
        }
        for passthrough in ("content-length", "content-range"):
            val = upstream.headers.get(passthrough)
            if val:
                resp_headers[passthrough.title()] = val

        media_type = upstream.headers.get("content-type", stored.item.mime).split(";")[0].strip()

        async def body_iter() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream.aiter_bytes(STREAM_CHUNK_SIZE):
                    yield chunk
            finally:
                await upstream.aclose()

        return StreamingResponse(
            body_iter(),
            status_code=upstream.status_code,
            media_type=media_type or stored.item.mime,
            headers=resp_headers,
        )

    async def remux_hls_to_mp4(self, stored: StoredMedia) -> Path:
        media_id = stored.item.id
        lock = self._hls_locks.setdefault(media_id, asyncio.Lock())
        target_path = self._settings.temp_dir / f"{media_id}.mp4"

        async with lock:
            if target_path.exists() and target_path.stat().st_size > 0:
                return target_path

            await validate_public_url(
                stored.item.url, allow_private=self._settings.allow_private_urls
            )
            tmp_path = self._settings.temp_dir / f"{media_id}.tmp.mp4"
            header_arg = _format_ffmpeg_headers(stored.headers)
            seg_dir = self._settings.temp_dir / f"hls_{media_id}_{secrets.token_hex(4)}"

            local_m3u8: Path | None = None
            try:
                dl_res = await download_hls_to_local_dir(
                    stored.item.url,
                    dict(stored.headers),
                    seg_dir,
                    allow_private=self._settings.allow_private_urls,
                    max_duration_seconds=self._settings.max_hls_duration_seconds,
                )
                if dl_res is not None:
                    local_m3u8, _ = dl_res
            except Exception as exc:
                logger.info("Concurrent HLS prefetch fallback to direct ffmpeg: %s", exc)
                local_m3u8 = None

            attempts: list[list[str]] = [
                [
                    "-c", "copy",
                    "-bsf:a", "aac_adtstoasc",
                    "-movflags", "+faststart",
                ],
                [
                    "-c", "copy",
                    "-movflags", "+faststart",
                ],
                [
                    "-c:v", "libx264",
                    "-preset", "veryfast",
                    "-crf", "23",
                    "-c:a", "aac",
                    "-b:a", "128k",
                    "-movflags", "+faststart",
                ],
            ]

            last_stderr = ""
            try:
                for codec_args in attempts:
                    tmp_path.unlink(missing_ok=True)
                    if local_m3u8 is not None:
                        cmd = [
                            self._settings.ffmpeg_bin,
                            "-hide_banner",
                            "-loglevel", "error",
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
                            "-y",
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

                    try:
                        proc = await asyncio.create_subprocess_exec(
                            *cmd,
                            stdout=asyncio.subprocess.DEVNULL,
                            stderr=asyncio.subprocess.PIPE,
                        )
                    except FileNotFoundError as exc:
                        raise HTTPException(
                            status_code=500,
                            detail="服务端未安装 ffmpeg，无法合并 HLS 视频流",
                        ) from exc

                    try:
                        _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=300)
                    except asyncio.TimeoutError as exc:
                        proc.kill()
                        await proc.wait()
                        tmp_path.unlink(missing_ok=True)
                        raise HTTPException(
                            status_code=504, detail="HLS 视频合并超时（视频过长或源站过慢）"
                        ) from exc

                    if proc.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0:
                        tmp_path.replace(target_path)
                        return target_path

                    last_stderr = stderr_bytes.decode("utf-8", errors="ignore").strip()
                    logger.warning("ffmpeg attempt failed (%s): %s", codec_args[:2], last_stderr[-300:])

                tmp_path.unlink(missing_ok=True)
                raise HTTPException(
                    status_code=502,
                    detail=f"HLS 合并失败（可能已加密或链接已失效）: {last_stderr[-180:] or '未知错误'}",
                )
            finally:
                shutil.rmtree(seg_dir, ignore_errors=True)

    async def stream_hls_fmp4(self, stored: StoredMedia) -> StreamingResponse:
        """
        Stream an HLS video as fragmented MP4 (fMP4) directly to the client while remuxing.
        Uses a 16-way concurrent sliding-window segment fetcher piped into ffmpeg stdin for plain
        MPEG-TS streams (zero wait + 16x pull speed), and falls back to direct ffmpeg HTTP streaming
        for encrypted/fMP4/multi-track playlists.
        """
        if not stored.item.is_hls:
            raise HTTPException(status_code=400, detail="当前资源不是 HLS 视频流")
        try:
            await validate_public_url(
                stored.item.url, allow_private=self._settings.allow_private_urls
            )
        except SSRFBlockedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        filename = f"{Path(stored.item.filename or 'video').stem}.mp4"
        parsed: ParsedHLSPlaylist | None = None
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=12.0, read=20.0, write=10.0, pool=10.0),
                follow_redirects=False,
                verify=False,
            ) as probe_client:
                parsed = await resolve_hls_media_playlist(
                    probe_client,
                    stored.item.url,
                    dict(stored.headers),
                    allow_private=self._settings.allow_private_urls,
                    max_duration_seconds=self._settings.max_hls_duration_seconds,
                )
        except Exception as exc:
            logger.info("HLS stream-mp4 playlist pre-parse fallback to direct ffmpeg: %s", exc)
            parsed = None

        use_pipe_prefetch = bool(parsed and parsed.is_plain_mpegts)

        async def fmp4_iter() -> AsyncIterator[bytes]:
            proc: asyncio.subprocess.Process | None = None
            feeder_task: asyncio.Task[None] | None = None
            try:
                if use_pipe_prefetch and parsed is not None:
                    cmd = [
                        self._settings.ffmpeg_bin,
                        "-hide_banner",
                        "-loglevel", "error",
                        "-f", "mpegts",
                        "-i", "pipe:0",
                        "-t", str(self._settings.max_hls_duration_seconds),
                        "-c", "copy",
                        "-bsf:a", "aac_adtstoasc",
                        "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                        "-f", "mp4",
                        "pipe:1",
                    ]
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )

                    async def feed_segments() -> None:
                        assert proc is not None and proc.stdin is not None
                        limits = httpx.Limits(
                            max_connections=HLS_CONCURRENCY + 4,
                            max_keepalive_connections=HLS_CONCURRENCY,
                        )
                        timeout = httpx.Timeout(connect=12.0, read=30.0, write=15.0, pool=15.0)
                        sem = asyncio.Semaphore(HLS_CONCURRENCY)
                        headers = dict(stored.headers)
                        allow_private = self._settings.allow_private_urls

                        async with httpx.AsyncClient(
                            timeout=timeout,
                            follow_redirects=False,
                            verify=False,
                            limits=limits,
                        ) as client:
                            async def fetch_one(seg: HLSSegmentEntry) -> bytes:
                                async with sem:
                                    data, _ = await _fetch_bytes_with_retries(
                                        client,
                                        seg.url,
                                        headers,
                                        allow_private=allow_private,
                                    )
                                    return data

                            inflight: dict[int, asyncio.Task[bytes]] = {}
                            next_schedule = 0
                            total_segs = len(parsed.segments)
                            try:
                                for idx in range(total_segs):
                                    while (
                                        next_schedule < total_segs
                                        and len(inflight) < HLS_STREAM_WINDOW
                                    ):
                                        seg = parsed.segments[next_schedule]
                                        inflight[next_schedule] = asyncio.create_task(
                                            fetch_one(seg)
                                        )
                                        next_schedule += 1

                                    task = inflight.pop(idx)
                                    payload = await task
                                    proc.stdin.write(payload)
                                    await proc.stdin.drain()
                            except (BrokenPipeError, ConnectionResetError, asyncio.CancelledError):
                                pass
                            except Exception as exc:
                                logger.warning("HLS streaming feeder stopped early: %s", exc)
                            finally:
                                for pending in inflight.values():
                                    if not pending.done():
                                        pending.cancel()
                                if inflight:
                                    await asyncio.gather(*inflight.values(), return_exceptions=True)
                                try:
                                    proc.stdin.close()
                                except Exception:
                                    pass

                    feeder_task = asyncio.create_task(feed_segments())
                else:
                    header_arg = _format_ffmpeg_headers(stored.headers)
                    cmd = [
                        self._settings.ffmpeg_bin,
                        "-hide_banner",
                        "-loglevel", "error",
                        "-protocol_whitelist", "http,https,tcp,tls,crypto,data",
                        "-http_persistent", "1",
                        "-multiple_requests", "1",
                    ]
                    if header_arg:
                        cmd.extend(["-headers", header_arg])
                    cmd.extend([
                        "-i", stored.item.url,
                        "-t", str(self._settings.max_hls_duration_seconds),
                        "-c", "copy",
                        "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                        "-f", "mp4",
                        "pipe:1",
                    ])
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )

                assert proc.stdout is not None
                while True:
                    chunk = await proc.stdout.read(STREAM_CHUNK_SIZE)
                    if not chunk:
                        break
                    yield chunk
            finally:
                if feeder_task and not feeder_task.done():
                    feeder_task.cancel()
                    await asyncio.gather(feeder_task, return_exceptions=True)
                if proc is not None:
                    if proc.returncode is None:
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
                    await proc.wait()

        return StreamingResponse(
            fmp4_iter(),
            media_type="video/mp4",
            headers={
                "Content-Disposition": build_content_disposition(filename, attachment=True),
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
        )

    async def build_images_zip(self, items: list[StoredMedia]) -> Path:
        if not items:
            raise HTTPException(status_code=400, detail="请至少选择一张图片")
        if len(items) > self._settings.max_zip_images:
            raise HTTPException(
                status_code=400,
                detail=f"单次最多打包 {self._settings.max_zip_images} 张图片",
            )

        zip_path = self._settings.temp_dir / f"images_{secrets.token_hex(8)}.zip"
        sem = asyncio.Semaphore(5)

        async def fetch_one(idx: int, stored: StoredMedia) -> tuple[str, bytes] | None:
            async with sem:
                try:
                    resp = await self._send_safe_request(
                        stored.item.url, stored.headers, stream=True
                    )
                except (SSRFBlockedError, httpx.HTTPError, HTTPException):
                    return None
                try:
                    if resp.status_code >= 400:
                        return None
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes(STREAM_CHUNK_SIZE):
                        total += len(chunk)
                        if total > SINGLE_IMAGE_MAX_BYTES:
                            return None
                        chunks.append(chunk)
                    name = stored.item.filename or f"image_{idx}.{stored.item.ext}"
                    return (f"{idx:02d}_{name}", b"".join(chunks))
                finally:
                    await resp.aclose()

        results = await asyncio.gather(
            *(fetch_one(i + 1, stored) for i, stored in enumerate(items))
        )
        valid = [res for res in results if res is not None]
        if not valid:
            raise HTTPException(status_code=502, detail="所选图片均无法从源站下载")

        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
            for arcname, payload in valid:
                zf.writestr(arcname, payload)

        return zip_path
