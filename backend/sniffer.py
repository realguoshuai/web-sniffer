from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from playwright.async_api import Browser, Playwright, Response, Route, async_playwright

from backend.config import Settings
from backend.security import SSRFBlockedError, validate_public_url

logger = logging.getLogger(__name__)

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_3 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/18.3 Mobile/15E148 Safari/604.1"
)

HLS_CONTENT_TYPES = (
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "audio/mpegurl",
    "audio/x-mpegurl",
)
VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".m4v", ".ogv", ".flv"}
SEGMENT_EXTENSIONS = {".ts", ".m4s", ".m4a", ".aac", ".vtt", ".srt", ".key"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp"}
IGNORED_IMAGE_MIME = ("svg", "x-icon", "vnd.microsoft.icon")

FORWARD_HEADER_ALLOWLIST = ("referer", "origin", "user-agent", "cookie", "accept-language")

INLINE_MEDIA_REGEX = re.compile(
    r"""(?P<url>https?://[^\s"'<>\\()\[\]{},;]+?\.(?:m3u8|mp4|webm|mov)(?:\?[^\s"'<>\\()\[\]{},;]*)?)""",
    re.IGNORECASE,
)
PLACEHOLDER_HOSTS = {
    "example.com",
    "www.example.com",
    "example.org",
    "example.net",
    "yourdomain.com",
    "domain.com",
    "yoursite.com",
}
NON_MEDIA_MIME_PREFIXES = (
    "text/html",
    "application/xhtml",
    "application/json",
    "text/css",
    "application/javascript",
    "text/javascript",
)
MAX_SCRIPT_PROBES = 10
CONTENT_RANGE_TOTAL_RE = re.compile(r"/(\d+)$")
HLS_RESOLUTION_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)")
HLS_EXTINF_RE = re.compile(r"#EXTINF:([\d.]+)")


@dataclass
class MediaItem:
    id: str
    kind: str  # "video" | "image"
    url: str
    mime: str
    ext: str
    is_hls: bool = False
    size: int | None = None
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    poster: str | None = None
    source: str = "network"  # "network" | "dom" | "script"
    filename: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "url": self.url,
            "mime": self.mime,
            "ext": self.ext,
            "is_hls": self.is_hls,
            "size": self.size,
            "width": self.width,
            "height": self.height,
            "duration": round(self.duration, 1) if self.duration is not None else None,
            "poster": self.poster,
            "source": self.source,
            "filename": self.filename,
        }


@dataclass
class StoredMedia:
    item: MediaItem
    headers: dict[str, str]
    created_at: float = field(default_factory=time.time)


@dataclass
class SniffResult:
    page_url: str
    page_title: str
    elapsed_ms: int
    videos: list[MediaItem]
    images: list[MediaItem]
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_url": self.page_url,
            "page_title": self.page_title,
            "elapsed_ms": self.elapsed_ms,
            "videos": [v.to_dict() for v in self.videos],
            "images": [i.to_dict() for i in self.images],
            "warnings": self.warnings,
        }


class MediaStore:
    """In-memory TTL registry of sniffed media items & their anti-hotlink headers."""

    def __init__(self, ttl_seconds: int = 1800) -> None:
        self._ttl = ttl_seconds
        self._entries: dict[str, StoredMedia] = {}

    def prune(self) -> None:
        cutoff = time.time() - self._ttl
        expired = [k for k, v in self._entries.items() if v.created_at < cutoff]
        for key in expired:
            self._entries.pop(key, None)

    def register(self, item: MediaItem, headers: dict[str, str]) -> MediaItem:
        self.prune()
        self._entries[item.id] = StoredMedia(item=item, headers=headers)
        return item

    def get(self, media_id: str) -> StoredMedia | None:
        self.prune()
        return self._entries.get(media_id)


def _guess_extension(url: str, mime: str, kind: str, is_hls: bool) -> str:
    if is_hls:
        return "mp4"
    path_ext = Path(urlparse(url).path).suffix.lower().lstrip(".")
    if kind == "video" and f".{path_ext}" in VIDEO_EXTENSIONS:
        return path_ext
    if kind == "image" and f".{path_ext}" in IMAGE_EXTENSIONS:
        return "jpg" if path_ext == "jpeg" else path_ext

    mime_main = mime.split(";")[0].strip().lower()
    mime_map = {
        "video/mp4": "mp4",
        "video/webm": "webm",
        "video/quicktime": "mov",
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/webp": "webp",
        "image/gif": "gif",
        "image/avif": "avif",
    }
    return mime_map.get(mime_main, "mp4" if kind == "video" else "jpg")


def _build_filename(page_title: str, kind: str, ext: str, index: int) -> str:
    safe_title = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", page_title).strip("_")[:36]
    prefix = safe_title or ("video" if kind == "video" else "image")
    return f"{prefix}_{index}.{ext}"


def _parse_content_size(headers: dict[str, str]) -> int | None:
    content_range = headers.get("content-range", "")
    match = CONTENT_RANGE_TOTAL_RE.search(content_range)
    if match:
        return int(match.group(1))
    content_length = headers.get("content-length", "")
    if content_length.isdigit():
        return int(content_length)
    return None


def _classify_response(url: str, content_type: str) -> tuple[str, bool] | None:
    """Classify a network response as ('video', is_hls) or ('image', False), or None."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return None

    path_lower = parsed.path.lower()
    suffix = Path(path_lower).suffix
    mime = content_type.split(";")[0].strip().lower()

    if suffix in SEGMENT_EXTENSIONS:
        return None

    if any(t in mime for t in HLS_CONTENT_TYPES) or path_lower.endswith(".m3u8"):
        return ("video", True)

    if mime.startswith("video/") or suffix in VIDEO_EXTENSIONS:
        if mime == "video/mp2t":
            return None
        return ("video", False)

    if any(bad in mime for bad in IGNORED_IMAGE_MIME):
        return None
    if "favicon" in path_lower or suffix == ".ico":
        return None

    if mime.startswith("image/") or suffix in IMAGE_EXTENSIONS:
        return ("image", False)

    return None


def _parse_hls_metadata(text: str) -> tuple[int | None, int | None, float | None]:
    max_w: int | None = None
    max_h: int | None = None
    for w_str, h_str in HLS_RESOLUTION_RE.findall(text):
        w, h = int(w_str), int(h_str)
        if max_w is None or (w * h > max_w * (max_h or 0)):
            max_w, max_h = w, h

    durations = [float(d) for d in HLS_EXTINF_RE.findall(text)]
    total_duration = sum(durations) if durations else None
    return max_w, max_h, total_duration


def _filter_forward_headers(raw_headers: dict[str, str], fallback_referer: str, ua: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for k, v in raw_headers.items():
        lk = k.lower()
        if lk in FORWARD_HEADER_ALLOWLIST and v:
            headers[k] = v
    if not any(k.lower() == "referer" for k in headers) and fallback_referer:
        headers["Referer"] = fallback_referer
    if not any(k.lower() == "user-agent" for k in headers):
        headers["User-Agent"] = ua
    return headers


DOM_EXTRACT_JS = r"""
() => {
  const toAbs = (raw) => {
    if (!raw || typeof raw !== 'string') return null;
    const trimmed = raw.trim();
    if (!trimmed || trimmed.startsWith('data:') || trimmed.startsWith('blob:') || trimmed.startsWith('javascript:')) {
      return null;
    }
    try {
      return new URL(trimmed, document.baseURI).href;
    } catch {
      return null;
    }
  };

  const bestSrcset = (srcset) => {
    if (!srcset) return null;
    let bestUrl = null;
    let bestScore = -1;
    for (const part of srcset.split(',')) {
      const tokens = part.trim().split(/\s+/);
      if (!tokens[0]) continue;
      let score = 1;
      if (tokens[1]) {
        const m = tokens[1].match(/^(\d+(?:\.\d+)?)(w|x)$/i);
        if (m) score = m[2].toLowerCase() === 'w' ? parseFloat(m[1]) : parseFloat(m[1]) * 1000;
      }
      if (score >= bestScore) {
        bestScore = score;
        bestUrl = tokens[0];
      }
    }
    return bestUrl;
  };

  const videos = [];
  const images = [];

  for (const v of document.querySelectorAll('video')) {
    const poster = toAbs(v.poster);
    const urls = [v.currentSrc, v.src, ...Array.from(v.querySelectorAll('source')).map(s => s.src)];
    for (const raw of urls) {
      const abs = toAbs(raw);
      if (abs) {
        videos.push({
          url: abs,
          width: v.videoWidth || null,
          height: v.videoHeight || null,
          duration: Number.isFinite(v.duration) && v.duration > 0 ? v.duration : null,
          poster,
        });
      }
    }
    if (poster) {
      images.push({ url: poster, width: v.clientWidth || null, height: v.clientHeight || null });
    }
  }

  for (const img of document.querySelectorAll('img')) {
    const candidates = [
      img.getAttribute('data-original'),
      img.getAttribute('data-orig-src'),
      img.getAttribute('data-full-url'),
      bestSrcset(img.getAttribute('srcset') || img.getAttribute('data-srcset')),
      img.getAttribute('data-src'),
      img.getAttribute('data-lazy-src'),
      img.currentSrc,
      img.getAttribute('src'),
    ];
    const picked = candidates.map(toAbs).find(Boolean);
    if (!picked) continue;
    const w = img.naturalWidth || img.clientWidth || null;
    const h = img.naturalHeight || img.clientHeight || null;
    images.push({ url: picked, width: w, height: h });
  }

  for (const meta of document.querySelectorAll('meta[property="og:video"], meta[property="og:video:url"], meta[property="og:video:secure_url"]')) {
    const abs = toAbs(meta.getAttribute('content'));
    if (abs) videos.push({ url: abs, width: null, height: null, duration: null, poster: null });
  }

  for (const meta of document.querySelectorAll('meta[property="og:image"], meta[name="twitter:image"]')) {
    const abs = toAbs(meta.getAttribute('content'));
    if (abs) images.push({ url: abs, width: null, height: null });
  }

  const allEls = document.querySelectorAll('div, section, figure, a, span, article');
  let bgChecked = 0;
  for (const el of allEls) {
    if (bgChecked > 400) break;
    bgChecked++;
    const rect = el.getBoundingClientRect();
    if (rect.width < 180 || rect.height < 180) continue;
    const bg = getComputedStyle(el).backgroundImage;
    if (!bg || !bg.includes('url(')) continue;
    const m = bg.match(/url\(["']?([^"')]+)["']?\)/);
    if (m) {
      const abs = toAbs(m[1]);
      if (abs) images.push({ url: abs, width: Math.round(rect.width), height: Math.round(rect.height) });
    }
  }

  return { videos, images };
}
"""

TRIGGER_PLAY_JS = r"""
() => {
  const videos = Array.from(document.querySelectorAll('video'));
  for (const v of videos.slice(0, 3)) {
    try {
      v.muted = true;
      const p = v.play();
      if (p && typeof p.catch === 'function') p.catch(() => {});
    } catch {}
  }
  const selectors = [
    '.vjs-big-play-button',
    '.dplayer-play-icon',
    '.plyr__control--overlaid',
    '.art-state',
    '.xgplayer-start',
    '.play-btn',
    '.btn-play',
    '[aria-label*="play" i]',
  ];
  for (const sel of selectors) {
    const btn = document.querySelector(sel);
    if (btn && btn instanceof HTMLElement) {
      try { btn.click(); } catch {}
    }
  }
}
"""


class SnifferEngine:
    def __init__(self, settings: Settings, store: MediaStore) -> None:
        self._settings = settings
        self._store = store
        self._semaphore = asyncio.Semaphore(settings.max_concurrent_sniffs)
        self._browser_lock = asyncio.Lock()
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None

    async def _ensure_browser(self) -> Browser:
        async with self._browser_lock:
            if self._browser and self._browser.is_connected():
                return self._browser
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                    "--autoplay-policy=no-user-gesture-required",
                ],
            )
            return self._browser

    async def shutdown(self) -> None:
        async with self._browser_lock:
            if self._browser:
                await self._browser.close()
                self._browser = None
            if self._playwright:
                await self._playwright.stop()
                self._playwright = None

    async def sniff(self, url: str, *, mobile_mode: bool = False) -> SniffResult:
        started = time.perf_counter()
        validated_url = await validate_public_url(
            url, allow_private=self._settings.allow_private_urls
        )

        async with self._semaphore:
            return await self._sniff_isolated(validated_url, mobile_mode=mobile_mode, started=started)

    async def _sniff_isolated(
        self, url: str, *, mobile_mode: bool, started: float
    ) -> SniffResult:
        browser = await self._ensure_browser()
        ua = MOBILE_UA if mobile_mode else DESKTOP_UA
        viewport = {"width": 390, "height": 844} if mobile_mode else {"width": 1366, "height": 900}

        context = await browser.new_context(
            user_agent=ua,
            viewport=viewport,
            locale="zh-CN",
            ignore_https_errors=True,
            is_mobile=mobile_mode,
            has_touch=mobile_mode,
        )
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
        )

        # Cache hostname validation results per sniff session to avoid redundant DNS lookups.
        host_decision_cache: dict[str, bool] = {}

        async def ssrf_route_guard(route: Route) -> None:
            req_url = route.request.url
            parsed = urlparse(req_url)
            scheme = parsed.scheme.lower()
            if scheme in {"data", "blob", "about"}:
                await route.continue_()
                return
            host = (parsed.hostname or "").lower()
            cache_key = f"{scheme}://{host}"
            allowed = host_decision_cache.get(cache_key)
            if allowed is None:
                try:
                    await validate_public_url(
                        req_url, allow_private=self._settings.allow_private_urls
                    )
                    allowed = True
                except SSRFBlockedError:
                    allowed = False
                host_decision_cache[cache_key] = allowed
            if allowed:
                await route.continue_()
            else:
                await route.abort("blockedbyclient")

        await context.route("**/*", ssrf_route_guard)

        # url -> (candidate_dict, headers)
        captured: dict[str, tuple[dict[str, Any], dict[str, str]]] = {}
        warnings: list[str] = []
        pending_tasks: set[asyncio.Task[Any]] = set()

        async def inspect_response(response: Response) -> None:
            try:
                if response.status not in range(200, 300) and response.status != 206:
                    return
                res_url = response.url
                resp_headers = await response.all_headers()
                content_type = resp_headers.get("content-type", "")
                classified = _classify_response(res_url, content_type)
                if not classified:
                    return

                kind, is_hls = classified
                size = _parse_content_size(resp_headers)
                if kind == "image" and size is not None and size < 2048:
                    return

                req_headers = await response.request.all_headers()
                fwd_headers = _filter_forward_headers(req_headers, url, ua)

                width: int | None = None
                height: int | None = None
                duration: float | None = None
                if is_hls and (size is None or size < 512_000):
                    try:
                        text = await response.text()
                        if "#EXTM3U" in text:
                            width, height, duration = _parse_hls_metadata(text)
                    except Exception:
                        pass

                ext = _guess_extension(res_url, content_type, kind, is_hls)
                existing = captured.get(res_url)
                if existing:
                    meta, _ = existing
                    meta["size"] = meta["size"] or size
                    meta["width"] = meta["width"] or width
                    meta["height"] = meta["height"] or height
                    meta["duration"] = meta["duration"] or duration
                else:
                    captured[res_url] = (
                        {
                            "kind": kind,
                            "url": res_url,
                            "mime": content_type.split(";")[0].strip() or ("application/vnd.apple.mpegurl" if is_hls else f"{kind}/{ext}"),
                            "ext": ext,
                            "is_hls": is_hls,
                            "size": size,
                            "width": width,
                            "height": height,
                            "duration": duration,
                            "poster": None,
                            "source": "network",
                        },
                        fwd_headers,
                    )
            except Exception:
                return

        def on_response(response: Response) -> None:
            task = asyncio.create_task(inspect_response(response))
            pending_tasks.add(task)
            task.add_done_callback(pending_tasks.discard)

        page_title = ""
        final_url = url
        try:
            page = await context.new_page()
            page.on("response", on_response)

            try:
                await page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=self._settings.sniff_timeout_ms,
                )
            except Exception as exc:
                warnings.append(f"页面加载未完全结束（已尝试提取已捕获资源）: {type(exc).__name__}")

            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass

            # Scroll gently to trigger lazy-loaded images & embedded players.
            try:
                await page.evaluate(
                    """async () => {
                        const step = Math.max(window.innerHeight, 600);
                        const maxScroll = Math.min(document.body.scrollHeight || 0, step * 5);
                        for (let y = 0; y <= maxScroll; y += step) {
                            window.scrollTo(0, y);
                            await new Promise(r => setTimeout(r, 220));
                        }
                        window.scrollTo(0, 0);
                    }"""
                )
            except Exception:
                pass

            # Attempt to trigger video playback across main frame and child frames.
            for frame in page.frames:
                try:
                    await frame.evaluate(TRIGGER_PLAY_JS)
                except Exception:
                    continue

            await asyncio.sleep(2.2)

            if pending_tasks:
                await asyncio.gather(*list(pending_tasks), return_exceptions=True)

            final_url = page.url or url
            try:
                page_title = (await page.title()).strip()
            except Exception:
                page_title = ""

            # Extract DOM media across main frame and all accessible iframes.
            default_headers = {"Referer": final_url, "User-Agent": ua}
            for frame in page.frames:
                try:
                    dom_data = await frame.evaluate(DOM_EXTRACT_JS)
                except Exception:
                    continue

                frame_headers = {"Referer": frame.url or final_url, "User-Agent": ua}
                for vid in dom_data.get("videos", []):
                    v_url = vid.get("url")
                    if not v_url:
                        continue
                    is_hls = ".m3u8" in urlparse(v_url).path.lower()
                    ext = _guess_extension(v_url, "", "video", is_hls)
                    if v_url in captured:
                        meta, _ = captured[v_url]
                        meta["width"] = meta["width"] or vid.get("width")
                        meta["height"] = meta["height"] or vid.get("height")
                        meta["duration"] = meta["duration"] or vid.get("duration")
                        meta["poster"] = meta["poster"] or vid.get("poster")
                    else:
                        captured[v_url] = (
                            {
                                "kind": "video",
                                "url": v_url,
                                "mime": "application/vnd.apple.mpegurl" if is_hls else f"video/{ext}",
                                "ext": ext,
                                "is_hls": is_hls,
                                "size": None,
                                "width": vid.get("width"),
                                "height": vid.get("height"),
                                "duration": vid.get("duration"),
                                "poster": vid.get("poster"),
                                "source": "dom",
                            },
                            frame_headers,
                        )

                for img in dom_data.get("images", []):
                    i_url = img.get("url")
                    if not i_url:
                        continue
                    path_lower = urlparse(i_url).path.lower()
                    if "favicon" in path_lower or path_lower.endswith((".svg", ".ico")):
                        continue
                    ext = _guess_extension(i_url, "", "image", False)
                    if i_url in captured:
                        meta, _ = captured[i_url]
                        meta["width"] = meta["width"] or img.get("width")
                        meta["height"] = meta["height"] or img.get("height")
                    else:
                        captured[i_url] = (
                            {
                                "kind": "image",
                                "url": i_url,
                                "mime": f"image/{'jpeg' if ext == 'jpg' else ext}",
                                "ext": ext,
                                "is_hls": False,
                                "size": None,
                                "width": img.get("width"),
                                "height": img.get("height"),
                                "duration": None,
                                "poster": None,
                                "source": "dom",
                            },
                            frame_headers,
                        )

            # Fallback: scan page HTML for direct m3u8/mp4 URLs embedded in scripts if no video found yet.
            has_video = any(m["kind"] == "video" for m, _ in captured.values())
            if not has_video:
                for frame in page.frames:
                    try:
                        html_text = await frame.content()
                    except Exception:
                        continue
                    unescaped = html_text.replace("\\/", "/")
                    for match in INLINE_MEDIA_REGEX.finditer(unescaped):
                        raw_url = urljoin(frame.url or final_url, match.group("url"))
                        if raw_url in captured:
                            continue
                        host = (urlparse(raw_url).hostname or "").lower()
                        if host in PLACEHOLDER_HOSTS or host.endswith(".example.com"):
                            continue
                        is_hls = ".m3u8" in urlparse(raw_url).path.lower()
                        ext = _guess_extension(raw_url, "", "video", is_hls)
                        captured[raw_url] = (
                            {
                                "kind": "video",
                                "url": raw_url,
                                "mime": "application/vnd.apple.mpegurl" if is_hls else f"video/{ext}",
                                "ext": ext,
                                "is_hls": is_hls,
                                "size": None,
                                "width": None,
                                "height": None,
                                "duration": None,
                                "poster": None,
                                "source": "script",
                            },
                            default_headers,
                        )
        finally:
            await context.close()

        # Filter out private URLs discovered via DOM/script before registering into MediaStore.
        videos: list[MediaItem] = []
        images: list[MediaItem] = []
        v_idx = 0
        i_idx = 0

        raw_videos: list[tuple[dict[str, Any], dict[str, str]]] = []
        raw_images: list[tuple[dict[str, Any], dict[str, str]]] = []

        for meta, headers in captured.values():
            try:
                await validate_public_url(
                    meta["url"], allow_private=self._settings.allow_private_urls
                )
            except SSRFBlockedError:
                continue
            if meta["kind"] == "video":
                raw_videos.append((meta, headers))
            else:
                raw_images.append((meta, headers))

        # Verify script/dom-extracted videos with a fast lightweight probe so dead/placeholder links are dropped.
        raw_videos = await self._verify_unconfirmed_videos(raw_videos)

        # Rank videos: larger resolution / known size / network-captured first.
        raw_videos.sort(
            key=lambda pair: (
                1 if pair[0]["source"] == "network" else 0,
                (pair[0]["width"] or 0) * (pair[0]["height"] or 0),
                pair[0]["size"] or 0,
            ),
            reverse=True,
        )
        # Rank images: larger dimensions / larger file size first.
        raw_images.sort(
            key=lambda pair: (
                (pair[0]["width"] or 0) * (pair[0]["height"] or 0),
                pair[0]["size"] or 0,
            ),
            reverse=True,
        )

        for meta, headers in raw_videos:
            v_idx += 1
            item = MediaItem(
                id=secrets.token_urlsafe(12),
                kind="video",
                url=meta["url"],
                mime=meta["mime"],
                ext=meta["ext"],
                is_hls=meta["is_hls"],
                size=meta["size"],
                width=meta["width"],
                height=meta["height"],
                duration=meta["duration"],
                poster=meta["poster"],
                source=meta["source"],
                filename=_build_filename(page_title, "video", meta["ext"], v_idx),
            )
            self._store.register(item, headers)
            videos.append(item)

        for meta, headers in raw_images:
            i_idx += 1
            item = MediaItem(
                id=secrets.token_urlsafe(12),
                kind="image",
                url=meta["url"],
                mime=meta["mime"],
                ext=meta["ext"],
                is_hls=False,
                size=meta["size"],
                width=meta["width"],
                height=meta["height"],
                duration=None,
                poster=None,
                source=meta["source"],
                filename=_build_filename(page_title, "image", meta["ext"], i_idx),
            )
            self._store.register(item, headers)
            images.append(item)

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return SniffResult(
            page_url=final_url,
            page_title=page_title or urlparse(final_url).netloc,
            elapsed_ms=elapsed_ms,
            videos=videos,
            images=images,
            warnings=warnings,
        )

    async def _verify_unconfirmed_videos(
        self, candidates: list[tuple[dict[str, Any], dict[str, str]]]
    ) -> list[tuple[dict[str, Any], dict[str, str]]]:
        confirmed: list[tuple[dict[str, Any], dict[str, str]]] = []
        to_probe: list[tuple[dict[str, Any], dict[str, str]]] = []

        for pair in candidates:
            if pair[0]["source"] == "network":
                confirmed.append(pair)
            else:
                to_probe.append(pair)

        if not to_probe:
            return confirmed

        probe_subset = to_probe[:MAX_SCRIPT_PROBES]
        timeout = httpx.Timeout(connect=3.0, read=4.0, write=3.0, pool=3.0)
        async with httpx.AsyncClient(
            timeout=timeout, follow_redirects=False, verify=False
        ) as client:
            async def probe_one(
                pair: tuple[dict[str, Any], dict[str, str]],
            ) -> tuple[dict[str, Any], dict[str, str]] | None:
                meta, headers = pair
                probe_headers = dict(headers)
                if not meta["is_hls"]:
                    probe_headers["Range"] = "bytes=0-1023"

                current_url = meta["url"]
                try:
                    for _ in range(4):
                        await validate_public_url(
                            current_url, allow_private=self._settings.allow_private_urls
                        )
                        req = client.build_request("GET", current_url, headers=probe_headers)
                        resp = await client.send(req, stream=True)
                        if resp.status_code in {301, 302, 303, 307, 308}:
                            location = resp.headers.get("location")
                            await resp.aclose()
                            if not location:
                                return None
                            current_url = urljoin(current_url, location)
                            continue
                        try:
                            if resp.status_code >= 400:
                                return None
                            ct = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                            if any(ct.startswith(bad) for bad in NON_MEDIA_MIME_PREFIXES):
                                return None

                            if ct:
                                meta["mime"] = ct
                            if any(t in ct for t in HLS_CONTENT_TYPES):
                                meta["is_hls"] = True
                                meta["ext"] = "mp4"

                            size = _parse_content_size(
                                {k.lower(): v for k, v in resp.headers.items()}
                            )
                            if size is not None:
                                meta["size"] = meta["size"] or size

                            if meta["is_hls"]:
                                body_bytes = await resp.aread()
                                text = body_bytes[:65536].decode("utf-8", errors="ignore")
                                if "#EXTM3U" not in text:
                                    return None
                                w, h, dur = _parse_hls_metadata(text)
                                meta["width"] = meta["width"] or w
                                meta["height"] = meta["height"] or h
                                meta["duration"] = meta["duration"] or dur

                            meta["url"] = current_url
                            return (meta, headers)
                        finally:
                            await resp.aclose()
                except (SSRFBlockedError, httpx.HTTPError, Exception):
                    return None
                return None

            probed = await asyncio.gather(*(probe_one(p) for p in probe_subset))

        for item in probed:
            if item is not None:
                confirmed.append(item)
        return confirmed

