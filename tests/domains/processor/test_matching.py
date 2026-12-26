"""The decision rules every decider's answers go through."""

import pytest

from barabot.domains.processor.matching import DeciderUnavailable, Decision, is_transient, named_terms


@pytest.mark.parametrize(
    ("author_p", "choice", "matched", "needs_photos"),
    [
        (0.9, "fits", True, False),
        (0.9, "unclear", False, True),
        (0.9, "does_not_fit", False, False),
        (0.3, "fits", False, False),  # topic fits, wrong role
        (0.3, "unclear", False, False),  # wrong role: photos would not help
    ],
)
def test_decision_rules(author_p, choice, matched, needs_photos):
    d = Decision(1, author_p, choice, 0.9, 1, p_fits=0.9)
    assert (d.matched, d.needs_photos) == (matched, needs_photos)


def test_an_unsure_fits_is_not_a_match():
    """Real chat: «Румбокс» came back as fits for a console query with P(fits) 0.25."""
    assert not Decision(1, 0.94, "fits", 0.25, 1, p_fits=0.33).matched
    assert not Decision(1, 0.94, "fits", 0.6, 1, p_fits=0.6).matched
    assert Decision(1, 0.94, "fits", 0.9, 1, p_fits=0.7).matched


def test_only_decider_unavailable_is_retried():
    assert is_transient(DeciderUnavailable("rate limit"))
    assert not is_transient(ValueError("bug"))


def test_an_offered_term_matches_whatever_the_query_says():
    """Real chat: Jev answered does_not_fit for a goniometer query on «аксикуб shift», a goniometer it does not know."""
    d = Decision(1, 0.06, "does_not_fit", 0.9, 1, p_fits=0.02, term_p=0.91)
    assert d.matched
    assert not Decision(1, 0.06, "does_not_fit", 0.9, 1, p_fits=0.02, term_p=0.07).matched


def test_a_term_match_needs_no_photos():
    assert not Decision(1, 0.9, "unclear", 0.5, 1, p_fits=0.3, term_p=0.9).needs_photos


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("винтажным механическим угломером", ["угломер"]),
        ("Аксикуб работает идеально", ["аксикуб"]),
        ("AXICUBE shift", ["Axicube"]),
        ("зажим с линзой", ["линза"]),
        ("станок К03", []),
    ],
)
def test_terms_are_found_in_any_case_and_inflection(text, named):
    assert named_terms(text, ["угломер", "аксикуб", "Axicube", "линза"]) == named
