"""Score a decider on real posts: every case's subscription against every post, text only.

    uv run python -m bench.matcher.run                  # SubQ Snap
    uv run python -m bench.matcher.run --decider jev    # TypeSafe Jev

The posts, subscriptions and labels are real people's texts, so they stay out of git, in
data/bench/matcher.json (--data), as {"cases": [Case...], "posts": {name: text}}. Labels:
`fits` lists the posts a case must match, `maybe` the ones its text does not settle, which
are reported but not scored. Every other post must not match.

Keys come from config/processor.env (--env). Raw answers go to bench/matcher/runs/.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from typesafe_sdk import AsyncTypeSafeClient

from barabot.domains.processor import jev, subq
from barabot.domains.processor.matching import AUTHOR_MIN, FITS, DeciderUnavailable, Decision, Subscription

HERE = Path(__file__).parent
THRESHOLDS = (0.4, 0.45, 0.5, 0.55, 0.6, 0.65, 0.7, 0.75, 0.8, 0.85, 0.9)
CONCURRENCY = 16
ATTEMPTS = 6


@dataclass(frozen=True)
class Case:
    name: str
    author: str
    author_not: str | None
    query: str
    fits: list[str]
    maybe: list[str]


class Tally:
    """Stands in for Budget: counts tokens, limits nothing."""

    def __init__(self) -> None:
        self.input_tokens = 0

    async def check_limit_async(self) -> None:
        return None

    async def record_request_async(self, *, input_tokens: int, **_: Any) -> None:
        self.input_tokens += input_tokens


def label(case: Case, post: str) -> str:
    return "fits" if post in case.fits else "maybe" if post in case.maybe else "no"


def errors(rows: list[dict[str, Any]], fits_min: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Posts matched that must not be, and posts missed, at a P(fits) threshold."""
    extra, missed = [], []
    for row in rows:
        matched = row["author_p"] >= AUTHOR_MIN and row["choice"] == FITS and row["p_fits"] >= fits_min
        if matched and row["label"] == "no":
            extra.append(row)
        elif not matched and row["label"] == "fits":
            missed.append(row)
    return extra, missed


def show(kind: str, row: dict[str, Any], posts: dict[str, str]) -> None:
    text = " ".join(posts[row["post"]].split())[:90]
    print(f"  {kind:6} {row['case']} x {row['post']}: author {row['author_p']:.2f}", end="")
    print(f", {row['choice']} {row['p_fits']:.2f} | {text}")


async def main(args: argparse.Namespace) -> None:
    data = json.loads(Path(args.data).read_text())
    posts: dict[str, str] = data["posts"]
    cases = [Case(**case) for case in data["cases"]]
    unknown = {p for case in cases for p in case.fits + case.maybe} - posts.keys()
    if unknown:
        raise SystemExit(f"labels name posts that do not exist: {sorted(unknown)}")
    env, tally = dotenv_values(args.env), Tally()
    decider: subq.SubqDecider | jev.JevDecider
    if args.decider == "subq":
        client = subq.make_client(env["SUBQ_API_KEY"] or "")
        decider = subq.SubqDecider(client, tally, args.model or subq.MODEL)  # pyright: ignore[reportArgumentType]
    else:
        client = AsyncTypeSafeClient(api_key=env["TYPESAFE_API_KEY"] or "")
        decider = jev.JevDecider(client, tally, args.model or jev.MODEL)  # pyright: ignore[reportArgumentType]
    subs = [Subscription(i, case.author, case.author_not, case.query) for i, case in enumerate(cases)]
    slots = asyncio.Semaphore(CONCURRENCY)

    async def ask(post: str) -> tuple[str, list[Decision]]:
        async with slots:
            for attempt in range(ATTEMPTS):
                try:
                    return post, await decider.decide(posts[post], subs)
                except DeciderUnavailable:
                    if attempt == ATTEMPTS - 1:
                        raise
                    await asyncio.sleep(5 * (attempt + 1))
        raise AssertionError("unreachable")

    try:
        answers = await asyncio.gather(*(ask(post) for post in posts))
    finally:
        await decider.aclose()
    rows = [
        {
            "case": cases[d.subscription_id].name,
            "post": post,
            "label": label(cases[d.subscription_id], post),
            "author_p": d.author_p,
            "choice": d.choice,
            "p_fits": d.p_fits,
        }
        for post, decisions in answers
        for d in decisions
    ]
    must = sum(row["label"] == "fits" for row in rows)
    print(f"{decider.name}: {len(posts)} posts x {len(cases)} subscriptions, {must} must match")
    print(f"{tally.input_tokens} input tokens\n\nP(fits)  extra  missed")
    for fits_min in THRESHOLDS:
        extra, missed = errors(rows, fits_min)
        print(
            f"{fits_min:7.2f}  {len(extra):5}  {len(missed):6}{'  <- production' if fits_min == decider.fits_min else ''}"
        )
    extra, missed = errors(rows, decider.fits_min)
    print(f"\nErrors at {decider.fits_min}:")
    for row in extra:
        show("extra", row, posts)
    for row in missed:
        show("missed", row, posts)
    print("\nNot scored, but matched:")
    for row in rows:
        if row["label"] == "maybe" and row["author_p"] >= AUTHOR_MIN and row["p_fits"] >= decider.fits_min:
            show("maybe", row, posts)
    out = HERE / "runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-{args.decider}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"decider": decider.name, "rows": rows}, ensure_ascii=False, indent=1))
    print(f"\n{out}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--decider", choices=("subq", "jev"), default="subq")
    parser.add_argument("--model", help="the decider's model instead of its pinned one")
    parser.add_argument("--data", default="data/bench/matcher.json", help="posts, subscriptions and labels")
    parser.add_argument("--env", default="config/processor.env", help="dotenv file with the API key")
    asyncio.run(main(parser.parse_args()))
