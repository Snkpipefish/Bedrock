"""Data-schemaer for DataStore.

Pydantic-modeller for validering + SQL-tabell-DDL for lagring. Bedrock bruker
SQLite som storage-backend (se ADR-002); DDL-konstantene under brukes av
`DataStore._init_schema()` når SQLite-fila initialiseres.

Fase 2 session 6: `PriceBar` / `prices`-tabell.
Fase 2 session 7: `CotDisaggregatedRow`/`CotLegacyRow` — to separate tabeller
pga ulik kolonnestruktur i CFTC disaggregated (managed money + other +
commercial + non-reportable) vs legacy (non-commercial + commercial +
non-reportable). NULL-sprawl unngås ved å holde dem separate.
Fase 2 session 8: `FredSeriesRow` (fundamentals, én verdi per (series_id, date))
og `WeatherDailyRow` (region × daglig observasjon: tmax/tmin/precip/gdd).
Fase 10 session 57 (ADR-005): `WeatherMonthlyRow` (region × måned, pre-aggregert
fra agri_history) og `AnalogOutcomeRow` (instrument × ref_date × horizon,
forward-return-utfall for K-NN).
Senere sessions: `TradeRow`.
"""

from __future__ import annotations

import re
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

# ---------------------------------------------------------------------------
# PriceBar — én OHLCV-bar for (instrument, tf, ts)
# ---------------------------------------------------------------------------


class PriceBar(BaseModel):
    """Én pris-bar. `close` er påkrevd; OHLV er valgfritt (noen kilder gir
    kun close)."""

    ts: datetime
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float
    volume: float | None = Field(default=None, ge=0.0)

    model_config = ConfigDict(extra="forbid")


TABLE_PRICES = "prices"
"""Tabellnavn i SQLite-db."""

DDL_PRICES = f"""
CREATE TABLE IF NOT EXISTS {TABLE_PRICES} (
    instrument TEXT    NOT NULL,
    tf         TEXT    NOT NULL,
    ts         TEXT    NOT NULL,
    open       REAL,
    high       REAL,
    low        REAL,
    close      REAL    NOT NULL,
    volume     REAL,
    PRIMARY KEY (instrument, tf, ts)
)
"""
"""DDL for prices-tabellen.

- `ts` lagres som ISO-8601 TEXT (SQLite har ikke native timestamp). pandas
  parser til pd.Timestamp ved lesing.
- Primary key (instrument, tf, ts) gir dedupe på nye appends via
  `INSERT OR REPLACE` uten egen index-opprettelse.
"""

TABLE_PRICES_HOURLY = "prices_hourly"
"""Timebarer. Egen tabell, ikke `tf='H1'` i `prices`: ferskhetssjekken leser
`MAX(ts)` over hele `prices`, så ferske timebarer der ville skjult at
hentingen av dagsbarer har stoppet."""

DDL_PRICES_HOURLY = f"""
CREATE TABLE IF NOT EXISTS {TABLE_PRICES_HOURLY} (
    instrument TEXT    NOT NULL,
    contract   TEXT    NOT NULL,
    ts         TEXT    NOT NULL,
    open       REAL,
    high       REAL,
    low        REAL,
    close      REAL    NOT NULL,
    volume     REAL,
    PRIMARY KEY (instrument, contract, ts)
)
"""
"""`contract` er tom for Yahoos løpende serie (`EURUSD=X`, `KC=F`), ellers
enkeltkontrakten (`KCH27.NYB`). `ts` er timens start i UTC, også for timen som
pågår. Neste henting overskriver den med den samme nøkkelen. Én dagsbar per
handelsøkt bygges av disse radene i `bedrock.data.session_store`."""

TABLE_PRICE_CONTRACTS = "price_contracts"
"""Hvilken kontrakt som er mest omsatt nå, per instrument."""

DDL_PRICE_CONTRACTS = f"""
CREATE TABLE IF NOT EXISTS {TABLE_PRICE_CONTRACTS} (
    instrument TEXT PRIMARY KEY,
    contract   TEXT NOT NULL,
    checked_on TEXT NOT NULL
)
"""


# ---------------------------------------------------------------------------
# COT Disaggregated (CFTC, 2010-present)
# ---------------------------------------------------------------------------


class CotDisaggregatedRow(BaseModel):
    """En rad fra CFTCs disaggregated COT-rapport.

    Kolonner følger CFTC-kategorier:
    - `mm_*`: Managed Money (hedge funds, CTA-er)
    - `other_*`: Other Reportable (firma-spekulanter utenfor MM)
    - `comm_*`: Producer/Merchant/Processor/User (commercials)
    - `nonrep_*`: Non-Reportable (små traders)

    `contract` er CFTC's navn (f.eks. "GOLD - COMMODITY EXCHANGE INC."),
    ikke Bedrocks instrument-navn. Mapping skjer i driver-laget.
    """

    report_date: date
    contract: str

    mm_long: int = Field(ge=0)
    mm_short: int = Field(ge=0)
    other_long: int = Field(ge=0)
    other_short: int = Field(ge=0)
    comm_long: int = Field(ge=0)
    comm_short: int = Field(ge=0)
    nonrep_long: int = Field(ge=0)
    nonrep_short: int = Field(ge=0)
    open_interest: int = Field(ge=0)

    # Sub-fase 12.10 Bunke 1 Bug-1: faktisk publikasjons-tidspunkt (CFTC fri
    # 15:30 ET ≈ 21:00 UTC konservativt). Auto-utledes fra report_date i
    # _append_cot via release_calendar hvis ikke gitt.
    released_at: datetime | None = None

    # Sub-fase 12.10 follow-up Spor F5 (2026-05-02): Swap Dealer-positioning
    # + concentration-of-largest-N-traders. Optional med default None for
    # backwards-compat (rader fra før F5 har NULL i disse).
    swap_long: int | None = Field(default=None, ge=0)
    swap_short: int | None = Field(default=None, ge=0)
    conc_net_top4: float | None = Field(default=None)  # % av OI, kan være neg
    conc_net_top8: float | None = Field(default=None)

    model_config = ConfigDict(extra="forbid")


TABLE_COT_DISAGGREGATED = "cot_disaggregated"

DDL_COT_DISAGGREGATED = f"""
CREATE TABLE IF NOT EXISTS {TABLE_COT_DISAGGREGATED} (
    report_date    TEXT    NOT NULL,
    contract       TEXT    NOT NULL,
    mm_long        INTEGER NOT NULL,
    mm_short       INTEGER NOT NULL,
    other_long     INTEGER NOT NULL,
    other_short    INTEGER NOT NULL,
    comm_long      INTEGER NOT NULL,
    comm_short     INTEGER NOT NULL,
    nonrep_long    INTEGER NOT NULL,
    nonrep_short   INTEGER NOT NULL,
    open_interest  INTEGER NOT NULL,
    released_at    TEXT,
    PRIMARY KEY (report_date, contract)
)
"""
"""DDL for cot_disaggregated-tabellen.

- `report_date` lagres som ISO YYYY-MM-DD TEXT.
- `released_at` (sub-fase 12.10 Bunke 1 Bug-1) lagres som ISO timestamp
  TEXT (UTC, naive) — backfylles via migrasjon i `_init_schema`.
- Primary key (report_date, contract) gir dedupe ved re-runs av fetch.
"""


# ---------------------------------------------------------------------------
# COT Legacy (CFTC, 2006-present)
# ---------------------------------------------------------------------------


class CotLegacyRow(BaseModel):
    """En rad fra CFTCs legacy COT-rapport (com/noncom/nonrep-oppdeling).

    Kolonner:
    - `noncomm_*`: Non-Commercial (store spekulanter, inkl. hedge funds)
    - `comm_*`: Commercial (producers/merchants)
    - `nonrep_*`: Non-Reportable

    Brukes for kontrakter CFTC ikke har disaggregated-versjon for, og for
    historikk før 2010.
    """

    report_date: date
    contract: str

    noncomm_long: int = Field(ge=0)
    noncomm_short: int = Field(ge=0)
    comm_long: int = Field(ge=0)
    comm_short: int = Field(ge=0)
    nonrep_long: int = Field(ge=0)
    nonrep_short: int = Field(ge=0)
    open_interest: int = Field(ge=0)

    released_at: datetime | None = None

    model_config = ConfigDict(extra="forbid")


TABLE_COT_LEGACY = "cot_legacy"

DDL_COT_LEGACY = f"""
CREATE TABLE IF NOT EXISTS {TABLE_COT_LEGACY} (
    report_date    TEXT    NOT NULL,
    contract       TEXT    NOT NULL,
    noncomm_long   INTEGER NOT NULL,
    noncomm_short  INTEGER NOT NULL,
    comm_long      INTEGER NOT NULL,
    comm_short     INTEGER NOT NULL,
    nonrep_long    INTEGER NOT NULL,
    nonrep_short   INTEGER NOT NULL,
    open_interest  INTEGER NOT NULL,
    released_at    TEXT,
    PRIMARY KEY (report_date, contract)
)
"""


# ---------------------------------------------------------------------------
# Konstanter / oppslag
# ---------------------------------------------------------------------------

CotReportType = str  # Literal["disaggregated", "legacy"] — definert i store.py

COT_DISAGGREGATED_COLS: tuple[str, ...] = (
    "report_date",
    "contract",
    "mm_long",
    "mm_short",
    "other_long",
    "other_short",
    "comm_long",
    "comm_short",
    "nonrep_long",
    "nonrep_short",
    "open_interest",
    "released_at",
)
"""Forventet kolonne-rekkefølge for append_cot_disaggregated.

`released_at` (12.10 Bunke 1 Bug-1) auto-utledes i `_append_cot` hvis
ikke gitt — callere trenger ikke endre seg.
"""

COT_DISAGGREGATED_EXTENDED_COLS: tuple[str, ...] = (
    "swap_long",
    "swap_short",
    "conc_net_top4",
    "conc_net_top8",
)
"""Sub-fase 12.10 follow-up Spor F5 (2026-05-02): valgfrie kolonner som
populeres når fetcheren returnerer dem. ``append_cot_disaggregated``
oppdaterer disse i en separat UPDATE-pass etter hovedinsert hvis df
inneholder dem. Backwards-compat: gamle rader har NULL.
"""

COT_LEGACY_COLS: tuple[str, ...] = (
    "report_date",
    "contract",
    "noncomm_long",
    "noncomm_short",
    "comm_long",
    "comm_short",
    "nonrep_long",
    "nonrep_short",
    "open_interest",
    "released_at",
)
"""Forventet kolonne-rekkefølge for append_cot_legacy."""


# ---------------------------------------------------------------------------
# COT TFF — Traders in Financial Futures (CFTC, juni 2006-present)
# ---------------------------------------------------------------------------
# D1 A4 (sub-fase 12.7, session 128). TFF-rapporten dekker FINANSIELLE
# futures (S&P 500, Treasury, Eurodollar, DXY, FX-cross) og deler
# trader-typene som er relevante for institutional positioning:
#   - Dealer/Intermediary: market-makers, prime brokers
#   - Asset Manager/Institutional: pension funds, insurance, real money
#   - Leveraged Funds: hedge funds, CTAs (primær spec-mål)
#   - Other Reportables: ikke-klassifiserte stor-tradere
#   - Non-Reportable: små tradere
# Per V4-funn (smoke-test): historikk fra juni 2006 (ekte data, ikke
# backfilled). Bedre enn spec-forventet 2010+.


class CotTffRow(BaseModel):
    """En rad fra CFTCs Traders in Financial Futures (TFF) rapport.

    Kolonner:
    - `dealer_*`: Dealer/Intermediary (market-makers, prime brokers)
    - `asset_mgr_*`: Asset Manager/Institutional (real money)
    - `lev_funds_*`: Leveraged Funds (hedge funds, CTAs — primær spec-mål)
    - `other_long`/`other_short`: Other Reportables
    - `nonrep_long`/`nonrep_short`: Non-Reportable

    `_spread`-felter (markedsneutrale spreader) lagres ikke — vi bruker
    kun net-positioning (long − short) per ADR-005-konvensjon.
    """

    report_date: date
    contract: str

    dealer_long: int = Field(ge=0)
    dealer_short: int = Field(ge=0)
    asset_mgr_long: int = Field(ge=0)
    asset_mgr_short: int = Field(ge=0)
    lev_funds_long: int = Field(ge=0)
    lev_funds_short: int = Field(ge=0)
    other_long: int = Field(ge=0)
    other_short: int = Field(ge=0)
    nonrep_long: int = Field(ge=0)
    nonrep_short: int = Field(ge=0)
    open_interest: int = Field(ge=0)

    released_at: datetime | None = None

    model_config = ConfigDict(extra="forbid")


TABLE_COT_TFF = "cot_tff"

DDL_COT_TFF = f"""
CREATE TABLE IF NOT EXISTS {TABLE_COT_TFF} (
    report_date     TEXT    NOT NULL,
    contract        TEXT    NOT NULL,
    dealer_long     INTEGER NOT NULL,
    dealer_short    INTEGER NOT NULL,
    asset_mgr_long  INTEGER NOT NULL,
    asset_mgr_short INTEGER NOT NULL,
    lev_funds_long  INTEGER NOT NULL,
    lev_funds_short INTEGER NOT NULL,
    other_long      INTEGER NOT NULL,
    other_short     INTEGER NOT NULL,
    nonrep_long     INTEGER NOT NULL,
    nonrep_short    INTEGER NOT NULL,
    open_interest   INTEGER NOT NULL,
    released_at     TEXT,
    PRIMARY KEY (report_date, contract)
)
"""


COT_TFF_COLS: tuple[str, ...] = (
    "report_date",
    "contract",
    "dealer_long",
    "dealer_short",
    "asset_mgr_long",
    "asset_mgr_short",
    "lev_funds_long",
    "lev_funds_short",
    "other_long",
    "other_short",
    "nonrep_long",
    "nonrep_short",
    "open_interest",
    "released_at",
)
"""Forventet kolonne-rekkefølge for append_cot_tff."""


# ---------------------------------------------------------------------------
# Fundamentals (FRED-stil: series_id × date × value)
# ---------------------------------------------------------------------------


class FredSeriesRow(BaseModel):
    """En observasjon i en FRED-serie.

    `series_id` er FRED's kode (f.eks. "DGS10" for 10Y treasury yield,
    "DXY" for dollar-indeks). `value` kan være None — FRED rapporterer
    ofte manglende observasjoner (helgedager, ikke-rapporterte perioder).
    """

    series_id: str
    date: date
    value: float | None = None

    model_config = ConfigDict(extra="forbid")


TABLE_FUNDAMENTALS = "fundamentals"

DDL_FUNDAMENTALS = f"""
CREATE TABLE IF NOT EXISTS {TABLE_FUNDAMENTALS} (
    series_id  TEXT NOT NULL,
    date       TEXT NOT NULL,
    value      REAL,
    PRIMARY KEY (series_id, date)
)
"""
"""DDL for fundamentals-tabellen.

`value` er NULL-able (FRED-serier har ofte missing observations).
`date` lagres som ISO YYYY-MM-DD TEXT; parses til pd.Timestamp ved lesing.
PK (series_id, date) gir dedupe.
"""

FUNDAMENTALS_COLS: tuple[str, ...] = ("series_id", "date", "value")


# ---------------------------------------------------------------------------
# Weather (daglige observasjoner per region)
# ---------------------------------------------------------------------------


class WeatherDailyRow(BaseModel):
    """Daglig vær-observasjon per region.

    `region` er et logisk navn (f.eks. "us_cornbelt", "brazil_mato_grosso")
    — ikke en GPS-koordinat. Aggregering fra rådata til region-nivå gjøres
    i fetch-laget, ikke her.

    Alle målinger er valgfrie; noen kilder rapporterer bare tmax/tmin, andre
    også nedbør og GDD (growing-degree-days).
    """

    region: str
    date: date
    tmax: float | None = None  # °C
    tmin: float | None = None  # °C
    precip: float | None = Field(default=None, ge=0.0)  # mm
    gdd: float | None = Field(default=None, ge=0.0)  # growing-degree-days

    model_config = ConfigDict(extra="forbid")


TABLE_WEATHER = "weather"

DDL_WEATHER = f"""
CREATE TABLE IF NOT EXISTS {TABLE_WEATHER} (
    region  TEXT NOT NULL,
    date    TEXT NOT NULL,
    tmax    REAL,
    tmin    REAL,
    precip  REAL,
    gdd     REAL,
    PRIMARY KEY (region, date)
)
"""

WEATHER_COLS: tuple[str, ...] = ("region", "date", "tmax", "tmin", "precip", "gdd")


# ---------------------------------------------------------------------------
# WeatherMonthlyRow — pre-aggregert månedlig vær per region (ADR-005)
# ---------------------------------------------------------------------------


_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
"""Validerer 'YYYY-MM'-format (ikke 'YYYY-1' eller '2026-13')."""


class WeatherMonthlyRow(BaseModel):
    """Månedlig vær-aggregat per region. Pre-beregnede verdier (hot_days,
    water_bal etc.) som ikke kan utledes fra `WeatherDailyRow` alene uten
    ekstra parametre. Migreres fra `~/cot-explorer/data/agri_history/`
    i Fase 10 session 58.

    `month` er 'YYYY-MM' (ISO month, ikke datetime). Alle målinger er
    valgfrie — kilder kan rapportere ulikt subset.
    """

    region: str
    month: str
    temp_mean: float | None = None  # °C
    temp_max: float | None = None  # °C
    precip_mm: float | None = Field(default=None, ge=0.0)
    et0_mm: float | None = Field(default=None, ge=0.0)
    hot_days: int | None = Field(default=None, ge=0)
    dry_days: int | None = Field(default=None, ge=0)
    wet_days: int | None = Field(default=None, ge=0)
    water_bal: float | None = None  # nedbør - et0 (kan være negativ)

    model_config = ConfigDict(extra="forbid")

    @field_validator("month")
    @classmethod
    def _check_month(cls, v: str) -> str:
        if not _MONTH_RE.match(v):
            raise ValueError(f"month must be 'YYYY-MM', got: {v!r}")
        return v


TABLE_WEATHER_MONTHLY = "weather_monthly"

DDL_WEATHER_MONTHLY = f"""
CREATE TABLE IF NOT EXISTS {TABLE_WEATHER_MONTHLY} (
    region    TEXT NOT NULL,
    month     TEXT NOT NULL,
    temp_mean REAL,
    temp_max  REAL,
    precip_mm REAL,
    et0_mm    REAL,
    hot_days  INTEGER,
    dry_days  INTEGER,
    wet_days  INTEGER,
    water_bal REAL,
    PRIMARY KEY (region, month)
)
"""

WEATHER_MONTHLY_COLS: tuple[str, ...] = (
    "region",
    "month",
    "temp_mean",
    "temp_max",
    "precip_mm",
    "et0_mm",
    "hot_days",
    "dry_days",
    "wet_days",
    "water_bal",
)


# ---------------------------------------------------------------------------
# AnalogOutcomeRow — pre-beregnede forward returns for K-NN (ADR-005)
# ---------------------------------------------------------------------------


class AnalogOutcomeRow(BaseModel):
    """Pre-beregnet forward-utfall for én historisk ref-dato.

    Lagrer rå return (i %, ikke binær hit). Hit-terskel er driver-config
    og anvendes on-the-fly — slik at vi kan justere terskel uten å re-
    backfille tabellen.

    `max_drawdown_pct` er valgfri i skjemaet (NULL hvis beregneren ikke
    kjørte med high-resolution-data), men inkluderes by default per
    ADR-005 — pre-beregning er gratis i samme pass som forward_return.
    """

    instrument: str
    ref_date: date
    horizon_days: int = Field(gt=0)
    forward_return_pct: float
    max_drawdown_pct: float | None = None

    model_config = ConfigDict(extra="forbid")


TABLE_ANALOG_OUTCOMES = "analog_outcomes"

DDL_ANALOG_OUTCOMES = f"""
CREATE TABLE IF NOT EXISTS {TABLE_ANALOG_OUTCOMES} (
    instrument         TEXT    NOT NULL,
    ref_date           TEXT    NOT NULL,
    horizon_days       INTEGER NOT NULL,
    forward_return_pct REAL    NOT NULL,
    max_drawdown_pct   REAL,
    PRIMARY KEY (instrument, ref_date, horizon_days)
)
"""

ANALOG_OUTCOMES_COLS: tuple[str, ...] = (
    "instrument",
    "ref_date",
    "horizon_days",
    "forward_return_pct",
    "max_drawdown_pct",
)


# ---------------------------------------------------------------------------
# PLAN § 7.3 datakilder (session 83+)
# ---------------------------------------------------------------------------

# USDA NASS Crop Progress — ukentlige %-verdier for planted/silking/harvested
# per crop og state. Auto-fetcher krever NASS QuickStats API-key
# (BEDROCK_NASS_API_KEY). Manuell CSV-fallback i data/manual/crop_progress.csv.
TABLE_CROP_PROGRESS = "crop_progress"

DDL_CROP_PROGRESS = f"""
CREATE TABLE IF NOT EXISTS {TABLE_CROP_PROGRESS} (
    week_ending  TEXT    NOT NULL,    -- ISO date (søndag som regel)
    commodity    TEXT    NOT NULL,    -- "CORN", "SOYBEANS", "COTTON", "WHEAT"
    state        TEXT    NOT NULL,    -- "US TOTAL" eller state-kode
    metric       TEXT    NOT NULL,    -- "PLANTED", "SILKING", "HARVESTED", "GOOD_EXCELLENT"
    value_pct    REAL    NOT NULL,    -- 0..100
    PRIMARY KEY (week_ending, commodity, state, metric)
)
"""

CROP_PROGRESS_COLS: tuple[str, ...] = (
    "week_ending",
    "commodity",
    "state",
    "metric",
    "value_pct",
)


# ---------------------------------------------------------------------------
# USDA NASS Yield Survey (sub-fase 12.10 follow-up Spor D, session 137)
# ---------------------------------------------------------------------------
# NASS Crop Production Yield Survey: én årlig YEAR-final + 4 monthly forecasts
# (AUG/SEP/OCT/NOV) per commodity. BU/ACRE for grains, LB/ACRE for cotton.
# Brukes av nass_yield_*_yoy-drivere for YoY-vekst-signal: lavere yield i
# inneværende år = bull (mindre supply enn ifjor).
#
# Auto-fetcher: NASS QuickStats API. Samme key som crop_progress
# (BEDROCK_NASS_API_KEY). PK på (commodity, year, reference_period) — 5
# rader per commodity-year (én YEAR + 4 forecasts).
TABLE_NASS_YIELD = "nass_yield"

DDL_NASS_YIELD = f"""
CREATE TABLE IF NOT EXISTS {TABLE_NASS_YIELD} (
    commodity         TEXT    NOT NULL,    -- CORN, SOYBEANS, WHEAT, COTTON
    year              INTEGER NOT NULL,    -- crop-year
    reference_period  TEXT    NOT NULL,    -- "YEAR", "YEAR - AUG FORECAST", etc.
    yield_value       REAL,                -- BU/ACRE eller LB/ACRE
    yield_units       TEXT,                -- "BU / ACRE" eller "LB / ACRE"
    util_practice     TEXT,                -- "GRAIN", "ALL UTILIZATION PRACTICES" etc.
    load_time         TEXT,                -- NASS release-timestamp (look-ahead-anker)
    PRIMARY KEY (commodity, year, reference_period)
)
"""

NASS_YIELD_COLS: tuple[str, ...] = (
    "commodity",
    "year",
    "reference_period",
    "yield_value",
    "yield_units",
    "util_practice",
    "load_time",
)


class NassYieldRow(BaseModel):
    """Én NASS yield-survey-rad. ``reference_period`` skiller YEAR-final
    fra månedlige forecasts."""

    commodity: str = Field(min_length=2)
    year: int = Field(ge=1900, le=2100)
    reference_period: str = Field(min_length=1)
    yield_value: float | None = None
    yield_units: str | None = None
    util_practice: str | None = None
    load_time: datetime | None = None

    model_config = ConfigDict(extra="forbid")

    @field_validator("commodity")
    @classmethod
    def _normalize_commodity(cls, v: str) -> str:
        return v.upper().strip()


# ---------------------------------------------------------------------------
# USDA NASS Grain Stocks (sub-fase 12.10 follow-up Spor D, session 137)
# ---------------------------------------------------------------------------
# Quarterly stocks-snapshot (Mar 1 / Jun 1 / Sep 1 / Dec 1). Tre kategorier
# per quarter: TOTAL, ON FARM, OFF FARM (parsed fra short_desc). BU.
# Brukes av nass_grain_stocks_quarterly-driver: høyere stocks YoY = bear,
# lavere stocks YoY = bull.
TABLE_NASS_GRAIN_STOCKS = "nass_grain_stocks"

DDL_NASS_GRAIN_STOCKS = f"""
CREATE TABLE IF NOT EXISTS {TABLE_NASS_GRAIN_STOCKS} (
    commodity         TEXT    NOT NULL,    -- CORN, SOYBEANS, WHEAT
    year              INTEGER NOT NULL,
    reference_period  TEXT    NOT NULL,    -- "FIRST OF MAR/JUN/SEP/DEC"
    category          TEXT    NOT NULL,    -- "TOTAL", "ON FARM", "OFF FARM"
    stocks_bu         REAL,                -- bushels
    load_time         TEXT,                -- NASS release-timestamp
    PRIMARY KEY (commodity, year, reference_period, category)
)
"""

NASS_GRAIN_STOCKS_COLS: tuple[str, ...] = (
    "commodity",
    "year",
    "reference_period",
    "category",
    "stocks_bu",
    "load_time",
)


class NassGrainStocksRow(BaseModel):
    """Én NASS grain-stocks-rad. PK inkluderer ``category`` for å tillate
    parallelle ON/OFF/TOTAL-rader per kvartal."""

    commodity: str = Field(min_length=2)
    year: int = Field(ge=1900, le=2100)
    reference_period: str = Field(min_length=1)
    category: str = Field(min_length=1)
    stocks_bu: float | None = None
    load_time: datetime | None = None

    model_config = ConfigDict(extra="forbid")

    @field_validator("commodity")
    @classmethod
    def _normalize_commodity(cls, v: str) -> str:
        return v.upper().strip()

    @field_validator("category")
    @classmethod
    def _normalize_category(cls, v: str) -> str:
        return v.upper().strip()


# WASDE — månedlige USDA estimater (ending stocks, yield, S2U).
# Auto-fetcher leser fra USDA's konsoliderte CSV (URL i fetcher).
# Manuell CSV-fallback i data/manual/wasde.csv.
TABLE_WASDE = "wasde"

DDL_WASDE = f"""
CREATE TABLE IF NOT EXISTS {TABLE_WASDE} (
    report_date   TEXT    NOT NULL,    -- WASDE rapport-dato (publication date)
    marketing_year TEXT   NOT NULL,    -- "2025/26", "2024/25"
    region        TEXT    NOT NULL,    -- "US", "WORLD"
    commodity     TEXT    NOT NULL,    -- "CORN", "WHEAT", "SOYBEANS", "COTTON", "SUGAR"
    metric        TEXT    NOT NULL,    -- "ENDING_STOCKS", "PRODUCTION", "YIELD", "S2U"
    value         REAL    NOT NULL,    -- enhet varierer per metric (mill bu, %, bu/acre)
    unit          TEXT    NOT NULL,    -- "MIL_BU", "PCT", "BU_ACRE", "MIL_TONS"
    PRIMARY KEY (report_date, marketing_year, region, commodity, metric)
)
"""

WASDE_COLS: tuple[str, ...] = (
    "report_date",
    "marketing_year",
    "region",
    "commodity",
    "metric",
    "value",
    "unit",
)


# Eksport-policy events — manuell kuratert kalender for India/Indonesia/
# Ivory Coast og andre jurisdikasjoner som påvirker globale agri-priser
# via eksport-restriksjoner, kvoter, eller forbud.
# Ren manuell CSV — data/manual/export_events.csv.
TABLE_EXPORT_EVENTS = "export_events"

DDL_EXPORT_EVENTS = f"""
CREATE TABLE IF NOT EXISTS {TABLE_EXPORT_EVENTS} (
    event_date   TEXT    NOT NULL,    -- ISO date for hendelsen
    country      TEXT    NOT NULL,    -- "INDIA", "INDONESIA", "IVORY COAST"
    commodity    TEXT    NOT NULL,    -- "RICE", "PALM OIL", "COCOA", "SUGAR" etc
    event_type   TEXT    NOT NULL,    -- "EXPORT_BAN", "QUOTA", "TARIFF", "SUBSIDY_REMOVED"
    severity     INTEGER NOT NULL,    -- 1-5: 1=mild, 5=major-shock
    bull_bear    TEXT    NOT NULL,    -- "BULL", "BEAR" (for commodity-prisen)
    description  TEXT,
    source_url   TEXT,
    PRIMARY KEY (event_date, country, commodity, event_type)
)
"""

EXPORT_EVENTS_COLS: tuple[str, ...] = (
    "event_date",
    "country",
    "commodity",
    "event_type",
    "severity",
    "bull_bear",
    "description",
    "source_url",
)


# Disease/pest-varsler — coffee rust, wheat stripe rust, locust outbreaks etc.
# Manuell CSV-driven (eksterne services som PestMon/CABI er paid).
# data/manual/disease_alerts.csv.
TABLE_DISEASE_ALERTS = "disease_alerts"

DDL_DISEASE_ALERTS = f"""
CREATE TABLE IF NOT EXISTS {TABLE_DISEASE_ALERTS} (
    alert_date   TEXT    NOT NULL,
    region       TEXT    NOT NULL,    -- "BRAZIL", "VIETNAM", "AUSTRALIA" etc
    commodity    TEXT    NOT NULL,
    pathogen     TEXT    NOT NULL,    -- "COFFEE_RUST", "STRIPE_RUST", "LOCUST"
    severity     INTEGER NOT NULL,    -- 1-5
    yield_impact_pct REAL,            -- estimert yield-tap (kan være null)
    description  TEXT,
    source_url   TEXT,
    PRIMARY KEY (alert_date, region, commodity, pathogen)
)
"""

DISEASE_ALERTS_COLS: tuple[str, ...] = (
    "alert_date",
    "region",
    "commodity",
    "pathogen",
    "severity",
    "yield_impact_pct",
    "description",
    "source_url",
)


# Sub-fase 12.5+ session 113: gammel `bdi`-tabell konsolideres inn i
# `shipping_indices` (Baltic-suite long-format). DDL_BDI/BDI_COLS er
# fjernet; TABLE_BDI beholdes kun som referanse-konstant for
# `DataStore._migrate_bdi_to_shipping_indices` som drop-er den gamle
# tabellen om den finnes på disk.
TABLE_BDI = "bdi"


# IGC (International Grains Council) — månedlig Grain Market Report
# med globalt totaltilbud/etterspørsel (production, trade, ending stocks)
# for korn (wheat, maize, rice). Paid PDF-subscription primært;
# manuell CSV-løsning her.
TABLE_IGC = "igc"

DDL_IGC = f"""
CREATE TABLE IF NOT EXISTS {TABLE_IGC} (
    report_date    TEXT    NOT NULL,    -- IGC report publication date
    marketing_year TEXT    NOT NULL,    -- "2025/26"
    grain          TEXT    NOT NULL,    -- "WHEAT", "MAIZE", "RICE", "TOTAL_GRAINS"
    metric         TEXT    NOT NULL,    -- "PRODUCTION", "CONSUMPTION", "ENDING_STOCKS", "TRADE"
    value_mil_tons REAL    NOT NULL,    -- IGC bruker millioner tonn
    PRIMARY KEY (report_date, marketing_year, grain, metric)
)
"""

IGC_COLS: tuple[str, ...] = (
    "report_date",
    "marketing_year",
    "grain",
    "metric",
    "value_mil_tons",
)


# Økonomisk kalender (Forex Factory via faireconomy.media JSON).
# Sub-fase 12.5+ session 105 (ADR-007/008) — første cot-explorer-port.
# Lagrer scheduled high/medium-impact events fra Fed/ECB/BoE/BoJ/RBA/RBNZ
# m.fl. Brukes av `event_distance`-driveren i risk-/cross-familier på
# alle 22 instrumenter.
TABLE_ECON_EVENTS = "econ_events"

DDL_ECON_EVENTS = f"""
CREATE TABLE IF NOT EXISTS {TABLE_ECON_EVENTS} (
    event_ts     TEXT    NOT NULL,    -- ISO-8601 UTC timestamp
    country      TEXT    NOT NULL,    -- "USD", "EUR", "GBP", "JPY", "AUD", "NZD", "CAD", "CHF"
    title        TEXT    NOT NULL,    -- f.eks. "FOMC Statement", "CPI m/m"
    impact       TEXT    NOT NULL,    -- "High", "Medium", "Low"
    forecast     TEXT,                -- analytiker-forventning (kan være tom)
    previous     TEXT,                -- forrige rapportverdi (kan være tom)
    actual       TEXT,                -- actual fra cross-source (FRED, sub-fase 12.10 Spor B)
    fetched_at   TEXT    NOT NULL,    -- når raden ble hentet (ISO UTC)
    PRIMARY KEY (event_ts, country, title)
)
"""

ECON_EVENTS_COLS: tuple[str, ...] = (
    "event_ts",
    "country",
    "title",
    "impact",
    "forecast",
    "previous",
    "actual",
    "fetched_at",
)


class EconomicEvent(BaseModel):
    """Én rad i econ_events-tabellen.

    `event_ts` er event-tidspunkt i UTC. `fetched_at` er når raden ble
    hentet (sub-fase 12.5+ session 105). PK på (event_ts, country, title)
    er rimelig unik for kalender-events.
    """

    event_ts: datetime
    country: str = Field(min_length=2, max_length=4)
    title: str = Field(min_length=1)
    impact: str
    forecast: str | None = None
    previous: str | None = None
    actual: str | None = None
    fetched_at: datetime

    model_config = ConfigDict(extra="forbid")

    @field_validator("impact")
    @classmethod
    def _impact_valid(cls, v: str) -> str:
        if v not in {"High", "Medium", "Low"}:
            raise ValueError(f"impact must be High/Medium/Low, got {v!r}")
        return v


# ---------------------------------------------------------------------------
# ICE Futures Europe COT (sub-fase 12.5+ session 106)
# ---------------------------------------------------------------------------
# Parallell-tabell til `cot_disaggregated` for ICE-listede kontrakter
# (Brent Crude, Low Sulphur Gasoil, TTF Natural Gas). ICE publiserer
# fredag 18:30 London = 19:30 Oslo for tirsdag-posisjoner.
#
# ICE-rapporten leveres i CFTC disaggregated-format (samme kolonnenavn:
# M_Money_Positions_Long_All, Other_Reportable, PMPU, NonReportable),
# slik at schema-strukturen mirrorer cot_disaggregated. MiFID II-mapping
# (info; ikke separate kolonner):
# - mm_long/short      ≈ Investment Funds (Managed Money)
# - other_long/short   ≈ Investment Firms / andre Other Reportable
# - comm_long/short    ≈ Commercial Undertakings (PMPU)
# - nonrep_long/short  ≈ Non-Reportable
#
# Egen tabell (ikke gjenbruk cot_disaggregated) fordi:
# 1. Datakilde og provenance er forskjellig (ICE vs CFTC).
# 2. Contract-strenger er forskjellige (f.eks. "ice brent crude" vs
#    "BRENT LAST DAY - NEW YORK MERCANTILE EXCHANGE").
# 3. Driver-laget kan velge kilde uten å filtrere.

TABLE_COT_ICE = "cot_ice"

DDL_COT_ICE = f"""
CREATE TABLE IF NOT EXISTS {TABLE_COT_ICE} (
    report_date    TEXT    NOT NULL,
    contract       TEXT    NOT NULL,
    mm_long        INTEGER NOT NULL,
    mm_short       INTEGER NOT NULL,
    other_long     INTEGER NOT NULL,
    other_short    INTEGER NOT NULL,
    comm_long      INTEGER NOT NULL,
    comm_short     INTEGER NOT NULL,
    nonrep_long    INTEGER NOT NULL,
    nonrep_short   INTEGER NOT NULL,
    open_interest  INTEGER NOT NULL,
    released_at    TEXT,
    PRIMARY KEY (report_date, contract)
)
"""

COT_ICE_COLS: tuple[str, ...] = (
    "report_date",
    "contract",
    "mm_long",
    "mm_short",
    "other_long",
    "other_short",
    "comm_long",
    "comm_short",
    "nonrep_long",
    "nonrep_short",
    "open_interest",
    "released_at",
)


class CotIceRow(BaseModel):
    """En rad fra ICE Futures Europe COT-rapport.

    Schema mirrorer ``CotDisaggregatedRow`` (samme CFTC-disaggregated-
    format). MiFID II-kategorier mappes via dokumentasjon, ikke via
    separate kolonner — se modul-docstring for cot_ice-tabellen.

    `contract` er ICE-canonical (f.eks. ``"ice brent crude"``,
    ``"ice gasoil"``, ``"ice ttf gas"``), ikke Bedrocks instrument-id.
    Mapping skjer i driver-laget.
    """

    report_date: date
    contract: str

    mm_long: int = Field(ge=0)
    mm_short: int = Field(ge=0)
    other_long: int = Field(ge=0)
    other_short: int = Field(ge=0)
    comm_long: int = Field(ge=0)
    comm_short: int = Field(ge=0)
    nonrep_long: int = Field(ge=0)
    nonrep_short: int = Field(ge=0)
    open_interest: int = Field(ge=0)

    released_at: datetime | None = None

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# EIA Open Data — petroleum + natural gas weekly inventories
# (sub-fase 12.5+ session 107)
# ---------------------------------------------------------------------------
# US energy department's open data API v2 dekker bl.a.:
# - Weekly petroleum stocks (US Crude Oil, Gasoline, Distillate, etc.)
# - Weekly natural gas storage (Lower 48, regions)
#
# Skjema: én rad per (series_id, date). EIA series_ids er stabile
# identifikatorer (f.eks. WCESTUS1 = US Ending Stocks excl. SPR Crude).
# `units` lagres for å fange fysisk dimensjon — pil bekreftet at
# samme series alltid gir samme units, men vi lagrer per rad for å
# tåle EIA-omklassifisering uten data-tap.
#
# Bruk: `eia_stock_change`-driver i macro-familien for energy-instrumenter
# (CrudeOil, Brent, NaturalGas) som co-driver til prising-baserte signaler.

TABLE_EIA_INVENTORY = "eia_inventory"

DDL_EIA_INVENTORY = f"""
CREATE TABLE IF NOT EXISTS {TABLE_EIA_INVENTORY} (
    series_id  TEXT    NOT NULL,    -- f.eks. "WCESTUS1"
    date       TEXT    NOT NULL,    -- ISO YYYY-MM-DD (week-ending)
    value      REAL    NOT NULL,    -- numerisk verdi
    units      TEXT,                -- f.eks. "MBBL", "BCF"
    PRIMARY KEY (series_id, date)
)
"""

EIA_INVENTORY_COLS: tuple[str, ...] = (
    "series_id",
    "date",
    "value",
    "units",
)


class EiaInventoryRow(BaseModel):
    """En rad fra EIA Open Data v2 weekly-inventory-serie.

    `series_id` er EIA-canonical (f.eks. ``"WCESTUS1"`` for US Crude Oil
    Stocks excl. SPR). `date` er week-ending date (typisk fredag for
    petroleum, fredag for natural gas storage). `value` er numerisk;
    `units` er fysisk dimensjon (``"MBBL"``, ``"BCF"``, etc.).
    """

    series_id: str = Field(min_length=1)
    date: date
    value: float
    units: str | None = None

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# COMEX warehouse inventories (sub-fase 12.5+ session 108)
# ---------------------------------------------------------------------------
# CME Group's COMEX-divisjon publiserer daglige stats over warehouse-
# inventories for gull (XAU), sølv (XAG) og kobber (HG). Tre verdier:
# - registered  — fysisk metall klart for delivery mot futures-shorts
# - eligible    — metall i godkjente warehouses men ikke "warranted"
#                 til registered-status; krever owner-deklarasjon
# - total       — total stocks i warehouse-systemet (NB: ikke alltid =
#                 registered + eligible; varierer per kilde)
#
# Stress-tolkning: lav `registered/total`-coverage = supply tight
# (mer eligible som ikke er klar til delivery) = bullish for prising.
# `comex_stress`-driver leser denne tabellen.
#
# Schema: én rad per (metal, date). Kobber kan ha registered=total
# fordi CME har fjernet reg/elig-skillet for HG (cot-explorer-presedens).

TABLE_COMEX_INVENTORY = "comex_inventory"

DDL_COMEX_INVENTORY = f"""
CREATE TABLE IF NOT EXISTS {TABLE_COMEX_INVENTORY} (
    metal      TEXT    NOT NULL,    -- "gold", "silver", "copper"
    date       TEXT    NOT NULL,    -- ISO YYYY-MM-DD
    registered REAL    NOT NULL,    -- registered oz/short tons
    eligible   REAL    NOT NULL,    -- eligible oz/short tons (0 hvis copper)
    total      REAL    NOT NULL,    -- total stocks (kan != registered+eligible)
    units      TEXT,                -- "oz" eller "st"
    PRIMARY KEY (metal, date)
)
"""

COMEX_INVENTORY_COLS: tuple[str, ...] = (
    "metal",
    "date",
    "registered",
    "eligible",
    "total",
    "units",
)


class ComexInventoryRow(BaseModel):
    """En rad fra COMEX warehouse inventory-rapport.

    `metal` er bedrock-canonical (``"gold"``, ``"silver"``, ``"copper"``);
    mapping til instrument-id (Gold/Silver/Copper) er driver-laget. `date`
    er observation date (typisk forrige børsdag, COMEX rapporterer T-1).

    For kobber kan `eligible=0` og `total=registered` fordi CME har
    fjernet reg/elig-skillet for HG-kontrakten (cot-explorer-presedens).
    """

    metal: str = Field(min_length=1)
    date: date
    registered: float = Field(ge=0)
    eligible: float = Field(ge=0)
    total: float = Field(ge=0)
    units: str | None = None

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Seismic events — USGS earthquake feed (sub-fase 12.5+ session 109)
# ---------------------------------------------------------------------------
# US Geological Survey publiserer åpen GeoJSON-feed med jordskjelv. Vi
# følger M >= 4.5 siste 7 dager og filtrerer på 10 mining-regions for å
# fange supply-disruption-risk for metals-instrumenter (Gold/Silver/
# Copper/Platinum).
#
# Schema: én rad per event_id (USGS-canonical, f.eks. "us7000abcd").
# event_ts lagres som ISO datetime i UTC (USGS publiserer som ms-epoch).
# `region` er bedrock-canonical mining-region-navn (f.eks.
# "Chile / Peru", "Sør-Afrika") — None hvis utenfor mining-regions
# (lagres uansett for full-data-bevaring; driver filtrerer per metall).

TABLE_SEISMIC_EVENTS = "seismic_events"

DDL_SEISMIC_EVENTS = f"""
CREATE TABLE IF NOT EXISTS {TABLE_SEISMIC_EVENTS} (
    event_id   TEXT    NOT NULL,    -- USGS-canonical (us7000abcd)
    event_ts   TEXT    NOT NULL,    -- ISO UTC datetime
    magnitude  REAL    NOT NULL,    -- Richter (typisk 4.5-9.5)
    latitude   REAL    NOT NULL,    -- WGS84 -90..90
    longitude  REAL    NOT NULL,    -- WGS84 -180..180
    depth_km   REAL,                -- km under havflate (nullable)
    place      TEXT,                -- USGS place-streng
    region     TEXT,                -- bedrock-canonical mining-region (NULL hvis utenfor)
    url        TEXT,                -- USGS event-URL
    PRIMARY KEY (event_id)
)
"""

SEISMIC_EVENTS_COLS: tuple[str, ...] = (
    "event_id",
    "event_ts",
    "magnitude",
    "latitude",
    "longitude",
    "depth_km",
    "place",
    "region",
    "url",
)


class SeismicEvent(BaseModel):
    """Ett jordskjelv fra USGS earthquake feed.

    `event_id` er USGS-canonical og brukes som PK for idempotent
    INSERT OR REPLACE. `region` er bedrock-canonical mining-region-
    navn eller None hvis utenfor mining-regions (events lagres
    uansett, drivere filtrerer).
    """

    event_id: str = Field(min_length=1)
    event_ts: datetime
    magnitude: float
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    depth_km: float | None = None
    place: str | None = None
    region: str | None = None
    url: str | None = None

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Euronext COT (sub-fase 12.5+ session 110)
# ---------------------------------------------------------------------------
# Euronext publiserer ukentlige MiFID II Commitments-of-Traders-rapporter
# for sine landbruksprodukter (Milling Wheat EBM, Corn EMA, Canola ECO).
# MiFID II-kategorier (Investment Funds ≈ Managed Money, Investment Firms,
# Commercial Undertakings, Other Financial) er likestillingen til CFTC's
# disaggregated-format.
#
# Vi lagrer kun MM-totaler + OI per cot-explorer-presedens — full
# kategori-breakdown er ikke ekstrahert av cot-explorer's HTML-parser
# (rowspan-celler i Euronext-HTML gir parsing-utfordring; de tar ut kun
# Total-raden for Investment Funds-kolonnen).
#
# Schema: én rad per (report_date, contract). `contract` er bedrock-
# canonical: "euronext milling wheat", "euronext corn", "euronext canola".

TABLE_COT_EURONEXT = "cot_euronext"

DDL_COT_EURONEXT = f"""
CREATE TABLE IF NOT EXISTS {TABLE_COT_EURONEXT} (
    report_date  TEXT    NOT NULL,    -- ISO YYYY-MM-DD (fredag-snapshot)
    contract     TEXT    NOT NULL,    -- "euronext milling wheat" etc.
    mm_long      INTEGER NOT NULL,    -- Investment Funds long
    mm_short     INTEGER NOT NULL,    -- Investment Funds short
    open_interest INTEGER NOT NULL,   -- total open interest (alle kategorier)
    released_at  TEXT,                -- ISO timestamp UTC, sub-fase 12.10 Bunke 1 Bug-1
    PRIMARY KEY (report_date, contract)
)
"""

COT_EURONEXT_COLS: tuple[str, ...] = (
    "report_date",
    "contract",
    "mm_long",
    "mm_short",
    "open_interest",
    "released_at",
)


class CotEuronextRow(BaseModel):
    """En rad fra Euronext MiFID II COT-rapport.

    `contract` er bedrock-canonical (f.eks. ``"euronext milling wheat"``,
    ``"euronext corn"``). MM-feltene representerer Investment Funds-
    kategorien (≈ CFTC Managed Money). Open interest er summen over
    alle MiFID II-kategorier.

    Per cot-explorer-presedens lagres kun MM-totaler — Investment Firms
    / Commercial / Other Financial krever robust rowspan-parsing som
    ikke er prioritert (driver-bruken er primært MM-positioning-overlay
    for europeiske grain-kontrakter).
    """

    report_date: date
    contract: str
    mm_long: int = Field(ge=0)
    mm_short: int = Field(ge=0)
    open_interest: int = Field(ge=0)

    released_at: datetime | None = None

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Conab Brazil crop estimates (sub-fase 12.5+ session 111)
# ---------------------------------------------------------------------------
# Conab (Brasil) publiserer månedlig "Boletim da Safra de Grãos" (soja,
# milho, trigo, algodão) og "Boletim da Safra de Café" (arábica + conilon).
# PDF-rapporter via gov.br; pdftotext (poppler-utils) primær, pypdf
# fallback per ADR-007 § 6.
#
# Schema lagrer normaliserte tall + units-kolonne for å håndtere at
# grains rapporteres i kilotonn (kt) og kaffe i tusen sekker (ksacas).
# yoy_change_pct = vs forrige safra; mom_change_pct = vs forrige
# levantamento (samme safra) — Conab publiserer nye levantamentos hver
# måned i sesongen.
#
# `commodity` er bedrock-canonical: "soja", "milho", "trigo", "algodao",
# "cafe_total", "cafe_arabica", "cafe_conilon".

TABLE_CONAB_ESTIMATES = "conab_estimates"

DDL_CONAB_ESTIMATES = f"""
CREATE TABLE IF NOT EXISTS {TABLE_CONAB_ESTIMATES} (
    report_date     TEXT    NOT NULL,    -- ISO YYYY-MM-DD (publiseringsdato)
    commodity       TEXT    NOT NULL,    -- bedrock-canonical
    levantamento    TEXT,                -- "7o", "1o" etc.
    safra           TEXT,                -- "2025/26" eller "2026"
    production      REAL    NOT NULL,    -- kt (grains) eller ksacas (kaffe)
    production_units TEXT   NOT NULL,    -- "kt" eller "ksacas"
    area_kha        REAL,                -- 1000 ha (begge)
    yield_value     REAL,                -- kgha (grains) eller sacasha (kaffe)
    yield_units     TEXT,                -- "kgha" eller "sacasha"
    yoy_change_pct  REAL,                -- vs forrige safra
    mom_change_pct  REAL,                -- vs forrige levantamento
    PRIMARY KEY (report_date, commodity)
)
"""

CONAB_ESTIMATES_COLS: tuple[str, ...] = (
    "report_date",
    "commodity",
    "levantamento",
    "safra",
    "production",
    "production_units",
    "area_kha",
    "yield_value",
    "yield_units",
    "yoy_change_pct",
    "mom_change_pct",
)


class ConabEstimateRow(BaseModel):
    """En rad fra Conab Brazil monthly crop estimate-rapport.

    `commodity` er bedrock-canonical. `production_units` er ``"kt"`` for
    grains og ``"ksacas"`` for kaffe (1000 sekker = 60 mbags / 60).

    `yoy_change_pct` reflekterer endring vs forrige safra (årlig basis).
    `mom_change_pct` reflekterer endring vs forrige levantamento (samme
    safra; månedlig revisjon).
    """

    report_date: date
    commodity: str
    levantamento: str | None = None
    safra: str | None = None
    production: float
    production_units: str
    area_kha: float | None = None
    yield_value: float | None = None
    yield_units: str | None = None
    yoy_change_pct: float | None = None
    mom_change_pct: float | None = None

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# UNICA Brazil center-south sugar/ethanol reports (sub-fase 12.5+ session 112)
# ---------------------------------------------------------------------------
# UNICA publiserer halvmånedlig "Acompanhamento quinzenal da safra"
# (quinzena = halvmåned). Dekker Centro-Sul Brazil — verdens største
# sukker/etanol-region. Hver rapport har akkumulert crush + mix-prosent
# (sukker vs etanol) + produksjon, sammenlignet med samme periode forrige
# safra (yoy_pct).
#
# Schema: én rad per report_date (datoen vi hentet rapporten). Datoen
# tallene gjelder for er position_date. Vi lagrer rå-tall + prev-year-tall
# for å kunne reberegne YoY ved schema-endring senere.

TABLE_UNICA_REPORTS = "unica_reports"

DDL_UNICA_REPORTS = f"""
CREATE TABLE IF NOT EXISTS {TABLE_UNICA_REPORTS} (
    report_date            TEXT    NOT NULL,    -- ISO YYYY-MM-DD (publiseringsdato)
    position_date          TEXT,                -- 'DD/MM/YYYY' fra rapporten
    period                 TEXT,                -- f.eks. '1ª quinzena de abril de 2026'
    crop_year              TEXT,                -- f.eks. '2025/2026'
    mix_sugar_pct          REAL,                -- akkumulert sucker-mix % (current safra)
    mix_sugar_pct_prev     REAL,                -- samme periode forrige safra
    mix_ethanol_pct        REAL,
    mix_ethanol_pct_prev   REAL,
    crush_kt               REAL,                -- akkumulert sukkerrør-crush (kt)
    crush_kt_prev          REAL,
    crush_yoy_pct          REAL,
    sugar_production_kt    REAL,                -- akkumulert sukker-produksjon (kt)
    sugar_production_kt_prev REAL,
    sugar_production_yoy_pct REAL,
    ethanol_total_ml       REAL,                -- akkumulert etanol-total (millioner liter)
    ethanol_total_ml_prev  REAL,
    ethanol_total_yoy_pct  REAL,
    PRIMARY KEY (report_date)
)
"""

UNICA_REPORTS_COLS: tuple[str, ...] = (
    "report_date",
    "position_date",
    "period",
    "crop_year",
    "mix_sugar_pct",
    "mix_sugar_pct_prev",
    "mix_ethanol_pct",
    "mix_ethanol_pct_prev",
    "crush_kt",
    "crush_kt_prev",
    "crush_yoy_pct",
    "sugar_production_kt",
    "sugar_production_kt_prev",
    "sugar_production_yoy_pct",
    "ethanol_total_ml",
    "ethanol_total_ml_prev",
    "ethanol_total_yoy_pct",
)


class UnicaReportRow(BaseModel):
    """En quinzena-rapport fra UNICA Brasil Centro-Sul.

    `mix_sugar_pct` er akkumulert sukker-mix-prosent for inneværende
    safra (per `position_date`). `mix_sugar_pct_prev` er samme periode
    forrige safra — direkte YoY-comparison.

    Sukker-prising: lav `mix_sugar_pct` (etanol-tilt) = mindre sukker-
    supply = bullish for sukker-pris. Høy mix = mer sukker = bearish.

    Alle felter etter `report_date` er nullable fordi PDF-parsing kan
    feile på enkeltsegmenter (PDF-format endrer seg over tid; vi
    foretrekker delvis data over hard fail).
    """

    report_date: date
    position_date: str | None = None
    period: str | None = None
    crop_year: str | None = None
    mix_sugar_pct: float | None = None
    mix_sugar_pct_prev: float | None = None
    mix_ethanol_pct: float | None = None
    mix_ethanol_pct_prev: float | None = None
    crush_kt: float | None = None
    crush_kt_prev: float | None = None
    crush_yoy_pct: float | None = None
    sugar_production_kt: float | None = None
    sugar_production_kt_prev: float | None = None
    sugar_production_yoy_pct: float | None = None
    ethanol_total_ml: float | None = None
    ethanol_total_ml_prev: float | None = None
    ethanol_total_yoy_pct: float | None = None

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Shipping indices — Baltic Dry Index + sub-indekser (sub-fase 12.5+ session 113)
# ---------------------------------------------------------------------------
#
# Long-format tabell for hele Baltic-suiten:
#   BDI = Baltic Dry Index (composite tørrbulk)
#   BCI = Baltic Capesize Index (kull, jernmalm)
#   BPI = Baltic Panamax Index (korn, kull) — primær for grain-eksport
#   BSI = Baltic Supramax Index (korn, stål, fosfat)
#
# Erstatter den gamle `bdi`-tabellen (session 89) som kun lagret BDI-verdier.
# Long-format ble valgt over wide-format fordi (a) det matcher
# fundamentals-mønsteret (én rad per (series_id, date)), (b) det er
# trivielt utvidbart med nye indekser uten schema-endring, (c) sparse
# data er naturlig håndtert (BCI/BPI/BSI starter ofte fra manuell CSV
# mens BDI har full Yahoo-historikk).
#
# Migration: ved DataStore-init, hvis `bdi`-tabellen eksisterer kopieres
# alle rader til shipping_indices med index_code='BDI', deretter droppes
# `bdi`. Idempotent — kjører kun én gang.

TABLE_SHIPPING_INDICES = "shipping_indices"

DDL_SHIPPING_INDICES = f"""
CREATE TABLE IF NOT EXISTS {TABLE_SHIPPING_INDICES} (
    index_code TEXT NOT NULL,    -- 'BDI', 'BCI', 'BPI', 'BSI'
    date       TEXT NOT NULL,    -- ISO YYYY-MM-DD
    value      REAL NOT NULL,
    source     TEXT NOT NULL,    -- 'BDRY', 'STOOQ', 'MANUAL', 'TRADINGECONOMICS'
    PRIMARY KEY (index_code, date)
)
"""

SHIPPING_INDICES_COLS: tuple[str, ...] = ("index_code", "date", "value", "source")

_VALID_SHIPPING_INDEX_CODES = frozenset({"BDI", "BCI", "BPI", "BSI"})


class ShippingIndexRow(BaseModel):
    """Én daglig observasjon av en Baltic-shipping-indeks.

    `index_code` aksepterer foreløpig kun BDI/BCI/BPI/BSI. Schema er
    utvidbart (legg til nye koder i ``_VALID_SHIPPING_INDEX_CODES``).
    """

    index_code: str
    date: date
    value: float
    source: str

    model_config = ConfigDict(extra="forbid")

    @field_validator("index_code")
    @classmethod
    def _validate_index_code(cls, v: str) -> str:
        v_upper = v.upper()
        if v_upper not in _VALID_SHIPPING_INDEX_CODES:
            raise ValueError(
                f"index_code must be one of {sorted(_VALID_SHIPPING_INDEX_CODES)}, got {v!r}"
            )
        return v_upper


# ---------------------------------------------------------------------------
# News intel — Google News RSS articles per kategori (sub-fase 12.5+ session 114)
# ---------------------------------------------------------------------------
#
# UI-only foreløpig (per ADR-007 § 5 + ADR-008 § 114). Schema er
# scoring-ready slik at en fremtidig `news_intel_pressure`-driver kan
# beregne (etter ≥1 mnds empirisk datainnsamling):
#
#   pressure = sum(disruption_score_i * recency_decay(event_ts_i))
#              for articles in (category, last_n_days)
#
# Per ADR-009 (cutover-readiness) vil sentiment_label + disruption_score
# fylles inn av en separat classifier (regex-basert i første runde,
# sentiment-NLP senere). Inntil da lagres de som NULL.
#
# Kategorier (9): gold, silver, copper (metals), oil, gas (energy),
# grains, softs (agri), geopolitics, agri_weather. Mer granulært enn
# cot-explorer's 7 — splittet "geopolitics" inn i oil/gas/geopolitics
# slik at fremtidig per-instrument-mapping (Gold → gold + geopolitics,
# Brent → oil + geopolitics) blir trivielt.

TABLE_NEWS_INTEL = "news_intel"

DDL_NEWS_INTEL = f"""
CREATE TABLE IF NOT EXISTS {TABLE_NEWS_INTEL} (
    url               TEXT NOT NULL PRIMARY KEY,
    event_ts          TEXT NOT NULL,    -- ISO datetime (publisering)
    fetched_at        TEXT NOT NULL,    -- ISO datetime (når vi hentet)
    category          TEXT NOT NULL,    -- 'gold','silver','copper','oil','gas','grains','softs','geopolitics','agri_weather'
    title             TEXT NOT NULL,
    source            TEXT,             -- f.eks. "Reuters" — kan være tom for noen RSS-items
    query_id          TEXT NOT NULL,    -- RSS-query som produserte denne (traceability)
    sentiment_label   TEXT,             -- 'bull'/'bear'/'neutral' — fylles av classifier (session 117+)
    disruption_score  REAL              -- 0..1 — fylles av classifier
)
"""

NEWS_INTEL_COLS: tuple[str, ...] = (
    "url",
    "event_ts",
    "fetched_at",
    "category",
    "title",
    "source",
    "query_id",
    "sentiment_label",
    "disruption_score",
)

_VALID_NEWS_CATEGORIES = frozenset(
    {
        "gold",
        "silver",
        "copper",
        "oil",
        "gas",
        "grains",
        "softs",
        "geopolitics",
        "agri_weather",
    }
)

_VALID_SENTIMENT_LABELS = frozenset({"bull", "bear", "neutral"})


class NewsIntelArticle(BaseModel):
    """Én Google News RSS-artikkel knyttet til en bedrock-kategori.

    `sentiment_label` og `disruption_score` er nullable og fylles inn
    først av en fremtidig classifier (session 117+) når vi har ≥1 mnds
    rådata til å validere klassifiseringen mot.
    """

    url: str
    event_ts: datetime
    fetched_at: datetime
    category: str
    title: str
    source: str | None = None
    query_id: str
    sentiment_label: str | None = None
    disruption_score: float | None = None

    model_config = ConfigDict(extra="forbid")

    @field_validator("category")
    @classmethod
    def _validate_category(cls, v: str) -> str:
        v_lower = v.lower()
        if v_lower not in _VALID_NEWS_CATEGORIES:
            raise ValueError(f"category must be one of {sorted(_VALID_NEWS_CATEGORIES)}, got {v!r}")
        return v_lower

    @field_validator("sentiment_label")
    @classmethod
    def _validate_sentiment(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v_lower = v.lower()
        if v_lower not in _VALID_SENTIMENT_LABELS:
            raise ValueError(
                f"sentiment_label must be one of {sorted(_VALID_SENTIMENT_LABELS)} "
                f"or None, got {v!r}"
            )
        return v_lower

    @field_validator("disruption_score")
    @classmethod
    def _validate_disruption_score(cls, v: float | None) -> float | None:
        if v is None:
            return None
        if not (0.0 <= v <= 1.0):
            raise ValueError(f"disruption_score must be in [0, 1], got {v!r}")
        return float(v)


# ---------------------------------------------------------------------------
# Crypto sentiment — F&G index + CoinGecko market dominance
# (sub-fase 12.5+ session 115)
# ---------------------------------------------------------------------------
#
# Long-format tabell parallelt med fundamentals: én rad per
# (indicator, date). UI-only foreløpig per ADR-008 § 115;
# scoring-driver vurderes etter ≥1 mnds data-akkumulering.
#
# Default-indikatorer (5):
#   crypto_fng              — Fear & Greed Index 0..100 (alternative.me)
#   btc_dominance           — Bitcoin % av total market cap
#   eth_dominance           — Ethereum % av total market cap
#   total_mcap_usd          — Total crypto market cap (USD, absolutt)
#   total_mcap_chg24h_pct   — 24h-endring i total mcap (%)
#
# Fremtidig `crypto_sentiment_pressure`-driver kan beregne (post-1mnd):
#   F&G extreme low (<25) → contrarian bullish for BTC/ETH
#   F&G extreme high (>75) → contrarian bearish
#   BTC-dominance trend → altcoin rotation-signal
#
# Schema-utvidbart: nye indikatorer (f.eks. funding_rate, on-chain
# metrics) kan legges til uten DDL-endring.

TABLE_CRYPTO_SENTIMENT = "crypto_sentiment"

DDL_CRYPTO_SENTIMENT = f"""
CREATE TABLE IF NOT EXISTS {TABLE_CRYPTO_SENTIMENT} (
    indicator TEXT NOT NULL,    -- 'crypto_fng', 'btc_dominance', etc.
    date      TEXT NOT NULL,    -- ISO YYYY-MM-DD
    value     REAL NOT NULL,
    source    TEXT NOT NULL,    -- 'ALTERNATIVE_ME', 'COINGECKO', 'MANUAL'
    PRIMARY KEY (indicator, date)
)
"""

CRYPTO_SENTIMENT_COLS: tuple[str, ...] = ("indicator", "date", "value", "source")

_VALID_CRYPTO_INDICATORS = frozenset(
    {
        "crypto_fng",
        "btc_dominance",
        "eth_dominance",
        "total_mcap_usd",
        "total_mcap_chg24h_pct",
    }
)


class CryptoSentimentRow(BaseModel):
    """Én daglig observasjon av en crypto-sentiment-indikator.

    Indicator-navnene er ikke strikt validert i schemaet (kun et hint
    via ``_VALID_CRYPTO_INDICATORS`` — fremtidig utvidelse skal være
    enkelt). Validator advarer kun ved ukjent indikator i logging-stil
    via Pydantic — vi godtar nye indicators så lenge schema er korrekt.
    """

    indicator: str
    date: date
    value: float
    source: str

    model_config = ConfigDict(extra="forbid")

    @field_validator("indicator")
    @classmethod
    def _validate_indicator(cls, v: str) -> str:
        return v.lower().strip()


# ---------------------------------------------------------------------------
# AGSI EU gas storage (sub-fase 12.7 D1 A2, session 130)
# ---------------------------------------------------------------------------
# Aggregated Gas Storage Inventory (AGSI+) er GIE's API for daglige EU gas-
# storage-tall — én rad per (country, gas_day_start). country='eu' er
# EU-aggregat; per-land koder ('de', 'nl', 'fr', etc.) er også tilgjengelige.
#
# Tolkning: lavt fyllingsgrad (consumption_full_pct) = bull NG-pris (EU er
# verdens største LNG-importør). agsi_storage_pct-driver leser denne
# tabellen for NaturalGas macro-familie.
#
# API: https://agsi.gie.eu/api?country={code}&date={YYYY-MM-DD}
# Header: x-key: $AGSI_API_KEY (gratis-registrering på agsi.gie.eu/account).
# Tidligste data: 2011-01-01 (de). EU-aggregat fra ~2014.

TABLE_AGSI_STORAGE = "agsi_storage"

DDL_AGSI_STORAGE = f"""
CREATE TABLE IF NOT EXISTS {TABLE_AGSI_STORAGE} (
    country                TEXT    NOT NULL,    -- ISO-2 lowercase eller "eu"
    gas_day_start          TEXT    NOT NULL,    -- ISO YYYY-MM-DD
    gas_in_storage_twh     REAL,                -- Total gas i lager (TWh)
    working_gas_volume_twh REAL,                -- Maks-kapasitet (TWh)
    consumption_full_pct   REAL,                -- % full vs working volume (0..100)
    injection_twh          REAL,                -- Daglig injection (TWh)
    withdrawal_twh         REAL,                -- Daglig withdrawal (TWh)
    net_withdrawal_twh     REAL,                -- withdrawal - injection (TWh)
    PRIMARY KEY (country, gas_day_start)
)
"""

AGSI_STORAGE_COLS: tuple[str, ...] = (
    "country",
    "gas_day_start",
    "gas_in_storage_twh",
    "working_gas_volume_twh",
    "consumption_full_pct",
    "injection_twh",
    "withdrawal_twh",
    "net_withdrawal_twh",
)


class AgsiStorageRow(BaseModel):
    """Én daglig observasjon fra AGSI+ EU gas storage API.

    `country` er ISO-2 lowercase (``"de"``, ``"nl"``, ``"fr"``, etc.) eller
    ``"eu"`` for aggregat. `consumption_full_pct` er 0..100 (% av
    working_gas_volume_twh). Alle numeriske felt unntatt PK er nullable for
    å tåle delvis API-respons.
    """

    country: str = Field(min_length=2, max_length=3)
    gas_day_start: date
    gas_in_storage_twh: float | None = None
    working_gas_volume_twh: float | None = None
    consumption_full_pct: float | None = None
    injection_twh: float | None = None
    withdrawal_twh: float | None = None
    net_withdrawal_twh: float | None = None

    model_config = ConfigDict(extra="forbid")

    @field_validator("country")
    @classmethod
    def _validate_country(cls, v: str) -> str:
        return v.lower().strip()


# ---------------------------------------------------------------------------
# ALSI EU LNG-terminal storage (sub-fase 12.10 follow-up Spor C, session 136)
# ---------------------------------------------------------------------------
# Aggregated LNG Storage Inventory (ALSI) er GIE's API for daglige EU LNG-
# terminal-tall — én rad per (country, gas_day_start). Søsken til AGSI;
# samme x-key auth, parallel JSON-struktur, men ALSI-spesifikke felt.
#
# Tolkning: lavt LNG-inventory = bull NG-pris (mindre LNG-buffer betyr
# lavere flexibility i gas-importer). full_pct beregnes som
# inventory_twh / dtmi_twh * 100 (ingen rå "full"-felt fra API).
#
# API: https://alsi.gie.eu/api?country={code}&from=...&to=...
# EU-aggregat: ?type=eu (samme mønster som AGSI v2).
# Header: x-key: $AGSI_API_KEY (samme nøkkel som AGSI/IIP per § 22.1).
# Tidligste data: ~2012 for store terminaler (DE/NL/IT/FR/ES).

TABLE_ALSI_STORAGE = "alsi_storage"

DDL_ALSI_STORAGE = f"""
CREATE TABLE IF NOT EXISTS {TABLE_ALSI_STORAGE} (
    country         TEXT    NOT NULL,    -- ISO-2 lowercase eller "eu"
    gas_day_start   TEXT    NOT NULL,    -- ISO YYYY-MM-DD
    inventory_twh   REAL,                -- LNG i lager (TWh, fra inventory.gwh/1000)
    dtmi_twh        REAL,                -- Daily Total Maximum Inventory (TWh)
    full_pct        REAL,                -- inventory_twh / dtmi_twh * 100
    send_out_twh    REAL,                -- Daglig utsending til grid (TWh, fra GWh/1000)
    dtrs_twh        REAL,                -- Daily Total Reference Sendout (TWh)
    PRIMARY KEY (country, gas_day_start)
)
"""

ALSI_STORAGE_COLS: tuple[str, ...] = (
    "country",
    "gas_day_start",
    "inventory_twh",
    "dtmi_twh",
    "full_pct",
    "send_out_twh",
    "dtrs_twh",
)


class AlsiStorageRow(BaseModel):
    """Én daglig observasjon fra ALSI EU LNG-terminal API.

    `country` er ISO-2 lowercase (``"de"``, ``"nl"``, ``"fr"``, ``"it"``,
    ``"es"``, etc.) eller ``"eu"`` for aggregat. ``full_pct`` beregnes
    fetcher-side som ``inventory_twh / dtmi_twh * 100`` siden ALSI ikke
    returnerer rå %-felt. Alle numeriske felt unntatt PK er nullable for
    å tåle delvis API-respons.
    """

    country: str = Field(min_length=2, max_length=3)
    gas_day_start: date
    inventory_twh: float | None = None
    dtmi_twh: float | None = None
    full_pct: float | None = None
    send_out_twh: float | None = None
    dtrs_twh: float | None = None

    model_config = ConfigDict(extra="forbid")

    @field_validator("country")
    @classmethod
    def _validate_country(cls, v: str) -> str:
        return v.lower().strip()


# ---------------------------------------------------------------------------
# IIP REMIT supply-unavailability (sub-fase 12.10 follow-up Spor C, session 136)
# ---------------------------------------------------------------------------
# GIE Inside Information Platform (IIP) publiserer REMIT Urgent Market
# Messages (UMM) om uavailability av gas-supply-infrastruktur (storage,
# pipelines, processing plants, LNG-terminals). Hver UMM beskriver et
# event med start/end-tidspunkt + kapasitet (GWh/d) og publiserings-
# tidspunkt (`published`) som er look-ahead-safe truth.
#
# API: https://iip.gie.eu/api/ (paginert, ?page=N&size=...)
# Header: x-key: $AGSI_API_KEY (samme nøkkel).
#
# Driver `iip_supply_unavailability` aggregerer aktive eller nylig-
# publiserte unavailable-kapasiteter (GWh/d) i et lookback-vindu og
# mapper til 0..1 score (høy stress = bull NG/Brent).

TABLE_IIP_REMIT = "iip_remit"

DDL_IIP_REMIT = f"""
CREATE TABLE IF NOT EXISTS {TABLE_IIP_REMIT} (
    message_id                TEXT    NOT NULL PRIMARY KEY,
    submitted_ts              TEXT,                              -- ISO datetime
    published_ts              TEXT,                              -- look-ahead-safe truth
    event_from_ts             TEXT,                              -- event start
    event_to_ts               TEXT,                              -- event end
    status                    TEXT,                              -- Active/Inactive
    message_type              TEXT,                              -- e.g. "Gas storage facility unavailability"
    unavailability_type       TEXT,                              -- Planned/Unplanned
    unavailability_reason     TEXT,
    unavailable_capacity_gwhd REAL,                              -- GWh/d
    available_capacity_gwhd   REAL,                              -- GWh/d
    technical_capacity_gwhd   REAL,                              -- GWh/d (total)
    balancing_zone_code       TEXT,                              -- e.g. "21YNL----TTF---1"
    balancing_zone_name       TEXT,
    direction                 TEXT,                              -- Entry/Exit/Both
    asset_code                TEXT,
    asset_name                TEXT
)
"""

IIP_REMIT_COLS: tuple[str, ...] = (
    "message_id",
    "submitted_ts",
    "published_ts",
    "event_from_ts",
    "event_to_ts",
    "status",
    "message_type",
    "unavailability_type",
    "unavailability_reason",
    "unavailable_capacity_gwhd",
    "available_capacity_gwhd",
    "technical_capacity_gwhd",
    "balancing_zone_code",
    "balancing_zone_name",
    "direction",
    "asset_code",
    "asset_name",
)


class IipRemitRow(BaseModel):
    """Én REMIT UMM (Urgent Market Message) om gas-supply-unavailability.

    `message_id` er IIP-kanonisk PK. `published_ts` er look-ahead-safe
    truth (når markedet faktisk så meldingen) og brukes av
    AsOfDateStore.get_iip_remit() for clipping. `event_from_ts` /
    `event_to_ts` definerer event-vinduet og brukes av drivere for
    "aktiv nå?"-filtrering.

    Kapasiteter er i GWh/d (REMIT-konvensjon). Schema er additivt; nye
    felt kan legges til uten å bryte eksisterende rader.
    """

    message_id: str = Field(min_length=1)
    submitted_ts: datetime | None = None
    published_ts: datetime | None = None
    event_from_ts: datetime | None = None
    event_to_ts: datetime | None = None
    status: str | None = None
    message_type: str | None = None
    unavailability_type: str | None = None
    unavailability_reason: str | None = None
    unavailable_capacity_gwhd: float | None = None
    available_capacity_gwhd: float | None = None
    technical_capacity_gwhd: float | None = None
    balancing_zone_code: str | None = None
    balancing_zone_name: str | None = None
    direction: str | None = None
    asset_code: str | None = None
    asset_name: str | None = None

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# AAII Sentiment Survey (sub-fase 12.7 D2 A12, session 131)
# ---------------------------------------------------------------------------
# AAII publiserer ukentlig (tor) investor-sentiment-survey som .xls.
# Schema: rapportdato + bullish/neutral/bearish-prosenter + bull-bear-spread.
# Brukes av `aaii_extreme`-driver som mean-reversion-input til Nasdaq/SP500
# positioning-familie (driver-intern contrarian-logikk per pattern-doc § 3.2).

TABLE_AAII_SENTIMENT = "aaii_sentiment"

DDL_AAII_SENTIMENT = f"""
CREATE TABLE IF NOT EXISTS {TABLE_AAII_SENTIMENT} (
    date              TEXT    NOT NULL PRIMARY KEY,  -- ISO YYYY-MM-DD (rapport-tor)
    bullish_pct       REAL,
    neutral_pct       REAL,
    bearish_pct       REAL,
    bull_bear_spread  REAL,
    released_at       TEXT                              -- sub-fase 12.10 Bunke 1 Bug-1 (publ tor 14:00 UTC)
)
"""

AAII_SENTIMENT_COLS: tuple[str, ...] = (
    "date",
    "bullish_pct",
    "neutral_pct",
    "bearish_pct",
    "bull_bear_spread",
    "released_at",
)


class AaiiSentimentRow(BaseModel):
    """Én ukentlig observasjon fra AAII Sentiment Survey.

    Verdier i prosent (0..100). bullish + neutral + bearish ≈ 100;
    bull_bear_spread = bullish - bearish.
    """

    date: date
    bullish_pct: float | None = None
    neutral_pct: float | None = None
    bearish_pct: float | None = None
    bull_bear_spread: float | None = None

    released_at: datetime | None = None

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# ETF holdings (sub-fase 12.7 D2 A5/A6, session 132)
# ---------------------------------------------------------------------------
# Felles tabell for daglig physical-ETF holdings — initialt SPDR Gold (GLD)
# og iShares Silver (SLV). Future-extensible til PPLT/IAU/PHYS hvis daglige
# holdings-feeds åpner. Driver `etf_holdings_change` dispatcher på ticker
# og leser primær-metric per ticker:
#
# - ``gld``: ``tonnes_in_trust`` (primær), ``ounces_in_trust`` (sekundær).
# - ``slv``: ``shares_outstanding`` (primær — SLV-feed mangler tonnes;
#   driver-docstring forklarer expense-ratio-proxy-caveat).
#
# Tolkning: økt holdings = økt physical investment demand = bull-of-metal.
# Driver bull_when=high.

TABLE_ETF_HOLDINGS = "etf_holdings"

DDL_ETF_HOLDINGS = f"""
CREATE TABLE IF NOT EXISTS {TABLE_ETF_HOLDINGS} (
    ticker              TEXT NOT NULL,         -- 'gld', 'slv', evt. 'pplt'
    date                TEXT NOT NULL,         -- ISO YYYY-MM-DD
    tonnes_in_trust     REAL,                  -- primær for GLD; NULL for SLV
    ounces_in_trust     REAL,                  -- sekundær for GLD
    shares_outstanding  REAL,                  -- primær for SLV; brukbar for GLD
    nav_per_share       REAL,
    PRIMARY KEY (ticker, date)
)
"""

ETF_HOLDINGS_COLS: tuple[str, ...] = (
    "ticker",
    "date",
    "tonnes_in_trust",
    "ounces_in_trust",
    "shares_outstanding",
    "nav_per_share",
)


class EtfHoldingsRow(BaseModel):
    """Én daglig observasjon av physical-ETF holdings.

    Felter er nullable for å tåle ulike feeds: GLD har tonnes/ounces/NAV;
    SLV har kun shares_outstanding + NAV. ``ticker`` lowercase.
    """

    ticker: str = Field(min_length=2, max_length=8)
    date: date
    tonnes_in_trust: float | None = None
    ounces_in_trust: float | None = None
    shares_outstanding: float | None = None
    nav_per_share: float | None = None

    model_config = ConfigDict(extra="forbid")

    @field_validator("ticker")
    @classmethod
    def _normalize_ticker(cls, v: str) -> str:
        return v.lower().strip()


# ---------------------------------------------------------------------------
# FAS Export Sales (sub-fase 12.7 D2 A3, session 133)
# ---------------------------------------------------------------------------
# USDA FAS (Foreign Agricultural Service) Export Sales Reporting (ESR)
# publiserer ukentlig (tor) US-eksport-sales-status per commodity × destination
# country × marketing year. Brukes av ``fas_exports``-driver i grain/softs
# cross-familier — høy export demand = bull for grain price.
#
# API: https://api.fas.usda.gov/api/esr/exports/...
# Header: X-Api-Key: $FAS_API_KEY (api.data.gov-konvensjon).
# Tidligste data: 2010 marketing year (verifisert via /datareleasedates).
# Marketing year-konvensjon varierer per commodity (Corn/Soybean/Cotton MY =
# Sept-Aug, Wheat MY = June-May).

TABLE_FAS_ESR = "fas_esr"

DDL_FAS_ESR = f"""
CREATE TABLE IF NOT EXISTS {TABLE_FAS_ESR} (
    commodity_code               INTEGER NOT NULL,  -- FAS commodityCode
    country_code                 INTEGER NOT NULL,  -- FAS countryCode (0 = "all countries"-aggregat)
    market_year                  INTEGER NOT NULL,  -- marketing year (start-year)
    week_ending_date             TEXT    NOT NULL,  -- ISO YYYY-MM-DD
    weekly_exports               REAL,
    accumulated_exports          REAL,
    outstanding_sales            REAL,
    gross_new_sales              REAL,
    current_my_net_sales         REAL,
    current_my_total_commitment  REAL,
    next_my_outstanding_sales    REAL,
    next_my_net_sales            REAL,
    unit_id                      INTEGER,
    PRIMARY KEY (commodity_code, country_code, market_year, week_ending_date)
)
"""

FAS_ESR_COLS: tuple[str, ...] = (
    "commodity_code",
    "country_code",
    "market_year",
    "week_ending_date",
    "weekly_exports",
    "accumulated_exports",
    "outstanding_sales",
    "gross_new_sales",
    "current_my_net_sales",
    "current_my_total_commitment",
    "next_my_outstanding_sales",
    "next_my_net_sales",
    "unit_id",
)


class FasEsrRow(BaseModel):
    """Én ukentlig FAS Export Sales-rad per commodity × country × MY.

    Verdier i FAS-konvensjon (typisk metric tonnes; unit_id refererer til
    /unitsOfMeasure). Numeriske felt nullable for å tåle delvis API-respons.
    country_code=0 brukes for "all countries"-aggregat-rader vi avleder selv
    (FAS returnerer per-land; aggregatet er sum over alle countryCodes for
    samme commodity × MY × week).
    """

    commodity_code: int
    country_code: int
    market_year: int
    week_ending_date: date
    weekly_exports: float | None = None
    accumulated_exports: float | None = None
    outstanding_sales: float | None = None
    gross_new_sales: float | None = None
    current_my_net_sales: float | None = None
    current_my_total_commitment: float | None = None
    next_my_outstanding_sales: float | None = None
    next_my_net_sales: float | None = None
    unit_id: int | None = None

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# US Drought Monitor (sub-fase 12.7 D2 A9, session 133)
# ---------------------------------------------------------------------------
# USDM publiserer ukentlig (tirsdag, gjeldende fra torsdag) drought-statistikk
# for CONUS + states + counties. Vi lagrer cumulative-versjonen
# (statisticsType=1) for CONUS — d0_pct = % i D0+, d1_pct = % i D1+, etc.
# Brukes av ``drought_monitor``-driver i grain/softs weather-familier —
# høy drought-andel = bull for grain price (yield-risk).
#
# API: https://usdmdataservices.unl.edu/api/USStatistics/GetDroughtSeverity
#      StatisticsByAreaPercent?aoi={aoi}&startdate={M/D/Y}&enddate={M/D/Y}&
#      statisticsType=1
# Format: CSV uten BOM (header + rader).
# Tidligste data: 2000-01-04 (USDM lansert jan-2000).

TABLE_DROUGHT_MONITOR = "drought_monitor"

DDL_DROUGHT_MONITOR = f"""
CREATE TABLE IF NOT EXISTS {TABLE_DROUGHT_MONITOR} (
    map_date    TEXT NOT NULL,           -- ISO YYYY-MM-DD (rapportdato)
    aoi         TEXT NOT NULL,           -- "us" (CONUS) eller state-kode
    none_pct    REAL,                    -- % uten drought (D0-)
    d0_pct      REAL,                    -- % i D0+ (cumulative)
    d1_pct      REAL,                    -- % i D1+
    d2_pct      REAL,                    -- % i D2+ (severe+) — driver-default
    d3_pct      REAL,                    -- % i D3+
    d4_pct      REAL,                    -- % i D4 (exceptional)
    valid_start TEXT,                    -- ISO YYYY-MM-DD (uke-start)
    valid_end   TEXT,                    -- ISO YYYY-MM-DD (uke-slutt)
    PRIMARY KEY (map_date, aoi)
)
"""

DROUGHT_MONITOR_COLS: tuple[str, ...] = (
    "map_date",
    "aoi",
    "none_pct",
    "d0_pct",
    "d1_pct",
    "d2_pct",
    "d3_pct",
    "d4_pct",
    "valid_start",
    "valid_end",
)


class DroughtMonitorRow(BaseModel):
    """Én ukentlig USDM-observasjon (cumulative-format).

    Verdier i prosent (0..100). dN_pct er cumulative — d2_pct = % under
    D2 ELLER D3 ELLER D4 (severe+). aoi="us" for CONUS-aggregat.
    """

    map_date: date
    aoi: str = Field(min_length=2, max_length=8)
    none_pct: float | None = None
    d0_pct: float | None = None
    d1_pct: float | None = None
    d2_pct: float | None = None
    d3_pct: float | None = None
    d4_pct: float | None = None
    valid_start: date | None = None
    valid_end: date | None = None

    model_config = ConfigDict(extra="forbid")

    @field_validator("aoi")
    @classmethod
    def _normalize_aoi(cls, v: str) -> str:
        return v.lower().strip()


# ---------------------------------------------------------------------------
# Cecafé Brasil kaffe-eksport (sub-fase 12.7 D3 A10, session 135)
# ---------------------------------------------------------------------------
# Cecafé (Conselho dos Exportadores de Café do Brasil) publiserer månedlige
# eksport-bulletiner i PDF-format. Brasil står for ~40 % av global kaffe-
# produksjon og er klart største eksportør av arabica. Lave eksport-volumer
# = supply-stress = bullish for kaffe-pris (KC).
#
# Kilde: https://www.cecafe.com.br/site/wp-content/uploads/graficos/
#   CECAFE-Relatorio-Mensal-{MONTH-PT}-{YEAR}.pdf
# Historikk: 2017-01+ via faste URLer (~120 mnd × 4 coffee_types = ~480 rad).
# ADR-011 rolling 10-y er oppfylt (2026 - 2017 = 9 år komplett + inneværende).
#
# Schema: én rad per (month, coffee_type). coffee_type ∈
# {arabica, robusta, industrialized, sum} — siste er totalen som driver
# defaulter til.

TABLE_CECAFE_EXPORTS = "cecafe_exports"

DDL_CECAFE_EXPORTS = f"""
CREATE TABLE IF NOT EXISTS {TABLE_CECAFE_EXPORTS} (
    month             TEXT NOT NULL,         -- ISO YYYY-MM-01 (måned-anker)
    coffee_type       TEXT NOT NULL,         -- 'arabica'|'robusta'|'industrialized'|'sum'
    volume_60kg_bags  INTEGER,               -- Cecafé-standard enhet (60kg bags)
    fob_value_usd     REAL,                  -- Receita Cambial US$ FOB (mil ⇒ multiplisert)
    source_pdf        TEXT,                  -- URL til kilde-PDF
    PRIMARY KEY (month, coffee_type)
)
"""

CECAFE_EXPORTS_COLS: tuple[str, ...] = (
    "month",
    "coffee_type",
    "volume_60kg_bags",
    "fob_value_usd",
    "source_pdf",
)

_CECAFE_TYPES = frozenset({"arabica", "robusta", "industrialized", "sum"})


class CecafeExportRow(BaseModel):
    """Én månedlig Cecafé-eksport-observasjon for én coffee_type.

    `coffee_type='sum'` er totalen Cecafé selv rapporterer (arabica + robusta
    + torrado + solúvel). Driver `cecafe_export_change` defaulter til denne.
    """

    month: date
    coffee_type: str = Field(min_length=3, max_length=16)
    volume_60kg_bags: int | None = None
    fob_value_usd: float | None = None
    source_pdf: str | None = None

    model_config = ConfigDict(extra="forbid")

    @field_validator("coffee_type")
    @classmethod
    def _normalize_type(cls, v: str) -> str:
        norm = v.lower().strip()
        if norm not in _CECAFE_TYPES:
            raise ValueError(f"coffee_type must be one of {sorted(_CECAFE_TYPES)}, got {v!r}")
        return norm


# ---------------------------------------------------------------------------
# Treasury auctions (sub-fase 12.10 follow-up Spor F6, 2026-05-02)
# ---------------------------------------------------------------------------
# US Treasury auction-results fra TreasuryDirect API. Brukes til
# treasury_auction_demand-driver: høy bid-to-cover-ratio = sterk
# safe-haven-demand = risk-off bias for equity. Indirect/primary-dealer
# %-fordelinger gir foreign-vs-domestic-demand-overlay.
# Frekvens: ukentlig+ (Bills daglig, Notes/Bonds månedlig, TIPS kvartalsvis).
# Kilde: https://www.treasurydirect.gov/TA_WS/securities/auctioned?format=json
# Gratis, ingen API-key. Field-mapping (camelCase JSON → snake_case schema):
#   auctionDate → auction_date
#   securityType → security_type   (Bill/Note/Bond/TIPS/FRN)
#   securityTerm → security_term   (f.eks. "13-Week", "2-Year", "10-Year")
#   bidToCoverRatio → bid_to_cover_ratio
#   indirectBidderAccepted/totalAccepted → indirect_pct
#   primaryDealerAccepted/totalAccepted → primary_dealer_pct
#   offeringAmount → offering_amount
#   totalAccepted → total_accepted

TABLE_TREASURY_AUCTIONS = "treasury_auctions"

DDL_TREASURY_AUCTIONS = f"""
CREATE TABLE IF NOT EXISTS {TABLE_TREASURY_AUCTIONS} (
    auction_date        TEXT NOT NULL,    -- ISO YYYY-MM-DD
    security_type       TEXT NOT NULL,    -- Bill/Note/Bond/TIPS/FRN
    security_term       TEXT NOT NULL,    -- "13-Week", "2-Year", etc.
    cusip               TEXT,
    bid_to_cover_ratio  REAL,
    indirect_pct        REAL,
    primary_dealer_pct  REAL,
    offering_amount     REAL,
    total_accepted      REAL,
    PRIMARY KEY (auction_date, security_type, security_term)
)
"""

TREASURY_AUCTIONS_COLS: tuple[str, ...] = (
    "auction_date",
    "security_type",
    "security_term",
    "cusip",
    "bid_to_cover_ratio",
    "indirect_pct",
    "primary_dealer_pct",
    "offering_amount",
    "total_accepted",
)


class TreasuryAuctionRow(BaseModel):
    """En US Treasury auction-result-rad fra TreasuryDirect."""

    auction_date: date
    security_type: str = Field(min_length=1)
    security_term: str = Field(min_length=1)
    cusip: str | None = None
    bid_to_cover_ratio: float | None = None
    indirect_pct: float | None = None  # 0..1, ikke 0..100
    primary_dealer_pct: float | None = None
    offering_amount: float | None = None
    total_accepted: float | None = None

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Sub-fase 12.6 harvester-tabeller (session 117 + 118)
#
# Disse tabellene er output-only fra `scripts/harvest_*.py` og brukes som
# datagrunnlag for `analyze_driver_performance.py` + `analyze_cross_correlations.py`
# (PLAN § 12.6). De er ikke produksjons-data — de regenereres ved hver
# full-history-harvest. DDL-en er duplikat fra harvester-skriptene; her
# eksponeres TABLE_*-konstantene slik at andre moduler kan referere dem
# uten å avhenge av scripts/-katalogen.
# ---------------------------------------------------------------------------

TABLE_DRIVER_OBSERVATIONS = "driver_observations"

DDL_DRIVER_OBSERVATIONS = f"""
CREATE TABLE IF NOT EXISTS {TABLE_DRIVER_OBSERVATIONS} (
    instrument           TEXT    NOT NULL,
    ref_date             TEXT    NOT NULL,
    horizon_days         INTEGER NOT NULL,
    direction            TEXT    NOT NULL,
    driver_name          TEXT    NOT NULL,
    family_name          TEXT    NOT NULL,
    driver_value         REAL,
    driver_weight        REAL,
    driver_contribution  REAL,
    family_score         REAL,
    group_score          REAL,
    grade                TEXT,
    published            INTEGER,
    forward_return_pct   REAL,
    max_drawdown_pct     REAL,
    PRIMARY KEY (instrument, ref_date, horizon_days, direction, driver_name)
)
"""

TABLE_FEATURE_SNAPSHOTS = "feature_snapshots"

DDL_FEATURE_SNAPSHOTS = f"""
CREATE TABLE IF NOT EXISTS {TABLE_FEATURE_SNAPSHOTS} (
    ref_date    TEXT NOT NULL,
    feature_key TEXT NOT NULL,
    value       REAL,
    PRIMARY KEY (ref_date, feature_key)
)
"""

TABLE_SIGNAL_SETUPS = "signal_setups"

DDL_SIGNAL_SETUPS = f"""
CREATE TABLE IF NOT EXISTS {TABLE_SIGNAL_SETUPS} (
    instrument         TEXT    NOT NULL,
    ref_date           TEXT    NOT NULL,
    horizon_days       INTEGER NOT NULL,
    direction          TEXT    NOT NULL,
    score              REAL,
    grade              TEXT,
    published          INTEGER,
    entry              REAL,
    sl                 REAL,
    tp                 REAL,
    rr                 REAL,
    atr                REAL,
    forward_return_pct REAL,
    PRIMARY KEY (instrument, ref_date, horizon_days, direction)
)
"""
