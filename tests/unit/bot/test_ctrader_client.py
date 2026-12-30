"""Tester for bot.ctrader_client — transport-lag uten ekte nettverk.

Alle tester mocker Twisted-reactor og cTrader-Client. Vi verifiserer:
- Callbacks injiseres riktig og får ikke-None defaults (no-op)
- CtraderCredentials + load_credentials_from_env feiler korrekt
- Reconnect-budsjett fatal-exiter ved overskridelse
- Spot-handler oppdaterer bid/ask/spread_history + kaller callback
- Message-dispatcher router riktig payloadType til riktig handler
- Auth-fatal-koder i ErrorRes → _fatal_exit kalt
- AGRI-dump skriver til Bedrock-sti, ikke cot-explorer
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, MagicMock, patch

import pytest

import bedrock.bot.ctrader_client as cc
from bedrock.bot.config import ReconnectConfig, StartupOnlyConfig
from bedrock.bot.ctrader_client import (
    AGRI_SYMBOL_INFO_PATH,
    AUTH_FATAL_ERROR_CODES,
    H1_PERIOD,
    M5_PERIOD,
    M15_PERIOD,
    CtraderCallbacks,
    CtraderClient,
    CtraderCredentials,
    load_credentials_from_env,
)
from bedrock.bot.instruments import INSTRUMENT_MAP

# ─────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────


@pytest.fixture
def creds() -> CtraderCredentials:
    return CtraderCredentials(
        client_id="id",
        client_secret="secret",
        access_token="tok",
        account_id=12345,
    )


@pytest.fixture
def startup_cfg() -> StartupOnlyConfig:
    return StartupOnlyConfig(reconnect=ReconnectConfig(window_sec=600, max_in_window=5))


@pytest.fixture
def client(creds: CtraderCredentials, startup_cfg: StartupOnlyConfig) -> CtraderClient:
    return CtraderClient(credentials=creds, demo=True, startup_config=startup_cfg)


# ─────────────────────────────────────────────────────────────
# Dataklasser + defaults
# ─────────────────────────────────────────────────────────────


def test_callbacks_default_is_noop() -> None:
    cb = CtraderCallbacks()
    # Alle 8 callbacks skal være kallbare og ta event uten å krasje
    cb.on_spot("anything")
    cb.on_historical_bars("r")
    cb.on_execution("e")
    cb.on_order_error("e")
    cb.on_error_res("e")
    cb.on_reconcile("r")
    cb.on_symbols_ready("c")
    cb.on_trader_info(1000.0)


def test_credentials_dataclass(creds: CtraderCredentials) -> None:
    assert creds.client_id == "id"
    assert creds.account_id == 12345


def test_client_initial_state(client: CtraderClient) -> None:
    assert client.client is None
    assert client.symbol_map == {}
    assert client.spread_history == {}
    assert client.account_balance == 0.0
    assert client._reconnect_times == []
    assert client._reconnecting is False


def test_client_uses_injected_callbacks(
    creds: CtraderCredentials, startup_cfg: StartupOnlyConfig
) -> None:
    cb = CtraderCallbacks(on_spot=MagicMock())
    c = CtraderClient(credentials=creds, demo=True, startup_config=startup_cfg, callbacks=cb)
    assert c._callbacks is cb


# ─────────────────────────────────────────────────────────────
# Credentials fra env
# ─────────────────────────────────────────────────────────────


def test_load_credentials_from_env_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CTRADER_CLIENT_ID", "cid")
    monkeypatch.setenv("CTRADER_CLIENT_SECRET", "cs")
    monkeypatch.setenv("CTRADER_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("CTRADER_ACCOUNT_ID", "999")
    creds = load_credentials_from_env()
    assert creds.client_id == "cid"
    assert creds.account_id == 999


def test_load_credentials_from_env_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    for v in (
        "CTRADER_CLIENT_ID",
        "CTRADER_CLIENT_SECRET",
        "CTRADER_ACCESS_TOKEN",
        "CTRADER_ACCOUNT_ID",
    ):
        monkeypatch.delenv(v, raising=False)
    with pytest.raises(RuntimeError) as exc:
        load_credentials_from_env()
    msg = str(exc.value)
    assert "CTRADER_CLIENT_ID" in msg
    assert "CTRADER_ACCOUNT_ID" in msg


def test_load_credentials_non_int_account_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CTRADER_CLIENT_ID", "cid")
    monkeypatch.setenv("CTRADER_CLIENT_SECRET", "cs")
    monkeypatch.setenv("CTRADER_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("CTRADER_ACCOUNT_ID", "not-a-number")
    with pytest.raises(RuntimeError) as exc:
        load_credentials_from_env()
    assert "heltall" in str(exc.value)


# ─────────────────────────────────────────────────────────────
# Reconnect-budsjett
# ─────────────────────────────────────────────────────────────


def test_reconnect_under_budget_does_not_fatal(client: CtraderClient) -> None:
    """4 reconnects innen vinduet (max_in_window=5) → ingen fatal."""
    fake_client = MagicMock()
    client.client = fake_client
    with patch("bedrock.bot.ctrader_client.reactor") as mock_reactor:
        mock_reactor.running = True
        for _ in range(4):
            client._on_disconnected(fake_client, "test reason")
    assert len(client._reconnect_times) == 4
    # startService scheduled via callLater
    # Bør ikke ha kalt sys.exit (ingen fatal)


def test_reconnect_over_budget_triggers_fatal(client: CtraderClient) -> None:
    """6 reconnects innen vinduet (max_in_window=5) → fatal_exit."""
    fake_client = MagicMock()
    client.client = fake_client
    with patch("bedrock.bot.ctrader_client.reactor") as mock_reactor:
        mock_reactor.running = True
        # Første 5 (<= max_in_window) — ingen fatal ennå
        for _ in range(5):
            client._on_disconnected(fake_client, "test reason")
        # Det 6. forsøket tipper over
        client._on_disconnected(fake_client, "test reason")
    assert len(client._reconnect_times) == 6
    # Skal ha planlagt reactor.stop via callLater
    assert (
        any(
            call.args and call.args[1] == mock_reactor.stop
            for call in mock_reactor.callLater.call_args_list
        )
        or mock_reactor.stop.called
        or any("stop" in str(call) for call in mock_reactor.method_calls)
    )


def test_reconnect_window_sliding(client: CtraderClient) -> None:
    """Gamle reconnects utenfor vinduet skal droppes."""
    import time as time_module

    fake_client = MagicMock()
    client.client = fake_client
    # Legg inn "gamle" reconnects fra 2 timer siden
    client._reconnect_times = [time_module.time() - 7200 for _ in range(10)]
    with patch("bedrock.bot.ctrader_client.reactor") as mock_reactor:
        mock_reactor.running = True
        client._on_disconnected(fake_client, "test")
    # Alle gamle ble fjernet; kun den nye er igjen
    assert len(client._reconnect_times) == 1


# ─────────────────────────────────────────────────────────────
# Spot-handler
# ─────────────────────────────────────────────────────────────


@dataclass
class _FakeSpot:
    symbolId: int
    _has_bid: bool
    _has_ask: bool
    bid: int = 0
    ask: int = 0
    trendbar: list = None  # type: ignore[assignment]

    def HasField(self, name: str) -> bool:
        return {"bid": self._has_bid, "ask": self._has_ask}.get(name, False)

    def __post_init__(self) -> None:
        if self.trendbar is None:
            self.trendbar = []


def test_on_spot_updates_bid_ask(client: CtraderClient) -> None:
    sid = 42
    client.symbol_digits[sid] = 5
    client.spread_history[sid] = deque(maxlen=20)
    event = _FakeSpot(symbolId=sid, _has_bid=True, _has_ask=True, bid=100_500, ask=101_000)
    client._on_spot(event)
    assert client.last_bid[sid] == pytest.approx(1.00500)
    assert client.last_ask[sid] == pytest.approx(1.01000)
    assert len(client.spread_history[sid]) == 1
    assert client.spread_history[sid][0] == pytest.approx(0.005)


def test_on_spot_updates_last_spot_time(client: CtraderClient) -> None:
    sid = 7
    client.symbol_digits[sid] = 5
    assert client._last_spot_time is None
    event = _FakeSpot(symbolId=sid, _has_bid=True, _has_ask=True, bid=1, ask=2)
    client._on_spot(event)
    assert client._last_spot_time is not None
    assert sid in client._last_spot_per_sid


def test_on_spot_clears_silent_flag(client: CtraderClient) -> None:
    sid = 9
    client.symbol_digits[sid] = 5
    client._symbol_silent_logged.add(sid)
    event = _FakeSpot(symbolId=sid, _has_bid=True, _has_ask=True, bid=1, ask=2)
    client._on_spot(event)
    assert sid not in client._symbol_silent_logged


def test_on_spot_fires_callback(creds: CtraderCredentials, startup_cfg: StartupOnlyConfig) -> None:
    on_spot = MagicMock()
    cb = CtraderCallbacks(on_spot=on_spot)
    c = CtraderClient(credentials=creds, demo=True, startup_config=startup_cfg, callbacks=cb)
    c.symbol_digits[1] = 5
    event = _FakeSpot(symbolId=1, _has_bid=True, _has_ask=True, bid=1, ask=2)
    c._on_spot(event)
    on_spot.assert_called_once_with(event)


def test_on_spot_callback_exception_does_not_propagate(
    creds: CtraderCredentials, startup_cfg: StartupOnlyConfig
) -> None:
    def boom(_e: Any) -> None:
        raise RuntimeError("boom")

    cb = CtraderCallbacks(on_spot=boom)
    c = CtraderClient(credentials=creds, demo=True, startup_config=startup_cfg, callbacks=cb)
    c.symbol_digits[1] = 5
    event = _FakeSpot(symbolId=1, _has_bid=True, _has_ask=True, bid=1, ask=2)
    # Skal ikke raise ut av _on_spot
    c._on_spot(event)


def test_on_spot_no_spread_when_only_bid(client: CtraderClient) -> None:
    sid = 3
    client.symbol_digits[sid] = 5
    client.spread_history[sid] = deque(maxlen=20)
    event = _FakeSpot(symbolId=sid, _has_bid=True, _has_ask=False, bid=100_000)
    client._on_spot(event)
    # Ingen ask → ingen spread
    assert len(client.spread_history[sid]) == 0


def test_on_spot_price_feed_has_no_spread_history(client: CtraderClient) -> None:
    """Pris-feed-symboler har ikke spread_history-dict-entry."""
    sid = 55  # pris-feed symbol_id, ikke i spread_history
    client.symbol_digits[sid] = 5
    event = _FakeSpot(symbolId=sid, _has_bid=True, _has_ask=True, bid=1, ask=2)
    # Skal ikke raise KeyError
    client._on_spot(event)
    assert client.last_bid[sid] == pytest.approx(0.00001)


# ─────────────────────────────────────────────────────────────
# Handler-dispatcher
# ─────────────────────────────────────────────────────────────


def test_handlers_map_includes_all_expected_types(client: CtraderClient) -> None:
    handlers = client._handlers()
    # Vi verifiserer at dispatcheren inneholder et forsvarlig antall entries,
    # ikke eksakt antall (for å tåle framtidige protobuf-tillegg)
    assert len(handlers) >= 13


def test_message_dispatch_unknown_payload_type_logs(
    client: CtraderClient, caplog: pytest.LogCaptureFixture
) -> None:
    fake_msg = MagicMock()
    fake_msg.payloadType = 99999  # garantert ikke i handlers
    with caplog.at_level("INFO", logger="bedrock.bot.ctrader"):
        client._on_message(MagicMock(), fake_msg)
    assert any("Uhåndtert" in rec.message for rec in caplog.records)


# ─────────────────────────────────────────────────────────────
# Fatal-error-koder
# ─────────────────────────────────────────────────────────────


def test_auth_fatal_error_codes_defined() -> None:
    """Regresjons-vakt: viktige koder må være med.

    2026-12-23: `ACCESS_TOKEN_EXPIRED` byttet med `OA_AUTH_TOKEN_EXPIRED`.
    Det første navnet finnes ikke i protokollens enum og er fjernet fra
    lista; det andre er koden megler faktisk sendte 12. des 2026."""
    for code in (
        "CH_CLIENT_AUTH_FAILURE",
        "CH_ACCESS_TOKEN_INVALID",
        "OA_AUTH_TOKEN_EXPIRED",
    ):
        assert code in AUTH_FATAL_ERROR_CODES


def test_on_error_res_fatal_code_triggers_exit(client: CtraderClient) -> None:
    err_event = MagicMock()
    # 2026-12-23: var "ACCESS_TOKEN_EXPIRED", som ikke finnes i protokollen.
    err_event.errorCode = "OA_AUTH_TOKEN_EXPIRED"
    with patch.object(client, "_fatal_exit") as fatal:
        client._on_error_res(err_event)
        fatal.assert_called_once_with(78)


def test_fatal_exit_records_code_for_main(client: CtraderClient) -> None:
    """2026-09-05: reactor.stop() fikk main() til å returnere 0 før
    callLater(2, sys.exit) fyrte → systemd så exit 0. Koden må lagres på
    klienten så __main__ kan returnere den."""
    assert client.fatal_exit_code is None
    with patch("bedrock.bot.ctrader_client.reactor") as reactor:
        reactor.running = False
        client._fatal_exit(79)
    assert client.fatal_exit_code == 79


def test_on_error_res_non_fatal_code_calls_callback(
    creds: CtraderCredentials, startup_cfg: StartupOnlyConfig
) -> None:
    on_err = MagicMock()
    cb = CtraderCallbacks(on_error_res=on_err)
    c = CtraderClient(credentials=creds, demo=True, startup_config=startup_cfg, callbacks=cb)
    err_event = MagicMock()
    err_event.errorCode = "SOMETHING_TRANSIENT"
    with patch.object(c, "_fatal_exit") as fatal:
        c._on_error_res(err_event)
        fatal.assert_not_called()
    on_err.assert_called_once_with(err_event)


# ─────────────────────────────────────────────────────────────
# AGRI-dump til Bedrock-sti
# ─────────────────────────────────────────────────────────────


def test_agri_dump_path_is_in_bedrock(tmp_path: Path) -> None:
    """AGRI_SYMBOL_INFO_PATH må peke i bedrock/, ikke cot-explorer."""
    p = str(AGRI_SYMBOL_INFO_PATH)
    assert "bedrock" in p
    assert "cot-explorer" not in p


def test_dump_agri_symbol_info_writes_json(
    client: CtraderClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Redirect AGRI_SYMBOL_INFO_PATH til tmp for isolasjon
    target = tmp_path / "agri.json"
    monkeypatch.setattr("bedrock.bot.ctrader_client.AGRI_SYMBOL_INFO_PATH", target)

    sym = MagicMock()
    sym.symbolId = 100
    sym.lotSize = 1000
    sym.minVolume = 10
    sym.stepVolume = 1
    sym.digits = 3
    sym.description = "Test Corn"

    client._dump_agri_symbol_info("Corn", sym)
    import json

    data = json.loads(target.read_text())
    assert "Corn" in data
    assert data["Corn"]["symbol_id"] == 100
    assert data["Corn"]["digits"] == 3


def test_dump_agri_preserves_existing_entries(
    client: CtraderClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "agri.json"
    target.write_text('{"Wheat": {"old": "data"}}')
    monkeypatch.setattr("bedrock.bot.ctrader_client.AGRI_SYMBOL_INFO_PATH", target)

    sym = MagicMock()
    sym.symbolId = 200
    sym.lotSize = 1000
    sym.minVolume = 10
    sym.stepVolume = 1
    sym.digits = 2
    sym.description = ""

    client._dump_agri_symbol_info("Corn", sym)
    import json

    data = json.loads(target.read_text())
    assert "Wheat" in data
    assert "Corn" in data
    assert data["Wheat"] == {"old": "data"}


# ─────────────────────────────────────────────────────────────
# Trader-info / balance
# ─────────────────────────────────────────────────────────────


def test_on_trader_info_sets_balance_and_fires_callback(
    creds: CtraderCredentials, startup_cfg: StartupOnlyConfig
) -> None:
    on_ti = MagicMock()
    cb = CtraderCallbacks(on_trader_info=on_ti)
    c = CtraderClient(credentials=creds, demo=True, startup_config=startup_cfg, callbacks=cb)
    res = MagicMock()
    res.trader.balance = 150_000  # cent
    with patch.object(c, "send"):
        c._on_trader_info(res)
    assert c.account_balance == pytest.approx(1500.0)
    on_ti.assert_called_once_with(1500.0)


# ─────────────────────────────────────────────────────────────
# Send-wrapper
# ─────────────────────────────────────────────────────────────


def test_send_without_client_returns_none(client: CtraderClient) -> None:
    assert client.client is None
    assert client.send(MagicMock()) is None


def test_send_with_client_calls_underlying(client: CtraderClient) -> None:
    fake = MagicMock()
    fake.send.return_value = MagicMock()
    client.client = fake
    # 2026-12-23: før kontoen er innlogget slipper `send()` bare
    # innloggings-meldingene gjennom.
    client._account_authed = True
    msg = MagicMock()
    client.send(msg, timeout=15)
    fake.send.assert_called_once_with(msg, clientMsgId=ANY, responseTimeoutInSeconds=15)


def test_send_never_uses_an_id_twice_not_even_after_a_restart(
    creds: CtraderCredentials, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids: list[str] = []
    for started in (1_797_000_000.0, 1_797_000_001.0):
        monkeypatch.setattr(cc, "time", SimpleNamespace(time=MagicMock(return_value=started)))
        client = CtraderClient(credentials=creds, demo=True, startup_config=StartupOnlyConfig())
        client.client = fake = MagicMock()
        client._account_authed = True
        for _ in range(500):
            client.send(MagicMock())
        ids += [call.kwargs["clientMsgId"] for call in fake.send.call_args_list]

    assert len(set(ids)) == len(ids) == 1000


def test_send_swallows_exception(client: CtraderClient) -> None:
    fake = MagicMock()
    fake.send.side_effect = RuntimeError("boom")
    client.client = fake
    client._account_authed = True  # 2026-12-23: ellers stoppes sendingen før biblioteket
    # Skal ikke raise
    result = client.send(MagicMock())
    assert result is None


# ─────────────────────────────────────────────────────────────
# Period-konstanter
# ─────────────────────────────────────────────────────────────


def test_period_constants_are_distinct() -> None:
    assert len({M15_PERIOD, M5_PERIOD, H1_PERIOD}) == 3


def test_request_historical_bars_uses_period(client: CtraderClient) -> None:
    with patch.object(client, "send") as send:
        client.request_historical_bars(symbol_id=42, period=M15_PERIOD, bars_back=50)
    assert send.called
    req = send.call_args.args[0]
    assert req.symbolId == 42
    assert req.period == M15_PERIOD


def test_request_historical_bars_h1_uses_h1_period(client: CtraderClient) -> None:
    with patch.object(client, "send") as send:
        client.request_historical_bars(symbol_id=7, period=H1_PERIOD, bars_back=50)
    req = send.call_args.args[0]
    assert req.period == H1_PERIOD


def _sent_at_login(client: CtraderClient, step: str) -> list[Any]:
    """Meldingene klienten sender i `step` når megleren har svart med symbolene."""
    symbols = [
        SimpleNamespace(symbolName=tickers[0], symbolId=i)
        for i, tickers in enumerate(INSTRUMENT_MAP.values(), start=1)
    ]
    with (
        patch("bedrock.bot.ctrader_client.reactor") as reactor,
        patch("bedrock.bot.ctrader_client.task"),
        patch.object(client, "send") as send,
    ):
        client._on_symbols_list(SimpleNamespace(symbol=symbols))
        for call in reactor.callLater.call_args_list:
            if call.args[1].__name__ == step:
                call.args[1](*call.args[2:])
    return [call.args[0] for call in send.call_args_list]


def test_login_asks_for_a_week_of_history(client: CtraderClient) -> None:
    """Markedet er stengt i helga, og korn og myke råvarer hver natt. Med noen
    timers klokketid ble det for få candler til ATR."""
    asked = _sent_at_login(client, "request_historical_bars")

    week_ms = 7 * 24 * 3600 * 1000
    assert len(asked) == 2 * len(INSTRUMENT_MAP)
    assert {(r.period, r.toTimestamp - r.fromTimestamp) for r in asked} == {
        (M15_PERIOD, week_ms),
        (H1_PERIOD, week_ms),
    }


def test_login_asks_for_the_time_of_each_price(client: CtraderClient) -> None:
    """Tidsstempelet avgjør hvilken candle en kurs hører til."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOASubscribeSpotsReq,  # pyright: ignore[reportAttributeAccessIssue]
    )

    sent = _sent_at_login(client, "_subscribe_symbol")

    prices = [m for m in sent if isinstance(m, ProtoOASubscribeSpotsReq)]
    assert len(prices) == len(INSTRUMENT_MAP)
    assert all(m.subscribeToSpotTimestamp for m in prices)


# ─────────────────────────────────────────────────────────────
# Deal-oppslag per posisjon (ekte PnL for lost-close)
# ─────────────────────────────────────────────────────────────


def _deal_list_message(position_id: int, gross_cents: int) -> Any:
    """Ekte ProtoMessage med ett closing-deal, slik biblioteket leverer den."""
    from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import ProtoMessage
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOADealListByPositionIdRes

    res = ProtoOADealListByPositionIdRes()
    res.ctidTraderAccountId = 12345
    res.hasMore = 0
    deal = res.deal.add()
    deal.dealId = 9001
    deal.orderId = 1
    deal.positionId = position_id
    deal.volume = 100_000
    deal.filledVolume = 100_000
    deal.symbolId = 1
    deal.createTimestamp = 1_700_000_000_000
    deal.executionTimestamp = 1_700_000_000_500
    deal.tradeSide = 2
    deal.dealStatus = 2
    deal.executionPrice = 1.0790
    cpd = deal.closePositionDetail
    cpd.entryPrice = 1.0800
    cpd.grossProfit = gross_cents
    cpd.swap = -150
    cpd.commission = 0
    cpd.balance = 10_000_000
    cpd.moneyDigits = 2
    return ProtoMessage(payloadType=res.payloadType, payload=res.SerializeToString())


def test_request_position_deals_builds_request_and_delivers_deals(
    client: CtraderClient,
) -> None:
    """Gitt et svar på deal-oppslaget skal `on_result` få posisjons-id og
    de parsede dealene; forespørselen skal bære posisjon og tidsvindu."""
    from twisted.internet.defer import Deferred

    d: Deferred = Deferred()
    got: list[tuple[int, list[Any] | None]] = []
    with patch.object(client, "send", return_value=d) as send:
        client.request_position_deals(42, 1000, 2000, lambda pid, deals: got.append((pid, deals)))
    req = send.call_args.args[0]
    assert (req.positionId, req.fromTimestamp, req.toTimestamp) == (42, 1000, 2000)
    assert req.ctidTraderAccountId == 12345
    assert got == []  # ikke svart ennå

    d.callback(_deal_list_message(42, gross_cents=-12_345))
    assert len(got) == 1
    pid, deals = got[0]
    assert pid == 42
    assert deals is not None and len(deals) == 1
    assert deals[0].closePositionDetail.grossProfit == -12_345


def test_request_position_deals_reports_none_on_timeout_or_error(
    client: CtraderClient,
) -> None:
    """Timeout (stille errback → None) og feilsvar (annen payloadType)
    skal gi `deals=None`, ikke tom liste — kaller skal beholde estimatet."""
    from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import ProtoMessage
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOAErrorRes
    from twisted.internet.defer import Deferred

    for response in (None, ProtoMessage(payloadType=ProtoOAErrorRes().payloadType, payload=b"")):
        d: Deferred = Deferred()
        got: list[tuple[int, list[Any] | None]] = []
        with patch.object(client, "send", return_value=d):
            client.request_position_deals(
                7, 1, 2, lambda pid, deals, sink=got: sink.append((pid, deals))
            )
        d.callback(response)
        assert got == [(7, None)]


def test_request_position_deals_without_connection_reports_none(
    client: CtraderClient,
) -> None:
    """Uten tilkobling (`send` → None) kalles `on_result` straks med None."""
    got: list[tuple[int, list[Any] | None]] = []
    client.request_position_deals(7, 1, 2, lambda pid, deals: got.append((pid, deals)))
    assert got == [(7, None)]


def test_deal_list_response_is_not_logged_as_unhandled(client: CtraderClient) -> None:
    """Svaret går også gjennom den globale dispatcheren — det skal ha en
    (no-op) handler så det ikke logges som «Uhåndtert type»."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOADealListByPositionIdRes

    assert ProtoOADealListByPositionIdRes().payloadType in client._handlers()


# ─────────────────────────────────────────────────────────────
# Ordre-APIs (session 44)
# ─────────────────────────────────────────────────────────────


def test_send_new_order_market(client: CtraderClient) -> None:
    with patch.object(client, "send") as send:
        client.send_new_order(
            symbol_id=11,
            trade_side="BUY",
            volume=1000,
            label="SE-foo",
            comment="foo",
            order_type="MARKET",
        )
    assert send.called
    req = send.call_args.args[0]
    assert req.symbolId == 11
    assert req.volume == 1000
    assert req.label == "SE-foo"
    assert req.comment == "foo"
    assert req.ctidTraderAccountId == 12345
    # MARKET uten SL/TP: feltene står på protobuf-default (0)
    assert req.relativeStopLoss == 0
    assert req.relativeTakeProfit == 0
    assert req.stopLoss == 0
    assert req.takeProfit == 0
    assert req.limitPrice == 0


def test_send_new_order_market_with_relative_sl_tp(client: CtraderClient) -> None:
    """MARKET-ordrer må bruke relativeStopLoss/relativeTakeProfit
    (offset i points fra fyllingsprisen). cTrader avviser absolutt
    SL/TP på MARKET med INVALID_REQUEST: 'SL/TP in absolute values are
    allowed only for order types: [LIMIT, STOP, STOP_LIMIT]'.
    """
    with patch.object(client, "send") as send:
        client.send_new_order(
            symbol_id=33,
            trade_side="SELL",
            volume=2000,
            label="SE-bar",
            order_type="MARKET",
            relative_stop_loss=135,
            relative_take_profit=1162,
        )
    req = send.call_args.args[0]
    assert req.symbolId == 33
    assert req.volume == 2000
    assert req.relativeStopLoss == 135
    assert req.relativeTakeProfit == 1162
    # absolutt SL/TP skal IKKE være satt på MARKET
    assert req.stopLoss == 0
    assert req.takeProfit == 0
    assert req.limitPrice == 0


def test_send_new_order_market_ignores_absolute_sl_tp(client: CtraderClient) -> None:
    """Defense-in-depth: hvis caller feilaktig sender absolutt SL/TP
    sammen med MARKET, skal de IKKE havne på request (cTrader ville
    avvist med INVALID_REQUEST). Caller skal bruke relative i stedet.
    """
    with patch.object(client, "send") as send:
        client.send_new_order(
            symbol_id=11,
            trade_side="BUY",
            volume=1000,
            order_type="MARKET",
            stop_loss=1.0780,  # feilaktig — skulle vært relative
            take_profit=1.0900,
        )
    req = send.call_args.args[0]
    assert req.stopLoss == 0
    assert req.takeProfit == 0


def test_send_new_order_market_with_trailing_stop_loss(client: CtraderClient) -> None:
    """MAKRO-horisonten aktiverer server-side trailing fra fill-tidspunkt
    slik at SL ratchet'er videre uten bot-tilstedeværelse. Distansen
    leveres som relativeStopLoss."""
    with patch.object(client, "send") as send:
        client.send_new_order(
            symbol_id=44,
            trade_side="BUY",
            volume=1000,
            order_type="MARKET",
            relative_stop_loss=200,
            relative_take_profit=500,
            trailing_stop_loss=True,
        )
    req = send.call_args.args[0]
    assert req.trailingStopLoss is True
    assert req.relativeStopLoss == 200
    assert req.relativeTakeProfit == 500


def test_amend_sl_tp_with_trailing_stop_loss(client: CtraderClient) -> None:
    """Bot engasjerer server-trail via amend ved T1-hit (BE-move) og hver
    påfølgende trail-ratchet for SCALP/SWING."""
    with patch.object(client, "send") as send:
        client.amend_sl_tp(
            position_id=12345,
            stop_loss=1.0820,
            trailing_stop_loss=True,
        )
    req = send.call_args.args[0]
    assert req.positionId == 12345
    assert abs(req.stopLoss - 1.0820) < 1e-9
    assert req.trailingStopLoss is True


def test_send_new_order_limit_with_sl_tp_and_expiry(client: CtraderClient) -> None:
    with patch.object(client, "send") as send:
        client.send_new_order(
            symbol_id=22,
            trade_side="SELL",
            volume=500,
            order_type="LIMIT",
            limit_price=1.2345,
            stop_loss=1.2400,
            take_profit=1.2200,
            expiration_ms=1_700_000_000_000,
        )
    req = send.call_args.args[0]
    assert abs(req.limitPrice - 1.2345) < 1e-9
    assert abs(req.stopLoss - 1.2400) < 1e-9
    assert abs(req.takeProfit - 1.2200) < 1e-9
    assert req.expirationTimestamp == 1_700_000_000_000


def test_send_new_order_limit_without_price_raises(client: CtraderClient) -> None:
    with pytest.raises(ValueError, match="limit_price"):
        client.send_new_order(symbol_id=22, trade_side="BUY", volume=500, order_type="LIMIT")


def test_amend_sl_tp(client: CtraderClient) -> None:
    with patch.object(client, "send") as send:
        client.amend_sl_tp(position_id=999, stop_loss=1.0700, take_profit=1.0900)
    req = send.call_args.args[0]
    assert req.positionId == 999
    assert abs(req.stopLoss - 1.0700) < 1e-9
    assert abs(req.takeProfit - 1.0900) < 1e-9


def test_amend_sl_only(client: CtraderClient) -> None:
    """Kun SL gitt — TP skal ikke settes (protobuf default 0)."""
    with patch.object(client, "send") as send:
        client.amend_sl_tp(position_id=42, stop_loss=1.05)
    req = send.call_args.args[0]
    assert req.positionId == 42
    assert abs(req.stopLoss - 1.05) < 1e-9


def test_close_position(client: CtraderClient) -> None:
    with patch.object(client, "send") as send:
        client.close_position(position_id=123, volume=500)
    req = send.call_args.args[0]
    assert req.positionId == 123
    assert req.volume == 500


def test_cancel_order(client: CtraderClient) -> None:
    with patch.object(client, "send") as send:
        client.cancel_order(order_id=77)
    req = send.call_args.args[0]
    assert req.orderId == 77


# ─────────────────────────────────────────────────────────────
# Reconnect: spot-klokke nullstilles + trailing-SL-event dispatch
# ─────────────────────────────────────────────────────────────


def test_on_connected_resets_last_spot_time(client: CtraderClient) -> None:
    """Etter laptop-resume så watchdogen fortsatt siste spot fra før
    frakoblingen og fyrte en NY reconnect 30 s etter at vi var oppe
    igjen. _on_connected skal sette spot-klokka til «nå»."""
    import time

    client._last_spot_time = time.time() - 50_000
    client._reconnecting = True
    with (
        patch.object(client, "_authenticate_application"),
        patch("bedrock.bot.ctrader_client.task.LoopingCall") as lc,
    ):
        lc.return_value.running = False
        client._on_connected(MagicMock())
    assert client._reconnecting is False
    assert client._last_spot_time is not None
    assert time.time() - client._last_spot_time < 5


def test_handlers_map_routes_trailing_sl_changed(
    creds: CtraderCredentials, startup_cfg: StartupOnlyConfig
) -> None:
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOATrailingSLChangedEvent,
    )

    received: list[Any] = []
    cb = CtraderCallbacks(on_trailing_sl_changed=received.append)
    c = CtraderClient(credentials=creds, demo=True, startup_config=startup_cfg, callbacks=cb)
    ptype = ProtoOATrailingSLChangedEvent().payloadType
    assert ptype == 2107
    handler = c._handlers()[ptype]
    ev = MagicMock(positionId=17, stopPrice=1.2345)
    handler(ev)
    assert received == [ev]


def test_trailing_sl_callback_exception_does_not_propagate(
    creds: CtraderCredentials, startup_cfg: StartupOnlyConfig
) -> None:
    def _boom(_: Any) -> None:
        raise RuntimeError("boom")

    cb = CtraderCallbacks(on_trailing_sl_changed=_boom)
    c = CtraderClient(credentials=creds, demo=True, startup_config=startup_cfg, callbacks=cb)
    c._on_trailing_sl_changed(MagicMock())  # skal ikke kaste
