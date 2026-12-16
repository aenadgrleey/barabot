"""Application database in data/barabot.sqlite.

DBOS keeps its own system database next to it. This one holds the
domain tables: `messages` written by the scraper, `listings` whose `rev`
the scraper bumps and whose content and `version` processing writes,
`subscriptions` with their `chats` written by the bot, and `matches`, the
decision processing makes for every listing version and subscription,
and `deliveries`, what the bot has shown each user. `drafts` holds the
subscription a user is adding in the bot, `bot_language` the language
the bot writes to them in.

Three tables keep what later writes overwrite, so a decision can be
replayed with the inputs it had: `listing_versions` the content of every
decided listing version, `subscription_revisions` the text of every
subscription revision, and `draft_turns` every /addsub request to the
drafter. `matches.decider` names the model that decided. `jev_usage` logs every
decision-model request, Jev or SubQ, `draft_usage` every request that
drafts a subscription, and `spend` charges both to users. `events` records what users do, for
analytics, see barabot/core/events.py; `users` has one row per person who ever acted,
added with their first event. The `oauth_*` tables
belong to the MCP connector. A `chats` row named by a folder link becomes
`expanded`; the chats extracted from it are rows with `parent_id` set.
`previews` holds preview jobs and their results, `preview_chats` the chats
each one reads, see barabot/domains/processor/preview.py. The bot's agent
keeps each user's recent conversation in `agent_messages`, the changes it
proposed in `agent_proposals`, the questions it asked with buttons in
`agent_asks` and its model requests in `agent_usage`,
see barabot/domains/agent.

A listing's identity is derived by the schema, not by Python. Each
message row carries generated `listing_album` and `listing_ref` columns:
an album groups by `grouped_id`, a single message stands alone by
`msg_id`. Together with `chat_id` they form the primary key of
`listings`. The album flag keeps grouped_id and msg_id values apart.

Every caller opens a short-lived connection, usually inside
`asyncio.to_thread`, so no connection crosses threads.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

# Shared by SCHEMA and the migration that rebuilds the table.
_SUBSCRIPTION_CHATS = """\
CREATE TABLE IF NOT EXISTS subscription_chats (
    subscription_id INTEGER NOT NULL REFERENCES subscriptions (id) ON DELETE CASCADE,
    chat            INTEGER NOT NULL REFERENCES chats (id),
    PRIMARY KEY (subscription_id, chat)
);
CREATE INDEX IF NOT EXISTS subscription_chats_by_chat ON subscription_chats (chat);
"""

# Shared by SCHEMA and the migration that rebuilds the table.
_CHATS = """\
CREATE TABLE IF NOT EXISTS chats (
    id         INTEGER PRIMARY KEY,
    kind       TEXT    NOT NULL CHECK (kind IN ('username', 'invite', 'id', 'list')),
    value      TEXT    NOT NULL,
    chat_id    INTEGER,
    title      TEXT,
    username   TEXT,  -- the chat's public @username as Telegram spells it, without @
    photo      TEXT,  -- file name of the small chat photo in the chat photos directory
    -- when the joiner last looked up title, username and photo; NULL: never
    details_at TEXT,
    -- the folder row a chat was extracted from; NULL for an ordinary chat
    parent_id  INTEGER REFERENCES chats (id),
    -- the user who added the bot to this chat while its status is joined_bot,
    -- see barabot/domains/bot/groups.py; NULL otherwise
    bot_added_by INTEGER,
    -- 1 when the scraper account should not read this chat and the bot should be added instead,
    -- see barabot/domains/scraper/route.py; the joiner never tries such a chat again
    needs_bot  INTEGER NOT NULL DEFAULT 0,
    -- when the scraper account joined, and how many membership checks the joiner still owes
    -- after that, see ChatJoiner._verify
    joined_at  TEXT,
    probation  INTEGER NOT NULL DEFAULT 0,
    -- when barabot last read the chat's last BACKFILL_HOURS of messages: the joiner after joining it, the
    -- scraper's backfill at every start, the stage mirror on its first round; NULL: only messages since
    -- the join are stored. Previews wait for it, see barabot/domains/processor/preview.py
    history_at TEXT,
    -- see ChatStatus in barabot/core/chats.py
    status     TEXT    NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending', 'joined_scraper', 'joined_bot', 'requested', 'failed', 'expanded')),
    updated_at TEXT    NOT NULL DEFAULT (datetime('now')),
    UNIQUE (kind, value)
);
"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS messages (
    chat_id       INTEGER NOT NULL,
    msg_id        INTEGER NOT NULL,
    grouped_id    INTEGER,
    sender_id     INTEGER,
    date          TEXT    NOT NULL,
    text          TEXT    NOT NULL DEFAULT '',
    media         TEXT    NOT NULL DEFAULT '[]',
    deleted       INTEGER NOT NULL DEFAULT 0,
    listing_album INTEGER GENERATED ALWAYS AS (grouped_id IS NOT NULL) VIRTUAL,
    listing_ref   INTEGER GENERATED ALWAYS AS (coalesce(grouped_id, msg_id)) VIRTUAL,
    PRIMARY KEY (chat_id, msg_id)
);
-- Deletes from basic groups and private chats arrive without chat_id.
CREATE INDEX IF NOT EXISTS messages_by_msg_id ON messages (msg_id);
-- Assembly reads a listing's messages in msg_id order.
CREATE INDEX IF NOT EXISTS messages_by_listing
    ON messages (chat_id, listing_album, listing_ref, msg_id);

CREATE TABLE IF NOT EXISTS listings (
    chat_id      INTEGER NOT NULL,
    album        INTEGER NOT NULL,
    ref          INTEGER NOT NULL,
    rev          INTEGER NOT NULL,
    text         TEXT,
    media        TEXT,
    content_hash TEXT,
    version      INTEGER NOT NULL DEFAULT 0,
    removed      INTEGER NOT NULL DEFAULT 0,
    -- version whose matches are saved; lags version if a run stopped between steps
    decided_version INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, album, ref)
);

-- A subscription, in the subscriber's words:
--   author      what the author of a wanted message does ("сдаёт жильё")
--   author_not  optional: the mirror role that must not match ("ищет жильё")
--   query       what the message is about ("квартира с балконом до 20 000 Kč")
CREATE TABLE IF NOT EXISTS subscriptions (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    author     TEXT    NOT NULL,
    author_not TEXT,
    query      TEXT    NOT NULL,
    active     INTEGER NOT NULL DEFAULT 1,
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    -- bumped when author, author_not or query change, not when chats do
    revision   INTEGER NOT NULL DEFAULT 1
);

-- A chat as a user named it for a subscription, see barabot/core/chats.py.
-- The bot adds the row; the scraper resolves it to chat_id, joins the chat
-- and updates status. kind and value hold a ChatRef:
--   username  value is the name in lower case, without @
--   invite    value is the hash of a t.me/+hash link
--   id        value is the marked chat ID, so chat_id is known from the start
--   list      value is the slug of a t.me/addlist folder link; the scraper
--             expands it once into child chats, each with parent_id set
{_CHATS}
CREATE INDEX IF NOT EXISTS chats_by_chat_id ON chats (chat_id);

-- A subscription only sees messages from the chats its user picked.
{_SUBSCRIPTION_CHATS}
-- One row per listing version and subscription that processing checked.
CREATE TABLE IF NOT EXISTS matches (
    chat_id         INTEGER NOT NULL,
    album           INTEGER NOT NULL,
    ref             INTEGER NOT NULL,
    version         INTEGER NOT NULL,
    subscription_id INTEGER NOT NULL,
    author_p        REAL    NOT NULL,
    choice          TEXT    NOT NULL,
    confidence      REAL    NOT NULL,
    round           INTEGER NOT NULL,
    matched         INTEGER NOT NULL,
    p_fits          REAL    NOT NULL DEFAULT 0,
    decided_at      TEXT    NOT NULL DEFAULT (datetime('now')),
    -- subscriptions.revision whose text was checked
    subscription_revision INTEGER NOT NULL DEFAULT 1,
    -- source/model#prompt of the decider that answered, see Decision.decider;
    -- '' for rows from before it was recorded
    decider         TEXT    NOT NULL DEFAULT '',
    PRIMARY KEY (chat_id, album, ref, version, subscription_id)
);

-- The content of every listing version that got decisions, as the decider
-- read it. `listings` keeps only the newest version.
CREATE TABLE IF NOT EXISTS listing_versions (
    chat_id    INTEGER NOT NULL,
    album      INTEGER NOT NULL,
    ref        INTEGER NOT NULL,
    version    INTEGER NOT NULL,
    text       TEXT    NOT NULL,
    media      TEXT    NOT NULL,  -- JSON, as in messages.media
    saved_at   TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (chat_id, album, ref, version)
);

-- The text of every revision of a subscription. `subscriptions` keeps only
-- the newest; matches.subscription_revision points here.
CREATE TABLE IF NOT EXISTS subscription_revisions (
    subscription_id INTEGER NOT NULL,
    revision        INTEGER NOT NULL,
    author          TEXT    NOT NULL,
    author_not      TEXT,
    query           TEXT    NOT NULL,
    at              TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (subscription_id, revision)
);

-- What the bot last showed a user about a listing: one message per
-- listing and user, sent once and edited after that.
--   state    matched | unmatched | removed
--   version  the listing version the message shows
CREATE TABLE IF NOT EXISTS deliveries (
    chat_id        INTEGER NOT NULL,
    album          INTEGER NOT NULL,
    ref            INTEGER NOT NULL,
    user_id        INTEGER NOT NULL,
    version        INTEGER NOT NULL,
    state          TEXT    NOT NULL CHECK (state IN ('matched', 'unmatched', 'removed')),
    bot_message_id INTEGER NOT NULL,
    updated_at     TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (chat_id, album, ref, user_id)
);

-- Users the bot could not write to last time (blocked it, never pressed
-- Start), see barabot/domains/bot/reach.py.
CREATE TABLE IF NOT EXISTS bot_unreachable (
    user_id INTEGER PRIMARY KEY,
    reason  TEXT NOT NULL,  -- the Telegram error
    since   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- The bot's requests to add it to a chat it cannot read, see
-- barabot/domains/bot/groups.py: a row per subscription and chat named by ID
-- that the joiner could not enter, so nobody is asked twice.
--   message_id  the bot's message, one for all of the owner's subscriptions
--               with that chat; NULL when the owner could not be reached
CREATE TABLE IF NOT EXISTS bot_asks (
    subscription_id INTEGER NOT NULL REFERENCES subscriptions (id) ON DELETE CASCADE,
    chat            INTEGER NOT NULL REFERENCES chats (id),
    message_id      INTEGER,
    at              TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (subscription_id, chat)
);

-- The language the bot writes to a user in, see barabot/domains/bot/language.py.
--   lang    'en' or 'ru'
--   chosen  1 once the user picked it with /lang; 0 while it follows their Telegram app
CREATE TABLE IF NOT EXISTS bot_language (
    user_id    INTEGER PRIMARY KEY,
    lang       TEXT    NOT NULL CHECK (lang IN ('en', 'ru')),
    chosen     INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- The MCP connector's OAuth state, see barabot/domains/mcp/oauth.py.
-- Codes and tokens are stored as SHA-256 hashes; times are Unix seconds.
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id  TEXT PRIMARY KEY,
    info       TEXT NOT NULL,  -- OAuthClientInformationFull as JSON
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
-- A login waiting for Telegram to call back; state is our state at Telegram.
CREATE TABLE IF NOT EXISTS oauth_logins (
    state      TEXT PRIMARY KEY,
    client_id  TEXT NOT NULL,
    request    TEXT NOT NULL,  -- the MCP client's AuthorizationParams as JSON
    verifier   TEXT NOT NULL,  -- PKCE verifier for Telegram
    nonce      TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_codes (
    code_hash  TEXT PRIMARY KEY,
    client_id  TEXT    NOT NULL,
    user_id    INTEGER NOT NULL,
    request    TEXT    NOT NULL,
    expires_at REAL    NOT NULL
);
-- Access and refresh tokens; one grant is the pair issued together.
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash TEXT PRIMARY KEY,
    kind       TEXT    NOT NULL CHECK (kind IN ('access', 'refresh')),
    grant_id   TEXT    NOT NULL,
    client_id  TEXT    NOT NULL,
    user_id    INTEGER NOT NULL,
    scopes     TEXT    NOT NULL,  -- JSON list
    resource   TEXT,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS oauth_tokens_by_grant ON oauth_tokens (grant_id);

-- One row per request to a decision model, for the spend limit and digests.
-- The name predates SubQ; `source` says which model ('jev', 'subq').
CREATE TABLE IF NOT EXISTS jev_usage (
    id            INTEGER PRIMARY KEY,
    at            TEXT    NOT NULL DEFAULT (datetime('now')),
    source        TEXT    NOT NULL DEFAULT 'jev',
    round         INTEGER NOT NULL,
    questions     INTEGER NOT NULL,
    photos        INTEGER NOT NULL,
    input_tokens  INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL
);

-- One row per request to the model that drafts a subscription from /addsub.
-- nano_usd is what the model's provider reported for the request.
CREATE TABLE IF NOT EXISTS draft_usage (
    id            INTEGER PRIMARY KEY,
    at            TEXT    NOT NULL DEFAULT (datetime('now')),
    user_id       INTEGER NOT NULL,
    model         TEXT    NOT NULL,
    input_tokens  INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    nano_usd      INTEGER NOT NULL
);

-- A subscription the user is putting together with /addsub, one per user,
-- see barabot/domains/bot/drafts.py.
--   session          random ID of this /addsub, shared with its draft_turns
--   stage            describe | proposed | chats
--   dialog           JSON turns since the last proposal: a question and its answer
--   chats            JSON list of chat references, as str(ChatRef)
--   keyboard_msg_id  the one bot message whose buttons still act on the draft
--   subscription_id  the subscription /editsub changes; NULL for a new one
CREATE TABLE IF NOT EXISTS drafts (
    user_id         INTEGER PRIMARY KEY,
    stage           TEXT    NOT NULL CHECK (stage IN ('describe', 'proposed', 'chats')),
    author          TEXT,
    author_not      TEXT,
    query           TEXT,
    dialog          TEXT    NOT NULL DEFAULT '[]',
    chats           TEXT    NOT NULL DEFAULT '[]',
    -- every chat the draft shows as a button, picked or unchecked, so an unchecked chat stays in the list
    listed          TEXT    NOT NULL DEFAULT '[]',
    keyboard_msg_id INTEGER,
    subscription_id INTEGER,
    updated_at      TEXT    NOT NULL DEFAULT (datetime('now')),
    session         TEXT    NOT NULL DEFAULT ''
);

-- Every request /addsub made to the drafter, kept after the draft is gone.
-- message, current and dialog are what the model got (see drafter.turns);
-- the answer is one of:
--   proposal   author, author_not, query
--   question   question
--   too_long   a proposal over the length limits; author, author_not, query
--   failed     error: the model was unreachable or answered something unusable
-- subscription_id is set when the session's draft is saved.
CREATE TABLE IF NOT EXISTS draft_turns (
    id              INTEGER PRIMARY KEY,
    at              TEXT    NOT NULL DEFAULT (datetime('now')),
    user_id         INTEGER NOT NULL,
    session         TEXT    NOT NULL,
    message         TEXT    NOT NULL,
    current         TEXT,              -- JSON proposal the message refines, NULL if none
    dialog          TEXT    NOT NULL,  -- JSON turns since the last proposal
    drafter         TEXT    NOT NULL,  -- model#prompt, see Drafter.name
    outcome         TEXT    NOT NULL CHECK (outcome IN ('proposal', 'question', 'too_long', 'failed')),
    author          TEXT,
    author_not      TEXT,
    query           TEXT,
    question        TEXT,
    error           TEXT,
    subscription_id INTEGER
);
CREATE INDEX IF NOT EXISTS draft_turns_by_session ON draft_turns (session);
CREATE INDEX IF NOT EXISTS draft_turns_by_subscription ON draft_turns (subscription_id);

-- Spend ledger, see barabot/domains/budget. One row per paid request and
-- subscription it served, append-only.
--   source      what was paid for: 'jev' or 'subq' (request_id is jev_usage.id),
--               'preview' (a decider request for a user's preview; request_id is jev_usage.id,
--               subscription_id NULL), 'draft' (request_id is draft_usage.id, subscription_id NULL),
--               or 'agent' (request_id is agent_usage.id, subscription_id NULL)
--   user_id     who it was spent on; NULL for spend from before the ledger
--   nano_usd    the share in 1e-9 USD, priced when the row was written
CREATE TABLE IF NOT EXISTS spend (
    id              INTEGER PRIMARY KEY,
    at              TEXT    NOT NULL DEFAULT (datetime('now')),
    source          TEXT    NOT NULL,
    request_id      INTEGER NOT NULL,
    user_id         INTEGER,
    subscription_id INTEGER,
    nano_usd        INTEGER NOT NULL CHECK (nano_usd >= 0)
);
CREATE INDEX IF NOT EXISTS spend_by_request ON spend (source, request_id);
CREATE INDEX IF NOT EXISTS spend_by_user ON spend (user_id, at);
CREATE INDEX IF NOT EXISTS spend_by_at ON spend (at);

-- What users do, one row per action, kept forever; see barabot/core/events.py.
--   at     UTC with milliseconds: datetime('now') has one-second resolution
--   props  JSON object, the event's details as events.EVENTS lists them
CREATE TABLE IF NOT EXISTS events (
    id              INTEGER PRIMARY KEY,
    at              TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
    user_id         INTEGER NOT NULL,
    surface         TEXT    NOT NULL CHECK (surface IN ('bot', 'mcp', 'miniapp')),
    name            TEXT    NOT NULL,
    subscription_id INTEGER,
    props           TEXT    NOT NULL DEFAULT '{{}}'
);
CREATE INDEX IF NOT EXISTS events_by_name ON events (name, at);
CREATE INDEX IF NOT EXISTS events_by_user ON events (user_id, at);

-- A preview job: a subscription's texts replayed over recent listings of its chats, see
-- barabot/domains/processor/preview.py. Nothing here drives notifications.
--   id               the job ID the user's agent or the bot holds; the DBOS workflow is preview:{id}
--   surface          where it was started: bot or mcp
--   subscription_id  the saved subscription it previews; NULL for texts that are not saved
--   status           waiting (for chats to be joined) | running | done | failed
--   chats            JSON, what barabot reads of each chat, refreshed while the job waits
--   checked, total   progress of the replay: listings decided so far, of how many
--   result           JSON replay result once done
--   detached         1 once the caller stopped waiting; the bot then tells the user the result is ready
CREATE TABLE IF NOT EXISTS previews (
    id              TEXT    PRIMARY KEY,
    user_id         INTEGER NOT NULL,
    surface         TEXT    NOT NULL CHECK (surface IN ('bot', 'mcp', 'miniapp')),
    subscription_id INTEGER,
    author          TEXT    NOT NULL,
    author_not      TEXT,
    query           TEXT    NOT NULL,
    hours           INTEGER NOT NULL,
    max_listings    INTEGER NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'waiting'
                    CHECK (status IN ('waiting', 'running', 'done', 'failed')),
    chats           TEXT    NOT NULL DEFAULT '[]',
    checked         INTEGER NOT NULL DEFAULT 0,
    total           INTEGER NOT NULL DEFAULT 0,
    result          TEXT,
    error           TEXT,
    detached        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
    finished_at     TEXT
);
CREATE INDEX IF NOT EXISTS previews_by_user ON previews (user_id, created_at);

-- The chats a preview reads, as `chats` rows. The joiner joins the chats of waiting previews too.
CREATE TABLE IF NOT EXISTS preview_chats (
    preview_id TEXT    NOT NULL REFERENCES previews (id) ON DELETE CASCADE,
    chat       INTEGER NOT NULL REFERENCES chats (id),
    PRIMARY KEY (preview_id, chat)
);
CREATE INDEX IF NOT EXISTS preview_chats_by_chat ON preview_chats (chat);

-- One row per request of the bot's agent to its model; nano_usd is what the provider reported.
CREATE TABLE IF NOT EXISTS agent_usage (
    id            INTEGER PRIMARY KEY,
    at            TEXT    NOT NULL DEFAULT (datetime('now')),
    user_id       INTEGER NOT NULL,
    model         TEXT    NOT NULL,
    input_tokens  INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    nano_usd      INTEGER NOT NULL
);

-- The bot agent's recent conversation with each user, one chat completions message per row
-- (user, assistant with its tool calls, tool result), see barabot/domains/agent/history.py.
-- Rows older than a day or beyond the newest few dozen are deleted as new ones come.
CREATE TABLE IF NOT EXISTS agent_messages (
    id      INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    at      TEXT    NOT NULL DEFAULT (datetime('now')),
    message TEXT    NOT NULL  -- JSON
);
CREATE INDEX IF NOT EXISTS agent_messages_by_user ON agent_messages (user_id, id);

-- A change the bot's agent proposed: a call of a tool that is not read-only, held until the user
-- presses Confirm or Cancel on message_id. Only the user's newest proposal acts, and only for a day.
--   status  pending | confirmed | cancelled | superseded (a newer proposal came)
CREATE TABLE IF NOT EXISTS agent_proposals (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    tool       TEXT    NOT NULL,
    arguments  TEXT    NOT NULL,  -- JSON object, exactly what Confirm calls the tool with
    message_id INTEGER,
    status     TEXT    NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending', 'confirmed', 'cancelled', 'superseded')),
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    decided_at TEXT
);
CREATE INDEX IF NOT EXISTS agent_proposals_by_user ON agent_proposals (user_id, id);

-- A question the bot's agent asked with buttons (its ask_user tool), until the user taps an option,
-- picks a chat in Telegram's picker (picker = 1) or writes something else. Only the newest acts, for a day.
--   options  JSON list of objects: label, the button text, and value, what a tap sends the agent
--   status   pending | answered | closed (the user wrote something else, or a newer question came)
CREATE TABLE IF NOT EXISTS agent_asks (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    question    TEXT    NOT NULL,
    options     TEXT    NOT NULL,
    picker      INTEGER NOT NULL DEFAULT 0,
    message_id  INTEGER,
    status      TEXT    NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'answered', 'closed')),
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    answered_at TEXT
);
CREATE INDEX IF NOT EXISTS agent_asks_by_user ON agent_asks (user_id, id);

-- Everyone who ever acted, one row per Telegram user. events.insert adds the
-- row with the user's first event; barabot/domains/bot/new_users.py announces it.
--   first_seen_at  UTC; for a user from before this table, their earliest trace
--   announced_at   when the new-users notice covered the user; NULL until then
CREATE TABLE IF NOT EXISTS users (
    user_id       INTEGER PRIMARY KEY,
    first_seen_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
    announced_at  TEXT
);
"""

# Every table that names a user, with the column that dates the row, if it has one.
_USER_TRACES = (
    ("events", "at"),
    ("subscriptions", "created_at"),
    ("draft_turns", "at"),
    ("draft_usage", "at"),
    ("agent_usage", "at"),
    ("agent_messages", "at"),
    ("agent_proposals", "created_at"),
    ("previews", "created_at"),
    ("spend", "at"),
    ("drafts", "updated_at"),
    ("deliveries", "updated_at"),
    ("bot_language", "updated_at"),
    ("bot_unreachable", "since"),
    ("oauth_codes", None),
    ("oauth_tokens", None),
)

# Columns added after a table first shipped: CREATE TABLE IF NOT EXISTS
# does not touch existing tables, so migrate() adds them.
_ADDED_COLUMNS = {
    "listings": {"decided_version": "INTEGER NOT NULL DEFAULT 0"},
    "matches": {
        "p_fits": "REAL NOT NULL DEFAULT 0",
        "subscription_revision": "INTEGER NOT NULL DEFAULT 1",
        "decider": "TEXT NOT NULL DEFAULT ''",
    },
    "subscriptions": {"revision": "INTEGER NOT NULL DEFAULT 1"},
    "chats": {
        "username": "TEXT",
        "photo": "TEXT",
        "details_at": "TEXT",
        "bot_added_by": "INTEGER",
        "needs_bot": "INTEGER NOT NULL DEFAULT 0",
        "joined_at": "TEXT",
        "probation": "INTEGER NOT NULL DEFAULT 0",
        "history_at": "TEXT",
    },
    "jev_usage": {"source": "TEXT NOT NULL DEFAULT 'jev'"},
    "drafts": {
        "subscription_id": "INTEGER",
        "session": "TEXT NOT NULL DEFAULT ''",
        "listed": "TEXT NOT NULL DEFAULT '[]'",
    },
}


class ListingKey(NamedTuple):
    chat_id: int
    album: bool
    ref: int

    @classmethod
    def from_row(cls, chat_id: int, album: int, ref: int) -> ListingKey:
        return cls(int(chat_id), bool(album), int(ref))

    def workflow_id(self, rev: int) -> str:
        """DBOS workflow IDs are strings; this is the only place a key becomes one."""
        kind = "a" if self.album else "m"
        return f"listing:{self.chat_id}:{kind}{self.ref}:{rev}"


def connect(path: Path) -> sqlite3.Connection:
    """Open the database in autocommit mode; use `transaction` for writes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def migrate(path: Path) -> None:
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        existing = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        chat_columns = {row["name"] for row in conn.execute("PRAGMA table_info(chats)")}
        conn.executescript(SCHEMA)
        _rebuild_chats(conn)
        # Requests for an invite link, replaced by requests to add the bot (bot_asks).
        conn.execute("DROP TABLE IF EXISTS invite_asks")
        for table, columns in _ADDED_COLUMNS.items():
            present = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            for column, decl in columns.items():
                if column not in present:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        _link_subscriptions_to_chats(conn)
        if "listings" in existing and "listing_versions" not in existing:
            _keep_current_versions(conn)
        if "users" not in existing:
            _seed_users(conn)
        if "chats" in existing and "history_at" not in chat_columns:
            _seed_history(conn)
    finally:
        conn.close()


def _seed_history(conn: sqlite3.Connection) -> None:
    """Mark the chats the scraper read before `history_at` existed as read back BACKFILL_HOURS.

    The scraper's backfill pulls the recent history of every joined_scraper chat at each start, so
    those chats have it; the backfill of this very start sets the column again.
    """
    with transaction(conn):
        conn.execute(
            "UPDATE chats SET history_at = coalesce(joined_at, updated_at) "
            "WHERE status = 'joined_scraper' AND history_at IS NULL"
        )


def _seed_users(conn: sqlite3.Connection) -> None:
    """Fill a new `users` table with everyone the database already knows.

    They are marked announced: the new-users notice is for people who come
    after this table, not for the ones who were here before it.
    """
    traces = " UNION ALL ".join(
        f"SELECT user_id, {column or 'NULL'} AS at FROM {table}" for table, column in _USER_TRACES
    )
    now = "strftime('%Y-%m-%d %H:%M:%f', 'now')"
    with transaction(conn):
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id, first_seen_at, announced_at) "
            f"SELECT user_id, coalesce(min(at), {now}), {now} FROM ({traces}) WHERE user_id IS NOT NULL GROUP BY user_id"
        )


def _rebuild_chats(conn: sqlite3.Connection) -> None:
    """Rebuild `chats` when its CHECK constraints predate the current statuses.

    Fresh databases already have the new table from SCHEMA. An old one is
    copied into a table with the new definition so the rows, and the
    subscription_chats and bot_asks links to them, survive. Every column the
    old table has is copied. A `joined` chat of the time before the bot read
    chats was the scraper's, unless bot_added_by says the bot read it.
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'chats'").fetchone()
    sql = row["sql"] if row else None
    if sql is None or "'joined_bot'" in sql:
        return
    old = [column["name"] for column in conn.execute("PRAGMA table_info(chats)")]
    copied = [name for name in old if name != "status"]
    joined = (
        "CASE WHEN bot_added_by IS NOT NULL THEN 'joined_bot' ELSE 'joined_scraper' END"
        if "bot_added_by" in old
        else "'joined_scraper'"
    )
    status = f"CASE WHEN status = 'joined' THEN {joined} ELSE status END"
    # DROP TABLE chats would trip the foreign keys from subscription_chats and bot_asks.
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with transaction(conn):
            conn.execute(_CHATS.replace("CREATE TABLE IF NOT EXISTS chats", "CREATE TABLE chats_new", 1))
            conn.execute(
                f"INSERT INTO chats_new ({', '.join([*copied, 'status'])}) "
                f"SELECT {', '.join([*copied, status])} FROM chats"
            )
            conn.execute("DROP TABLE chats")
            conn.execute("ALTER TABLE chats_new RENAME TO chats")
            conn.execute("CREATE INDEX IF NOT EXISTS chats_by_chat_id ON chats (chat_id)")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise RuntimeError(f"foreign key check failed after rebuilding chats: {len(violations)} violation(s)")


def _link_subscriptions_to_chats(conn: sqlite3.Connection) -> None:
    """Rebuild subscription_chats of older code, which held Telegram chat IDs.

    Each old chat ID becomes a `chats` row of kind `id`, pending until the
    scraper confirms it is a member.
    """
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(subscription_chats)")}
    if "chat" in columns:
        return
    with transaction(conn):
        conn.execute(
            "INSERT OR IGNORE INTO chats (kind, value, chat_id) "
            "SELECT DISTINCT 'id', CAST(chat_id AS TEXT), chat_id FROM subscription_chats"
        )
        conn.execute("DROP INDEX IF EXISTS subscription_chats_by_chat")
        conn.execute("ALTER TABLE subscription_chats RENAME TO subscription_chats_old")
        for statement in _SUBSCRIPTION_CHATS.split(";")[:-1]:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO subscription_chats (subscription_id, chat) "
            "SELECT o.subscription_id, c.id FROM subscription_chats_old o "
            "JOIN chats c ON c.kind = 'id' AND c.value = CAST(o.chat_id AS TEXT)"
        )
        conn.execute("DROP TABLE subscription_chats_old")


def _keep_current_versions(conn: sqlite3.Connection) -> None:
    """Seed the history tables from what a database made before them still has.

    Only the newest listing version and subscription revision survive in
    such a database; older ones were overwritten.
    """
    with transaction(conn):
        conn.execute(
            "INSERT OR IGNORE INTO listing_versions (chat_id, album, ref, version, text, media) "
            "SELECT l.chat_id, l.album, l.ref, l.version, coalesce(l.text, ''), coalesce(l.media, '[]') "
            "FROM listings l WHERE l.version > 0 AND l.decided_version = l.version AND EXISTS ("
            "SELECT 1 FROM matches m WHERE m.chat_id = l.chat_id AND m.album = l.album AND m.ref = l.ref "
            "AND m.version = l.version)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO subscription_revisions (subscription_id, revision, author, author_not, query) "
            "SELECT id, revision, author, author_not, query FROM subscriptions"
        )


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Write transaction that takes the write lock up front.

    BEGIN IMMEDIATE avoids the deadlock where two readers both try to
    upgrade to writers; contention turns into busy_timeout waiting.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
