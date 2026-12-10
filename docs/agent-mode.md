# Agent mode

Design agreed on 2026-12-10. It covers two things: what a user's own agent can do through the MCP connector, and how the bot answers "why did you send me this?". Both rest on one function, `replay`.

## Status

Built (first draft, on `t3/agent-mold-tools-design`):

- `replay` in `barabot/domains/processor/replay.py`, both modes, with the spend source `preview` and the events `replay.ran`, `preview.started`, `preview.pointed`, `why.answered`.
- Joiner history: `HistoryPuller` in `barabot/domains/scraper/service.py`, shared by the startup backfill and the joiner; `chats.history_at`. The stage mirror reads a newly joined chat from `BACKFILL_HOURS` back.
- Preview jobs as DBOS workflows (`barabot/domains/processor/preview.py`), the tables `previews` and `preview_chats`, and the bot's message for a job that finished late.
- The connector's `preview_subscription` and `get_preview`; `INSTRUCTIONS` and the `new_subscription` prompt built from the drafter's `DOMAIN_RULES` and `EXAMPLES`. The drafter's parts join into the same bytes as before, so `PROMPT_HASH` is still `f4abd790` and the bench needs no rerun.
- `/preview ID [hours]` and `/why` in the bot (`barabot/domains/bot/preview.py`), with thinking steps (`barabot/domains/bot/thinking.py`).
- `python -m barabot subscription preview ID [--hours N] [--limit N]`.

Not built: refining from a reply, the disputed-posts table, replaying disputed posts in `update_subscription`, the `/addsub` placeholder draft, Stop, and a Tasks wrapper over the job store.

Found while building:

- The client form of the draft action is `InputSendMessageRichMessageDraftAction(rich_message=InputRichMessage(...))`. `SendMessageRichMessageDraftAction` carries a server-side `RichMessage` and is what clients receive. `SendMessageStopDraftAction(random_id)` takes the draft away after the answer.
- History pulled at a join goes through the normal pipeline, so it would have been notified. The notifier now never sends a first message about a listing posted before the chat's `joined_at`.

## Why

The drafter prompt (`barabot/domains/bot/drafter/__init__.py`) carries about a dozen fixes found on the bench (`bench/drafter/README.md`): the user's counterpart as `author`, only the kind of thing and the city in a seller's `query`, author conditions such as "без агентств" kept out of `query`, unknown words kept letter for letter, no invented city, lost and found as one side, the local glossary. The connector's `INSTRUCTIONS` in `barabot/domains/mcp/server.py` predates the bench and has none of them, so a user's agent repeats the drafter's old mistakes.

An agent can also do what the bot cannot afford mid-conversation: try a wording on real posts, look at what matched, reword, try again.

## replay

One function, used by every surface:

```
replay(author, author_not, query, chats, since, limit)   # recent listings of these chats
replay(author, author_not, query, listings)              # exact versions: (chat, album, ref, version)
```

- Reads stored listings. Exact versions come from `listing_versions`, the text and media the decider read, so a disputed post is replayed as it was, not as it reads now.
- Runs them through the active decider with the processor's match rule, the photo round included.
- Returns each listing with matched or not, `author_p`, `p_fits`, how far each is from the threshold, a text snippet and a t.me link.
- Never writes `matches`: that table drives notifications.
- Charges the user in the spend ledger under a new source, and records an event (add both to `EVENTS` and the budget docs).
- Caps by listing count as well as hours; a flea market posts hundreds a day.

Limits:

- Only chats barabot reads have history. A new chat has none until the joiner is in and has pulled history (below).
- `joined_bot` chats never get history: bots cannot page it. They replay only what arrived after the bot joined.
- Stage runs the mock decider, so stage previews test the flow, not the wording.
- Jev itself is wrong on some posts (3 bench posts with gold subscriptions), and answers vary between runs. Report margins, not only verdicts.

## Joiner history (built)

After the scraper account joins a chat, the joiner pulls its last `BACKFILL_HOURS` of messages through the same `iter_messages` loop as `ScraperService._run_backfill` and hands them to `MessageIngest`. Before this, a chat joined later started empty. The notifier holds back listings posted before the join, so the history serves previews and is never delivered.

## Connector

Tools:

| Tool | State | What it does |
|---|---|---|
| `list_subscriptions` | exists | Unchanged |
| `preview_subscription(author, author_not, query, chats, hours, limit)` or `(subscription_id, hours, limit)` | built | Starts a preview job. Waits a short time; returns the result if it finished, otherwise a job id and status, such as "waiting for @chat to be joined". Per chat it says whether barabot reads it, is joining it, or reads it as the bot since a date. |
| `get_preview(job_id)` | built | The job's status or result |
| `add_subscription` | exists | Unchanged. Replays the subscription's disputed posts (none yet on add) |
| `update_subscription` | exists; extension not built | Replays the subscription's disputed posts and warns, naming the post, when one flips. Never refuses to save |
| `remove_subscription` | exists | Unchanged |

Backfill is the agent's preview: the agent pulls recent matches with `preview_subscription` and shows them in the conversation. The bot never delivers them as notifications, so `deliveries` is untouched. Bot users get no backfill; their subscriptions start when saved, as today.

No `draft_subscription` tool that calls the drafter: it would have a smaller model overrule the user's agent. No `explain_match` tool: "why" is asked on the notification, in the bot (below).

Preview jobs are DBOS workflows, so they survive restarts, and their results are stored under the job id. The agent cannot be woken when a job finishes: in claude.ai it is idle between turns, and the connector runs stateless HTTP with JSON responses, so it cannot push progress either. When a job finishes after the tool returned, the bot sends the user a short pointer ("Preview for 'сдаёт квартиру' is ready, 4 posts. Ask your assistant."); the posts stay with the agent. The 2026-07-28 MCP spec has a Tasks extension (`tasks/get`, `tasks/update`) and mcp 2.3.0 has the extension plumbing (`mcp/server/extension.py`), but no Tasks extension is built in and Claude's client support is unconfirmed. Keep the job store shaped so Tasks can wrap it later.

Text:

- Split `PROMPT` into the domain rules (sides, query, words, author conditions, glossary, examples) and the bot's framing (schema, question format, trust). `INSTRUCTIONS` and the `new_subscription` prompt are built from the domain rules, so a bench fix reaches both surfaces. The bench must score the same after the split.
- The `new_subscription` prompt gains a step: preview before add, and reword when obvious posts are missed or wrong ones match.
- The instructions tell the agent that a chat not read yet gives an empty preview, and to preview again once `list_subscriptions` shows it `joined_scraper`.

## Why did you send me this (explain built, refine not)

A user replies to a notification. The bot resolves it through `deliveries.bot_message_id` to the listing, and through `matches` to the user's subscriptions that matched it and with what probabilities, and answers in plain words: "Matched 'сдаёт квартиру / квартира до 600€': author 0.82, query fits."

When the user says what is wrong ("this is a buyer"), the drafter proposes new texts the way `/editsub` does, and `replay` checks them on that exact version. The bot shows the result and offers Save either way; when the post still matches, it says so. Jev is sometimes the one at fault, and no wording fixes that.

Every disputed post is kept per subscription, in a new table: listing key, version, whether it should match. Every later edit, from the bot or the agent's `update_subscription`, replays all of them and warns when one flips. Each subscription grows its own small bench from real complaints.

## Thinking steps in the bot (built for /preview and /why)

Bot API 10.2 (2026-07-14) added a thinking block in rich drafts (`<tg-thinking>`, `InputRichBlockThinking`), and 10.3 (2026-08-24) a Stop button (`can_stop`, `keep_on_stop`) with a `stopped_message_generation` update. Private chats only. A draft is a temporary preview; the answer is sent as a normal message. Steps are lines inside the block, resent with the same draft each time a step changes.

The bot talks MTProto through Telethon. Its layer 233 has `PageBlockThinking(text)` in `InputRichMessage(blocks=...)`, sent as `InputSendMessageRichMessageDraftAction(rich_message, can_stop, keep_on_stop, random_id)` through `messages.setTyping`; the same `random_id` updates one draft. No update for a pressed Stop was found in that layer, so `can_stop` is off. A refused draft is logged once, and the command answers without it.

The reply flow shows real pipeline stages, not model reasoning:

1. Finding which subscription matched (#3)
2. Why: author 0.82, query fits
3. Rewording the subscription
4. Checking it on this post
5. Checking the 4 earlier disputed posts

Stop cancels the workflow. In `/addsub` the drafter answers in under 2 seconds, so an empty draft ("Thinking…") is enough there.

Not confirmed: how the thinking block looks once the answer arrives, and whether a draft expires after 30 seconds (one third-party blog says so). If it does, a long replay has to resend it.

## Order of work

1. `replay`, the spend source and events, joiner history, `preview_subscription` and `get_preview` as DBOS jobs, the bot's pointer message, connector text built from the shared rules. Bench before and after the split.
2. The reply flow in the bot: explain, refine, replay, disputed posts, and the warning in `update_subscription`.
3. Thinking steps for the reply flow and the `/addsub` placeholder, after a check of what layer 233 does with Stop.
