# pyright: reportAttributeAccessIssue=false
# pandas-stubs har dårlig dekning av itertuples() (NamedTuple med dynamiske
# attributter). Konsekvent false-positive.

"""Web-UI endpoints (Fase 9 runde 1 sessions 47-50).

Serverer `web/index.html` + `web/assets/*` + JSON-APIer som UI-et
fetcher. Inngang:

    GET /                          → index.html
    GET /assets/<path>             → static asset

    # Session 47 — Skipsloggen
    GET /api/ui/trade_log          → liste av trade-entries
    GET /api/ui/trade_log/summary  → KPI-aggregat (trades/wins/pnl/win-rate)

    # Session 48 — Financial setups
    GET /api/ui/setups/financial   → setups fra signals.json, score-sortert

    # Fremtidige (runde 1):
    GET /api/ui/setups/agri        → agri_signals.json (session 49)
    GET /api/ui/pipeline_health    → Kartrommet (session 50)

Data-kilder:
- Skipsloggen: `config.trade_log_path` (ExitEngine-skrevet)
- Financial setups: `config.signals_path` (orchestrator via /push-alert)
- Agri setups: `config.agri_signals_path` (samme men agri)

Fraværende fil behandles graceful som tom liste. Ugyldig JSON logges
som warning og returnerer tom liste — UI må ikke breake ved første
gangs oppstart.
"""

from __future__ import annotations

import json
import logging
import queue
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
from flask import Blueprint, Response, abort, current_app, jsonify, send_from_directory

from bedrock.signal_server.config import ServerConfig
from bedrock.signal_server.database import open_store
from bedrock.signal_server.file_watcher import FileEvent

log = logging.getLogger("bedrock.signal_server.ui")

ui_bp = Blueprint("ui", __name__)


def _config() -> ServerConfig:
    return current_app.extensions["bedrock_config"]


def _web_root() -> Path:
    return _config().web_root.resolve()


def _read_trade_log() -> dict[str, Any]:
    """Les trade-log-filen. Fraværende eller ugyldig fil → tom struktur.

    Feilen logges, men UI-et får alltid en gyldig respons slik at
    førstegangs-oppstart (før bot har kjørt første trade) ikke breaker
    UI-en.
    """
    path = _config().trade_log_path
    if not path.exists():
        return {"entries": [], "last_updated": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            log.warning("[UI] trade_log top-level ikke dict: %r", type(data))
            return {"entries": [], "last_updated": None}
        entries = data.get("entries", [])
        if not isinstance(entries, list):
            log.warning("[UI] trade_log entries ikke list: %r", type(entries))
            entries = []
        return {
            "entries": entries,
            "last_updated": data.get("last_updated"),
        }
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("[UI] trade_log lese-feil: %s", exc)
        return {"entries": [], "last_updated": None}


_ESTIMATE_CURRENCY = "USD"


def _pnl_currency(pnl: dict[str, Any], account_currency: str) -> str:
    """Valutaen `pnl_usd` står i. Navnet på feltet er eldre enn kontoen.

    Meglerens tall er i kontoens valuta. De kjennes på `pnl_real`, eller på
    `gross_profit` når de er etterfylt. Til og med 3. september 2026 førte
    boten egne anslag i USD, uten å skrive valutaen i loggen.
    """
    if pnl.get("pnl_ccy"):
        return str(pnl["pnl_ccy"])
    from_broker = pnl.get("pnl_real") or "gross_profit" in pnl
    return account_currency if from_broker else _ESTIMATE_CURRENCY


def _with_pnl_currency(entry: dict[str, Any], account_currency: str) -> dict[str, Any]:
    """Handelen slik den står i loggen, med `pnl_ccy` fylt inn der den mangler."""
    pnl = entry.get("pnl")
    if not pnl:
        return entry
    return {**entry, "pnl": {**pnl, "pnl_ccy": _pnl_currency(pnl, account_currency)}}


def _sum_pnl(entries: list[dict[str, Any]]) -> tuple[float, int]:
    """Summen i kontoens valuta, og antall beløp i annen valuta som er utelatt."""
    account_currency = _config().account_currency
    total, left_out = 0.0, 0
    for entry in entries:
        pnl = entry.get("pnl") or {}
        amount = pnl.get("pnl_usd")
        if not isinstance(amount, (int, float)):
            continue
        if _pnl_currency(pnl, account_currency) == account_currency:
            total += amount
        else:
            left_out += 1
    return round(total, 2), left_out


def _iso_time(logged: str) -> str:
    """Tiden i loggen («2026-12-29 08:40 timezone.utc») som ISO 8601."""
    try:
        parsed = datetime.strptime(logged, "%Y-%m-%d %H:%M timezone.utc")
    except ValueError:
        return logged
    return parsed.replace(tzinfo=timezone.utc).isoformat()


def _last_closed_trade(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Handelen som ble lukket sist, eller None når ingen er lukket.

    Loggen er sortert på når handlene ble åpnet, så den øverste lukkede er
    ikke alltid den siste.
    """
    closed = [e for e in entries if e.get("closed_at")]
    if not closed:
        return None
    last = max(closed, key=lambda e: e["closed_at"])
    signal = last.get("signal") or {}
    pnl = last.get("pnl") or {}
    return {
        "instrument": signal.get("instrument"),
        "direction": signal.get("direction"),
        "horizon": signal.get("horizon"),
        "result": last.get("result"),
        "pnl_usd": pnl.get("pnl_usd"),
        "currency": _pnl_currency(pnl, _config().account_currency),
        "closed_at": _iso_time(last["closed_at"]),
    }


# ─────────────────────────────────────────────────────────────
# Static: index.html + assets
# ─────────────────────────────────────────────────────────────


@ui_bp.get("/")
def index() -> Response:
    root = _web_root()
    index_path = root / "index.html"
    if not index_path.exists():
        abort(404, description=f"index.html ikke funnet i {root}")
    return send_from_directory(root, "index.html")


@ui_bp.get("/widget")
def widget() -> Response:
    """Kompakt status-widget for desktop-overvåking (session 2026-05-26).

    Serveres som en standalone-side `web/widget.html` som poller
    `/api/ui/widget` hvert 30s for bot-status, dagens P&L, publiserte
    setups, og pipeline-helse. Brukes via Edge/Brave `--app=`-modus
    for chromeless vindu ved login (`~/.config/autostart/
    bedrock-widget.desktop`).
    """
    root = _web_root()
    widget_path = root / "widget.html"
    if not widget_path.exists():
        abort(404, description=f"widget.html ikke funnet i {root}")
    return send_from_directory(root, "widget.html")


@ui_bp.get("/admin")
def admin() -> Response:
    """Admin-rule-editor (Fase 9 runde 3 session 54).

    Skjult URL — ikke linket fra index.html. Bruker når den via direkte
    URL og oppgir `BEDROCK_ADMIN_CODE` i kode-gaten. Selve HTML-en er
    public; alle skrive-handlinger går mot `/admin/rules`-endepunktene
    som krever `X-Admin-Code`-header. PLAN § 10.5.
    """
    root = _web_root()
    admin_path = root / "admin.html"
    if not admin_path.exists():
        abort(404, description=f"admin.html ikke funnet i {root}")
    return send_from_directory(root, "admin.html")


@ui_bp.get("/assets/<path:subpath>")
def assets(subpath: str) -> Response:
    assets_root = _web_root() / "assets"
    if not assets_root.exists():
        abort(404, description="assets-mappe ikke funnet")
    return send_from_directory(assets_root, subpath)


# ─────────────────────────────────────────────────────────────
# API: /api/ui/trade_log (+ /summary)
# ─────────────────────────────────────────────────────────────


@ui_bp.get("/api/ui/trade_log")
def trade_log() -> Response:
    """Returner alle trade-entries, nyeste først.

    Ingen filtrering i runde 1 — UI-et sorterer/filtrerer klientside.
    Query-param `limit` (heltall) kutter listen til første N entries
    (entries er allerede nyeste-først fra log-writer). Handler som fortsatt
    er åpne, er med uansett. `pnl_ccy` fylles inn der loggen mangler den, så
    UI-et kan vise riktig valuta.
    """
    data = _read_trade_log()
    from flask import request

    limit_str = request.args.get("limit")
    entries = data["entries"]
    if limit_str:
        try:
            limit = int(limit_str)
            if limit > 0:
                still_open = [e for e in entries[limit:] if e.get("result") is None]
                entries = entries[:limit] + still_open
        except ValueError:
            pass  # Ignorer ugyldig limit
    account_currency = _config().account_currency
    return jsonify(
        {
            "entries": [_with_pnl_currency(e, account_currency) for e in entries],
            "last_updated": data["last_updated"],
            "total_count": len(data["entries"]),
        }
    )


@ui_bp.get("/api/ui/trade_log/summary")
def trade_log_summary() -> Response:
    """KPI-aggregat over hele trade-loggen.

    Returnerer antall trades, win/loss/managed-fordeling, total PnL i
    kontoens valuta (`currency`) og win-rate. `pnl_left_out` er antall
    handler som bare har et anslag i USD og ikke er med i summen. Fersk
    start → alle null.
    """
    data = _read_trade_log()
    entries = data["entries"]

    total = len(entries)
    open_trades = sum(1 for e in entries if e.get("result") is None)
    closed = [e for e in entries if e.get("result") is not None]
    wins = sum(1 for e in closed if e.get("result") == "win")
    losses = sum(1 for e in closed if e.get("result") == "loss")
    managed = sum(1 for e in closed if e.get("result") == "managed")

    total_pnl, left_out = _sum_pnl(closed)

    closed_count = len(closed)
    win_rate = round(wins / closed_count, 3) if closed_count > 0 else 0.0

    return jsonify(
        {
            "total": total,
            "open": open_trades,
            "closed": closed_count,
            "wins": wins,
            "losses": losses,
            "managed": managed,
            "total_pnl_usd": total_pnl,
            "currency": _config().account_currency,
            "pnl_left_out": left_out,
            "win_rate": win_rate,
            "last_updated": data["last_updated"],
        }
    )


# ─────────────────────────────────────────────────────────────
# Widget-API (session 2026-05-26): kompakt status for desktop-widget
# ─────────────────────────────────────────────────────────────


def _today_utc_iso_date() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _read_widget_monitor() -> dict[str, Any]:
    """Les dagens monitor-rapport for pipeline-helse.

    Filen ligger i `data/_meta/monitor_<YYYY-MM-DD>.json`. Fraværende
    fil → ukjent status (widget viser grå indikator i stedet for å
    breake).
    """
    today = _today_utc_iso_date()
    path = _config().data_root / "_meta" / f"monitor_{today}.json"
    if not path.exists():
        return {"overall_ok": None, "detail": "ingen monitor-rapport i dag enda"}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        checks = data.get("checks", [])
        first_red = next((c for c in checks if not c.get("ok")), None)
        return {
            "overall_ok": data.get("overall_ok"),
            "detail": first_red.get("detail") if first_red else "alle sjekker OK",
            "generated_utc": data.get("generated_utc"),
        }
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("[WIDGET] monitor lese-feil: %s", exc)
        return {"overall_ok": None, "detail": f"feil: {exc}"}


def _read_widget_signals() -> dict[str, Any]:
    """Les `signals_bot.json` for published setups + top 3 by grade.

    Same fil som boten leser. published=true → bot vurderer entry.
    Top 3 sorteres etter grade (A+ > A > B > C) deretter score desc.
    """
    path = _config().signals_bot_path
    if not path.exists():
        return {"n_published": 0, "n_total": 0, "top3": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("[WIDGET] signals_bot lese-feil: %s", exc)
        return {"n_published": 0, "n_total": 0, "top3": []}
    if not isinstance(raw, list):
        return {"n_published": 0, "n_total": 0, "top3": []}
    published = [it for it in raw if isinstance(it, dict) and it.get("published")]
    top = sorted(
        published,
        key=lambda it: (_GRADE_RANK.get(it.get("grade") or "", 99), -(it.get("score") or 0)),
    )[:3]
    return {
        "n_published": len(published),
        "n_total": len(raw),
        "top3": [
            {
                "instrument": it.get("instrument"),
                "direction": it.get("direction"),
                "horizon": it.get("horizon"),
                "grade": it.get("grade"),
                "score": round(it.get("score") or 0, 2),
            }
            for it in top
        ],
    }


def _read_widget_pnl_today(trade_log: dict[str, Any]) -> dict[str, Any]:
    """Aggreger trade-log: P&L i dag (UTC), åpne posisjoner, siste close."""
    today = _today_utc_iso_date()
    entries = trade_log.get("entries", [])

    closed = [e for e in entries if e.get("closed_at")]
    closed_today = [e for e in closed if e["closed_at"].startswith(today)]
    pnl_today, left_out_today = _sum_pnl(closed_today)
    pnl_total, left_out_total = _sum_pnl(closed)

    return {
        "currency": _config().account_currency,
        "pnl_today_usd": pnl_today,
        "pnl_today_left_out": left_out_today,
        "closes_today": len(closed_today),
        "wins_today": sum(1 for e in closed_today if e.get("result") == "win"),
        "losses_today": sum(1 for e in closed_today if e.get("result") == "loss"),
        "pnl_total_usd": pnl_total,
        "pnl_total_left_out": left_out_total,
    }


def _read_widget_bot_status(trade_log: dict[str, Any]) -> dict[str, Any]:
    """Bot-status: kjører? siste close? open count?

    bedrock-server kjører som system-service (root) og kan ikke spørre
    --user systemctl direkte. Vi bruker pgrep -f på modul-pathen
    `bedrock.bot` i stedet; det fungerer på tvers av root/user.
    """
    import shutil
    import subprocess

    status = "unknown"
    if shutil.which("pgrep"):
        try:
            result = subprocess.run(
                ["pgrep", "-f", "python.*bedrock\\.bot"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            status = "active" if result.returncode == 0 and result.stdout.strip() else "inactive"
        except (subprocess.TimeoutExpired, OSError) as exc:
            log.debug("[WIDGET] pgrep call feilet: %s", exc)

    entries = trade_log.get("entries", [])
    open_count = sum(1 for e in entries if not e.get("closed_at"))

    return {
        "service_status": status,
        "open_positions": open_count,
        "last_close": _last_closed_trade(entries),
    }


@ui_bp.get("/api/ui/widget")
def widget_payload() -> Response:
    """Komprimert status-payload for desktop-widget. Poll-friendly (~30s)."""
    tl = _read_trade_log()
    return jsonify(
        {
            "ts": datetime.now(timezone.utc).isoformat(),
            "bot": _read_widget_bot_status(tl),
            "pnl": _read_widget_pnl_today(tl),
            "signals": _read_widget_signals(),
            "monitor": _read_widget_monitor(),
        }
    )


# ─────────────────────────────────────────────────────────────
# Decision-log: parser bot-journal for dagens entry-evalueringer
# ─────────────────────────────────────────────────────────────

# Regex for å hente setup_id (12-hex) og horizon fra log-linjer.
import re  # noqa: E402

_RE_SETUP_ID = re.compile(r"\b([0-9a-f]{12})\b")
_BLOCK_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("sl_spread", re.compile(r"\[SL-SPREAD BLOKKERT\]")),
    ("agri_spread", re.compile(r"\[AGRI\].*(spread for vid|spreaden kan ikke vurderes)")),
    ("agri_session", re.compile(r"\[AGRI\].*utenfor session")),
    ("agri_positions", re.compile(r"\[AGRI\].*(agri-posisjoner aktive|subgroup)")),
    ("cooldown", re.compile(r"\[COOLDOWN\].*tap")),
    ("news", re.compile(r"\[FILTER\].*blackout")),
    (
        "order_failed",
        re.compile(
            r"\[ORDRE\].*IKKE sendt|\[ORDRE FEIL\] Fjerner|\[LIMIT .*fjerner state"
            r"|\[ORDRE UTEN SVAR\].*ingen posisjon"
        ),
    ),
]
# Boten fører hver posisjon i handelsloggen én gang, også når svaret fra megleren
# ble borte og den fant posisjonen etterpå.
_RE_OPENED = re.compile(r"\[TRADE-LOG\] \w+ (åpnet|lagt til via reconcile)")
_RE_ENTRY_TAG = re.compile(r" bedrock\.bot\.entry: \[([^\]]+)\]")
# Avslag der boten ikke skriver at den blokkerer.
_REFUSING_TAGS = {"FILTER", "MONDAY GAP", "ENTRY-GUARD", "FEIL"}


def _block_reason(line: str) -> str | None:
    """Hvorfor boten sa nei, eller None når linja ikke er et avslag.

    Avslag som ikke står i lista, får navnet boten skriver i klammene, f.eks.
    SAMME-RETNING. Slik telles også en ny sperre i boten, så lenge den skriver
    at den blokkerer.
    """
    for reason, pattern in _BLOCK_PATTERNS:
        if pattern.search(line):
            return reason
    tag = _RE_ENTRY_TAG.search(line)
    if tag and (tag.group(1) in _REFUSING_TAGS or "blokker" in line.lower()):
        return tag.group(1).removesuffix(" BLOKKERT")
    return None


def _read_bot_journal_today() -> list[str]:
    """Last dagens bot-journal-linjer via journalctl.

    Dagen er botens, som begynner ved midnatt UTC. Da nullstiller boten også
    dagens tap.

    Bruker `_SYSTEMD_USER_UNIT=bedrock-bot.service`-filter fordi
    server-prosessen kjører som root og må eksplisitt peke på pc-
    brukerens user-unit (ikke `--user`-flagg som krever XDG_RUNTIME_DIR).
    """
    import subprocess

    try:
        result = subprocess.run(
            [
                "journalctl",
                "_SYSTEMD_USER_UNIT=bedrock-bot.service",
                "--since",
                f"{_today_utc_iso_date()} 00:00:00 UTC",
                "--no-pager",
                "-q",
            ],
            capture_output=True,
            text=True,
            timeout=8,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        log.warning("[DECISIONS] journalctl utilgjengelig: %s", exc)
        return []
    if result.returncode != 0:
        return []
    return result.stdout.splitlines()


def _parse_decisions(journal_lines: list[str], signals_bot: list[dict]) -> dict[str, Any]:
    """Aggreger journal-linjer til per-setup statistikk.

    Et forsøk begynner med [ALERT], og blir prisen stående i sonen, prøver
    boten igjen hvert kvarter. Noen avslag gjentar den uten å prøve på nytt, så
    det samme avslaget telles én gang per forsøk. `opened` er posisjoner
    boten har ført i handelsloggen.

    Returns:
        {
          "totals": {"alerts": N, "confirmed": N, "blocked": N, "opened": N},
          "block_reasons": {"sl_spread": N, "agri_spread": N, ...},
          "loss_limit_hit": "03:30" når boten har stoppet for dagen, ellers None,
          "per_setup": [
            {"setup_id": "...", "instrument": "Corn", "direction": "sell",
             "horizon": "SWING", "alerts": N, "confirmed": N, "blocked": N,
             "opened": N, "last_block_reason": "sl_spread" (etter siste
             åpning), "last_seen": "..."},
            ...
          ]
        }
    """
    # Bygg setup_id → metadata-lookup fra signals_bot.json
    id_to_meta: dict[str, dict] = {}
    for it in signals_bot:
        if not isinstance(it, dict):
            continue
        setup_outer = it.get("setup")
        if isinstance(setup_outer, dict):
            sid = setup_outer.get("setup_id")
            if sid:
                id_to_meta[sid] = {
                    "instrument": it.get("instrument", "?"),
                    "direction": it.get("direction", "?"),
                    "horizon": (it.get("horizon") or "?").upper(),
                    "grade": it.get("grade"),
                    "score": it.get("score"),
                }

    per_setup: dict[str, dict] = {}
    totals = {"alerts": 0, "confirmed": 0, "blocked": 0, "opened": 0}
    block_reasons: dict[str, int] = {}
    counted: set[tuple[str, str]] = set()
    loss_limit_hit: str | None = None

    def _ensure(sid: str) -> dict:
        if sid not in per_setup:
            meta = id_to_meta.get(sid, {})
            per_setup[sid] = {
                "setup_id": sid,
                "instrument": meta.get("instrument", "?"),
                "direction": meta.get("direction", "?"),
                "horizon": meta.get("horizon", "?"),
                "grade": meta.get("grade"),
                "score": meta.get("score"),
                "alerts": 0,
                "confirmed": 0,
                "blocked": 0,
                "opened": 0,
                "last_block_reason": None,
                "last_seen": None,
            }
        return per_setup[sid]

    for line in journal_lines:
        # Tidspunktet står først: "May 26 11:30:31 host python[..]: ..."
        if "[DAGLIG TAP] Grense" in line:
            loss_limit_hit = loss_limit_hit or line[7:12]
        elif "[RESET] Daglig tap nullstilt" in line:
            loss_limit_hit = None

        m = _RE_SETUP_ID.search(line)
        if not m:
            continue
        sid = m.group(1)

        reason = None
        if "[ALERT]" in line and "entry_zone" in line:
            counter = "alerts"
            counted = {c for c in counted if c[0] != sid}
            loss_limit_hit = None  # boten ser ikke etter nye handler når den er stoppet
        elif "[BEKREFTET]" in line and "✅" in line:
            counter = "confirmed"
        elif _RE_OPENED.search(line):
            counter = "opened"
        elif (reason := _block_reason(line)) and (sid, reason) not in counted:
            counter = "blocked"
            counted.add((sid, reason))
            block_reasons[reason] = block_reasons.get(reason, 0) + 1
        else:
            continue

        entry = _ensure(sid)
        entry[counter] += 1
        totals[counter] += 1
        entry["last_seen"] = line[:15]
        if reason or counter == "opened":
            entry["last_block_reason"] = reason

    # Ordrene først, så setupene det har skjedd mest med. Widgeten viser de øverste.
    rows = sorted(
        per_setup.values(), key=lambda r: (r["opened"], r["alerts"] + r["blocked"]), reverse=True
    )
    return {
        "totals": totals,
        "block_reasons": block_reasons,
        "loss_limit_hit": loss_limit_hit,
        "per_setup": rows,
        "n_setups_seen": len(rows),
    }


@ui_bp.get("/api/ui/decisions")
def decisions_payload() -> Response:
    """Aggregert beslutnings-log for dagens bot-aktivitet.

    Parser bot-journal og krysser med signals_bot.json for å vise hvert
    setup som har blitt evaluert: hvor mange ganger pris matchet entry-
    zone, hvor mange ganger bekreftelses-mønsteret traff, hvor mange
    ganger en safety-gate blokkerte, og om noen ble eksekvert.
    """
    journal_lines = _read_bot_journal_today()
    signals_bot: list[dict] = []
    sb_path = _config().signals_bot_path
    if sb_path.exists():
        try:
            raw = json.loads(sb_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                signals_bot = raw
        except (json.JSONDecodeError, OSError):
            pass
    decisions = _parse_decisions(journal_lines, signals_bot)
    return jsonify({"ts": datetime.now(timezone.utc).isoformat(), **decisions})


# ─────────────────────────────────────────────────────────────
# Setups-endepunkter (sessions 48-49)
# ─────────────────────────────────────────────────────────────


# Sortering: grade A+ > A > B > C > D+, så score desc. Ukjente grades
# havner bakerst.
_GRADE_RANK = {"A+": 0, "A": 1, "B": 2, "C": 3, "D": 4}


def _grade_key(entry: dict) -> int:
    return _GRADE_RANK.get(entry.get("grade") or "", 99)


# Asset-klasser som hører hjemme i agri-fanen. Speiler
# `_AGRI_ASSET_CLASSES` i `cli/signals_all.py`. Defensiv filter slik at
# finans-fanen aldri viser softs/grains selv om signals.json blir skrevet
# uten --split (f.eks. ved manuelle CLI-kall).
_AGRI_ASSET_CLASSES = frozenset({"grains", "softs"})


def _read_signals_list(path: Path) -> list[dict]:
    """Les en signals.json-liste (financial eller agri).

    Returnerer rå dict-liste (ikke Pydantic-validert — UI-laget
    behandler felt som valgfrie). Fraværende eller korrupt fil →
    tom liste + warning-log.
    """
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            log.warning("[UI] %s top-level ikke list: %r", path, type(data))
            return []
        return [row for row in data if isinstance(row, dict)]
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("[UI] %s lese-feil: %s", path, exc)
        return []


def _setups_response(
    entries: list[dict],
    *,
    limit_str: str | None,
    include_unpublished: bool = False,
) -> Response:
    """Filter invalidated + (default) unpublished + sorter + valgfri limit.

    Invalidated-signaler skjules alltid fra UI. Default skjules også
    `published=False` — disse er signaler hvor scoring ikke møtte
    publish-terskel. UI viser kun publiserte (handelsbare) signaler.
    Send `?include_unpublished=1` for å se alt (debug/admin-bruk).

    Sortering: grade-rank asc (A+ først), så score desc.
    """
    visible = [e for e in entries if not e.get("invalidated")]
    if not include_unpublished:
        # Default: skjul ikke-publiserte (de møtte ikke score-floor).
        visible = [e for e in visible if e.get("published") is True]
    visible.sort(key=lambda e: (_grade_key(e), -float(e.get("score") or 0.0)))

    if limit_str:
        try:
            limit = int(limit_str)
            if limit > 0:
                visible = visible[:limit]
        except ValueError:
            pass

    return jsonify(
        {
            "setups": visible,
            "total_count": len(entries),
            "visible_count": len(visible),
        }
    )


@ui_bp.get("/api/ui/setups/financial")
def setups_financial() -> Response:
    """Financial setups (fx/metals/energy/indices/crypto).

    Leser `config.signals_path`. Default skjuler ikke-publiserte
    setups (`published=False`); send `?include_unpublished=1` for
    debug-visning. Invalidated-signaler skjules alltid. Agri-asset-
    klasser (softs/grains) filtreres alltid bort uansett hva fila
    inneholder — agri vises kun via /api/ui/setups/agri.
    """
    from flask import request

    entries = _read_signals_list(_config().signals_path)
    entries = [e for e in entries if e.get("asset_class") not in _AGRI_ASSET_CLASSES]
    include_unpub = request.args.get("include_unpublished", "").lower() in ("1", "true", "yes")
    return _setups_response(
        entries,
        limit_str=request.args.get("limit"),
        include_unpublished=include_unpub,
    )


@ui_bp.get("/api/ui/setups/agri")
def setups_agri() -> Response:
    """Agri setups (grains/softs). Samme kontrakt som financial,
    leser `config.agri_signals_path`. Filtrerer alltid til kun
    softs/grains (defensiv mot pollution fra ikke-split skriving)."""
    from flask import request

    entries = _read_signals_list(_config().agri_signals_path)
    entries = [e for e in entries if e.get("asset_class") in _AGRI_ASSET_CLASSES]
    include_unpub = request.args.get("include_unpublished", "").lower() in ("1", "true", "yes")
    return _setups_response(
        entries,
        limit_str=request.args.get("limit"),
        include_unpublished=include_unpub,
    )


# ─────────────────────────────────────────────────────────────
# News intel (Sentiment-fane, sub-fase 12.5+ session 114)
# ─────────────────────────────────────────────────────────────


@ui_bp.get("/api/ui/news_intel")
def news_intel() -> Response:
    """Returner siste news_intel-artikler gruppert per kategori.

    Query-params:
        category: 'gold'/'silver'/etc — filter til én kategori.
        days: int (default 7) — kun artikler nyere enn N dager.
        limit: int (default 60) — total cap på rader returnert.

    Response:
        {
          "categories": [
            {"id": "gold", "label": "Gull", "count": N, "articles": [...]},
            ...
          ],
          "total": <int>,
          "as_of": "<iso>"
        }
    """
    from datetime import datetime, timedelta, timezone

    from flask import jsonify, request

    cfg = _config()
    store = open_store(cfg.db_path)

    days_str = request.args.get("days", "7")
    limit_str = request.args.get("limit", "60")
    category = request.args.get("category")
    try:
        days = max(1, int(days_str))
    except (TypeError, ValueError):
        days = 7
    try:
        limit = max(1, int(limit_str))
    except (TypeError, ValueError):
        limit = 60

    from_ts = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")

    df = store.get_news_intel(
        category=category,
        from_event_ts=from_ts,
        last_n=limit,
    )

    # Norske labels for kategorier (UI-visning)
    _category_labels = {
        "gold": "Gull",
        "silver": "Sølv",
        "copper": "Kobber",
        "oil": "Olje",
        "gas": "Gass",
        "grains": "Korn",
        "softs": "Bløte råvarer",
        "geopolitics": "Geopolitikk",
        "agri_weather": "Landbruk & vær",
    }

    grouped: dict[str, list[dict[str, Any]]] = {k: [] for k in _category_labels}
    if not df.empty:
        for row in df.itertuples(index=False):
            cat = str(row.category)
            if cat not in grouped:
                grouped[cat] = []
            grouped[cat].append(
                {
                    "url": row.url,
                    "title": row.title,
                    "source": row.source if not pd.isna(row.source) else None,
                    "event_ts": row.event_ts.isoformat()
                    if hasattr(row.event_ts, "isoformat")
                    else str(row.event_ts),
                    "category": cat,
                    "query_id": row.query_id,
                    "sentiment_label": (
                        row.sentiment_label if not pd.isna(row.sentiment_label) else None
                    ),
                    "disruption_score": (
                        float(row.disruption_score) if not pd.isna(row.disruption_score) else None
                    ),
                }
            )

    categories = [
        {
            "id": cat_id,
            "label": _category_labels.get(cat_id, cat_id),
            "count": len(grouped[cat_id]),
            "articles": grouped[cat_id],
        }
        for cat_id in _category_labels
    ]

    return jsonify(
        {
            "categories": categories,
            "total": len(df) if not df.empty else 0,
            "as_of": datetime.now(timezone.utc).isoformat(),
        }
    )


@ui_bp.get("/api/ui/crypto_sentiment")
def crypto_sentiment() -> Response:
    """Returner siste crypto-sentiment-snapshot + F&G-historikk.

    Query-params:
        history_days: int (default 30) — historikk-vindu for F&G-trend.

    Response:
        {
          "as_of": "<iso>",
          "fng": {"latest": <int>, "label": <str>, "history": [int, ...]},
          "market": {
            "btc_dominance": <float>,
            "eth_dominance": <float>,
            "total_mcap_usd": <float>,
            "total_mcap_chg24h_pct": <float>
          },
          "available": <bool>
        }

    Felter er null hvis indikator mangler i DB (tom DB → available=False).
    """
    from datetime import datetime, timezone

    from flask import jsonify, request

    cfg = _config()
    store = open_store(cfg.db_path)

    history_str = request.args.get("history_days", "30")
    try:
        history_days = max(7, min(int(history_str), 365))
    except (TypeError, ValueError):
        history_days = 30

    available = store.has_crypto_sentiment()

    # F&G — siste verdi + history_days dagers serie
    fng_latest: float | None = None
    fng_history: list[float] = []
    fng_label: str | None = None
    try:
        fng_series = store.get_crypto_sentiment("crypto_fng", last_n=history_days)
        if not fng_series.empty:
            fng_latest = float(fng_series.iloc[-1])
            fng_history = [float(v) for v in fng_series.values]
            # Klassifisering basert på alternative.me-buckets
            fng_label = _classify_fng(fng_latest)
    except KeyError:
        pass

    # Market dominance + mcap — kun siste verdi
    def _latest(indicator: str) -> float | None:
        try:
            s = store.get_crypto_sentiment(indicator, last_n=1)
            return float(s.iloc[-1]) if not s.empty else None
        except KeyError:
            return None

    market = {
        "btc_dominance": _latest("btc_dominance"),
        "eth_dominance": _latest("eth_dominance"),
        "total_mcap_usd": _latest("total_mcap_usd"),
        "total_mcap_chg24h_pct": _latest("total_mcap_chg24h_pct"),
    }

    return jsonify(
        {
            "as_of": datetime.now(timezone.utc).isoformat(),
            "available": available,
            "fng": {
                "latest": fng_latest,
                "label": fng_label,
                "history": fng_history,
            },
            "market": market,
        }
    )


def _classify_fng(value: float) -> str:
    """Klassifiser Fear & Greed-verdi (0..100) per alternative.me-buckets."""
    if value < 25:
        return "Extreme Fear"
    if value < 45:
        return "Fear"
    if value < 55:
        return "Neutral"
    if value < 75:
        return "Greed"
    return "Extreme Greed"


# ─────────────────────────────────────────────────────────────
# Pipeline-helse (Kartrommet, session 50)
# ─────────────────────────────────────────────────────────────


# Hardkodet gruppering av fetchere for UI-visning. Matcher PLAN § 10.4
# (Core / Bot-priser / CFTC / Ekstern COT / Fundamentals / Sektor / Geo).
# Fetchere som ikke finnes i mappingen havner i "Other"-gruppen.
_FETCHER_GROUPS: dict[str, str] = {
    "prices": "Core",
    "cot_disaggregated": "CFTC",
    "cot_legacy": "CFTC",
    "fundamentals": "Fundamentals",
    "enso": "Fundamentals",
    "weather": "Geo",
    "wasde": "USDA",
    "crop_progress": "USDA",
    # Sub-fase 12.5+ session 113: bdi → shipping (Baltic-suite-rebrand)
    "shipping": "Shipping",
    # Sub-fase 12.5+ session 105 (ADR-007/008):
    "calendar_ff": "Calendar",
    # Sub-fase 12.5+ session 106 (ADR-007/008): ICE COT.
    "cot_ice": "Ekstern COT",
    # Sub-fase 12.5+ session 107 (ADR-007/008): EIA weekly inventories.
    "eia_inventories": "Sektor",
    # Sub-fase 12.5+ session 108 (ADR-007/008): COMEX warehouse-inventories.
    "comex": "Sektor",
    # Sub-fase 12.5+ session 109 (ADR-007/008): USGS seismic events.
    "seismic": "Sektor",
    # Sub-fase 12.5+ session 110 (ADR-007/008): Euronext MiFID II COT.
    "cot_euronext": "Ekstern COT",
    # Sub-fase 12.5+ session 111 (ADR-007/008): Conab Brazil crop estimates.
    "conab": "USDA",
    # Sub-fase 12.5+ session 112 (ADR-007/008): UNICA Brazil sugar/ethanol.
    "unica": "Sektor",
    # Sub-fase 12.5+ session 114 (ADR-007/008): Google News RSS sentiment.
    "news_intel": "Sentiment",
    # Sub-fase 12.5+ session 115 (ADR-007/008): Crypto F&G + CoinGecko.
    "crypto_sentiment": "Sentiment",
}
_DEFAULT_GROUP = "Other"

# Rekkefølge på grupper i UI. Grupper som ikke er i listen havner sist.
_GROUP_ORDER = [
    "Core",
    "Bot-priser",
    "CFTC",
    "Ekstern COT",
    "Fundamentals",
    "Calendar",
    "USDA",
    "Shipping",
    "Sektor",
    "Sentiment",
    "Geo",
    "Other",
]


# Per § 20.2 horisont-bruk-prinsipper. Hver fetcher merkes med
# horisontene den bidrar feature-input til:
#
#   M  = Macro (uker–måneder): regime + posisjonerings-ekstremer +
#        strukturell S/D, ukentlig–månedlig kadens
#   Sw = Swing (dager–uker): katalysator + teknisk konfluens +
#        weekly-release-drift + mean-reversion
#   Sc = Scalp (minutter–timer): vol-ekspansjon rundt scheduled
#        releases + surprise-vs-consensus + real-time triggere
#
# § 20.2 nøkkel-innsikt 1: "Samme kilde, helt ulik bruk per horisont".
# COT er macro-percentil + swing-delta + scalp-mandag-gap-trigger.
# Wasde/crop_progress/EIA/FAS er macro-data + swing-release-drift +
# scalp-release-event. Vi merker derfor flere horisonter når det
# matcher § 20.2 sin "primærkilder per horisont"-liste.
_FETCHER_HORIZONS: dict[str, list[str]] = {
    # Cross-asset-ledere + EMA/strukturell teknisk: alle 3 horisonter
    "prices": ["M", "Sw", "Sc"],
    # FRED-basert: B1 (HY OAS, NFCI, NetFedLiq, VIX-term, yield-diff,
    # real-yield, AAII, crypto F&G, ETF-holdings). Macro-regime,
    # swing-mean-reversion, scalp vol-regime-sizing.
    "fundamentals": ["M", "Sw", "Sc"],
    # Calendar_ff er scalp-KJERNE per § 20.2 + pre-event swing-positioning.
    # Ikke macro-input (regime ikke bestemt av enkelt-events).
    "calendar_ff": ["Sw", "Sc"],
    # COT alle leverandører: M=12m/3y-percentil, Sw=delta-by-week,
    # Sc=fre-release → man-gap-trigger (§ 20.2 Swing).
    "cot_disaggregated": ["M", "Sw", "Sc"],
    "cot_legacy": ["M", "Sw", "Sc"],
    "cot_ice": ["M", "Sw", "Sc"],
    "cot_euronext": ["M", "Sw", "Sc"],
    # USDA WASDE: macro-S/D, swing-release-drift, scalp-release-event.
    "wasde": ["M", "Sw", "Sc"],
    # Crop-progress: mandag-release. Macro-sesong, swing-tirsdag-gap,
    # scalp-release-event.
    "crop_progress": ["M", "Sw", "Sc"],
    # Brasil agri-statistikk: månedlig kadens, kun macro.
    "conab": ["M"],
    "unica": ["M"],
    # Baltic Dry Index: månedlig regime, macro-only.
    "shipping": ["M"],
    # Vær: macro-regime + swing-forecast-shifts. Ikke scalp (forecasts
    # endrer seg ikke minutt-for-minutt på meningsfulle skalaer).
    "weather": ["M", "Sw"],
    # Månedlig vær-aggregat (sub-fase 12.11+: brazil_centro_sul for
    # sukker). Månedlig kadens — kun macro.
    "weather_monthly": ["M"],
    # ENSO: kvartals-regime, kun macro.
    "enso": ["M"],
    # ISMA India sugar: månedlig press-release-data, kun macro
    # (sub-fase 12.11+, sukker-spesifikk).
    "isma_india": ["M"],
    # USDA FAS PSD India sugar: månedlig offisielt PSD, 16+ år
    # historikk. Macro only.
    "usda_psd_india_sugar": ["M"],
    # ANP Brasil etanol pumpe-pris: månedlig CSV-publisering, daglig
    # aggregat. Macro + Swing (60d-z-score reaktiv på regime-shifts).
    "anp_ethanol": ["M", "Sw"],
    # EIA: ons-release. Macro-S/D, swing-release-drift, scalp-event.
    "eia_inventories": ["M", "Sw", "Sc"],
    # COMEX warehouse: ukentlig oppdatering, macro-stress + swing-delta.
    "comex": ["M", "Sw"],
    # USGS seismic: macro-baseline + scalp real-time M≥6 trigger
    # (§ 20.2 eksplisitt scalp-detektor).
    "seismic": ["M", "Sc"],
    # News intel: sentiment per dag (swing) + scored-events (scalp).
    "news_intel": ["Sw", "Sc"],
    # Crypto sentiment (F&G + CoinGecko): daglig kadens, swing-trigger
    # + scalp-real-time crypto-news. Ikke macro-regime-input.
    "crypto_sentiment": ["Sw", "Sc"],
}


def _classify_staleness(has_data: bool, age_hours: float | None, stale_hours: float) -> str:
    """Klassifiser staleness-nivå.

    - missing: ingen observasjoner ennå
    - fresh: under stale_hours
    - aging: mellom 1×stale og 2×stale
    - stale: over 2×stale
    """
    if not has_data or age_hours is None:
        return "missing"
    if age_hours < stale_hours:
        return "fresh"
    if age_hours < 2 * stale_hours:
        return "aging"
    return "stale"


# Mapping: agri-instrument → primær weather-region. Holdt på Python-
# siden (ikke YAML) for å unngå konflikt med harvest som leser YAML
# per iterasjon. Senere kan vi flytte dette til config/instruments
# når 12.6 er ferdig og instrument-filer kan oppdateres trygt.
_AGRI_REGION_MAP: dict[str, str] = {
    "Corn": "us_cornbelt",
    "Soybean": "us_cornbelt",
    "Wheat": "us_great_plains",
    "Cotton": "us_delta_cotton",
    "Coffee": "brazil_coffee",
    "Sugar": "brazil_mato_grosso",
    "Cocoa": "west_africa_cocoa",
    # Energi-kort som lever i agri-fanen kan også scenes (hvis aktuelt):
    "NaturalGas": "us_ng_midwest",
    "NatGas": "us_ng_midwest",
}


def _classify_enso(oni: float) -> str:
    if oni <= -0.5:
        return "la_nina"
    if oni >= 0.5:
        return "el_nino"
    return "neutral"


def _enso_label(cls: str) -> str:
    return {"la_nina": "La Niña", "el_nino": "El Niño", "neutral": "Nøytral"}.get(cls, cls)


def _classify_drought(none_pct: float) -> str:
    drought_pct = 100.0 - none_pct
    if drought_pct < 20:
        return "low"
    if drought_pct < 40:
        return "moderate"
    if drought_pct < 60:
        return "high"
    return "severe"


@ui_bp.get("/api/ui/agri_weather")
def agri_weather() -> Response:
    """Vær-/klima-kontekst for agri-instrumenter.

    Aggregerer (read-only fra DB):
      - global: NOAA ONI (ENSO-indeks) + klassifisering
      - per instrument: primær weather-region, siste weather_monthly-rad,
        og US Drought Monitor-status (kun hvis region er amerikansk).

    Returnerer alt på én gang slik at agri-fanen ikke trenger N
    parallelle kall. Ukjente instrumenter får tom kontekst-blokk.
    WAL-trygg under harvest.
    """
    from datetime import datetime

    cfg = _config()
    now = datetime.now(timezone.utc)

    try:
        store = open_store(cfg.db_path)
        with store._connect() as con:
            con.execute("PRAGMA query_only = 1")

            oni_row = con.execute(
                "SELECT date, value FROM fundamentals "
                "WHERE series_id = 'NOAA_ONI' ORDER BY date DESC LIMIT 1"
            ).fetchone()

            wm_rows = con.execute(
                """
                SELECT region, month, temp_mean, precip_mm, hot_days, dry_days, wet_days, water_bal
                FROM weather_monthly wm
                INNER JOIN (
                    SELECT region AS r, MAX(month) AS m
                    FROM weather_monthly GROUP BY region
                ) latest ON wm.region = latest.r AND wm.month = latest.m
                """
            ).fetchall()
            weather_by_region = {
                row[0]: {
                    "month": row[1],
                    "temp_mean": float(row[2]) if row[2] is not None else None,
                    "precip_mm": float(row[3]) if row[3] is not None else None,
                    "hot_days": int(row[4]) if row[4] is not None else None,
                    "dry_days": int(row[5]) if row[5] is not None else None,
                    "wet_days": int(row[6]) if row[6] is not None else None,
                    "water_bal": float(row[7]) if row[7] is not None else None,
                }
                for row in wm_rows
            }

            drought_row = con.execute(
                "SELECT map_date, none_pct, d0_pct, d1_pct, d2_pct, d3_pct, d4_pct "
                "FROM drought_monitor WHERE aoi = 'us' ORDER BY map_date DESC LIMIT 1"
            ).fetchone()
    except Exception as exc:
        log.warning("[UI] agri_weather db-feil: %s", exc)
        return jsonify(
            {
                "available": False,
                "reason": f"db-feil: {exc}",
                "last_check": now.isoformat(),
            }
        )

    enso: dict[str, Any] | None = None
    if oni_row is not None:
        oni_val = float(oni_row[1])
        cls = _classify_enso(oni_val)
        enso = {
            "value": round(oni_val, 2),
            "class": cls,
            "label": _enso_label(cls),
            "as_of": oni_row[0],
        }

    drought_us: dict[str, Any] | None = None
    if drought_row is not None:
        none_pct = float(drought_row[1]) if drought_row[1] is not None else 100.0
        drought_us = {
            "as_of": drought_row[0],
            "none_pct": round(none_pct, 1),
            "drought_pct": round(100.0 - none_pct, 1),
            "d0_pct": round(float(drought_row[2] or 0), 1),
            "d1_pct": round(float(drought_row[3] or 0), 1),
            "d2_pct": round(float(drought_row[4] or 0), 1),
            "d3_pct": round(float(drought_row[5] or 0), 1),
            "d4_pct": round(float(drought_row[6] or 0), 1),
            "class": _classify_drought(none_pct),
        }

    # Per-instrument-pakker — en for hvert kjent agri-instrument.
    instruments: dict[str, dict[str, Any]] = {}
    for inst, region in _AGRI_REGION_MAP.items():
        wm = weather_by_region.get(region)
        is_us = region.startswith("us_")
        instruments[inst] = {
            "region": region,
            "weather_monthly": wm,
            "drought": drought_us if is_us else None,
        }

    return jsonify(
        {
            "available": True,
            "enso": enso,
            "instruments": instruments,
            "last_check": now.isoformat(),
        }
    )


@ui_bp.get("/api/ui/risk_indicators")
def risk_indicators() -> Response:
    """Aggregerte risk-indikatorer for Markedspuls-fanen.

    Sammenstiller (fra `bedrock.db`):
      - vix_term_spread: VIXCLS minus VIX3M. Negativ = contango (normal),
        positiv = backwardation (akutt stress).
      - aaii_bull_bear:  AAII bull/bear-spread (siste ukerapport).
      - nfci:            Chicago Fed NFCI. < 0 = looser, > 0 = tighter.
      - credit_spread:   BAA10Y (Moody's BAA over 10Y treasury, %-poeng).
      - real_yield:      DGS10 - T10YIE (10Y nominal - breakeven, %-poeng).

    For hver: returnerer siste verdi + dato + klassifisering
    (calm/normal/elevated/stress) basert på enkle terskler.

    Read-only mot DB — WAL-trygg under harvest.
    """
    from datetime import datetime

    cfg = _config()
    now = datetime.now(timezone.utc)

    try:
        store = open_store(cfg.db_path)
        # Hent siste verdi per series_id i fundamentals (én rundtur).
        with store._connect() as con:
            con.execute("PRAGMA query_only = 1")
            fund_rows = con.execute(
                """
                SELECT f.series_id, f.date, f.value
                FROM fundamentals f
                INNER JOIN (
                    SELECT series_id, MAX(date) AS d
                    FROM fundamentals
                    WHERE series_id IN (
                        'VIXCLS','VIX3M','NFCI','BAA10Y','DGS10','T10YIE','DTWEXBGS'
                    )
                    GROUP BY series_id
                ) m ON f.series_id = m.series_id AND f.date = m.d
                """
            ).fetchall()
            fund = {row[0]: {"date": row[1], "value": float(row[2])} for row in fund_rows}

            aaii_row = con.execute(
                "SELECT date, bullish_pct, bearish_pct, bull_bear_spread "
                "FROM aaii_sentiment ORDER BY date DESC LIMIT 1"
            ).fetchone()
    except Exception as exc:
        log.warning("[UI] risk_indicators db-feil: %s", exc)
        return jsonify(
            {
                "available": False,
                "reason": f"db-feil: {exc}",
                "last_check": now.isoformat(),
                "indicators": [],
            }
        )

    def _val(series: str) -> tuple[float | None, str | None]:
        d = fund.get(series)
        return (d["value"], d["date"]) if d else (None, None)

    indicators: list[dict[str, Any]] = []

    # VIX term-spread: VIXCLS - VIX3M
    vix1, d1 = _val("VIXCLS")
    vix3, d3 = _val("VIX3M")
    if vix1 is not None and vix3 is not None:
        spread = vix1 - vix3
        # Backwardation (positiv) = akutt stress; flat ~ 0; sterkt contango ≤ -3
        if spread >= 0.5:
            cls = "stress"
        elif spread >= -0.5:
            cls = "elevated"
        elif spread >= -2.0:
            cls = "normal"
        else:
            cls = "calm"
        indicators.append(
            {
                "key": "vix_term",
                "name": "VIX term-spread",
                "value": round(spread, 2),
                "unit": "pt",
                "as_of": max(d1 or "", d3 or "") or None,
                "class": cls,
                "context": f"VIX 1m {vix1:.2f} − 3m {vix3:.2f}",
                "guide": "Positiv = backwardation (akutt stress). Sterkt negativ = roen.",
            }
        )

    # AAII bull/bear-spread.
    # Merk: kolonnen `bull_bear_spread` i DB er feilskrevet av fetcher
    # (lagrer bull + neutral + bear ≈ 100). Vi regner derfor direkte
    # fra bull% − bear% her — bypass av kjent fetcher-bug for å unngå
    # endringer i fetch/-laget under live harvest.
    if aaii_row is not None:
        a_date, a_bull, a_bear, _ = aaii_row
        spread = float(a_bull) - float(a_bear)
        # Klassiske terskler: > +20 = grådighet, < -20 = frykt (kontrarisk)
        if spread >= 20:
            cls = "stress"  # ekstrem grådighet → kontra-bearish
        elif spread >= 10:
            cls = "elevated"
        elif spread >= -10:
            cls = "normal"
        elif spread >= -20:
            cls = "elevated"
        else:
            cls = "stress"  # ekstrem frykt → kontra-bullish
        indicators.append(
            {
                "key": "aaii_bull_bear",
                "name": "AAII bull-bear",
                "value": round(spread, 1),
                "unit": "pp",
                "as_of": a_date,
                "class": cls,
                "context": f"bull {float(a_bull):.1f}% / bear {float(a_bear):.1f}%",
                "guide": "Klassisk kontra-indikator: ekstreme verdier signaliserer flokk-atferd.",
            }
        )

    # NFCI
    nfci, nfci_d = _val("NFCI")
    if nfci is not None:
        if nfci >= 0.5:
            cls = "stress"
        elif nfci >= 0:
            cls = "elevated"
        elif nfci >= -0.5:
            cls = "normal"
        else:
            cls = "calm"
        indicators.append(
            {
                "key": "nfci",
                "name": "NFCI",
                "value": round(nfci, 3),
                "unit": "z",
                "as_of": nfci_d,
                "class": cls,
                "context": "Chicago Fed financial conditions",
                "guide": "Negativ = lettere finansforhold (lav risk-aversjon). Positiv = strammere.",
            }
        )

    # Credit spread (BAA10Y)
    baa, baa_d = _val("BAA10Y")
    if baa is not None:
        if baa >= 3.0:
            cls = "stress"
        elif baa >= 2.0:
            cls = "elevated"
        elif baa >= 1.5:
            cls = "normal"
        else:
            cls = "calm"
        indicators.append(
            {
                "key": "credit_spread",
                "name": "Credit-spread (BAA-10Y)",
                "value": round(baa, 2),
                "unit": "pp",
                "as_of": baa_d,
                "class": cls,
                "context": "Moody's BAA over 10Y treasury",
                "guide": "Bredere spread = økt credit-risk-pris. Snitt ~ 2.0; > 3.0 = stress.",
            }
        )

    # Real yield = DGS10 - T10YIE
    dgs10, d_dgs = _val("DGS10")
    bei, d_bei = _val("T10YIE")
    if dgs10 is not None and bei is not None:
        ry = dgs10 - bei
        if ry >= 2.5:
            cls = "stress"
        elif ry >= 1.5:
            cls = "elevated"
        elif ry >= 0.5:
            cls = "normal"
        else:
            cls = "calm"
        indicators.append(
            {
                "key": "real_yield",
                "name": "10Y real yield",
                "value": round(ry, 2),
                "unit": "%",
                "as_of": max(d_dgs or "", d_bei or "") or None,
                "class": cls,
                "context": f"DGS10 {dgs10:.2f}% − T10YIE {bei:.2f}%",
                "guide": "Høy real yield = strammere policy / negativt for gull og lange varigheter.",
            }
        )

    return jsonify(
        {
            "available": True,
            "indicators": indicators,
            "last_check": now.isoformat(),
        }
    )


@ui_bp.get("/api/ui/system_health")
def system_health() -> Response:
    """Daglig systemsjekk — siste monitor-rapport.

    Leser nyeste `data/_meta/monitor_YYYY-MM-DD.json` (skrevet av
    `scripts/monitor_pipeline.py` via systemd-timer). Hver rapport har
    en `overall_ok`-flagg + en liste med `checks` (fetcher_freshness,
    failed_jobs, bot_process).

    Fraværende meta-katalog → `{"available": False, ...}`. UI viser
    da bare en placeholder-melding.
    """
    from datetime import datetime

    cfg = _config()
    meta_dir = cfg.data_root / "_meta"
    now = datetime.now(timezone.utc)

    if not meta_dir.exists():
        return jsonify(
            {
                "available": False,
                "reason": f"meta-katalog mangler: {meta_dir}",
                "last_check": now.isoformat(),
            }
        )

    candidates = sorted(meta_dir.glob("monitor_????-??-??.json"))
    if not candidates:
        return jsonify(
            {
                "available": False,
                "reason": "ingen monitor-rapporter funnet",
                "last_check": now.isoformat(),
            }
        )

    latest = candidates[-1]
    try:
        report = json.loads(latest.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("[UI] system_health parse-feil %s: %s", latest, exc)
        return jsonify(
            {
                "available": False,
                "reason": f"kunne ikke lese {latest.name}: {exc}",
                "last_check": now.isoformat(),
            }
        )

    return jsonify(
        {
            "available": True,
            "report_file": latest.name,
            "generated_utc": report.get("generated_utc"),
            "overall_ok": bool(report.get("overall_ok")),
            "checks": report.get("checks") or [],
            "last_check": now.isoformat(),
        }
    )


@ui_bp.get("/api/ui/pipeline_health")
def pipeline_health() -> Response:
    """Pipeline-helse per fetch-kilde.

    Laster `config.fetch_config_path` + instansierer DataStore mot
    `config.db_path`, kjører `status_report`, klassifiserer hver
    kilde, grupperer per PLAN § 10.4 og returnerer JSON.

    Feil-tilfeller (graceful, ingen 500):
    - fetch.yaml mangler / ugyldig → `{"groups": [], "error": "..."}`
    - db-feil per fetcher → status="missing" (row_count=0)
    """
    from datetime import datetime

    from bedrock.config.fetch import (
        FetchConfigError,
        load_fetch_config,
        status_report,
    )

    cfg = _config()
    now = datetime.now(timezone.utc)

    try:
        fetch_cfg = load_fetch_config(cfg.fetch_config_path)
    except FileNotFoundError:
        return jsonify(
            {
                "groups": [],
                "last_check": now.isoformat(),
                "error": f"fetch.yaml ikke funnet: {cfg.fetch_config_path}",
            }
        )
    except FetchConfigError as exc:
        return jsonify(
            {
                "groups": [],
                "last_check": now.isoformat(),
                "error": f"fetch.yaml ugyldig: {exc}",
            }
        )

    try:
        store = open_store(cfg.db_path)
        statuses = status_report(fetch_cfg, store, now=now)
    except Exception as exc:
        log.warning("[UI] pipeline_health db-feil: %s", exc)
        statuses = []

    # Bygg per-gruppe-liste
    groups: dict[str, list[dict[str, Any]]] = {}
    spec_map = fetch_cfg.fetchers
    for st in statuses:
        group_name = _FETCHER_GROUPS.get(st.name, _DEFAULT_GROUP)
        spec = spec_map.get(st.name)
        source = {
            "name": st.name,
            "module": st.module,
            "table": st.table,
            "status": _classify_staleness(st.has_data, st.age_hours, st.stale_hours),
            "stale_hours": st.stale_hours,
            "age_hours": round(st.age_hours, 2) if st.age_hours is not None else None,
            "latest_observation": (
                st.latest_observation.isoformat() if st.latest_observation is not None else None
            ),
            "cron": spec.cron if spec else None,
            "horizons": _FETCHER_HORIZONS.get(st.name, []),
        }
        groups.setdefault(group_name, []).append(source)

    # Sorter fetchere innen hver gruppe alfabetisk
    for sources in groups.values():
        sources.sort(key=lambda s: s["name"])

    # Bygg respons-gruppe-liste i _GROUP_ORDER-rekkefølge
    ordered_groups: list[dict[str, Any]] = []
    for group_name in _GROUP_ORDER:
        if group_name in groups:
            ordered_groups.append({"name": group_name, "sources": groups[group_name]})
    # Tilføy grupper som ikke er i _GROUP_ORDER (fremtidige tilskudd)
    for group_name, sources in groups.items():
        if group_name not in _GROUP_ORDER:
            ordered_groups.append({"name": group_name, "sources": sources})

    return jsonify(
        {
            "groups": ordered_groups,
            "last_check": now.isoformat(),
        }
    )


# ─────────────────────────────────────────────────────────────
# Bot-status (sub-fase 12.9 D5)
# ─────────────────────────────────────────────────────────────


def _systemctl_user_is_active(service: str) -> tuple[str, str]:
    """Returner (state, sub_state) for `service`.

    state ∈ {"active", "inactive", "failed", "activating", "unknown"}.
    sub_state er sub-state fra systemd ("running", "dead", "failed", etc).
    Ved feil/timeout returneres ("unknown", "unknown") — UI skal ikke
    krasje fordi systemd er midlertidig utilgjengelig.

    Strategi:
    1. `systemctl --user` direkte (fungerer når server + bot kjører
       som samme bruker, eller hvis polkit tillater cross-uid-spørring).
    2. Fallback: skann `/proc` for en bedrock.bot-prosess. systemd
       gir ikke svar når server kjører som root og bot som user
       (XDG_RUNTIME_DIR-trikset binder fortsatt til root's egen bus).
       /proc er world-readable, så vi kan se prosessen uavhengig av
       hvem som eier server-prosessen. Vi rapporterer da
       (active, running) eller (inactive, dead) basert på prosess-
       eksistens — sub_state="running" hvis pid finnes, ellers "dead".
    """
    import subprocess

    # Steg 1: prøv systemctl --user
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show", service, "--property=ActiveState,SubState"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        state = ""
        sub_state = ""
        for line in result.stdout.splitlines():
            if line.startswith("ActiveState="):
                state = line.split("=", 1)[1].strip()
            elif line.startswith("SubState="):
                sub_state = line.split("=", 1)[1].strip()
        if state and sub_state and state != "inactive":
            return (state, sub_state)
        # Hvis state er tom, eller "inactive" fra et systemd som ikke
        # vet om unit-fila i det hele tatt, fortsett til /proc-fallback.
        systemctl_state = state
        systemctl_sub = sub_state
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        systemctl_state = ""
        systemctl_sub = ""

    # Steg 2: /proc-skann etter bedrock.bot-prosess
    proc_running = _bedrock_bot_proc_running()
    if proc_running:
        return ("active", "running")
    if systemctl_state:
        return (systemctl_state, systemctl_sub or "dead")
    return ("inactive", "dead")


def _bedrock_bot_proc_running() -> bool:
    """Sjekk om en `bedrock.bot`-prosess kjører på systemet.

    Leser /proc/<pid>/cmdline (world-readable) og leter etter
    `bedrock.bot` i kommandolinjen. Tåler at noen pid-er forsvinner
    mellom dirent og open (typisk under hyppig fork).
    """
    import os

    try:
        entries = os.listdir("/proc")
    except OSError:
        return False
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                cmdline = f.read().replace(b"\x00", b" ").decode("utf-8", errors="replace")
        except OSError:
            continue
        if "bedrock.bot" in cmdline and "--demo" in cmdline:
            return True
    return False


def _read_daily_loss(state_dir: Path) -> dict[str, Any]:
    """Les daily_loss_state.json, returner snapshot eller {}."""
    state_file = state_dir / "daily_loss_state.json"
    if not state_file.exists():
        return {}
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("[UI] daily_loss_state.json parse-feil: %s", exc)
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        "date": raw.get("date"),
        "daily_loss": raw.get("daily_loss"),
        "currency": _config().account_currency,
    }


def _signals_bot_age(path: Path, now: datetime) -> dict[str, Any]:
    """Returner alder + mtime for signals_bot.json."""
    if not path.exists():
        return {"exists": False, "age_seconds": None, "mtime": None}
    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    return {
        "exists": True,
        "age_seconds": round((now - mtime).total_seconds(), 1),
        "mtime": mtime.isoformat(),
    }


@ui_bp.get("/api/ui/drivers")
def drivers_overview() -> Response:
    """Driver-oversikt for Drivers-fane (sub-fase 12.10 follow-up post-Spor-F).

    Returnerer:
    - `registered`: alle registrerte drivere (fra `bedrock.engine.drivers.all_names()`)
    - `wired`: hver drivers wirings i instrument-YAMLer (familie + horisonter + vekt)
    - `summary`: tellinger (registrert/wired/ubrukt)

    Datakilde: laster instrument-YAMLer ferskt ved hver request — billig
    (22 filer, ~50 ms total). Caching ikke nødvendig før vi får tunge requests.
    """
    # Fersk import + load
    import importlib
    from pathlib import Path

    for m in (
        "macro",
        "macro_bunke3",
        "macro_bunke4",
        "macro_bunke6",
        "macro_bunke7",
        "macro_bunke8",
        "positioning",
        "trend",
        "structure",
        "risk",
        "agri",
        "event_surprise",
        "analog",
    ):
        try:
            importlib.import_module(f"bedrock.engine.drivers.{m}")
        except Exception as exc:
            log.debug("driver_module_import_failed module=%s error=%s", m, exc)

    from bedrock.config.instruments import load_instrument_config
    from bedrock.engine.drivers import all_names

    registered = sorted(all_names())

    # Wirings: driver_name → list[ {instrument, family, weight, horizons, params} ]
    wirings: dict[str, list[dict[str, Any]]] = {d: [] for d in registered}
    cfg = _config()
    instr_dir = Path(cfg.instruments_dir) if cfg.instruments_dir else Path("config/instruments")

    yaml_files = sorted(p for p in instr_dir.glob("*.yaml") if not p.name.startswith("family_"))
    for p in yaml_files:
        try:
            inst_cfg = load_instrument_config(p)
        except Exception as exc:
            log.warning("drivers_overview.yaml_load_failed path=%s error=%s", p, exc)
            continue
        inst_id = inst_cfg.instrument.id
        for fam_name, fam in inst_cfg.rules.families.items():
            for d in fam.drivers:
                horizons = list(d.horizons) if d.horizons else ["all"]
                wirings.setdefault(d.name, []).append(
                    {
                        "instrument": inst_id,
                        "family": fam_name,
                        "weight": float(d.weight),
                        "horizons": horizons,
                        "params": dict(d.params) if d.params else {},
                    }
                )

    used = sorted(d for d, w in wirings.items() if w)
    unused = sorted(d for d in registered if d not in set(used))
    in_yaml_not_registered = sorted(set(wirings) - set(registered))

    # Optional metadata: docstring + module
    from bedrock.engine.drivers import get as get_driver

    def _meta(name: str) -> dict[str, Any]:
        try:
            fn = get_driver(name)
        except Exception:
            return {"module": None, "doc": None}
        doc = (fn.__doc__ or "").strip().split("\n\n", 1)[0]  # første avsnitt
        return {
            "module": fn.__module__,
            "doc": doc[:300] if doc else None,
        }

    registered_set = set(registered)
    drivers_payload = []
    for name in sorted(set(registered) | set(wirings)):
        wires = wirings.get(name, [])
        meta = _meta(name) if name in registered_set else {"module": None, "doc": None}
        drivers_payload.append(
            {
                "name": name,
                "registered": name in registered_set,
                "wired": bool(wires),
                "wiring_count": len(wires),
                "instruments": sorted({w["instrument"] for w in wires}),
                "wirings": wires,
                "module": meta["module"],
                "doc": meta["doc"],
            }
        )

    return jsonify(
        {
            "drivers": drivers_payload,
            "summary": {
                "registered_total": len(registered),
                "wired_total": len(used),
                "unused_total": len(unused),
                "in_yaml_not_registered": in_yaml_not_registered,
                "instruments_count": len(yaml_files),
            },
            "unused_drivers": unused,
        }
    )


@ui_bp.get("/api/ui/bot_status")
def bot_status() -> Response:
    """Bot-runtime-status for Datakilder-fane (sub-fase 12.9 D5).

    Aggregerer:
    - systemd user-service-state (`bedrock-bot.service`)
    - daily-loss-state (filinnhold + dato)
    - siste lukkede trade (fra handelsloggen)
    - signals_bot.json freshness (alder fra mtime)

    Alle delene er tolerante for missing files/services — UI viser
    fortsatt panelet, men med "–" eller "ukjent". Endepunktet er
    read-only og krever ingen auth (loopback-server).
    """
    from datetime import datetime

    cfg = _config()
    now = datetime.now(timezone.utc)

    state, sub_state = _systemctl_user_is_active(cfg.bot_service_name)
    daily = _read_daily_loss(cfg.bot_state_dir)
    last_trade = _last_closed_trade(_read_trade_log()["entries"])
    signals = _signals_bot_age(cfg.signals_bot_path, now)

    return jsonify(
        {
            "service": {
                "name": cfg.bot_service_name,
                "state": state,
                "sub_state": sub_state,
            },
            "daily_loss": daily,
            "last_trade": last_trade,
            "signals_bot": signals,
            "last_check": now.isoformat(),
        }
    )


# ─────────────────────────────────────────────────────────────
# SSE: /api/ui/events  (Mål 2 — live UI-oppdateringer fra bot)
# ─────────────────────────────────────────────────────────────


_SSE_KEEPALIVE_SEC = 5.0
"""Sekunder mellom livstegnene på en ellers stille SSE-kobling.

Serveren merker at en side er lukket først når den skriver til den, og det
tar to-tre livstegn. Imens holder den lukkede siden på plassen sin
(`max_live_pages`). Med 5 sekunder er den ledig igjen etter 10-15."""


def _format_sse(event: FileEvent) -> str:
    """Encode FileEvent som SSE-message ihht. EventSource-spec.

    Format: 'event: <type>\\ndata: <json>\\n\\n'. Tom linje markerer
    slutt på messagen.
    """
    payload = json.dumps({"path": event.path, "mtime": event.mtime})
    return f"event: {event.event_type}\ndata: {payload}\n\n"


def _sse_stream(events: queue.Queue[FileEvent]) -> Iterator[str]:
    """Generator som yielder SSE-messages til klient diskonnekterer.

    Sender en initial 'connected'-event slik at klient vet kanalen
    fungerer. Deretter blocking-get fra broker-kø med timeout slik at
    keepalive-comments sendes selv ved stille perioder.
    """
    yield "event: connected\ndata: {}\n\n"
    while True:
        try:
            event = events.get(timeout=_SSE_KEEPALIVE_SEC)
        except queue.Empty:
            yield ": keepalive\n\n"
            continue
        yield _format_sse(event)


@ui_bp.get("/api/ui/events")
def events_stream() -> Response:
    """Server-Sent Events-strøm for live UI-oppdateringer.

    Erstatter UI-ens 30-sek-polling. Klient åpner én EventSource-kobling
    som holder seg åpen; server pusher messages når relevante filer
    endrer seg (`signals_bot.json`, `signal_log.json`, ...).

    Krever at server har en aktiv EventBroker — startes av
    `bedrock server`-CLI-en. Hvis ikke registrert (test-modus uten
    broker): returner 503 slik at frontend faller tilbake på
    safety-poll.

    Strømmen holder på en tråd så lenge siden er åpen. Er
    `max_live_pages` sider åpne fra før, får den neste også 503. Boten og
    alle andre oppslag deler trådene som er igjen.
    """
    broker = current_app.extensions.get("bedrock_event_broker")
    if broker is None:
        return Response(
            "event-broker ikke aktiv (server startet uten file-watcher?)\n",
            status=503,
            mimetype="text/plain",
        )

    subscription = broker.subscribe()
    if not subscription.open():
        return Response(
            "for mange åpne sider: denne oppdateres bare med jevne mellomrom\n",
            status=503,
            mimetype="text/plain",
        )

    response = Response(_sse_stream(subscription.queue), mimetype="text/event-stream")
    response.call_on_close(subscription.close)
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Accel-Buffering"] = "no"  # disable proxy-buffering
    return response
