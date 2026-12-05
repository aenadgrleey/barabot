"""The stage decider: query words in the text, no model."""

import asyncio

from barabot.domains.processor.matching import Subscription
from barabot.domains.processor.mock import NAME, MockDecider, fits


def test_every_query_word_must_appear_by_its_stem():
    assert fits("Продаю детскую коляску, почти новая", "детская коляска")
    assert not fits("Продаю коляску для кукол", "детская коляска")
    assert fits("Требуется сварщик, ВАКАНСИЯ на завод", "вакансия сварщиком")


def test_a_query_without_words_fits_nothing():
    assert not fits("что угодно", "  — ")


def test_decisions_match_only_the_fitting_subscriptions():
    subs = [Subscription(1, "продаёт вещь", None, "детская коляска"), Subscription(2, "ищет работу", None, "вакансия")]
    decisions = asyncio.run(MockDecider().decide("Детская коляска, 3000 руб", subs))
    assert [(d.subscription_id, d.matched, d.needs_photos, d.decider) for d in decisions] == [
        (1, True, False, NAME),
        (2, False, False, NAME),
    ]
