"""`Budget`: the one entry point to what barabot spends.

Every paid request is logged and charged here, the spend limit is checked
here, and every total comes from here. `__main__` builds one instance and
injects it into each part that pays or reports: the decider, the
subscription drafter in the bot, the digest, the `spend` CLI. Nothing else
reads or writes `jev_usage`, `draft_usage`, `agent_usage` or `spend`. How the ledger
stores and splits a charge is in `ledger.py`.

Every paid request goes to a decision model, Jev or SubQ, logged under its
ledger source. Its cost is input tokens times that source's price at the
time of the request; neither provider bills output. `__main__` takes the prices from
the decider classes. A new price applies to new requests only.

The limit counts the spend of the active decider only, the one `DECIDER`
names. Switching to another decider continues from what that one spent
before, zero for a new one. It survives restarts and deploys because it
counts the ledger. Before a request the decider calls `check_limit()`;
once the spend reaches the limit it raises BudgetExhausted and processing
stops asking until the limit is raised.

A preview, a user's subscription texts replayed over recent listings, is
paid for by that user whole, under the `preview` source; it still counts
toward its decider's limit.

Drafting a subscription has no limit here. The model's provider reports
the cost of each request, about $0.0002, and it is charged to the user as is.
The bot's agent is charged the same way, per model request, under `agent`.

Blocking methods open a short-lived connection; call them through the
`*_async` variants or `asyncio.to_thread` from async code.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from barabot.core.db import connect, transaction
from barabot.core.logs import notice
from barabot.domains.budget import ledger
from barabot.domains.budget.ledger import AGENT, DECIDERS, DRAFT, NANO_PER_USD, PREVIEW

log = logging.getLogger(__name__)

MILESTONE_SHARE = 0.1  # announce every 10% of the limit


class BudgetExhausted(Exception):
    pass


class Mark(NamedTuple):
    """Where the logs end at one moment; two marks bound a period.

    Row IDs, not times: datetime('now') has one-second resolution.
    """

    request_id: int  # jev_usage.id
    spend_id: int


START = Mark(0, 0)  # before anything was spent


@dataclass(frozen=True)
class DeciderRequests:
    """One decider's requests in a period."""

    source: str
    requests: int
    photo_requests: int  # round 2: text and photos
    photos: int
    input_tokens: int
    nano_usd: int


@dataclass(frozen=True)
class Charge:
    """What a period charged to one subscription."""

    user_id: int | None  # None: spend from before the ledger, or a subscription that is gone
    subscription_id: int | None
    nano_usd: int
    requests: int  # paid requests that carried a share for this subscription
    source: str | None = None  # for a user's spend outside any subscription: draft, agent or preview


@dataclass(frozen=True)
class UserSpend:
    user_id: int | None  # None: spend from before the ledger
    nano_usd: int
    requests: int  # distinct paid requests that carried a share for this user


@dataclass(frozen=True)
class DaySpend:
    day: str  # UTC date, YYYY-MM-DD
    nano_usd: int


class Budget:
    def __init__(self, db_path: Path, *, active: str, limit_usd: float | None, prices: Mapping[str, float]) -> None:
        """`active`: the decider in use, whose spend `limit_usd` limits (None for no limit).

        `prices`: USD per million input tokens of every source.
        """
        if active not in prices:
            raise ValueError(f"no price for the active decider {active!r}")
        self._db_path = db_path
        self._active = active
        self._limit = limit_usd
        self._prices = dict(prices)
        self._exhausted_reported = False

    @property
    def active(self) -> str:
        return self._active

    @property
    def limit_usd(self) -> float | None:
        return self._limit

    # Decision models: price, limit, recording

    def cost_nano(self, source: str, input_tokens: int) -> int:
        """Price of a request at the source's current price, in nano-dollars."""
        return round(input_tokens * self._prices[source] * NANO_PER_USD / 1_000_000)

    def spent_usd(self) -> float:
        """What the active decider has spent, all time, previews included; the limit counts this."""
        return ledger.to_usd(self.decider_nano(self._active))

    def check_limit(self) -> None:
        """Raise BudgetExhausted once the active decider's spend has reached the limit."""
        if self._limit is None:
            return
        spent = self.spent_usd()
        if spent >= self._limit:
            if not self._exhausted_reported:
                log.error(
                    "%s budget exhausted: $%.4f of $%.2f spent. Matching is paused; "
                    "raise DECIDER_BUDGET_USD and restart to resume.",
                    self._active,
                    spent,
                    self._limit,
                )
                self._exhausted_reported = True
            raise BudgetExhausted(f"${spent:.4f} of ${self._limit:.2f} spent")

    def record_request(
        self,
        *,
        source: str,
        subscription_ids: Sequence[int],
        round: int,
        questions: int,
        photos: int,
        input_tokens: int,
        output_tokens: int,
        preview_user: int | None = None,
    ) -> None:
        """Log one decider request and charge it, in one transaction.

        It is charged to the subscriptions it checked, or with `preview_user` to that user alone,
        under the preview source.
        """
        cost = self.cost_nano(source, input_tokens)
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                before = ledger.decider_total(conn, source)
                request_id = conn.execute(
                    "INSERT INTO jev_usage (source, round, questions, photos, input_tokens, output_tokens) "
                    "VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
                    (source, round, questions, photos, input_tokens, output_tokens),
                ).fetchone()["id"]
                if preview_user is None:
                    ledger.charge(
                        conn, source=source, request_id=request_id, nano_usd=cost, subscription_ids=subscription_ids
                    )
                else:
                    ledger.charge_user(conn, source=PREVIEW, request_id=request_id, nano_usd=cost, user_id=preview_user)
        finally:
            conn.close()
        if self._limit and source == self._active:
            step = self._limit * MILESTONE_SHARE
            old, new = ledger.to_usd(before), ledger.to_usd(before + cost)
            if int(new // step) > int(old // step):
                pct = round_pct(new, self._limit)
                notice(log, "%s spend: $%.3f of $%.2f (%d%%)", source, new, self._limit, pct)

    # Drafting subscriptions in the bot

    def record_draft(self, *, user_id: int, model: str, input_tokens: int, output_tokens: int, nano_usd: int) -> None:
        """Log one drafting request and charge it to the user, in one transaction."""
        self._record_model_request("draft_usage", DRAFT, user_id, model, input_tokens, output_tokens, nano_usd)

    async def record_draft_async(
        self, *, user_id: int, model: str, input_tokens: int, output_tokens: int, nano_usd: int
    ) -> None:
        await asyncio.to_thread(
            lambda: self.record_draft(
                user_id=user_id, model=model, input_tokens=input_tokens, output_tokens=output_tokens, nano_usd=nano_usd
            )
        )

    # The bot's agent

    def record_agent(self, *, user_id: int, model: str, input_tokens: int, output_tokens: int, nano_usd: int) -> None:
        """Log one request of the bot's agent and charge it to the user, in one transaction."""
        self._record_model_request("agent_usage", AGENT, user_id, model, input_tokens, output_tokens, nano_usd)

    async def record_agent_async(
        self, *, user_id: int, model: str, input_tokens: int, output_tokens: int, nano_usd: int
    ) -> None:
        await asyncio.to_thread(
            lambda: self.record_agent(
                user_id=user_id, model=model, input_tokens=input_tokens, output_tokens=output_tokens, nano_usd=nano_usd
            )
        )

    def _record_model_request(
        self, table: str, source: str, user_id: int, model: str, input_tokens: int, output_tokens: int, nano_usd: int
    ) -> None:
        """A chat model request for one user: its row in `table` and its charge under `source`."""
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                request_id = conn.execute(
                    f"INSERT INTO {table} (user_id, model, input_tokens, output_tokens, nano_usd) "
                    "VALUES (?, ?, ?, ?, ?) RETURNING id",
                    (user_id, model, input_tokens, output_tokens, nano_usd),
                ).fetchone()["id"]
                ledger.charge_user(conn, source=source, request_id=request_id, nano_usd=nano_usd, user_id=user_id)
        finally:
            conn.close()

    def adopt_unledgered(self) -> int:
        """Charge requests logged before the ledger existed to no one, at the current price.

        Without them the limit would restart from zero after the upgrade.
        Every later request is charged when it is logged, so this finds
        nothing after the first run. Returns how many requests it adopted.
        """
        conn = connect(self._db_path)
        try:
            with transaction(conn):
                rows = conn.execute(
                    "SELECT id, at, source, input_tokens FROM jev_usage u WHERE NOT EXISTS "
                    "(SELECT 1 FROM spend s WHERE s.source IN (u.source, ?) AND s.request_id = u.id)",
                    (PREVIEW,),
                ).fetchall()
                conn.executemany(
                    "INSERT INTO spend (at, source, request_id, nano_usd) VALUES (?, ?, ?, ?)",
                    [
                        (row["at"], row["source"], row["id"], self.cost_nano(row["source"], row["input_tokens"]))
                        for row in rows
                    ],
                )
        finally:
            conn.close()
        return len(rows)

    async def check_limit_async(self) -> None:
        await asyncio.to_thread(self.check_limit)

    async def record_request_async(
        self, *, source: str, subscription_ids: Sequence[int], preview_user: int | None = None, **usage: int
    ) -> None:
        await asyncio.to_thread(
            lambda: self.record_request(
                source=source, subscription_ids=subscription_ids, preview_user=preview_user, **usage
            )
        )

    # Projections of the ledger

    def total_nano(self, source: str | None = None) -> int:
        """All spend in nano-dollars, or the spend of one source."""
        conn = connect(self._db_path)
        try:
            return ledger.total(conn, source)
        finally:
            conn.close()

    def decider_nano(self, decider: str) -> int:
        """What one decider's requests cost, all time, whoever paid: subscriptions or previews."""
        conn = connect(self._db_path)
        try:
            return ledger.decider_total(conn, decider)
        finally:
            conn.close()

    def by_user(self, *, since: str | None = None) -> list[UserSpend]:
        """Spend per user since a SQLite datetime (all time without it), largest first."""
        conn = connect(self._db_path)
        try:
            rows = conn.execute(
                "SELECT user_id, sum(nano_usd) AS nano, count(DISTINCT source || ':' || request_id) AS requests "
                "FROM spend WHERE ? IS NULL OR at >= ? GROUP BY user_id ORDER BY nano DESC, user_id",
                (since, since),
            ).fetchall()
        finally:
            conn.close()
        return [UserSpend(row["user_id"], row["nano"], row["requests"]) for row in rows]

    def by_day(self, *, days: int) -> list[DaySpend]:
        """Spend per UTC day over the last `days` days, oldest first; days without spend are left out."""
        conn = connect(self._db_path)
        try:
            rows = conn.execute(
                "SELECT date(at) AS day, sum(nano_usd) AS nano FROM spend "
                "WHERE at >= datetime('now', ?) GROUP BY day ORDER BY day",
                (f"-{days} days",),
            ).fetchall()
        finally:
            conn.close()
        return [DaySpend(row["day"], row["nano"]) for row in rows]

    # Periods, for the digest

    def mark(self) -> Mark:
        conn = connect(self._db_path)
        try:
            return Mark(
                conn.execute("SELECT coalesce(max(id), 0) FROM jev_usage").fetchone()[0],
                conn.execute("SELECT coalesce(max(id), 0) FROM spend").fetchone()[0],
            )
        finally:
            conn.close()

    def decider_requests(self, after: Mark, upto: Mark) -> list[DeciderRequests]:
        """Requests logged after `after` and up to `upto`, per decider that made any, with what they cost."""
        marks = ",".join("?" * len(DECIDERS))
        conn = connect(self._db_path)
        try:
            usage = conn.execute(
                "SELECT source, count(*) AS requests, coalesce(sum(round = 2), 0) AS photo_requests, "
                "coalesce(sum(photos), 0) AS photos, coalesce(sum(input_tokens), 0) AS tokens "
                "FROM jev_usage WHERE id > ? AND id <= ? GROUP BY source ORDER BY source",
                (after.request_id, upto.request_id),
            ).fetchall()
            # A preview's request is its decider's request too, so its cost counts there.
            nano = dict(
                conn.execute(
                    "SELECT u.source, sum(s.nano_usd) FROM spend s JOIN jev_usage u ON u.id = s.request_id "
                    f"WHERE s.source IN ({marks}, ?) AND s.request_id > ? AND s.request_id <= ? GROUP BY u.source",
                    (*DECIDERS, PREVIEW, after.request_id, upto.request_id),
                ).fetchall()
            )
        finally:
            conn.close()
        return [
            DeciderRequests(
                row["source"],
                row["requests"],
                row["photo_requests"],
                row["photos"],
                row["tokens"],
                nano.get(row["source"], 0),
            )
            for row in usage
        ]

    def charges(self, after: Mark, upto: Mark) -> list[Charge]:
        """What the ledger charged after `after` and up to `upto`, per user and subscription."""
        conn = connect(self._db_path)
        try:
            # Spend outside any subscription is split by what it paid for: drafts, the agent and previews.
            rows = conn.execute(
                "SELECT user_id, subscription_id, CASE WHEN subscription_id IS NULL THEN source END AS kind, "
                "sum(nano_usd) AS nano, count(DISTINCT source || ':' || request_id) AS requests FROM spend "
                "WHERE id > ? AND id <= ? GROUP BY user_id, subscription_id, kind",
                (after.spend_id, upto.spend_id),
            ).fetchall()
        finally:
            conn.close()
        return [
            Charge(row["user_id"], row["subscription_id"], row["nano"], row["requests"], row["kind"]) for row in rows
        ]


def round_pct(part: float, whole: float) -> int:
    return int(100 * part / whole) if whole else 0
