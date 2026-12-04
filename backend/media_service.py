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


class _LocalHLSSlidingProxy:
    """
    Ephemeral loopback (127.0.0.1:0) HTTP/1.1 proxy serving a rewritten HLS playlist and
    pre-fetched keys/init-maps/segments from a 16-way concurrent sliding window in memory.
    Allows ffmpeg's native HLS demuxer to handle AES-128, #EXT-X-DISCONTINUITY, and fMP4
    at 16x concurrent pull speed with zero temporary disk I/O.
    """

    def __init__(
        self,
        *,
        parsed: ParsedHLSPlaylist,
        headers: dict[str, str],
        allow_private: bool,
        concurrency: int = HLS_CONCURRENCY,
        window: int = HLS_STREAM_WINDOW,
    ) -> None:
        self._parsed = parsed
        self._headers = headers
        self._allow_private = allow_private
        self._concurrency = concurrency
        self._window = window
        self._token = secrets.token_urlsafe(12)
        self._playlist_bytes = ("\n".join(parsed.lines) + "\n").encode("utf-8")
        self._static_urls: dict[str, str] = {}
        for abs_url, local_name in parsed.key_urls.items():
            self._static_urls[local_name] = abs_url
        for abs_url, local_name in parsed.map_urls.items():
            self._static_urls[local_name] = abs_url
        self._seg_index_by_name: dict[str, int] = {
            seg.local_name: seg.index for seg in parsed.segments
        }
        self._sem = asyncio.Semaphore(concurrency)
        self._client: httpx.AsyncClient | None = None
        self._server: asyncio.AbstractServer | None = None
        self._static_tasks: dict[str, asyncio.Task[bytes]] = {}
        self._seg_tasks: dict[int, asyncio.Task[bytes]] = {}
        self._high_water_scheduled = 0
        self._closed = False
        self.playlist_url = ""

    async def start(self) -> None:
        limits = httpx.Limits(
            max_connections=self._concurrency + 4,
            max_keepalive_connections=self._concurrency,
        )
        timeout = httpx.Timeout(connect=12.0, read=30.0, write=15.0, pool=15.0)
        self._client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            verify=False,
            limits=limits,
        )
        self._server = await asyncio.start_server(
            self._handle_conn, host="127.0.0.1", port=0
        )
        sock = self._server.sockets[0]
        port = sock.getsockname()[1]
        self.playlist_url = f"http://127.0.0.1:{port}/{self._token}/index.m3u8"

        # Warm up keys, init maps, and initial segment sliding window immediately.
        for name in self._static_urls:
            self._ensure_static_task(name)
        self._advance_window(0)

    async def _fetch_url(self, url: str) -> bytes:
        assert self._client is not None
        async with self._sem:
            data, _ = await _fetch_bytes_with_retries(
                self._client,
                url,
                self._headers,
                allow_private=self._allow_private,
            )
            return data

    def _ensure_static_task(self, name: str) -> asyncio.Task[bytes]:
        task = self._static_tasks.get(name)
        if task is None:
            task = asyncio.create_task(self._fetch_url(self._static_urls[name]))
            self._static_tasks[name] = task
        return task

    def _advance_window(self, current_idx: int) -> None:
        if self._closed:
            return
        total = len(self._parsed.segments)
        target_end = min(total, current_idx + self._window)
        start = max(current_idx, self._high_water_scheduled)
        for idx in range(start, target_end):
            if idx not in self._seg_tasks:
                seg = self._parsed.segments[idx]
                self._seg_tasks[idx] = asyncio.create_task(self._fetch_url(seg.url))
        if target_end > self._high_water_scheduled:
            self._high_water_scheduled = target_end

        # Keep a 1-segment trailing cushion (handles ffmpeg re-probing seg 0), drop older entries.
        drop_before = current_idx - 1
        for old_idx in [k for k in self._seg_tasks if k < drop_before]:
            self._seg_tasks.pop(old_idx, None)

    async def _resolve_payload(self, rel_name: str) -> tuple[bytes, str] | None:
        if rel_name == "index.m3u8":
            return self._playlist_bytes, "application/vnd.apple.mpegurl"
        if rel_name in self._static_urls:
            data = await self._ensure_static_task(rel_name)
            ctype = "video/mp4" if rel_name.endswith(".mp4") else "application/octet-stream"
            return data, ctype
        idx = self._seg_index_by_name.get(rel_name)
        if idx is None:
            return None
        self._advance_window(idx)
        task = self._seg_tasks.get(idx)
        if task is None:
            seg = self._parsed.segments[idx]
            task = asyncio.create_task(self._fetch_url(seg.url))
            self._seg_tasks[idx] = task
        data = await task
        ctype = "video/iso.segment" if rel_name.endswith((".m4s", ".mp4")) else "video/mp2t"
        return data, ctype

    async def _handle_conn(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        prefix = f"/{self._token}/"
        try:
            while not self._closed:
                req_line = await reader.readline()
                if not req_line:
                    break
                parts = req_line.decode("latin-1", errors="ignore").strip().split()
                if len(parts) < 2:
                    break
                method, raw_target = parts[0].upper(), parts[1]
                conn_close = False
                while True:
                    hdr_line = await reader.readline()
                    if not hdr_line or hdr_line in (b"\r\n", b"\n"):
                        break
                    low = hdr_line.decode("latin-1", errors="ignore").lower()
                    if low.startswith("connection:") and "close" in low:
                        conn_close = True

                path = raw_target.split("?", 1)[0]
                if method not in {"GET", "HEAD"} or not path.startswith(prefix):
                    writer.write(
                        b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    await writer.drain()
                    break

                rel_name = path[len(prefix):]
                try:
                    resolved = await self._resolve_payload(rel_name)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.warning("Loopback HLS proxy fetch failed for %s: %s", rel_name, exc)
                    writer.write(
                        b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    await writer.drain()
                    break

                if resolved is None:
                    writer.write(
                        b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    await writer.drain()
                    break

                body, ctype = resolved
                conn_hdr = "close" if conn_close else "keep-alive"
                header_bytes = (
                    f"HTTP/1.1 200 OK\r\n"
                    f"Content-Type: {ctype}\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"Connection: {conn_hdr}\r\n\r\n"
                ).encode("ascii")
                writer.write(header_bytes)
                if method == "GET":
                    writer.write(body)
                await writer.drain()
                if conn_close:
                    break
        except (BrokenPipeError, ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def close(self) -> None:
        self._closed = True
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None
        all_tasks = list(self._static_tasks.values()) + list(self._seg_tasks.values())
        for t in all_tasks:
            if not t.done():
                t.cancel()
        if all_tasks:
            await asyncio.gather(*all_tasks, return_exceptions=True)
        self._static_tasks.clear()
        self._seg_tasks.clear()
        if self._client is not None:
            await self._client.aclose()
            self._client = None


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
        Uses a request-scoped loopback 127.0.0.1 HTTP proxy backed by a 16-way concurrent
        sliding-window segment prefetcher so ffmpeg's native HLS demuxer handles plain .ts,
        AES-128 encryption, #EXT-X-DISCONTINUITY, and #EXT-X-MAP fMP4 seamlessly with zero
        temp disk usage and zero wait before streaming starts.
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

        async def fmp4_iter() -> AsyncIterator[bytes]:
            proc: asyncio.subprocess.Process | None = None
            stderr_task: asyncio.Task[bytes] | None = None
            proxy: _LocalHLSSlidingProxy | None = None
            try:
                if parsed is not None:
                    proxy = _LocalHLSSlidingProxy(
                        parsed=parsed,
                        headers=dict(stored.headers),
                        allow_private=self._settings.allow_private_urls,
                    )
                    await proxy.start()
                    base_input_args = [
                        self._settings.ffmpeg_bin,
                        "-hide_banner",
                        "-loglevel", "error",
                        "-allowed_extensions", "ALL",
                        "-protocol_whitelist", "http,https,tcp,tls,crypto,data",
                        "-http_persistent", "1",
                        "-multiple_requests", "1",
                        "-i", proxy.playlist_url,
                        "-t", str(self._settings.max_hls_duration_seconds),
                    ]
                else:
                    header_arg = _format_ffmpeg_headers(stored.headers)
                    base_input_args = [
                        self._settings.ffmpeg_bin,
                        "-hide_banner",
                        "-loglevel", "error",
                        "-allowed_extensions", "ALL",
                        "-protocol_whitelist", "http,https,tcp,tls,crypto,data",
                        "-http_persistent", "1",
                        "-multiple_requests", "1",
                    ]
                    if header_arg:
                        base_input_args.extend(["-headers", header_arg])
                    base_input_args.extend([
                        "-i", stored.item.url,
                        "-t", str(self._settings.max_hls_duration_seconds),
                    ])

                # Try ADTS->ASC bitstream filter first (required for MPEG-TS AAC, safe pass-through
                # for fMP4 AAC & video-only). If ffmpeg fails with 0 bytes (e.g. MP3/Opus audio),
                # retry cleanly without the AAC bitstream filter before any bytes are sent to client.
                mux_attempts = [
                    ["-c", "copy", "-bsf:a", "aac_adtstoasc"],
                    ["-c", "copy"],
                ]
                for attempt_idx, codec_args in enumerate(mux_attempts):
                    cmd = [
                        *base_input_args,
                        *codec_args,
                        "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                        "-f", "mp4",
                        "pipe:1",
                    ]
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )

                    async def drain_stderr(p: asyncio.subprocess.Process) -> bytes:
                        assert p.stderr is not None
                        buf = bytearray()
                        while True:
                            data = await p.stderr.read(4096)
                            if not data:
                                break
                            if len(buf) < 8192:
                                buf.extend(data[: 8192 - len(buf)])
                        return bytes(buf)

                    stderr_task = asyncio.create_task(drain_stderr(proc))
                    assert proc.stdout is not None
                    first_chunk = await proc.stdout.read(STREAM_CHUNK_SIZE)
                    if not first_chunk and attempt_idx + 1 < len(mux_attempts):
                        rc = await proc.wait()
                        err_bytes = await stderr_task
                        stderr_task = None
                        proc = None
                        logger.info(
                            "HLS stream-mp4 attempt %d produced 0 bytes (rc=%s), retrying without aac_adtstoasc: %s",
                            attempt_idx + 1,
                            rc,
                            err_bytes.decode("utf-8", errors="ignore").strip()[-200:],
                        )
                        continue

                    if first_chunk:
                        yield first_chunk
                        while True:
                            chunk = await proc.stdout.read(STREAM_CHUNK_SIZE)
                            if not chunk:
                                break
                            yield chunk

                    rc = await proc.wait()
                    err_bytes = await stderr_task if stderr_task else b""
                    stderr_task = None
                    if rc != 0:
                        err_text = err_bytes.decode("utf-8", errors="ignore").strip()
                        logger.warning(
                            "HLS stream-mp4 ffmpeg exited rc=%s for %s: %s",
                            rc,
                            stored.item.id,
                            err_text[-300:],
                        )
                    break
            finally:
                if proc is not None:
                    if proc.returncode is None:
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
                    await proc.wait()
                if stderr_task is not None:
                    if not stderr_task.done():
                        stderr_task.cancel()
                    await asyncio.gather(stderr_task, return_exceptions=True)
                if proxy is not None:
                    await proxy.close()

        return StreamingResponse(
            fmp4_iter(),
            media_type="video/mp4",
            headers={
                "Content-Disposition": build_content_disposition(filename, attachment=True),
                "Accept-Ranges": "none",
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
