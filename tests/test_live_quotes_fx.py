from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from common.config import Settings
from portfolio.assets import ASSETS, AssetProvider
from portfolio.fx import ECB_REFERENCE, FXProvider
from portfolio.quotes import LiveQuotes
from portfolio.service import PortfolioService
from research.pit import PointInTimeStore

NOW = datetime(2026, 11, 27, 15, 30, tzinfo=UTC)


class FakeSocket:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = asyncio.Queue()

    async def recv(self):
        state = await self.incoming.get()
        if isinstance(state, Exception):
            raise state
        return json.dumps(state)

    async def send(self, data):
        await self.sent.put(json.loads(data))

    def server(self, *rows):
        self.incoming.put_nowait(rows)


async def until(condition):
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.001)


def quote_row(ticker="SPY", timestamp="2026-11-27T15:29:59.999999980Z", **update):
    return {
        "T": "q",
        "S": ticker,
        "t": timestamp,
        "bp": 600.01,
        "ap": 600.04,
        "bs": 8,
        "as": 20,
        "c": ["R"],
        **update,
    }


async def test_authenticated_socket_dynamic_subscriptions_reconnect_and_generation():
    sockets = [FakeSocket(), FakeSocket()]

    @asynccontextmanager
    async def socket_factory(url, **options):
        assert url == "wss://stream.data.alpaca.markets/v2/iex"
        assert options["ping_interval"] == 15
        socket = sockets.pop(0)
        socket.server({"T": "success", "msg": "connected"})
        yield socket

    first, second = sockets
    snapshot_calls = []

    def snapshot(request):
        snapshot_calls.append(request.url.params["symbols"])
        assert request.url.params["feed"] == "iex"
        return httpx.Response(
            200,
            json={
                "SPY": {"latestQuote": quote_row()},
                "QQQ": {"latestQuote": quote_row("QQQ", timestamp="2026-11-27T15:14:00Z")},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(snapshot)) as client:
        provider = LiveQuotes(
            client,
            "test-key",
            "test-secret",
            clock=lambda: NOW,
            socket_factory=socket_factory,
            retry_seconds=0.01,
        )
        await provider.set_symbols(["SPY", "QQQ"])
        task = asyncio.create_task(provider.run())
        try:
            async with asyncio.timeout(2):
                assert await first.sent.get() == {
                    "action": "auth",
                    "key": "test-key",
                    "secret": "test-secret",
                }
                first.server({"T": "success", "msg": "authenticated"})
                assert await first.sent.get() == {"action": "subscribe", "quotes": ["QQQ", "SPY"]}
                await until(lambda: bool(snapshot_calls))
                assert provider.latest("SPY").source == "alpaca_rest"
                assert provider.latest("QQQ") is None
                assert provider.fillable("SPY", NOW) is None
                first.server({"T": "subscription", "quotes": ["SPY", "QQQ"]}, quote_row())
                await until(lambda: provider.fillable("SPY", NOW) is not None)
                fill = provider.fillable("SPY", NOW)
                assert fill.bid_size == 8 and fill.ask_size == 20
                assert fill.timestamp_ns % 1_000_000_000 == 999_999_980
                assert not provider.fillable("SPY", NOW + timedelta(seconds=4))
                first.server(quote_row(timestamp="2026-11-27T15:29:59.999999975Z", bp=599))
                await asyncio.sleep(0.01)
                assert provider.fillable("SPY", NOW).bid == 600.01

                await provider.set_symbols(["QQQ", "DIA"])
                assert not provider.fillable("SPY", NOW)
                assert await first.sent.get() == {"action": "unsubscribe", "quotes": ["SPY"]}
                assert await first.sent.get() == {"action": "subscribe", "quotes": ["DIA"]}
                first.server({"T": "subscription", "quotes": ["QQQ", "DIA"]}, quote_row("QQQ"))
                await until(lambda: provider.fillable("QQQ", NOW) is not None)
                first.incoming.put_nowait(OSError("network cut"))
                await until(lambda: not provider.health()["connected"])
                assert not provider.fillable("QQQ", NOW)
                assert (await second.sent.get())["action"] == "auth"
                second.server({"T": "success", "msg": "authenticated"})
                assert (await second.sent.get())["quotes"] == ["DIA", "QQQ"]
                second.server({"T": "subscription", "quotes": ["QQQ", "DIA"]}, quote_row("QQQ", **{"as": 0}))
                await until(lambda: provider.latest("QQQ") is not None)
                assert not provider.fillable("QQQ", NOW)
                second.server(quote_row("QQQ"))
                await until(lambda: provider.fillable("QQQ", NOW) is not None)
                assert provider.fillable("QQQ", NOW).connection == 2
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


async def test_iex_symbol_cap_preserves_priority_order():
    async with httpx.AsyncClient() as client:
        provider = LiveQuotes(client, "k", "s")
        symbols = [f"X{index}" for index in reversed(range(35))]
        assert await provider.set_symbols(symbols + [symbols[0]]) == tuple(symbols[:30])
        assert provider.overflow == tuple(symbols[30:])


async def test_live_pit_archives_changed_same_nanosecond_quotes_and_withdrawals():
    now = NOW
    async with httpx.AsyncClient() as client:
        with PointInTimeStore() as store:
            provider = LiveQuotes(client, "fixture", "fixture", clock=lambda: now)
            pool = await provider.set_symbols(["SPY"])
            sent = set(pool)
            provider.connected = True
            provider.connection = 1
            provider._process({"T": "subscription", "quotes": ["SPY"]}, sent)
            service = PortfolioService(Settings.model_construct(), None, None, provider, None, {}, pit=store)

            provider._process(quote_row(), sent)
            await service.archive_quotes(now, pool)
            first = store.quotes_as_of(now)[0]

            now += timedelta(seconds=1)
            provider._process(quote_row(bp=600.02), sent)
            await service.archive_quotes(now, pool)
            corrected = store.quotes_as_of(now)[0]
            assert corrected.quote_key == first.quote_key and corrected.bid == 600.02
            assert store.quotes_as_of(NOW) == [first]

            now += timedelta(seconds=1)
            provider._process(quote_row(bp=600.02, bs=0), sent)
            assert provider.fillable("SPY", now) is None
            await service.archive_quotes(now, pool)
            withdrawal = store.quotes_as_of(now)[0]
            assert withdrawal.quote_key == first.quote_key and withdrawal.bid_size == 0

            now += timedelta(seconds=1)
            provider._process(quote_row(bp=600.02, bs=0), sent)
            await service.archive_quotes(now, pool)
            assert store.quote_versions(now) == [first, corrected, withdrawal]


async def test_ecb_cross_rate_cache_etag_and_stale_fail_closed():
    xml = b"""
        <gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01">
          <Cube xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
            <Cube time="2026-11-26"><Cube currency="USD" rate="1.1"/><Cube currency="CNY" rate="7.7"/></Cube>
          </Cube>
        </gesmes:Envelope>
    """
    calls = []

    def respond(request):
        assert str(request.url) == ECB_REFERENCE
        calls.append(request.headers.get("If-None-Match"))
        if len(calls) > 1:
            return httpx.Response(304)
        return httpx.Response(200, headers={"ETag": '"daily-ref"'}, content=xml)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        provider = FXProvider(client)
        result = await provider.get(NOW)
        assert result.rate == Decimal(7)
        assert result.source_url == ECB_REFERENCE
        assert result.observed_date.isoformat() == "2026-11-26"
        assert result.timestamp.date() == result.observed_date
        assert result.fetched_at == NOW
        assert await provider.get(NOW + timedelta(minutes=10)) == result
        assert calls == [None]
        assert await provider.get(NOW + timedelta(minutes=31)) == result
        assert calls == [None, '"daily-ref"']
        assert await provider.get(NOW + timedelta(days=6)) is None


async def test_asset_metadata_is_read_only_paper_https_and_borrow_status_precedence():
    calls = []

    def respond(request):
        calls.append(request)
        assert request.method == "GET"
        assert str(request.url) == f"{ASSETS}/SPY"
        return httpx.Response(
            200,
            json={
                "symbol": "SPY",
                "tradable": True,
                "status": "active",
                "class": "us_equity",
                "marginable": True,
                "shortable": True,
                "fractionable": True,
                "borrow_status": "hard_to_borrow",
                "easy_to_borrow": True,
                "attributes": ["fractional_eh_enabled"],
                "exchange": "ARCA",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        provider = AssetProvider(client, "test-key", "test-secret", clock=lambda: NOW)
        asset = await provider.get("spy")
        assert asset.tradable and asset.shortable and asset.marginable and asset.fractionable
        assert not asset.easy_to_borrow
        assert "fractional_eh_enabled" in asset.attributes
        assert await provider.get("SPY") == asset
        assert await provider.get("../../orders") is None
        assert len(calls) == 1
