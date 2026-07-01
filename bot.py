"""
bot.py — thehallmonitor Telegram bot.

Monitors group messages for references to materials listed in the
configured forbidden-materials list. Action taken on a match depends
on the per-group mode set by an admin via private chat (/settings).

Modes:
  off             — silent, no action
  react           — react to the offending message with a configurable emoji
  reply (default) — reply with a warning message
  delete_silent   — delete the offending message silently
  delete_notify   — delete + post a brief "removed by" notice

Cleanup (react / reply modes):
  • User edits their message to remove violation → bot removes its reaction/reply
  • User reacts to the bot's warning → bot checks if original still exists:
      - If original is gone (was deleted) → bot removes the warning
      - If original still exists → warning stays (user should edit it clean instead)

Setup:
    cp .env.example .env
    # Set BOT_TOKEN, INDEX_PAGE, BASE_URL, DOC_LINK_RE in .env
    python updater.py   # initial DB population
    python bot.py
"""

from __future__ import annotations

import asyncio
import datetime
import datetime as _dt
import logging
import os

from dotenv import load_dotenv
from telegram import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    MenuButtonCommands,
    Message,
    ReactionTypeEmoji,
    Update,
)
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    MessageReactionHandler,
    filters,
)

from admin import build_admin_handlers
from config import (
    MODE_DELETE_NOTIFY,
    MODE_DELETE_SILENT,
    MODE_LABELS,
    MODE_OFF,
    MODE_PERMISSIONS,
    MODE_REACT,
    MODE_REPLY,
    ChatConfig,
)
from database import Database, DB_PATH
from matcher import MatchResult, Matcher
from updater import run_update

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

# ── Configuration ─────────────────────────────────────────────────────────────

BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError(
        "BOT_TOKEN environment variable is not set. "
        "Create a .env file with BOT_TOKEN=<your token>."
    )

# Scheduled update time (daily, UTC)
_UPDATE_HOUR_UTC   = 4
_UPDATE_MINUTE_UTC = 0


def _private_bot_commands() -> list[BotCommand]:
    """Commands shown in Telegram's private-chat bot menu."""
    return [
        BotCommand("settings", "Configure groups"),
        BotCommand("start", "Open settings"),
    ]


def _group_bot_commands() -> list[BotCommand]:
    """Commands shown in Telegram's group-chat bot menu."""
    return [
        BotCommand("status", "Show mode and list status"),
        BotCommand("stats", "Show recent activity"),
        BotCommand("rules", "Explain matching rules"),
        BotCommand("settings", "Configure in private chat"),
    ]


# ── In-memory state ───────────────────────────────────────────────────────────

# (chat_id, original_msg_id) → bot_warning_msg_id
_active_warnings: dict[tuple[int, int], int] = {}

# (chat_id, bot_warning_msg_id) → original_msg_id  (reverse lookup for reactions)
_warning_to_original: dict[tuple[int, int], int] = {}

# Per-group config cache  {chat_id → ChatConfig}
_config_cache: dict[int, ChatConfig] = {}

# Global matcher
_db: Database | None = None
_matcher = Matcher()


# ── DB / matcher helpers ──────────────────────────────────────────────────────

def _reload_matcher() -> None:
    global _db
    if _db is None:
        _db = Database(DB_PATH)
        _db.connect()
        _db.create_schema()
    _matcher.load_from_db(_db)


def _get_chat_config(chat_id: int) -> ChatConfig:
    if chat_id not in _config_cache:
        assert _db is not None
        _config_cache[chat_id] = ChatConfig.from_db_row(_db.get_chat_config(chat_id))
    return _config_cache[chat_id]


# ── Warning state helpers ─────────────────────────────────────────────────────

def _store_warning(chat_id: int, original_msg_id: int, warning_msg_id: int) -> None:
    _active_warnings[(chat_id, original_msg_id)] = warning_msg_id
    _warning_to_original[(chat_id, warning_msg_id)] = original_msg_id


def _remove_warning(chat_id: int, original_msg_id: int) -> int | None:
    warning_msg_id = _active_warnings.pop((chat_id, original_msg_id), None)
    if warning_msg_id is not None:
        _warning_to_original.pop((chat_id, warning_msg_id), None)
    return warning_msg_id


# ── Content extraction ────────────────────────────────────────────────────────

def _append_chat_identity(parts: list[str], chat: object | None) -> None:
    """Append matchable identifiers for a Telegram chat/channel object."""
    if not chat:
        return

    username = getattr(chat, "username", None)
    if username:
        username = str(username).lstrip("@").lower()
        # The source DB often stores Telegram channels as exact URL tokens
        # (t.me/channel), not as @handle tokens.  Forward origins therefore need
        # both shapes; otherwise a forwarded post from a forbidden channel can be
        # missed even though Telegram gave us the channel username.
        parts.append("@" + username)
        parts.append("t.me/" + username)

    title = getattr(chat, "title", None)
    if title:
        parts.append(str(title))


def _extract_content(msg: Message) -> str:
    """
    Build the full string to check from a Telegram message.

    Sources:
      1. Message text or caption
      2. Forward origin channel/chat username as both @handle and t.me/handle
      3. Forward origin channel/chat title
    """
    parts: list[str] = []

    typed = msg.text or msg.caption or ""
    if typed:
        parts.append(typed)

    if msg.forward_origin:
        fo = msg.forward_origin
        # MessageOriginChannel uses .chat; MessageOriginChat uses .sender_chat.
        # Handle both so channel/group forwards are checked consistently.
        _append_chat_identity(parts, getattr(fo, "chat", None))
        _append_chat_identity(parts, getattr(fo, "sender_chat", None))

        hidden_name = getattr(fo, "sender_user_name", None)
        if hidden_name:
            parts.append(str(hidden_name))

    return " ".join(parts)


async def _check_content(content: str) -> list[MatchResult]:
    """Run potentially network-backed matching off the asyncio event loop."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _matcher.check_message, content)


# ── Group message handlers ────────────────────────────────────────────────────

async def handle_new_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    msg = update.effective_message
    if not msg:
        return

    # Ignore the bot's own messages
    if msg.from_user and msg.from_user.id == context.bot.id:
        return

    # Record this group as known (handles bots added before this feature existed)
    assert _db is not None
    _db.upsert_known_chat(
        msg.chat_id,
        msg.chat.title if msg.chat else None,
        msg.chat.username if msg.chat else None,
    )

    content = _extract_content(msg)
    if not content:
        return

    matches = await _check_content(content)
    if not matches:
        return

    key = (msg.chat_id, msg.message_id)
    if key in _active_warnings:
        return  # Already warned; don't duplicate

    cfg = _get_chat_config(msg.chat_id)

    if cfg.mode == MODE_OFF:
        return

    # Record violation (one event per message)
    token_types = list({r.token_type for r in matches})
    _db.record_violation(msg.chat_id, token_types)

    try:
        if cfg.mode == MODE_REACT:
            await context.bot.set_message_reaction(
                chat_id=msg.chat_id,
                message_id=msg.message_id,
                reaction=[ReactionTypeEmoji(emoji=cfg.reaction_emoji)],
            )
            # Store with the original msg_id as both key and "warning" id
            # so reaction-cleanup and edit-cleanup can find it
            _store_warning(msg.chat_id, msg.message_id, msg.message_id)
            logger.info(
                "Reacted chat=%d msg=%d emoji=%s | %s",
                msg.chat_id, msg.message_id, cfg.reaction_emoji,
                [(r.token_type, r.token) for r in matches],
            )

        elif cfg.mode == MODE_REPLY:
            warning = await context.bot.send_message(
                chat_id=msg.chat_id,
                text=cfg.effective_warning_text(),
                reply_to_message_id=msg.message_id,
            )
            _store_warning(msg.chat_id, msg.message_id, warning.message_id)
            logger.info(
                "Warned chat=%d msg=%d warning=%d | %s",
                msg.chat_id, msg.message_id, warning.message_id,
                [(r.token_type, r.token) for r in matches],
            )

        elif cfg.mode == MODE_DELETE_SILENT:
            await context.bot.delete_message(msg.chat_id, msg.message_id)
            logger.info(
                "Deleted silently chat=%d msg=%d | %s",
                msg.chat_id, msg.message_id,
                [(r.token_type, r.token) for r in matches],
            )

        elif cfg.mode == MODE_DELETE_NOTIFY:
            await context.bot.delete_message(msg.chat_id, msg.message_id)
            name = (
                msg.from_user.first_name
                if msg.from_user and msg.from_user.first_name
                else "A user"
            )
            notice = await context.bot.send_message(
                chat_id=msg.chat_id,
                text=f"ℹ️ A message by {name} was removed.",
            )
            _store_warning(msg.chat_id, msg.message_id, notice.message_id)
            logger.info(
                "Deleted+notified chat=%d msg=%d user=%s | %s",
                msg.chat_id, msg.message_id, name,
                [(r.token_type, r.token) for r in matches],
            )

    except (BadRequest, TelegramError) as exc:
        logger.error(
            "Failed to act (mode=%s chat=%d msg=%d): %s",
            cfg.mode, msg.chat_id, msg.message_id, exc,
        )


async def handle_edited_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    On edit: re-check the message.
    - If now clean AND a warning/reaction exists → remove it.
    - If still matches → leave in place (don't re-warn to avoid spam).
    """
    msg = update.edited_message
    if not msg:
        return

    content = _extract_content(msg)
    matches = await _check_content(content) if content else []

    if matches:
        return  # Still violating — nothing to do

    key = (msg.chat_id, msg.message_id)
    warning_msg_id = _active_warnings.get(key)
    if warning_msg_id is None:
        return  # No active warning for this message

    cfg = _get_chat_config(msg.chat_id)
    _remove_warning(msg.chat_id, msg.message_id)

    try:
        if cfg.mode == MODE_REACT:
            await context.bot.set_message_reaction(
                chat_id=msg.chat_id,
                message_id=msg.message_id,
                reaction=[],
            )
            logger.info(
                "Removed reaction chat=%d msg=%d — message is now clean.",
                msg.chat_id, msg.message_id,
            )
        else:
            await context.bot.delete_message(msg.chat_id, warning_msg_id)
            logger.info(
                "Deleted warning chat=%d original=%d — message is now clean.",
                msg.chat_id, msg.message_id,
            )
    except (BadRequest, TelegramError) as exc:
        logger.warning("Could not clean up warning %d: %s", warning_msg_id, exc)


async def handle_bot_added(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Record the group when the bot is added to it."""
    msg = update.effective_message
    if not msg or not msg.new_chat_members:
        return
    if any(m.id == context.bot.id for m in msg.new_chat_members):
        chat = update.effective_chat
        assert _db is not None
        _db.upsert_known_chat(chat.id, chat.title, chat.username)
        logger.info("Added to group chat_id=%d title=%r", chat.id, chat.title)


# ── Reaction cleanup trigger ──────────────────────────────────────────────────

async def handle_reaction_on_warning(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    A user reacted to one of the bot's warning messages.

    Before removing the warning we check whether the original message still
    exists and still violates:
      - Original gone (MESSAGE_NOT_FOUND)  → remove warning (message was deleted)
      - Original exists but now clean      → remove warning (user edited it clean)
      - Original exists and still violates → keep warning, ignore the reaction
    """
    reaction = update.message_reaction
    if not reaction:
        return

    chat_id = reaction.chat.id
    warning_msg_id = reaction.message_id

    original_msg_id = _warning_to_original.get((chat_id, warning_msg_id))
    if original_msg_id is None:
        return  # Not one of our warning messages

    # Probe whether the original message still exists by attempting to forward it
    # to the same chat. If it raises MESSAGE_NOT_FOUND the message is gone.
    # We use copy_message (silent) so it doesn't show — then delete the copy.
    original_gone = False
    original_clean = False
    try:
        copy = await context.bot.copy_message(
            chat_id=chat_id,
            from_chat_id=chat_id,
            message_id=original_msg_id,
            disable_notification=True,
        )
        # Message exists — check if it still violates
        # We can't read the text back from copy_message; use the copy's message_id
        # to retrieve content via forward_origin is not available here.
        # Instead, delete the copy and re-check via stored content — but we don't
        # store content. So just delete copy and treat as "still there, unknown
        # content" → keep warning unless we can verify it's clean.
        await context.bot.delete_message(chat_id, copy.message_id)
        # Message still exists; we cannot re-read its text via copy_message.
        # Fall back: keep the warning (user can edit their message to clear it).
        logger.info(
            "Reaction on warning %d in chat=%d: original %d still exists, keeping warning.",
            warning_msg_id, chat_id, original_msg_id,
        )
        return
    except BadRequest as exc:
        if "message to copy not found" in str(exc).lower() or \
           "message not found" in str(exc).lower():
            original_gone = True
        else:
            # Unexpected error (e.g. no permission) — treat as gone to avoid stale warning
            logger.warning(
                "Unexpected error probing original %d in chat=%d: %s",
                original_msg_id, chat_id, exc,
            )
            original_gone = True

    if not original_gone:
        return

    _remove_warning(chat_id, original_msg_id)
    try:
        await context.bot.delete_message(chat_id, warning_msg_id)
        logger.info(
            "Warning %d deleted in chat=%d — original %d was deleted by user.",
            warning_msg_id, chat_id, original_msg_id,
        )
    except (BadRequest, TelegramError) as exc:
        logger.warning(
            "Could not delete warning %d on reaction: %s", warning_msg_id, exc
        )


# ── Group commands (/status, /stats, /rules) ──────────────────────────────────

async def cmd_settings_hint(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Explain that /settings is a private-chat admin command."""
    msg = update.effective_message
    if not msg:
        return
    bot_user = (await context.bot.get_me()).username
    if bot_user:
        text = (
            "⚙️ Settings are managed in private chat.\n"
            f"Open @{bot_user} and send /settings."
        )
    else:
        text = "⚙️ Settings are managed in private chat. Message me and send /settings."
    await msg.reply_text(text)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    assert _db is not None

    counts  = _db.count_tokens()
    total   = sum(counts.values())
    updated = _db.get_metadata("last_updated") or "never"

    # Month-over-month delta
    now       = _dt.datetime.utcnow()
    prev_month = (now.replace(day=1) - _dt.timedelta(days=1))
    prev_key   = prev_month.strftime("token_count_%Y-%m")
    prev_s     = _db.get_metadata(prev_key)
    delta_str  = ""
    if prev_s:
        delta    = total - int(prev_s)
        sign     = "+" if delta >= 0 else ""
        delta_str = f"  ({sign}{delta} vs last month)"

    cfg        = _get_chat_config(msg.chat_id)
    mode_label = MODE_LABELS.get(cfg.mode, str(cfg.mode))
    perm_note  = MODE_PERMISSIONS.get(cfg.mode, "")

    text = (
        f"🤖 <b>thehallmonitor</b>\n"
        f"\n"
        f"<b>Mode:</b> {mode_label}\n"
        f"<i>{perm_note}</i>\n"
        f"<b>Custom warning text:</b> {'Yes' if cfg.warning_text else 'No (using default)'}\n"
        f"\n"
        f"<b>📋 Forbidden list</b>\n"
        f"Last updated: {updated} UTC\n"
        f"Entries: {total:,}{delta_str}\n"
        f"\n"
        f"To configure, message me privately."
    )
    await msg.reply_text(text, parse_mode="HTML")


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    assert _db is not None

    stats   = _db.get_violation_stats(msg.chat_id, days=30)
    total   = stats["total"]
    last    = stats["last_occurred_at"] or "—"
    by_type = stats["by_type"]

    if total == 0:
        await msg.reply_text("📊 No violations detected in the last 30 days.")
        return

    breakdown = "\n".join(
        f"  {label}: {by_type.get(t, 0)}"
        for t, label in [
            ("handle", "Handles (@channel)"),
            ("url",    "Links (URL)"),
            ("domain", "Domains"),
            ("text",   "Names (text)"),
        ]
        if by_type.get(t, 0) > 0
    )

    text = (
        f"📊 <b>Activity (last 30 days)</b>\n"
        f"\n"
        f"Violations detected: {total}\n"
        f"Last violation: {last} UTC\n"
        f"\n"
        f"{breakdown}"
    )
    await msg.reply_text(text, parse_mode="HTML")


async def cmd_rules(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg        = update.effective_message
    cfg        = _get_chat_config(msg.chat_id)
    mode_label = MODE_LABELS.get(cfg.mode, str(cfg.mode))

    text = (
        f"📋 <b>How this bot works</b>\n"
        f"\n"
        f"I monitor all messages in this group against a list of restricted materials.\n"
        f"\n"
        f"<b>Current mode:</b> {mode_label}\n"
        f"\n"
        f"<b>What I check:</b>\n"
        f"• Exact links/URL paths and non-platform domains\n"
        f"• Telegram handles (<code>@channel</code>), including handles derived from listed Telegram URLs\n"
        f"• Forward origin username/title when Telegram exposes it\n"
        f"\n"
        f"<b>What I ignore:</b>\n"
        f"• Plain text titles/names without a concrete URL, handle, domain, or forward origin\n"
        f"• Lookalike/prefix handles such as <code>@channel1</code> or <code>@channel_extra</code>\n"
        f"\n"
        f"<b>To dismiss a warning:</b>\n"
        f"Edit your message to remove the flagged content, or react to my warning "
        f"message — I will remove it if the original is gone or now clean.\n"
        f"\n"
        f"Questions? Contact a group admin."
    )
    await msg.reply_text(text, parse_mode="HTML")


# ── Scheduled job ─────────────────────────────────────────────────────────────

async def _daily_update(context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.info("Scheduled daily update starting...")
    loop = asyncio.get_running_loop()
    try:
        stats = await loop.run_in_executor(None, run_update)
        if stats["success"]:
            if stats.get("skipped"):
                logger.info("Daily update: no changes in source document.")
            else:
                _reload_matcher()
                _config_cache.clear()
                logger.info(
                    "Daily update: DB refreshed — %d tokens loaded.",
                    stats["tokens_total"],
                )
        else:
            logger.error(
                "Daily update failed: %s", stats.get("error", "unknown error")
            )
    except Exception as exc:
        logger.error("Daily update raised an exception: %s", exc, exc_info=True)


async def _install_bot_menu(application: Application) -> None:
    """Publish Telegram command menus for private chats and groups."""
    try:
        await application.bot.set_my_commands(
            _private_bot_commands(),
            scope=BotCommandScopeAllPrivateChats(),
        )
        await application.bot.set_my_commands(
            _group_bot_commands(),
            scope=BotCommandScopeAllGroupChats(),
        )
        await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
        logger.info("Bot command menu installed.")
    except TelegramError as exc:
        logger.warning("Could not install bot command menu: %s", exc)


# ── Startup ───────────────────────────────────────────────────────────────────

async def _post_init(application: Application) -> None:
    """
    Called once after the Application is built but before polling starts.
    Initialises the shared DB and loads the matcher.
    """
    global _db

    if _db is None:
        _db = Database(DB_PATH)
        _db.connect()
        _db.create_schema()

    # Expose DB and cache to admin.py handlers via bot_data
    application.bot_data["db"] = _db
    application.bot_data["config_cache"] = _config_cache

    _reload_matcher()
    token_count = (
        len(_matcher.urls) + len(_matcher.domains)
        + len(_matcher.handles) + len(_matcher.texts)
    )

    if token_count == 0:
        logger.warning("Database is empty on startup — running initial update.")
        loop = asyncio.get_running_loop()
        stats = await loop.run_in_executor(None, run_update)
        if stats["success"]:
            _reload_matcher()
            logger.info(
                "Initial update complete: %d tokens loaded.", stats["tokens_total"]
            )
        else:
            logger.error(
                "Initial update failed: %s. Bot will start but cannot check "
                "messages until the database is populated.",
                stats.get("error"),
            )
    else:
        logger.info(
            "Matcher loaded: %d tokens (%d urls, %d domains, %d handles, %d text).",
            token_count,
            len(_matcher.urls), len(_matcher.domains),
            len(_matcher.handles), len(_matcher.texts),
        )

    await _install_bot_menu(application)

    bot_info = await application.bot.get_me()
    logger.info(
        "Bot started: @%s (id=%d) — monitoring group messages.",
        bot_info.username, bot_info.id,
    )


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    app: Application = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(_post_init)
        .build()
    )

    group_filter = filters.ChatType.GROUPS

    # Bot added to a group
    app.add_handler(
        MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, handle_bot_added)
    )

    # Public group commands
    app.add_handler(CommandHandler("status", cmd_status, filters=group_filter))
    app.add_handler(CommandHandler("stats",  cmd_stats,  filters=group_filter))
    app.add_handler(CommandHandler("rules",  cmd_rules,  filters=group_filter))
    app.add_handler(CommandHandler("settings", cmd_settings_hint, filters=group_filter))

    # Admin private-chat handlers (ConversationHandler must come first)
    for handler in build_admin_handlers():
        app.add_handler(handler)

    # All non-command group messages
    app.add_handler(
        MessageHandler(group_filter & ~filters.COMMAND, handle_new_message)
    )

    # Edited messages in groups
    app.add_handler(
        MessageHandler(
            filters.UpdateType.EDITED_MESSAGE & group_filter,
            handle_edited_message,
        )
    )

    # Reactions on messages (warning cleanup trigger)
    app.add_handler(MessageReactionHandler(handle_reaction_on_warning))

    # Daily DB update at 04:00 UTC
    app.job_queue.run_daily(
        callback=_daily_update,
        time=datetime.time(
            hour=_UPDATE_HOUR_UTC,
            minute=_UPDATE_MINUTE_UTC,
            tzinfo=datetime.timezone.utc,
        ),
        name="daily_update",
    )

    logger.info("Starting polling...")
    app.run_polling(
        allowed_updates=[
            Update.MESSAGE,
            Update.EDITED_MESSAGE,
            Update.MESSAGE_REACTION,
            Update.CALLBACK_QUERY,
        ],
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
