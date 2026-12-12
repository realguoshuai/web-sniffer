"""Built-in cookie vault.

Lets the app ship with a pre-configured login cookie so the user never has to paste
one on every device. Two sources, both deliberately kept OUTSIDE the repository:

* ``COOKIE_FILE`` — a local file (desktop: ``cookie.txt`` next to the exe).
* ``DEFAULT_COOKIE`` — an environment variable (hosted platforms such as Railway).

Cookies are scoped to the domain the user wrote them for: an X cookie is only ever
attached to ``x.com`` / ``twitter.com`` requests, never to unrelated sites. Values
are never logged and never returned by any endpoint.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

WILDCARD = "*"

# A hostname or a leading-dot hostname, optionally with a path-less scheme prefix removed.
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9\-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9\-]*[a-z0-9])?)+$")


def normalize_cookie(raw: str | None) -> str:
    """Flatten a pasted cookie into a single ``a=1; b=2`` header value.

    Mirrors the frontend ``normalizeCookie`` so a value that arrives from the app,
    a file, or an env var all end up byte-identical:
    strips a leading ``Cookie:`` header name, flattens newlines, unwraps quotes,
    and drops fragments without ``=``.
    """
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    text = re.sub(r"^cookie\s*:\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\n\s*", "; ", text)
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        text = text[1:-1]
    parts = []
    for part in text.split(";"):
        piece = part.strip()
        if piece and "=" in piece:
            parts.append(piece)
    return "; ".join(parts)


def _looks_like_domain(token: str) -> bool:
    token = token.strip().lstrip(".")
    return token == WILDCARD or bool(_HOST_RE.match(token.lower()))


def _site_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def host_matches(url_or_host: str, domain: str) -> bool:
    """True when ``domain`` (``x.com``, ``.x.com`` or ``*``) covers the URL/host."""
    domain = (domain or "").strip().lower().lstrip(".")
    if not domain:
        return False
    if domain == WILDCARD:
        return True
    host = _site_of(url_or_host) if "://" in url_or_host else url_or_host.strip().lower()
    if not host:
        return False
    return host == domain or host.endswith("." + domain)


def parse_cookie_source(text: str | None) -> list[tuple[str, str]]:
    """Parse ``<domain><whitespace><cookie>`` lines, or a JSON ``{domain: cookie}`` object.

    Accepts ``#``/``//`` comments and blank lines so a hand-written file stays readable.
    A line without a leading domain is treated as a wildcard cookie.
    """
    raw = (text or "").strip()
    if not raw:
        return []

    if raw.startswith("{"):
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError:
            loaded = None
        if isinstance(loaded, dict):
            entries: list[tuple[str, str]] = []
            for key, value in loaded.items():
                cookie = normalize_cookie(str(value))
                if cookie and _looks_like_domain(str(key)):
                    entries.append((str(key).strip().lstrip(".").lower(), cookie))
            return entries

    entries = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("//"):
            continue
        head, _, rest = stripped.partition(" ")
        if rest.strip() and _looks_like_domain(head):
            cookie = normalize_cookie(rest)
            domain = head.strip().lstrip(".").lower()
        else:
            cookie = normalize_cookie(stripped)
            domain = WILDCARD
        if cookie:
            entries.append((domain, cookie))
    return entries


class CookieVault:
    """Domain-scoped store of built-in cookies."""

    def __init__(self, entries: list[tuple[str, str]] | None = None) -> None:
        # Longest, most specific domain wins ("api.x.com" beats "x.com" beats "*").
        # Insertion order is preserved so equal-length entries keep their precedence
        # (stable sort), which is how an env value can override a bundled file entry.
        deduped: list[tuple[str, str]] = []
        for domain, cookie in entries or []:
            if not cookie:
                continue
            pair = (domain.strip().lstrip(".").lower() or WILDCARD, cookie)
            if pair not in deduped:
                deduped.append(pair)
        self._entries = sorted(
            deduped,
            key=lambda item: (len(item[0]) if item[0] != WILDCARD else -1),
            reverse=True,
        )

    @classmethod
    def build(cls, env_value: str | None, file_path: Path | None) -> "CookieVault":
        # Env entries go first so a DEFAULT_COOKIE set on a hosted platform overrides
        # a leftover cookie.txt shipped next to the desktop exe.
        entries: list[tuple[str, str]] = list(parse_cookie_source(env_value))
        if file_path is not None:
            try:
                entries.extend(parse_cookie_source(file_path.read_text(encoding="utf-8")))
            except (OSError, UnicodeDecodeError):
                # A missing or unreadable cookie file is normal on a fresh install.
                pass
        return cls(entries)

    def __bool__(self) -> bool:
        return bool(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def domains(self) -> list[str]:
        """Configured domains only — safe to show in the UI and logs."""
        return sorted({domain for domain, _ in self._entries})

    def for_url(self, url: str) -> str | None:
        """Return the built-in cookie for ``url`` (most specific domain first)."""
        for domain, cookie in self._entries:
            if host_matches(url, domain):
                return cookie
        return None

    def merge(self, url: str, explicit: str | None) -> str | None:
        """Explicit request cookie wins; otherwise fall back to the built-in one."""
        cleaned = normalize_cookie(explicit)
        if cleaned:
            return cleaned
        return self.for_url(url)
