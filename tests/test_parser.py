import pytest
from parser import normalize_url, parse_cell_to_tokens


# ── normalize_url ────────────────────────────────────────────────────────────

def test_normalize_strips_https():
    assert normalize_url("https://example.com/path") == "example.com/path"


def test_normalize_strips_http():
    assert normalize_url("http://example.com/path") == "example.com/path"


def test_normalize_strips_www():
    assert normalize_url("https://www.example.com/") == "example.com"


def test_normalize_trailing_slash():
    assert normalize_url("https://example.com/path/") == "example.com/path"


def test_normalize_trailing_punct():
    assert normalize_url("https://example.com/path.") == "example.com/path"
    assert normalize_url("https://example.com/path,") == "example.com/path"


def test_normalize_collapses_spaces():
    # Broken URLs like "youtube.com/ xxxxx" should collapse
    assert normalize_url("youtube.com/ xxxxx") == "youtube.com/xxxxx"


def test_normalize_lowercase():
    assert normalize_url("HTTPS://EXAMPLE.COM/PATH") == "example.com/path"


def test_normalize_ftp():
    assert normalize_url("ftp://files.example.com/") == "files.example.com"


# ── parse_cell_to_tokens ─────────────────────────────────────────────────────

def _types_tokens(tokens):
    """Return set of (type, token) tuples for easy assertion."""
    return {(t, tok) for _, tok, t in tokens}


def test_cell_http_url():
    tokens = parse_cell_to_tokens("https://t.me/weedsmokers")
    tt = _types_tokens(tokens)
    assert ("url", "t.me/weedsmokers") in tt
    assert ("domain", "t.me") not in tt


def test_cell_bare_tme():
    tokens = parse_cell_to_tokens("t.me/weedsmokers")
    tt = _types_tokens(tokens)
    assert ("url", "t.me/weedsmokers") in tt
    assert ("domain", "t.me") not in tt


def test_cell_tme_with_at_in_path():
    # t.me/@channel_name — @ should be stripped from path
    tokens = parse_cell_to_tokens("t.me/@weedsmokers")
    tt = _types_tokens(tokens)
    assert ("url", "t.me/weedsmokers") in tt


def test_cell_handle():
    tokens = parse_cell_to_tokens("@weedsmokers")
    tt = _types_tokens(tokens)
    assert ("handle", "@weedsmokers") in tt


def test_cell_handle_uppercase_normalized():
    tokens = parse_cell_to_tokens("@Weedsmokers")
    tt = _types_tokens(tokens)
    assert ("handle", "@weedsmokers") in tt


def test_cell_youtube_bare():
    tokens = parse_cell_to_tokens("youtube.com/channel/UCxxxxxx")
    tt = _types_tokens(tokens)
    assert ("url", "youtube.com/channel/ucxxxxxx") in tt
    # youtube.com is a platform domain — full URL stored but bare domain is not
    assert ("domain", "youtube.com") not in tt


def test_cell_bare_platform_host_not_stored_as_url_or_domain():
    tokens = parse_cell_to_tokens("Youtube.com")
    tt = _types_tokens(tokens)
    assert ("url", "youtube.com") not in tt
    assert ("domain", "youtube.com") not in tt


def test_cell_youtube_with_www():
    tokens = parse_cell_to_tokens("www.youtube.com/c/testchannel")
    tt = _types_tokens(tokens)
    assert ("url", "youtube.com/c/testchannel") in tt


def test_cell_threads_profile_does_not_store_bare_domain():
    tokens = parse_cell_to_tokens("www.threads.com/@katolik_life")
    tt = _types_tokens(tokens)
    assert ("url", "threads.com/@katolik_life") in tt
    assert ("domain", "threads.com") not in tt


def test_cell_youtube_watch_does_not_create_watch_text_token():
    tokens = parse_cell_to_tokens("https://youtube.com/watch?v=dQw4w9WgXcQ")
    tt = _types_tokens(tokens)
    assert ("url", "youtube.com/watch?v=dqw4w9wgxcq") in tt
    assert ("text", "watch") not in tt


def test_common_web_path_word_watch_is_stopword():
    tokens = parse_cell_to_tokens("watch context")
    tt = _types_tokens(tokens)
    assert ("text", "watch") not in tt
    assert ("text", "context") not in tt


def test_common_russian_chat_words_are_stopwords():
    tokens = parse_cell_to_tokens(
        "говорил проекта должен здесь группа группе группу группы сразу грэм нему "
        "сначала только один проблема работает сообщение тригернулся плиз"
    )
    tt = _types_tokens(tokens)
    assert ("text", "говорил") not in tt
    assert ("text", "проекта") not in tt
    assert ("text", "должен") not in tt
    assert ("text", "здесь") not in tt
    assert ("text", "группа") not in tt
    assert ("text", "группе") not in tt
    assert ("text", "группу") not in tt
    assert ("text", "группы") not in tt
    assert ("text", "сразу") not in tt
    assert ("text", "грэм") not in tt
    assert ("text", "нему") not in tt
    assert ("text", "сначала") not in tt
    assert ("text", "только") not in tt
    assert ("text", "один") not in tt
    assert ("text", "проблема") not in tt
    assert ("text", "работает") not in tt
    assert ("text", "сообщение") not in tt
    assert ("text", "тригернулся") not in tt
    assert ("text", "плиз") not in tt
    assert parse_cell_to_tokens("понятно правда") == []


def test_cell_latin_text_name():
    tokens = parse_cell_to_tokens("Badactor channel")
    tt = _types_tokens(tokens)
    assert ("text", "badactor") not in tt
    # "channel" is a stopword — should not appear
    assert ("text", "channel") not in tt


def test_cell_cyrillic_text():
    tokens = parse_cell_to_tokens("Запрещено")
    tt = _types_tokens(tokens)
    assert ("text", "запрещено") not in tt


def test_cell_mixed_cyrillic_latin():
    tokens = parse_cell_to_tokens("Запрещено (Badactor)")
    tt = _types_tokens(tokens)
    assert ("text", "запрещено badactor") not in tt
    assert ("text", "badactor") not in tt
    assert ("text", "запрещено") not in tt


def test_cell_empty():
    assert parse_cell_to_tokens("") == []


def test_cell_placeholder_dash():
    assert parse_cell_to_tokens("—") == []
    assert parse_cell_to_tokens("–") == []
    assert parse_cell_to_tokens("-") == []


def test_cell_na():
    assert parse_cell_to_tokens("N/A") == []
    assert parse_cell_to_tokens("н/д") == []


def test_cell_deduplicates_same_token():
    # Same URL mentioned twice in same cell
    tokens = parse_cell_to_tokens(
        "https://t.me/weedsmokers and also https://t.me/weedsmokers"
    )
    url_tokens = [tok for _, tok, t in tokens if t == "url" and tok == "t.me/weedsmokers"]
    assert len(url_tokens) == 1


def test_cell_multiple_handles():
    tokens = parse_cell_to_tokens("@handle_one, @handle_two")
    tt = _types_tokens(tokens)
    assert ("handle", "@handle_one") in tt
    assert ("handle", "@handle_two") in tt


def test_cell_short_words_ignored():
    # Words shorter than MIN_TEXT_LEN=4 should not become text tokens
    tokens = parse_cell_to_tokens("go to war")
    text_tokens = [tok for _, tok, t in tokens if t == "text"]
    assert "go" not in text_tokens
    assert "to" not in text_tokens
    assert "war" not in text_tokens  # 3 chars — below threshold


def test_cell_full_url_plus_handle():
    tokens = parse_cell_to_tokens("https://t.me/weedsmokers @weedsmokers")
    tt = _types_tokens(tokens)
    assert ("url", "t.me/weedsmokers") in tt
    assert ("handle", "@weedsmokers") in tt


def test_cell_spaced_tme_url():
    tokens = parse_cell_to_tokens("t . me / weedsmokers")
    tt = _types_tokens(tokens)
    assert ("url", "t.me/weedsmokers") in tt
    assert ("domain", "t.me") not in tt


def test_cell_telegram_me_alias():
    tokens = parse_cell_to_tokens("telegram.me/weedsmokers")
    tt = _types_tokens(tokens)
    assert ("url", "t.me/weedsmokers") in tt
    assert ("domain", "telegram.me") not in tt


def test_cell_spaced_facebook_specific_url_no_domain():
    tokens = parse_cell_to_tokens("facebook . com / specific.page")
    tt = _types_tokens(tokens)
    assert ("url", "facebook.com/specific.page") in tt
    assert ("domain", "facebook.com") not in tt
