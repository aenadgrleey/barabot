# Matcher bench

Measures how well a decision model matches real posts to subscriptions. 186 posts from the watched chats are checked against 17 subscriptions, text only, with the processor's own prompts and match rule. 30 pairs must match; pairs whose text does not settle it are listed but not scored; every other pair must not match.

This repository is public and the posts and subscriptions are real people's, so they are not in git. They live in `data/bench/matcher.json` (`--data`); [`run.py`](run.py) describes the format.

```bash
uv run python -m bench.matcher.run                  # SubQ Snap, SUBQ_API_KEY from config/processor.env
uv run python -m bench.matcher.run --decider jev    # TypeSafe Jev, TYPESAFE_API_KEY
```

A Snap run costs about $0.03. The labels were written by Claude from the text alone and have not been reviewed by a person.

## Results, 2026-12-26

SubQ Snap 1.3 with `SNAP_PROMPTS` 11fd13bb, one request per subscription:

| P(fits) threshold | wrong matches | missed of 30 |
|---|---|---|
| 0.40 to 0.50, production is 0.50 | 3 | 1 |
| 0.55 to 0.65, Jev's is 0.65 | 3 | 2 |
| 0.75 | 2 | 2 |
| 0.90 | 0 | 4 |

The wrong matches at 0.50 and 0.65 are a capture card for "монитор 4K", an unnamed black 40x60 object for a desk, and a jacket for ages 10 to 13 for a child of 122 to 128 cm. The miss is size 43 trainers whose post does not name a season (0.49).

With Jev's wording (ba4dca37) Snap had the same 3 wrong matches and no misses at 0.50, but doubted items sold inside a set or a long list.

Each model has its own prompts, `JEV_PROMPTS` in `jev.py` and `SNAP_PROMPTS` in `subq.py`; run the bench after changing one. Jev has not been run on this bench.
