"""Tester for hvilke enkeltkontrakter som vurderes (`FuturesSpec`)."""

from __future__ import annotations

from datetime import date

import pytest
from pydantic import ValidationError

from bedrock.fetch.futures import FuturesSpec

COFFEE = FuturesSpec(root="KC", exchange="NYB", months="HKNUZ")
CRUDE = FuturesSpec(root="CL", exchange="NYM", months="FGHJKMNQUVXZ", expires_early=1)


@pytest.mark.parametrize(
    ("spec", "today", "expected"),
    [
        (COFFEE, date(2026, 12, 28), ["KCZ26.NYB", "KCH27.NYB", "KCK27.NYB"]),
        (COFFEE, date(2027, 1, 2), ["KCH27.NYB", "KCK27.NYB", "KCN27.NYB"]),
        # Februar-oljen slutter å handles i januar, så i desember er januar først.
        (CRUDE, date(2026, 12, 28), ["CLF27.NYM", "CLG27.NYM", "CLH27.NYM"]),
        (CRUDE, date(2026, 11, 30), ["CLZ26.NYM", "CLF27.NYM", "CLG27.NYM"]),
    ],
)
def test_next_contracts_are_listed_nearest_first(
    spec: FuturesSpec, today: date, expected: list[str]
) -> None:
    assert spec.candidates(today) == expected


def test_contract_with_one_month_a_year() -> None:
    spec = FuturesSpec(root="XX", exchange="YY", months="Z")

    assert spec.candidates(date(2026, 12, 28)) == ["XXZ26.YY", "XXZ27.YY", "XXZ28.YY"]


def test_unknown_month_letter_is_rejected() -> None:
    with pytest.raises(ValidationError):
        FuturesSpec(root="KC", exchange="NYB", months="HA")
