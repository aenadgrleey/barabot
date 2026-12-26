"""The decision rules every decider's answers go through."""

import pytest

from barabot.domains.processor.matching import DeciderUnavailable, Decision, is_transient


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
    assert Decision(1, 0.94, "fits", 0.6, 1, p_fits=0.6, fits_min=0.5).matched  # the decider's own threshold


def test_only_decider_unavailable_is_retried():
    assert is_transient(DeciderUnavailable("rate limit"))
    assert not is_transient(ValueError("bug"))
