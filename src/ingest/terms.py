"""Canonical term codes (SEASON+YY) spanning semester and quarter calendars."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

SEASON_LABELS = {"SP": "Spring", "SU": "Summer", "FA": "Fall", "WI": "Winter"}


@dataclass(frozen=True)
class Term:
    code: str
    label: str
    season: str
    year: int


def _make(season_abbr: str, year: int) -> Term:
    season = SEASON_LABELS[season_abbr]
    return Term(
        code=f"{season_abbr}{year % 100:02d}",
        label=f"{season} {year}",
        season=season,
        year=year,
    )


def current_term(today: date) -> Term:
    m = today.month
    if m <= 5:
        return _make("SP", today.year)
    if m <= 7:
        return _make("SU", today.year)
    return _make("FA", today.year)


def next_term(t: Term) -> Term:
    """Includes Winter to cover quarter colleges and Winter intersessions."""
    if t.season == "Spring":
        return _make("SU", t.year)
    if t.season == "Summer":
        return _make("FA", t.year)
    if t.season == "Fall":
        return _make("WI", t.year + 1)
    return _make("SP", t.year)


def upcoming_terms(today: date, count: int = 4) -> list[Term]:
    out: list[Term] = []
    t = current_term(today)
    for _ in range(count):
        out.append(t)
        t = next_term(t)
    return out


def parse_code(code: str) -> Term:
    code = code.strip().upper()
    if len(code) != 4 or code[:2] not in SEASON_LABELS:
        raise ValueError(f"Invalid term code: {code!r}")
    season_abbr = code[:2]
    try:
        yy = int(code[2:])
    except ValueError as e:
        raise ValueError(f"Invalid term code: {code!r}") from e
    return _make(season_abbr, 2000 + yy)
