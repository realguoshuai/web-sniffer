from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
import zipfile
from pathlib import Path
from typing import AsyncIterator
from urllib.parse import quote, urljoin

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
HEADER_CRLF_RE = re.compile(r"[\r\n]+")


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

            attempts: list[list[str]] = [
                # Fast lossless remux with ADTS-to-ASC filter for typical HLS AAC streams.
                [
                    "-c", "copy",
                    "-bsf:a", "aac_adtstoasc",
                    "-movflags", "+faststart",
                ],
                # Lossless remux without bitstream filter (e.g. fMP4 segments).
                [
                    "-c", "copy",
                    "-movflags", "+faststart",
                ],
                # Re-encode fallback for non-MP4 codecs so iOS Photos accepts it.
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
            for codec_args in attempts:
                tmp_path.unlink(missing_ok=True)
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
