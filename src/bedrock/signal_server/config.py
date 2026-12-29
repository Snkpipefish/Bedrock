"""Config for signal-server.

Pydantic-validert config med defaults som matcher Bedrock-konvensjoner.
Alle felt kan overstyres via `ServerConfig(...)` eller load fra env.

`ServerConfig` er med vilje forskjellig fra den gamle scalp_edge-
konfigurasjonen — port 5100 i stedet for 5000 under parallell-drift.
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

DEFAULT_PORT = 5100
DEFAULT_HOST = "127.0.0.1"
DEFAULT_DATA_ROOT = Path("data")
# Repo-relative paths slik at server-prosessen kan kjøre som hvilken som
# helst bruker (root via /etc/systemd/system, eller pc via user-service)
# uten at Path.home() peker feil sted. Server-unit har
# WorkingDirectory=/home/pc/bedrock så relative stier resolver korrekt
# og matcher det bot-prosessen skriver til.
DEFAULT_TRADE_LOG_PATH = DEFAULT_DATA_ROOT / "bot" / "signal_log.json"
DEFAULT_BOT_STATE_DIR = DEFAULT_DATA_ROOT / "bot"
DEFAULT_WEB_ROOT = Path("web")


class ServerConfig(BaseModel):
    """Signal-server runtime-config.

    Ikke hardkodet — alle felt kan overstyres. Parallell-drift mot
    eksisterende `scalp_edge.signal_server` på port 5000 krever at
    `port` er annerledes (default 5100).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT

    # Tråder i serveren, og hvor mange av dem åpne nettsider får holde på.
    # Hver side som er åpen, opptar én tråd (/api/ui/events). Får sidene
    # alle, svarer ikke serveren boten, og boten står stille mens den
    # venter. Med 4 tråder og ingen grense skjedde det ved fire åpne sider
    # (2026-12-29). Grensen er også lavere enn de 6 forbindelsene en
    # nettleser holder til samme server. Ellers får ikke sidene hentet data.
    threads: int = Field(default=16, ge=2)
    max_live_pages: int = Field(default=4, ge=1)

    # Data-paths (senere endepunkter leser/skriver her)
    data_root: Path = Field(default=DEFAULT_DATA_ROOT)
    signals_path: Path = Field(default=DEFAULT_DATA_ROOT / "signals.json")
    agri_signals_path: Path = Field(default=DEFAULT_DATA_ROOT / "agri_signals.json")
    signals_bot_path: Path = Field(default=DEFAULT_DATA_ROOT / "signals_bot.json")
    kill_switch_path: Path = Field(default=DEFAULT_DATA_ROOT / "kills.json")

    # DataStore (SQLite)
    db_path: Path = Field(default=DEFAULT_DATA_ROOT / "bedrock.db")

    # Uploads (bilder, pdf-er)
    uploads_root: Path = Field(default=DEFAULT_DATA_ROOT / "uploads")
    upload_max_bytes: int = 10 * 1024 * 1024  # 10 MB
    upload_allowed_exts: tuple[str, ...] = (".png", ".jpg", ".jpeg", ".pdf")

    # Admin / rule-editor
    instruments_dir: Path = Field(default=Path("config/instruments"))
    admin_code: str | None = None  # None => /admin/rules-endepunkter deaktivert
    # Fase 9 runde 3 session 55:
    # Git-rot brukt til auto-commit etter PUT /admin/rules/<id>.
    # None => ingen auto-commit (PUT skriver bare YAML). Auto-push-hook
    # i `.githooks/post-commit` håndterer push hvis konfigurert.
    admin_git_root: Path | None = None
    # Fase 9 runde 3 session 55:
    # Log-fil for /admin/logs?tail=N. None => endpoint returnerer 404.
    # Typisk peker på `logs/pipeline.log` i prod, men er ikke etablert i dev.
    admin_log_path: Path | None = None

    # UI-fane Skipsloggen (Fase 9 runde 1)
    trade_log_path: Path = Field(default=DEFAULT_TRADE_LOG_PATH)
    # Kontoens valuta hos megleren. Samme som `account_currency` i boten.
    account_currency: str = "NOK"
    web_root: Path = Field(default=DEFAULT_WEB_ROOT)

    # UI-fane Kartrommet (session 50)
    fetch_config_path: Path = Field(default=Path("config/fetch.yaml"))

    # UI-fane Datakilder bot-status-panel (sub-fase 12.9 D5).
    # Bot persisterer daily_loss_state.json + trade_log.jsonl her;
    # UI leser kun, skriver aldri.
    bot_state_dir: Path = Field(default=DEFAULT_BOT_STATE_DIR)
    bot_service_name: str = "bedrock-bot.service"

    # Demo-konto-flagg: når True sender /bot/signals også entries med
    # published=False til boten. Brukes for å teste hele setup-
    # utvalget på demo. På live-konto skal dette være False (default)
    # slik at kun setups som passerer publish-floor handles.
    bot_include_unpublished: bool = False

    # Event-blackout i `global_state` for /bot/signals (session 2026-09-05).
    # Boten nekter nye entries for instrumenter som står i
    # `global_state.event_blackout` / `global_state.usda_blackout`.
    # Vinduet er asymmetrisk: `before_min` før publisering (markedet
    # posisjonerer seg) og `after_min` etter (initial spike + reprising).
    # `impact_levels` matcher `impact`-kolonnen i econ_events ("High",
    # "Medium"). Ved `event_blackout_enabled=False` sendes tomme dicts og
    # DB røres ikke. Se `bedrock.signal_server.global_state`.
    event_blackout_enabled: bool = True
    event_blackout_before_min: int = Field(default=60, ge=0)
    event_blackout_after_min: int = Field(default=15, ge=0)
    event_blackout_impact_levels: tuple[str, ...] = ("High",)
    # USDA-rapporter (Corn/Wheat/Soybean): timer før/etter publisering.
    usda_blackout_hours_before: float = Field(default=3.0, ge=0.0)
    usda_blackout_hours_after: float = Field(default=1.0, ge=0.0)
    # Bot-whitelist (bedrock-id → bot-navn) brukes for å dekke alle
    # whitelistede instrumenter i event_blackout; USDA-kalender leses av
    # `bedrock.fetch.usda_calendar.load_usda_calendar`.
    bot_whitelist_path: Path = Field(default=Path("config/bot_whitelist.yaml"))
    usda_calendar_path: Path = Field(default=Path("config/calendars/usda.yaml"))

    # Feature-flagge (sanity-check for at vi er i bedrock-versjonen,
    # ikke i gammel scalp_edge)
    server_name: str = "bedrock-signal-server"

    @model_validator(mode="after")
    def _leave_threads_for_the_bot(self) -> ServerConfig:
        if self.max_live_pages >= self.threads:
            raise ValueError(
                f"max_live_pages ({self.max_live_pages}) må være mindre enn "
                f"threads ({self.threads}), ellers kan åpne nettsider stenge boten ute"
            )
        return self


def load_from_env(env: dict[str, str] | None = None) -> ServerConfig:
    """Bygg ServerConfig fra environ-variabler med BEDROCK_-prefiks.

    Gir en bekvemmelighets-innfallsvinkel for deployment uten å
    tvinge alle konsumenter til å bruke env-varier.

    Ukjente variabler ignoreres. Ugyldige typer (f.eks. ikke-int port)
    kaster ValidationError.
    """
    source = env if env is not None else dict(os.environ)

    payload: dict[str, object] = {}
    if "BEDROCK_SERVER_HOST" in source:
        payload["host"] = source["BEDROCK_SERVER_HOST"]
    if "BEDROCK_SERVER_PORT" in source:
        payload["port"] = int(source["BEDROCK_SERVER_PORT"])
    if "BEDROCK_DATA_ROOT" in source:
        payload["data_root"] = Path(source["BEDROCK_DATA_ROOT"])
    if "BEDROCK_ADMIN_CODE" in source:
        payload["admin_code"] = source["BEDROCK_ADMIN_CODE"]
    if "BEDROCK_ADMIN_GIT_ROOT" in source:
        payload["admin_git_root"] = Path(source["BEDROCK_ADMIN_GIT_ROOT"])
    if "BEDROCK_ADMIN_LOG_PATH" in source:
        payload["admin_log_path"] = Path(source["BEDROCK_ADMIN_LOG_PATH"])
    if "BEDROCK_BOT_INCLUDE_UNPUBLISHED" in source:
        val = source["BEDROCK_BOT_INCLUDE_UNPUBLISHED"].strip().lower()
        payload["bot_include_unpublished"] = val in ("1", "true", "yes", "on")
    if "BEDROCK_EVENT_BLACKOUT_ENABLED" in source:
        val = source["BEDROCK_EVENT_BLACKOUT_ENABLED"].strip().lower()
        payload["event_blackout_enabled"] = val in ("1", "true", "yes", "on")
    if "BEDROCK_EVENT_BLACKOUT_BEFORE_MIN" in source:
        payload["event_blackout_before_min"] = int(source["BEDROCK_EVENT_BLACKOUT_BEFORE_MIN"])
    if "BEDROCK_EVENT_BLACKOUT_AFTER_MIN" in source:
        payload["event_blackout_after_min"] = int(source["BEDROCK_EVENT_BLACKOUT_AFTER_MIN"])
    if "BEDROCK_USDA_BLACKOUT_HOURS_BEFORE" in source:
        payload["usda_blackout_hours_before"] = float(source["BEDROCK_USDA_BLACKOUT_HOURS_BEFORE"])
    if "BEDROCK_USDA_BLACKOUT_HOURS_AFTER" in source:
        payload["usda_blackout_hours_after"] = float(source["BEDROCK_USDA_BLACKOUT_HOURS_AFTER"])

    # `payload` er typet som `dict[str, object]` for å samle blandede typer
    # (str, int, Path) før konstruksjon. Pyright klarer ikke å smal-type
    # **unpacking til riktige felt-typer; ServerConfig validerer selv.
    return ServerConfig(**payload)  # pyright: ignore[reportArgumentType]
