# pyright: reportArgumentType=false
# pandas-stubs har dårlig dekning av DataFrame(columns=list[str]) +
# http_get_with_retry params-typen aksepterer dict[str, str|int] runtime.

"""UN Comtrade fetcher — månedlig handelsdata via gratis preview-endpoint.

Adresserer USDA PSD årlig-lag-problem (sub-fase 12.11+ punkt 3 / OOS 2023):
USDA FAS PSD oppdaterer sukker-eksport årlig (~oktober), så India-eksport-
forbud Q3 2023 ble ikke fanget før oktober 2024-rapporten. UN Comtrade gir
månedlig data (~2-4 mnd lag) — fanger policy-events kvartal-tidlig.

API: https://comtradeapi.un.org/public/v1/preview/C/M/HS
- C = Commodity, M = Monthly, HS = Harmonized System klassifisering
- Public preview-endpoint krever INGEN nøkkel (~500 records/call gratis tier)
- Maks ÉN periode per kall (innført av UN høsten 2026 — flere perioder gir
  HTTP 400 "Maximum number of periods for preview is 1")
- Rate limit: HTTP 429 ved tette kall ("Try again in N seconds") — vi
  pacer 2.5s mellom kall og venter + prøver på nytt ved 429

Bruk for sukker:
    fetch_india_sugar_exports(from_year=2010) → fundamentals-rader
    series_id="COMTRADE_INDIA_SUGAR_EXPORTS_KG_MONTHLY"
"""

from __future__ import annotations

import logging
import time
from datetime import date
from typing import Any

import pandas as pd

from bedrock.fetch.base import http_get_with_retry

_log = logging.getLogger(__name__)

API_BASE = "https://comtradeapi.un.org/public/v1/preview/C/M/HS"

# Reporter codes (UN M49)
REPORTER_INDIA = 699
REPORTER_BRAZIL = 76
REPORTER_THAILAND = 764

# Sugar HS-codes (alle 1701 underkategorier — raw + refined cane sugar)
SUGAR_HS_CODES = ["170111", "170112", "170113", "170114", "170191", "170199"]

# Flow codes
FLOW_EXPORT = "X"
FLOW_IMPORT = "M"

# Partner code 0 = World aggregate (sum av alle partnere)
PARTNER_WORLD = 0

# Preview-endepunktet struper tette kall med HTTP 429. Antall forsøk og
# ventetid per forsøk før perioden gis opp.
RATE_LIMIT_ATTEMPTS = 3
RATE_LIMIT_WAIT_SEC = 5.0
DEFAULT_PACING_SEC = 2.5


class ComtradeFetchError(RuntimeError):
    """Comtrade API-fetch feilet."""


def fetch_comtrade_period(
    reporter_code: int,
    period: str,
    cmd_codes: list[str],
    flow_code: str = FLOW_EXPORT,
    partner_code: int = PARTNER_WORLD,
    *,
    timeout: float = 30.0,
    rate_limit_wait_sec: float = RATE_LIMIT_WAIT_SEC,
) -> list[dict[str, Any]]:
    """Hent Comtrade-data for én rapporteringsperiode.

    Args:
        reporter_code: M49-kode for rapporterende land (699=India)
        period: én "YYYYMM"-periode (preview tillater kun én per kall)
        cmd_codes: HS-koder å aggregere over (e.g. SUGAR_HS_CODES)
        flow_code: "X"=export, "M"=import
        partner_code: 0=verden (default), eller spesifikk partner

    Returns:
        Liste av rå records fra API. Hver record har felt: refMonth, refYear,
        cmdCode, fobvalue, netWgt, partnerCode, etc.

    Raises:
        ComtradeFetchError ved network/parse-feil.
    """
    cmd_str = ",".join(cmd_codes)
    params: dict[str, str | int] = {
        "reporterCode": reporter_code,
        "period": period,
        "cmdCode": cmd_str,
        "flowCode": flow_code,
        "partnerCode": partner_code,
    }

    response = None
    for attempt in range(1, RATE_LIMIT_ATTEMPTS + 1):
        try:
            response = http_get_with_retry(API_BASE, params=params, timeout=timeout)
        except Exception as exc:
            raise ComtradeFetchError(
                f"comtrade {reporter_code}/{period}: network failure: {exc}"
            ) from exc
        if response.status_code != 429 or attempt == RATE_LIMIT_ATTEMPTS:
            break
        _log.info("comtrade.rate_limited period=%s attempt=%d", period, attempt)
        time.sleep(rate_limit_wait_sec)

    if response is None or response.status_code != 200:
        status = response.status_code if response is not None else "no response"
        body = response.text[:200] if response is not None else ""
        raise ComtradeFetchError(f"comtrade {reporter_code}/{period}: HTTP {status}: {body!r}")

    try:
        payload = response.json()
    except ValueError as exc:
        raise ComtradeFetchError(f"comtrade {reporter_code}/{period}: invalid JSON: {exc}") from exc

    data = payload.get("data", [])
    if not isinstance(data, list):
        raise ComtradeFetchError(f"comtrade {reporter_code}/{period}: 'data' is not a list")

    return data


def fetch_india_sugar_exports(
    from_year: int = 2010,
    to_year: int | None = None,
    pacing_sec: float = DEFAULT_PACING_SEC,
    today: date | None = None,
) -> pd.DataFrame:
    """Hent India sugar månedlig eksport-historikk som fundamentals-DataFrame.

    Returnerer rader for to series_id (begge månedlige, ~10 dager etter månedsslutt
    når UN Comtrade publiserer ~2 mnd lag):
    - COMTRADE_INDIA_SUGAR_EXPORTS_USD_MONTHLY (FOB-verdi i USD)
    - COMTRADE_INDIA_SUGAR_EXPORTS_KG_MONTHLY (netto vekt i kg)

    Aggregert over alle 1701-HS-koder (raw + refined cane sugar).

    Args:
        from_year: tidligste år (default 2010 — Comtrade har data fra 2010+)
        to_year: siste år (default = inneværende år)
        pacing_sec: pause mellom kall (gratis-API-etiquette + rate limit)
        today: overstyr dagens dato (test) — måneder etter denne hoppes over

    Returns:
        DataFrame med (series_id, date, value)-rader. Date er måned-startdato
        (YYYY-MM-01). Tom DataFrame hvis ingen data.

    Raises:
        ComtradeFetchError hvis samtlige periode-kall feilet.
    """
    resolved_today = today or date.today()
    if to_year is None:
        to_year = resolved_today.year

    rows: list[dict[str, Any]] = []
    first = True
    attempted = 0
    failed_total = 0

    for year in range(from_year, to_year + 1):
        # Preview-endepunktet tillater kun én periode per kall — ett kall
        # per måned, sekvensielt. Fremtidige måneder finnes ikke og hoppes over.
        records: list[dict[str, Any]] = []
        failed_months = 0
        for month in range(1, 13):
            if (year, month) > (resolved_today.year, resolved_today.month):
                break
            if not first:
                time.sleep(pacing_sec)
            first = False

            period_str = f"{year}{month:02d}"
            attempted += 1
            try:
                records.extend(
                    fetch_comtrade_period(
                        REPORTER_INDIA,
                        period_str,
                        SUGAR_HS_CODES,
                        FLOW_EXPORT,
                        PARTNER_WORLD,
                    )
                )
            except ComtradeFetchError as exc:
                failed_months += 1
                _log.warning("comtrade.period_failed period=%s error=%s", period_str, exc)

        failed_total += failed_months
        if failed_months:
            _log.warning("comtrade.year_partial year=%s failed_months=%d", year, failed_months)

        # Aggreger per måned (sum over HS-koder)
        monthly_agg: dict[str, dict[str, float]] = {}
        for rec in records:
            period = str(rec.get("period", ""))
            if not period or len(period) != 6:
                continue
            partner = rec.get("partnerCode")
            # Bare verdens-aggregat (partnerCode=0); andre partner-rader er
            # delsum per land
            if partner != PARTNER_WORLD:
                continue

            agg = monthly_agg.setdefault(period, {"usd": 0.0, "kg": 0.0})
            fob = rec.get("fobvalue") or 0.0
            kg = rec.get("netWgt") or 0.0
            try:
                agg["usd"] += float(fob)
                agg["kg"] += float(kg)
            except (TypeError, ValueError):
                continue

        for period, vals in monthly_agg.items():
            yr = int(period[:4])
            mo = int(period[4:6])
            date_str = f"{yr:04d}-{mo:02d}-01"
            rows.append(
                {
                    "series_id": "COMTRADE_INDIA_SUGAR_EXPORTS_USD_MONTHLY",
                    "date": date_str,
                    "value": vals["usd"],
                }
            )
            rows.append(
                {
                    "series_id": "COMTRADE_INDIA_SUGAR_EXPORTS_KG_MONTHLY",
                    "date": date_str,
                    "value": vals["kg"],
                }
            )

        _log.info("comtrade.year_ok year=%s months=%d", year, len(monthly_agg))

    # Hvis hvert eneste kall feilet er det en API-endring/utfall, ikke
    # "ingen nye data" — feil hardt så runneren melder failed (systemd
    # OnFailure-notify) i stedet for "OK → 0 rows".
    if attempted and failed_total == attempted:
        raise ComtradeFetchError(
            f"comtrade: alle {attempted} periode-kall feilet ({from_year}-{to_year})"
        )

    if not rows:
        return pd.DataFrame(columns=["series_id", "date", "value"])

    df = pd.DataFrame(rows)
    df = df.drop_duplicates(subset=["series_id", "date"], keep="last")
    return df.sort_values(["series_id", "date"]).reset_index(drop=True)
