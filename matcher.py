"""
matcher.py — Extract tokens from a Telegram message and match against the DB.

Also works as a standalone CLI tool:
    python matcher.py "message text to check"
    python matcher.py "@weedsmokers shared this"
"""

from __future__ import annotations

import logging
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Must be identical to normalize_url() in parser.py
_HOMOGLYPHS: dict[str, str] = {
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c",
    "у": "y", "х": "x", "ѕ": "s", "і": "i", "ј": "j",
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M",
    "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T",
    "У": "Y", "Х": "X",
}
_HOMOGLYPH_RE = re.compile("[" + "".join(_HOMOGLYPHS) + "]")

_PLATFORM_DOMAINS: frozenset[str] = frozenset({
    "t.me", "telegram.me",
    "youtube.com", "youtu.be",
    "facebook.com", "fb.com", "fb.me",
    "instagram.com",
    "threads.com",
    "twitter.com", "x.com",
    "tiktok.com",
    "vk.com", "vkontakte.ru",
    "ok.ru",
    "linkedin.com",
    "reddit.com",
    "pinterest.com",
    "soundcloud.com",
    "spotify.com",
    "apple.com", "apps.apple.com",
    "play.google.com",
    "patreon.com",
    "twitch.tv",
    "discord.com", "discord.gg",
    "github.com",
    "medium.com",
    "wordpress.com",
    "blogspot.com",
    "livejournal.com",
})

def _fix_homoglyphs(s: str) -> str:
    return _HOMOGLYPH_RE.sub(lambda m: _HOMOGLYPHS[m.group()], s)

def _is_platform_domain(domain: str) -> bool:
    domain = domain.lower()
    return domain in _PLATFORM_DOMAINS or any(
        domain.endswith("." + platform) for platform in _PLATFORM_DOMAINS
    )


def _is_bare_platform_url(norm: str) -> bool:
    """Return True for platform host tokens without a specific path/query."""
    norm = (norm or "").strip().lower().rstrip("/")
    if not norm or "/" in norm or "?" in norm or "#" in norm:
        return False
    return _is_platform_domain(norm)


_TELEGRAM_USERNAME_RE = re.compile(r"^t\.me/([a-zA-Z0-9_]{3,})(?:[/?#].*)?$")
_TELEGRAM_NON_USERNAME_PATHS: frozenset[str] = frozenset({
    "addstickers", "c", "joinchat", "proxy", "s", "share", "iv", "boost",
})


def _telegram_url_to_handle(norm: str) -> str | None:
    """Derive @handle from a concrete t.me/<username> URL token, when safe."""
    norm = (norm or "").strip().lower().rstrip("/")
    m = _TELEGRAM_USERNAME_RE.match(norm)
    if not m:
        return None
    username = m.group(1)
    if username in _TELEGRAM_NON_USERNAME_PATHS or username.startswith("+"):
        return None
    return "@" + username


_YOUTUBE_HANDLE_RE = re.compile(r"^youtube\.com/@([a-zA-Z0-9_.-]{3,})(?:[/?#].*)?$")
_YOUTUBE_WATCH_URL_RE = re.compile(
    r"^(?:youtube\.com/watch\?[^#]*\bv=|youtu\.be/|youtube\.com/shorts/|youtube\.com/live/)"
)
_YOUTUBE_CHANNEL_CACHE_TTL_S = 6 * 60 * 60
_YOUTUBE_CHANNEL_CACHE: dict[str, tuple[float, set[str]]] = {}


def _youtube_url_to_handle(norm: str) -> str | None:
    """Derive @handle from a concrete youtube.com/@handle URL token."""
    norm = (norm or "").strip().lower().rstrip("/")
    m = _YOUTUBE_HANDLE_RE.match(norm)
    if not m:
        return None
    return "@" + m.group(1)


def _is_youtube_video_url(norm: str) -> bool:
    return bool(_YOUTUBE_WATCH_URL_RE.match((norm or "").lower()))


def _normalize_youtube_video_url_for_lookup(url: str) -> str:
    """Normalize YouTube video URL enough for fetching, preserving video-id case."""
    url = unicodedata.normalize("NFKC", url)
    url = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", url)
    url = url.strip().rstrip("/.,;)\"'")
    url = re.sub(r"^https?://", "", url, flags=re.IGNORECASE)
    url = re.sub(r"^www\.", "", url, flags=re.IGNORECASE)
    url = re.sub(r"^m\.youtube\.com/", "youtube.com/", url, flags=re.IGNORECASE)
    url = re.sub(r"^music\.youtube\.com/", "youtube.com/", url, flags=re.IGNORECASE)
    return url


def _youtube_channel_indicators_from_html(html: str) -> set[str]:
    """Extract owner channel indicators from a YouTube watch page.

    Keep this deliberately narrow. A watch page contains recommendations,
    comments, and other channel links; scraping every `canonicalBaseUrl` or
    `browseId` turns unrelated suggested channels into false positives.
    """
    indicators: set[str] = set()
    candidates: set[str] = set()

    for pattern in (
        r'"ownerProfileUrl"\s*:\s*"(?P<url>https?://(?:www\.)?youtube\.com/[^"\\]+)"',
        r'<link[^>]+itemprop=["\']url["\'][^>]+href=["\'](?P<url>https?://(?:www\.)?youtube\.com/[^"\']+)["\']',
    ):
        for m in re.finditer(pattern, html):
            value = m.groupdict().get("url") or ""
            candidates.add(value.replace(r"\/", "/"))

    for candidate in candidates:
        norm = normalize_url(candidate)
        if not norm:
            continue
        indicators.add(norm)
        handle = _youtube_url_to_handle(norm)
        if handle:
            indicators.add(handle)
    return indicators


def _youtube_channel_indicators_from_oembed(video_url: str) -> set[str]:
    """Resolve a YouTube video to its author channel via YouTube oEmbed."""
    oembed_url = (
        "https://www.youtube.com/oembed?format=json&url="
        + urllib.parse.quote("https://" + video_url, safe="")
    )
    req = urllib.request.Request(
        oembed_url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; thehallmonitor/1.0)"},
    )
    with urllib.request.urlopen(req, timeout=4) as resp:
        data = json.loads(resp.read(200_000).decode("utf-8", "ignore"))

    author_url = str(data.get("author_url") or "")
    if not author_url:
        return set()

    norm = normalize_url(author_url)
    indicators = {norm}
    handle = _youtube_url_to_handle(norm)
    if handle:
        indicators.add(handle)
    return indicators


def _resolve_youtube_channel_indicators(norm: str) -> set[str]:
    """Best-effort watch URL → channel indicators lookup with a tiny cache."""
    if not _is_youtube_video_url(norm):
        return set()

    now = time.time()
    cached = _YOUTUBE_CHANNEL_CACHE.get(norm)
    if cached and now - cached[0] < _YOUTUBE_CHANNEL_CACHE_TTL_S:
        return set(cached[1])

    url = "https://" + norm
    try:
        indicators = _youtube_channel_indicators_from_oembed(norm)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        logger.warning("YouTube oEmbed lookup failed for %s: %s", norm, exc)
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; thehallmonitor/1.0)",
                "Accept-Language": "en-US,en;q=0.8",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=4) as resp:
                body = resp.read(2_000_000).decode("utf-8", "ignore")
        except (urllib.error.URLError, TimeoutError, OSError) as exc2:
            logger.warning("YouTube channel lookup failed for %s: %s", norm, exc2)
            indicators = set()
        else:
            indicators = _youtube_channel_indicators_from_html(body)

    _YOUTUBE_CHANNEL_CACHE[norm] = (now, set(indicators))
    return indicators


def _prepare_url_scan_text(text: str) -> str:
    """Normalize URL-shaped text so spaced/zero-width links can be detected."""
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", text)
    text = _fix_homoglyphs(text)
    # "t . me / chan" and "https : / / youtube . com / @x" are common in
    # badly formatted sources/messages. Compact only for URL scanning; text and
    # handle matching still use the original message to avoid broadening names.
    return re.sub(r"\s*([./:?=&_-])\s*", r"\1", text)

def normalize_url(url: str) -> str:
    url = unicodedata.normalize("NFKC", url)
    url = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", url)
    url = url.strip().lower()
    url = re.sub(r"^https?://", "", url)
    url = re.sub(r"^ftp://", "", url)
    url = re.sub(r"^www\.", "", url)
    url = re.sub(r"\s*([./:?=&_-])\s*", r"\1", url)
    url = url.rstrip("/.,;:)\"'")
    url = re.sub(r"\s+", "", url)
    url = _fix_homoglyphs(url)
    url = re.sub(r"^telegram\.me/", "t.me/", url)
    url = re.sub(r"^t\.me/@", "t.me/", url)
    return url


_MIN_WORD_LEN = 4
_CYR = r"\u0430-\u044f\u0451\u0410-\u042f\u0401"
_WORD_RE = re.compile(
    r"\b(?:[a-zA-Z]{%d,}|[%s]{%d,})\b" % (_MIN_WORD_LEN, _CYR, _MIN_WORD_LEN)
)

# Runtime guard for already-populated databases: older updater runs may contain
# overly broad single-word text tokens from long Russian titles.  Keep the bot
# from warning on ordinary group chat until the DB is regenerated with parser.py's
# stopword filter.
try:
    from parser import _STOPWORDS as _PARSER_STOPWORDS
except Exception:  # pragma: no cover - defensive fallback for standalone use
    _PARSER_STOPWORDS = frozenset()

_TEXT_STOPWORDS: frozenset[str] = frozenset(_PARSER_STOPWORDS) | frozenset({
    "context", "говорил", "группа", "группе", "группу", "группы", "грэм",
    "должен", "здесь", "нему", "один", "проекта", "сначала", "сразу", "только",
})

def _is_broad_text_token(token: str) -> bool:
    """Return True for DB text tokens too broad for live chat matching."""
    normalized = (token or "").strip().lower()
    if not normalized:
        return True
    if normalized in _TEXT_STOPWORDS:
        return True
    if " " not in normalized:
        return True
    return False


_HANDLE_BOUNDARY = r"(?![A-Za-z0-9_\u0400-\u04FF])"


@dataclass
class MatchResult:
    token_type: str   # 'url' | 'domain' | 'handle' | 'text'
    token: str        # the forbidden token from the database
    found_in: str     # the substring from the message that triggered it


class Matcher:
    """
    Holds forbidden token sets in memory for fast per-message checks.
    Call load_from_db() at startup and after each daily update.
    """

    def __init__(self) -> None:
        self.urls: set[str] = set()
        self.domains: set[str] = set()
        self.handles: set[str] = set()
        # texts is a list so we can sort by length (longer tokens first)
        self.texts: list[str] = []
        self.youtube_resolver = _resolve_youtube_channel_indicators

    def load_from_db(self, db: object) -> None:
        """Load all token sets from a connected Database instance."""
        grouped = db.get_all_tokens_by_type()  # type: ignore[attr-defined]
        self.urls = {url for url in grouped["url"] if not _is_bare_platform_url(url)}
        self.domains = grouped["domain"]
        # Telegram channels frequently enter the DB as URL tokens (t.me/name)
        # rather than handle tokens (@name).  Treat those two concrete indicators
        # as equivalent without enabling blanket t.me matching.
        derived_handles = {
            handle for url in self.urls
            for handle in (_telegram_url_to_handle(url), _youtube_url_to_handle(url))
            if handle is not None
        }
        self.handles = set(grouped["handle"]) | derived_handles
        # Text matching is intentionally disabled for live group moderation.
        # The public list's free-text fields are too noisy to distinguish
        # prohibited material names from ordinary conversation with acceptable
        # precision. Enforce only concrete indicators: URLs, handles, domains.
        self.texts = []
        logger.info(
            "Matcher loaded: %d urls, %d domains, %d handles, %d text tokens",
            len(self.urls), len(self.domains),
            len(self.handles), len(self.texts),
        )

    def is_loaded(self) -> bool:
        return bool(self.urls or self.domains or self.handles or self.texts)

    def check_message(self, text: str | None) -> list[MatchResult]:
        """
        Extract all tokens from text and return any matches against
        the forbidden list. Returns empty list if no violations found.
        """
        if not text:
            return []

        text = text[:4096]  # Telegram hard message limit
        url_scan_text = _prepare_url_scan_text(text)
        results: list[MatchResult] = []
        seen: set[tuple[str, str]] = set()

        def add(ttype: str, token: str, found: str) -> None:
            key = (ttype, token)
            if key not in seen:
                seen.add(key)
                results.append(MatchResult(ttype, token, found))

        def check_youtube_video_channel(norm: str, found: str) -> None:
            lookup_url = _normalize_youtube_video_url_for_lookup(found)
            if not self.youtube_resolver or not _is_youtube_video_url(lookup_url):
                return
            indicators = {
                normalize_url(indicator) if "/" in indicator else indicator.lower()
                for indicator in self.youtube_resolver(lookup_url)
            }
            matched_url = False
            for indicator in indicators:
                if indicator in self.urls:
                    add("url", indicator, found)
                    matched_url = True
            if matched_url:
                return
            for indicator in indicators:
                if indicator in self.handles:
                    add("handle", indicator, found)

        # ── 1. Full http/https URLs ──────────────────────────────────────────
        _http_re = re.compile(r"https?://[^\s,;\)\]\"\'<>]+", re.IGNORECASE)
        for m in _http_re.finditer(url_scan_text):
            raw = m.group().rstrip(".,;)\"'")
            norm = normalize_url(raw)
            if norm in self.urls:
                add("url", norm, raw)
            check_youtube_video_channel(norm, raw)
            domain = norm.split("/")[0]
            if domain in self.domains and not _is_platform_domain(domain):
                add("domain", domain, raw)

        # ── 2. t.me/ bare links (no scheme) ─────────────────────────────────
        _tme_re = re.compile(
            r"\bt\.me/@?([a-zA-Z0-9_]{3,})" + _HANDLE_BOUNDARY,
            re.IGNORECASE,
        )
        for m in _tme_re.finditer(url_scan_text):
            handle_part = m.group(1).lower()
            norm = "t.me/" + handle_part
            if norm in self.urls:
                add("url", norm, m.group())

        # ── 3. youtube.com/ bare links ───────────────────────────────────────
        _yt_re = re.compile(
            r"\b(?:www\.)?youtube\.com/[^\s,;\)\]\"\'<>]+", re.IGNORECASE
        )
        for m in _yt_re.finditer(url_scan_text):
            norm = normalize_url(m.group())
            if norm in self.urls:
                add("url", norm, m.group())
            check_youtube_video_channel(norm, m.group())
            domain = norm.split("/")[0]
            if domain in self.domains and not _is_platform_domain(domain):
                add("domain", domain, m.group())

        # ── 4. Bare domain URLs (no scheme): facebook.com/page, instagram.com/x ──
        _bare_re = re.compile(
            r"(?<![/@\w.-])(?:www\.)?([a-zA-Z0-9](?:[a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?"
            r"(?:\.[a-zA-Z]{2,})+)"
            r"(/[^\s,;\)\]\"\'<>]*)?",
            re.IGNORECASE,
        )
        for m in _bare_re.finditer(url_scan_text):
            norm = normalize_url(m.group())
            if norm in self.urls:
                add("url", norm, m.group())
            check_youtube_video_channel(norm, m.group())
            domain = norm.split("/")[0].split("?")[0]
            if domain in self.domains and not _is_platform_domain(domain):
                add("domain", domain, m.group())

        # ── 5. @handles ──────────────────────────────────────────────────────
        _handle_re = re.compile(r"@([a-zA-Z][a-zA-Z0-9_]{3,})" + _HANDLE_BOUNDARY)
        for m in _handle_re.finditer(text):
            handle = "@" + m.group(1).lower()
            if handle in self.handles:
                add("handle", handle, m.group())

        return results


# ── CLI entry point ───────────────────────────────────────────────────────────


def _cli_main() -> None:
    import os
    sys.path.insert(0, os.path.dirname(__file__))
    from database import Database, DB_PATH

    logging.basicConfig(
        level=logging.WARNING,
        format="%(levelname)s: %(message)s",
    )

    if len(sys.argv) < 2:
        print("Usage: python matcher.py \"message text to check\"")
        sys.exit(1)

    text = " ".join(sys.argv[1:])

    with Database(DB_PATH) as db:
        db.create_schema()
        last_updated = db.get_metadata("last_updated")
        if not last_updated:
            print("ERROR: Database is empty. Run 'python updater.py' first.")
            sys.exit(1)
        m = Matcher()
        m.load_from_db(db)
        counts = db.count_tokens()

    print(f"DB last updated : {last_updated}")
    print(f"Tokens in DB    : {sum(counts.values())} "
          f"({', '.join(f'{t}={n}' for t, n in sorted(counts.items()))})")
    print(f"Checking        : {text!r}")
    print()

    results = m.check_message(text)
    if results:
        print(f"MATCHES FOUND ({len(results)}):")
        for r in results:
            print(f"  [{r.token_type:6s}] forbidden={r.token!r}  "
                  f"found_in={r.found_in!r}")
    else:
        print("No matches found — message appears clean.")


if __name__ == "__main__":
    _cli_main()
