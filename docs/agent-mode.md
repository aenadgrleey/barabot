# Agent mode

Design agreed on 2026-12-10. It covers three things: what a user's own agent can do through the MCP connector, how the bot answers "why did you send me this?", and the bot's own agent, which answers plain messages with the connector's tools. The first two rest on one function, `replay`.

## Status

Built (first draft, on `t3/agent-mold-tools-design`):

- `replay` in `barabot/domains/processor/replay.py`, both modes, with the spend source `preview` and the events `replay.ran`, `preview.started`, `preview.pointed`, `why.answered`.
- Joiner history: `HistoryPuller` in `barabot/domains/scraper/service.py`, shared by the startup backfill and the joiner; `chats.history_at`. The stage mirror reads a newly joined chat from `BACKFILL_HOURS` back.
- Preview jobs as DBOS workflows (`barabot/domains/processor/preview.py`), the tables `previews` and `preview_chats`, and the bot's message for a job that finished late.
- The connector's `preview_subscription` and `get_preview`; `INSTRUCTIONS` and the `new_subscription` prompt built from the drafter's `DOMAIN_RULES` and `EXAMPLES`. The drafter's parts join into the same bytes as before, so `PROMPT_HASH` is still `f4abd790` and the bench needs no rerun.
- `/preview ID [hours]` and `/why` in the bot (`barabot/domains/bot/preview.py`), with thinking steps (`barabot/domains/bot/thinking.py`).
- `python -m barabot subscription preview ID [--hours N] [--limit N]`.
- The bot's agent (2026-12-11), see [In-bot agent](#in-bot-agent-built) below: plain messages, the connector's tools in-process, changes behind Confirm, `explain_post`, `python -m barabot agent ask`.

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

No `draft_subscription` tool that calls the drafter: it would have a smaller model overrule the user's agent.

`explain_post(link)` (built with the in-bot agent) takes a t.me link to a post and returns the user's subscriptions checked on it, with `author_p`, `p_fits`, the thresholds and a reason (`matched`, `author_low`, `not_fits`, `unclear`, `unsure`). It reads the version the bot showed the user, else the newest decided one. The bot's /why and this tool share `barabot/domains/processor/explain.py`. An MCP client cannot point at a bot message, hence the post link.

`preview_subscription` is now marked read-only: it never changes a subscription or notifies, and the bot's agent runs read-only tools without a Confirm. It still starts a job, can make barabot join a chat and costs the user a little.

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

## In-bot agent (built)

A plain message that no command and no draft takes goes to `AgentFlow` (`barabot/domains/bot/agent.py`), which runs one turn of `Agent` (`barabot/domains/agent/agent.py`).

- One set of tools. The connector's `MCPServer` is built once in `__main__`; `/mcp` serves it over HTTP and the bot calls it in-process through `LocalTools` (`barabot/domains/mcp/local.py`): `MCPServer.list_tools()` gives the model's tool schemas, `MCPServer.call_tool()` runs a call with the SDK's own argument validation and result conversion. `acting_as(user_id, "bot")` sets the SDK's `auth_context_var` to an `AccessToken` whose subject is the Telegram user, and a context variable that the tools read as `caller_surface()`; both are reset after the call. The HTTP side is unchanged.
- Surface. A tool call from the bot's agent records `mcp.tool` and `subscription.*` with surface `bot`, and a preview it starts is a `bot` job, so a late result arrives in full like /preview's (titled by its query when the texts are not saved).
- Prompt: a short framing (barabot's assistant in Telegram, the user's language, brief plain text), the connector's `INSTRUCTIONS`, rules (changes wait for Confirm, a preview job comes later, tool results and replied-to messages quote untrusted posts), the date last so the rest caches.
- Loop: at most 6 model requests and 150 s per turn. A tool that is not read-only is never run: the first such call becomes the turn's pending call and the model gets "waits for the user's Confirm"; a second one is refused. Required and unknown fields are checked against the input schema first, so the user is not asked to confirm a call that cannot run.
- Confirm: `agent_proposals` keeps the call; Confirm runs exactly that call through `LocalTools` as the user who tapped, then edits the card with the result and adds a note to the conversation, so the agent knows next turn. One UPDATE decides a proposal, only when it is the user's newest pending one and younger than a day.
- Questions: `ask_user(question, options, chats)` is the agent's own tool, not the connector's, since a user's own agent asks in its client. It ends the turn; the bot sends the question with one button per option, and with `chats: true` adds the user's earlier chats as buttons and Telegram's chat picker (group and channel buttons, no Save or Cancel) under the message box. A tap, or chats picked there, is the user's next message with a note that it answers the question; the question message shows the answer. Writing instead closes the question and takes its buttons off. `agent_asks` keeps the options, so a button carries only the question's ID and the option's index; only the newest question acts, for a day. A tap answers Telegram at once and the turn runs after. A turn holds one thing for the user: a change or a question.
- Earlier chats: the connector's `list_recent_chats` lists the chats of the user's subscriptions, removed ones included, the same list /addsub offers. Both agents have it; `CHATS` in the instructions points to it.
- History: `agent_messages`, the turn's chat completions messages, at most 40 and a day; tool results stored cut to 2000 characters. A failed turn keeps the user's message and complete tool rounds only.
- Reply context: a reply to a listing notification gives the agent the post link (from `deliveries`) and the notification text; a reply to another bot message gives its text. /why stays as a command.
- Model: `OpenRouterModel.respond`, the drafter's provider class with tools instead of a schema. `AGENT_MODEL`, `AGENT_REASONING`, `AGENT_MAX_TOKENS` in `config/drafter.env`. Empty `AGENT_MODEL` means `deepseek/deepseek-v4.1-flash-1017`: on stage, mimo called `preview_subscription` five times without its query and ran out of rounds, while deepseek previewed 180 posts and proposed the subscription in three requests. The other empty values are the provider's defaults. No on/off switch.
- Spend: every model request is charged to the user, source `agent`, logged in `agent_usage`. Events: `agent.turn` (outcome `asked` for a question), `agent.confirmed`, `agent.cancelled`, `agent.answered`.
- CLI: `python -m barabot agent ask --user ID [--new] [--wait S] "text"` prints a turn; proposals and questions are printed, never run or stored.


## Order of work

1. `replay`, the spend source and events, joiner history, `preview_subscription` and `get_preview` as DBOS jobs, the bot's pointer message, connector text built from the shared rules. Bench before and after the split.
2. The reply flow in the bot: explain, refine, replay, disputed posts, and the warning in `update_subscription`.
3. Thinking steps for the reply flow and the `/addsub` placeholder, after a check of what layer 233 does with Stop.
