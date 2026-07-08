import pytest
from database import Database
from matcher import Matcher


@pytest.fixture
def matcher():
    db = Database(":memory:")
    db.connect()
    db.create_schema()
    db.replace_all_tokens([
        # URLs
        ("https://t.me/weedsmokers", "t.me/weedsmokers", "url"),
        ("https://t.me/some_banned", "t.me/some_banned", "url"),
        ("https://youtube.com", "youtube.com", "url"),
        ("https://youtube.com/@listed_channel", "youtube.com/@listed_channel", "url"),
        ("https://facebook.com", "facebook.com", "url"),
        ("https://threads.com", "threads.com", "url"),
        # Domains. Platform routing domains may appear in old DBs, but matcher
        # must not use them as blanket bans.
        ("t.me", "t.me", "domain"),
        ("youtube.com", "youtube.com", "domain"),
        ("threads.com", "threads.com", "domain"),
        ("badsite.example", "badsite.example", "domain"),
        # Handles
        ("@weedsmokers raw", "@weedsmokers", "handle"),
        ("@bannedchan raw", "@bannedchan", "handle"),
        # Text names
        ("Testchan channel", "testchan", "text"),
        ("Запрещено", "запрещено", "text"),
        ("Scoped text phrase", "badactor network", "text"),
        ("Badactor", "badactor", "text"),
        ("Common word from old DB", "говорил", "text"),
        ("Common word from old DB", "проекта", "text"),
        ("Common word from old DB", "должен", "text"),
        ("Common word from old DB", "здесь", "text"),
        ("Common word from old DB", "группа", "text"),
        ("Common word from old DB", "группе", "text"),
        ("Common word from old DB", "группу", "text"),
        ("Common word from old DB", "группы", "text"),
        ("Common word from old DB", "сразу", "text"),
        ("Common word from old DB", "грэм", "text"),
        ("Common word from old DB", "нему", "text"),
        ("Common word from old DB", "сначала", "text"),
        ("Common word from old DB", "только", "text"),
        ("Common word from old DB", "один", "text"),
        ("Common word from old DB", "context", "text"),
        ("Short common word from old DB", "понятно", "text"),
        ("Short common word from old DB", "правда", "text"),
    ])
    m = Matcher()
    m.load_from_db(db)
    db.close()
    return m


# ── Handle matching ───────────────────────────────────────────────────────────

def test_handle_exact_match(matcher):
    r = matcher.check_message("Follow @weedsmokers for news")
    assert any(x.token_type == "handle" and x.token == "@weedsmokers" for x in r)


def test_handle_case_insensitive(matcher):
    r = matcher.check_message("Follow @Weedsmokers")
    assert any(x.token_type == "handle" and x.token == "@weedsmokers" for x in r)


def test_handle_not_matched_unknown(matcher):
    r = matcher.check_message("Follow @totally_random_user")
    assert not any(x.token_type == "handle" for x in r)


def test_tme_url_token_also_matches_at_handle(matcher):
    # DB source often stores Telegram channels as t.me/name URL tokens only.
    # Users still mention them as @name, and forwarded origin can expose both.
    r = matcher.check_message("Follow @some_banned")
    assert any(x.token_type == "handle" and x.token == "@some_banned" for x in r)


def test_handle_does_not_prefix_match_when_extended(matcher):
    assert matcher.check_message("Follow @some_banned_extra") == []
    assert matcher.check_message("Follow @some_banned1") == []
    # Cyrillic suffixes are common in parody/test strings and must not let the
    # ASCII Telegram handle regex stop early and match the forbidden prefix.
    assert matcher.check_message("Follow @some_bannedо") == []


def test_handle_matches_before_punctuation(matcher):
    r = matcher.check_message("Follow @some_banned, please")
    assert any(x.token_type == "handle" and x.token == "@some_banned" for x in r)


# ── URL matching ──────────────────────────────────────────────────────────────

def test_full_https_url(matcher):
    r = matcher.check_message("See https://t.me/weedsmokers now")
    assert any(x.token_type == "url" and "weedsmokers" in x.token for x in r)


def test_bare_tme_link(matcher):
    r = matcher.check_message("See t.me/weedsmokers today")
    assert any(x.token_type == "url" for x in r)


def test_tme_link_does_not_prefix_match_when_extended(matcher):
    assert matcher.check_message("See t.me/weedsmokers_extra") == []
    assert matcher.check_message("See t.me/weedsmokers1") == []
    assert matcher.check_message("See t.me/weedsmokersо") == []


def test_tme_channel_post_still_matches_channel(matcher):
    r = matcher.check_message("See t.me/weedsmokers/123")
    assert any(x.token_type == "url" and x.token == "t.me/weedsmokers" for x in r)


def test_platform_domain_does_not_blanket_match_tme(matcher):
    r = matcher.check_message("Check https://t.me/somethingelse")
    assert not any(x.token_type == "domain" and x.token == "t.me" for x in r)
    assert not any(x.token_type == "url" for x in r)


def test_non_platform_domain_match(matcher):
    r = matcher.check_message("Check https://badsite.example/some/path")
    assert any(x.token_type == "domain" and x.token == "badsite.example" for x in r)


def test_youtube_domain_not_matched(matcher):
    # youtube.com is a platform — sharing a YouTube link should not trigger
    # a domain match (only a specific forbidden URL would match)
    matcher.youtube_resolver = lambda norm: set()
    r = matcher.check_message("Watch https://youtube.com/watch?v=abc123")
    assert not any(x.token_type == "domain" and x.token == "youtube.com" for x in r)


def test_threads_domain_not_matched(matcher):
    # Threads is a platform: only specific listed profiles/posts should match,
    # not every random threads.com URL because the bare domain appeared in DB.
    r = matcher.check_message("https://www.threads.com/@serhii_borona/post/DabMf8RAGwW")
    assert r == []


def test_youtube_channel_url_token_also_matches_at_handle(matcher):
    r = matcher.check_message("Watch @listed_channel")
    assert any(x.token_type == "handle" and x.token == "@listed_channel" for x in r)


def test_youtube_watch_url_matches_listed_channel_url(matcher):
    matcher.youtube_resolver = lambda norm: {"youtube.com/@listed_channel", "@listed_channel"}
    r = matcher.check_message("Watch https://www.youtube.com/watch?v=abc123")
    assert any(x.token_type == "url" and x.token == "youtube.com/@listed_channel" for x in r)
    assert not any(x.token_type == "handle" and x.token == "@listed_channel" for x in r)


def test_youtube_watch_url_matches_handle_when_only_handle_listed(matcher):
    matcher.urls.discard("youtube.com/@listed_channel")
    matcher.youtube_resolver = lambda norm: {"youtube.com/@listed_channel", "@listed_channel"}
    r = matcher.check_message("Watch https://www.youtube.com/watch?v=abc123")
    assert any(x.token_type == "handle" and x.token == "@listed_channel" for x in r)


def test_youtube_watch_url_clean_when_channel_unlisted(matcher):
    matcher.youtube_resolver = lambda norm: {"youtube.com/@other_channel", "@other_channel"}
    r = matcher.check_message("Watch https://www.youtube.com/watch?v=abc123")
    assert r == []


def test_youtube_channel_html_extracts_owner_handle_only():
    from matcher import _youtube_channel_indicators_from_html

    html = (
        '{"ownerProfileUrl":"https://www.youtube.com/@listed_channel",'
        '"canonicalBaseUrl":"/@recommended_bad",'
        '"browseId":"UCabcdefghijklmnopqrstuv"}'
    )
    indicators = _youtube_channel_indicators_from_html(html)
    assert "@listed_channel" in indicators
    assert "youtube.com/@listed_channel" in indicators
    assert "@recommended_bad" not in indicators
    assert "youtube.com/channel/ucabcdefghijklmnopqrstuv" not in indicators


def test_youtube_oembed_extracts_author_url(monkeypatch):
    from io import BytesIO
    from matcher import _youtube_channel_indicators_from_oembed

    class Response(BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return None

    def fake_urlopen(req, timeout):
        return Response(b'{"author_url":"https://www.youtube.com/@ezdets"}')

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    indicators = _youtube_channel_indicators_from_oembed("youtu.be/3xq6bpy-4bE")
    assert indicators == {"youtube.com/@ezdets", "@ezdets"}


def test_bare_platform_url_tokens_do_not_match(matcher):
    assert matcher.check_message("Youtube.com") == []
    assert matcher.check_message("https://youtube.com") == []
    assert matcher.check_message("facebook.com") == []
    assert matcher.check_message("threads.com") == []


# ── Text name matching ────────────────────────────────────────────────────────

def test_single_word_text_tokens_are_ignored(matcher):
    assert matcher.check_message("Follow Testchan for news") == []


def test_text_cyrillic(matcher):
    assert matcher.check_message("Подпишитесь на Запрещено") == []


def test_text_phrase_tokens_are_ignored(matcher):
    assert matcher.check_message("I watch Badactor Network every day") == []


def test_text_name_no_substring_match(matcher):
    # "badactor" should NOT match inside "badactornews" (substring only)
    r = matcher.check_message("I watch badactornews all day")
    assert not any(x.token_type == "text" and x.token == "badactor" for x in r)


# ── Clean messages ────────────────────────────────────────────────────────────

def test_clean_message_no_match(matcher):
    assert matcher.check_message("Hello world, nothing to see here!") == []


def test_common_russian_chat_words_from_old_db_do_not_match(matcher):
    assert matcher.check_message(
        "Грэм говорил про проекта, должен здесь в группу сразу к нему. "
        "Сначала только один context. Правда, понятно."
    ) == []


def test_empty_string(matcher):
    assert matcher.check_message("") == []


def test_none(matcher):
    assert matcher.check_message(None) == []


# ── Deduplication ─────────────────────────────────────────────────────────────

def test_no_duplicate_results_same_token(matcher):
    r = matcher.check_message("@weedsmokers and @weedsmokers again")
    handle_hits = [x for x in r if x.token_type == "handle" and x.token == "@weedsmokers"]
    assert len(handle_hits) == 1


def test_no_duplicate_domain_from_two_urls(matcher):
    # Two different URLs on the same forbidden domain → domain matched once
    r = matcher.check_message(
        "https://badsite.example/page1 and https://badsite.example/page2"
    )
    domain_hits = [x for x in r if x.token_type == "domain" and x.token == "badsite.example"]
    assert len(domain_hits) == 1


# ── Multiple matches ──────────────────────────────────────────────────────────

def test_multiple_different_violations(matcher):
    r = matcher.check_message("@weedsmokers posted https://t.me/some_banned")
    types = {x.token_type for x in r}
    # At minimum handle + url should both trigger
    assert "handle" in types
    assert "url" in types


# ── Forwarded channel simulation ──────────────────────────────────────────────

def test_forwarded_channel_appended(matcher):
    # bot.py appends "@channel_username" to the content string
    # Simulate that here by including it in the text
    r = matcher.check_message("Some content here @weedsmokers")
    assert any(x.token_type == "handle" for x in r)


# ── Edge cases ────────────────────────────────────────────────────────────────

def test_long_message_truncated(matcher):
    # 5000-char message should still work (truncated to 4096)
    long_msg = "x" * 4500 + " @weedsmokers"
    # The @weedsmokers is beyond char 4096, so it should NOT match
    r = matcher.check_message(long_msg)
    assert not any(x.token_type == "handle" for x in r)


def test_tme_with_at_in_path(matcher):
    # t.me/@weedsmokers (@ in path) should still match t.me/weedsmokers URL
    r = matcher.check_message("See t.me/@weedsmokers")
    assert any(x.token_type == "url" and "weedsmokers" in x.token for x in r)


def test_spaced_tme_link_matches_exact_url(matcher):
    r = matcher.check_message("See t . me / weedsmokers")
    assert any(x.token_type == "url" and x.token == "t.me/weedsmokers" for x in r)


def test_telegram_me_alias_matches_tme_url(matcher):
    r = matcher.check_message("See telegram.me/weedsmokers")
    assert any(x.token_type == "url" and x.token == "t.me/weedsmokers" for x in r)


def test_spaced_unknown_tme_link_does_not_match_platform_domain(matcher):
    r = matcher.check_message("See t . me / totally_random")
    assert r == []


def test_bare_facebook_specific_url_match_without_blanket_domain(matcher):
    matcher.urls.add("facebook.com/specific.page")
    matcher.domains.add("facebook.com")  # should still not blanket-match others
    hit = matcher.check_message("facebook . com / specific.page")
    miss = matcher.check_message("facebook.com/normal.friend")
    assert any(x.token_type == "url" and x.token == "facebook.com/specific.page" for x in hit)
    assert miss == []
