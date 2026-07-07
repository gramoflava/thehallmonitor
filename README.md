# thehallmonitor

A Telegram bot for school (or any other) group chats that monitors messages
against a configurable forbidden-materials list. Group admins choose how the
bot responds, per group, via a private chat with the bot.

---

## How it works

Two loops run independently:

**Updater** — fetches a configured `.doc` source, extracts concrete indicators,
and atomically refreshes SQLite. It stores only:
- exact URLs / URL paths;
- Telegram handles;
- non-platform domains.

**Bot** — checks group messages against that SQLite snapshot and acts according
to the group's mode.

```mermaid
flowchart TD
  A[Message arrives] --> B[Extract text/caption]
  B --> C{Forward origin exposed?}
  C -- yes --> D[Add origin title + @username + t.me/username]
  C -- no --> E[Use visible content only]
  D --> F[Normalize URL-like text]
  E --> F
  F --> G{Exact URL/path?}
  G -- yes --> Z[Flag]
  G -- no --> H{Exact @handle?}
  H -- yes --> Z
  H -- no --> J{YouTube video URL?}
  J -- yes --> K[Fetch channel handle/URL]
  K --> L{Listed channel?}
  L -- yes --> Z
  L -- no --> I{Exact non-platform domain?}
  J -- no --> I
  I -- yes --> Z
  I -- no --> Y[Clean]
  Z --> M[Apply group mode]
  Y --> N[Do nothing]
```

On edit, the bot re-checks the message and removes its own warning/reaction if
it became clean. The updater also runs automatically once a day at 04:00 UTC.

---

## Action modes

Each group can be independently configured to one of five modes:

| Mode | What the bot does | Bot permissions required |
|---|---|---|
| **Off** | Does nothing | None |
| **React** | Sets a configurable emoji reaction on the offending message | None |
| **Reply** *(default)* | Replies with a warning message | None |
| **Delete silently** | Deletes the offending message without comment | Delete messages |
| **Delete + notify** | Deletes the message and posts a brief notice: *"ℹ️ A message by [Name] was removed."* | Delete messages |

Per-group settings also include:
- **Warning text** — custom reply text for Reply mode (falls back to a default)
- **Reaction emoji** — which emoji to use in React mode (default: 😡)

---

## Warning cleanup

The bot removes its own warnings automatically in two ways:

**User edits their message**
The bot re-checks the edited content. If the violation is gone, the bot removes
its reaction or deletes its warning reply. If the violation is still present, the
warning stays.

**User reacts to the bot's warning**
Because Telegram does not send events when a message is deleted, any reaction on
the bot's warning message is treated as a "this has been handled" signal: the bot
removes its warning. This keeps group chat tidy even when the original message
was deleted rather than edited.

---

## Per-group configuration (admins only)

Group admins configure the bot in a **private chat** — no other group members
see the interaction.

1. Add the bot to a group and make it an admin (required permissions depend on
   the chosen mode).
2. Open a private chat with the bot and send `/settings` (or `/start`).
3. The bot lists only the groups where you are an admin.
4. Tap a group → see its current settings and action buttons.
5. Change the mode, custom message, or reaction emoji instantly.

The settings menu shows which permissions are required for the selected mode
and warns you if the bot doesn't currently have them.

---

## Group commands (available to all members)

| Command | Description |
|---|---|
| `/status` | Bot's current mode, token count, last list update, and month-over-month change |
| `/stats` | Violation activity for the past 30 days — count, last occurrence, breakdown by type |
| `/rules` | Plain-language explanation of what the bot checks and how it responds |

---

## Matching rules

Bias: **precision over recall**. The bot should miss vague references rather than
nag the group on ordinary chat.

### Flags

- Exact URL/path from the DB: `t.me/listed_channel`, `example.invalid/path`
- Posts inside a listed Telegram channel: `t.me/listed_channel/123`
- Spaced URL variants: `t . me / listed_channel`
- Exact handle: `@listed_channel`
- Handles derived from Telegram URLs: DB `t.me/listed_channel` also flags
  `@listed_channel`
- YouTube video URLs whose fetched channel is listed by exact handle/URL
- Forwards from listed channels, when Telegram exposes the origin username
- Exact non-platform domains: `example.invalid`

### Explicitly clean

- Plain text names/titles without a concrete URL/handle/domain
- Prefix/lookalike handles:
  - `@listed_channe`
  - `@listed_channel1`
  - `@listed_channel_extra`
  - `@listed_channelо` (Cyrillic suffix)
- Bare platform domains: `t.me`, `youtube.com`, `facebook.com`, `threads.com`, `x.com`
- Unlisted platform URLs: `t.me/other_channel`, `youtube.com/watch?...`
- Forwards where Telegram hides/removes origin metadata
- Images/screenshots without visible text metadata; no OCR is performed

### Boundary examples

| Input | Decision | Why |
|---|---:|---|
| `@listed_channel` | flag | exact handle |
| `@listed_channel,` | flag | punctuation boundary |
| `@listed_channel1` | clean | different handle |
| `t.me/listed_channel/123` | flag | post in listed channel |
| `t.me/listed_channel_extra` | clean | different channel |
| `plain title only` | clean | text matching disabled |

---

## Setup

### Requirements

- Python 3.9+
- **abiword** (for `.doc` → `.docx` conversion, preferred — lightweight, ~30 MB RAM) **or**
  **LibreOffice** (heavier fallback, ~500 MB RAM) **or**
  **antiword** (plain-text last resort)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)

### Install

```bash
git clone <repo>
cd thehallmonitor
make init          # creates venv, installs dependencies, copies .env.example → .env
```

Or manually:

```bash
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
mkdir -p data
```

### Configure

Edit `.env`:

```ini
# Required — Telegram bot token from @BotFather
BOT_TOKEN=your_token_here

# Required — where to fetch the forbidden-materials document
INDEX_PAGE=https://sch135.no.net/forbidden/
BASE_URL=https://sch135.no.net

# Optional — regex that finds the .doc link in the index page HTML
# Default matches:  href="/path/to/file.doc"
DOC_LINK_RE=href=["'](/[^"']+\.doc)["']
```

### Populate the database (first run)

```bash
make update-db     # or: python updater.py
```

This downloads and parses the current list.
Expected output: several thousand concrete indicators (URLs, handles, domains).

### Run

```bash
make run           # or: python bot.py
```

On first start, if the database is empty, the bot runs the updater automatically
before beginning to poll for messages.

---

## Telegram setup

1. Create a bot via [@BotFather](https://t.me/BotFather), save the token.
2. **Disable Group Privacy**: @BotFather → /mybots → your bot →
   Bot Settings → Group Privacy → **Turn Off**.
   This allows the bot to read all group messages (not just commands).
3. Add the bot to your group.
4. Grant admin permissions as needed for the mode you intend to use:
   - *Off / React / Reply* — no admin permissions required
   - *Delete silently / Delete + notify* — grant **"Delete messages"** permission

---

## Makefile reference

```
make help          — list all targets
make init          — create venv + install deps + copy .env.example
make run           — run the bot locally
make update-db     — fetch and parse the latest forbidden list
make reset-db      — delete the SQLite database (keeps .env and venv)
make clean         — remove venv
make reset         — remove venv + database + .env (full wipe)
make test          — run all tests with pytest

make install       — install as a systemd service (Ubuntu/Linux only)
make uninstall     — remove the systemd service

make docker-build  — build the Docker image
make docker-up     — start in background (docker-compose up -d)
make docker-down   — stop (docker-compose down)
make docker-logs   — tail container logs
make docker-restart — restart the container
make docker-upgrade — list available base image versions (to update Dockerfile)
```

---

## Docker (recommended for production)

```bash
cp .env.example .env
# Set BOT_TOKEN and source variables in .env

docker-compose up -d
```

The `./data` directory is mounted as a volume so the SQLite database persists
across container restarts. abiword and antiword are included in the Docker image
(abiword uses ~30 MB RAM vs ~500 MB for LibreOffice, suitable for small VPS).
The base image is pinned to a specific Python patch version tag
(e.g. `3.11.14-slim-bookworm`) for reproducible builds across all platforms.
Run `make docker-upgrade` to check for newer versions.

---

## Testing (no Telegram required)

```bash
make test                             # run all unit tests

# Matcher CLI — check a message against the live database
python matcher.py "@listed_channel"
python matcher.py "check t.me/listed_channel/123"
python matcher.py "@listed_channel_extra"
python matcher.py "hello world"

# Force a database refresh
python updater.py --force
```

---

## Project structure

```
thehallmonitor/
├── bot.py          — Telegram bot (long-running)
├── admin.py        — Private-chat admin UI (/settings, mode switching)
├── config.py       — Mode constants and ChatConfig dataclass
├── updater.py      — Daily doc fetcher / parser (also CLI)
├── parser.py       — .doc → token list (LibreOffice + antiword)
├── matcher.py      — Message checker (also CLI)
├── database.py     — SQLite layer
├── tests/          — Unit tests (no network needed)
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── data/           — SQLite database (created at runtime)
```

---

## Known limitations

**In-memory warning state.**
The mapping of original messages to bot warnings is kept in memory only.
On bot restart, any pending warnings (where the original may later be edited
or deleted) are forgotten. The bot will not attempt to clean them up after
restarting. This is a hard constraint of the Telegram Bot API.

**No text-title matching.**
Plain names/titles are intentionally ignored unless accompanied by a concrete
URL, handle, domain, or exposed forward origin. This avoids false positives from
ordinary words in chat.

**YouTube channel lookup is best-effort.**
For YouTube video links, the bot may fetch the watch page to resolve the channel
handle/URL and then match that concrete channel indicator. If YouTube is
unreachable or changes markup, the video URL is treated as clean unless the URL
itself is listed.

**Reaction support is group-type dependent.**
Telegram restricts which emojis can be used as reactions in certain group types.
If the chosen emoji fails in practice, use `/settings` to configure a different one.

---

## License

This is free and unencumbered software released into the public domain.
See [UNLICENSE](UNLICENSE).
