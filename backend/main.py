from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.config import Settings, get_settings
from backend.media_service import MediaService, build_content_disposition
from backend.security import PinAuth, SSRFBlockedError
from backend.sniffer import MediaStore, SnifferEngine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "sniffer_session"
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


class LoginRequest(BaseModel):
    pin: str = Field(..., min_length=1, max_length=128)


class SniffRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=4096)
    mobile_mode: bool = False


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

    async def _periodic_cleanup() -> None:
        while True:
            await asyncio.sleep(300)
            store.prune()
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
            await sniffer.shutdown()
            await media_service.close()

    app = FastAPI(title="SaveFlow Web Sniffer", lifespan=lifespan)
    app.state.settings = cfg
    app.state.auth = auth
    app.state.store = store
    app.state.sniffer = sniffer
    app.state.media_service = media_service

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
            result = await sniffer.sniff(payload.url, mobile_mode=payload.mobile_mode)
            return result.to_dict()
        except SSRFBlockedError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Sniff failed for %s", payload.url)
            raise HTTPException(status_code=500, detail=f"嗅探失败: {exc}") from exc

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

    @app.get("/api/media/{media_id}", dependencies=[Depends(require_auth)])
    async def get_media(
        media_id: str, request: Request, download: bool = False
    ):
        stored = store.get(media_id)
        if not stored:
            raise HTTPException(status_code=404, detail="资源已过期，请重新嗅探该网页")
        return await media_service.stream_media(
            stored,
            range_header=request.headers.get("range"),
            download=download,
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
            return FileResponse(FRONTEND_DIR / "index.html")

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
