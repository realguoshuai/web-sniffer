from __future__ import annotations

import asyncio
import logging
import secrets
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.config import Settings, get_settings
from backend.cookie_vault import CookieVault
from backend.job_manager import JobManager
from backend.media_service import MediaService, build_content_disposition
from backend.novel_engine import MAX_NOVEL_CHAPTERS, NovelInspectResult, inspect_novel_url
from backend.security import PinAuth, SSRFBlockedError
from backend.sniffer import MediaStore, SnifferEngine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "sniffer_session"
_BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
FRONTEND_DIR = _BUNDLE_ROOT / "frontend"


class LoginRequest(BaseModel):
    pin: str = Field(..., min_length=1, max_length=128)


class SniffRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=4096)
    mobile_mode: bool = False
    custom_cookie: str | None = Field(default=None, max_length=8192)
    force_browser: bool = False


class ScreenshotRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=4096)
    mobile_mode: bool = False
    custom_cookie: str | None = Field(default=None, max_length=8192)


class JobCreateRequest(BaseModel):
    media_id: str = Field(..., min_length=4, max_length=64)
    kind: str = Field(..., pattern="^(hls_mp4|ytdlp_mp4|dash_mux|extract_mp3)$")
    force: bool = False


class NovelInspectRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=4096)
    custom_cookie: str | None = Field(default=None, max_length=8192)


class NovelJobRequest(BaseModel):
    novel_id: str = Field(..., min_length=4, max_length=64)
    start_index: int = Field(default=1, ge=1)
    end_index: int = Field(default=1, ge=1)
    format: str = Field(default="txt", pattern="^(txt|epub)$")


class ZipRequest(BaseModel):
    media_ids: list[str] = Field(..., min_length=1, max_length=50)
    archive_name: str = Field(default="images", max_length=64)


def _client_key(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "unknown"


def _is_https_request(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()
    auth = PinAuth(cfg)
    store = MediaStore(ttl_seconds=cfg.media_ttl_seconds)
    sniffer = SnifferEngine(cfg, store)
    media_service = MediaService(cfg)
    job_manager = JobManager(cfg)
    cookie_vault = CookieVault.build(cfg.default_cookie, cfg.cookie_file)
    if cookie_vault:
        logger.info("内置 Cookie 已加载，作用域: %s", ", ".join(cookie_vault.domains))
    # novel_id -> (NovelInspectResult, custom_cookie, created_at)
    novel_sessions: dict[str, tuple[NovelInspectResult, str | None, float]] = {}

    def _prune_novels() -> None:
        cutoff = time.time() - cfg.media_ttl_seconds
        for nid in [k for k, v in novel_sessions.items() if v[2] < cutoff]:
            novel_sessions.pop(nid, None)

    async def _periodic_cleanup() -> None:
        while True:
            await asyncio.sleep(300)
            store.prune()
            _prune_novels()
            media_service.cleanup_temp_files()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        cleanup_task = asyncio.create_task(_periodic_cleanup())
        if not auth.enabled:
            logger.warning("ACCESS_PIN 未设置，当前处于无口令模式（公网部署请务必设置 ACCESS_PIN）")
        try:
            yield
        finally:
            cleanup_task.cancel()
            await job_manager.shutdown()
            await sniffer.shutdown()
            await media_service.close()

    app = FastAPI(title="SaveFlow Web Sniffer", lifespan=lifespan)
    app.state.settings = cfg
    app.state.auth = auth
    app.state.store = store
    app.state.sniffer = sniffer
    app.state.media_service = media_service
    app.state.job_manager = job_manager

    def require_auth(request: Request) -> None:
        if not auth.enabled:
            return
        cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
        if auth.verify_session_token(cookie_token):
            return
        header_pin = request.headers.get("x-access-pin", "")
        if header_pin and auth.verify_pin(header_pin, _client_key(request)):
            return
        raise HTTPException(status_code=401, detail="需要输入访问口令")

    def require_download_auth(request: Request, resource_id: str, dl_token: str | None) -> None:
        if not auth.enabled:
            return
        if dl_token and auth.verify_download_token(dl_token, resource_id):
            return
        require_auth(request)

    @app.get("/api/download-token", dependencies=[Depends(require_auth)])
    async def get_download_token(resource_id: str) -> dict[str, str]:
        return {"token": auth.create_download_token(resource_id)}

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/auth/status")
    async def auth_status(request: Request) -> dict[str, bool]:
        if not auth.enabled:
            return {"pin_required": False, "authenticated": True}
        token = request.cookies.get(SESSION_COOKIE_NAME)
        return {
            "pin_required": True,
            "authenticated": auth.verify_session_token(token),
        }

    @app.get("/api/cookie/status", dependencies=[Depends(require_auth)])
    async def cookie_status() -> dict:
        """Report whether a built-in cookie exists — domains only, never the values."""
        return {"builtin": bool(cookie_vault), "domains": cookie_vault.domains}

    @app.post("/api/auth/login")
    async def auth_login(
        payload: LoginRequest, request: Request, response: Response
    ) -> dict[str, bool]:
        client = _client_key(request)
        if auth.is_rate_limited(client):
            raise HTTPException(status_code=429, detail="口令错误次数过多，请 5 分钟后再试")
        if not auth.verify_pin(payload.pin, client):
            raise HTTPException(status_code=401, detail="访问口令错误")
        if auth.enabled:
            token = auth.create_session_token()
            response.set_cookie(
                key=SESSION_COOKIE_NAME,
                value=token,
                httponly=True,
                secure=_is_https_request(request),
                samesite="lax",
                max_age=30 * 24 * 3600,
                path="/",
            )
        return {"authenticated": True}

    @app.post("/api/auth/logout")
    async def auth_logout(response: Response) -> dict[str, bool]:
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return {"authenticated": False}

    @app.post("/api/sniff", dependencies=[Depends(require_auth)])
    async def sniff_url(payload: SniffRequest) -> dict:
        try:
            result = await sniffer.sniff(
                payload.url,
                mobile_mode=payload.mobile_mode,
                custom_cookie=cookie_vault.merge(payload.url, payload.custom_cookie),
                force_browser=payload.force_browser,
            )
            return result.to_dict()
        except SSRFBlockedError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Sniff failed for %s", payload.url)
            raise HTTPException(status_code=500, detail=f"嗅探失败: {exc}") from exc

    @app.post("/api/screenshot", dependencies=[Depends(require_auth)])
    async def take_screenshot(payload: ScreenshotRequest) -> dict:
        try:
            item = await sniffer.capture_screenshot(
                payload.url,
                mobile_mode=payload.mobile_mode,
                custom_cookie=cookie_vault.merge(payload.url, payload.custom_cookie),
            )
            return item.to_dict()
        except SSRFBlockedError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Screenshot failed for %s", payload.url)
            raise HTTPException(status_code=500, detail=f"长截图失败: {exc}") from exc

    @app.post("/api/jobs", dependencies=[Depends(require_auth)])
    async def create_job(payload: JobCreateRequest) -> dict:
        stored = store.get(payload.media_id)
        if not stored:
            raise HTTPException(status_code=404, detail="资源已过期，请重新嗅探该网页")
        try:
            job = job_manager.create_job(stored, payload.kind, force=payload.force)
            return job.snapshot()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/jobs/{job_id}/events", dependencies=[Depends(require_auth)])
    async def job_events(job_id: str) -> StreamingResponse:
        return StreamingResponse(
            job_manager.subscribe_sse(job_id),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.delete("/api/jobs/{job_id}", dependencies=[Depends(require_auth)])
    async def cancel_job(job_id: str) -> dict[str, bool]:
        ok = await job_manager.cancel(job_id)
        if not ok:
            raise HTTPException(status_code=404, detail="任务不存在")
        return {"cancelled": True}

    @app.get("/api/jobs/{job_id}/file")
    async def get_job_file(
        job_id: str, request: Request, download: bool = False, dl_token: str | None = None
    ) -> FileResponse:
        require_download_auth(request, job_id, dl_token)
        job = job_manager.get(job_id)
        if not job or job.status != "done" or not job.output_path or not job.output_path.exists():
            raise HTTPException(status_code=404, detail="任务文件尚未就绪或已过期")
        return FileResponse(
            path=job.output_path,
            media_type=job.mime,
            headers={
                "Content-Disposition": build_content_disposition(
                    job.filename, attachment=download
                ),
                "Cache-Control": "private, max-age=600",
            },
        )

    @app.post("/api/hls/{media_id}/prepare", dependencies=[Depends(require_auth)])
    async def prepare_hls(media_id: str) -> dict:
        stored = store.get(media_id)
        if not stored:
            raise HTTPException(status_code=404, detail="资源已过期，请重新嗅探该网页")
        if not stored.item.is_hls:
            return {
                "ready": True,
                "size": stored.item.size,
                "filename": stored.item.filename,
            }
        mp4_path = await media_service.remux_hls_to_mp4(stored)
        size = mp4_path.stat().st_size
        stored.item.size = size
        return {
            "ready": True,
            "size": size,
            "filename": stored.item.filename,
        }

    @app.post("/api/novel/inspect", dependencies=[Depends(require_auth)])
    async def inspect_novel(payload: NovelInspectRequest) -> dict:
        _prune_novels()
        try:
            clean_cookie = cookie_vault.merge(payload.url, payload.custom_cookie)
            result = await inspect_novel_url(
                payload.url,
                custom_cookie=clean_cookie,
                allow_private=cfg.allow_private_urls,
                html_fallback=lambda target_url: sniffer.fetch_rendered_html(
                    target_url, custom_cookie=clean_cookie
                ),
            )
            novel_id = secrets.token_urlsafe(10)
            novel_sessions[novel_id] = (result, clean_cookie, time.time())
            data = result.to_dict()
            data["novel_id"] = novel_id
            data["max_chapters"] = MAX_NOVEL_CHAPTERS
            return data
        except SSRFBlockedError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Novel inspect failed for %s", payload.url)
            raise HTTPException(status_code=500, detail=f"小说目录解析失败: {exc}") from exc

    @app.post("/api/novel/jobs", dependencies=[Depends(require_auth)])
    async def create_novel_job(payload: NovelJobRequest) -> dict:
        _prune_novels()
        session = novel_sessions.get(payload.novel_id)
        if not session:
            raise HTTPException(status_code=404, detail="目录缓存已过期，请重新解析小说链接")
        inspect_res, cookie, _ = session
        total = len(inspect_res.chapters)
        start = max(1, min(payload.start_index, total))
        end = max(start, min(payload.end_index, total))
        selected = inspect_res.chapters[start - 1 : end]
        try:
            job = job_manager.create_novel_job(
                book_title=inspect_res.title,
                page_url=inspect_res.page_url,
                chapters=selected,
                export_format=payload.format,
                custom_cookie=cookie,
            )
            return job.snapshot()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/media/{media_id}")
    async def get_media(
        media_id: str,
        request: Request,
        download: bool = False,
        utf8: bool = False,
        dl_token: str | None = None,
    ):
        require_download_auth(request, media_id, dl_token)
        stored = store.get(media_id)
        if not stored:
            raise HTTPException(status_code=404, detail="资源已过期，请重新嗅探该网页")
        return await media_service.stream_media(
            stored,
            range_header=request.headers.get("range"),
            download=download,
            utf8=utf8,
        )

    @app.post("/api/zip", dependencies=[Depends(require_auth)])
    async def download_zip(payload: ZipRequest) -> FileResponse:
        stored_items = []
        for mid in payload.media_ids:
            entry = store.get(mid)
            if entry and entry.item.kind == "image":
                stored_items.append(entry)
        if not stored_items:
            raise HTTPException(status_code=404, detail="未找到有效的图片资源（可能已过期）")
        zip_path = await media_service.build_images_zip(stored_items)
        filename = f"{payload.archive_name or 'images'}.zip"
        return FileResponse(
            path=zip_path,
            media_type="application/zip",
            headers={
                "Content-Disposition": build_content_disposition(filename, attachment=True)
            },
        )

    if FRONTEND_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        async def serve_index() -> FileResponse:
            return FileResponse(
                FRONTEND_DIR / "index.html",
                headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
            )

        @app.get("/manifest.json", include_in_schema=False)
        async def serve_manifest() -> FileResponse:
            return FileResponse(
                FRONTEND_DIR / "manifest.json", media_type="application/manifest+json"
            )

        @app.get("/icon.svg", include_in_schema=False)
        async def serve_icon() -> FileResponse:
            return FileResponse(FRONTEND_DIR / "icon.svg", media_type="image/svg+xml")

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    cfg = get_settings()
    uvicorn.run("backend.main:app", host=cfg.host, port=cfg.port)
