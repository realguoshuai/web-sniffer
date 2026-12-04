from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import yt_dlp

logger = logging.getLogger(__name__)

_DEDICATED_EXTRACTORS: list[Any] | None = None


def _get_dedicated_extractors() -> list[Any]:
    global _DEDICATED_EXTRACTORS
    if _DEDICATED_EXTRACTORS is None:
        _DEDICATED_EXTRACTORS = [
            ie
            for ie in yt_dlp.extractor.gen_extractor_classes()
            if getattr(ie, "IE_NAME", "") != "generic"
        ]
    return _DEDICATED_EXTRACTORS


def has_dedicated_extractor(url: str) -> bool:
    """Fast (<3ms after warm-up) regex check whether any non-generic yt-dlp extractor handles `url`."""
    if not url or not url.startswith(("http://", "https://")):
        return False
    for ie in _get_dedicated_extractors():
        try:
            if ie.suitable(url):
                return True
        except Exception:
            continue
    return False


@dataclass
class YtDlpExtractedItem:
    kind: str  # "video" | "audio" | "image"
    url: str
    page_url: str
    mime: str
    ext: str
    label: str
    ytdlp_format: str | None = None
    size: int | None = None
    size_estimated: bool = False
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    poster: str | None = None


@dataclass
class YtDlpResult:
    extractor: str
    title: str
    page_url: str
    videos: list[YtDlpExtractedItem] = field(default_factory=list)
    audios: list[YtDlpExtractedItem] = field(default_factory=list)
    images: list[YtDlpExtractedItem] = field(default_factory=list)


class _SilentLogger:
    def debug(self, msg: str) -> None:
        return

    def warning(self, msg: str) -> None:
        return

    def error(self, msg: str) -> None:
        return


def _extract_sync(url: str, custom_cookie: str | None = None) -> dict[str, Any] | None:
    if not has_dedicated_extractor(url):
        return None
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "logger": _SilentLogger(),
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 8,
        "extractor_retries": 0,
        # Only match dedicated platform extractors; leave generic web pages to Playwright.
        "allowed_extractors": ["default", "-generic"],
    }
    if custom_cookie:
        opts["http_headers"] = {"Cookie": custom_cookie}

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info or not isinstance(info, dict):
                return None
            # Handle single-entry playlist wrappers cleanly.
            if info.get("_type") == "playlist" and info.get("entries"):
                entries = [e for e in info["entries"] if isinstance(e, dict)]
                if not entries:
                    return None
                info = entries[0]
            return info
    except yt_dlp.utils.DownloadError:
        return None
    except Exception as exc:
        logger.debug("yt-dlp probe skipped for %s: %s", url, exc)
        return None


def _pick_size(fmt: dict[str, Any]) -> int | None:
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    return int(size) if isinstance(size, (int, float)) and size > 0 else None


def _estimate_size_from_tbr(
    tbr_kbps: float | int | None, duration_sec: float | None
) -> int | None:
    if not isinstance(tbr_kbps, (int, float)) or tbr_kbps <= 0:
        return None
    if not isinstance(duration_sec, (int, float)) or duration_sec <= 0:
        return None
    est = int((tbr_kbps * 1000.0 / 8.0) * duration_sec)
    return est if est > 0 else None


def _build_presets(info: dict[str, Any], original_url: str) -> YtDlpResult | None:
    extractor = str(info.get("extractor_key") or info.get("extractor") or "").strip()
    if not extractor or extractor.lower() == "generic":
        return None

    title = str(info.get("title") or "").strip()
    webpage_url = str(info.get("webpage_url") or original_url).strip()
    duration = info.get("duration")
    dur_val = float(duration) if isinstance(duration, (int, float)) and duration > 0 else None
    thumbnail = info.get("thumbnail") if isinstance(info.get("thumbnail"), str) else None

    formats = info.get("formats") or []
    videos: list[YtDlpExtractedItem] = []
    audios: list[YtDlpExtractedItem] = []
    images: list[YtDlpExtractedItem] = []

    # Group video formats by height and keep the best representative for up to 5 quality tiers.
    by_height: dict[int, dict[str, Any]] = {}
    best_audio: dict[str, Any] | None = None

    for fmt in formats:
        if not isinstance(fmt, dict):
            continue
        vcodec = fmt.get("vcodec") or "none"
        acodec = fmt.get("acodec") or "none"
        height = fmt.get("height")
        tbr = fmt.get("tbr") or fmt.get("abr") or 0

        if vcodec != "none" and isinstance(height, int) and height >= 144:
            prev = by_height.get(height)
            prev_score = (1 if prev and prev.get("ext") == "mp4" else 0, prev.get("tbr") or 0) if prev else (-1, -1)
            curr_score = (1 if fmt.get("ext") == "mp4" else 0, tbr)
            if curr_score > prev_score:
                by_height[height] = fmt
        elif vcodec == "none" and acodec != "none":
            if best_audio is None or (fmt.get("abr") or 0) > (best_audio.get("abr") or 0):
                best_audio = fmt

    # Deduplicate close heights into clean tiers (e.g. 2160, 1440, 1080, 720, 480, 360).
    sorted_heights = sorted(by_height.keys(), reverse=True)
    picked_heights: list[int] = []
    for h in sorted_heights:
        if not picked_heights or abs(picked_heights[-1] - h) >= 120:
            picked_heights.append(h)
        if len(picked_heights) >= 5:
            break

    audio_size = _pick_size(best_audio) if best_audio else None
    audio_tbr = (best_audio.get("abr") or best_audio.get("tbr") or 0) if best_audio else 0

    for h in picked_heights:
        fmt = by_height[h]
        has_audio = (fmt.get("acodec") or "none") != "none"
        direct_url = str(fmt.get("url") or webpage_url)
        fmt_id = str(fmt.get("format_id") or "")
        vid_size = _pick_size(fmt)
        size_estimated = False
        if vid_size:
            est_size = vid_size + (audio_size or 0) if not has_audio else vid_size
        else:
            fmt_tbr = fmt.get("tbr") or fmt.get("vbr") or 0
            combined_tbr = fmt_tbr + (0 if has_audio else audio_tbr)
            est_size = _estimate_size_from_tbr(combined_tbr, dur_val)
            size_estimated = est_size is not None

        # Progressive MP4 can be streamed directly; split DASH/HLS goes through yt-dlp job merger.
        if has_audio and fmt.get("ext") == "mp4" and fmt.get("protocol") in {"http", "https"}:
            ytdlp_selector = None
        else:
            ytdlp_selector = (
                f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
                f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/{fmt_id or 'best'}"
            )

        videos.append(
            YtDlpExtractedItem(
                kind="video",
                url=direct_url if ytdlp_selector is None else webpage_url,
                page_url=webpage_url,
                mime="video/mp4",
                ext="mp4",
                label=f"{h}p · {extractor}",
                ytdlp_format=ytdlp_selector,
                size=est_size,
                size_estimated=size_estimated,
                width=fmt.get("width") if isinstance(fmt.get("width"), int) else None,
                height=h,
                duration=dur_val,
                poster=thumbnail,
            )
        )

    # Fallback when extractor exposes a direct single video URL without structured `formats`.
    if not videos and isinstance(info.get("url"), str):
        direct = info["url"]
        ext = str(info.get("ext") or "mp4").lower()
        clean_ext = re.sub(r"[^a-z0-9]", "", ext) or "mp4"
        direct_size = _pick_size(info)
        direct_est = False
        if direct_size is None:
            direct_size = _estimate_size_from_tbr(info.get("tbr"), dur_val)
            direct_est = direct_size is not None
        videos.append(
            YtDlpExtractedItem(
                kind="video",
                url=direct,
                page_url=webpage_url,
                mime=f"video/{clean_ext}",
                ext=clean_ext,
                label=f"原画 · {extractor}",
                ytdlp_format="bestvideo+bestaudio/best" if clean_ext not in {"mp4", "webm"} else None,
                size=direct_size,
                size_estimated=direct_est,
                width=info.get("width") if isinstance(info.get("width"), int) else None,
                height=info.get("height") if isinstance(info.get("height"), int) else None,
                duration=dur_val,
                poster=thumbnail,
            )
        )

    if best_audio:
        a_ext = str(best_audio.get("ext") or "m4a").lower()
        a_size = _pick_size(best_audio)
        a_est = False
        if a_size is None:
            a_size = _estimate_size_from_tbr(audio_tbr, dur_val)
            a_est = a_size is not None
        audios.append(
            YtDlpExtractedItem(
                kind="audio",
                url=webpage_url,
                page_url=webpage_url,
                mime=f"audio/{'mp4' if a_ext == 'm4a' else a_ext}",
                ext="mp3",
                label=f"纯音频 · {extractor}",
                ytdlp_format="bestaudio/best",
                size=a_size,
                size_estimated=a_est,
                duration=dur_val,
            )
        )

    if thumbnail and thumbnail.startswith(("http://", "https://")):
        images.append(
            YtDlpExtractedItem(
                kind="image",
                url=thumbnail,
                page_url=webpage_url,
                mime="image/jpeg",
                ext="jpg",
                label=f"封面 · {extractor}",
            )
        )

    if not videos and not audios:
        return None

    return YtDlpResult(
        extractor=extractor,
        title=title,
        page_url=webpage_url,
        videos=videos,
        audios=audios,
        images=images,
    )


async def probe_with_ytdlp(
    url: str, *, custom_cookie: str | None = None, timeout_seconds: float = 10.0
) -> YtDlpResult | None:
    try:
        info = await asyncio.wait_for(
            asyncio.to_thread(_extract_sync, url, custom_cookie),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        return None
    if not info:
        return None
    return _build_presets(info, url)
