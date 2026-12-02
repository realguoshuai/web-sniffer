from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import socket
import time
from collections import defaultdict
from urllib.parse import urlparse

from backend.config import Settings

ALLOWED_SCHEMES = {"http", "https"}
BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
SESSION_TTL_SECONDS = 30 * 24 * 3600  # 30 days for iOS PWA convenience
MAX_PIN_FAILURES = 10
PIN_LOCKOUT_SECONDS = 300


class SSRFBlockedError(ValueError):
    """Raised when a URL resolves to a forbidden scheme or private/internal network address."""


def _is_forbidden_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_url_syntax(url: str, *, allow_private: bool = False) -> tuple[str, str]:
    """Validate URL scheme and hostname without DNS lookup. Returns (normalized_url, hostname)."""
    cleaned = url.strip()
    if not cleaned:
        raise SSRFBlockedError("URL 不能为空")

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise SSRFBlockedError(f"不支持的协议: {parsed.scheme or '空'}，仅允许 http/https")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise SSRFBlockedError("URL 缺少有效主机名")

    if not allow_private:
        if hostname in BLOCKED_HOSTNAMES or hostname.endswith((".local", ".internal", ".localhost")):
            raise SSRFBlockedError("禁止访问本机或内网域名")

        parsed_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
        try:
            parsed_ip = ipaddress.ip_address(hostname)
        except ValueError:
            parsed_ip = None

        if parsed_ip is not None and _is_forbidden_ip(str(parsed_ip)):
            raise SSRFBlockedError("禁止访问本机或内网 IP 地址")

    return cleaned, hostname


async def validate_public_url(url: str, *, allow_private: bool = False) -> str:
    """Validate URL syntax and verify all resolved DNS records are public IPs."""
    cleaned, hostname = validate_url_syntax(url, allow_private=allow_private)
    if allow_private:
        return cleaned

    try:
        ipaddress.ip_address(hostname)
        return cleaned
    except ValueError:
        pass

    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo, hostname, None, proto=socket.IPPROTO_TCP
        )
    except socket.gaierror as exc:
        raise SSRFBlockedError(f"域名解析失败: {hostname}") from exc

    if not infos:
        raise SSRFBlockedError(f"域名未解析到有效地址: {hostname}")

    for _, _, _, _, sockaddr in infos:
        ip_str = sockaddr[0]
        if _is_forbidden_ip(ip_str):
            raise SSRFBlockedError(f"目标地址解析为内网 IP，已拦截: {hostname}")

    return cleaned


class PinAuth:
    def __init__(self, settings: Settings) -> None:
        self._pin = settings.access_pin
        self._secret = settings.session_secret.encode("utf-8")
        self._failures: dict[str, list[float]] = defaultdict(list)

    @property
    def enabled(self) -> bool:
        return bool(self._pin)

    def _prune_failures(self, client_key: str, now: float) -> list[float]:
        recent = [ts for ts in self._failures[client_key] if now - ts < PIN_LOCKOUT_SECONDS]
        self._failures[client_key] = recent
        return recent

    def is_rate_limited(self, client_key: str) -> bool:
        return len(self._prune_failures(client_key, time.time())) >= MAX_PIN_FAILURES

    def verify_pin(self, candidate: str, client_key: str = "global") -> bool:
        if not self.enabled:
            return True
        now = time.time()
        if len(self._prune_failures(client_key, now)) >= MAX_PIN_FAILURES:
            return False
        matched = hmac.compare_digest(candidate.strip(), self._pin)
        if not matched:
            self._failures[client_key].append(now)
        else:
            self._failures.pop(client_key, None)
        return matched

    def create_session_token(self) -> str:
        exp = str(int(time.time()) + SESSION_TTL_SECONDS)
        sig = hmac.new(self._secret, exp.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{exp}.{sig}"

    def verify_session_token(self, token: str | None) -> bool:
        if not self.enabled:
            return True
        if not token or "." not in token:
            return False
        exp_str, sig = token.split(".", 1)
        if not exp_str.isdigit():
            return False
        if int(exp_str) < int(time.time()):
            return False
        expected = hmac.new(self._secret, exp_str.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)

    def create_download_token(self, resource_id: str, ttl_seconds: int = 600) -> str:
        """Mint a short-lived HMAC token scoped to a single media/job ID for external Safari downloads."""
        if not self.enabled:
            return ""
        exp = str(int(time.time()) + ttl_seconds)
        msg = f"dl:{resource_id}:{exp}".encode("utf-8")
        sig = hmac.new(self._secret, msg, hashlib.sha256).hexdigest()
        return f"{exp}.{sig}"

    def verify_download_token(self, token: str | None, resource_id: str) -> bool:
        if not self.enabled:
            return True
        if not token or "." not in token or not resource_id:
            return False
        exp_str, sig = token.split(".", 1)
        if not exp_str.isdigit():
            return False
        if int(exp_str) < int(time.time()):
            return False
        msg = f"dl:{resource_id}:{exp_str}".encode("utf-8")
        expected = hmac.new(self._secret, msg, hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)
