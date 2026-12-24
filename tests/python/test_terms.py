from __future__ import annotations

from datetime import date

import pytest

from freecreds.terms import current_term, next_term, parse_code, upcoming_terms


@pytest.mark.parametrize("day,expected_code,expected_season", [
    (date(2026, 3, 15), "SP26", "Spring"),
    (date(2026, 7, 1), "SU26", "Summer"),
    (date(2026, 9, 15), "FA26", "Fall"),
    (date(2026, 12, 31), "FA26", "Fall"),
])
def test_current_term_maps_calendar_dates(day: date, expected_code: str, expected_season: str):
    term = current_term(day)
    assert term.code == expected_code
    assert term.season == expected_season
    assert term.year == 2026


def test_upcoming_terms_defaults_to_four_and_rolls_over_years():
    assert [t.code for t in upcoming_terms(date(2026, 8, 20))] == ["FA26", "WI27", "SP27", "SU27"]
    assert next_term(current_term(date(2026, 3, 15))).code == "SU26"


def test_parse_code_roundtrips_valid_codes_and_rejects_invalid():
    for code in ("SP26", "SU26", "FA26", "WI27"):
        assert parse_code(code).code == code
    for invalid in ("XX26", "SP2"):
        with pytest.raises(ValueError):
            parse_code(invalid)
