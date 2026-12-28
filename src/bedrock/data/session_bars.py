# pyright: reportAttributeAccessIssue=false, reportArgumentType=false, reportCallIssue=false, reportReturnType=false
# pandas-stubs false-positives — se data/store.py for kontekst.

"""Én dagsbar per handelsøkt, bygget av timebarer.

Hvorfor: `prices`-tabellen har ofte mange rader per dag. Yahoos uferdige dagsbar
kan få nytt klokkeslett ved hver timehenting og blir da en ny rad, mens leserne
tar «siste N rader». Da dekker ATR14 fire til seks døgn, og «250 dagsbarer»
dekker to til tre måneder. Yahoos ferdige dagsrader kan ikke brukes i stedet: for
sølv, kobber og korn kommer de fra kontrakten som utløper, og for valuta er close
lik open.

En økt er det døgnet megleren også bruker for dagsbarene sine: fra kl. 17 til
kl. 17 i New York.

Modulen er rene funksjoner uten IO. Hvilke serier som settes sammen, står i
`bedrock.data.session_store`.
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field

OHLCV = ["open", "high", "low", "close", "volume"]
_PRICES = ["open", "high", "low", "close"]

# Så mange felles økter sammenlignes når to serier skal på samme prisnivå, og så
# få at det ikke er verdt det.
_SCALE_SESSIONS = 20
_MIN_SCALE_SESSIONS = 5


class SessionRule(BaseModel):
    """Når en handelsøkt begynner og slutter.

    Økta med dato D varer fra `roll_hour` dagen før til `roll_hour` på D, lokal
    tid i `timezone`. Sommertid følger dermed børsen, ikke UTC.

    På helligdager handles det noen timer på kvelden før, og så er markedet
    stengt. En økt uten handel fra `day_from` til `day_to` slås derfor sammen
    med den neste. Ellers trekker den ATR ned.
    """

    timezone: str = "America/New_York"
    roll_hour: int = Field(default=17, ge=1, le=24)
    day_from: int = Field(default=8, ge=0, le=23)
    day_to: int = Field(default=13, ge=1, le=24)

    model_config = ConfigDict(extra="forbid")


def _local(index: pd.DatetimeIndex, rule: SessionRule) -> pd.DatetimeIndex:
    """Veggklokka på børsen (naiv indeks tolkes som UTC)."""
    utc = index.tz_localize("UTC") if index.tz is None else index.tz_convert("UTC")
    return utc.tz_convert(rule.timezone).tz_localize(None)


def session_dates(index: pd.DatetimeIndex, rule: SessionRule) -> pd.DatetimeIndex:
    """Økt-datoen for hvert tidspunkt."""
    return (_local(index, rule) + pd.Timedelta(hours=24 - rule.roll_hour)).normalize()


def valid_bars(bars: pd.DataFrame) -> pd.Series:
    """True for barer som henger sammen: ingen hull, high øverst og low nederst."""
    prices = bars[_PRICES]
    return (
        prices.notna().all(axis=1)
        & (bars["high"] >= prices.max(axis=1))
        & (bars["low"] <= prices.min(axis=1))
    )


def build_session_bars(
    hourly: pd.DataFrame, rule: SessionRule, now: datetime | None = None
) -> pd.DataFrame:
    """Slå timebarer sammen til én bar per økt, eldst først.

    Indeksen er økt-datoen (naiv, midnatt). Ugyldige timebarer hoppes over, og
    økter på lørdag og søndag droppes: de er enkeltkurser Yahoo legger igjen
    etter at markedet har stengt. Den siste raden kan være en økt som pågår. `now`
    avgjør om den er over; uten regnes det som at den pågår.
    """
    rows = hourly[valid_bars(hourly)].sort_index()
    dates = session_dates(pd.DatetimeIndex(rows.index), rule)
    weekday = dates.dayofweek < 5
    rows, dates = rows[weekday], dates[weekday]
    if rows.empty:
        return pd.DataFrame(columns=OHLCV, index=pd.DatetimeIndex([], name="ts"), dtype="float64")
    out = rows.groupby(_join_holidays(rows, dates, rule, now)).agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
    )
    out.index.name = "ts"
    return out.astype("float64")


def _join_holidays(
    rows: pd.DataFrame, dates: pd.DatetimeIndex, rule: SessionRule, now: datetime | None
) -> pd.DatetimeIndex:
    """Datoene, der en økt uten handel på dagtid har fått datoen til den neste.

    Yahoo gjentar noen ganger siste kurs gjennom hele helligdagen, så en time
    teller bare når prisen har beveget seg eller noe er omsatt. En råvare som
    står på børsens dagsgrense, handles til samme kurs hele dagen.
    """
    hours = _local(pd.DatetimeIndex(rows.index), rule).hour
    active = (rows["high"] > rows["low"]) | (rows["volume"] > 0)
    traded = (hours >= rule.day_from) & (hours < rule.day_to) & active
    has_day = pd.Series(traded.to_numpy(), index=dates).groupby(level=0).any()
    own = pd.Series(has_day.index, index=has_day.index)
    last = own.iloc[-1]
    is_over = now is not None and last < _session_at(now, rule)
    holiday_just_ended = is_over and not has_day.iloc[-1]
    has_day.iloc[-1] = True  # den siste kan pågå, og da er dagen ikke begynt ennå
    joined = own.where(has_day).bfill(limit=1).fillna(own)
    if holiday_just_ended:  # og den neste økta har ikke fått noen bar ennå
        joined = joined.replace(last, last + pd.offsets.BDay(1))
    return pd.DatetimeIndex(joined.reindex(dates))


def _session_at(now: datetime, rule: SessionRule) -> pd.Timestamp:
    return session_dates(pd.DatetimeIndex([pd.Timestamp(now)]), rule)[0]


def finished_sessions(bars: pd.DataFrame, now: datetime, rule: SessionRule) -> pd.DataFrame:
    """Øktbarene uten økta som pågår ved `now`.

    En halv økt har for lite avstand mellom high og low, så ATR skal ikke regnes
    med den.
    """
    return bars[bars.index < _session_at(now, rule)]


def extend_back(sessions: pd.DataFrame, older: pd.DataFrame) -> pd.DataFrame:
    """Forleng øktbarene bakover med en annen serie for samme instrument.

    To kontrakter handles på ulikt nivå, og et hopp der seriene møtes ville sett
    ut som en stor bevegelse. Den eldre ganges derfor med forholdet mellom dem i
    de første øktene begge har. Den første økta i `sessions` kan mangle
    begynnelsen, så den tas også fra den eldre når den finnes der.
    """
    if sessions.empty or older.empty:
        return older if sessions.empty else sessions
    common = sessions.index.intersection(older.index)[:_SCALE_SESSIONS]
    scale = 1.0
    if len(common) >= _MIN_SCALE_SESSIONS:
        new, old = (bars.loc[common, ["high", "low"]].sum(axis=1) for bars in (sessions, older))
        scale = float((new / old).median())
    back = older[older.index <= sessions.index[0]].copy()
    back[_PRICES] *= scale
    rest = sessions[1:] if sessions.index[0] in back.index else sessions
    return pd.concat([back, rest])
