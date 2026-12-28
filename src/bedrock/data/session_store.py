"""DataStore der `tf='D1'` er én bar per handelsøkt.

Samme grensesnitt som `DataStore`, så motoren, driverne og nivå-koden kan regne
på øktbarer uten å vite om det. Alt annet enn dagsbarene leses som før.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pandas as pd

from bedrock.data.session_bars import SessionRule, build_session_bars, extend_back
from bedrock.data.store import DataStore

_DAILY = "D1"


class SessionBarStore(DataStore):
    """Leser dagsbarer fra timebarene (`prices_hourly`).

    Yahoos løpende serie for råvarer og indekser (`KC=F`) bytter kontrakt midt
    i økta, i ukevis rundt hver rulling. Topp og bunn kommer da fra to
    kontrakter som handles på ulikt nivå. De siste månedene leses derfor fra
    kontrakten som er mest omsatt nå, og den løpende serien gir historikken før
    den. Timebarene går to år tilbake. Motoren leser høyst rundt 280 økter.

    Barene regnes ut én gang per instrument og beholdes så lenge objektet lever,
    så det skal lages på nytt for hver kjøring.
    """

    def __init__(self, db_path: Path | str, rule: SessionRule, now: datetime | None = None) -> None:
        super().__init__(db_path)
        self._rule, self._now = rule, now
        self._sessions: dict[str, pd.DataFrame] = {}

    def get_prices(
        self, instrument: str, tf: str = _DAILY, lookback: int | None = None
    ) -> pd.Series:
        if tf != _DAILY:
            return super().get_prices(instrument, tf, lookback)
        series = self.get_prices_ohlc(instrument, tf, lookback)["close"]
        series.name = None
        return series

    def get_prices_ohlc(
        self, instrument: str, tf: str = _DAILY, lookback: int | None = None
    ) -> pd.DataFrame:
        if tf != _DAILY:
            return super().get_prices_ohlc(instrument, tf, lookback)
        if instrument not in self._sessions:
            self._sessions[instrument] = self._build(instrument)
        bars = self._sessions[instrument]
        return (bars if lookback is None else bars.tail(lookback)).copy()

    def _sessions_of(self, instrument: str, contract: str = "") -> pd.DataFrame:
        hourly = self.get_hourly_prices(instrument, contract=contract)
        return build_session_bars(hourly, self._rule, self._now)

    def _build(self, instrument: str) -> pd.DataFrame:
        bars = self._sessions_of(instrument)
        chosen = self.get_price_contract(instrument)
        if chosen is not None:
            bars = extend_back(self._sessions_of(instrument, chosen[0]), bars)
        if bars.empty:
            raise KeyError(f"No hourly prices for instrument={instrument!r}")
        return bars
