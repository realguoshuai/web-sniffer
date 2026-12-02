from __future__ import annotations

import os
import secrets
import tempfile
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    host: str = field(default_factory=lambda: os.getenv("HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(os.getenv("PORT", "7860")))
    access_pin: str = field(default_factory=lambda: os.getenv("ACCESS_PIN", "").strip())
    session_secret: str = field(
        default_factory=lambda: os.getenv("SESSION_SECRET", "").strip()
        or secrets.token_hex(32)
    )
    temp_dir: Path = field(
        default_factory=lambda: Path(
            os.getenv("TEMP_DIR", str(Path(tempfile.gettempdir()) / "web-sniffer"))
        )
    )
    sniff_timeout_ms: int = field(
        default_factory=lambda: int(os.getenv("SNIFF_TIMEOUT_MS", "25000"))
    )
    max_concurrent_sniffs: int = field(
        default_factory=lambda: int(os.getenv("MAX_CONCURRENT_SNIFFS", "2"))
    )
    media_ttl_seconds: int = field(
        default_factory=lambda: int(os.getenv("MEDIA_TTL_SECONDS", "1800"))
    )
    max_hls_duration_seconds: int = field(
        default_factory=lambda: int(os.getenv("MAX_HLS_DURATION_SECONDS", "7200"))
    )
    max_zip_images: int = field(
        default_factory=lambda: int(os.getenv("MAX_ZIP_IMAGES", "50"))
    )
    ffmpeg_bin: str = field(default_factory=lambda: os.getenv("FFMPEG_BIN", "ffmpeg"))
    allow_private_urls: bool = field(
        default_factory=lambda: os.getenv("ALLOW_PRIVATE_URLS", "").lower()
        in {"1", "true", "yes"}
    )


def get_settings() -> Settings:
    settings = Settings()
    settings.temp_dir.mkdir(parents=True, exist_ok=True)
    return settings
