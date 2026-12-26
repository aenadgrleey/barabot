# Matcher bench

Measures how well a decision model matches real posts to subscriptions. 186 posts from the watched chats are checked against 17 subscriptions, text only, with the processor's own prompts and match rule. 30 pairs must match; pairs whose text does not settle it are listed but not scored; every other pair must not match.

This repository is public and the posts and subscriptions are real people's, so they are not in git. They live in `data/bench/matcher.json` (`--data`); [`run.py`](run.py) describes the format.

```bash
uv run python -m bench.matcher.run                  # SubQ Snap, SUBQ_API_KEY from config/processor.env
uv run python -m bench.matcher.run --decider jev    # TypeSafe Jev, TYPESAFE_API_KEY
```

A Snap run costs about $0.03. The labels were written by Claude from the text alone and have not been reviewed by a person.

## Results, 2026-12-26

SubQ Snap 1.3, one request per subscription:

| P(fits) threshold | wrong matches | missed of 30 |
|---|---|---|
| 0.40 to 0.50, production is 0.50 | 3 | 0 |
| 0.60 | 3 | 2 |
| 0.65, Jev's | 3 | 3 |
| 0.75 | 2 | 4 |
| 0.90 | 1 | 6 |

The wrong matches at 0.50 and 0.65 are a capture card for "монитор 4K", an unnamed black 40x60 object for a desk, and a jacket for ages 10 to 13 for a child of 122 to 128 cm. Jev has not been run on this bench.
