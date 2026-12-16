"""Bench the production decider: subscription wordings and prompt templates on labeled posts.

Every post of a set goes to the real `JevDecider` or `SubqDecider` once per
prompt variant and attempt, with all wordings of the set in one request, as
the processor asks a chat's subscriptions together. A wording matches by the
processor's rule, `Decision.matched`, terms included: a wording with `terms`
gets the decider's term questions exactly as in production. Requests carry
text only; an "unclear" answer would get a photo round in production and
counts as a miss here.

The report also scores a keyword filter on the same posts: a post hits when
its text contains one of the set's keywords.

Key: TYPESAFE_API_KEY for Jev or SUBQ_API_KEY for SubQ (`--decider subq`), from
the environment or from the dotenv file `--env`.

    uv run python -m bench.matching.run                          # every set, every prompt variant
    uv run python -m bench.matching.run --prompts current --repeat 1
    uv run python -m bench.matching.run --decider subq --model subq-snap-latest

Results go to bench/matching/runs/<time>_<decider>.json and .md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import mean

from barabot.domains.processor import systemone
from barabot.domains.processor.matching import FITS, DeciderUnavailable
from bench.drafter.run import Tally, key
from bench.matching.cases import BUNDLE, EITHER, MATCH, SETS, SKIP, Set

HERE = Path(__file__).parent
RUNS = HERE / "runs"
CONCURRENCY = 8

PRODUCTION = {name: getattr(systemone, name) for name in ("AUTHOR_PROMPT", "QUERY_PROMPT", "TERM_PROMPT")}
# name -> templates in systemone to replace; "current" is what production sends.
PROMPTS: dict[str, dict[str, str]] = {
    "current": {},
}


@dataclass
class Answer:
    set: str
    prompt: str
    attempt: int
    post: str
    label: str
    wording: str
    author_p: float
    choice: str
    p_fits: float
    term_p: float
    matched: bool


async def ask(decider, bench: Set, prompt: str, attempt: int, gate: asyncio.Semaphore) -> list[Answer]:
    names = list(bench.wordings)
    subs = [bench.wordings[name] for name in names]

    async def one(post) -> list[Answer]:
        async with gate:
            for wait in (1, 4, 10):
                try:
                    decisions = await decider.decide(post.text, subs)
                    break
                except DeciderUnavailable:
                    await asyncio.sleep(wait)
            else:
                decisions = await decider.decide(post.text, subs)
        by_id = {d.subscription_id: d for d in decisions}
        return [
            Answer(
                bench.name,
                prompt,
                attempt,
                post.id,
                post.label,
                name,
                round(by_id[sub.id].author_p, 3),
                by_id[sub.id].choice,
                round(by_id[sub.id].p_fits, 3),
                round(by_id[sub.id].term_p, 3),
                by_id[sub.id].matched,
            )
            for name, sub in zip(names, subs)
        ]

    return [a for answers in await asyncio.gather(*(one(p) for p in bench.posts)) for a in answers]


def keyword_hits(bench: Set) -> dict[str, bool]:
    return {p.id: any(k in p.text.lower() for k in bench.keywords) for p in bench.posts}


def _cell(hits: int, total: int) -> str:
    return f"{hits}/{total}" if total else "-"


def report(answers: list[Answer], spend: Tally, args: argparse.Namespace) -> str:
    lines = [
        f"# Matching bench, {time.strftime('%Y-%m-%d %H:%M')}",
        "",
        (
            f"Decider {args.decider_name}; prompts {', '.join(args.prompts)}; {args.repeat} attempt(s); {spend.jev_calls} requests, "
            f"{spend.jev_input_tokens} input tokens."
        ),
        "",
        "Cells count attempts that matched. match and bundle want hits; skip wants none; either is free.",
    ]
    for bench in (SETS[name] for name in args.sets):
        mine = [a for a in answers if a.set == bench.name]
        posts = {p.id: p for p in bench.posts}
        counts = {label: sum(1 for p in bench.posts if p.label == label) for label in (MATCH, BUNDLE, SKIP, EITHER)}
        lines += ["", f"## {bench.name}", "", bench.about, ""]
        lines += ["| prompt | wording | match | bundle | skip (false) | either |", "|---|---|---|---|---|---|"]
        keywords = keyword_hits(bench)
        row = [
            _cell(sum(keywords[p] for p in posts if posts[p].label == label), counts[label])
            for label in (MATCH, BUNDLE, SKIP, EITHER)
        ]
        lines.append(f"| keywords | {', '.join(bench.keywords)} | {' | '.join(row)} |")
        wordings = list(dict.fromkeys(a.wording for a in mine))
        for prompt in args.prompts:
            for wording in wordings:
                cut = [a for a in mine if a.prompt == prompt and a.wording == wording]
                row = [
                    _cell(sum(a.matched for a in cut if a.label == label), counts[label] * args.repeat)
                    for label in (MATCH, BUNDLE, SKIP, EITHER)
                ]
                lines.append(f"| {prompt} | {wording} | {' | '.join(row)} |")
        lines += ["", "Per post: mean author_p / p_fits / term_p, and how many attempts matched.", ""]
        header = [f"{prompt}/{wording}" for prompt in args.prompts for wording in wordings]
        lines += ["| post | label | kw | " + " | ".join(header) + " |", "|---|---|---|" + "---|" * len(header)]
        grouped: dict[tuple[str, str, str], list[Answer]] = defaultdict(list)
        for a in mine:
            grouped[(a.post, a.prompt, a.wording)].append(a)
        for post in bench.posts:
            cells = []
            for prompt in args.prompts:
                for wording in wordings:
                    got = grouped[(post.id, prompt, wording)]
                    fits = sum(a.choice == FITS for a in got)
                    cells.append(
                        f"{mean(a.author_p for a in got):.2f} / {mean(a.p_fits for a in got):.2f} / {mean(a.term_p for a in got):.2f} "
                        f"{sum(a.matched for a in got)}/{len(got)}"
                        + ("" if fits == len(got) or fits == 0 else f" fits {fits}")
                    )
            lines.append(
                f"| {post.id} | {post.label} | {'y' if keywords[post.id] else ''} | " + " | ".join(cells) + " |"
            )
    return "\n".join(lines) + "\n"


async def main(args: argparse.Namespace) -> None:
    from typesafe_sdk import AsyncTypeSafeClient

    from barabot.domains.processor import jev, subq

    spend = Tally()
    decider: jev.JevDecider | subq.SubqDecider
    if args.decider == "subq":
        client = subq.make_client(key("SUBQ_API_KEY", args.env))
        decider = subq.SubqDecider(client, spend, args.model or subq.MODEL)  # pyright: ignore[reportArgumentType]
    else:
        client = AsyncTypeSafeClient(api_key=key("TYPESAFE_API_KEY", args.env))
        decider = jev.JevDecider(client, spend, args.model or jev.MODEL)  # pyright: ignore[reportArgumentType]
    args.decider_name = decider.name
    gate = asyncio.Semaphore(CONCURRENCY)
    answers: list[Answer] = []
    try:
        for prompt in args.prompts:
            # build_questions reads the templates from the module at call time.
            for name, template in {**PRODUCTION, **PROMPTS[prompt]}.items():
                setattr(systemone, name, template)
            for attempt in range(args.repeat):
                for name in args.sets:
                    answers += await ask(decider, SETS[name], prompt, attempt, gate)
    finally:
        for name, template in PRODUCTION.items():
            setattr(systemone, name, template)
        await decider.aclose()
    text = report(answers, spend, args)
    RUNS.mkdir(exist_ok=True)
    stem = RUNS / f"{time.strftime('%Y%m%d-%H%M%S')}_{args.decider}"
    stem.with_suffix(".json").write_text(
        json.dumps(
            {
                "decider": args.decider_name,
                "prompts": {p: PROMPTS[p] for p in args.prompts},
                "answers": [asdict(a) for a in answers],
            },
            ensure_ascii=False,
            indent=1,
        )
    )
    stem.with_suffix(".md").write_text(text)
    print(text)
    print(f"saved {stem}.md")


def parse() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--sets", type=lambda s: s.split(","), default=list(SETS))
    parser.add_argument("--prompts", type=lambda s: s.split(","), default=list(PROMPTS))
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--decider", choices=("jev", "subq"), default="jev")
    parser.add_argument("--model", help="the decider's pinned model when omitted")
    parser.add_argument("--env", default="config/processor.env", help="dotenv file with the decider's key")
    return parser.parse_args()


if __name__ == "__main__":
    asyncio.run(main(parse()))
