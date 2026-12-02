"""Stock Samsung transports: REST 8001, WebSocket 8002 and Wake-on-LAN."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import ipaddress
import logging
import re
import socket
from typing import Any

import aiohttp
from homeassistant.exceptions import HomeAssistantError
from samsungtvws.async_remote import SamsungTVWSAsyncRemote
from samsungtvws.remote import SendRemoteKey

from .const import STOCK_REST_PORT, STOCK_WS_PORT, WOL_PORTS, WS_CLIENT_NAME

_LOGGER = logging.getLogger(__name__)

# Module level so tests can shorten them.
POLL_INTERVAL = 1.0
WAKE_POLL_TIMEOUT = 1.5
WAKE_DEADLINE = 9.0
# States in which a wake sends KEY_POWER: standby, or the TV answering with an empty PowerState.
WAKE_KEY_STATES = ("standby", "")
WOL_BURST_COUNT = 3
WOL_BURST_GAP = 0.1
STANDBY_WAIT = 20.0
WS_TIMEOUT = 8.0
DEFAULT_POLL_TIMEOUT = 5.0
CLOSE_TIMEOUT = 1.0


class StockError(HomeAssistantError):
    """The stock TV interface failed."""


def parse_mac(mac: str) -> bytes:
    """Return the 6 raw MAC bytes or raise ValueError."""
    raw = bytes.fromhex(re.sub(r"[:\-.]", "", mac))
    if len(raw) != 6 or not any(raw):
        raise ValueError("invalid MAC address")
    return raw


def magic_packet(mac: str) -> bytes:
    """Wake-on-LAN magic packet: 6x 0xff then the MAC 16 times."""
    return b"\xff" * 6 + parse_mac(mac) * 16


class _WolProtocol(asyncio.DatagramProtocol):
    """asyncio hands datagram send errors to error_received instead of raising."""

    def __init__(self) -> None:
        self.errors: list[Exception] = []

    def error_received(self, exc: Exception) -> None:
        self.errors.append(exc)
        _LOGGER.debug("WoL datagram send error (%s)", type(exc).__name__)


async def send_magic_packet(mac: str, addresses: list[str]) -> None:
    """Send one burst: WOL_BURST_COUNT rounds to every address on every WoL port."""
    packet = magic_packet(mac)
    loop = asyncio.get_running_loop()
    protocol = _WolProtocol()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: protocol,
        family=socket.AF_INET,
        allow_broadcast=True,
    )
    try:
        for round_no in range(WOL_BURST_COUNT):
            if round_no:
                await asyncio.sleep(WOL_BURST_GAP)
            for address in addresses:
                for port in WOL_PORTS:
                    transport.sendto(packet, (address, port))
    finally:
        transport.close()
    total = WOL_BURST_COUNT * len(addresses) * len(WOL_PORTS)
    if protocol.errors and len(protocol.errors) >= total:
        # Every datagram failed (no route, firewall reject): report it.
        raise protocol.errors[0]


def _is_ipv4(value: str) -> bool:
    try:
        ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return True


class StockTv:
    """Power state and power control through the stock Samsung interfaces."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        mac: str,
        broadcast: str,
        ws_token: str | None = None,
        token_callback: Callable[[str], None] | None = None,
    ) -> None:
        self._session = session
        self.host = host
        self.mac = mac
        self.broadcast = broadcast
        self.ws_token = ws_token
        self._token_callback = token_callback

    async def device_info(self, timeout: float = DEFAULT_POLL_TIMEOUT) -> dict[str, Any]:
        """GET /api/v2/ and return the `device` object."""
        try:
            async with self._session.get(
                f"http://{self.host}:{STOCK_REST_PORT}/api/v2/",
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                resp.raise_for_status()
                data = await resp.json(content_type=None)
            device = data["device"]
            if not isinstance(device, dict):
                raise TypeError
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError):
            raise StockError("TV did not answer on port 8001") from None
        return device

    async def power_state(self, timeout: float = DEFAULT_POLL_TIMEOUT) -> str:
        """Lower-case PowerState, `unreachable` when 8001 does not answer."""
        try:
            device = await self.device_info(timeout)
        except StockError:
            return "unreachable"
        return str(device.get("PowerState", "unknown")).lower()

    async def _wait_power(self, expected: str, seconds: float) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while True:
            if await self.power_state() == expected:
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(POLL_INTERVAL)

    def _remote(self):

        return SamsungTVWSAsyncRemote(
            host=self.host,
            port=STOCK_WS_PORT,
            token=self.ws_token,
            timeout=WS_TIMEOUT,
            name=WS_CLIENT_NAME,
        )

    def _store_token(self, token: str | None) -> None:
        if token and token != self.ws_token:
            self.ws_token = token
            if self._token_callback:
                self._token_callback(token)

    async def pair(self, timeout: float) -> str:
        """Open 8002 so the TV shows Allow; return the issued token."""
        remote = self._remote()
        remote.timeout = timeout
        try:
            async with asyncio.timeout(timeout):
                await remote.open()
        except Exception as err:  # noqa: BLE001
            raise StockError(f"Pairing failed ({type(err).__name__})") from None
        finally:
            await self._close_remote(remote)
        if not remote.token:
            raise StockError("TV did not issue a token")
        self._store_token(remote.token)
        return remote.token

    async def _close_remote(self, remote) -> None:
        """Close 8002 but never wait longer than CLOSE_TIMEOUT for it."""
        try:
            async with asyncio.timeout(CLOSE_TIMEOUT):
                await remote.close()
        except (TimeoutError, Exception) as err:  # noqa: BLE001
            _LOGGER.debug("Closing 8002 failed (%s)", type(err).__name__)

    async def _send_power_key(self, only_if: tuple[str, ...]) -> bool:
        """Open 8002 and send KEY_POWER once if the state is still one of `only_if`."""

        remote = self._remote()
        sent = False
        try:
            await remote.open()
            self._store_token(remote.token)
            if await self.power_state() in only_if:
                await remote.send_command(SendRemoteKey.click("KEY_POWER"))
                sent = True
        except Exception as err:  # noqa: BLE001
            raise StockError(f"Power key failed ({type(err).__name__})") from None
        finally:
            await self._close_remote(remote)
        return sent

    def _wake_addresses(self) -> list[str]:
        """TV address (IPv4 literal only) and broadcast address, no duplicates."""
        addresses: list[str] = []
        if _is_ipv4(self.host):
            addresses.append(self.host)
        else:
            _LOGGER.debug("TV address is not an IPv4 literal; WoL goes to broadcast only")
        if self.broadcast not in addresses:
            addresses.append(self.broadcast)
        return addresses

    async def power_on(self) -> None:
        """Wake: WoL bursts, KEY_POWER once when standby, give up at the deadline."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        state = "unreachable"
        key_done = False
        warned = False
        bursts = 0
        try:
            async with asyncio.timeout(WAKE_DEADLINE):
                polled = loop.time()
                state = await self.power_state(WAKE_POLL_TIMEOUT)
                _LOGGER.debug("Wake poll: %s", state)
                while state != "on":
                    bursts += 1
                    addresses = self._wake_addresses()
                    _LOGGER.debug(
                        "WoL burst %d to %s ports %s", bursts, addresses, WOL_PORTS
                    )
                    try:
                        await send_magic_packet(self.mac, addresses)
                    except (OSError, ValueError) as err:
                        log = _LOGGER.debug if warned else _LOGGER.warning
                        warned = True
                        log("Wake packet could not be sent (%s)", type(err).__name__)
                    if state in WAKE_KEY_STATES and not key_done:
                        try:
                            sent = await self._send_power_key(WAKE_KEY_STATES)
                        except StockError as err:
                            key_done = True
                            _LOGGER.debug("KEY_POWER failed (%s)", err)
                        else:
                            key_done = sent
                            _LOGGER.debug(
                                "KEY_POWER %s", "sent" if sent else "not sent, TV not in standby"
                            )
                    await asyncio.sleep(max(0.0, polled + POLL_INTERVAL - loop.time()))
                    polled = loop.time()
                    state = await self.power_state(WAKE_POLL_TIMEOUT)
                    _LOGGER.debug("Wake poll: %s", state)
        except TimeoutError:
            message = f"TV did not confirm power on within {WAKE_DEADLINE:g} s (last state: {state!r})"
            _LOGGER.warning(message)
            raise StockError(message) from None
        _LOGGER.debug("TV is on after %.1f s", loop.time() - started)

    async def power_off(self) -> None:
        """KEY_POWER only when the TV is on; wait for standby."""
        if await self.power_state() != "on":
            return
        await self._send_power_key(("on",))
        if not await self._wait_power("standby", STANDBY_WAIT):
            raise StockError("Power key sent; standby could not be verified")
