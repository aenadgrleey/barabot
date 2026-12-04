"""What one draft costs once the provider has the prompt cached, as in production.

The spend line of run.py is higher: it sends many requests at once, and
those miss the cache. This sends 4 warm-up requests, then 16 one by one,
and reports what OpenRouter charged for the 16.

    uv run python -m bench.drafter.cost
    uv run python -m bench.drafter.cost --model openai/gpt-6-luna --prompt new.txt
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from barabot.domains.bot import drafter as drafter_module
from barabot.domains.bot.drafter import ModelDrafter
from barabot.domains.bot.drafter.openrouter import MODEL as DEFAULT_MODEL
from barabot.domains.bot.drafter.openrouter import OpenRouterModel
from bench.drafter.run import FittedModel, Tally, key

MESSAGES = (
    "ищу велосипед",
    "сниму однушку в Белграде",
    "продаю диван",
    "нужен электрик",
    "куплю PS5",
    "ищу работу курьером",
    "отдаю книги",
    "сдаю комнату",
    "Looking for a flat",
    "ищу няню",
    "кто везёт посылку в Ниш",
    "продаю машину",
)
WARM_UP = 4
MEASURED = 16


async def main(args: argparse.Namespace) -> None:
    if args.prompt:
        drafter_module.PROMPT = Path(args.prompt).read_text().strip()
    api_key = key("OPENROUTER_API_KEY", args.openrouter_env)
    model = OpenRouterModel(api_key, args.model) if args.model == DEFAULT_MODEL else FittedModel(api_key, args.model)
    tally = Tally()
    drafter = ModelDrafter(model, tally)  # pyright: ignore[reportArgumentType]  # Tally stands in for Budget
    try:
        for message in MESSAGES[:WARM_UP]:
            await drafter.draft(0, None, (), message)
        start_nano, start_in, start_out = tally.draft_nano, tally.draft_tokens_in, tally.draft_tokens_out
        for i in range(MEASURED):
            await drafter.draft(0, None, (), MESSAGES[i % len(MESSAGES)])
    finally:
        await drafter.aclose()
    per_draft = (tally.draft_nano - start_nano) / 1e9 / MEASURED
    print(
        f"{model.name}: ${per_draft:.7f} per draft, ${per_draft * 1000:.4f} per 1000; "
        f"{(tally.draft_tokens_in - start_in) // MEASURED} input and "
        f"{(tally.draft_tokens_out - start_out) // MEASURED} output tokens"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--prompt", help="file with a system prompt to use instead of drafter.PROMPT")
    parser.add_argument("--openrouter-env", default="config/drafter.env")
    asyncio.run(main(parser.parse_args()))
