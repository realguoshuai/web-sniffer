from __future__ import annotations

import asyncio
import html as html_lib
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import httpx
from playwright.async_api import Browser, Playwright, Response, Route, async_playwright

from backend.config import Settings
from backend.novel_engine import detect_novel_hint
from backend.security import SSRFBlockedError, validate_public_url
from backend.ytdlp_engine import probe_with_ytdlp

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
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac", ".wma"}
SEGMENT_EXTENSIONS = {".ts", ".m4s", ".vtt", ".srt", ".key"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp"}
FILE_EXTENSIONS = {
    ".pdf", ".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".epub", ".mobi", ".azw3", ".azw", ".fb2", ".umd", ".chm", ".djvu", ".rtf",
    ".csv", ".txt", ".md", ".torrent", ".apk", ".dmg", ".exe", ".msi", ".iso",
}
FILE_MIME_PREFIXES = (
    "application/pdf",
    "application/zip",
    "application/x-zip",
    "application/x-rar",
    "application/vnd.rar",
    "application/x-7z-compressed",
    "application/gzip",
    "application/x-gzip",
    "application/x-tar",
    "application/x-bzip2",
    "application/x-xz",
    "application/epub+zip",
    "application/x-mobipocket-ebook",
    "application/x-bittorrent",
    "application/rtf",
    "application/msword",
    "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.",
    "application/octet-stream",
    "application/vnd.android.package-archive",
)
MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:[a-zA-Z0-9]{16,64}[^\s\"'<>]*", re.IGNORECASE)
IGNORED_IMAGE_MIME = ("svg", "x-icon", "vnd.microsoft.icon")
IGNORED_ASSET_EXTENSIONS = {
    ".ttf", ".otf", ".woff", ".woff2", ".eot",
    ".css", ".js", ".mjs", ".cjs", ".map", ".wasm", ".ico", ".svg",
}
IGNORED_ASSET_MIME_PREFIXES = (
    "font/",
    "application/font",
    "application/x-font",
    "application/vnd.ms-fontobject",
    "application/wasm",
    "text/css",
    "application/javascript",
    "text/javascript",
)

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
IGNORED_SEO_TXT_RE = re.compile(
    r"/(?:robots|ads|app-ads|humans|security|sitemap[\w-]*|chaptermap[\w-]*|newsmap[\w-]*)\.txt$",
    re.IGNORECASE,
)
IGNORED_TRACKING_PATH_RE = re.compile(
    r"(?:/(?:beacon|collect|telemetry|analytics|pixel|ping|metrics|track|event|log)(?:/|$|\.)|/bfs/fawkes/config/)",
    re.IGNORECASE,
)
IGNORED_MEDIA_PROBE_RE = re.compile(
    r"(?:douyinstatic\.com/.*/uuu_\w+\.mp4|/obj/douyin-pc-web/uuu_\w+\.mp4)",
    re.IGNORECASE,
)
DASH_AUDIO_PATH_RE = re.compile(r"/media-audio-[^/]+(?:/|$)", re.IGNORECASE)
DASH_VIDEO_PATH_RE = re.compile(r"/media-video-[^/]+(?:/|$)", re.IGNORECASE)
DOUYIN_HOST_RE = re.compile(r"(?:^|\.)(?:douyin|iesdouyin)\.com$", re.IGNORECASE)
ANTIBOT_TITLE_HINTS = (
    "just a moment",
    "请稍候",
    "attention required",
    "verify you are human",
    "access denied",
    "ddos-guard",
)
MAX_PROBES_PER_KIND = 100
PROBE_CONCURRENCY = 16
MAX_SCREENSHOT_HEIGHT = 16000

CONTENT_RANGE_TOTAL_RE = re.compile(r"/(\d+)$")
HLS_RESOLUTION_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)")
HLS_BANDWIDTH_RE = re.compile(r"(?:AVERAGE-)?BANDWIDTH=(\d+)")
HLS_EXTINF_RE = re.compile(r"#EXTINF:([\d.]+)")
CD_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\r\n]+)")
CD_FILENAME_RE = re.compile(r'filename\s*=\s*"?([^";\r\n]+)"?')


@dataclass
class MediaItem:
    id: str
    kind: str  # "video" | "audio" | "image" | "file"
    url: str
    mime: str
    ext: str
    is_hls: bool = False
    size: int | None = None
    size_estimated: bool = False
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    poster: str | None = None
    source: str = "network"  # "network" | "dom" | "script" | "ytdlp" | "direct" | "screenshot"
    filename: str = ""
    label: str | None = None
    ytdlp_format: str | None = None
    audio_url: str | None = None
    page_url: str | None = None
    local_path: str | None = None
    direct_ok: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "url": self.url,
            "mime": self.mime,
            "ext": self.ext,
            "is_hls": self.is_hls,
            "requires_job": bool(self.is_hls or self.ytdlp_format or self.audio_url),
            "direct_ok": self.direct_ok,
            "size": self.size,
            "size_estimated": self.size_estimated,
            "width": self.width,
            "height": self.height,
            "duration": round(self.duration, 1) if self.duration is not None else None,
            "poster": self.poster,
            "source": self.source,
            "filename": self.filename,
            "label": self.label,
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
    audios: list[MediaItem]
    images: list[MediaItem]
    files: list[MediaItem]
    warnings: list[str] = field(default_factory=list)
    novel_hint: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_url": self.page_url,
            "page_title": self.page_title,
            "elapsed_ms": self.elapsed_ms,
            "videos": [v.to_dict() for v in self.videos],
            "audios": [a.to_dict() for a in self.audios],
            "images": [i.to_dict() for i in self.images],
            "files": [f.to_dict() for f in self.files],
            "warnings": self.warnings,
            "novel_hint": self.novel_hint,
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


def _normalize_public_share_url(url: str) -> str:
    """Convert well-known public share links (e.g., Dropbox dl=0) into direct download links."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host.endswith("dropbox.com") and "dl=0" in parsed.query:
        return url.replace("dl=0", "dl=1", 1)
    return url


def _extract_cd_filename(content_disposition: str) -> str | None:
    if not content_disposition:
        return None
    m_star = CD_FILENAME_STAR_RE.search(content_disposition)
    if m_star:
        return unquote(m_star.group(1)).strip()
    m = CD_FILENAME_RE.search(content_disposition)
    if m:
        return m.group(1).strip()
    return None


def _guess_extension(url: str, mime: str, kind: str, is_hls: bool) -> str:
    if is_hls:
        return "mp4"
    if kind == "audio" and DASH_AUDIO_PATH_RE.search(urlparse(url).path):
        return "m4a"
    path_ext = Path(urlparse(url).path).suffix.lower().lstrip(".")
    if kind == "video" and f".{path_ext}" in VIDEO_EXTENSIONS:
        return path_ext
    if kind == "audio" and f".{path_ext}" in AUDIO_EXTENSIONS:
        return path_ext
    if kind == "image" and f".{path_ext}" in IMAGE_EXTENSIONS:
        return "jpg" if path_ext == "jpeg" else path_ext
    if kind == "file" and f".{path_ext}" in FILE_EXTENSIONS:
        return path_ext

    mime_main = mime.split(";")[0].strip().lower()
    mime_map = {
        "video/mp4": "mp4",
        "video/webm": "webm",
        "video/quicktime": "mov",
        "audio/mpeg": "mp3",
        "audio/mp4": "m4a",
        "audio/x-m4a": "m4a",
        "audio/aac": "aac",
        "audio/ogg": "ogg",
        "audio/wav": "wav",
        "audio/flac": "flac",
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/webp": "webp",
        "image/gif": "gif",
        "image/avif": "avif",
        "application/pdf": "pdf",
        "application/zip": "zip",
        "application/x-zip-compressed": "zip",
        "application/x-rar-compressed": "rar",
        "application/vnd.rar": "rar",
        "application/x-7z-compressed": "7z",
        "application/gzip": "gz",
        "application/epub+zip": "epub",
        "application/msword": "doc",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
        "application/vnd.ms-excel": "xls",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
        "application/vnd.ms-powerpoint": "ppt",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    }
    defaults = {"video": "mp4", "audio": "mp3", "image": "jpg", "file": "bin"}
    return mime_map.get(mime_main, defaults.get(kind, "bin"))


def _build_filename(
    page_title: str, kind: str, ext: str, index: int, *, preferred_name: str | None = None
) -> str:
    if preferred_name:
        clean_pref = re.sub(r'[\\/:*?"<>|\r\n]+', "_", preferred_name).strip("._ ")
        if clean_pref:
            if "." not in clean_pref and ext:
                return f"{clean_pref}.{ext}"
            return clean_pref[:96]
    safe_title = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", page_title).strip("_")[:36]
    prefix = safe_title or kind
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


def _classify_response(
    url: str, content_type: str, content_disposition: str = ""
) -> tuple[str, bool] | None:
    """Classify response as (kind, is_hls) where kind in video/audio/image/file, or None."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return None

    path_lower = parsed.path.lower()
    suffix = Path(path_lower).suffix
    mime = content_type.split(";")[0].strip().lower()

    if suffix in SEGMENT_EXTENSIONS or suffix in IGNORED_ASSET_EXTENSIONS:
        return None
    if any(mime.startswith(bad) for bad in IGNORED_ASSET_MIME_PREFIXES):
        return None
    if any(mime.startswith(bad) for bad in NON_MEDIA_MIME_PREFIXES):
        return None
    if IGNORED_SEO_TXT_RE.search(path_lower):
        return None
    if IGNORED_MEDIA_PROBE_RE.search(url):
        return None
    if IGNORED_TRACKING_PATH_RE.search(path_lower) and "attachment" not in content_disposition.lower():
        return None

    if DASH_AUDIO_PATH_RE.search(path_lower):
        return ("audio", False)

    if any(t in mime for t in HLS_CONTENT_TYPES) or path_lower.endswith(".m3u8"):
        return ("video", True)

    if mime.startswith("video/") or suffix in VIDEO_EXTENSIONS:
        if mime == "video/mp2t":
            return None
        return ("video", False)

    if mime.startswith("audio/") or suffix in AUDIO_EXTENSIONS:
        return ("audio", False)

    if any(mime.startswith(p) for p in FILE_MIME_PREFIXES) or suffix in FILE_EXTENSIONS:
        return ("file", False)

    if "attachment" in content_disposition.lower():
        if not any(mime.startswith(bad) for bad in NON_MEDIA_MIME_PREFIXES):
            return ("file", False)

    if any(bad in mime for bad in IGNORED_IMAGE_MIME):
        return None
    if "favicon" in path_lower or suffix == ".ico":
        return None

    if mime.startswith("image/") or suffix in IMAGE_EXTENSIONS:
        return ("image", False)

    return None


def _extract_dash_group_key(url: str) -> str:
    """Extract session/request correlation token (`l=...`) from Douyin DASH URLs when present."""
    qs = parse_qs(urlparse(url).query)
    vals = qs.get("l")
    return vals[0].strip() if vals and vals[0] else ""


def _pair_dash_tracks(
    raw_videos: list[tuple[dict[str, Any], dict[str, str]]],
    raw_audios: list[tuple[dict[str, Any], dict[str, str]]],
) -> None:
    """
    Pair split DASH video-only tracks (`/media-video-*`) with matching DASH audio-only tracks
    (`/media-audio-*`) so the backend can losslessly mux them into a complete MP4 with sound.
    """
    dash_audios = [
        (meta, headers)
        for meta, headers in raw_audios
        if DASH_AUDIO_PATH_RE.search(urlparse(meta["url"]).path)
    ]
    if not dash_audios:
        return

    by_group: dict[str, list[dict[str, Any]]] = {}
    for a_meta, _ in dash_audios:
        gkey = _extract_dash_group_key(a_meta["url"])
        if gkey:
            by_group.setdefault(gkey, []).append(a_meta)

    largest_audio = max(dash_audios, key=lambda pair: pair[0].get("size") or 0)[0]

    for v_meta, _ in raw_videos:
        if v_meta.get("is_hls") or v_meta.get("audio_url"):
            continue
        if not DASH_VIDEO_PATH_RE.search(urlparse(v_meta["url"]).path):
            continue
        gkey = _extract_dash_group_key(v_meta["url"])
        candidates = by_group.get(gkey) if gkey else None
        matched_audio = (
            max(candidates, key=lambda m: m.get("size") or 0)
            if candidates
            else largest_audio
        )
        v_meta["audio_url"] = matched_audio["url"]
        v_meta["direct_ok"] = False
        if not v_meta.get("label"):
            v_meta["label"] = "音画合成 MP4"
        if v_meta.get("size") and matched_audio.get("size"):
            v_meta["size"] = int(v_meta["size"]) + int(matched_audio["size"])


def _build_douyin_warning(page_url: str, *, mobile_mode: bool) -> str | None:
    host = (urlparse(page_url).hostname or "").lower()
    if not DOUYIN_HOST_RE.search(host):
        return None
    if mobile_mode:
        return (
            "抖音分享页在「模拟手机页面」下不返回视频流，请取消勾选「模拟手机页面」后重试；"
            "若云端仍受风控拦截，请在「高级：自定义 Cookie」填入浏览器已访问抖音的 Cookie，或使用本机桌面版 SaveFlow。"
        )
    return (
        "抖音网页端触发了风控验证或海外机房受限，未返回正片视频流。"
        "请在「高级：自定义 Cookie」填入浏览器已访问抖音的 Cookie 后重试，或直接使用本机 Windows 桌面版 SaveFlow。"
    )


def _parse_hls_metadata(text: str) -> tuple[int | None, int | None, float | None, int | None]:
    max_w: int | None = None
    max_h: int | None = None
    for w_str, h_str in HLS_RESOLUTION_RE.findall(text):
        w, h = int(w_str), int(h_str)
        if max_w is None or (w * h > max_w * (max_h or 0)):
            max_w, max_h = w, h

    bandwidths = [int(b) for b in HLS_BANDWIDTH_RE.findall(text) if int(b) > 0]
    max_bw = max(bandwidths) if bandwidths else None

    durations = [float(d) for d in HLS_EXTINF_RE.findall(text)]
    total_duration = sum(durations) if durations else None
    return max_w, max_h, total_duration, max_bw


def _parse_cookie_string(raw_cookie: str, target_url: str) -> list[dict[str, Any]]:
    """Parse standard HTTP Cookie header ('k=v; k2=v2') for Playwright context injection."""
    parsed = urlparse(target_url)
    if not parsed.hostname:
        return []
    cookies: list[dict[str, Any]] = []
    origin = f"{parsed.scheme}://{parsed.netloc}"
    for part in raw_cookie.split(";"):
        if "=" not in part:
            continue
        name, val = part.split("=", 1)
        name = name.strip()
        val = val.strip()
        if name:
            cookies.append({"name": name, "value": val, "url": origin})
    return cookies


def _filter_forward_headers(
    raw_headers: dict[str, str],
    fallback_referer: str,
    ua: str,
    custom_cookie: str | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    for k, v in raw_headers.items():
        lk = k.lower()
        if lk in FORWARD_HEADER_ALLOWLIST and v:
            headers[k] = v
    if not any(k.lower() == "referer" for k in headers) and fallback_referer:
        headers["Referer"] = fallback_referer
    if not any(k.lower() == "user-agent" for k in headers):
        headers["User-Agent"] = ua
    if custom_cookie and not any(k.lower() == "cookie" for k in headers):
        headers["Cookie"] = custom_cookie
    return headers


DOM_EXTRACT_JS = r"""
() => {
  const FILE_EXTS = [
    '.pdf', '.zip', '.rar', '.7z', '.tar', '.gz', '.tgz', '.bz2', '.xz',
    '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx',
    '.epub', '.mobi', '.azw3', '.azw', '.fb2', '.umd', '.chm', '.djvu', '.rtf',
    '.csv', '.txt', '.torrent', '.apk', '.dmg', '.exe', '.msi', '.iso'
  ];
  const AUDIO_EXTS = ['.mp3', '.m4a', '.aac', '.ogg', '.opus', '.wav', '.flac', '.wma'];
  const ASSET_EXTS = ['.ttf', '.otf', '.woff', '.woff2', '.eot', '.css', '.js', '.mjs', '.map', '.wasm', '.ico', '.svg'];
  const DL_PATH_RE = /\/(?:dl|download|downloads|getfile|attachment)\b/i;
  const DL_HINT_RE = /(?:download|dlbutton|adddownloadedbook|下载)/i;

  const toAbs = (raw) => {
    if (!raw || typeof raw !== 'string') return null;
    const trimmed = raw.trim();
    if (!trimmed || trimmed.startsWith('data:') || trimmed.startsWith('blob:') || trimmed.startsWith('javascript:') || trimmed.startsWith('#')) {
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

  const pathnameOf = (u) => {
    try { return new URL(u).pathname.toLowerCase(); } catch { return ''; }
  };

  const videos = [];
  const audios = [];
  const images = [];
  const files = [];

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

  for (const a of document.querySelectorAll('audio')) {
    const urls = [a.currentSrc, a.src, ...Array.from(a.querySelectorAll('source')).map(s => s.src)];
    for (const raw of urls) {
      const abs = toAbs(raw);
      if (abs) {
        audios.push({
          url: abs,
          duration: Number.isFinite(a.duration) && a.duration > 0 ? a.duration : null,
        });
      }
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

  for (const link of document.querySelectorAll('a[href]')) {
    const rawHref = (link.getAttribute('href') || '').trim();
    if (/^magnet:\?xt=/i.test(rawHref)) {
      const mName = (link.textContent || '').trim().slice(0, 80);
      files.push({ url: rawHref, name: mName || null, isMagnet: true });
      continue;
    }
    const abs = toAbs(rawHref);
    if (!abs) continue;
    const p = pathnameOf(abs);
    if (ASSET_EXTS.some(ext => p.endsWith(ext))) continue;
    const hasDownloadAttr = link.hasAttribute('download');
    const dlName = (link.getAttribute('download') || link.textContent || '').trim().slice(0, 80);
    const cls = typeof link.className === 'string' ? link.className : '';

    if (AUDIO_EXTS.some(ext => p.endsWith(ext))) {
      audios.push({ url: abs, duration: null, name: dlName || null });
    } else if (FILE_EXTS.some(ext => p.endsWith(ext)) || hasDownloadAttr) {
      files.push({ url: abs, name: dlName || null });
    } else if (DL_PATH_RE.test(p) || (DL_HINT_RE.test(cls) && dlName)) {
      files.push({ url: abs, name: dlName || null, requireFileVerify: true });
    }
  }

  for (const el of document.querySelectorAll('embed[src], object[data], iframe[src]')) {
    const raw = el.getAttribute('src') || el.getAttribute('data');
    const abs = toAbs(raw);
    if (!abs) continue;
    const p = pathnameOf(abs);
    const typeAttr = (el.getAttribute('type') || '').toLowerCase();
    if (FILE_EXTS.some(ext => p.endsWith(ext)) || typeAttr === 'application/pdf') {
      files.push({ url: abs, name: null });
    }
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

  return { videos, audios, images, files };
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
            launch_args = [
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
                "--autoplay-policy=no-user-gesture-required",
            ]
            # Try Playwright's bundled Chromium first; fall back to system Edge/Chrome on portable Windows builds.
            candidates: list[str | None] = [None, "msedge", "chrome"]
            last_exc: Exception | None = None
            for channel in candidates:
                try:
                    kwargs: dict[str, Any] = {"headless": True, "args": launch_args}
                    if channel:
                        kwargs["channel"] = channel
                    self._browser = await self._playwright.chromium.launch(**kwargs)
                    logger.info("Playwright browser launched (channel=%s)", channel or "bundled")
                    return self._browser
                except Exception as exc:
                    last_exc = exc
                    continue
            raise RuntimeError(
                f"无法启动浏览器内核（请确认系统已安装 Microsoft Edge 或 Chrome）: {last_exc}"
            )

    async def shutdown(self) -> None:
        async with self._browser_lock:
            if self._browser:
                await self._browser.close()
                self._browser = None
            if self._playwright:
                await self._playwright.stop()
                self._playwright = None

    async def _create_guarded_context(
        self,
        url: str,
        *,
        mobile_mode: bool,
        custom_cookie: str | None,
        block_heavy_assets: bool = False,
    ):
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
        if custom_cookie:
            cookie_objs = _parse_cookie_string(custom_cookie, url)
            if cookie_objs:
                await context.add_cookies(cookie_objs)

        host_decision_cache: dict[str, bool] = {}

        async def ssrf_route_guard(route: Route) -> None:
            req_url = route.request.url
            parsed = urlparse(req_url)
            scheme = parsed.scheme.lower()
            if scheme in {"data", "blob", "about"}:
                await route.continue_()
                return
            if block_heavy_assets:
                if route.request.resource_type == "font":
                    await route.abort("blockedbyclient")
                    return
                # Do not let Chromium download megabytes of HLS/DASH segments while sniffing;
                # we only need the .m3u8 playlist URL and headers.
                if parsed.path.lower().endswith((".ts", ".m4s")):
                    await route.abort("blockedbyclient")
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
        return context, ua

    async def _probe_direct_url(
        self, url: str, *, ua: str, custom_cookie: str | None, started: float
    ) -> tuple[SniffResult | None, str, str | None]:
        """
        Fast-path when user directly pastes a downloadable file/media URL (PDF/ZIP/MP4/MP3/M3U8),
        while also expanding HTTP 301/302 short-links (e.g. b23.tv, v.douyin.com, t.co) safely
        and opportunistically returning up to 512 KB of static HTML so pages with inline/DPlayer
        video URLs can skip launching Chromium entirely.
        """
        req_headers = {"User-Agent": ua, "Range": "bytes=0-1023"}
        if custom_cookie:
            req_headers["Cookie"] = custom_cookie

        timeout = httpx.Timeout(connect=2.0, read=2.5, write=2.0, pool=2.0)
        current_url = url
        try:
            async with httpx.AsyncClient(
                timeout=timeout, follow_redirects=False, verify=False
            ) as client:
                for _ in range(5):
                    await validate_public_url(
                        current_url, allow_private=self._settings.allow_private_urls
                    )
                    req = client.build_request("GET", current_url, headers=req_headers)
                    resp = await client.send(req, stream=True)
                    if resp.status_code in {301, 302, 303, 307, 308}:
                        location = resp.headers.get("location")
                        await resp.aclose()
                        if not location:
                            return None, current_url, None
                        current_url = urljoin(current_url, location)
                        continue
                    try:
                        if resp.status_code >= 400:
                            return None, current_url, None
                        ct = resp.headers.get("content-type", "")
                        cd = resp.headers.get("content-disposition", "")
                        classified = _classify_response(current_url, ct, cd)
                        if not classified:
                            html_text: str | None = None
                            if resp.status_code == 200 and "text/html" in ct.lower():
                                chunks: list[bytes] = []
                                total_read = 0
                                async for chunk in resp.aiter_bytes(32768):
                                    chunks.append(chunk)
                                    total_read += len(chunk)
                                    if total_read >= 512 * 1024:
                                        break
                                raw_html = b"".join(chunks)
                                html_text = raw_html.decode("utf-8", errors="ignore")
                            return None, current_url, html_text

                        kind, is_hls = classified
                        lower_headers = {k.lower(): v for k, v in resp.headers.items()}
                        size = _parse_content_size(lower_headers)
                        ext = _guess_extension(current_url, ct, kind, is_hls)
                        cd_name = _extract_cd_filename(cd)
                        url_basename = unquote(Path(urlparse(current_url).path).name)
                        preferred = cd_name or (url_basename if "." in url_basename else None)

                        width = height = None
                        duration = None
                        size_estimated = False
                        if is_hls:
                            size = None
                            body = await resp.aread()
                            text = body[:65536].decode("utf-8", errors="ignore")
                            if "#EXTM3U" in text:
                                width, height, duration, bw = _parse_hls_metadata(text)
                                if bw and duration:
                                    size = int((bw / 8.0) * duration)
                                    size_estimated = True

                        store_headers = {"User-Agent": ua}
                        if custom_cookie:
                            store_headers["Cookie"] = custom_cookie

                        item = MediaItem(
                            id=secrets.token_urlsafe(12),
                            kind=kind,
                            url=current_url,
                            mime=ct.split(";")[0].strip() or f"{kind}/{ext}",
                            ext=ext,
                            is_hls=is_hls,
                            size=size,
                            size_estimated=size_estimated,
                            width=width,
                            height=height,
                            duration=duration,
                            source="direct",
                            filename=_build_filename(
                                urlparse(current_url).netloc, kind, ext, 1, preferred_name=preferred
                            ),
                            label="直链资源",
                            direct_ok=bool(not is_hls and not custom_cookie),
                        )
                        self._store.register(item, store_headers)
                        elapsed_ms = int((time.perf_counter() - started) * 1000)
                        return (
                            SniffResult(
                                page_url=current_url,
                                page_title=item.filename,
                                elapsed_ms=elapsed_ms,
                                videos=[item] if kind == "video" else [],
                                audios=[item] if kind == "audio" else [],
                                images=[item] if kind == "image" else [],
                                files=[item] if kind == "file" else [],
                            ),
                            current_url,
                            None,
                        )
                    finally:
                        await resp.aclose()
        except Exception:
            return None, current_url, None
        return None, current_url, None

    async def _try_static_html_sniff(
        self,
        page_url: str,
        html_text: str,
        *,
        ua: str,
        custom_cookie: str | None,
        started: float,
    ) -> SniffResult | None:
        """
        Zero-browser fast-path for static CMS/DPlayer pages whose playable .m3u8/.mp4 URL
        is already embedded in the initial HTML and has no <iframe> sub-documents.
        Only returns early when at least 1 video candidate passes live HTTP verification.
        """
        if not html_text or len(html_text) < 120:
            return None
        if re.search(r"<iframe\b", html_text, re.I):
            return None

        title_m = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.I | re.S)
        page_title = html_lib.unescape(re.sub(r"\s+", " ", title_m.group(1))).strip() if title_m else ""
        if any(hint in page_title.lower() for hint in ANTIBOT_TITLE_HINTS):
            return None

        unescaped = html_lib.unescape(html_text).replace("\\/", "/")
        default_headers: dict[str, str] = {"Referer": page_url, "User-Agent": ua}
        if custom_cookie:
            default_headers["Cookie"] = custom_cookie

        video_urls: list[str] = []
        seen_v: set[str] = set()

        def _add_video(raw: str) -> None:
            abs_u = urljoin(page_url, raw.strip())
            if not abs_u.startswith(("http://", "https://")) or abs_u in seen_v:
                return
            host = (urlparse(abs_u).hostname or "").lower()
            if host in PLACEHOLDER_HOSTS or host.endswith(".example.com"):
                return
            if IGNORED_MEDIA_PROBE_RE.search(abs_u):
                return
            seen_v.add(abs_u)
            video_urls.append(abs_u)

        for m in INLINE_MEDIA_REGEX.finditer(unescaped):
            _add_video(m.group("url"))
        for m in re.finditer(r"<(?:video|source)\b[^>]*\bsrc=[\"']([^\"']+)[\"']", unescaped, re.I):
            _add_video(m.group(1))

        if not video_urls:
            return None

        raw_videos: list[tuple[dict[str, Any], dict[str, str]]] = []
        for v_url in video_urls[:MAX_PROBES_PER_KIND]:
            is_hls = ".m3u8" in urlparse(v_url).path.lower()
            ext = _guess_extension(v_url, "", "video", is_hls)
            raw_videos.append(
                (
                    {
                        "kind": "video",
                        "url": v_url,
                        "mime": "application/vnd.apple.mpegurl" if is_hls else f"video/{ext}",
                        "ext": ext,
                        "is_hls": is_hls,
                        "size": None,
                        "width": None,
                        "height": None,
                        "duration": None,
                        "bandwidth_bps": None,
                        "poster": None,
                        "source": "script",
                        "preferred_name": None,
                    },
                    default_headers,
                )
            )

        raw_videos = await self._verify_unconfirmed(raw_videos, kind="video")
        if not raw_videos:
            return None

        # Propagate duration & estimate HLS byte size if BANDWIDTH + duration present.
        hls_durations = [m["duration"] for m, _ in raw_videos if m.get("is_hls") and m.get("duration")]
        if hls_durations:
            fallback_dur = max(hls_durations)
            for m, _ in raw_videos:
                if m.get("is_hls") and not m.get("duration"):
                    m["duration"] = fallback_dur
        for m, _ in raw_videos:
            if m.get("is_hls") and not m.get("size"):
                bw = m.get("bandwidth_bps")
                dur = m.get("duration")
                if bw and dur:
                    m["size"] = int((bw / 8.0) * dur)
                    m["size_estimated"] = True

        if not custom_cookie:
            await self._probe_direct_ok(raw_videos, ua=ua)

        # Extract static images & magnet links from the same HTML without launching Chromium.
        img_urls: list[str] = []
        seen_img: set[str] = set()
        for m in re.finditer(
            r"<img\b[^>]*\b(?:data-src|data-original|data-lazy-src|src)=[\"']([^\"']+)[\"']",
            unescaped,
            re.I,
        ):
            abs_i = urljoin(page_url, m.group(1).strip())
            if not abs_i.startswith(("http://", "https://")) or abs_i in seen_img:
                continue
            p_low = urlparse(abs_i).path.lower()
            if "favicon" in p_low or p_low.endswith((".svg", ".ico")):
                continue
            seen_img.add(abs_i)
            img_urls.append(abs_i)
            if len(img_urls) >= 120:
                break

        # Validate image hosts concurrently.
        img_host_samples: dict[str, str] = {}
        for iu in img_urls:
            pu = urlparse(iu)
            hk = f"{pu.scheme.lower()}://{pu.netloc.lower()}"
            if hk not in img_host_samples:
                img_host_samples[hk] = iu
        img_host_ok: dict[str, bool] = {}

        async def _chk_img_host(hk: str, sample: str) -> None:
            try:
                await validate_public_url(sample, allow_private=self._settings.allow_private_urls)
                img_host_ok[hk] = True
            except SSRFBlockedError:
                img_host_ok[hk] = False

        if img_host_samples:
            await asyncio.gather(*(_chk_img_host(hk, su) for hk, su in img_host_samples.items()))

        videos: list[MediaItem] = []
        for idx, (meta, headers) in enumerate(raw_videos, 1):
            item = MediaItem(
                id=secrets.token_urlsafe(12),
                kind="video",
                url=meta["url"],
                mime=meta["mime"],
                ext=meta["ext"],
                is_hls=meta["is_hls"],
                size=meta["size"],
                size_estimated=bool(meta.get("size_estimated", False)),
                width=meta["width"],
                height=meta["height"],
                duration=meta["duration"],
                poster=meta["poster"],
                source="static",
                filename=_build_filename(
                    page_title, "video", meta["ext"], idx, preferred_name=meta.get("preferred_name")
                ),
                direct_ok=bool(meta.get("direct_ok", False)),
            )
            self._store.register(item, headers)
            videos.append(item)

        images: list[MediaItem] = []
        for idx, iu in enumerate(img_urls, 1):
            pu = urlparse(iu)
            if not img_host_ok.get(f"{pu.scheme.lower()}://{pu.netloc.lower()}", False):
                continue
            ext = _guess_extension(iu, "", "image", False)
            item = MediaItem(
                id=secrets.token_urlsafe(12),
                kind="image",
                url=iu,
                mime=f"image/{'jpeg' if ext == 'jpg' else ext}",
                ext=ext,
                source="static",
                filename=_build_filename(page_title, "image", ext, idx),
            )
            self._store.register(item, default_headers)
            images.append(item)

        files: list[MediaItem] = []
        seen_mag: set[str] = set()
        for m in MAGNET_RE.finditer(html_text):
            mag_url = m.group(0).replace("&amp;", "&")
            if mag_url in seen_mag:
                continue
            seen_mag.add(mag_url)
            dn_match = re.search(r"[?&]dn=([^&]+)", mag_url)
            dn_name = unquote(dn_match.group(1)).replace("+", " ") if dn_match else "磁力链接"
            item = MediaItem(
                id=secrets.token_urlsafe(12),
                kind="file",
                url=mag_url,
                mime="text/plain",
                ext="magnet",
                source="magnet",
                filename=dn_name[:80],
                label="磁力链接",
                direct_ok=True,
            )
            self._store.register(item, {})
            files.append(item)

        warnings: list[str] = []
        if len(video_urls) > MAX_PROBES_PER_KIND:
            warnings.append(
                f"页面检测到 {len(video_urls)} 个视频候选，已优先校验前 {MAX_PROBES_PER_KIND} 个"
            )
        novel_hint = detect_novel_hint(html_text, page_url)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return SniffResult(
            page_url=page_url,
            page_title=page_title or urlparse(page_url).netloc,
            elapsed_ms=elapsed_ms,
            videos=videos,
            audios=[],
            images=images,
            files=files,
            warnings=warnings,
            novel_hint=novel_hint,
        )

    async def sniff(
        self,
        url: str,
        *,
        mobile_mode: bool = False,
        custom_cookie: str | None = None,
        force_browser: bool = False,
    ) -> SniffResult:
        started = time.perf_counter()
        normalized_input = _normalize_public_share_url(url.strip())
        validated_url = await validate_public_url(
            normalized_input, allow_private=self._settings.allow_private_urls
        )
        ua = MOBILE_UA if mobile_mode else DESKTOP_UA
        clean_cookie = (custom_cookie or "").strip() or None

        # 1. Direct downloadable file / media link fast-path + SSRF-safe short-link expansion.
        direct, resolved_url, static_html = await self._probe_direct_url(
            validated_url, ua=ua, custom_cookie=clean_cookie, started=started
        )
        if direct is not None:
            return direct

        # 2. Dedicated platform fast-path via yt-dlp (non-generic extractors on resolved URL).
        # A media-less yt-dlp result only carries failure hints (e.g. X login required); keep sniffing generically.
        ytdlp_hints: list[str] = []
        ytdlp_res = await probe_with_ytdlp(resolved_url, custom_cookie=clean_cookie)
        if ytdlp_res is not None:
            if ytdlp_res.videos or ytdlp_res.audios:
                return self._register_ytdlp_result(
                    ytdlp_res, ua=ua, custom_cookie=clean_cookie, started=started
                )
            ytdlp_hints.extend(ytdlp_res.warnings)

        # 2.5. Static HTML zero-browser fast-path for CMS/DPlayer pages with verified inline videos.
        if static_html and not force_browser:
            static_res = await self._try_static_html_sniff(
                resolved_url,
                static_html,
                ua=ua,
                custom_cookie=clean_cookie,
                started=started,
            )
            if static_res is not None:
                return static_res

        # 3. Universal Playwright deep sniffer for niche / general websites.
        async with self._semaphore:
            pw_res = await self._sniff_isolated(
                resolved_url,
                mobile_mode=mobile_mode,
                custom_cookie=clean_cookie,
                started=started,
            )

        # 4. If Playwright followed a JS/meta redirect to a dedicated platform URL and found no video, retry yt-dlp.
        if not pw_res.videos and pw_res.page_url and pw_res.page_url != resolved_url:
            ytdlp_fallback = await probe_with_ytdlp(pw_res.page_url, custom_cookie=clean_cookie)
            if ytdlp_fallback is not None:
                if ytdlp_fallback.videos or ytdlp_fallback.audios:
                    return self._register_ytdlp_result(
                        ytdlp_fallback, ua=ua, custom_cookie=clean_cookie, started=started
                    )
                ytdlp_hints.extend(ytdlp_fallback.warnings)
        if not pw_res.videos:
            for hint in ytdlp_hints:
                if hint not in pw_res.warnings:
                    pw_res.warnings.append(hint)
        return pw_res

    def _register_ytdlp_result(
        self,
        res,
        *,
        ua: str,
        custom_cookie: str | None,
        started: float,
    ) -> SniffResult:
        headers: dict[str, str] = {"Referer": res.page_url, "User-Agent": ua}
        if custom_cookie:
            headers["Cookie"] = custom_cookie

        videos: list[MediaItem] = []
        audios: list[MediaItem] = []
        images: list[MediaItem] = []

        for idx, v in enumerate(res.videos, 1):
            suffix = f"_{v.height}p" if v.height else f"_{idx}"
            item = MediaItem(
                id=secrets.token_urlsafe(12),
                kind="video",
                url=v.url,
                mime=v.mime,
                ext=v.ext,
                is_hls=False,
                size=v.size,
                size_estimated=v.size_estimated,
                width=v.width,
                height=v.height,
                duration=v.duration,
                poster=v.poster,
                source="ytdlp",
                filename=_build_filename(f"{res.title}{suffix}", "video", v.ext, idx),
                label=v.label,
                ytdlp_format=v.ytdlp_format,
                page_url=v.page_url,
            )
            self._store.register(item, headers)
            videos.append(item)

        for idx, a in enumerate(res.audios, 1):
            item = MediaItem(
                id=secrets.token_urlsafe(12),
                kind="audio",
                url=a.url,
                mime="audio/mpeg" if a.ext == "mp3" else a.mime,
                ext=a.ext,
                size=a.size,
                size_estimated=a.size_estimated,
                duration=a.duration,
                source="ytdlp",
                filename=_build_filename(res.title, "audio", a.ext, idx),
                label=a.label,
                ytdlp_format=a.ytdlp_format,
                page_url=a.page_url,
            )
            self._store.register(item, headers)
            audios.append(item)

        for idx, img in enumerate(res.images, 1):
            item = MediaItem(
                id=secrets.token_urlsafe(12),
                kind="image",
                url=img.url,
                mime=img.mime,
                ext=img.ext,
                source="ytdlp",
                filename=_build_filename(res.title, "image", img.ext, idx),
                label=img.label,
                page_url=img.page_url,
            )
            self._store.register(item, headers)
            images.append(item)

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return SniffResult(
            page_url=res.page_url,
            page_title=res.title or urlparse(res.page_url).netloc,
            elapsed_ms=elapsed_ms,
            videos=videos,
            audios=audios,
            images=images,
            files=[],
            warnings=list(res.warnings),
        )

    async def capture_screenshot(
        self,
        url: str,
        *,
        mobile_mode: bool = False,
        custom_cookie: str | None = None,
    ) -> MediaItem:
        validated_url = await validate_public_url(
            url, allow_private=self._settings.allow_private_urls
        )
        clean_cookie = (custom_cookie or "").strip() or None

        async with self._semaphore:
            context, ua = await self._create_guarded_context(
                validated_url, mobile_mode=mobile_mode, custom_cookie=clean_cookie
            )
            try:
                page = await context.new_page()
                try:
                    await page.goto(
                        validated_url,
                        wait_until="domcontentloaded",
                        timeout=self._settings.sniff_timeout_ms,
                    )
                except Exception:
                    pass
                try:
                    await page.wait_for_load_state("networkidle", timeout=5000)
                except Exception:
                    pass

                # Scroll gently to load lazy images, capped so infinite feeds don't explode height.
                dims = await page.evaluate(
                    """async (maxH) => {
                        const step = Math.max(window.innerHeight, 600);
                        const limit = Math.min(document.body.scrollHeight || step, maxH);
                        for (let y = 0; y <= limit; y += step) {
                            window.scrollTo(0, y);
                            await new Promise(r => setTimeout(r, 180));
                        }
                        window.scrollTo(0, 0);
                        await new Promise(r => setTimeout(r, 250));
                        return {
                            width: Math.max(document.documentElement.clientWidth, window.innerWidth),
                            height: Math.min(Math.max(document.body.scrollHeight, window.innerHeight), maxH)
                        };
                    }""",
                    MAX_SCREENSHOT_HEIGHT,
                )

                title = ""
                try:
                    title = (await page.title()).strip()
                except Exception:
                    pass

                shot_id = secrets.token_urlsafe(12)
                shot_path = self._settings.temp_dir / f"shot_{shot_id}.jpg"
                clip_w = max(320, int(dims.get("width") or 1280))
                clip_h = max(320, min(int(dims.get("height") or 900), MAX_SCREENSHOT_HEIGHT))

                await page.screenshot(
                    path=str(shot_path),
                    type="jpeg",
                    quality=88,
                    clip={"x": 0, "y": 0, "width": clip_w, "height": clip_h},
                )
            finally:
                await context.close()

        size = shot_path.stat().st_size
        item = MediaItem(
            id=shot_id,
            kind="image",
            url=validated_url,
            mime="image/jpeg",
            ext="jpg",
            size=size,
            width=clip_w,
            height=clip_h,
            source="screenshot",
            filename=_build_filename(title or urlparse(validated_url).netloc, "screenshot", "jpg", 1),
            label="整页长截图",
            local_path=str(shot_path),
        )
        self._store.register(item, {"User-Agent": ua})
        return item

    async def fetch_rendered_html(
        self,
        url: str,
        *,
        custom_cookie: str | None = None,
    ) -> tuple[str, str]:
        """Render a webpage via Playwright as a clean fallback when bare HTTP receives 403/429."""
        validated_url = await validate_public_url(
            url, allow_private=self._settings.allow_private_urls
        )
        clean_cookie = (custom_cookie or "").strip() or None
        async with self._semaphore:
            context, _ = await self._create_guarded_context(
                validated_url, mobile_mode=False, custom_cookie=clean_cookie
            )
            try:
                page = await context.new_page()
                resp = None
                try:
                    resp = await page.goto(
                        validated_url,
                        wait_until="domcontentloaded",
                        timeout=self._settings.sniff_timeout_ms,
                    )
                except Exception:
                    pass
                try:
                    await page.wait_for_load_state("networkidle", timeout=4000)
                except Exception:
                    pass
                title = (await page.title() or "").strip()
                if any(hint in title.lower() for hint in ANTIBOT_TITLE_HINTS):
                    raise RuntimeError("目标网站启用了人机验证或登录拦截，无法直接抓取正文")
                if resp is not None and resp.status >= 400:
                    raise RuntimeError(f"源站返回 HTTP {resp.status}（可能需要登录 Cookie）")
                return page.url or validated_url, await page.content()
            finally:
                await context.close()

    async def _sniff_isolated(
        self,
        url: str,
        *,
        mobile_mode: bool,
        custom_cookie: str | None,
        started: float,
    ) -> SniffResult:
        context, ua = await self._create_guarded_context(
            url,
            mobile_mode=mobile_mode,
            custom_cookie=custom_cookie,
            block_heavy_assets=True,
        )

        # url -> (candidate_dict, headers)
        captured: dict[str, tuple[dict[str, Any], dict[str, str]]] = {}
        warnings: list[str] = []
        pending_tasks: set[asyncio.Task[Any]] = set()

        async def inspect_response(response: Response) -> None:
            try:
                if response.status not in range(200, 300) and response.status != 206:
                    return
                res_url = response.url
                resp_headers = response.headers
                content_type = resp_headers.get("content-type", "")
                content_disp = resp_headers.get("content-disposition", "")
                classified = _classify_response(res_url, content_type, content_disp)
                if not classified:
                    return

                kind, is_hls = classified
                size = _parse_content_size(resp_headers)
                if kind == "image" and size is not None and size < 2048:
                    return
                if kind == "audio" and size is not None and size < 4096:
                    return
                if kind == "file":
                    mime_main = content_type.split(";")[0].strip().lower()
                    path_ext = Path(urlparse(res_url).path.lower()).suffix
                    if (
                        mime_main == "application/octet-stream"
                        and path_ext not in FILE_EXTENSIONS
                        and "attachment" not in content_disp.lower()
                        and (size is None or size < 10240)
                    ):
                        return

                req_headers = response.request.headers
                fwd_headers = _filter_forward_headers(req_headers, url, ua, custom_cookie)

                width: int | None = None
                height: int | None = None
                duration: float | None = None
                bandwidth_bps: int | None = None
                if is_hls and (size is None or size < 512_000):
                    try:
                        text = await response.text()
                        if "#EXTM3U" in text:
                            width, height, duration, bandwidth_bps = _parse_hls_metadata(text)
                    except Exception:
                        pass

                ext = _guess_extension(res_url, content_type, kind, is_hls)
                cd_name = _extract_cd_filename(content_disp)
                # Never report .m3u8 playlist text length as video size.
                effective_size = None if is_hls else size
                existing = captured.get(res_url)
                if existing:
                    meta, _ = existing
                    meta["size"] = meta["size"] or effective_size
                    meta["width"] = meta["width"] or width
                    meta["height"] = meta["height"] or height
                    meta["duration"] = meta["duration"] or duration
                    meta["bandwidth_bps"] = meta.get("bandwidth_bps") or bandwidth_bps
                    meta["preferred_name"] = meta.get("preferred_name") or cd_name
                else:
                    captured[res_url] = (
                        {
                            "kind": kind,
                            "url": res_url,
                            "mime": content_type.split(";")[0].strip()
                            or ("application/vnd.apple.mpegurl" if is_hls else f"{kind}/{ext}"),
                            "ext": ext,
                            "is_hls": is_hls,
                            "size": effective_size,
                            "width": width,
                            "height": height,
                            "duration": duration,
                            "bandwidth_bps": bandwidth_bps,
                            "poster": None,
                            "source": "network",
                            "preferred_name": cd_name,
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
                    timeout=min(self._settings.sniff_timeout_ms, 15000),
                )
            except Exception as exc:
                warnings.append(f"页面加载未完全结束（已尝试提取已捕获资源）: {type(exc).__name__}")

            try:
                await page.wait_for_load_state("networkidle", timeout=1500)
            except Exception:
                pass

            try:
                await page.evaluate(
                    """async () => {
                        const step = Math.max(window.innerHeight, 900);
                        const maxScroll = Math.min(document.body.scrollHeight || 0, step * 3);
                        for (let y = 0; y <= maxScroll; y += step) {
                            window.scrollTo(0, y);
                            await new Promise(r => setTimeout(r, 80));
                        }
                        window.scrollTo(0, 0);
                    }"""
                )
            except Exception:
                pass

            for frame in page.frames:
                try:
                    await frame.evaluate(TRIGGER_PLAY_JS)
                except Exception:
                    continue

            # Dynamic early-exit wait: once a video stream is captured, allow 0.6s grace to collect
            # variant playlists / audio tracks, otherwise cap idle waiting at 1.6s.
            wait_start = time.monotonic()
            video_seen_at: float | None = None
            while True:
                now = time.monotonic()
                if any(m["kind"] == "video" for m, _ in captured.values()):
                    if video_seen_at is None:
                        video_seen_at = now
                    if now - video_seen_at >= 0.6:
                        break
                if now - wait_start >= 1.6:
                    break
                await asyncio.sleep(0.2)

            if pending_tasks:
                await asyncio.gather(*list(pending_tasks), return_exceptions=True)

            final_url = page.url or url
            try:
                page_title = (await page.title()).strip()
            except Exception:
                page_title = ""

            if any(hint in page_title.lower() for hint in ANTIBOT_TITLE_HINTS):
                warnings.append(
                    "目标网站启用了人机验证/反爬拦截（如 Cloudflare），自动嗅探无法绕过；如为自己已登录站点可尝试填入 Cookie。"
                )

            novel_hint: dict[str, Any] | None = None
            try:
                main_html = await page.content()
                novel_hint = detect_novel_hint(main_html, final_url)
            except Exception:
                novel_hint = None

            default_headers: dict[str, str] = {"Referer": final_url, "User-Agent": ua}
            if custom_cookie:
                default_headers["Cookie"] = custom_cookie

            for frame in page.frames:
                try:
                    dom_data = await frame.evaluate(DOM_EXTRACT_JS)
                except Exception:
                    continue

                frame_headers: dict[str, str] = {
                    "Referer": frame.url or final_url,
                    "User-Agent": ua,
                }
                if custom_cookie:
                    frame_headers["Cookie"] = custom_cookie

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
                                "preferred_name": None,
                            },
                            frame_headers,
                        )

                for aud in dom_data.get("audios", []):
                    a_url = aud.get("url")
                    if not a_url:
                        continue
                    ext = _guess_extension(a_url, "", "audio", False)
                    if a_url in captured:
                        meta, _ = captured[a_url]
                        meta["duration"] = meta["duration"] or aud.get("duration")
                    else:
                        captured[a_url] = (
                            {
                                "kind": "audio",
                                "url": a_url,
                                "mime": f"audio/{'mpeg' if ext == 'mp3' else ext}",
                                "ext": ext,
                                "is_hls": False,
                                "size": None,
                                "width": None,
                                "height": None,
                                "duration": aud.get("duration"),
                                "poster": None,
                                "source": "dom",
                                "preferred_name": aud.get("name"),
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
                                "preferred_name": None,
                            },
                            frame_headers,
                        )

                for f_item in dom_data.get("files", []):
                    f_url = f_item.get("url")
                    if not f_url or f_url in captured:
                        continue
                    if f_item.get("isMagnet") or f_url.lower().startswith("magnet:?"):
                        captured[f_url] = (
                            {
                                "kind": "file",
                                "url": f_url,
                                "mime": "text/plain",
                                "ext": "magnet",
                                "is_hls": False,
                                "size": None,
                                "width": None,
                                "height": None,
                                "duration": None,
                                "poster": None,
                                "source": "magnet",
                                "preferred_name": f_item.get("name") or "磁力链接",
                                "direct_ok": True,
                            },
                            {},
                        )
                        continue
                    if IGNORED_SEO_TXT_RE.search(urlparse(f_url).path.lower()):
                        continue
                    ext = _guess_extension(f_url, "", "file", False)
                    url_basename = unquote(Path(urlparse(f_url).path).name)
                    pref = f_item.get("name") or (url_basename if "." in url_basename else None)
                    captured[f_url] = (
                        {
                            "kind": "file",
                            "url": f_url,
                            "mime": "application/pdf" if ext == "pdf" else "application/octet-stream",
                            "ext": ext,
                            "is_hls": False,
                            "size": None,
                            "width": None,
                            "height": None,
                            "duration": None,
                            "poster": None,
                            "source": "dom",
                            "preferred_name": pref,
                            "require_file_verify": bool(f_item.get("requireFileVerify")),
                        },
                        frame_headers,
                    )

            # Scan page HTML for inline magnet links (text-only magnet URIs not wrapped in <a>).
            for frame in page.frames:
                try:
                    html_text = await frame.content()
                except Exception:
                    continue
                for m in MAGNET_RE.finditer(html_text):
                    mag_url = m.group(0).replace("&amp;", "&")
                    if mag_url in captured:
                        continue
                    dn_match = re.search(r"[?&]dn=([^&]+)", mag_url)
                    dn_name = unquote(dn_match.group(1)).replace("+", " ") if dn_match else "磁力链接"
                    captured[mag_url] = (
                        {
                            "kind": "file",
                            "url": mag_url,
                            "mime": "text/plain",
                            "ext": "magnet",
                            "is_hls": False,
                            "size": None,
                            "width": None,
                            "height": None,
                            "duration": None,
                            "poster": None,
                            "source": "magnet",
                            "preferred_name": dn_name[:80],
                            "direct_ok": True,
                        },
                        {},
                    )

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
                        if IGNORED_MEDIA_PROBE_RE.search(raw_url):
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
                                "preferred_name": None,
                            },
                            default_headers,
                        )
        finally:
            await context.close()

        raw_videos: list[tuple[dict[str, Any], dict[str, str]]] = []
        raw_audios: list[tuple[dict[str, Any], dict[str, str]]] = []
        raw_images: list[tuple[dict[str, Any], dict[str, str]]] = []
        raw_files: list[tuple[dict[str, Any], dict[str, str]]] = []

        # Deduplicate & parallelize SSRF host DNS validation across all captured URLs.
        unique_host_samples: dict[str, str] = {}
        for meta, _ in captured.values():
            if meta.get("source") == "magnet":
                continue
            parsed_u = urlparse(meta["url"])
            hkey = f"{parsed_u.scheme.lower()}://{parsed_u.netloc.lower()}"
            if hkey not in unique_host_samples:
                unique_host_samples[hkey] = meta["url"]

        host_allowed: dict[str, bool] = {}

        async def _check_host(hkey: str, sample_url: str) -> None:
            try:
                await validate_public_url(
                    sample_url, allow_private=self._settings.allow_private_urls
                )
                host_allowed[hkey] = True
            except SSRFBlockedError:
                host_allowed[hkey] = False

        if unique_host_samples:
            await asyncio.gather(
                *(_check_host(hk, su) for hk, su in unique_host_samples.items())
            )

        for meta, headers in captured.values():
            if meta.get("source") == "magnet":
                raw_files.append((meta, headers))
                continue
            parsed_u = urlparse(meta["url"])
            hkey = f"{parsed_u.scheme.lower()}://{parsed_u.netloc.lower()}"
            if not host_allowed.get(hkey, False):
                continue
            if meta["kind"] == "video":
                raw_videos.append((meta, headers))
            elif meta["kind"] == "audio":
                raw_audios.append((meta, headers))
            elif meta["kind"] == "file":
                raw_files.append((meta, headers))
            else:
                raw_images.append((meta, headers))

        # Verify unconfirmed video / audio / file candidates to drop dead/placeholder links and fetch real sizes.
        raw_videos, raw_audios, raw_files = await asyncio.gather(
            self._verify_unconfirmed(raw_videos, kind="video"),
            self._verify_unconfirmed(raw_audios, kind="audio"),
            self._verify_unconfirmed(raw_files, kind="file"),
        )

        # Propagate duration from HLS sub-playlists onto HLS master playlists so SSE shows accurate %.
        hls_durations = [
            m["duration"] for m, _ in raw_videos if m.get("is_hls") and m.get("duration")
        ]
        if hls_durations:
            fallback_dur = max(hls_durations)
            for m, _ in raw_videos:
                if m.get("is_hls") and not m.get("duration"):
                    m["duration"] = fallback_dur

        # Estimate HLS byte size when both BANDWIDTH (bps) and duration are known (never raw .m3u8 text bytes).
        for m, _ in raw_videos:
            if m.get("is_hls") and not m.get("size"):
                bw = m.get("bandwidth_bps")
                dur = m.get("duration")
                if bw and dur:
                    m["size"] = int((bw / 8.0) * dur)
                    m["size_estimated"] = True

        # Probe whether resources allow direct phone downloads without Referer/Cookie (0 server bandwidth!).
        if not custom_cookie:
            await self._probe_direct_ok(raw_videos + raw_audios + raw_files, ua=ua)

        # Pair split DASH video-only + audio-only tracks (e.g. Douyin PC web) for lossless muxing.
        _pair_dash_tracks(raw_videos, raw_audios)

        raw_videos.sort(
            key=lambda pair: (
                1 if pair[0]["source"] == "network" else 0,
                (pair[0]["width"] or 0) * (pair[0]["height"] or 0),
                pair[0]["size"] or 0,
            ),
            reverse=True,
        )
        raw_audios.sort(
            key=lambda pair: (1 if pair[0]["source"] == "network" else 0, pair[0]["size"] or 0),
            reverse=True,
        )
        raw_images.sort(
            key=lambda pair: (
                (pair[0]["width"] or 0) * (pair[0]["height"] or 0),
                pair[0]["size"] or 0,
            ),
            reverse=True,
        )
        raw_files.sort(key=lambda pair: pair[0]["size"] or 0, reverse=True)

        videos: list[MediaItem] = []
        audios: list[MediaItem] = []
        images: list[MediaItem] = []
        files: list[MediaItem] = []

        for idx, (meta, headers) in enumerate(raw_videos, 1):
            item = MediaItem(
                id=secrets.token_urlsafe(12),
                kind="video",
                url=meta["url"],
                mime=meta["mime"],
                ext=meta["ext"],
                is_hls=meta["is_hls"],
                size=meta["size"],
                size_estimated=bool(meta.get("size_estimated", False)),
                width=meta["width"],
                height=meta["height"],
                duration=meta["duration"],
                poster=meta["poster"],
                source=meta["source"],
                filename=_build_filename(
                    page_title, "video", meta["ext"], idx, preferred_name=meta.get("preferred_name")
                ),
                label=meta.get("label"),
                audio_url=meta.get("audio_url"),
                direct_ok=bool(meta.get("direct_ok", False)),
            )
            self._store.register(item, headers)
            videos.append(item)

        for idx, (meta, headers) in enumerate(raw_audios, 1):
            item = MediaItem(
                id=secrets.token_urlsafe(12),
                kind="audio",
                url=meta["url"],
                mime=meta["mime"],
                ext=meta["ext"],
                size=meta["size"],
                duration=meta["duration"],
                source=meta["source"],
                filename=_build_filename(
                    page_title, "audio", meta["ext"], idx, preferred_name=meta.get("preferred_name")
                ),
                direct_ok=bool(meta.get("direct_ok", False)),
            )
            self._store.register(item, headers)
            audios.append(item)

        for idx, (meta, headers) in enumerate(raw_images, 1):
            item = MediaItem(
                id=secrets.token_urlsafe(12),
                kind="image",
                url=meta["url"],
                mime=meta["mime"],
                ext=meta["ext"],
                size=meta["size"],
                width=meta["width"],
                height=meta["height"],
                source=meta["source"],
                filename=_build_filename(page_title, "image", meta["ext"], idx),
            )
            self._store.register(item, headers)
            images.append(item)

        for idx, (meta, headers) in enumerate(raw_files, 1):
            is_magnet = meta.get("source") == "magnet"
            url_basename = "" if is_magnet else unquote(Path(urlparse(meta["url"]).path).name)
            pref = meta.get("preferred_name") or (url_basename if "." in url_basename else None)
            item = MediaItem(
                id=secrets.token_urlsafe(12),
                kind="file",
                url=meta["url"],
                mime=meta["mime"],
                ext=meta["ext"],
                size=meta["size"],
                source=meta["source"],
                filename=(pref or "磁力链接") if is_magnet else _build_filename(
                    page_title, "file", meta["ext"], idx, preferred_name=pref
                ),
                label="磁力链接" if is_magnet else meta["ext"].upper(),
                direct_ok=bool(meta.get("direct_ok", False)),
            )
            self._store.register(item, headers)
            files.append(item)

        if not videos:
            douyin_warn = _build_douyin_warning(final_url, mobile_mode=mobile_mode) or _build_douyin_warning(
                url, mobile_mode=mobile_mode
            )
            if douyin_warn and douyin_warn not in warnings:
                warnings.append(douyin_warn)

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return SniffResult(
            page_url=final_url,
            page_title=page_title or urlparse(final_url).netloc,
            elapsed_ms=elapsed_ms,
            videos=videos,
            audios=audios,
            images=images,
            files=files,
            warnings=warnings,
            novel_hint=novel_hint,
        )

    async def _verify_unconfirmed(
        self,
        candidates: list[tuple[dict[str, Any], dict[str, str]]],
        *,
        kind: str,
    ) -> list[tuple[dict[str, Any], dict[str, str]]]:
        confirmed: list[tuple[dict[str, Any], dict[str, str]]] = []
        to_probe: list[tuple[dict[str, Any], dict[str, str]]] = []

        for pair in candidates:
            if pair[0]["source"] in {"network", "magnet"}:
                confirmed.append(pair)
            else:
                to_probe.append(pair)

        if not to_probe:
            return confirmed

        probe_subset = to_probe[:MAX_PROBES_PER_KIND]
        timeout = httpx.Timeout(connect=2.0, read=2.5, write=2.0, pool=2.0)
        limits = httpx.Limits(max_connections=24, max_keepalive_connections=16)
        sem = asyncio.Semaphore(PROBE_CONCURRENCY)

        # Pre-validate unique candidate hosts once concurrently to avoid redundant DNS lookups.
        host_samples: dict[str, str] = {}
        for meta, _ in probe_subset:
            pu = urlparse(meta["url"])
            hk = f"{pu.scheme.lower()}://{pu.netloc.lower()}"
            if hk not in host_samples:
                host_samples[hk] = meta["url"]
        validated_hosts: set[str] = set()
        blocked_hosts: set[str] = set()

        async def _precheck_host(hk: str, sample_url: str) -> None:
            try:
                await validate_public_url(
                    sample_url, allow_private=self._settings.allow_private_urls
                )
                validated_hosts.add(hk)
            except SSRFBlockedError:
                blocked_hosts.add(hk)

        if host_samples:
            await asyncio.gather(*(_precheck_host(hk, su) for hk, su in host_samples.items()))

        async with httpx.AsyncClient(
            timeout=timeout, limits=limits, follow_redirects=False, verify=False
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
                        parsed_u = urlparse(current_url)
                        hkey = f"{parsed_u.scheme.lower()}://{parsed_u.netloc.lower()}"
                        if hkey in blocked_hosts:
                            return None
                        if hkey not in validated_hosts:
                            await validate_public_url(
                                current_url, allow_private=self._settings.allow_private_urls
                            )
                            validated_hosts.add(hkey)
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
                            cd = resp.headers.get("content-disposition", "")
                            final_suffix = Path(urlparse(current_url).path.lower()).suffix
                            if final_suffix in IGNORED_ASSET_EXTENSIONS:
                                return None
                            if any(ct.startswith(bad) for bad in NON_MEDIA_MIME_PREFIXES) or any(
                                ct.startswith(bad) for bad in IGNORED_ASSET_MIME_PREFIXES
                            ):
                                return None

                            if ct:
                                meta["mime"] = ct
                            if kind == "video" and any(t in ct for t in HLS_CONTENT_TYPES):
                                meta["is_hls"] = True
                                meta["ext"] = "mp4"
                            elif kind == "file":
                                has_file_mime = any(ct.startswith(p) for p in FILE_MIME_PREFIXES)
                                has_attach = "attachment" in cd.lower()
                                has_file_ext = final_suffix in FILE_EXTENSIONS
                                if meta.get("require_file_verify") and not (
                                    has_file_mime or has_attach or has_file_ext
                                ):
                                    return None
                                meta["ext"] = _guess_extension(current_url, ct, "file", False)
                                cd_name = _extract_cd_filename(cd)
                                if cd_name:
                                    meta["preferred_name"] = cd_name
                                    cd_suffix = Path(cd_name.lower()).suffix
                                    if cd_suffix in FILE_EXTENSIONS:
                                        meta["ext"] = cd_suffix.lstrip(".")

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
                                w, h, dur, bw = _parse_hls_metadata(text)
                                meta["width"] = meta["width"] or w
                                meta["height"] = meta["height"] or h
                                meta["duration"] = meta["duration"] or dur
                                meta["bandwidth_bps"] = meta.get("bandwidth_bps") or bw

                            meta["url"] = current_url
                            return (meta, headers)
                        finally:
                            await resp.aclose()
                except (SSRFBlockedError, httpx.HTTPError, Exception):
                    return None
                return None

            async def probe_bounded(
                pair: tuple[dict[str, Any], dict[str, str]],
            ) -> tuple[dict[str, Any], dict[str, str]] | None:
                async with sem:
                    try:
                        return await asyncio.wait_for(probe_one(pair), timeout=3.5)
                    except (asyncio.TimeoutError, Exception):
                        return None

            probed = await asyncio.gather(*(probe_bounded(p) for p in probe_subset))

        for item in probed:
            if item is not None:
                confirmed.append(item)
        return confirmed

    async def _probe_direct_ok(
        self,
        items: list[tuple[dict[str, Any], dict[str, str]]],
        *,
        ua: str,
    ) -> None:
        """Check whether candidate URLs succeed without Referer/Cookie so phone can download directly."""
        targets = [
            meta
            for meta, _ in items
            if meta.get("source") != "magnet" and not meta.get("is_hls")
        ][:MAX_PROBES_PER_KIND]
        if not targets:
            return

        timeout = httpx.Timeout(connect=1.5, read=2.0, write=1.5, pool=1.5)
        limits = httpx.Limits(max_connections=24, max_keepalive_connections=16)
        sem = asyncio.Semaphore(PROBE_CONCURRENCY)

        host_samples: dict[str, str] = {}
        for meta in targets:
            pu = urlparse(meta["url"])
            hk = f"{pu.scheme.lower()}://{pu.netloc.lower()}"
            if hk not in host_samples:
                host_samples[hk] = meta["url"]
        validated_hosts: set[str] = set()
        blocked_hosts: set[str] = set()

        async def _precheck_host(hk: str, sample_url: str) -> None:
            try:
                await validate_public_url(
                    sample_url, allow_private=self._settings.allow_private_urls
                )
                validated_hosts.add(hk)
            except SSRFBlockedError:
                blocked_hosts.add(hk)

        if host_samples:
            await asyncio.gather(*(_precheck_host(hk, su) for hk, su in host_samples.items()))

        async with httpx.AsyncClient(
            timeout=timeout, limits=limits, follow_redirects=False, verify=False
        ) as client:
            async def check_one(meta: dict[str, Any]) -> None:
                current_url = meta["url"]
                try:
                    for _ in range(3):
                        parsed_u = urlparse(current_url)
                        hkey = f"{parsed_u.scheme.lower()}://{parsed_u.netloc.lower()}"
                        if hkey in blocked_hosts:
                            return
                        if hkey not in validated_hosts:
                            await validate_public_url(
                                current_url, allow_private=self._settings.allow_private_urls
                            )
                            validated_hosts.add(hkey)
                        req = client.build_request(
                            "GET",
                            current_url,
                            headers={"User-Agent": ua, "Range": "bytes=0-0"},
                        )
                        resp = await client.send(req, stream=True)
                        if resp.status_code in {301, 302, 303, 307, 308}:
                            loc = resp.headers.get("location")
                            await resp.aclose()
                            if not loc:
                                return
                            current_url = urljoin(current_url, loc)
                            continue
                        try:
                            ct = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                            if resp.status_code in {200, 206} and not any(
                                ct.startswith(bad) for bad in NON_MEDIA_MIME_PREFIXES
                            ):
                                meta["direct_ok"] = True
                                if not meta.get("size"):
                                    probed_size = _parse_content_size(
                                        {k.lower(): v for k, v in resp.headers.items()}
                                    )
                                    if probed_size:
                                        meta["size"] = probed_size
                            return
                        finally:
                            await resp.aclose()
                except Exception:
                    return

            async def check_bounded(meta: dict[str, Any]) -> None:
                async with sem:
                    try:
                        await asyncio.wait_for(check_one(meta), timeout=2.5)
                    except (asyncio.TimeoutError, Exception):
                        return

            await asyncio.gather(*(check_bounded(m) for m in targets))

