"""Unified entry point: `python -m barabot run [--check]`.

Composer. Starts DBOS, then wires the runtime services (scraper, bot)
into a single `asyncio.TaskGroup` with one shared shutdown `asyncio.Event`.
Every service follows the contract in `barabot.core.service.Service`:

    async start()              # open resources, attach handlers
    async run_forever(stop)    # block until stop fires
    async stop()               # symmetric teardown

Processing is not a service. It runs as DBOS workflows, and services
meet it only through DBOS and the application database.

Lifecycle:
  - Validate config FIRST via `_load_config_or_exit()`: bad .env fails
    with a clear message and exit 2, before we touch asyncio.
  - Single-instance lock via `core.locks._acquire_lock` + PID file.
  - Migrate the app database, construct the processor, launch DBOS,
    open the processor's queue. The processor exists before launch so
    DBOS can recover its runs; the scraper may enqueue from its first
    event, so all of this precedes the services.
  - Construct all services, then `start()` each before any can race.
    If any start() raises, we never run.
  - Inside one TaskGroup, spawn each service's `run_forever(stop)`.
    On the first exception the group cancels siblings: a torn
    half-process is worse than a clean exit.
  - SIGTERM/SIGINT sets `stop`. The second signal force-exits.
  - Finally: started services stop in reverse order, then DBOS shuts
    down, regardless of how we exited.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from barabot.api import BarabotApi
from barabot.core import db, durable
from barabot.core.config import Config
from barabot.core.locks import _acquire_lock, _release_lock, _remove_pid, _write_pid
from barabot.core.service import Service
from barabot.core.setup_hints import (
    PROCESSOR_COMMAND,
    PROJECT_ROOT,
    SCRAPER_COMMAND,
    SETUP_COMMAND,
    missing_setup_commands,
    next_setup_command,
    setup_guidance_commands,
)
from barabot.core.telegram import TelegramConfigError
from barabot.core.web import WebService
from barabot.domains.agent.agent import Agent
from barabot.domains.bot.client import TelethonSender, make_bot_client
from barabot.domains.bot.drafter import Model, ModelDrafter
from barabot.domains.bot.drafter.openrouter import OpenRouterModel
from barabot.domains.bot.groups import GroupAsker, GroupMembership, require_group_reading
from barabot.domains.bot.new_users import NewUsersReporter
from barabot.domains.bot.notifier import Notifier
from barabot.domains.bot.preview import PreviewPointer
from barabot.domains.bot.service import BotService, TelethonScreen
from barabot.domains.budget import Budget
from barabot.domains.mcp.local import LocalTools, ToolOutcome
from barabot.domains.mcp.server import build_connector, connector_app, login_bot_mismatch
from barabot.domains.miniapp import routes as miniapp
from barabot.domains.processor import jev, mock, subq
from barabot.domains.processor.listing import ListingProcessor
from barabot.domains.processor.matching import Decider
from barabot.domains.processor.preview import PreviewJob, PreviewJobs
from barabot.domains.processor.replay import DEFAULT_HOURS, DEFAULT_LISTINGS, Replayer
from barabot.domains.processor.stats import StatsReporter
from barabot.domains.scraper import JoinerService, ScraperService
from barabot.domains.scraper.bot_scraper import BotScraper
from barabot.domains.scraper.ingest import MessageIngest
from barabot.domains.scraper.joiner import ChatJoiner
from barabot.domains.scraper.mirror import MirrorJoiner, MirrorScraper, Source
from barabot.domains.scraper.photos import PhotoDownloader
from barabot.domains.scraper.service import joined_chat_ids, make_client

log = logging.getLogger("barabot")


def _configure_logging(level: str) -> None:
    from barabot.core.logs import setup_logging

    setup_logging(level)


def _load_config_or_exit(*, setup_root: Path | None = None) -> Config:
    """Load + validate config, or print+exit on failure.

    Single source of truth for the .env read. Both `--check` and the
    bare `run` path funnel through here so they share one parser and
    one set of error messages.
    """
    from barabot.core.config import load as barabot_load

    try:
        return barabot_load()
    except TelegramConfigError as exc:
        print(f"config check failed: {exc}", file=sys.stderr)
        sys.exit(2)
    except Exception as exc:
        print(f"config check failed: {exc}", file=sys.stderr)
        commands = setup_guidance_commands(setup_root or PROJECT_ROOT)
        if commands:
            print("missing setup:", file=sys.stderr)
            for command in commands:
                print(f"  {command}", file=sys.stderr)
        sys.exit(2)


def _check_config() -> int:
    """`run --check`: validate .env, print summary, return exit code."""
    cfg = _load_config_or_exit()
    mismatch = login_bot_mismatch(PROJECT_ROOT / "config" / "bot.token", cfg.mcp.login_client_id)
    if mismatch:
        print(f"config check failed: {mismatch}", file=sys.stderr)
        return 2
    pending = missing_setup_commands(PROJECT_ROOT, cfg.telegram)
    if pending:
        print("config check failed: setup is incomplete", file=sys.stderr)
        print("missing setup:", file=sys.stderr)
        for command in dict.fromkeys([SETUP_COMMAND, *pending]):
            print(f"  {command}", file=sys.stderr)
        return 2
    scraper = f"mirror:{cfg.mirror_from}" if cfg.mirror_from else cfg.telegram.backend
    print(
        f"barabot config ok: scraper={scraper} "
        f"log_level={cfg.log_level} decider={cfg.decider.name} web={cfg.web.public_url} mcp={cfg.web.mcp_url}"
    )
    return 0


def _build_matching(cfg: Config, budget: Budget) -> tuple[Decider, PhotoDownloader]:
    """The decider, and a photo downloader configured by its ImageSpec.

    DECIDER picks the model; the scraper never sees the decider, only its `images`.
    """
    from typesafe_sdk import AsyncTypeSafeClient

    decider: Decider
    if cfg.decider.name == "mock":
        decider = mock.MockDecider()
    elif cfg.decider.name == "subq":
        client = subq.make_client(cfg.decider.api_key)
        decider = subq.SubqDecider(client, budget, cfg.decider.model or subq.MODEL)
    else:
        client = AsyncTypeSafeClient(api_key=cfg.decider.api_key)
        decider = jev.JevDecider(client, budget, cfg.decider.model or jev.MODEL)
    return decider, PhotoDownloader(decider.images, cfg.media_dir)


def _build_drafter(cfg: Config, budget: Budget) -> ModelDrafter:
    """The /addsub drafter, from DRAFTER, DRAFTER_MODEL, DRAFTER_REASONING and DRAFTER_MAX_TOKENS."""
    model: Model
    match cfg.drafter.name:
        case "openrouter":
            model = OpenRouterModel(
                cfg.drafter.api_key,
                cfg.drafter.model,
                reasoning=cfg.drafter.reasoning,
                max_tokens=cfg.drafter.max_tokens,
            )
        case name:  # config.load refuses any other name
            raise RuntimeError(f"No drafter named {name!r}")
    log.info(
        "Drafting subscriptions with %s on %s, reasoning %s",
        model.name,
        cfg.drafter.name,
        cfg.drafter.reasoning or "default",
    )
    return ModelDrafter(model, budget)


# The drafter's mimo cannot drive tools: on stage it called preview_subscription five times without
# its query and ran out of rounds. deepseek-v4.1-flash previewed and proposed in three requests.
AGENT_MODEL = "deepseek/deepseek-v4.1-flash-1017"


def _build_agent_model(cfg: Config) -> OpenRouterModel:
    """The agent's model: the drafter's provider and key, with AGENT_MODEL, AGENT_REASONING and AGENT_MAX_TOKENS."""
    match cfg.drafter.name:
        case "openrouter":
            model = OpenRouterModel(
                cfg.drafter.api_key,
                cfg.agent.model or AGENT_MODEL,
                reasoning=cfg.agent.reasoning,
                max_tokens=cfg.agent.max_tokens,
            )
        case name:  # config.load refuses any other name
            raise RuntimeError(f"No drafter named {name!r}")
    log.info("Agent mode with %s on %s, reasoning %s", model.name, cfg.drafter.name, cfg.agent.reasoning or "default")
    return model


def _bot_token(cfg: Config) -> str:
    return cfg.bot_token_path.read_text(encoding="utf-8").strip()


def _build_services(
    cfg: Config,
    processor: ListingProcessor,
    photos: PhotoDownloader,
    budget: Budget,
    bot: TelethonSender,
    drafter: ModelDrafter,
    previews: PreviewJobs,
    agent_model: OpenRouterModel,
) -> list[Service]:
    """Construct all services. Add a new domain by adding one line here."""
    chat_photos = cfg.media_dir / "chat-photos"  # the joiner writes them, the Mini App serves them
    ingest = MessageIngest(cfg.db_path, processor.schedule)
    services: list[Service]
    if cfg.mirror_from is not None:
        # Stage: listings come from another installation's database, chats from the chats it joined.
        source = Source(cfg.mirror_from)
        services = [MirrorScraper(cfg, source, ingest), JoinerService(MirrorJoiner(cfg.db_path, source, chat_photos))]
    else:
        # Two readers into the one ingest: the scraper account, which ScraperService connects, so it
        # comes first and stops last, and the bot, in the chats users added it to. BotService below
        # connects the bot; the bot's services come before it, so their handlers are there for the
        # updates caught up on connect. The lock keeps a claim, a request and the bot reader in step.
        tg_client = make_client(cfg)
        groups_lock = asyncio.Lock()
        scraper = ScraperService(cfg, tg_client, ingest, photos)
        services = [
            scraper,
            BotScraper(cfg.db_path, bot.client, ingest, photos, chat_photos, lock=groups_lock),
            # After a join, the joiner reads the chat's recent history with the scraper's own backfill loop.
            JoinerService(ChatJoiner(cfg.db_path, tg_client, chat_photos, history=scraper.history.pull)),
            # Where this joiner cannot enter a chat by ID: ask the owners to add the bot, and take it in.
            GroupAsker(cfg.db_path, TelethonScreen(bot), bot.link, lock=groups_lock),
            GroupMembership(cfg.db_path, bot, TelethonScreen(bot), chat_photos, lock=groups_lock),
        ]
    # One MCP server: users' own agents reach it over /mcp, the bot's agent in-process.
    connector = build_connector(cfg, cfg.db_path, bot, previews)
    agent = Agent(agent_model, LocalTools(connector), budget, cfg.db_path)
    # The Mini App's language menu switches the bot's language too.
    bot_service = BotService(
        cfg, bot, menu_url=miniapp.page_url(cfg.web.public_url), drafter=drafter, previews=previews, agent=agent
    )
    services += [
        bot_service,
        # Each domain builds its own app; the web server only puts them under one URL.
        WebService(
            cfg.web,
            [
                (
                    miniapp.PATH,
                    miniapp.build_app(
                        BarabotApi(cfg.db_path, surface="miniapp"),
                        cfg.db_path,
                        chat_photos,
                        _bot_token(cfg),
                        bot.link,
                        bot_service,
                    ),
                ),
                # The root: OAuth metadata lives in /.well-known.
                ("", connector_app(connector, cfg.web.public_url, port=cfg.web.port)),
            ],
        ),
    ]
    services.append(NewUsersReporter(cfg.db_path))
    if cfg.stats_interval_minutes:
        services.append(StatsReporter(cfg.db_path, budget, interval_seconds=cfg.stats_interval_minutes * 60))
    return services


def _announce_start(cfg: Config, budget: Budget) -> None:
    from barabot.core.db import connect
    from barabot.core.logs import notice

    conn = connect(cfg.db_path)
    try:
        active = conn.execute("SELECT count(*) FROM subscriptions WHERE active = 1").fetchone()[0]
    finally:
        conn.close()
    # Every chat barabot reads, through the scraper account or the bot.
    watched = joined_chat_ids(cfg.db_path)
    limit = f"${budget.limit_usd:.2f}" if budget.limit_usd else "no limit"
    notice(
        log,
        "barabot up: watching %d chat(s), %d active subscription(s), decider %s (%s), spend $%.3f of %s",
        len(watched),
        active,
        cfg.decider.name,
        cfg.decider.model or "pinned model",
        budget.spent_usd(),
        limit,
    )


async def _run_barabot() -> None:
    # Validate config BEFORE spinning up the event loop and TaskGroup.
    # A bad .env should fail with a clear message, not crash inside
    # Telethon or processing code 5s into startup. _load_config_or_exit() prints
    # the specific reason and exits non-zero.
    cfg = _load_config_or_exit()
    _configure_logging(cfg.log_level)

    lock_fd = _acquire_lock(cfg.lock_path)
    _write_pid(cfg.pid_path)
    stop = asyncio.Event()
    services: list[Service] = []
    dbos_up = False
    decider: Decider | None = None
    drafter: ModelDrafter | None = None
    agent_model: OpenRouterModel | None = None
    try:
        if cfg.mirror_from is None:
            # Before the migration: the database must stay as the previous release left it if this refuses.
            require_group_reading(_bot_token(cfg))
        db.migrate(cfg.db_path)
        budget = _build_budget(cfg)
        adopted = budget.adopt_unledgered()
        if adopted:
            log.info("Charged %d decider request(s) from before the spend ledger to no user", adopted)
        decider, photos = _build_matching(cfg, budget)
        drafter = _build_drafter(cfg, budget)
        agent_model = _build_agent_model(cfg)
        # The bot exists, unconnected, before anything that uses it:
        # BotService connects its client, Notifier and the MCP connector send through it.
        bot = TelethonSender(make_bot_client(cfg))
        # Before launch: DBOS finds the instances by name when it recovers runs.
        notifier = Notifier(cfg.db_path, bot)
        processor = ListingProcessor(cfg.db_path, cfg.media_dir, decider, notifier)
        previews = PreviewJobs(
            cfg.db_path, Replayer(cfg.db_path, cfg.media_dir, decider), PreviewPointer(cfg.db_path, bot)
        )
        durable.launch(cfg.dbos_path)
        dbos_up = True
        await processor.open()
        await notifier.open()
        services = _build_services(cfg, processor, photos, budget, bot, drafter, previews, agent_model)

        # Start every service before any can race. If one raises,
        # we tear down the already-started ones in reverse order.
        for svc in services:
            await svc.start()

        # Wire SIGTERM/SIGINT → stop. The second signal force-exits so
        # a wedged service can't hold us forever.
        loop = asyncio.get_running_loop()
        force_stop = False

        def _request_stop(sig: signal.Signals) -> None:
            nonlocal force_stop
            if force_stop:
                log.warning("received %s again, force-exiting", sig.name)
                sys.exit(1)
            force_stop = True
            log.info("received %s, shutting down", sig.name)
            stop.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, _request_stop, sig)

        _announce_start(cfg, budget)
        async with asyncio.TaskGroup() as tg:
            for svc in services:
                tg.create_task(svc.run_forever(stop), name=type(svc).__name__)
    finally:
        # Stop in reverse order, last started first: the bot drops before
        # the scraper disconnects from Telegram. DBOS goes down after both.
        for svc in reversed(services):
            try:
                await svc.stop()
            except Exception as exc:  # best-effort cleanup
                log.error("error stopping %s: %s", type(svc).__name__, exc)
        if dbos_up:
            durable.shutdown()
        if decider is not None:
            await decider.aclose()
        if drafter is not None:
            await drafter.aclose()
        if agent_model is not None:
            await agent_model.aclose()
        _remove_pid(cfg.pid_path)
        _release_lock(lock_fd, cfg.lock_path)
    log.info("barabot stopped cleanly")


def _chat_arg(raw: str) -> str | int:
    try:
        return int(raw)
    except ValueError:
        return raw


def _subscription_command(args: argparse.Namespace) -> int:
    from barabot.core.config import DATA_DIR
    from barabot.domains.bot import subscriptions

    if args.subscription_cmd == "preview":
        return asyncio.run(_preview_command(args))
    path = DATA_DIR / "barabot.sqlite"
    db.migrate(path)
    if args.subscription_cmd == "add":
        try:
            row = subscriptions.save(
                path,
                user_id=args.user,
                author=args.author,
                author_not=args.author_not,
                query=args.query,
                chats=args.chat,
            )
        except ValueError as exc:
            print(f"subscription not created: {exc}", file=sys.stderr)
            return 2
        assert row is not None, "a new subscription is always saved"
        print(f"subscription {row.id} created")
        return 0
    if args.subscription_cmd == "list":
        for row in subscriptions.list_all(path):
            state = "active" if row.active else "off"
            not_part = f" | not: {row.author_not}" if row.author_not else ""
            chats = ",".join(f"{c.ref}({c.status})" for c in row.chats)
            print(
                f"{row.id:>4} {state:6} user={row.user_id} chats={chats}\n"
                f"     author: {row.author}{not_part}\n     query: {row.query}"
            )
        return 0
    if subscriptions.deactivate(path, args.id):
        print(f"subscription {args.id} deactivated")
        return 0
    print(f"no active subscription {args.id}", file=sys.stderr)
    return 1


async def _preview_command(args: argparse.Namespace) -> int:
    """Replay a subscription over recent listings with the configured decider and print it; nothing is sent.

    The decider requests are charged to the subscription's owner, as a preview of theirs would be; no event
    is recorded, since the owner did not ask.
    """
    from barabot.domains.bot import subscriptions
    from barabot.domains.processor.replay import Wording

    cfg = _load_config_or_exit()
    _configure_logging("WARNING")
    db.migrate(cfg.db_path)
    row = next((r for r in subscriptions.list_all(cfg.db_path) if r.id == args.id), None)
    if row is None:
        print(f"no subscription {args.id}", file=sys.stderr)
        return 1
    decider, _ = _build_matching(cfg, _build_budget(cfg))
    try:
        replay = await Replayer(cfg.db_path, cfg.media_dir, decider).recent(
            row.user_id,
            Wording(row.author, row.author_not, row.query),
            subscriptions.chat_rows(cfg.db_path, row.id),
            hours=args.hours,
            limit=args.limit,
            subscription_id=row.id,
        )
    finally:
        await decider.aclose()
    print(f"subscription {row.id}{'' if row.active else ' (off)'}: {row.author} | not: {row.author_not} | {row.query}")
    print(f"decider {replay.decider or cfg.decider.name}, since {replay.since} UTC")
    for chat in replay.chats:
        print(f"  {chat.chat} ({chat.title or '?'}): {chat.status}, history {chat.history}, since {chat.since}")
    print(
        f"checked {replay.checked} of {replay.available}, {len(replay.matched)} matched, {replay.failed} failed"
        + (f", stopped: {replay.stopped}" if replay.stopped else "")
    )
    for item in replay.listings:
        mark = "MATCH" if item.matched else "     "
        answer = item.error or (
            f"author {item.author_p:.2f} ({item.author_margin:+.2f}), {item.choice} {item.p_fits:.2f} "
            f"({item.fits_margin:+.2f}), round {item.round}"
        )
        print(f"{mark} {item.posted_at} {item.link or '?'} v{item.version}: {answer}\n      {item.snippet}")
    return 0


class _CliBot:
    """The connector's bot in `agent ask`: it has a link to show and never sends."""

    async def link(self) -> str:
        return "https://t.me/<the barabot bot>"

    async def send(self, user_id: int, text: str) -> int:
        raise RuntimeError("agent ask sends no bot messages")

    async def edit(self, user_id: int, message_id: int, text: str) -> None:
        raise RuntimeError("agent ask sends no bot messages")


class _CliTurn:
    """`agent ask` output: the agent's steps, its tool calls with their arguments and results, and late previews."""

    def __init__(self) -> None:
        self.jobs: list[str] = []  # preview jobs that were still going when their tool returned

    async def thinking(self) -> None:
        print("· model request")

    async def tool(self, name: str, arguments: dict[str, object], read_only: bool) -> None:
        mark = "→" if read_only else "⏸ held for Confirm:"
        print(f"{mark} {name} {json.dumps(arguments, ensure_ascii=False)}")

    async def result(self, name: str, outcome: ToolOutcome) -> None:
        text = outcome.text if len(outcome.text) <= 1500 else outcome.text[:1500] + "…"
        print(f"  {'error' if outcome.is_error else 'result'}: {text}")
        job = (outcome.structured or {}).get("job_id")
        status = (outcome.structured or {}).get("status")
        if job and status not in ("done", "failed"):
            self.jobs.append(str(job))

    async def late(self, job: PreviewJob) -> None:
        print(f"\npreview {job.id} finished after its tool returned: {job.status}")
        if job.result is not None:
            print(json.dumps(job.to_dict(), ensure_ascii=False, indent=1)[:4000])


async def _agent_ask(args: argparse.Namespace) -> int:
    """One turn of the bot's agent with the real model, printed instead of sent.

    It uses the connector's tools in-process like the bot, the user's stored conversation (`--new` starts a new
    one) and charges the user, as a turn in the bot would. A change is printed and never run: no proposal is
    stored, so the user's buttons in the bot are untouched. Preview jobs run on a DBOS of their own, in a
    temporary system database, so this process never recovers the service's workflows; a job still going after
    `--wait` seconds is marked failed, so the joiner does not keep its chats.
    """
    cfg = _load_config_or_exit()
    _configure_logging("WARNING")
    db.migrate(cfg.db_path)
    budget = _build_budget(cfg)
    decider, _ = _build_matching(cfg, budget)
    model = _build_agent_model(cfg)
    printer = _CliTurn()
    previews = PreviewJobs(cfg.db_path, Replayer(cfg.db_path, cfg.media_dir, decider), printer.late)
    with tempfile.TemporaryDirectory(prefix="barabot-agent-") as scratch:
        durable.launch(Path(scratch) / "dbos.sqlite")
        try:
            agent = Agent(
                model, LocalTools(build_connector(cfg, cfg.db_path, _CliBot(), previews)), budget, cfg.db_path
            )
            if args.new:
                await agent.forget(args.user)
            print(f"agent {agent.model}, user {args.user}")
            result = await agent.turn(args.user, args.text, printer, cli=True)
            print(f"\noutcome {result.outcome}, {result.rounds} model request(s)")
            print(f"answer:\n{result.answer or '(none)'}")
            if result.pending is not None:
                arguments = json.dumps(result.pending.arguments, ensure_ascii=False)
                print(f"\nproposal, NOT run: {result.pending.tool} {arguments}")
            if result.question is not None:
                asked = result.question
                print(
                    f"\nquestion: {asked.text}\noptions: {list(asked.options)}, earlier chats and picker: {asked.chats}"
                )
            for job_id in printer.jobs:
                job = await previews.wait(args.user, job_id, args.wait)
                if job is not None and not job.finished:
                    await previews.abandon(job_id, "agent ask exited before the preview finished")
                    print(f"\npreview {job_id} still {job.status} after {args.wait:.0f}s; marked failed")
        finally:
            durable.shutdown()
            await decider.aclose()
            await model.aclose()
    return 0


def _build_budget(cfg: Config) -> Budget:
    """The one Budget of the process; everything that pays or reports on spend gets this instance."""
    deciders = (jev.JevDecider, subq.SubqDecider, mock.MockDecider)
    prices = {decider.source: decider.price_per_m_input for decider in deciders}
    return Budget(cfg.db_path, active=cfg.decider.name, limit_usd=cfg.budget_usd, prices=prices)


def _spend_command(args: argparse.Namespace) -> int:
    from barabot.domains.budget import to_usd
    from barabot.domains.budget.ledger import DECIDERS, PREVIEW

    cfg = _load_config_or_exit()
    db.migrate(cfg.db_path)
    budget = _build_budget(cfg)
    limit = f"${budget.limit_usd:.2f}" if budget.limit_usd else "no limit"
    print(f"total ${to_usd(budget.total_nano()):.4f}")
    for source in DECIDERS:
        spent = f"  {source} ${to_usd(budget.decider_nano(source)):.4f}"
        print(f"{spent} of {limit}, active" if source == budget.active else spent)
    print(f"  of which previews ${to_usd(budget.total_nano(PREVIEW)):.4f}")
    print(f"\nlast {args.days} day(s):")
    for day in budget.by_day(days=args.days):
        print(f"  {day.day}  ${to_usd(day.nano_usd):.4f}")
    print("\nby user, all time:")
    for row in budget.by_user():
        who = row.user_id if row.user_id is not None else "before ledger"
        print(f"  {who!s:>14}  ${to_usd(row.nano_usd):.4f}  {row.requests} request(s)")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="barabot")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Run the scraper and bot services with DBOS processing.")
    p_run.add_argument("--check", action="store_true")

    p_setup = sub.add_parser("setup", help="Configure all missing components.")
    p_setup.add_argument("-f", "--force", "--forced", action="store_true", help="Reconfigure components.")
    p_setup.add_argument(
        "--headless",
        action="store_true",
        help="Configure from environment variables without prompting.",
    )
    setup_sub = p_setup.add_subparsers(dest="setup_component")
    setup_sub.add_parser("scraper", help="Authorize the Telegram session with OTP/2FA.")

    p_processor = sub.add_parser("processor", help="Manage the processor.")
    processor_sub = p_processor.add_subparsers(dest="processor_cmd", required=True)
    processor_sub.add_parser("configure", help="Store the TypeSafe API key used to match subscriptions.")
    processor_sub.add_parser(
        "redecide", help="Mark every listing undecided; restart barabot and backfill re-checks recent ones."
    )

    p_scraper = sub.add_parser("scraper", help="One-off scraper commands. Stop barabot.service first.")
    scraper_sub = p_scraper.add_subparsers(dest="scraper_cmd", required=True)
    p_sample = scraper_sub.add_parser("sample", help="Dump recent messages of a chat as JSON lines.")
    p_sample.add_argument("chat", help="@username or chat ID")
    p_sample.add_argument("--limit", type=int, default=200)
    p_sample.add_argument("--out", type=Path, required=True)

    p_subs = sub.add_parser("subscription", help="Manage subscriptions until the bot does.")
    subs_sub = p_subs.add_subparsers(dest="subscription_cmd", required=True)
    p_add = subs_sub.add_parser("add", help="Create a subscription.")
    p_add.add_argument("--user", type=int, required=True, help="Telegram user ID to notify")
    p_add.add_argument(
        "--chat", action="append", required=True, help="@username, t.me link or marked chat ID; repeat for several"
    )
    p_add.add_argument("--author", required=True, help="What the author of a wanted message does")
    p_add.add_argument("--author-not", help="Mirror role that must not match")
    p_add.add_argument("--query", required=True, help="What the message is about")
    subs_sub.add_parser("list", help="List subscriptions.")
    p_remove = subs_sub.add_parser("remove", help="Deactivate a subscription.")
    p_remove.add_argument("id", type=int)
    p_preview = subs_sub.add_parser(
        "preview",
        help="Replay a subscription over recent listings and print what would have matched; sends nothing. "
        "The decider's cost is charged to the subscription's owner.",
    )
    p_preview.add_argument("id", type=int)
    p_preview.add_argument("--hours", type=int, default=DEFAULT_HOURS, help="How far back to look")
    p_preview.add_argument("--limit", type=int, default=DEFAULT_LISTINGS, help="Most listings to check, newest first")

    p_spend = sub.add_parser("spend", help="Show spend from the ledger: total, per day and per user.")
    p_spend.add_argument("--days", type=int, default=7, help="How many recent days to list")

    p_agent = sub.add_parser("agent", help="Try the bot's agent from the server, without Telegram.")
    agent_sub = p_agent.add_subparsers(dest="agent_cmd", required=True)
    p_ask = agent_sub.add_parser(
        "ask",
        help="Run one agent turn as a user with the real model and print it; sends nothing and runs no change. "
        "The model and any preview are charged to the user.",
    )
    p_ask.add_argument("--user", type=int, required=True, help="Telegram user ID to act as")
    p_ask.add_argument("--new", action="store_true", help="Forget the user's conversation first")
    p_ask.add_argument("--wait", type=float, default=90.0, help="Seconds to wait for a preview that is still going")
    p_ask.add_argument("text", help="The message, as the user would write it")

    p_bot = sub.add_parser("bot", help="Manage the Telegram bot.")
    bot_sub = p_bot.add_subparsers(dest="bot_cmd", required=True)
    p_bot_auth = bot_sub.add_parser("auth", help="Verify and store a BotFather token.")
    p_bot_auth.add_argument("token", help="BotFather token")

    args = parser.parse_args(argv)

    if args.cmd == "run":
        if args.check:
            return _check_config()
        asyncio.run(_run_barabot())
        return 0

    if args.cmd == "setup":
        try:
            if args.setup_component == "scraper":
                from barabot.core.setup import setup_scraper

                return asyncio.run(setup_scraper(root=PROJECT_ROOT))
            from barabot.core.setup import setup

            return asyncio.run(setup(root=PROJECT_ROOT, force=args.force, headless=args.headless))
        except TelegramConfigError as exc:
            parser.error(str(exc))
        except (KeyboardInterrupt, EOFError):
            command = SCRAPER_COMMAND if args.setup_component == "scraper" else SETUP_COMMAND
            print(f"Cancelled; rerun with:\n{command}", file=sys.stderr)
            return 130

    if args.cmd == "processor" and args.processor_cmd == "configure":
        from barabot.domains.processor.configure import ConfigurationError, configure

        try:
            saved_path = configure()
        except (KeyboardInterrupt, EOFError):
            print(f"Cancelled; rerun with:\n{PROCESSOR_COMMAND}", file=sys.stderr)
            return 130
        except ConfigurationError:
            print("processor configuration failed", file=sys.stderr)
            return 1
        print(f"Processor configuration saved: {saved_path}")
        expected_path = PROJECT_ROOT / "config" / "processor.env"
        if saved_path == expected_path:
            print(f"Next: {next_setup_command(PROJECT_ROOT)}")
        return 0

    if args.cmd == "subscription":
        return _subscription_command(args)

    if args.cmd == "spend":
        return _spend_command(args)

    if args.cmd == "agent":
        return asyncio.run(_agent_ask(args))

    if args.cmd == "processor" and args.processor_cmd == "redecide":
        from barabot.core.config import DATA_DIR
        from barabot.core.db import connect

        path = DATA_DIR / "barabot.sqlite"
        db.migrate(path)
        conn = connect(path)
        try:
            count = conn.execute("UPDATE listings SET decided_version = 0 WHERE decided_version > 0").rowcount
        finally:
            conn.close()
        print(f"{count} listing(s) marked undecided. Restart barabot: backfill re-checks the last BACKFILL_HOURS.")
        return 0

    if args.cmd == "scraper":
        from barabot.domains.scraper import admin

        cfg = _load_config_or_exit()
        _configure_logging("WARNING")
        count = asyncio.run(admin.sample(cfg, _chat_arg(args.chat), args.limit, args.out))
        print(f"{count} message(s) written to {args.out}")
        return 0

    if args.cmd == "bot" and args.bot_cmd == "auth":
        from barabot.domains.bot.auth import AuthorizationError, authorize

        try:
            identity = authorize(args.token, Config.bot_token_path)
        except AuthorizationError:
            print("bot authorization failed", file=sys.stderr)
            return 1
        print(
            f"Telegram bot authorized: id={identity.id} "
            f"username=@{identity.username} token_file={Config.bot_token_path}"
        )
        print(f"Next: {next_setup_command(PROJECT_ROOT)}")
        return 0

    parser.error(f"unknown command: {args.cmd}")
    return 2  # unreachable


if __name__ == "__main__":
    sys.exit(main())
