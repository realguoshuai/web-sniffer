from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import tempfile
from dataclasses import dataclass, field
from pathlib import Path


def _derive_default_session_secret(access_pin: str) -> str:
    env_secret = os.getenv("SESSION_SECRET", "").strip()
    if env_secret:
        return env_secret
    if access_pin:
        return hmac.new(
            b"saveflow:session-secret:v1",
            access_pin.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
    return secrets.token_hex(32)


@dataclass(frozen=True)
class Settings:
    host: str = field(default_factory=lambda: os.getenv("HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(os.getenv("PORT", "7860")))
    access_pin: str = field(default_factory=lambda: os.getenv("ACCESS_PIN", "").strip())
    session_secret: str = field(default="")
    temp_dir: Path = field(
        default_factory=lambda: Path(
            os.getenv("TEMP_DIR", str(Path(tempfile.gettempdir()) / "web-sniffer"))
        )
    )
    sniff_timeout_ms: int = field(
        default_factory=lambda: int(os.getenv("SNIFF_TIMEOUT_MS", "25000"))
    )
    max_concurrent_sniffs: int = field(
        default_factory=lambda: max(1, int(os.getenv("MAX_CONCURRENT_SNIFFS", "2")))
    )
    max_concurrent_jobs: int = field(
        default_factory=lambda: max(1, int(os.getenv("MAX_CONCURRENT_JOBS", "2")))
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
    # Built-in login cookie, so the user never has to paste one per device.
    # Kept out of the repo on purpose: DEFAULT_COOKIE (hosted) or cookie.txt (desktop).
    default_cookie: str = field(default_factory=lambda: os.getenv("DEFAULT_COOKIE", "").strip())
    cookie_file: Path | None = field(
        default_factory=lambda: (
            Path(os.getenv("COOKIE_FILE")).expanduser()
            if os.getenv("COOKIE_FILE", "").strip()
            else Path.cwd() / "cookie.txt"
        )
    )

    def __post_init__(self) -> None:
        if not self.session_secret:
            object.__setattr__(
                self, "session_secret", _derive_default_session_secret(self.access_pin)
            )


def get_settings() -> Settings:
    settings = Settings()
    settings.temp_dir.mkdir(parents=True, exist_ok=True)
    return settings
