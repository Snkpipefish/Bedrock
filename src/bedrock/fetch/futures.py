"""Enkeltkontraktene bak Yahoos løpende serier (`KC=F` → `KCH27.NYB`)."""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, ConfigDict, Field

MONTH_CODES = "FGHJKMNQUVXZ"
"""Børsenes bokstav for leveringsmåneden, januar til desember."""


class FuturesSpec(BaseModel):
    """Hvilke kontrakter som finnes for ett instrument.

    - `months`: leveringsmånedene som handles aktivt, som bokstaver.
    - `expires_early`: så mange måneder før leveringsmåneden handelen slutter
      (olje og gass). Da er ikke de første kontraktene i lista med.
    - `history_days`: så langt tilbake kontraktens egne timebarer brukes når den
      velges. Lenger tilbake ble den lite handlet, og dagene ser roligere ut enn
      de var.
    """

    root: str
    exchange: str
    months: str = Field(pattern=f"^[{MONTH_CODES}]+$")
    expires_early: int = Field(default=0, ge=0)
    history_days: int = Field(default=90, ge=1)

    model_config = ConfigDict(extra="forbid")

    def candidates(self, today: date, count: int = 3) -> list[str]:
        """Yahoo-tickerne for de neste `count` kontraktene, nærmeste først."""
        first = today.year * 12 + today.month - 1 + self.expires_early
        listed = (m for m in range(first, first + 12 * count) if MONTH_CODES[m % 12] in self.months)
        return [
            f"{self.root}{MONTH_CODES[m % 12]}{m // 12 % 100:02d}.{self.exchange}"
            for m, _ in zip(listed, range(count), strict=False)
        ]
