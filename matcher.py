"""
matcher.py — Extract tokens from a Telegram message and match against the DB.

Also works as a standalone CLI tool:
    python matcher.py "message text to check"
    python matcher.py "@weedsmokers shared this"
"""

from __future__ import annotations

import logging
import re
import sys
import unicodedata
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
            if (handle := _telegram_url_to_handle(url)) is not None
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

        # ── 1. Full http/https URLs ──────────────────────────────────────────
        _http_re = re.compile(r"https?://[^\s,;\)\]\"\'<>]+", re.IGNORECASE)
        for m in _http_re.finditer(url_scan_text):
            raw = m.group().rstrip(".,;)\"'")
            norm = normalize_url(raw)
            if norm in self.urls:
                add("url", norm, raw)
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
