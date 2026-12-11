# Barabot

Barabot is a Python service for finding relevant listings in selected Telegram chats.

## Architecture

Barabot runs in one process: a scraper and a bot service on one asyncio loop, with background processing in [DBOS](https://docs.dbos.dev) workflows. The scraper owns the Telegram user connection and writes messages to `data/barabot.sqlite`. Each event schedules a debounced `process_listing` run that assembles the listing, saves a new version and checks it against the subscriptions of its chat with [TypeSafe Jev](https://docs.typesafe.ai). Jev first reads the text; if a subscription comes back unclear and the listing has photos, it asks again with them. Decisions go to the `matches` table. For every user who must hear about a version, a `notify` workflow sends the bot message once and edits it later as the listing changes, no longer matches or is deleted; `deliveries` records what each user sees. DBOS keeps workflow state in `data/dbos.sqlite`. The processor domain owns the TypeSafe API key. The bot domain owns the BotFather token. The scraper session and bot token belong to separate Telegram identities. The full design, including what is not built yet, is in [docs/architecture.html](docs/architecture.html).

At startup, Barabot loads the configuration, takes an exclusive lock on `data/barabot.lock` and writes its PID to `data/barabot.pid`. It migrates the app database, launches DBOS, then starts the scraper and bot and runs them in one `asyncio.TaskGroup`. If one task fails, the group cancels the others. On `SIGINT` or `SIGTERM`, the services stop in reverse order and DBOS shuts down last. See the [entry point](barabot/__main__.py) and [service contract](barabot/core/service.py).

## Run locally

Dependencies are declared in [pyproject.toml](pyproject.toml) and pinned in `uv.lock`. Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then, from the repository root, create `.venv` for the Telegram connection of this installation. It needs Python 3.11 or newer; uv uses one it finds or downloads it.

| Connection | Install | Session owner |
| --- | --- | --- |
| Shared gateway | `uv sync --extra tgmux` | The [tgmux gateway](https://github.com/aenadgrleey/tgmux) holds the Telegram session. Barabot connects to its Unix socket as integration `barabot` on the default instance. |
| Direct Telethon | `uv sync` | Barabot opens its own session in `config/scraper.session`. |

`uv sync` also installs the dev tools. A later plain `uv sync` removes tgmux again, so repeat `--extra tgmux` when you use the gateway. Run the commands below with `source .venv/bin/activate` first, or prefix them with `uv run`.

For the gateway, run `python -m barabot setup` under the same OS user as tgmux. For a direct connection, run `TELEGRAM_BACKEND=telethon python -m barabot setup` on first setup, then `python -m barabot setup scraper` to authorize the local session with your phone number, login code and 2FA if enabled. Setup also asks for the `API_ID` and `API_HASH` of a Telegram application from [my.telegram.org](https://my.telegram.org), which the bot needs with either connection, a TypeSafe API key and a BotFather token.

```bash
python -m barabot run --check
python -m barabot run
```

`run --check` validates the local configuration offline. Look for `scraper=tgmux` or `scraper=telethon` in its output. The subsequent `run` opens the connection.

## Configuration

Set `TELEGRAM_BACKEND` in `config/.env`. An exported environment variable takes precedence. The default, `tgmux`, falls back to the local Telethon session if Python cannot import `tgmux.SharedClient`. Once the gateway client loads, it retries the socket connection when the gateway is down. Set `telethon` to use the local session directly.

| Local file | Contents |
| --- | --- |
| `config/.env` | Deployment mode (`BARABOT_ENV=develop` or `prod`), Telegram backend, chat IDs, backfill depth and log level |
| `config/telegram.env` | `API_ID` and `API_HASH` of the Telegram application from [my.telegram.org](https://my.telegram.org). Required: the bot connects with them, and a local scraper session uses them too. An older `scraper.env` is renamed to it on start |
| `config/scraper.session` | Authorized local Telethon session |
| `config/processor.env` | The key of the decision model that matches subscriptions: `TYPESAFE_API_KEY` for Jev, the default, or `SUBQ_API_KEY` with `DECIDER=subq` for SubQ Snap |
| `config/web.env` | Web server for the MCP connector and the Mini App: `PUBLIC_URL`, `WEB_PORT`. Required |
| `config/mcp.env` | MCP connector login: `TELEGRAM_LOGIN_CLIENT_ID`, `TELEGRAM_LOGIN_CLIENT_SECRET`. Required |
| `config/drafter.env` | The model that drafts subscriptions in the bot: `DRAFTER`, `DRAFTER_MODEL`, `DRAFTER_REASONING`, `DRAFTER_MAX_TOKENS` and the provider's key; the bot's [agent](#agent-mode): `AGENT_MODEL`, `AGENT_REASONING`, `AGENT_MAX_TOKENS`. Required |
| `config/bot.token` | Verified BotFather token |
| `config/bot.session` | The bot's Telethon session, created on first start |

To replace the TypeSafe key, run `python -m barabot processor configure`. For unattended setup, supply `BARABOT_ENV`, `TELEGRAM_BACKEND`, `TYPESAFE_API_KEY` and `BOT_TOKEN` in the environment and run `python -m barabot setup --headless`. For direct Telethon, also supply `API_ID` and `API_HASH`, then authorize the session interactively once. See the [environment template](.env.example).

## Subscriptions

A subscription has three parts, all in plain words. `author` is what the author of a wanted message does, `query` is what the message is about, and the optional `author-not` names the role that must not match. Without it Jev confuses roles that share a topic, such as landlord and tenant. A subscription only sees the chats it lists. Users add subscriptions in the bot with `/addsub` (see [below](#adding-subscriptions-in-the-bot)) or from their own agent through the [MCP connector](#mcp-connector). The CLI is an admin tool:

```bash
python -m barabot subscription add --user 123456789 --chat -1001234567890 \
  --author "сдаёт жильё" --author-not "автор ищет жильё, продаёт что-то или пишет о другом" \
  --query "квартира от 2 комнат, до 20 000 Kč в месяц"
python -m barabot subscription list
python -m barabot subscription remove 1
python -m barabot subscription preview 1 --hours 24 --limit 50   # what it would have matched; sends nothing
```

A chat reference may also be a shared folder link of the form `t.me/addlist/<slug>`. Barabot reads the folder once and then watches the chats it contained. Later edits to the folder are not followed.

A link to a message in a private chat, `t.me/c/<id>/<message>`, carries only the chat's ID, and Telegram lets nobody into a chat by ID. Such a link works at once for a chat the scraper has already joined. Any other chat ends up `failed`, and [the bot then writes](barabot/domains/bot/groups.py) to the owner, one message per chat, naming every subscription of theirs with it. The button under the message adds the bot to the chat; whether bots may join is up to the chat's admins, and barabot never joins such a chat on its own. Once in, the bot reads the chat itself through [its own reader](barabot/domains/scraper/bot_scraper.py), which hands messages to the same ingest as the scraper: messages from then on, none by other bots. It tells every owner, and if it is removed it tells them again with the button. `bot_asks` keeps what was asked. A chat the bot reads has the status `joined_bot`, with the user who added the bot in `chats.bot_added_by`; a chat the scraper account reads is `joined_scraper`. The bot needs privacy mode off and groups allowed in @BotFather (`/setprivacy`, `/setjoingroups`), and barabot refuses to start otherwise. Privacy mode applies to a group when the bot joins it.

Who joins a chat is decided from what Telegram shows about it, see [route.py](barabot/domains/scraper/route.py). The scraper account joins by default. A group that is joined by @username but needs an admin's approval is left to the bot: the row fails with `chats.needs_bot` set and the owner gets the same request as for a private chat, naming the chat as they wrote it. A channel, or any chat known only by an invite link, stays with the scraper, since the bot reads a channel only as an admin and an invite hides the chat ID the bot is matched by. After a join, the joiner checks 30 seconds, 5 minutes and 30 minutes later that the account is still a member (`chats.probation` counts the checks left). Anti-spam bots remove members who do not pass their captcha, and barabot never answers one: a group that dropped the account fails with `needs_bot` set, and the joiner does not try it again. Joins are spaced by a random pause of 5 to 15 seconds. Right after a join, the joiner reads the chat's last `BACKFILL_HOURS` of messages with the same loop as the startup backfill (`HistoryPuller` in [service.py](barabot/domains/scraper/service.py)), so a chat joined later does not start empty, and sets `chats.history_at`. The history is processed like new messages, but the [notifier](barabot/domains/bot/notifier.py) never sends a listing posted before `chats.joined_at`: old posts are for [previews](#previews), not notifications. What arrives while barabot is down still comes through the startup backfill, since it was posted after the join. The joiner also joins the chats of a waiting [preview](#previews), even when no subscription names them.

In /addsub, the chat prompt comes with a reply keyboard. Two of its buttons open Telegram's own chat picker; a green Save and Cancel send their labels as messages, and Cancel asks Yes or No before it drops picked chats. The inline message of chat buttons (earlier chats to tap, picked chats) appears only when it has something to show, and there is one at a time: adding a chat deletes it and sends it again at the bottom. The chat buttons work as a checklist: a tap unchecks a picked chat, which stays in the list until Save, and another tap checks it again. A picked chat with a @username is named by it; a private group goes by its ID, and the bot asks to be added after saving; a private channel needs an invite link, and a basic group needs to become a supergroup first.

A listing matches when Jev gives the author role at least 0.6 and answers `fits` for the query. Every check, matched or not, is stored in `matches` with the probabilities, so you can see why a listing was or was not sent.

## Adding subscriptions in the bot

`/addsub` asks the user what they are looking for, in their own words. A model from `config/drafter.env`, by default `xiaomi/mimo-v2.6-flash` on [OpenRouter](https://openrouter.ai) with minimal reasoning by default and a strict JSON schema, turns that into `author`, `author_not` and `query` in Russian, the language of the chats, or asks one question when the message is not a request, asks for what a post's text cannot show, or names two unrelated things. A message that gives no side, such as only "iPhone 15", means the user wants posts that offer it. The prompt is tuned on a benchmark, see [bench/drafter](bench/drafter/README.md). The bot shows the proposal with Confirm and Cancel. Another message while the proposal is shown refines it. Then the user sends chats as @usernames, t.me links or folder links, several per message, or taps chats from their earlier subscriptions; Save stores the subscription through `BarabotApi` and offers the Mini App. Every picked chat is a button too; a tap takes it out. `/addsub flat in Prague` starts with that description, and the Mini App's "Add subscription" opens the bot with `?start=addsub`.

`/editsub ID` changes a subscription in the same flow, with the subscription as the draft: the bot shows its texts with Confirm and Cancel, a message refines them, and the chats screen starts with the chats the user named, ready to tap away or add to. Save updates the subscription, which bumps its revision only when the texts changed. The Mini App's pencil opens it as `?start=editsub-ID`. `/removesub` lists the user's subscriptions as buttons; `/removesub bike` lists only those whose texts or chats contain every word, and a single match, or an ID such as `#3`, goes straight on. A tap turns the list into a confirmation with the subscription's full texts and chats and Delete and Cancel buttons. It keeps no state: each button carries the subscription ID, and `BarabotApi` checks it is the user's. A folder the scraper has already read brings its chats along whenever a subscription names it, so changing the chat list keeps them.

The model sees only the current draft and the turns since the last proposal, at most two questions and their answers, so a draft does not grow with refinements. The bot refuses messages over 500 characters and proposals with an author over 100 or a query over 300 characters. A draft lives in `drafts`, one per user, and expires after 24 hours. Only the newest bot message of a draft has working buttons. `/mcp` gives the connector address, and `/start` lists the commands. The code is in [barabot/domains/bot](barabot/domains/bot): `addsub.py` is the flow, `drafts.py` the storage, and `drafter/` turns words into a subscription. The prompt, the schema and the charge live in `drafter/__init__.py`; the provider is one `Model` class, `drafter/openrouter.py`.

Setup: create a key at [openrouter.ai/keys](https://openrouter.ai/keys) and write `config/drafter.env`:

```bash
OPENROUTER_API_KEY=sk-or-...
# Optional. DRAFTER picks the provider, openrouter is the default and the only one so far.
# DRAFTER_MODEL picks the model on it; empty means xiaomi/mimo-v2.6-flash.
# The model must support structured outputs, or every request fails.
# DRAFTER_REASONING is the reasoning effort: none, minimal, low, medium or high; empty means minimal.
# DRAFTER_MAX_TOKENS caps the output, reasoning included; empty means 2000. Raise it for higher efforts.
DRAFTER=openrouter
DRAFTER_MODEL=
DRAFTER_REASONING=
DRAFTER_MAX_TOKENS=
# Optional, the bot's agent (agent mode), on the same provider and key. Empty AGENT_MODEL means
# deepseek/deepseek-v4.1-flash-1017: mimo cannot drive the tools. The other empty values are the provider's
# defaults, as for the drafter: minimal reasoning, 2000 tokens per model request.
# The model must support tool calling, or every request fails.
AGENT_MODEL=
AGENT_REASONING=
AGENT_MAX_TOKENS=
```

Barabot does not start without the provider's key. A new provider is a `Model` class in `drafter/`, a name and its key in `DRAFTER_KEYS` in `core/config.py`, and a case in `_build_drafter` in `__main__.py`.

The prompt is built from named parts. `DOMAIN_RULES` (the three texts, sides, query, words and glossary, author conditions, lengths) and the `EXAMPLES`, kept as data, are also what the [MCP connector](#mcp-connector) tells a user's agent; the other parts frame the drafter itself. The parts join into exactly the prompt the bench scored, and a test pins its `PROMPT_HASH`.

## Previews

A preview runs a subscription's texts over the recent listings barabot has stored and shows what would have matched. Nothing is notified: `replay` ([replay.py](barabot/domains/processor/replay.py)) never writes `matches` or `deliveries`. It takes the newest listings of the chats posted in the last `hours` (24 by default, at most 168), at most `limit` of them (50, at most 200), and runs each through the active decider with the processor's match rule, the photo round included when the photos are on disk. For each listing it keeps whether it matched, `author_p`, the answer and `p_fits`, how far each is from its threshold, a snippet and a t.me link; Jev answers posts near a threshold differently between runs, so margins say more than the verdict. It can also replay exact listing versions from `listing_versions`. Per chat it says what barabot has: `full` (the scraper reads it and has its recent history), `pulling` (just joined, reading history), `bot` (the bot reads it, only posts since it joined: bots cannot read history), `joining` or `none`. On stage the mock decider answers, so previews there test the flow, not the wording.

A preview is a job, a DBOS workflow in [preview.py](barabot/domains/processor/preview.py), stored in `previews` with its chats in `preview_chats`. It first waits, up to an hour, until none of its chats is being joined or having its history read, then replays and stores the result under the job ID. The caller waits a short time: the bot 60 seconds, the MCP connector 20. A caller that stops waiting marks the job `detached`, and when it finishes the bot writes to the user: the whole result to a bot user, and to an MCP user a pointer such as "The preview of "квартира" is ready: 4 of 37 posts would have matched. Ask your assistant to show it."

In the bot ([preview.py](barabot/domains/bot/preview.py)):

- `/preview ID [hours]` previews the user's subscription and answers with each chat, how many posts were checked in the window, and the ones that would have matched with their snippet, link, `author_p` and `p_fits`.
- `/why`, as a reply to a listing message, finds the listing through `deliveries.bot_message_id` and the user's subscriptions checked on that version through `matches`, and says in plain words which one matched and with what probabilities, or why the others did not ([explain.py](barabot/domains/processor/explain.py), shared with the connector's `explain_post`). A plain reply goes to the [agent](#agent-mode) with the post as context.

While they work, both show their real stages ("Finding the subscription", "Checking 12 of 40 posts") as a thinking block in a rich message draft ([thinking.py](barabot/domains/bot/thinking.py)): Telethon's `InputSendMessageRichMessageDraftAction` with a `PageBlockThinking`, sent through `messages.setTyping`, private chats only. If Telegram refuses a draft, the command answers without it and the first refusal logs a warning.

Every decider request of a preview is charged to its user, see [Spend](#spend). `python -m barabot subscription preview ID` runs the same replay synchronously for an admin and prints it, charging the subscription's owner and sending nothing.

## Agent mode

A plain message to the bot that is not a command and that no `/addsub` or `/editsub` draft takes goes to the bot's agent: "find me a 2-room flat in Novi Sad under 600€ in @nsbaraholka", "what am I subscribed to?", "stop sending me bikes", "show what would have matched yesterday". Commands work as before.

The agent ([barabot/domains/agent](barabot/domains/agent)) is a small tool-calling loop over the model in `AGENT_MODEL`, at most 6 model requests and 150 seconds a turn. Its tools are the [MCP connector](#mcp-connector)'s own: the bot calls the same `MCPServer` in-process ([local.py](barabot/domains/mcp/local.py)) with `MCPServer.list_tools()` and `MCPServer.call_tool()`, as the Telegram user it talks to (the SDK's auth context variable holds an `AccessToken` with that user as subject, for the call only). Its prompt is a short framing, the connector's `INSTRUCTIONS` and the date, so a change to a tool, its description or the instructions reaches a user's own agent and this one alike. Post texts in tool results are marked untrusted in the prompt. The user's recent conversation is kept in `agent_messages`, at most 40 messages and a day, so follow-ups such as "and in @another_chat too" work.

Changes wait for the user. A tool that is not read-only (`add_subscription`, `update_subscription`, `remove_subscription`) never runs in the loop: the call is kept in `agent_proposals` and the bot shows it as a card, the new subscription or what changes from what, with Confirm and Cancel. Confirm runs exactly the stored call through the same in-process path, as the user who tapped; only the user's newest proposal acts, for a day. The model learns the outcome in its next turn. Read-only tools (`list_subscriptions`, `preview_subscription`, `get_preview`, `explain_post`) run directly. While a turn runs, the bot shows its tool calls as thinking steps ("Reading your subscriptions", "Checking recent posts in @flats"). A preview the agent starts that outlasts its 20-second wait comes later as a bot message with the full result, like `/preview`'s. A reply to a listing notification gives the agent the post's link and the notification's text, so "why did I get this?" reaches `explain_post`. A provider failure or a timeout gets a short apology in the user's language.

Every model request is charged to the user under the `agent` spend source, see [Spend](#spend). Events: `agent.turn` (rounds, tools called, outcome), `agent.confirmed`, `agent.cancelled`; the agent's tool calls record `mcp.tool` and `subscription.*` with surface `bot`.

To try it on the server without Telegram:

```bash
python -m barabot agent ask --user 123456789 "what am I subscribed to?"   # --new forgets the conversation first
```

It runs one turn with the real model as that user and prints each model request, tool call with its arguments and result, a proposed change (never run, never stored) and the answer. It sends no bot message, uses and extends the user's stored conversation, and charges the user like the bot. A preview runs on a DBOS of its own in a temporary system database, so the command never touches the service's workflows; one still going after `--wait` seconds (90) is marked failed.

## Spend

Every decider request, Jev or SubQ, is charged to the users whose subscriptions it checked, in the `spend` table. One request checks a listing against every subscription of its chat, so its cost is split equally between those subscriptions; a user with two of them pays two shares. Amounts are nano-dollars priced when the request is made at the decider's price per million input tokens, set in code ($0.042 for Jev, $0.04 for SubQ Snap), so a new price does not reprice history. `DECIDER_BUDGET_USD` limits what the active decider has spent, so each model counts its own spend; the digest and `python -m barabot spend` show each decider separately, and the hourly digest lists every user charged in the hour with their subscriptions and chats. One `Budget` instance, built in `__main__`, is injected into everything that pays or reports on spend. Requests from before the ledger are charged to no user on the first start. Each `/addsub` drafting request, about $0.0002, is charged to its user with the cost the drafter's provider reports, source `draft` and no subscription; the digest lists it as the user's drafts. It has no limit, and `DECIDER_BUDGET_USD` does not count it. The [agent](#agent-mode)'s model requests are charged the same way, logged in `agent_usage` with source `agent`, and the digest lists them as the user's agent. A [preview](#previews)'s decider requests are logged in `jev_usage` like any other and charged whole to the user who asked, source `preview` and no subscription; the digest lists them as the user's previews. They count toward their decider's spend and its `DECIDER_BUDGET_USD`, and a preview stops when the limit is reached. The mock decider is free. See [barabot/domains/budget](barabot/domains/budget).

```bash
python -m barabot spend --days 7    # total, per day and per user
```

## Usage events

Every user action lands in the `events` table, kept forever, for analytics: commands and each step of `/addsub` and `/removesub`, subscriptions created, changed and removed on any surface, previews started, replayed and pointed to, `/why` answers, agent turns and the changes users confirm or cancel, MCP tool calls and logins, Mini App opens, language picks, and the bot losing or regaining a user. A row has the time in UTC with milliseconds, the Telegram user, the surface (`bot`, `mcp` or `miniapp`; the bot's agent is `bot`), the event name, the subscription when there is one, and JSON props. Events never store what the user typed: draft events carry the `/addsub` session, which joins them to `draft_turns`. The catalog of names and props, and what each means, is `EVENTS` in [barabot/core/events.py](barabot/core/events.py); recording an unknown name raises. A failed write only logs a warning, so it never breaks the action.

A user's first event also adds their row to `users`. Every five minutes `NewUsersReporter` logs how many people came at `notice`, which aenaut-notify forwards to Telegram, for example `3 new user(s): bot 2, mcp 1; 57 in total`. The surface is the one of each person's first event. A period without arrivals logs nothing. Users who were in the database before the table existed are not announced.

There is no dashboard. An agent queries the production database read-only over ssh and charts the result, with the `barabot-analytics` skill in agent-home.

## Web server

One HTTP server serves every web part of barabot under one public HTTPS URL: the Mini App under `/app`, and the MCP connector at the root, where its OAuth metadata has to live. Each domain builds its own app; [barabot/core/web.py](barabot/core/web.py) only puts them under one URL.

1. Publish the local port over HTTPS on port 443. Claude connects from Anthropic's servers and [cannot use a URL that names a port](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp), so barabot refuses a `PUBLIC_URL` with one. On the server each installation has its own Tailscale node, so each has its own 443: a userspace `tailscaled` from [tailscaled-barabot@.service](packaging/systemd/tailscaled-barabot@.service), here the node `barabot`, which makes `PUBLIC_URL=https://barabot.ilish-leaffish.ts.net`:

```bash
cp packaging/systemd/tailscaled-barabot@.service /etc/systemd/system/ && systemctl daemon-reload && systemctl enable --now tailscaled-barabot@prod
tailscale --socket=/run/tailscale-prod/tailscaled.sock up --hostname=barabot    # open the login link it prints
tailscale --socket=/run/tailscale-prod/tailscaled.sock funnel --bg --https=443 http://127.0.0.1:8765
```

2. Write `config/web.env`:

```bash
PUBLIC_URL=https://barabot.ilish-leaffish.ts.net
WEB_PORT=8765
```

Barabot does not start without this file; `run --check` prints `web=<url>`. An installation that still has `MCP_PUBLIC_URL` and `MCP_PORT` in `config/mcp.env` fails the check with a message to move them here.

## MCP connector

Users can manage subscriptions from their own agent. Barabot serves a remote MCP server at `<PUBLIC_URL>/mcp` with tools to list, add, update and remove subscriptions over `BarabotApi`, `explain_post(link)`, which says which of the user's subscriptions checked a post and how surely, and two for [previews](#previews): `preview_subscription` takes texts and chats, or a saved `subscription_id`, with `hours` and `limit`; it returns the result when the job finishes within 20 seconds, otherwise the job ID and what barabot reads of each chat, and `get_preview(job_id)` fetches it later, for the calling user only. The server's instructions and its `new_subscription` prompt are built from the bot drafter's own rules and examples, so a fix found on the drafter's bench reaches agents too; the connector adds only what is its own: chats, preview before add, preview again once a chat is read, and that notifications are the whole product. The bot's own [agent](#agent-mode) uses the same server, tools and instructions in-process. The user adds that URL as a connector in Claude or another MCP client with OAuth and logs in with Telegram once. Barabot is the OAuth server for the client; Telegram's [OpenID Connect login](https://core.telegram.org/bots/telegram-login) tells it who the user is. The login asks for `telegram:bot_access`, so the bot can send listings without `/start`, and the bot greets the user right after the login. The code is in [barabot/domains/mcp](barabot/domains/mcp).

Setup:

1. Set up the [web server](#web-server).
2. In @BotFather, open the bot, then **Login Widget**. Copy the Client ID and Client Secret, and add `<PUBLIC_URL>/telegram/callback` to Allowed URLs.
3. Write `config/mcp.env`:

```bash
TELEGRAM_LOGIN_CLIENT_ID=...
TELEGRAM_LOGIN_CLIENT_SECRET=...
```

Barabot does not start without this file; `run --check` prints `mcp=<url>`. OAuth clients, codes and tokens live in the `oauth_*` tables; tokens are stored as hashes. Access tokens last an hour, refresh tokens 90 days and rotate on use.

## Mini App

The bot's menu button opens a Telegram Mini App at `<PUBLIC_URL>/app/` with the user's subscriptions and the status of each chat. Each subscription has a pencil and a trash button on the right. The trash removes it after a confirmation. Each chat the user named has a light cross that stops reading that chat, a folder with its chats, after a confirmation; on the last chat it offers to remove the subscription instead. Adding and changing happen in the chat: "Add subscription" opens the chat with the bot and starts `/addsub`, the pencil starts `/editsub`. With no subscriptions the page fits one screen and does not scroll. The [web server](#web-server) serves it, so it needs no setup of its own; barabot sets the menu button on every start. The page identifies the user by Telegram's `initData`, checked with the bot token. The code is in [barabot/domains/miniapp](barabot/domains/miniapp).

## Deploy

The server runs barabot next to the tgmux gateway, with the same branch scheme as tgmux. `dev` is where work lands, `prod` is what the server runs. A push to `prod` deploys itself within about a minute:

```bash
git push origin dev:prod     # fast-forward only: prod never gets ahead of dev
```

`barabot-deploy.timer` runs [packaging/deploy.sh](packaging/deploy.sh) `--auto` every minute. When `origin/prod` moves, it checks out the commit, runs `uv sync --locked --extra tgmux --no-dev` into `/opt/barabot/.venv`, updates the systemd units from [packaging/systemd](packaging/systemd), runs `python -m barabot run --check` and restarts `barabot.service`. If the check fails or the service does not stay up for 10 seconds, it restores the previous commit. It logs the result to journald as `barabot-deploy`: success at `notice`, failure and rollback at `err`. On aenaut, aenaut-notify forwards both to Telegram. A failed commit is not retried until `prod` moves again, and the timer never starts a service you stopped. By hand: `barabot-deploy`, `barabot-deploy --dry-run`, `barabot-deploy REF`.

First install on the server, as root. uv goes to `/usr/local/bin`, where the deploy timer finds it. The venv must use the system `python3`, because `barabot.service` cannot see a Python that uv downloads into `/root`.

```bash
curl -LsSf https://astral.sh/uv/0.12.13/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
git clone -b prod https://github.com/aenadgrleey/barabot.git /opt/barabot
cd /opt/barabot && UV_NO_MANAGED_PYTHON=1 uv sync --locked --extra tgmux --no-dev --compile-bytecode
ln -s /opt/barabot/packaging/deploy.sh /usr/local/bin/barabot-deploy
ln -s /opt/barabot/packaging/deploy.sh /etc/aenaut-deploy/projects/barabot

# config/ is not in git: .env (BARABOT_ENV=prod, TELEGRAM_BACKEND=tgmux), telegram.env, processor.env, bot.token
mkdir -p -m 700 /opt/barabot/config /opt/barabot/data
tgmux integration add barabot        # if the gateway does not register on first connect
cd /opt/barabot && .venv/bin/python -m barabot run --check

cp /opt/barabot/packaging/systemd/barabot{,-deploy}.service /opt/barabot/packaging/systemd/barabot-deploy.timer /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now barabot barabot-deploy.timer
journalctl -u barabot -f
```

A server installed before the move to uv runs the old deploy script, which looks for `requirements-tgmux.txt`, so the first `uv.lock` commit is deployed once by hand with the new script. Install uv as above, then:

```bash
systemctl stop barabot-deploy.timer             # before the push, or the old script fails and rolls back
git push origin dev:prod                        # from your machine
git -C /opt/barabot fetch origin
git -C /opt/barabot show origin/prod:packaging/deploy.sh > /root/barabot-deploy-uv.sh
bash /root/barabot-deploy-uv.sh && rm /root/barabot-deploy-uv.sh
systemctl start barabot-deploy.timer
```

`uv sync` updates the existing `.venv` to match `uv.lock`. If the timer got there first, it reports a failed deploy and rolls back; the same steps then finish the move. After that, the timer runs the new script.

`barabot.service` hides `/root` except `/root/.local/state/tgmux/default`, where the gateway socket and the integration lock live.

## Stage

Stage is a second installation on the same server, `/opt/barabot-stage`, for trying a branch on a separate debug bot before it reaches prod. Push any branch to `stage` and it is live there within about a minute:

```bash
git push -f origin HEAD:stage     # stage is throwaway: force-push whatever you want to see
```

`barabot-stage-deploy.timer` runs the same [packaging/deploy.sh](packaging/deploy.sh): the script deploys the installation it lives in, so `/opt/barabot-stage` follows `origin/stage` and restarts `barabot-stage.service`, with the same check, rollback and journald messages, tagged `barabot-stage-deploy`. A commit without the mirror scraper is refused, so rebase old branches on dev first. By hand: `barabot-stage-deploy`, `barabot-stage-deploy --dry-run`, `barabot-stage-deploy REF`.

Stage has its own bot token, database, subscriptions and spend, but no Telegram user session. `MIRROR_FROM=/opt/barabot` in its `config/.env` replaces the scraper and the joiner with [the mirror](barabot/domains/scraper/mirror.py): it copies prod's messages and photos out of prod's database every 10 seconds, and a subscription's chat is joined on stage when prod has joined it. A chat prod does not read fails with that reason in the Mini App, so add it to a prod subscription first. Every chat is copied from `BACKFILL_HOURS` back the first round stage watches it, also one joined later, which is what a preview waits for. Stage never joins chats and never uses the user account. Its own subscriptions go through the full pipeline, but with `DECIDER=mock` [the mock decider](barabot/domains/processor/mock.py) answers instead of a model: a subscription fits when every word of its query appears in the text. Stage then makes no decider requests and spends nothing, so prod stays the only installation that pays to decide a listing. `MIRROR_FROM` and `DECIDER=mock` are refused with `BARABOT_ENV=prod`.

Port 443 of each name is one installation's, and claude.ai only connects to MCP servers on 443. So stage has its own Tailscale node, `barabot-stage`, from the same [tailscaled-barabot@.service](packaging/systemd/tailscaled-barabot@.service) as prod's, and Funnel publishes `https://barabot-stage.ilish-leaffish.ts.net` on its port 443. The Mini App, the MCP connector and the Telegram login all work there as on prod.

| File in `/opt/barabot-stage/config` | Contents |
| --- | --- |
| `.env` | `BARABOT_ENV=develop`, `TELEGRAM_BACKEND=tgmux` (unused), `MIRROR_FROM=/opt/barabot`, `DECIDER=mock`, `BACKFILL_HOURS` |
| `telegram.env`, `processor.env` | Copies of prod's: the same Telegram application, and the decider key for trying a real decider with `DECIDER=jev` |
| `drafter.env` | An OpenRouter key for `/addsub` and the agent |
| `web.env` | `PUBLIC_URL=https://barabot-stage.ilish-leaffish.ts.net`, `WEB_PORT=8766` |
| `mcp.env` | The debug bot's Login Widget client ID and secret from @BotFather, with `https://barabot-stage.ilish-leaffish.ts.net/telegram/callback` in its Allowed URLs |
| `bot.token` | The debug bot, written by `python -m barabot bot auth <token>` |

First install, as root on the server, after prod is installed:

```bash
git clone -b stage https://github.com/aenadgrleey/barabot.git /opt/barabot-stage
cd /opt/barabot-stage && UV_NO_MANAGED_PYTHON=1 uv sync --locked --extra tgmux --no-dev --compile-bytecode
mkdir -p -m 700 config data && cp /opt/barabot/config/{telegram,processor}.env config/
# write config/.env, drafter.env, web.env and mcp.env as above, then:
.venv/bin/python -m barabot bot auth <debug bot token> && .venv/bin/python -m barabot run --check
ln -s /opt/barabot-stage/packaging/deploy.sh /usr/local/bin/barabot-stage-deploy
systemctl enable --now tailscaled-barabot@stage
tailscale --socket=/run/tailscale-stage/tailscaled.sock up --hostname=barabot-stage    # open the login link it prints
tailscale --socket=/run/tailscale-stage/tailscaled.sock funnel --bg --https=443 http://127.0.0.1:8766
cp packaging/systemd/barabot-stage{,-deploy}.service packaging/systemd/barabot-stage-deploy.timer /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now barabot-stage barabot-stage-deploy.timer
```

The server has under 1 GB of RAM and prod takes about 210 MB. `barabot-stage.service` is throttled above 250 MB, killed above 400 MB and is the OOM killer's first choice, so stage gives way before prod does. `systemctl stop barabot-stage` frees the memory; the timer does not start a stopped service.

## Tests

```bash
uv run pytest -q
uv run ruff check
uv run ruff format --check
uv run pyright
```

The test run takes about a minute, mostly DBOS. Ruff uses its default rule set with the exceptions in [pyproject.toml](pyproject.toml); `uv run ruff check --fix` and `uv run ruff format` apply its fixes. Pyright reads library code where a library has no type hints, which is how it checks calls into Telethon.
