"""Åpne nettsider skal ikke kunne stenge boten ute fra signal-serveren.

Hver åpen side holder på en tråd i serveren. Med fire tråder og ingen grense
fikk ikke boten hentet setupene når fire sider var åpne (funnet 2026-12-29).
Testene her kjører den ekte webserveren (waitress) og ekte forbindelser.
"""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from flask import Flask
from pydantic import ValidationError
from waitress.server import create_server

from bedrock.cli.server import server_cmd
from bedrock.signal_server import create_app
from bedrock.signal_server.config import ServerConfig
from bedrock.signal_server.file_watcher import EventBroker

THREADS = 4
MAX_PAGES = 2
BROWSER_CONNECTIONS = 6  # så mange holder en nettleser til samme server


class _Page:
    """En åpen nettside. Forbindelsen står så lenge svaret holdes."""

    def __init__(self, port: int) -> None:
        self._connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self._connection.request("GET", "/api/ui/events")
        self._response = self._connection.getresponse()
        self.status = self._response.status

    def hears(self) -> bytes:
        """Neste linje fra serveren som ikke er tom."""
        while not (line := self._response.readline().strip()):
            pass
        return line

    def close(self) -> None:
        self._response.close()
        self._connection.close()


class _Server:
    """Signal-serveren på en ledig port, med få tråder."""

    def __init__(self, tmp_path: Path) -> None:
        signals = tmp_path / "signals_bot.json"
        signals.write_text("[]", encoding="utf-8")
        cfg = ServerConfig(
            threads=THREADS,
            max_live_pages=MAX_PAGES,
            signals_bot_path=signals,
            event_blackout_enabled=False,
        )
        app = create_app(cfg)
        self.broker = EventBroker(max_subscribers=cfg.max_live_pages)
        app.extensions["bedrock_event_broker"] = self.broker
        listener = socket.create_server(("127.0.0.1", 0))
        self._port: int = listener.getsockname()[1]
        self._server: Any = create_server(app, sockets=[listener], threads=cfg.threads)
        threading.Thread(target=self._server.run, daemon=True).start()

    def open_page(self) -> _Page:
        return _Page(self._port)

    def bot_fetches_signals(self) -> dict[str, Any]:
        bot = http.client.HTTPConnection("127.0.0.1", self._port, timeout=5)
        try:
            bot.request("GET", "/bot/signals")
            response = bot.getresponse()
            assert response.status == 200
            return json.loads(response.read())
        finally:
            bot.close()

    def wait_for_pages(self, count: int) -> None:
        deadline = time.monotonic() + 5
        while self.broker.subscriber_count() != count and time.monotonic() < deadline:
            time.sleep(0.02)
        assert self.broker.subscriber_count() == count

    def stop(self) -> None:
        # Trådene først, og så lukker serveren seg selv i sin egen tråd. Ellers
        # hender det at de bruker en forbindelse som nettopp ble lukket.
        self._server.task_dispatcher.shutdown()
        self._server.trigger.pull_trigger(self._server.close)


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Server]:
    # Serveren merker at en side er lukket først når den skriver til den.
    monkeypatch.setattr("bedrock.signal_server.endpoints.ui._SSE_KEEPALIVE_SEC", 0.05)
    running = _Server(tmp_path)
    yield running
    running.stop()


def test_bot_gets_signals_with_more_open_pages_than_threads(server: _Server) -> None:
    pages = [server.open_page() for _ in range(THREADS + 2)]
    try:
        refused = THREADS + 2 - MAX_PAGES
        assert [page.status for page in pages] == [200] * MAX_PAGES + [503] * refused
        assert server.bot_fetches_signals()["signals"] == []
        # De som slapp inn, er fortsatt åpne og får meldinger.
        server.wait_for_pages(MAX_PAGES)
        assert [page.hears() for page in pages[:MAX_PAGES]] == [b"event: connected"] * MAX_PAGES
    finally:
        for page in pages:
            page.close()


def test_a_closed_page_leaves_its_place_to_the_next(server: _Server) -> None:
    pages = [server.open_page() for _ in range(MAX_PAGES)]
    refused = server.open_page()
    assert refused.status == 503

    pages.pop(0).close()
    server.wait_for_pages(MAX_PAGES - 1)

    pages.append(server.open_page())
    assert pages[-1].status == 200
    for page in (*pages, refused):
        page.close()
    server.wait_for_pages(0)


def test_a_page_that_is_never_read_gives_its_place_back(tmp_path: Path) -> None:
    """Går siden vekk før første melding er sendt, skal plassen likevel bli ledig."""
    broker = EventBroker(max_subscribers=1)
    app = create_app(ServerConfig(signals_bot_path=tmp_path / "ingen.json"))
    app.extensions["bedrock_event_broker"] = broker

    response = app.test_client().get("/api/ui/events", buffered=False)
    assert broker.subscriber_count() == 1
    response.close()
    assert broker.subscriber_count() == 0


def test_the_command_starts_with_room_for_the_bot(tmp_path: Path) -> None:
    """`bedrock server` skal bruke grensene fra config, ikke egne tall."""
    started: dict[str, Any] = {}

    def fake_serve(app: Flask, **kwargs: Any) -> None:
        started.update(kwargs, broker=app.extensions["bedrock_event_broker"])

    with patch("waitress.serve", fake_serve):
        result = CliRunner().invoke(server_cmd, ["--data-root", str(tmp_path)])
    assert result.exit_code == 0, result.output

    cfg = ServerConfig()
    pages = sum(started["broker"].subscribe().open() for _ in range(cfg.threads))
    assert (started["threads"], pages) == (cfg.threads, cfg.max_live_pages)


def test_open_pages_leave_room_in_the_browser_too() -> None:
    """Med seks åpne sider brukte de alle forbindelsene, og ingen av dem fikk
    hentet nye tall. Over grensen spør siden selv i stedet."""
    assert ServerConfig().max_live_pages < BROWSER_CONNECTIONS


@pytest.mark.parametrize("pages", [4, 5])
def test_config_refuses_to_give_every_thread_to_pages(pages: int) -> None:
    with pytest.raises(ValidationError, match="stenge boten ute"):
        ServerConfig(threads=4, max_live_pages=pages)
