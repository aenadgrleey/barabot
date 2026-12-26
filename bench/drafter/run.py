"""Bench the /addsub drafter: its prompt, on a model, over every case in `cases.py`.

Each case goes through the real `ModelDrafter` (prompt, schema, parsing) on
OpenRouter, `--repeat` times. Every answer gets rule checks: proposal or
question as expected, lengths, author_not for two-sided topics, language,
fields a refinement must keep. Then the drafted subscription and the case's
gold one are put to Jev together on the case's labeled posts, through the
real `JevDecider` and the same match rule the processor uses. A post the
draft gets wrong while the gold gets it right is a drafter error; a post
the gold gets wrong is a classifier error and does not count against the
drafter.

Keys: OPENROUTER_API_KEY and TYPESAFE_API_KEY from the environment, or from
the files `--openrouter-env` and `--typesafe-env` (dotenv format). Nothing is
written to config/.

    uv run python -m bench.drafter.run                     # all cases, default model and prompt
    uv run python -m bench.drafter.run --model openai/gpt-5-mini --repeat 1
    uv run python -m bench.drafter.run --prompt my_prompt.txt --only housing,refine
    uv run python -m bench.drafter.run --no-jev            # drafter checks only
    uv run python -m bench.drafter.run --rescore bench/drafter/runs/<run>.json

Results go to bench/drafter/runs/<time>_<model>.json and .md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx2
from dotenv import dotenv_values

from barabot.domains.bot import drafter as drafter_module
from barabot.domains.bot.drafter import DraftFailed, ModelDrafter, Proposal, Question, Schema
from barabot.domains.bot.drafter.openrouter import MODEL as DEFAULT_MODEL
from barabot.domains.bot.drafter.openrouter import OpenRouterModel
from barabot.domains.bot.drafts import Turn
from barabot.domains.processor.matching import DeciderUnavailable, Subscription
from bench.drafter.cases import CASES, Case
from bench.drafter.posts import POSTS

HERE = Path(__file__).parent
RUNS = HERE / "runs"
CONCURRENCY = 8

# ---------------------------------------------------------------- budget stand-in


class Tally:
    """Takes the place of `Budget`: nothing is limited, spend is only added up."""

    def __init__(self) -> None:
        self.draft_nano = 0
        self.draft_calls = 0
        self.draft_tokens_in = 0
        self.draft_tokens_out = 0
        self.jev_input_tokens = 0
        self.jev_calls = 0

    async def record_draft_async(self, *, nano_usd: int, input_tokens: int, output_tokens: int, **_: Any) -> None:
        self.draft_nano += nano_usd
        self.draft_calls += 1
        self.draft_tokens_in += input_tokens
        self.draft_tokens_out += output_tokens

    async def check_limit_async(self) -> None:
        return None

    async def record_request_async(self, *, input_tokens: int, **_: Any) -> None:
        self.jev_input_tokens += input_tokens
        self.jev_calls += 1


# ---------------------------------------------------------------- other models


class FittedModel(OpenRouterModel):
    """`OpenRouterModel` without the parameters a model does not take, so any model can be benched.

    GPT-5 and Claude refuse temperature, some models have no reasoning switch, and GPT-5 cannot turn
    reasoning off. With provider.require_parameters, one unsupported parameter fails every request.
    """

    def __init__(
        self, api_key: str, model: str, client: httpx2.AsyncClient | None = None, *, reasoning: str | None = None
    ) -> None:
        super().__init__(api_key, model, client, reasoning=reasoning)
        listing = httpx2.get("https://openrouter.ai/api/v1/models", timeout=30).json()["data"]
        self._supported = set(next(m for m in listing if m["id"] == model)["supported_parameters"])

    def body(self, system: str, turns: Sequence[Turn], schema: Schema) -> dict[str, Any]:
        body = super().body(system, turns, schema)
        if "temperature" not in self._supported:
            del body["temperature"]
        if "reasoning" not in self._supported:
            del body["reasoning"]
        elif self.name.startswith("openai/gpt-5") and body["reasoning"] == {"effort": "none"}:
            body["reasoning"] = {"effort": "minimal"}
        return body


class SavantModel(OpenRouterModel):
    """SubQ Savant on SubQ's own chat completions API (docs.subq.ai/endpoints/chat-completions-api).

    The request is OpenAI-shaped. Savant always reasons, effort low, high or max, and fixes
    temperature at 1, so the body has neither OpenRouter's `reasoning` object nor `temperature`.
    The response carries no cost: it is priced from the list, $0.05 per million input tokens
    and $0.25 per million output tokens, reasoning included.
    """

    url = "https://api.subq.ai/v1/chat/completions"
    PRICE_INPUT = 0.05 / 1_000_000
    PRICE_OUTPUT = 0.25 / 1_000_000

    def __init__(
        self, api_key: str, model: str, client: httpx2.AsyncClient | None = None, *, reasoning: str | None = None
    ) -> None:
        super().__init__(api_key, model, client, reasoning=reasoning or "low", max_tokens=8000)

    def body(self, system: str, turns: Sequence[Turn], schema: Schema) -> dict[str, Any]:
        body = super().body(system, turns, schema)
        del body["provider"], body["temperature"]
        body["reasoning_effort"] = body.pop("reasoning")["effort"]
        return body

    def cost_nano(self, usage: dict[str, Any]) -> int:
        usd = usage.get("prompt_tokens", 0) * self.PRICE_INPUT + usage.get("completion_tokens", 0) * self.PRICE_OUTPUT
        return round(usd * 1_000_000_000)


# ---------------------------------------------------------------- checks

_CYRILLIC = re.compile(r"[а-яёА-ЯЁіїєґІЇЄҐ]")
_UKRAINIAN = re.compile(r"[іїєґІЇЄҐ]|(?<![а-яё])(що|чи|це|ти|як)(?![а-яё])", re.IGNORECASE)
_LATIN = re.compile(r"[a-zA-Z]")
_SERBIAN_LATIN = re.compile(r"[čćšžđČĆŠŽĐ]")
MAX_EXPLAINED_QUESTION = 400  # two or three sentences: why it cannot set up yet, what it needs, an example
# A price, a size or a limit; model numbers such as "iPhone 15" are part of the item and allowed.
_CONSTRAINT = re.compile(r"€|\$|евро|\beur|дин|rsd|kč|\b(до|от|up to|under)\s+\d|м²", re.IGNORECASE)


def language(text: str) -> str:
    """ru, uk, sr or en; good enough to catch a draft in the wrong language.

    Brand and place names are capitalized and may be in either script, so lowercase words decide.
    """
    words = re.findall(r"[^\W\d_]+", text)
    cyrillic = sum(1 for w in words if w[0].islower() and _CYRILLIC.match(w))
    latin = sum(1 for w in words if w[0].islower() and _LATIN.match(w))
    if cyrillic == latin == 0:
        cyrillic, latin = len(_CYRILLIC.findall(text)), len(_LATIN.findall(text))
    if cyrillic >= latin:
        return "uk" if _UKRAINIAN.search(text) else "ru"
    return "sr" if _SERBIAN_LATIN.search(text) else "en"


def same_language(found: str, wanted: str) -> bool:
    if wanted == "any":
        return True
    if wanted == "sr":  # Serbian Latin without diacritics reads as en
        return found in ("sr", "en")
    return found == wanted


def check(case: Case, answer: Proposal | Question | str) -> list[str]:
    """Rule failures of one answer; empty when it passes."""
    if isinstance(answer, str):
        return [f"failed: {answer}"]
    texts = [answer.text] if isinstance(answer, Question) else [answer.author, answer.author_not or "", answer.query]
    leaked = [f"contains {word!r}" for word in case.forbid if any(word.lower() in t.lower() for t in texts)]
    if case.expect == "question":
        if isinstance(answer, Proposal):
            return ["proposal instead of a question", *leaked]
        problems = leaked
        found, wanted = language(answer.text), case.question_lang or language(case.message)
        if not same_language(found, wanted):
            problems.append(f"question in {found}, wanted {wanted}")
        if len(answer.text) > MAX_EXPLAINED_QUESTION or "?" not in answer.text:
            problems.append("not a question of two or three sentences")
        return problems
    if isinstance(answer, Question):
        return ["question instead of a proposal"]
    problems = leaked
    joined = " ".join(texts).lower()
    problems += [f"lacks {word!r}" for word in case.require if word.lower() not in joined]
    if answer.too_long:
        problems.append("too long for the bot")
    if case.terms is not None:
        if not case.terms and answer.terms:
            problems.append(f"terms where none belong: {', '.join(answer.terms)}")
        for wanted in case.terms:
            if not any(wanted.lower() in term.lower() for term in answer.terms):
                problems.append(f"lacks term {wanted!r}")
    if case.two_sided and not answer.author_not:
        problems.append("no author_not on a two-sided topic")
    found = language(" ".join(filter(None, (answer.author, answer.author_not, answer.query))))
    if not same_language(found, case.lang):
        problems.append(f"texts in {found}, wanted {case.lang}")
    if _CONSTRAINT.search(answer.author):
        problems.append("constraint in author")
    if case.current is not None:
        for name in case.keep:
            if getattr(answer, name) != getattr(case.current, name):
                problems.append(f"changed {name}: {getattr(case.current, name)!r} -> {getattr(answer, name)!r}")
        if (
            len(case.message.split()) > 5  # a short refinement may well be the right words
            and case.message.strip().lower() in " ".join(filter(None, (answer.author, answer.query))).lower()
        ):
            problems.append("pasted the message into a field")
    return problems


# ---------------------------------------------------------------- runs


@dataclass
class Attempt:
    answer: dict[str, Any]  # kind + fields, or {"kind": "error", "error": ...}
    problems: list[str]
    seconds: float


@dataclass
class PostResult:
    post: str
    want: bool
    gold: bool | None
    draft: dict[str, bool]  # draft key -> matched
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class CaseResult:
    case: str
    category: str
    message: str
    expect: str
    attempts: list[Attempt]
    posts: list[PostResult] = field(default_factory=list)

    def drafts(self) -> dict[str, Proposal]:
        out: dict[str, Proposal] = {}
        for attempt in self.attempts:
            if attempt.answer["kind"] == "proposal":
                proposal = proposal_of(attempt.answer)
                out[key_of(proposal)] = proposal
        return out


def proposal_of(answer: dict[str, Any]) -> Proposal:
    return Proposal(answer["author"], answer["author_not"], answer["query"], tuple(answer.get("terms", ())))


def key_of(proposal: Proposal) -> str:
    return json.dumps([proposal.author, proposal.author_not, proposal.query, proposal.terms], ensure_ascii=False)


def answer_dict(answer: Proposal | Question | str) -> dict[str, Any]:
    if isinstance(answer, str):
        return {"kind": "error", "error": answer}
    if isinstance(answer, Question):
        return {"kind": "question", "text": answer.text, "language": answer.language}
    return {
        "kind": "proposal",
        "author": answer.author,
        "author_not": answer.author_not,
        "query": answer.query,
        "terms": list(answer.terms),
    }


async def draft_case(drafter: ModelDrafter, case: Case, repeat: int, gate: asyncio.Semaphore) -> CaseResult:
    async def once() -> Attempt:
        async with gate:
            started = time.monotonic()
            try:
                answer: Proposal | Question | str = await drafter.draft(0, case.current, case.dialog, case.message)
            except DraftFailed as exc:
                answer = str(exc)
            return Attempt(answer_dict(answer), check(case, answer), round(time.monotonic() - started, 2))

    attempts = await asyncio.gather(*(once() for _ in range(repeat)))
    return CaseResult(case.id, case.category, case.message, case.expect, list(attempts))


async def judge_posts(decider: Any, case: Case, result: CaseResult, gate: asyncio.Semaphore) -> None:
    drafts = result.drafts()
    if case.gold is None or not (case.match or case.skip):
        return
    subs = [Subscription(0, case.gold.author, case.gold.author_not, case.gold.query, terms=case.gold.terms)]
    keys = list(drafts)
    subs += [Subscription(i + 1, p.author, p.author_not, p.query, terms=p.terms) for i, p in enumerate(drafts.values())]
    labeled = [(post, True) for post in case.match] + [(post, False) for post in case.skip]

    async def one(post: str, want: bool) -> PostResult:
        async with gate:
            for wait in (1, 4, 10):
                try:
                    decisions = await decider.decide(POSTS[post], subs)
                    break
                except DeciderUnavailable:
                    await asyncio.sleep(wait)
            else:
                decisions = await decider.decide(POSTS[post], subs)
        by_id = {d.subscription_id: d for d in decisions}
        detail = {
            ("gold" if d.subscription_id == 0 else keys[d.subscription_id - 1]): {
                "author_p": round(d.author_p, 3),
                "choice": d.choice,
                "p_fits": round(d.p_fits, 3),
            }
            for d in decisions
        }
        return PostResult(
            post,
            want,
            by_id[0].matched,
            {key: by_id[i + 1].matched for i, key in enumerate(keys)},
            detail,
        )

    result.posts = list(await asyncio.gather(*(one(post, want) for post, want in labeled)))


# ---------------------------------------------------------------- scoring


@dataclass
class Score:
    case: str
    category: str
    attempts: int
    rule_failures: int  # attempts with at least one rule problem
    drafter_errors: int  # (attempt, post) pairs the draft gets wrong and the gold right
    classifier_errors: int  # posts the gold subscription gets wrong
    post_checks: int  # (attempt, post) pairs judged on a gold-correct post
    distinct: int  # distinct answers across attempts
    problems: list[str]
    wrong_posts: list[str]
    seconds: list[float] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.rule_failures == 0 and self.drafter_errors == 0


def score(result: CaseResult) -> Score:
    problems = Counter(p for attempt in result.attempts for p in attempt.problems)
    rule_failures = sum(1 for attempt in result.attempts if attempt.problems)
    drafter_errors = post_checks = 0
    wrong: Counter[str] = Counter()
    classifier_errors = 0
    for post in result.posts:
        if post.gold != post.want:
            classifier_errors += 1
            continue
        for attempt in result.attempts:
            if attempt.answer["kind"] != "proposal":
                continue
            key = key_of(proposal_of(attempt.answer))
            post_checks += 1
            if post.draft[key] != post.want:
                drafter_errors += 1
                wrong[f"{post.post} ({'missed' if post.want else 'false match'})"] += 1
    distinct = len({json.dumps(a.answer, ensure_ascii=False, sort_keys=True) for a in result.attempts})
    return Score(
        result.case,
        result.category,
        len(result.attempts),
        rule_failures,
        drafter_errors,
        classifier_errors,
        post_checks,
        distinct,
        [f"{p} x{n}" if n > 1 else p for p, n in problems.items()],
        [f"{p} x{n}" if n > 1 else p for p, n in wrong.items()],
        [a.seconds for a in result.attempts],
    )


def in_prompt(prompt: str, message: str) -> bool:
    """The case is an example in the prompt, as `"message" →` or a `User: message` line."""
    return f'"{message}" →' in prompt or f"User: {message}\n" in prompt


def summary(title: str, scores: Sequence[Score], jev: bool) -> list[str]:
    if not scores:
        return []
    passed = sum(s.passed for s in scores)
    attempts = sum(s.attempts for s in scores)
    rule_bad = sum(s.rule_failures for s in scores)
    checks = sum(s.post_checks for s in scores)
    errors = sum(s.drafter_errors for s in scores)
    lines = [f"**{title}**", "", f"- Cases passed: {passed}/{len(scores)}"]
    lines.append(f"- Attempts with a rule failure: {rule_bad}/{attempts}")
    seconds = sorted(s for score in scores for s in score.seconds)
    if seconds:
        lines.append(
            f"- Seconds per draft: median {seconds[len(seconds) // 2]:.1f}, "
            f"slowest tenth from {seconds[len(seconds) * 9 // 10]:.1f}"
        )
    if jev:
        accuracy = 1 - errors / checks if checks else 0
        lines.append(f"- Post decisions right (where gold is right): {checks - errors}/{checks} ({accuracy:.1%})")
    return [*lines, ""]


def report(
    model: str, prompt_name: str, results: Sequence[CaseResult], tally: Tally, jev: bool, prompt: str = ""
) -> str:
    """Cases whose message is an example in the prompt are scored apart: they only show the examples are copied."""
    scores = [score(r) for r in results]
    lines = [f"# Drafter bench: {model}, prompt {prompt_name}", ""]
    seen = {r.case for r in results if in_prompt(prompt, r.message)}
    lines += summary("Cases not in the prompt", [s for s in scores if s.case not in seen], jev)
    lines += summary("Cases shown in the prompt as examples", [s for s in scores if s.case in seen], jev)
    if jev:
        classifier = sum(s.classifier_errors for s in scores)
        lines.append(f"- Posts the gold subscription itself gets wrong (classifier errors): {classifier}")
    unstable = [s.case for s in scores if s.distinct > 1]
    lines.append(f"- Cases with different answers across attempts: {len(unstable)} {unstable or ''}")
    lines.append(
        f"- Spend: drafter ${tally.draft_nano / 1e9:.4f} in {tally.draft_calls} calls, "
        f"{tally.draft_tokens_in // max(tally.draft_calls, 1)} input and "
        f"{tally.draft_tokens_out // max(tally.draft_calls, 1)} output tokens per call; "
        f"Jev {tally.jev_input_tokens} input tokens in {tally.jev_calls} calls"
    )
    lines += [
        "",
        "## By category",
        "",
        "| category | passed | rule failures | drafter post errors |",
        "|---|---|---|---|",
    ]
    by_cat: dict[str, list[Score]] = defaultdict(list)
    for s in scores:
        by_cat[s.category].append(s)
    for cat, group in by_cat.items():
        lines.append(
            f"| {cat} | {sum(s.passed for s in group)}/{len(group)} | {sum(s.rule_failures for s in group)} | "
            f"{sum(s.drafter_errors for s in group)}/{sum(s.post_checks for s in group)} |"
        )
    lines += ["", "## Failures", ""]
    for s, r in zip(scores, results, strict=True):
        if s.passed and not s.classifier_errors:
            continue
        flags = (" (in the prompt)" if s.case in seen else "") + (" passed, classifier errors only" if s.passed else "")
        lines.append(f"### {s.case} ({s.category}){flags}")
        lines.append(f"> {r.message}")
        for attempt in {json.dumps(a.answer, ensure_ascii=False): a for a in r.attempts}.values():
            lines.append(f"- answer: `{json.dumps(attempt.answer, ensure_ascii=False)}`")
        if s.problems:
            lines.append(f"- rules: {'; '.join(s.problems)}")
        if s.wrong_posts:
            lines.append(f"- posts: {'; '.join(s.wrong_posts)}")
        if s.classifier_errors:
            gold_wrong = [p.post for p in r.posts if p.gold != p.want]
            lines.append(f"- gold also wrong on: {', '.join(gold_wrong)}")
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- main


def key(name: str, env_file: str | None) -> str:
    value = os.environ.get(name) or (dotenv_values(env_file).get(name) if env_file else None)
    if not value:
        sys.exit(f"{name} is not set; export it or pass the env file")
    return value.strip()


def load(path: str) -> tuple[str, str, list[CaseResult]]:
    """A saved run, its answers re-checked with the current rules."""
    data = json.loads(Path(path).read_text())
    cases = {c.id: c for c in CASES}
    results = []
    for raw in data["results"]:
        if raw["case"] not in cases:  # renamed or removed since
            continue
        case = cases[raw["case"]]
        attempts = []
        for a in raw["attempts"]:
            answer = a["answer"]
            parsed: Proposal | Question | str = (
                proposal_of(answer)
                if answer["kind"] == "proposal"
                else Question(answer["text"], answer.get("language", ""))
                if answer["kind"] == "question"
                else answer["error"]
            )
            attempts.append(Attempt(answer, check(case, parsed), a["seconds"]))
        posts = [PostResult(**p) for p in raw["posts"]]
        results.append(CaseResult(raw["case"], raw["category"], raw["message"], raw["expect"], attempts, posts))
    return data["model"], data.get("prompt", ""), results


async def main(args: argparse.Namespace) -> None:
    if args.rescore:
        model_name, prompt, results = load(args.rescore)
        print(report(model_name, Path(args.rescore).stem, results, Tally(), any(r.posts for r in results), prompt))
        return
    if args.prompt:
        drafter_module.PROMPT = Path(args.prompt).read_text().strip()
    prompt_name = (
        (Path(args.prompt).stem if args.prompt else "current")
        + (f"_reasoning-{args.reasoning}" if args.reasoning else "")
        + (f"_judge-{args.judge_model or args.judge}" if args.judge != "jev" else "")
    )
    cases = [
        c
        for c in CASES
        if (args.all or ("holdout" in c.tags) == args.holdout)
        and (not args.only or any(o in (c.id, c.category) for o in args.only.split(",")))
    ]
    tally = Tally()
    savant = args.model.startswith("subq-savant")
    # High efforts, and Savant at any effort, outlast the bot's timeout.
    client = httpx2.AsyncClient(timeout=180) if args.reasoning or savant else None
    model: OpenRouterModel
    if savant:
        model = SavantModel(key("SUBQ_API_KEY", args.subq_env), args.model, client, reasoning=args.reasoning)
    elif args.model == DEFAULT_MODEL:
        model = OpenRouterModel(
            key("OPENROUTER_API_KEY", args.openrouter_env), args.model, client, reasoning=args.reasoning
        )
    else:
        model = FittedModel(
            key("OPENROUTER_API_KEY", args.openrouter_env), args.model, client, reasoning=args.reasoning
        )
    drafter = ModelDrafter(model, tally)  # pyright: ignore[reportArgumentType]  # Tally stands in for Budget
    gate = asyncio.Semaphore(CONCURRENCY)
    try:
        results = await asyncio.gather(*(draft_case(drafter, c, args.repeat, gate) for c in cases))
    finally:
        await drafter.aclose()
    if not args.no_jev:
        from typesafe_sdk import AsyncTypeSafeClient

        from barabot.domains.processor import subq
        from barabot.domains.processor.jev import JevDecider

        decider: Any
        if args.judge == "subq":
            client = subq.make_client(key("SUBQ_API_KEY", args.subq_env))
            decider = subq.SubqDecider(client, tally, args.judge_model or subq.MODEL)  # pyright: ignore[reportArgumentType]
        else:
            decider = JevDecider(AsyncTypeSafeClient(api_key=key("TYPESAFE_API_KEY", args.typesafe_env)), tally)  # pyright: ignore[reportArgumentType]
        try:
            await asyncio.gather(*(judge_posts(decider, c, r, gate) for c, r in zip(cases, results, strict=True)))
        finally:
            await decider.aclose()
    text = report(model.name, prompt_name, results, tally, not args.no_jev, drafter_module.PROMPT)
    RUNS.mkdir(exist_ok=True)
    stem = f"{time.strftime('%Y%m%d-%H%M%S')}_{re.sub(r'[^a-z0-9.-]+', '-', model.name.lower())}_{prompt_name}"
    (RUNS / f"{stem}.json").write_text(
        json.dumps(
            {"model": model.name, "prompt": drafter_module.PROMPT, "results": [asdict(r) for r in results]},
            ensure_ascii=False,
            indent=1,
        )
    )
    (RUNS / f"{stem}.md").write_text(text)
    print(text)
    print(f"\nSaved {RUNS / stem}.json and .md")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default=DEFAULT_MODEL, help="OpenRouter model, or subq-savant-* on SubQ's API")
    parser.add_argument("--prompt", help="file with a system prompt to use instead of drafter.PROMPT")
    parser.add_argument("--repeat", type=int, default=3, help="attempts per case")
    parser.add_argument("--only", help="comma-separated case ids or categories")
    parser.add_argument("--rescore", help="saved run JSON: re-check its answers, no requests")
    parser.add_argument("--holdout", action="store_true", help="run only the held-out cases")
    parser.add_argument("--all", action="store_true", help="run the main and the held-out cases together")
    parser.add_argument("--reasoning", help="reasoning effort instead of the bot's: none, minimal, low, medium, high")
    parser.add_argument("--no-jev", action="store_true", help="skip the classifier check")
    parser.add_argument("--openrouter-env", default="config/drafter.env")
    parser.add_argument("--typesafe-env", default="config/processor.env")
    parser.add_argument("--judge", choices=("jev", "subq"), default="jev", help="the classifier that scores the posts")
    parser.add_argument("--judge-model", help="the judge's model instead of its pinned one, such as subq-snap-1.3")
    parser.add_argument("--subq-env", default="config/processor.env", help="dotenv file with SUBQ_API_KEY")
    asyncio.run(main(parser.parse_args()))
