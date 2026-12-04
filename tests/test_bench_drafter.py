from barabot.domains.bot.drafter import Proposal, Question
from bench.drafter.cases import CASES
from bench.drafter.posts import POSTS
from bench.drafter.run import check, language


def test_cases_are_unique_and_name_known_posts():
    ids = [case.id for case in CASES]
    assert len(ids) == len(set(ids))
    for case in CASES:
        assert set(case.match) <= POSTS.keys(), case.id
        assert set(case.skip) <= POSTS.keys(), case.id
        assert not set(case.match) & set(case.skip), case.id
        assert (case.gold is not None) == (case.expect == "proposal"), case.id


def test_language_ignores_latin_brand_names():
    assert language("продаёт PlayStation 5 или Xbox Series X") == "ru"
    assert language("rents out a flat in Нови-Сад, up to 600 EUR a month") == "en"
    assert language("шукає квартиру") == "uk"
    assert language("prodaje polovne Lego setove i igračke") == "sr"


def test_check_flags_wrong_kind_language_and_missing_mirror_role():
    case = next(case for case in CASES if case.id == "rent_tenant_en")
    assert check(case, Proposal("сдаёт квартиру", "ищет квартиру для аренды", "квартира в Нови-Саде")) == []
    assert check(case, Question("Rent or rent out?")) == ["question instead of a proposal"]
    problems = check(case, Proposal("rents out a flat", None, "flat in Novi Sad"))
    assert "no author_not on a two-sided topic" in problems
    assert "texts in en, wanted ru" in problems
