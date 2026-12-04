"""Run the bench the way the drafter worked before 2026-12-04: the current draft inside the system prompt.

Only for comparing with that baseline; the arguments are run.py's.

    uv run python -m bench.drafter.legacy --prompt bench/drafter/prompts/before.txt --all
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from barabot.domains.bot import drafter as drafter_module
from bench.drafter import run


def _legacy(model_complete):
    async def complete(system, turns, schema):
        first = turns[0] if turns else None
        if first is not None and first.role == "user" and first.text.startswith("Current draft: "):
            system = system + "\n\nCurrent draft:\n" + first.text.removeprefix("Current draft: ")
            turns = turns[1:]
        return await model_complete(system, turns, schema)

    return complete


_init = drafter_module.ModelDrafter.__init__


def _patched_init(self, model, budget):
    _init(self, model, budget)
    model.complete = _legacy(model.complete)


drafter_module.ModelDrafter.__init__ = _patched_init  # type: ignore[method-assign]

if __name__ == "__main__":
    sys.argv[0] = "bench.drafter.run"
    parser = argparse.ArgumentParser()
    for flag in ("--model", "--prompt", "--only", "--rescore", "--openrouter-env", "--typesafe-env", "--reasoning"):
        parser.add_argument(
            flag,
            default={
                "--model": run.DEFAULT_MODEL,
                "--openrouter-env": "config/drafter.env",
                "--typesafe-env": "config/processor.env",
            }.get(flag),
        )
    parser.add_argument("--repeat", type=int, default=3)
    for flag in ("--holdout", "--all", "--no-jev"):
        parser.add_argument(flag, action="store_true")
    asyncio.run(run.main(parser.parse_args()))
