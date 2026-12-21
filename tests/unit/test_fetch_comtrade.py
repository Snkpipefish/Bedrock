"""Tester for UN Comtrade-henteren (bedrock.fetch.comtrade)."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from bedrock.fetch import comtrade
from bedrock.fetch.comtrade import (
    ComtradeFetchError,
    fetch_comtrade_period,
    fetch_india_sugar_exports,
)


class _Resp:
    def __init__(self, status: int, data: list[dict[str, Any]] | None = None) -> None:
        self.status_code = status
        self._data = data or []
        self.text = "body"

    def json(self) -> dict[str, Any]:
        return {"data": self._data}


def _rec(period: str, kg: float, usd: float, partner: int = 0) -> dict[str, Any]:
    return {"period": period, "netWgt": kg, "fobvalue": usd, "partnerCode": partner}


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(comtrade.time, "sleep", lambda _s: None)


def test_fetch_india_sugar_exports_one_period_per_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Preview-API tillater kun én periode per kall — aldri kommaliste."""
    periods: list[str] = []

    def fake_get(url: str, params: dict[str, Any], timeout: float) -> _Resp:
        period = str(params["period"])
        periods.append(period)
        if period in ("202601", "202602"):
            return _Resp(200, [_rec(period, 100.0, 10.0), _rec(period, 50.0, 5.0)])
        return _Resp(200, [])

    monkeypatch.setattr(comtrade, "http_get_with_retry", fake_get)

    df = fetch_india_sugar_exports(from_year=2026, to_year=2026, today=date(2026, 4, 15))

    assert periods == ["202601", "202602", "202603", "202604"]  # ingen fremtidige måneder
    assert all("," not in p for p in periods)
    kg = df[df["series_id"] == "COMTRADE_INDIA_SUGAR_EXPORTS_KG_MONTHLY"]
    assert list(kg["date"]) == ["2026-01-01", "2026-02-01"]
    assert list(kg["value"]) == [150.0, 150.0]


def test_fetch_india_sugar_exports_partial_failure_keeps_good_months(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_get(url: str, params: dict[str, Any], timeout: float) -> _Resp:
        period = str(params["period"])
        if period == "202601":
            return _Resp(500)
        return _Resp(200, [_rec(period, 1.0, 1.0)])

    monkeypatch.setattr(comtrade, "http_get_with_retry", fake_get)

    df = fetch_india_sugar_exports(from_year=2026, to_year=2026, today=date(2026, 3, 1))

    assert sorted(set(df["date"])) == ["2026-02-01", "2026-03-01"]


def test_fetch_india_sugar_exports_raises_when_every_call_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Totalutfall (f.eks. API-endring → HTTP 400) skal ikke bli 'OK, 0 rader'."""
    monkeypatch.setattr(comtrade, "http_get_with_retry", lambda *a, **k: _Resp(400))

    with pytest.raises(ComtradeFetchError, match="alle 3"):
        fetch_india_sugar_exports(from_year=2026, to_year=2026, today=date(2026, 3, 1))


def test_fetch_comtrade_period_retries_on_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    responses = [_Resp(429), _Resp(200, [_rec("202601", 1.0, 1.0)])]
    monkeypatch.setattr(comtrade, "http_get_with_retry", lambda *a, **k: responses.pop(0))

    data = fetch_comtrade_period(699, "202601", ["170111"])

    assert len(data) == 1
    assert responses == []


def test_fetch_comtrade_period_gives_up_after_repeated_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def fake_get(*a: Any, **k: Any) -> _Resp:
        calls.append(1)
        return _Resp(429)

    monkeypatch.setattr(comtrade, "http_get_with_retry", fake_get)

    with pytest.raises(ComtradeFetchError, match="HTTP 429"):
        fetch_comtrade_period(699, "202601", ["170111"])
    assert len(calls) == comtrade.RATE_LIMIT_ATTEMPTS
