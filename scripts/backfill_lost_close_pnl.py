#!/usr/bin/env python3
"""Bokfør ekte lukkinger fra cTrader i ``signal_log.json``.

Når boten er nede mister den lukkinger: entryen blir stående åpen i
loggen, eller den får ``exit_reason="lost-close"`` med et estimat i
stedet for fasit. Skriptet leser kontoens deals fra cTrader og fører inn
det megleren faktisk gjorde.

Hvilke entries:
  (a) ``--position-ids 1,2,3``: navngitte posisjoner, også entries som
      står åpne i loggen (closed_at=null) fordi posisjonen forsvant mens
      boten var nede.
  (b) lost-close: alle entries med ``exit_reason="lost-close"`` uten
      ``pnl_real``. Standard når ``--position-ids`` ikke er gitt. Bruk
      ``--lost-close`` sammen med ``--position-ids`` for å ta begge.

Hva som føres per posisjon:
  - netto = gross + swap + commission, summert over ALLE closing-deals
  - lukkekurs = volumvektet snitt, lukketid = siste closing-deal
  - pnl-blokka får samme felt som boten skriver (pnl_real, pips,
    pnl_ccy, gross_profit, swap, commission, backfilled). Et gammelt
    lost-close-estimat bevares i ``pnl.lost_close_est``
  - exit-årsak klassifiseres som i boten (TP/TRAIL/SL). En spesifikk
    årsak som alt står i loggen beholdes; bare gjetninger erstattes
    (lost-close, og MANUAL_OR_TRAIL/BACKFILL fra eldre versjon)

Hva som IKKE røres:
  - entries som allerede har ``pnl_real`` (en ny kjøring endrer ingenting)
  - posisjoner uten closing-deal og posisjoner som fortsatt er åpne hos
    megler
  - posisjoner der volumet ikke lar seg kontrollere: åpnings-dealen
    ligger ikke i deal-lista, eller lukket volum er ulikt åpnet volum.
    Da kan en delvis lukking mangle i summen
  - ``daily_loss_state.json`` og ``pnl.daily_loss_added``
  Alt dette rapporteres, ikke gjettes.

Volumkontroll:
  En posisjon bokføres bare når lukket volum er lik åpnet volum i
  deal-lista. Skannet starter 12 timer før eldste åpningstid i loggen.
  For entries boten la til ved reconcile (``signal.reconciled``) er
  loggens tid adopsjonstiden, ikke åpningstiden — flytt starten bakover
  med ``--scan-from 2026-05-01`` så åpnings-dealen kommer med.
  ``--allow-volume-mismatch ID,ID`` bokfører navngitte posisjoner uten
  kontroll, når summen er sjekket mot kontoen på annen måte.

Bruk (boten må være stoppet — to økter mot samme konto kolliderer, og
boten skriver loggen). Kjør som brukeren som eier boten, ikke med sudo:
    systemctl --user stop bedrock-bot.service
    ~/bedrock/.venv/bin/python ~/bedrock/scripts/backfill_lost_close_pnl.py
    ~/bedrock/.venv/bin/python ~/bedrock/scripts/backfill_lost_close_pnl.py --apply
    systemctl --user start bedrock-bot.service

Skriptet nekter når boten kjører (systemd-enheten, eller en prosess
«python -m bedrock.bot» startet for hånd), og når det ikke lar seg
avgjøre fordi systemd ikke svarer. ``--assume-bot-stopped`` slipper
gjennom det siste tilfellet. Med ``--apply`` sjekkes det på nytt rett
før skriving.

Uten ``--apply`` er det tørrkjøring: én linje per posisjon og sum per
gruppe skrives ut, ingenting lagres. Også tørrkjøringen åpner en økt mot
megler. ``--apply`` tar først en tidsstemplet backup ved siden av loggen
og skriver atomisk.

Kontroll mot kontoen med ``--expect-sum`` (kan gjentas):
    --expect-sum '17525801,17525802=20357.03'
    --expect-sum 'lost-close,17260893=-18544:3000'     # toleranse 3000
Bommer en gruppe på forventet sum, eller mangler et medlem bokføring,
avslutter skriptet med kode 5 uten å skrive.
Etter ``--apply`` er de bokførte entryene ikke lenger lost-close. Ordet
``lost-close`` treffer dem da ikke, og samme kommando en gang til gir
kode 5 uten å skrive. Kontroller i stedet med id-ene tørrkjøringen skrev
ut («position_ids i gruppa»).

Avslutningskoder: 0 ok, 1 feil i logg eller skriving, 2 ugyldige
argumenter, 3 boten kjører eller det lar seg ikke avgjøre, 4 henting fra
megler feilet, 5 forventet sum avviker.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ctrader_open_api import Client, EndPoints, TcpProtocol
from ctrader_open_api.messages import OpenApiCommonMessages_pb2, OpenApiMessages_pb2
from twisted.internet import reactor
from twisted.internet.error import ReactorNotRunning

# Sett opp PYTHONPATH så bedrock-modulen kan importeres
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from bedrock.bot.config import load_bot_config  # noqa: E402
from bedrock.bot.ctrader_client import CtraderCredentials, load_credentials_from_env  # noqa: E402

# Delt med boten, så skript og bot regner beløp, tid og pips likt.
from bedrock.bot.exit import (  # noqa: E402
    _LOG_TS_FORMAT,
    _PIP_MAP,
    _close_deal_amounts,
    _parse_log_ts,
)
from bedrock.config.secrets import DEFAULT_SECRETS_PATH, load_secrets  # noqa: E402

log = logging.getLogger("backfill_lost_close")

# ctrader-open-api har ingen type-stubs; proto-klassene lages ved import.
_common: Any = OpenApiCommonMessages_pb2
_oa: Any = OpenApiMessages_pb2
_reactor: Any = reactor

# ─────────────────────────────────────────────────────────────
# Konstanter
# ─────────────────────────────────────────────────────────────

LOG_PATH = Path.home() / "bedrock" / "data" / "bot" / "signal_log.json"
BOT_UNIT = "bedrock-bot.service"
# systemd-tilstander der bot-prosessen kan holde en økt mot megler.
_BOT_RUNNING_STATES = frozenset({"active", "activating", "reloading", "deactivating"})
BOT_MODULE = "bedrock.bot"  # boten startes som «python -m bedrock.bot»
_PROC_ROOT = Path("/proc")

LOST_CLOSE = "lost-close"
GROUP_IDS = "position-ids"
GROUP_LOST = LOST_CLOSE

# Årsaker som er gjetninger (boten ved reconcile, eller eldre versjon av
# dette skriptet). De erstattes; alt annet er spesifikt og beholdes.
_GUESSED_REASONS = frozenset({LOST_CLOSE, "MANUAL_OR_TRAIL", "BACKFILL"})
# Boten lar resultatet stå for disse uansett fortegn på PnL.
_FIXED_RESULT_REASONS = frozenset({"GEO-SPIKE", "KILL"})

# cTrader gir maks én uke per deal-forespørsel; 6 dager gir margin.
_CHUNK = timedelta(days=6)
# Loggens åpningstid skrives etter fill. Start før, så åpnings-dealen kommer med.
_OPEN_MARGIN = timedelta(hours=12)
_END_MARGIN = timedelta(hours=1)  # slingring mellom klokkene
_MAX_ROWS = 1000  # deals per svar; svarer megler hasMore, deles vinduet
_CONNECT_TIMEOUT_SEC = 30  # til tilkoblingen er oppe
_REQUEST_TIMEOUT_SEC = 30  # per forespørsel
_SESSION_TIMEOUT_SEC = 300  # hele megler-økten
_STOP_DELAY_SEC = 0.5  # la frakoblingen gå ut før reactor stoppes
_SYSTEMCTL_TIMEOUT_SEC = 10
DEFAULT_SUM_TOLERANCE = 0.05  # --expect-sum uten egen toleranse
_PRICE_DECIMALS = 5  # som entry/stop/t1 i loggen
_MONEY_EPS = 0.005  # under ett øre regnes som likt
_FLOAT_EPS = 1e-9  # avrundingsstøy i flyttall
_SCAN_FROM_FORMAT = "%Y-%m-%d"  # --scan-from, UTC midnatt
# Tempfiler ved siden av loggen. «.tmp» dekkes av data/bot/*.tmp i .gitignore.
_TMP_PREFIX = "signal_log_"
_TMP_SUFFIX = ".tmp"

# Pip-størrelse leses ut av pips boten selv har logget (se infer_pip_sizes):
# forholdet må ligge innen ±25 % av en kjent størrelse, og minst to
# entries for instrumentet må være enige.
_PIP_CANDIDATES: tuple[float, ...] = tuple(sorted(set(_PIP_MAP.values())))
_PIP_MATCH_BAND = 1.25
_PIP_MIN_SAMPLES = 2

ST_BOOK = "bokføres"
ST_REAL = "allerede ekte"
ST_NO_DEAL = "ingen closing-deal"
ST_OPEN = "åpen hos megler"
ST_PARTIAL = "delvis lukket"
ST_NO_OPEN_DEAL = "åpnings-deal ikke funnet"
ST_OVER_CLOSED = "lukket mer enn åpnet"
ST_NOT_IN_LOG = "ikke i loggen"
ST_DUPLICATE = "flere logg-entries"
ST_BAD_TS = "ugyldig åpningstid"
# Volumet lar seg ikke kontrollere: en delvis lukking kan mangle i summen.
_UNVERIFIED_STATUSES = frozenset({ST_PARTIAL, ST_NO_OPEN_DEAL, ST_OVER_CLOSED})

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BOT_RUNNING = 3
EXIT_BROKER = 4
EXIT_EXPECT = 5


class BrokerError(RuntimeError):
    """Henting fra megler feilet eller ble ufullstendig."""


class LogChangedError(RuntimeError):
    """Loggen ble endret av noen andre mens skriptet kjørte."""


# ─────────────────────────────────────────────────────────────
# Datatyper
# ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class BrokerSnapshot:
    """Det skriptet trenger fra megler: alle deals i tidsrommet og hvilke
    posisjoner som er åpne nå."""

    deals: list[Any]
    open_position_ids: frozenset[int]


FetchFn = Callable[[int, int], BrokerSnapshot]


@dataclass(frozen=True)
class Target:
    position_id: int
    index: int  # plass i loggens entries-liste
    group: str


@dataclass(frozen=True)
class CloseSummary:
    """Alle closing-deals for én posisjon, summert."""

    position_id: int
    n_deals: int
    gross: float
    swap: float
    commission: float
    net: float
    close_price: float  # volumvektet
    last_price: float  # siste closing-deal, brukes til exit-årsak
    closed_at: datetime | None  # siste closing-deal
    closed_volume: int
    opened_volume: int | None  # None = ingen åpnings-deal i deal-lista


@dataclass
class Row:
    """Én linje i rapporten. `updated` er ny entry; None = entryen røres ikke."""

    position_id: int
    group: str
    status: str
    instrument: str = "?"
    direction: str = "?"
    summary: CloseSummary | None = None
    old_pnl: float | None = None
    result: str | None = None
    exit_reason: str | None = None
    counted: float | None = None  # beløpet loggen viser for posisjonen etter --apply
    index: int | None = None
    updated: dict[str, Any] | None = None
    differs: bool = False  # allerede ekte i loggen, men megler sier noe annet
    lost_close: bool = False  # står som lost-close uten pnl_real i loggen
    note: str = ""


@dataclass(frozen=True)
class Expectation:
    label: str
    position_ids: frozenset[int]
    lost_close: bool
    amount: float
    tolerance: float


@dataclass(frozen=True)
class ExpectResult:
    expectation: Expectation
    total: float
    members: int
    missing: tuple[int, ...]  # medlemmer uten bokført beløp
    ok: bool


# ─────────────────────────────────────────────────────────────
# Logg-oppslag
# ─────────────────────────────────────────────────────────────


def _signal(entry: dict[str, Any]) -> dict[str, Any]:
    sig = entry.get("signal")
    return sig if isinstance(sig, dict) else {}


def _pnl(entry: dict[str, Any]) -> dict[str, Any]:
    pnl = entry.get("pnl")
    return pnl if isinstance(pnl, dict) else {}


def _num(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _position_id(entry: dict[str, Any]) -> int | None:
    pid = _signal(entry).get("position_id")
    if isinstance(pid, bool):
        return None
    if isinstance(pid, int):
        return pid
    if isinstance(pid, str) and pid.isdigit():
        return int(pid)
    return None


def _ts_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _is_lost_close(entry: dict[str, Any]) -> bool:
    return entry.get("exit_reason") == LOST_CLOSE and not _pnl(entry).get("pnl_real")


def _row_for(entry: dict[str, Any], position_id: int, group: str) -> Row:
    sig = _signal(entry)
    old = _pnl(entry).get("pnl_usd")
    return Row(
        position_id,
        group,
        "",
        instrument=str(sig.get("instrument") or "?"),
        direction=str(sig.get("direction") or "?"),
        old_pnl=_num(old) if isinstance(old, (int, float)) else None,
        lost_close=_is_lost_close(entry),
    )


def select_targets(
    entries: Sequence[dict[str, Any]], position_ids: Sequence[int], include_lost_close: bool
) -> tuple[list[Target], list[Row]]:
    """Velg entries som skal kontrolleres mot megler.

    Returnerer (targets, problemer). En posisjon med flere logg-entries
    eller uten lesbar åpningstid tas ikke med — den rapporteres.
    """
    by_pid: dict[int, list[int]] = defaultdict(list)
    for i, e in enumerate(entries):
        pid = _position_id(e)
        if pid is not None:
            by_pid[pid].append(i)

    targets: list[Target] = []
    problems: list[Row] = []
    seen: set[int] = set()

    def _add(pid: int, group: str) -> None:
        seen.add(pid)
        idxs = by_pid.get(pid, [])
        if not idxs:
            problems.append(Row(pid, group, ST_NOT_IN_LOG))
            return
        entry = entries[idxs[0]]
        row = _row_for(entry, pid, group)
        if len(idxs) > 1:
            row.status = ST_DUPLICATE
            row.note = f"{len(idxs)} entries — kjør merge_duplicate_log_entries.py først"
            problems.append(row)
        elif _parse_log_ts(entry.get("timestamp")) is None:
            row.status = ST_BAD_TS
            problems.append(row)
        else:
            targets.append(Target(pid, idxs[0], group))

    for pid in position_ids:
        if pid not in seen:
            _add(pid, GROUP_IDS)
    if include_lost_close:
        without_id = 0
        for e in entries:
            if not _is_lost_close(e):
                continue
            pid = _position_id(e)
            if pid is None:
                without_id += 1
            elif pid not in seen:
                _add(pid, GROUP_LOST)
        if without_id:
            log.warning(
                "%d lost-close-entries uten position_id kan ikke kontrolleres mot megler",
                without_id,
            )
    return targets, problems


def parse_scan_from(text: str) -> datetime:
    """Tolk ``--scan-from``: en dato, regnet som UTC midnatt."""
    try:
        parsed = datetime.strptime(text.strip(), _SCAN_FROM_FORMAT)
    except ValueError:
        raise ValueError(f"ugyldig dato {text!r} — bruk ÅÅÅÅ-MM-DD") from None
    return parsed.replace(tzinfo=timezone.utc)


def scan_range(
    entries: Sequence[dict[str, Any]],
    targets: Sequence[Target],
    now: datetime,
    scan_from: datetime | None = None,
) -> tuple[int, int]:
    """Tidsrom (ms) som dekker alle targets fra åpning til nå.

    `scan_from` kan flytte starten bakover, aldri framover: en senere
    start ville bare skjult åpnings-deals.
    """
    opened = [_parse_log_ts(entries[t.index].get("timestamp")) for t in targets]
    start = min(o for o in opened if o is not None) - _OPEN_MARGIN
    if scan_from is not None:
        start = min(start, scan_from)
    return _ts_ms(start), _ts_ms(now + _END_MARGIN)


def split_windows(from_ms: int, to_ms: int, chunk_ms: int) -> list[tuple[int, int]]:
    """Del tidsrommet i vinduer cTrader godtar. Naboer deler grensepunkt;
    samme deal i to vinduer telles én gang (deal-id)."""
    windows: list[tuple[int, int]] = []
    cur = from_ms
    while cur < to_ms:
        nxt = min(cur + chunk_ms, to_ms)
        windows.append((cur, nxt))
        cur = nxt
    return windows


# ─────────────────────────────────────────────────────────────
# Deals → sum per posisjon
# ─────────────────────────────────────────────────────────────


def _closed_volume(deal: Any) -> int:
    """Volumet denne closing-dealen lukket.

    Dealens eget fylte volum, samme felt som åpnet volum regnes fra —
    volumkontrollen sammenligner da likt med likt. `closedVolume` i
    detaljene brukes bare når det fylte volumet mangler.
    """
    return int(deal.filledVolume or deal.closePositionDetail.closedVolume or 0)


def summarize_deals(deals: Iterable[Any]) -> dict[int, CloseSummary]:
    """Summer alle closing-deals per posisjon. Samme deal telles én gang."""
    closes: dict[int, dict[int, Any]] = defaultdict(dict)
    opened: dict[int, dict[int, int]] = defaultdict(dict)
    for deal in deals:
        pid = int(deal.positionId)
        if deal.HasField("closePositionDetail"):
            closes[pid][int(deal.dealId)] = deal
        elif int(deal.filledVolume) > 0:
            # En avvist åpnings-deal (fylt volum 0) åpnet ingenting.
            opened[pid][int(deal.dealId)] = int(deal.filledVolume)

    out: dict[int, CloseSummary] = {}
    for pid, by_id in closes.items():
        ordered = sorted(by_id.values(), key=lambda d: (int(d.executionTimestamp), int(d.dealId)))
        gross = swap = commission = 0.0
        volume = priced_volume = 0
        price_x_volume = 0.0
        for deal in ordered:
            g, s, c = _close_deal_amounts(deal)
            gross, swap, commission = gross + g, swap + s, commission + c
            vol = _closed_volume(deal)
            volume += vol
            price = float(deal.executionPrice)
            if price > 0:
                priced_volume += vol
                price_x_volume += price * vol
        last = ordered[-1]
        last_price = float(last.executionPrice)
        exec_ms = int(last.executionTimestamp)
        opened_by_id = opened.get(pid)
        out[pid] = CloseSummary(
            position_id=pid,
            n_deals=len(ordered),
            gross=gross,
            swap=swap,
            commission=commission,
            net=round(gross + swap + commission, 2),
            close_price=price_x_volume / priced_volume if priced_volume > 0 else last_price,
            last_price=last_price,
            closed_at=(
                datetime.fromtimestamp(exec_ms / 1000, tz=timezone.utc) if exec_ms > 0 else None
            ),
            closed_volume=volume,
            opened_volume=sum(opened_by_id.values()) if opened_by_id else None,
        )
    return out


# ─────────────────────────────────────────────────────────────
# Bokføring av én entry
# ─────────────────────────────────────────────────────────────


def classify_close(direction: str, entry: float, stop: float, t1: float, exec_price: float) -> str:
    """Exit-årsak fra fill-pris vs SL/T1. Samme regel som boten
    (`ExitEngine._classify_server_close`); en test holder de to like.

    Loggen har stoppen fra åpning. Ble den flyttet senere, kan en
    stopp-lukking nærmere T1 enn åpnings-stoppen bli lest som TP —
    samme begrensning som botens egen lost-close-patch."""
    if not exec_price or not entry:
        return "SL"
    mult = 1 if direction.lower() == "buy" else -1
    profit = (exec_price - entry) * mult
    if t1 and t1 > 0 and stop and abs(exec_price - t1) < abs(exec_price - stop):
        return "TP"
    if profit > 0:
        return "TRAIL"  # SL flyttet i pluss (BE / server-trail)
    return "SL"


def infer_pip_sizes(entries: Sequence[dict[str, Any]]) -> dict[str, float]:
    """Pip-størrelse per instrument, lest ut av pips boten selv har logget.

    Boten regner pips fra symbolets desimaler hos megler. Skriptet har
    ikke de metadataene, men |close − entry| / |pips| i tidligere
    entries gir samme størrelse. Flertallet avgjør per instrument.
    """
    votes: dict[str, Counter[float]] = defaultdict(Counter)
    for e in entries:
        sig, pnl = _signal(e), _pnl(e)
        instrument = sig.get("instrument")
        pips, close, entry_price = (
            _num(pnl.get("pips")),
            _num(pnl.get("close_price")),
            _num(sig.get("entry")),
        )
        if not instrument or not pips or not close or not entry_price or close == entry_price:
            continue
        ratio = abs(close - entry_price) / abs(pips)
        for cand in _PIP_CANDIDATES:
            if cand / _PIP_MATCH_BAND <= ratio <= cand * _PIP_MATCH_BAND:
                votes[str(instrument)][cand] += 1
                break
    sizes: dict[str, float] = {}
    for instrument, counter in votes.items():
        size, n = counter.most_common(1)[0]
        if n >= _PIP_MIN_SAMPLES:
            sizes[instrument] = size
    return sizes


def book_entry(
    entry: dict[str, Any], s: CloseSummary, *, account_ccy: str, pip_size: float | None
) -> dict[str, Any]:
    """Ny entry med ekte lukking ført inn. Originalen endres ikke.

    Feltene følger `ExitEngine._patch_log_lost_close` i boten. Daglig
    tap (`daily_loss_added`) røres ikke: telleren gjelder dagen tapet
    ble lagt til, og skriptet rører ikke `daily_loss_state.json`.
    """
    if s.closed_at is None:
        raise ValueError(f"pos {s.position_id}: closing-deal uten tidspunkt")
    new = copy.deepcopy(entry)
    sig = _signal(new)
    direction = str(sig.get("direction") or "").lower()
    entry_price = _num(sig.get("entry"))
    old_reason = entry.get("exit_reason")

    pnl = _pnl(new)
    pnl.pop("pnl_real_partial", None)  # delsummen ligger i closing-dealene
    if s.close_price > 0:
        pnl["close_price"] = round(s.close_price, _PRICE_DECIMALS)
        if pip_size and entry_price:
            mult = 1 if direction == "buy" else -1
            pnl["pips"] = round((s.close_price - entry_price) * mult / pip_size, 1)
        else:
            pnl.pop("pips", None)  # gammelt estimat passer ikke ny kurs
    if old_reason == LOST_CLOSE:
        pnl.setdefault("lost_close_est", pnl.get("pnl_usd"))
    pnl["pnl_usd"] = s.net
    pnl["pnl_real"] = True
    pnl["pnl_ccy"] = account_ccy
    pnl["gross_profit"] = round(s.gross, 2)
    pnl["swap"] = round(s.swap, 2)
    pnl["commission"] = round(s.commission, 2)
    pnl["backfilled"] = True

    if isinstance(old_reason, str) and old_reason and old_reason not in _GUESSED_REASONS:
        reason = old_reason
    else:
        # Som boten: årsaken leses av siste closing-deal, ikke snittkursen.
        reason = classify_close(
            direction, entry_price, _num(sig.get("stop")), _num(sig.get("t1")), s.last_price
        )
    if reason in _FIXED_RESULT_REASONS and entry.get("result"):
        result = entry["result"]
    else:
        result = "win" if s.net > 0 else ("loss" if s.net < 0 else "managed")

    new["closed_at"] = s.closed_at.strftime(_LOG_TS_FORMAT)
    new["result"] = result
    new["exit_reason"] = reason
    new["pnl"] = pnl
    return new


def volume_problem(s: CloseSummary) -> tuple[str, str] | None:
    """(status, detalj) når lukket volum ikke lar seg kontrollere mot åpnet.

    Summen er bare fasit når deal-lista dekker hele posisjonens liv.
    Mangler åpnings-dealen, eller er lukket volum ulikt åpnet, kan en
    tidligere delvis lukking ligge utenfor skannet. None = volumet stemmer.
    """
    if s.opened_volume is None:
        return ST_NO_OPEN_DEAL, ""
    if s.closed_volume < s.opened_volume:
        return ST_PARTIAL, f"lukket volum {s.closed_volume} av {s.opened_volume}"
    if s.closed_volume > s.opened_volume:
        return ST_OVER_CLOSED, f"lukket volum {s.closed_volume}, åpnet {s.opened_volume}"
    return None


def build_rows(
    entries: Sequence[dict[str, Any]],
    targets: Sequence[Target],
    summaries: dict[int, CloseSummary],
    open_position_ids: frozenset[int],
    *,
    account_ccy: str,
    pip_sizes: dict[str, float],
    allow_volume_mismatch: frozenset[int] = frozenset(),
) -> list[Row]:
    """Avgjør per target om entryen kan bokføres, og bygg ny entry.

    `allow_volume_mismatch`: posisjoner som bokføres selv om volumet
    ikke lar seg kontrollere (uttrykkelig overstyring per posisjon).
    """
    rows: list[Row] = []
    for t in targets:
        entry = entries[t.index]
        s = summaries.get(t.position_id)
        row = _row_for(entry, t.position_id, t.group)
        row.summary = s
        row.index = t.index
        rows.append(row)

        if _pnl(entry).get("pnl_real"):
            # Allerede bokført med ekte tall — røres aldri, men avvik vises.
            row.status = ST_REAL
            row.result = entry.get("result")
            row.exit_reason = entry.get("exit_reason")
            row.counted = row.old_pnl
            if s is None:
                row.note = "ingen closing-deal i tidsrommet"
            elif row.old_pnl is None or abs(s.net - row.old_pnl) > _MONEY_EPS:
                row.differs = True
                row.note = f"megler sier {s.net:+.2f}"
            continue
        if t.position_id in open_position_ids:
            row.status = ST_OPEN
            continue
        if s is None or s.closed_at is None:
            row.status = ST_NO_DEAL
            continue
        problem = volume_problem(s)
        if problem is not None and t.position_id not in allow_volume_mismatch:
            # Ikke kontrollert = ikke bokført. pnl_real ville gjort tallet til fasit.
            row.status, row.note = problem
            if row.status == ST_NO_OPEN_DEAL and _signal(entry).get("reconciled"):
                row.note = "reconcile-entry: loggens tid er adopsjonstiden"
            continue

        row.updated = book_entry(
            entry, s, account_ccy=account_ccy, pip_size=pip_sizes.get(row.instrument)
        )
        row.status = ST_BOOK
        row.result = row.updated["result"]
        row.exit_reason = row.updated["exit_reason"]
        row.counted = s.net
        if problem is not None:
            status, detail = problem
            row.note = f"volum ikke kontrollert, overstyrt: {status}" + (
                f", {detail}" if detail else ""
            )
    return rows


# ─────────────────────────────────────────────────────────────
# Forventede summer
# ─────────────────────────────────────────────────────────────


_UNICODE_MINUS = chr(0x2212)


def _parse_amount(text: str) -> float:
    cleaned = "".join(text.split()).replace(_UNICODE_MINUS, "-").replace("_", "")
    if "," in cleaned:
        raise ValueError(f"bruk punktum som desimaltegn: {text!r}")
    return float(cleaned)


def parse_expect_sum(spec: str, default_tolerance: float = DEFAULT_SUM_TOLERANCE) -> Expectation:
    """Tolk ``ids=beløp`` eller ``ids=beløp:toleranse``.

    ``ids`` er komma-separerte position_ids og/eller ordet ``lost-close``
    (alle valgte entries som står som lost-close uten pnl_real).
    Toleransen kan også skrives ``±``.
    """
    left, sep, right = spec.rpartition("=")
    if not sep or not left.strip() or not right.strip():
        raise ValueError(f"forventet 'ids=beløp', fikk {spec!r}")
    amount_txt, tol_txt = right, ""
    for mark in (":", "±"):
        if mark in right:
            amount_txt, tol_txt = right.split(mark, 1)
            break
    amount = _parse_amount(amount_txt)
    tolerance = _parse_amount(tol_txt) if tol_txt.strip() else default_tolerance
    if tolerance < 0:
        raise ValueError(f"toleransen kan ikke være negativ: {spec!r}")

    ids: set[int] = set()
    lost = False
    for part in (p.strip() for p in left.split(",")):
        if part == LOST_CLOSE:
            lost = True
        elif part.isdigit():
            ids.add(int(part))
        elif part:
            raise ValueError(f"ukjent medlem {part!r} i {spec!r}")
    if not ids and not lost:
        raise ValueError(f"ingen medlemmer i {spec!r}")
    return Expectation(left.strip(), frozenset(ids), lost, amount, tolerance)


def check_expectations(
    rows: Sequence[Row], expectations: Sequence[Expectation]
) -> list[ExpectResult]:
    """Sammenlign gruppesummer med forventet. En gruppe er ok bare når
    alle medlemmer har et bokført beløp og summen er innenfor toleransen."""
    results: list[ExpectResult] = []
    for exp in expectations:
        members = [
            r
            for r in rows
            if r.position_id in exp.position_ids or (exp.lost_close and r.lost_close)
        ]
        found = {r.position_id for r in members}
        missing = sorted(
            {r.position_id for r in members if r.counted is None} | (exp.position_ids - found)
        )
        total = round(sum(r.counted for r in members if r.counted is not None), 2)
        ok = not missing and abs(total - exp.amount) <= exp.tolerance + _FLOAT_EPS
        results.append(ExpectResult(exp, total, len(members), tuple(missing), ok))
    return results


# ─────────────────────────────────────────────────────────────
# Rapport
# ─────────────────────────────────────────────────────────────


def _money(value: float | None) -> str:
    return "–" if value is None else f"{value:+.2f}"


def _header(ccy: str) -> str:
    return (
        f"  {'pos_id':<9} {'instrument':<10} {'retn':<4} {'deals':>5}  {'lukket UTC':<16} "
        f"{'close-pris':>12} {'netto ' + ccy:>12} {'logget før':>12}  "
        f"{'resultat':<8} {'årsak':<14} status"
    )


def _row_line(row: Row) -> str:
    s = row.summary
    closed = s.closed_at.strftime("%Y-%m-%d %H:%M") if s and s.closed_at else "–"
    price = f"{s.close_price:.5f}" if s else "–"
    status = f"{row.status} ({row.note})" if row.note else row.status
    return (
        f"  {row.position_id:<9} {row.instrument:<10} {row.direction:<4} "
        f"{s.n_deals if s else '–':>5}  {closed:<16} {price:>12} "
        f"{_money(s.net if s else None):>12} {_money(row.old_pnl):>12}  "
        f"{row.result or '–':<8} {row.exit_reason or '–':<14} {status}"
    )


def render_report(rows: Sequence[Row], results: Sequence[ExpectResult], ccy: str) -> list[str]:
    """Én linje per posisjon, sum per gruppe og kontroll mot forventet."""
    lines: list[str] = []
    for group in (GROUP_IDS, GROUP_LOST):
        members = sorted((r for r in rows if r.group == group), key=lambda r: r.position_id)
        if not members:
            continue
        counted = [r.counted for r in members if r.counted is not None]
        n_book = sum(r.status == ST_BOOK for r in members)
        n_real = sum(r.status == ST_REAL for r in members)
        lines.append(f"Gruppe {group} — {len(members)} posisjoner")
        lines.append(_header(ccy))
        lines.extend(_row_line(r) for r in members)
        lines.append(
            f"  Sum {group}: {sum(counted):+.2f} {ccy} over {len(counted)} av {len(members)} "
            f"posisjoner ({n_book} bokføres, {n_real} allerede ekte, "
            f"{len(members) - len(counted)} uten bokføring). "
            f"Logget før: {sum(r.old_pnl or 0.0 for r in members):+.2f}"
        )
        skipped = [f"{r.position_id} ({r.status})" for r in members if r.counted is None]
        if skipped:
            lines.append(f"  Uten bokføring: {', '.join(skipped)}")
        unverified = [str(r.position_id) for r in members if r.status in _UNVERIFIED_STATUSES]
        if unverified:
            lines.append(
                f"  Volum ikke kontrollert: {', '.join(unverified)} — en delvis lukking kan "
                "mangle i summen. Flytt skannet bakover med --scan-from ÅÅÅÅ-MM-DD, eller "
                "bokfør likevel med --allow-volume-mismatch ID"
            )
        differing = [str(r.position_id) for r in members if r.differs]
        if differing:
            lines.append(f"  Loggen avviker fra megler: {', '.join(differing)}")
        if group == GROUP_LOST:
            # Etter --apply er de ikke lenger lost-close; lista trengs for senere kontroll.
            ids = ",".join(str(r.position_id) for r in members)
            lines.append(f"  position_ids i gruppa: {ids}")
        lines.append("")
    if results:
        has_lost_rows = any(r.lost_close for r in rows)
        lines.append("Kontroll mot forventet sum")
        for res in results:
            exp = res.expectation
            line = (
                f"  [{'OK' if res.ok else 'AVVIK'}] {exp.label}: forventet {exp.amount:+.2f}, "
                f"fikk {res.total:+.2f} {ccy} over {res.members} posisjoner "
                f"(avvik {res.total - exp.amount:+.2f}, toleranse {exp.tolerance:.2f})"
            )
            if res.missing:
                line += f" — uten bokføring: {', '.join(str(p) for p in res.missing)}"
            if exp.lost_close and not has_lost_rows:
                line += (
                    " — ingen lost-close-entries uten pnl_real i loggen (allerede bokført?). "
                    "Kontroller med position_ids i stedet for ordet lost-close"
                )
            lines.append(line)
        lines.append("")
    return lines


# ─────────────────────────────────────────────────────────────
# Skriving
# ─────────────────────────────────────────────────────────────


def _backup_path(path: Path, now: datetime) -> Path:
    base = path.with_suffix(path.suffix + f".bak-{now.strftime('%Y%m%dT%H%M%S')}")
    candidate, n = base, 0
    while candidate.exists():
        n += 1
        candidate = base.with_name(f"{base.name}-{n}")
    return candidate


def _write_atomic(dest: Path, data: bytes, *, stat_from: Path | None = None) -> None:
    """Skriv `data` til `dest` via en tempfil i samme mappe.

    Fila får først navnet `dest` når alt innholdet er trygt på disk
    (fsync, så os.replace). Feiler noe underveis (full disk), slettes
    tempfila, og `dest` står som før eller finnes ikke. `stat_from`:
    fil å arve tid og rettigheter fra, som shutil.copy2.
    """
    fd, tmp = tempfile.mkstemp(prefix=_TMP_PREFIX, suffix=_TMP_SUFFIX, dir=dest.parent)
    written = False
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(data)
            fp.flush()
            os.fsync(fp.fileno())
        if stat_from is not None:
            try:
                shutil.copystat(stat_from, tmp)
            except OSError as exc:
                log.warning("Fikk ikke kopiert tid og rettigheter til %s: %s", dest.name, exc)
        os.replace(tmp, dest)
        written = True
    finally:
        if not written:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def write_log(path: Path, raw: dict[str, Any], *, original: bytes, now: datetime) -> Path:
    """Ta backup og skriv loggen atomisk. Returnerer backup-stien.

    Nekter hvis fila er endret siden den ble lest — da har noen andre
    (boten) skrevet i mellomtiden, og de endringene skal ikke overskrives.
    Backupen er byte for byte det skriptet leste. Feiler backupen, blir
    ingen avkortet fil liggende under et backup-navn, og loggen røres ikke.
    """
    if path.read_bytes() != original:
        raise LogChangedError(f"{path} ble endret mens skriptet kjørte — ingenting skrevet")
    backup = _backup_path(path, now)
    _write_atomic(backup, original, stat_from=path)
    raw["last_updated"] = now.strftime(_LOG_TS_FORMAT)
    _write_atomic(path, json.dumps(raw, indent=2, ensure_ascii=False).encode("utf-8"))
    return backup


# ─────────────────────────────────────────────────────────────
# Megler-økt (kun lesing)
# ─────────────────────────────────────────────────────────────

_PT_APP_AUTH_RES = _oa.ProtoOAApplicationAuthRes().payloadType
_PT_ACCOUNT_AUTH_RES = _oa.ProtoOAAccountAuthRes().payloadType
_PT_RECONCILE_RES = _oa.ProtoOAReconcileRes().payloadType
_PT_DEAL_LIST_RES = _oa.ProtoOADealListRes().payloadType

# Meldinger som betyr at økten ikke kan fullføres.
_FAILURE_MESSAGES: dict[int, tuple[Any, str]] = {
    _oa.ProtoOAErrorRes().payloadType: (_oa.ProtoOAErrorRes, "feilsvar"),
    _common.ProtoErrorRes().payloadType: (_common.ProtoErrorRes, "feilsvar"),
    _oa.ProtoOAAccountsTokenInvalidatedEvent().payloadType: (
        _oa.ProtoOAAccountsTokenInvalidatedEvent,
        "token ugyldiggjort",
    ),
    _oa.ProtoOAClientDisconnectEvent().payloadType: (
        _oa.ProtoOAClientDisconnectEvent,
        "koblet fra av megler",
    ),
    _oa.ProtoOAAccountDisconnectEvent().payloadType: (
        _oa.ProtoOAAccountDisconnectEvent,
        "kontoen koblet fra",
    ),
}

_PHASE_CONNECT = "kobler til"
_PHASE_APP_AUTH = "app-auth"
_PHASE_ACCOUNT_AUTH = "konto-auth"
_PHASE_RECONCILE = "åpne posisjoner"
_PHASE_DEALS = "deals"
_PHASE_DONE = "ferdig"


class BrokerSession:
    """Leser åpne posisjoner og alle deals i et tidsrom fra cTrader.

    Sender aldri ordre. Én forespørsel ute av gangen. Svarer megler
    `hasMore` på et vindu, deles vinduet i to og begge halvdeler hentes
    til alt er med. Enhver feil stopper økten — et hull i deal-lista
    ville gitt feil sum.
    """

    def __init__(
        self,
        creds: CtraderCredentials,
        from_ms: int,
        to_ms: int,
        *,
        client: Any,
        on_done: Callable[[], None],
        max_rows: int = _MAX_ROWS,
        chunk_ms: int = int(_CHUNK.total_seconds() * 1000),
        request_timeout: float = _REQUEST_TIMEOUT_SEC,
    ) -> None:
        self._creds = creds
        self._client = client
        self._on_done = on_done
        self._max_rows = max_rows
        self._request_timeout = request_timeout
        self._windows: deque[tuple[int, int]] = deque(split_windows(from_ms, to_ms, chunk_ms))
        self._current: tuple[int, int] | None = None
        self._phase = _PHASE_CONNECT
        self.deals: dict[int, Any] = {}
        self.open_position_ids: set[int] = set()
        self.requests = 0
        self.error: str | None = None
        self.done = False

    def start(self) -> None:
        self._client.setConnectedCallback(self._on_connected)
        self._client.setDisconnectedCallback(self._on_disconnected)
        self._client.setMessageReceivedCallback(self._on_message)
        self._client.startService()

    def abort(self, reason: str) -> None:
        """Avbryt utenfra (tidsavbrudd). Uten virkning når økten er ferdig."""
        self._fail(reason)

    def abort_unless_connected(self, reason: str) -> None:
        """Avbryt hvis tilkoblingen ennå ikke er oppe (klienten prøver ellers evig)."""
        if self._phase == _PHASE_CONNECT:
            self._fail(reason)

    def snapshot(self) -> BrokerSnapshot:
        if self.error is not None:
            raise BrokerError(self.error)
        if not self.done:
            raise BrokerError(f"avbrutt under «{self._phase}»")
        return BrokerSnapshot(list(self.deals.values()), frozenset(self.open_position_ids))

    # ── intern flyt ──────────────────────────────────────────

    def _send(self, req: Any, what: str) -> None:
        try:
            d = self._client.send(req, responseTimeoutInSeconds=self._request_timeout)
        except Exception as exc:
            self._fail(f"{what}: sending feilet ({exc!r})")
            return
        if d is not None:
            d.addErrback(self._on_send_failed, what)

    def _on_send_failed(self, failure: Any, what: str) -> None:
        self._fail(f"{what}: ikke noe svar ({failure.value!r})")

    def _on_connected(self, _client: Any) -> None:
        if self._phase != _PHASE_CONNECT:
            return
        self._phase = _PHASE_APP_AUTH
        req = _oa.ProtoOAApplicationAuthReq()
        req.clientId = self._creds.client_id
        req.clientSecret = self._creds.client_secret
        self._send(req, _PHASE_APP_AUTH)

    def _on_disconnected(self, _client: Any, reason: Any) -> None:
        if not self.done:
            # Twisted gir en Failure; teksten holder, ikke hele repr-en.
            describe = getattr(reason, "getErrorMessage", None)
            text = describe() if callable(describe) else str(reason)
            self._fail(f"frakoblet under «{self._phase}»: {text}")

    def _on_message(self, _client: Any, msg: Any) -> None:
        if self.done:
            return
        try:
            self._dispatch(msg)
        except Exception as exc:
            log.exception("[MEGLER] Uventet feil i meldingshåndtering")
            self._fail(f"uventet feil under «{self._phase}»: {exc!r}")

    def _dispatch(self, msg: Any) -> None:
        pt = msg.payloadType
        if pt in _FAILURE_MESSAGES:
            cls, label = _FAILURE_MESSAGES[pt]
            err = cls()
            err.ParseFromString(msg.payload)
            details = [
                str(getattr(err, name))
                for name in ("errorCode", "description", "reason")
                if getattr(err, name, "")
            ]
            self._fail(f"{label} under «{self._phase}»: {' — '.join(details) or 'uten detaljer'}")
        elif pt == _PT_APP_AUTH_RES and self._phase == _PHASE_APP_AUTH:
            self._phase = _PHASE_ACCOUNT_AUTH
            req = _oa.ProtoOAAccountAuthReq()
            req.ctidTraderAccountId = self._creds.account_id
            req.accessToken = self._creds.access_token
            self._send(req, _PHASE_ACCOUNT_AUTH)
        elif pt == _PT_ACCOUNT_AUTH_RES and self._phase == _PHASE_ACCOUNT_AUTH:
            self._phase = _PHASE_RECONCILE
            req = _oa.ProtoOAReconcileReq()
            req.ctidTraderAccountId = self._creds.account_id
            self._send(req, _PHASE_RECONCILE)
        elif pt == _PT_RECONCILE_RES and self._phase == _PHASE_RECONCILE:
            res = _oa.ProtoOAReconcileRes()
            res.ParseFromString(msg.payload)
            self.open_position_ids = {int(p.positionId) for p in res.position}
            log.info("[MEGLER] %d åpne posisjoner hos megler", len(self.open_position_ids))
            self._phase = _PHASE_DEALS
            self._next_window()
        elif pt == _PT_DEAL_LIST_RES and self._phase == _PHASE_DEALS and self._current is not None:
            res = _oa.ProtoOADealListRes()
            res.ParseFromString(msg.payload)
            self._on_deals(res)

    def _next_window(self) -> None:
        if not self._windows:
            log.info(
                "[MEGLER] Ferdig: %d deals lest med %d forespørsler", len(self.deals), self.requests
            )
            self._finish()
            return
        self._current = self._windows.popleft()
        from_ms, to_ms = self._current
        req = _oa.ProtoOADealListReq()
        req.ctidTraderAccountId = self._creds.account_id
        req.fromTimestamp = from_ms
        req.toTimestamp = to_ms
        req.maxRows = self._max_rows
        self.requests += 1
        self._send(req, f"deal-liste {_fmt_ms(from_ms)}..{_fmt_ms(to_ms)}")

    def _on_deals(self, res: Any) -> None:
        window = self._current
        self._current = None
        if window is None:
            return
        for deal in res.deal:
            self.deals[int(deal.dealId)] = deal
        from_ms, to_ms = window
        log.info(
            "[MEGLER] %s..%s: %d deals%s",
            _fmt_ms(from_ms),
            _fmt_ms(to_ms),
            len(res.deal),
            " (flere finnes — deler vinduet)" if res.hasMore else "",
        )
        if res.hasMore:
            if to_ms - from_ms <= 1:
                self._fail(f"over {self._max_rows} deals i samme millisekund ({_fmt_ms(from_ms)})")
                return
            mid = (from_ms + to_ms) // 2
            # Halvdelene deler midtpunktet; deal-id hindrer dobbelttelling.
            self._windows.appendleft((mid, to_ms))
            self._windows.appendleft((from_ms, mid))
        self._next_window()

    def _finish(self) -> None:
        self._phase = _PHASE_DONE
        self.done = True
        self._on_done()

    def _fail(self, reason: str) -> None:
        if self.done:
            return
        self.error = reason
        log.error("[MEGLER] %s", reason)
        self.done = True
        self._on_done()


def _fmt_ms(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _stop_reactor() -> None:
    try:
        _reactor.stop()
    except ReactorNotRunning:
        pass  # allerede stoppet (frakobling eller Ctrl-C)


def _load_credentials() -> CtraderCredentials:
    # load_secrets muterer ikke os.environ — sett selv (samme mønster som bot-oppstart).
    if DEFAULT_SECRETS_PATH.exists():
        for key, value in load_secrets(DEFAULT_SECRETS_PATH).items():
            os.environ.setdefault(key, value)
    return load_credentials_from_env()


def fetch_from_broker(from_ms: int, to_ms: int) -> BrokerSnapshot:
    """Koble til cTrader (demo), les åpne posisjoner og deals, koble fra."""
    try:
        creds = _load_credentials()
    except RuntimeError as exc:
        raise BrokerError(f"cTrader-credentials mangler: {exc}") from exc
    client = Client(EndPoints.PROTOBUF_DEMO_HOST, EndPoints.PROTOBUF_PORT, TcpProtocol)

    def _done() -> None:
        try:
            client.stopService()
        except Exception as exc:
            log.warning("[MEGLER] Frakobling feilet: %s", exc)
        _reactor.callLater(_STOP_DELAY_SEC, _stop_reactor)

    session = BrokerSession(creds, from_ms, to_ms, client=client, on_done=_done)
    _reactor.callLater(
        _CONNECT_TIMEOUT_SEC,
        session.abort_unless_connected,
        f"ingen tilkobling etter {_CONNECT_TIMEOUT_SEC} s",
    )
    _reactor.callLater(
        _SESSION_TIMEOUT_SEC, session.abort, f"tidsavbrudd etter {_SESSION_TIMEOUT_SEC} s"
    )
    log.info(
        "Kobler til %s:%s — leser deals %s..%s",
        EndPoints.PROTOBUF_DEMO_HOST,
        EndPoints.PROTOBUF_PORT,
        _fmt_ms(from_ms),
        _fmt_ms(to_ms),
    )
    session.start()
    _reactor.run()
    return session.snapshot()


def systemd_bot_state() -> bool | None:
    """True/False fra systemd (brukerenheten). None når systemd ikke svarer."""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", BOT_UNIT],
            capture_output=True,
            text=True,
            timeout=_SYSTEMCTL_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Kunne ikke spørre systemd om %s: %s", BOT_UNIT, exc)
        return None
    state = proc.stdout.strip()
    if not state:
        log.warning("Fikk ikke status for %s fra systemd: %s", BOT_UNIT, proc.stderr.strip())
        return None
    return state in _BOT_RUNNING_STATES


def _is_bot_cmdline(argv: Sequence[str]) -> bool:
    """Er dette kommandolinjen til boten («python -m bedrock.bot …»)?"""
    for i, arg in enumerate(argv):
        if arg == f"-m{BOT_MODULE}":
            return True
        if arg == "-m" and i + 1 < len(argv) and argv[i + 1] == BOT_MODULE:
            return True
    return False


def find_bot_processes(proc_root: Path = _PROC_ROOT) -> list[int] | None:
    """PID-er som kjører boten, lest fra /proc. None når /proc ikke kan leses.

    Trenger ikke brukerbussen (virker under sudo og cron), og ser også
    en bot startet for hånd utenfor systemd.
    """
    try:
        names = os.listdir(proc_root)
    except OSError as exc:
        log.warning("Kunne ikke lese %s: %s", proc_root, exc)
        return None
    own = os.getpid()
    pids: list[int] = []
    for name in names:
        if not name.isdigit() or int(name) == own:
            continue
        try:
            raw = (proc_root / name / "cmdline").read_bytes()
        except OSError:
            continue  # prosessen forsvant mellom listing og lesing
        argv = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        if _is_bot_cmdline(argv):
            pids.append(int(name))
    return sorted(pids)


def bot_is_running() -> bool | None:
    """Kjører boten? True/False, eller None når det ikke lar seg avgjøre.

    To kilder: systemd-enheten og prosesslista. Én positiv kilde er nok
    til «kjører». «Stoppet» krever svar fra systemd — uten det kan
    enheten stå i restart-pause uten prosess og starte igjen straks.
    """
    by_systemd = systemd_bot_state()
    pids = find_bot_processes()
    if pids:
        log.info("Bot-prosess funnet: pid %s", ", ".join(str(p) for p in pids))
        return True
    return by_systemd


def bot_is_stopped(assume_stopped: bool) -> bool:
    """True når det er trygt å gå videre. Ukjent status stopper kjøringen
    med mindre operatøren har bekreftet med --assume-bot-stopped."""
    running = bot_is_running()
    if running:
        log.error("%s kjører — stopp boten først.", BOT_UNIT)
        return False
    if running is None:
        if not assume_stopped:
            log.error(
                "Vet ikke om %s kjører (systemd svarer ikke). Kjør som brukeren som eier "
                "boten, ikke med sudo eller fra cron — eller bekreft at den er stoppet "
                "med --assume-bot-stopped.",
                BOT_UNIT,
            )
            return False
        log.warning(
            "Vet ikke om %s kjører — fortsetter fordi --assume-bot-stopped er gitt.", BOT_UNIT
        )
    return True


def owned_by_caller(path: Path) -> bool:
    """Eies fila av brukeren som kjører skriptet?

    Under sudo ville --apply etterlatt loggen eid av root med 0600, og
    da kan ikke boten lese den.
    """
    return path.stat().st_uid == os.geteuid()


def account_currency() -> str:
    """Kontovaluta slik boten leser den (bot.yaml → sizing.account_currency)."""
    path = os.environ.get("BEDROCK_BOT_CONFIG") or REPO_ROOT / "config" / "bot.yaml"
    return (load_bot_config(path).reloadable.sizing.account_currency or "USD").upper()


# ─────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument(
        "--log-path", type=Path, default=LOG_PATH, help="Sti til loggen (default %(default)s)."
    )
    ap.add_argument("--apply", action="store_true", help="Skriv endringer (default tørrkjøring)")
    ap.add_argument(
        "--position-ids",
        action="append",
        default=[],
        metavar="ID,ID",
        help=(
            "Komma-separerte position_ids. Velger disse entryene (også de som står "
            "åpne i loggen) i stedet for lost-close-seleksjonen. Kan gjentas."
        ),
    )
    ap.add_argument(
        "--lost-close",
        action="store_true",
        help="Ta også med alle lost-close-entries uten pnl_real når --position-ids er gitt.",
    )
    ap.add_argument(
        "--expect-sum",
        action="append",
        default=[],
        metavar="IDS=BELØP[:TOL]",
        help=(
            "Forventet nettosum for en gruppe, f.eks. '123,456=20357.03' eller "
            "'lost-close,789=-18544:3000'. Uten egen toleranse gjelder "
            f"{DEFAULT_SUM_TOLERANCE}. Avvik stopper kjøringen uten å skrive. Kan gjentas."
        ),
    )
    ap.add_argument(
        "--scan-from",
        metavar="ÅÅÅÅ-MM-DD",
        help=(
            "Les deals fra denne datoen (UTC). Flytter bare starten bakover; standard er "
            "12 timer før eldste åpningstid blant de valgte entryene. Trengs når "
            "åpnings-dealen ligger før loggens tid, som for entries lagt til ved reconcile."
        ),
    )
    ap.add_argument(
        "--allow-volume-mismatch",
        action="append",
        default=[],
        metavar="ID,ID",
        help=(
            "Bokfør disse posisjonene selv om volumet ikke lar seg kontrollere "
            "(åpnings-deal ikke funnet, eller lukket volum ulikt åpnet). En delvis lukking "
            "kan da mangle i summen. Kan gjentas."
        ),
    )
    ap.add_argument(
        "--assume-bot-stopped",
        action="store_true",
        help=(
            "Fortsett når systemd ikke svarer og det derfor ikke lar seg avgjøre om boten "
            "kjører. Uten virkning når boten faktisk er funnet kjørende."
        ),
    )
    return ap


def _parse_position_ids(values: Sequence[str]) -> list[int]:
    ids: list[int] = []
    for value in values:
        for part in (p.strip() for p in value.split(",")):
            if not part:
                continue
            if not part.isdigit():
                raise ValueError(f"ugyldig position_id {part!r}")
            if int(part) not in ids:
                ids.append(int(part))
    return ids


def main(
    argv: list[str] | None = None,
    *,
    fetch: FetchFn | None = None,
    now: datetime | None = None,
) -> int:
    """Kjør skriptet. `fetch` og `now` er for tester; default er megler og klokka."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = _build_parser()
    args = ap.parse_args(argv)
    try:
        position_ids = _parse_position_ids(args.position_ids)
        allow_mismatch = frozenset(_parse_position_ids(args.allow_volume_mismatch))
        expectations = [parse_expect_sum(spec) for spec in args.expect_sum]
        scan_from = parse_scan_from(args.scan_from) if args.scan_from else None
    except ValueError as exc:
        ap.error(str(exc))
    log_path: Path = args.log_path

    def clock() -> datetime:
        return now or datetime.now(timezone.utc)

    if not log_path.exists():
        log.error("Logg mangler: %s", log_path)
        return EXIT_ERROR
    # Bytes, ikke tekst: backupen skal bli nøyaktig det som ble lest.
    original = log_path.read_bytes()
    try:
        raw = json.loads(original)
    except ValueError as exc:  # ugyldig JSON eller ugyldig UTF-8
        log.error("Loggen er ikke gyldig JSON (%s): %s", log_path, exc)
        return EXIT_ERROR
    entries = raw.get("entries") if isinstance(raw, dict) else None
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        log.error("Loggen mangler en liste «entries»: %s", log_path)
        return EXIT_ERROR
    if args.apply and not owned_by_caller(log_path):
        log.error(
            "%s eies av en annen bruker enn den som kjører skriptet. Kjør som eieren, "
            "ikke med sudo — ellers kan ikke boten lese loggen etterpå. Ingenting gjort.",
            log_path,
        )
        return EXIT_ERROR

    include_lost = args.lost_close or not position_ids
    targets, problems = select_targets(entries, position_ids, include_lost)
    selected = {t.position_id for t in targets} | set(position_ids)
    for exp in expectations:
        unknown = sorted(exp.position_ids - selected)
        if unknown:
            log.error("--expect-sum %s: ikke valgt med --position-ids: %s", exp.label, unknown)
            return EXIT_ERROR
        if exp.lost_close and not include_lost:
            log.error("--expect-sum %s bruker lost-close — legg til --lost-close", exp.label)
            return EXIT_ERROR
    not_selected = sorted(allow_mismatch - selected)
    if not_selected:
        log.error("--allow-volume-mismatch: ikke blant de valgte posisjonene: %s", not_selected)
        return EXIT_ERROR

    ccy = account_currency()
    snapshot = BrokerSnapshot([], frozenset())
    scanned = "ikke spurt (ingen entries å kontrollere)"
    if targets:
        from_ms, to_ms = scan_range(entries, targets, clock(), scan_from)
        if scan_from is not None and _ts_ms(scan_from) > from_ms:
            log.info(
                "--scan-from er senere enn eldste åpning i loggen — skanner fra %s UTC.",
                _fmt_ms(from_ms),
            )
        if not bot_is_stopped(args.assume_bot_stopped):
            log.error("Ingen økt mot megler åpnet. Ingenting gjort.")
            return EXIT_BOT_RUNNING
        try:
            snapshot = (fetch or fetch_from_broker)(from_ms, to_ms)
        except BrokerError as exc:
            log.error("Henting fra megler feilet: %s — ingenting skrevet.", exc)
            return EXIT_BROKER
        scanned = (
            f"{len(snapshot.deals)} deals lest {_fmt_ms(from_ms)}..{_fmt_ms(to_ms)} UTC, "
            f"{len(snapshot.open_position_ids)} åpne posisjoner"
        )

    rows = problems + build_rows(
        entries,
        targets,
        summarize_deals(snapshot.deals),
        snapshot.open_position_ids,
        account_ccy=ccy,
        pip_sizes=infer_pip_sizes(entries),
        allow_volume_mismatch=allow_mismatch,
    )
    results = check_expectations(rows, expectations)

    print(f"Logg: {log_path} ({len(entries)} entries)")
    print(f"Megler: {scanned}")
    print()
    for line in render_report(rows, results, ccy):
        print(line)

    changed = {r.index: r.updated for r in rows if r.index is not None and r.updated is not None}
    if any(not res.ok for res in results):
        print("FORVENTET SUM AVVIKER — ingenting skrevet.")
        return EXIT_EXPECT
    if not changed:
        print("Ingen entries å endre — ingenting skrevet.")
        return EXIT_OK
    if not args.apply:
        print(f"TØRRKJØRING — {len(changed)} entries ville blitt endret. Kjør med --apply.")
        return EXIT_OK

    # Boten kan ha startet mens skriptet hentet deals. Sjekk på nytt før skriving.
    if not bot_is_stopped(args.assume_bot_stopped):
        print("Boten må være stoppet når loggen skrives — ingenting skrevet.")
        return EXIT_BOT_RUNNING
    for index, updated in changed.items():
        entries[index] = updated
    try:
        backup = write_log(log_path, raw, original=original, now=clock())
    except LogChangedError as exc:
        log.error("%s", exc)
        return EXIT_ERROR
    except OSError as exc:
        # os.replace er atomisk: feiler skrivingen, står loggen som før.
        log.error("Skriving feilet (%s) — loggen er uendret.", exc)
        return EXIT_ERROR
    print(f"Skrev {len(changed)} entries til {log_path}. Backup: {backup}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
