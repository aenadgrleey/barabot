# Matching bench

Puts labeled posts to the production decider (`JevDecider` or `SubqDecider`, the same `build_questions` and `Decision.matched` the processor uses) with several wordings of one subscription, and scores a keyword filter on the same posts. Use it when a user reports a missed or a wrong match: pull the chat's posts into a set in [`cases.py`](cases.py), label them, and compare wordings, terms or prompt templates before changing the drafter or the decider.

```bash
uv run python -m bench.matching.run                                  # Jev
uv run python -m bench.matching.run --decider subq                   # SubQ Snap, SUBQ_API_KEY
uv run python -m bench.matching.run --prompts current --repeat 1
```

Prompt variants live in `PROMPTS` in [`run.py`](run.py) as replacements for the templates in `systemone`. Requests carry text only. Results go to `runs/` (not in git).

## Goniometer, 2026-12-10

Subscription 19 ("продаёт угломер или инклинометр", query "угломер, inclimeter, SKATA, Архимед, Neoteck") missed sharpening-machine posts that offered a goniometer as an add-on or in a set, and posts naming Axicube, TSPROF's digital goniometer. 16 real posts from the chat, 7 written ones, among them "куплю аксикуб", "аксикуб не продаю" and "без угломера". Attempts that matched, of 3 per post, through the production decider with its current templates:

| wording | Jev match (4) | Jev bundle (2) | SubQ match (4) | SubQ bundle (2) | false, both (16) |
|---|---|---|---|---|---|
| keywords | 3/4 | 1/2 | 3/4 | 1/2 | 3/16 |
| saved | 2/4 | 0/2 | 3/4 | 1 to 2/2 | 0 |
| "+ отдельно или в комплекте" | 3/4 | 1/2 | 4/4 | 2/2 | 0 |
| generic author "продаёт вещь" | 4/4 | 1 to 2/2 | 4/4 | 2/2 | 0 |
| saved + the user's words as terms | 3/4 | 1/2 | 3/4 | 1/2 | 0 |
| saved + terms with Axicube | 3/4 | 1/2 | 4/4 | 2/2 | 0 |

A buyer's subscription with the same terms ("хочет купить угломер") on the same posts: SubQ 2/2 buyers and no seller; Jev 2/2 buyers with the current term prompt, 1/2 with the first one, no seller.

- Keywords miss Axicube and hit a buyer, a "без угломера" post and a question.
- Terms fix the add-on and the vintage set on Jev (term_p 0.81 and 0.86) but not Axicube: every term prompt that carries the role ("продаёт угломер или инклинометр") scored the Axicube posts 0.4 to 0.55. An earlier bench-only question with no role, "продаёт или отдаёт Axicube", scored them 0.91 and 0.96 with the negatives at 0.07 or less. Jev needs the side without the thing.
- SubQ answers the Axicube posts with p_fits 0.55 to 0.63 without the term, just under FITS_MIN, so they flip between runs; with Axicube as a term, term_p is 1.00 on both and 0.00 on the negatives.
- Term prompts tried on Jev: "does this, with {term} as the thing: {author}"; "{author}; the thing here is {term}"; "does what this role does, but with {term} instead of the thing it names"; and the current "is about {term}, and its author is on the same side of the deal as this role". The current one is the only one that kept the buyer side.
