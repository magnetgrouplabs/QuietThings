"""Stock transport: REST power state, Wake-on-LAN, KEY_POWER."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from custom_components.quietthings import stock as stock_mod
from custom_components.quietthings.stock import (
    StockError,
    StockTv,
    magic_packet,
    send_magic_packet,
)

MAC = "aa:bb:cc:dd:ee:ff"


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(stock_mod, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(stock_mod, "WAKE_DEADLINE", 0.3)
    monkeypatch.setattr(stock_mod, "WOL_BURST_GAP", 0)
    monkeypatch.setattr(stock_mod, "STANDBY_WAIT", 0.05)


def make_tv(hass, states, token_callback=None, host="192.0.2.10"):
    """StockTv whose power_state walks `states`, repeating the last."""
    tv = StockTv(
        async_get_clientsession(hass),
        host,
        MAC,
        "192.0.2.255",
        "tok",
        token_callback,
    )
    queue = list(states)

    async def power_state(timeout=5.0):
        tv.poll_timeouts.append(timeout)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    tv.poll_timeouts = []
    tv.power_state = power_state
    return tv


def key_count(mock_remote):
    return mock_remote[1].send_command.await_count


def test_magic_packet_bytes():
    packet = magic_packet(MAC)
    mac = bytes.fromhex("aabbccddeeff")
    assert packet == b"\xff" * 6 + mac * 16
    assert len(packet) == 102


# ---- WoL burst (rows 10, 11) ---------------------------------------------------


async def test_send_magic_packet_burst():
    transport = MagicMock()
    loop_mock = AsyncMock(return_value=(transport, None))
    with patch("asyncio.BaseEventLoop.create_datagram_endpoint", loop_mock):
        await send_magic_packet(MAC, ["192.0.2.10", "192.0.2.255"])
    assert loop_mock.call_args.kwargs["allow_broadcast"] is True
    packet = magic_packet(MAC)
    assert len(packet) == 102
    expected = [
        (packet, (address, port))
        for _ in range(3)
        for address in ("192.0.2.10", "192.0.2.255")
        for port in (9, 7)
    ]
    assert [c.args for c in transport.sendto.call_args_list] == expected
    assert len(expected) == 12
    transport.close.assert_called_once()


async def test_send_magic_packet_gap_between_rounds(monkeypatch):
    monkeypatch.setattr(stock_mod, "WOL_BURST_GAP", 0.1)
    transport = MagicMock()
    loop_mock = AsyncMock(return_value=(transport, None))
    sleep = AsyncMock()
    with (
        patch("asyncio.BaseEventLoop.create_datagram_endpoint", loop_mock),
        patch.object(stock_mod.asyncio, "sleep", sleep),
    ):
        await send_magic_packet(MAC, ["192.0.2.255"])
    assert [c.args for c in sleep.await_args_list] == [(0.1,), (0.1,)]


async def test_send_magic_packet_closes_on_bad_mac():
    transport = MagicMock()
    loop_mock = AsyncMock(return_value=(transport, None))
    with patch("asyncio.BaseEventLoop.create_datagram_endpoint", loop_mock):
        with pytest.raises(ValueError):
            await send_magic_packet("zz", ["192.0.2.255"])


def _endpoint_failing(fail):
    """Fake create_datagram_endpoint: sendto reports through error_received like asyncio."""
    transport = MagicMock()

    async def create(self, factory, **kwargs):
        protocol = factory()

        def sendto(data, addr):
            if fail(addr):
                protocol.error_received(OSError(113, "no route"))

        transport.sendto.side_effect = sendto
        return transport, protocol

    return transport, patch("asyncio.BaseEventLoop.create_datagram_endpoint", create)


async def test_send_magic_packet_all_datagrams_fail_raises(caplog):
    # asyncio hands datagram send errors to error_received instead of raising.
    caplog.set_level(logging.DEBUG, logger=stock_mod.__name__)
    transport, endpoint = _endpoint_failing(lambda addr: True)
    with endpoint:
        with pytest.raises(OSError):
            await send_magic_packet(MAC, ["192.0.2.10", "192.0.2.255"])
    assert "WoL datagram send error" in caplog.text
    transport.close.assert_called_once()


async def test_send_magic_packet_partial_failure_does_not_raise():
    # Unicast fails, broadcast goes out: the burst still counts as sent.
    transport, endpoint = _endpoint_failing(lambda addr: addr[0] == "192.0.2.10")
    with endpoint:
        await send_magic_packet(MAC, ["192.0.2.10", "192.0.2.255"])


async def test_power_on_real_send_failure_warns_and_continues(hass, mock_remote, caplog):
    transport, endpoint = _endpoint_failing(lambda addr: True)
    tv = make_tv(hass, ["standby", "standby", "standby", "on"])
    with endpoint:
        await tv.power_on()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "OSError" in warnings[0].getMessage()
    assert key_count(mock_remote) == 1


async def test_wake_targets_host_and_broadcast(hass, mock_wol, mock_remote):
    tv = make_tv(hass, ["unreachable", "on"])
    await tv.power_on()
    mock_wol.assert_awaited_once_with(MAC, ["192.0.2.10", "192.0.2.255"])


async def test_wake_hostname_uses_broadcast_only(hass, mock_wol, mock_remote):
    tv = make_tv(hass, ["unreachable", "on"], host="tv.example.test")
    await tv.power_on()
    mock_wol.assert_awaited_once_with(MAC, ["192.0.2.255"])


async def test_wake_host_equals_broadcast_sent_once(hass, mock_wol, mock_remote):
    tv = make_tv(hass, ["unreachable", "on"], host="192.0.2.255")
    await tv.power_on()
    mock_wol.assert_awaited_once_with(MAC, ["192.0.2.255"])


# ---- polling (rows 13, 16) ------------------------------------------------------


async def test_device_info_and_power_state(hass, aioclient_mock):
    aioclient_mock.get(
        "http://192.0.2.10:8001/api/v2/",
        json={"device": {"id": "x", "PowerState": "Standby"}},
    )
    tv = StockTv(async_get_clientsession(hass), "192.0.2.10", MAC, "b")
    assert (await tv.device_info())["id"] == "x"
    assert await tv.power_state() == "standby"


async def test_power_state_unreachable(hass, aioclient_mock):
    aioclient_mock.get("http://192.0.2.10:8001/api/v2/", exc=TimeoutError())
    tv = StockTv(async_get_clientsession(hass), "192.0.2.10", MAC, "b")
    assert await tv.power_state() == "unreachable"
    with pytest.raises(StockError):
        await tv.device_info()


async def test_wake_uses_short_poll_timeout_default_stays_5(hass, mock_wol, mock_remote):
    tv = StockTv(async_get_clientsession(hass), "192.0.2.10", MAC, "b")
    info = AsyncMock(return_value={"PowerState": "On"})
    tv.device_info = info
    await tv.power_on()
    assert info.await_args.args == (stock_mod.WAKE_POLL_TIMEOUT,)
    assert stock_mod.WAKE_POLL_TIMEOUT == 1.5
    await tv.power_state()
    assert info.await_args.args == (5.0,)


# ---- power on (rows 1-9, 12, 14) ------------------------------------------------


async def test_power_on_already_on(hass, mock_wol, mock_remote):
    tv = make_tv(hass, ["on"])
    await tv.power_on()
    mock_wol.assert_not_called()
    mock_remote[1].open.assert_not_called()
    assert tv.poll_timeouts == [stock_mod.WAKE_POLL_TIMEOUT]


async def test_power_on_standby_burst_and_key_in_first_round(hass, mock_wol, mock_remote):
    order = []
    mock_wol.side_effect = lambda *a: order.append("wol")
    mock_remote[1].send_command.side_effect = lambda *a: order.append("key")
    tv = make_tv(hass, ["standby", "standby", "on"])
    await tv.power_on()
    assert order[:2] == ["wol", "key"]
    assert order.count("key") == 1
    cmd = mock_remote[1].send_command.await_args.args[0]
    assert cmd.params["DataOfCmd"] == "KEY_POWER"
    mock_remote[1].close.assert_awaited()


async def test_power_on_silent_then_standby(hass, mock_wol, mock_remote):
    tv = make_tv(
        hass, ["unreachable", "unreachable", "standby", "standby", "on"]
    )
    await tv.power_on()
    assert mock_wol.await_count >= 2
    assert key_count(mock_remote) == 1


async def test_power_on_silent_then_on_no_key(hass, mock_wol, mock_remote):
    tv = make_tv(hass, ["unreachable", "unreachable", "on"])
    await tv.power_on()
    assert mock_wol.await_count >= 1
    mock_remote[1].open.assert_not_called()
    mock_remote[1].send_command.assert_not_called()


async def test_power_on_never_answers(hass, mock_wol, mock_remote, caplog):
    tv = make_tv(hass, ["unreachable"])
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(
        StockError, match=r"did not confirm power on within .* s \(last state: 'unreachable'\)"
    ) as err:
        await tv.power_on()
    assert loop.time() - started < stock_mod.WAKE_DEADLINE + 0.2
    assert mock_wol.await_count > 1
    mock_remote[1].send_command.assert_not_called()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert [r.getMessage() for r in warnings] == [str(err.value)]


async def test_power_on_standby_stays_standby_after_key(hass, mock_wol, mock_remote):
    tv = make_tv(hass, ["standby"])
    with pytest.raises(StockError, match=r"last state: 'standby'"):
        await tv.power_on()
    assert key_count(mock_remote) == 1


async def test_power_on_empty_state_sends_one_key(hass, mock_wol, mock_remote):
    tv = make_tv(hass, ["", "", "on"])
    await tv.power_on()
    assert key_count(mock_remote) == 1
    cmd = mock_remote[1].send_command.await_args.args[0]
    assert cmd.params["DataOfCmd"] == "KEY_POWER"


async def test_power_on_empty_state_timeout_message_shows_it(hass, mock_wol, mock_remote):
    tv = make_tv(hass, [""])
    with pytest.raises(StockError, match=r"last state: ''\)"):
        await tv.power_on()
    assert key_count(mock_remote) == 1


async def test_power_on_key_failure_logged_no_retry_then_on(
    hass, mock_wol, mock_remote, caplog
):
    caplog.set_level(logging.DEBUG, logger=stock_mod.__name__)
    mock_remote[1].open.side_effect = ConnectionRefusedError()
    tv = make_tv(hass, ["standby", "standby", "standby", "on"])
    await tv.power_on()
    mock_remote[1].open.assert_awaited_once()
    mock_remote[1].send_command.assert_not_called()
    assert "KEY_POWER failed" in caplog.text
    assert "ConnectionRefusedError" in caplog.text


async def test_power_on_key_failure_ends_in_deadline_error(hass, mock_wol, mock_remote):
    mock_remote[1].open.side_effect = ConnectionRefusedError()
    tv = make_tv(hass, ["standby"])
    with pytest.raises(StockError, match=r"last state: 'standby'"):
        await tv.power_on()
    mock_remote[1].open.assert_awaited_once()
    assert mock_wol.await_count > 1


async def test_power_on_key_retried_when_nothing_was_sent(hass, mock_wol, mock_remote):
    # First attempt: 8002 opens but the TV is already on, so no key. Later standby: retry.
    tv = make_tv(hass, ["standby", "on", "standby", "standby", "on"])
    await tv.power_on()
    assert mock_remote[1].open.await_count == 2
    assert key_count(mock_remote) == 1


async def test_power_on_hung_poll_hits_deadline(hass, mock_wol, mock_remote):
    tv = make_tv(hass, ["unreachable"])

    async def hang(timeout=5.0):
        await asyncio.sleep(3600)

    tv.power_state = hang
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(StockError, match="did not confirm"):
        await tv.power_on()
    assert loop.time() - started < stock_mod.WAKE_DEADLINE + 0.2


async def test_power_on_hung_8002_open_hits_deadline(hass, mock_wol, mock_remote):
    async def hang(*args):
        await asyncio.sleep(3600)

    mock_remote[1].open.side_effect = hang
    tv = make_tv(hass, ["standby"])
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(StockError, match=r"last state: 'standby'"):
        await tv.power_on()
    assert loop.time() - started < stock_mod.WAKE_DEADLINE + 0.2
    # The burst goes out before 8002 is touched, so a stalled 8002 cannot block it.
    assert mock_wol.await_count >= 1


async def test_power_on_hung_close_is_bounded(hass, mock_wol, mock_remote, monkeypatch):
    monkeypatch.setattr(stock_mod, "CLOSE_TIMEOUT", 0.05)

    async def hang(*args):
        await asyncio.sleep(3600)

    mock_remote[1].open.side_effect = hang
    mock_remote[1].close.side_effect = hang
    tv = make_tv(hass, ["standby"])
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(StockError, match=r"did not confirm"):
        await tv.power_on()
    assert loop.time() - started < stock_mod.WAKE_DEADLINE + 0.2


async def test_power_on_polls_at_least_poll_interval_apart(
    hass, mock_wol, mock_remote, monkeypatch
):
    monkeypatch.setattr(stock_mod, "POLL_INTERVAL", 0.05)
    tv = make_tv(hass, ["unreachable"])
    with pytest.raises(StockError):
        await tv.power_on()
    # 0.3 s deadline at 0.05 s spacing allows at most 7 polls (a sleep(0) loop makes thousands).
    assert 3 <= len(tv.poll_timeouts) <= 7
    assert 3 <= mock_wol.await_count <= 7


@pytest.mark.parametrize("error", [OSError("net down"), ValueError("bad mac")])
async def test_power_on_wol_failure_warns_and_continues(
    hass, mock_wol, mock_remote, caplog, error
):
    mock_wol.side_effect = error
    tv = make_tv(hass, ["standby", "standby", "standby", "on"])
    await tv.power_on()
    assert key_count(mock_remote) == 1
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert type(error).__name__ in warnings[0].getMessage()
    assert MAC not in caplog.text


async def test_power_on_debug_log_has_no_secrets(hass, mock_wol, mock_remote, caplog):
    caplog.set_level(logging.DEBUG, logger=stock_mod.__name__)
    tv = make_tv(hass, ["unreachable", "standby", "standby", "on"])
    await tv.power_on()
    text = caplog.text
    assert "Wake poll: unreachable" in text
    assert "Wake poll: on" in text
    assert "WoL burst 1" in text
    assert "KEY_POWER sent" in text
    assert "TV is on after" in text
    for secret in ("ws-token-SECRET-456", "'tok'", MAC, MAC.replace(":", "")):
        assert secret.lower() not in text.lower()


async def test_power_off_sends_key_when_on(hass, mock_remote):
    tv = make_tv(hass, ["on", "on", "standby"])
    await tv.power_off()
    assert mock_remote[1].send_command.await_count == 1


async def test_power_off_noop_in_standby(hass, mock_remote):
    tv = make_tv(hass, ["standby"])
    await tv.power_off()
    mock_remote[1].open.assert_not_called()


async def test_power_off_not_verified(hass, mock_remote):
    tv = make_tv(hass, ["on"])
    with pytest.raises(StockError, match="standby"):
        await tv.power_off()


async def test_pair_returns_and_reports_token(hass, mock_remote):
    seen = []
    tv = make_tv(hass, ["on"], seen.append)
    tv.ws_token = None
    assert await tv.pair(1) == "ws-token-SECRET-456"
    assert seen == ["ws-token-SECRET-456"]


async def test_pair_failure(hass, mock_remote):
    mock_remote[1].open.side_effect = TimeoutError()
    tv = make_tv(hass, ["on"])
    with pytest.raises(StockError, match="Pairing failed"):
        await tv.pair(1)


async def test_pair_hung_close_is_bounded(hass, mock_remote, monkeypatch):
    monkeypatch.setattr(stock_mod, "CLOSE_TIMEOUT", 0.05)

    async def hang(*args):
        await asyncio.sleep(3600)

    mock_remote[1].close.side_effect = hang
    tv = make_tv(hass, ["on"])
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert await tv.pair(1) == "ws-token-SECRET-456"
    assert loop.time() - started < 0.5
