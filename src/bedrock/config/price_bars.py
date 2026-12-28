"""Config for dagsbarene med én bar per handelsøkt (`config/price_bars.yaml`)."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from bedrock.data.session_bars import SessionRule
from bedrock.fetch.futures import FuturesSpec

DEFAULT_PRICE_BARS_PATH = Path("config/price_bars.yaml")


class HourlyFetchConfig(BaseModel):
    """Hvordan timebarene hentes.

    - `overlap_days`: så mye hentes på nytt hver gang, så timer som pågikk blir
      hele.
    - `deadline_sec`: da stopper hentingen. Resten tas neste gang.
    """

    overlap_days: int = Field(default=2, ge=1)
    pause_sec: float = Field(default=0.5, ge=0.0)
    deadline_sec: float = Field(default=180.0, gt=0.0)

    model_config = ConfigDict(extra="forbid")


class PriceBarsConfig(BaseModel):
    """Den ekte feeden leser ikke denne. Den regner på radene i `prices`.

    - `shadow`: lag en feed på øktbarene ved siden av den ekte, uten å styre noe.
    - `shadow_interval_min`: høyst så ofte, og bare når prisene er hentet på nytt
      siden sist. Den ekte feeden lages etter hver henting av noe som helst, også
      når markedet er stengt.
    - `contracts`: enkeltkontraktene for råvarer og indekser, per instrument.
      Uten en linje her brukes Yahoos løpende serie.
    """

    shadow: bool = False
    shadow_interval_min: float = Field(default=30.0, ge=0.0)
    session: SessionRule = Field(default_factory=SessionRule)
    hourly: HourlyFetchConfig = Field(default_factory=HourlyFetchConfig)
    contracts: dict[str, FuturesSpec] = Field(default_factory=dict)

    model_config = ConfigDict(extra="forbid")


def load_price_bars_config(path: Path | str = DEFAULT_PRICE_BARS_PATH) -> PriceBarsConfig:
    """Les configen. Mangler fila, gjelder defaults (ingen skygge)."""
    path = Path(path)
    if not path.exists():
        return PriceBarsConfig()
    return PriceBarsConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
