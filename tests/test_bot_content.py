from types import SimpleNamespace

import bot
from database import Database
from matcher import Matcher


def _msg(text=None, caption=None, forward_origin=None):
    return SimpleNamespace(text=text, caption=caption, forward_origin=forward_origin)


def _chat(username=None, title=None):
    return SimpleNamespace(username=username, title=title)


def _matcher_with(tokens):
    db = Database(":memory:")
    db.connect()
    db.create_schema()
    db.replace_all_tokens(tokens)
    matcher = Matcher()
    matcher.load_from_db(db)
    db.close()
    return matcher


def test_extract_content_adds_forward_channel_tme_url_for_url_only_tokens():
    msg = _msg(
        text="forwarded text",
        forward_origin=SimpleNamespace(chat=_chat(username="weedsmokers", title="Weed Smokers")),
    )

    content = bot._extract_content(msg)

    assert "@weedsmokers" in content
    assert "t.me/weedsmokers" in content

    matcher = _matcher_with([("https://t.me/weedsmokers", "t.me/weedsmokers", "url")])
    assert any(r.token_type == "url" and r.token == "t.me/weedsmokers" for r in matcher.check_message(content))


def test_extract_content_handles_message_origin_chat_sender_chat():
    msg = _msg(
        text="forwarded text",
        forward_origin=SimpleNamespace(sender_chat=_chat(username="weedsmokers", title="Weed Smokers")),
    )

    content = bot._extract_content(msg)

    assert "@weedsmokers" in content
    assert "t.me/weedsmokers" in content
    assert "Weed Smokers" in content
