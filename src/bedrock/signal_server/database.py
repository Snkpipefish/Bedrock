"""Databasen, åpnet én gang for hele serveren."""

from __future__ import annotations

import logging
import sqlite3
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from bedrock.data.store import DataStore

log = logging.getLogger(__name__)


class _Connection(sqlite3.Connection):
    """En tilkobling som lukkes når `with`-blokken er ferdig.

    sqlite3 gjør ikke det selv. Da blir de stående åpne til Python rydder, 30
    for hver gang helsepanelet hentes. I en prøve med mange sider samtidig gikk
    serveren tom for filnumre og stoppet.
    """

    def __exit__(self, *exc: Any) -> Literal[False]:
        try:
            return super().__exit__(*exc)
        finally:
            self.close()


class _ServerStore(DataStore):
    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._db_path, factory=_Connection)

    def _init_schema(self) -> None:
        """Gå gjennom tabellene. Skriver en av jobbene akkurat da, lar serveren
        det være: jobbene går gjennom dem selv, og å lese trenger ikke låsen."""
        try:
            super()._init_schema()
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc):
                raise
            log.warning("[DB] opptatt ved åpning, bruker tabellene som de er: %s", exc)


@lru_cache
def open_store(db_path: Path) -> DataStore:
    """Samme DataStore til alle forespørslene.

    Å lage en DataStore går gjennom tabellene og trenger skrivelåsen i
    databasen. Da det skjedde ved hver forespørsel, og låsen var opptatt i
    mer enn fem sekunder, fikk boten setupene uten nyhetsstoppen («database is
    locked», fire ganger i desember 2026).

    DataStore husker bare filstien, og hvert kall åpner sin egen tilkobling,
    så trådene kan dele den. En åpning som feiler, blir ikke husket.
    """
    return _ServerStore(db_path)
