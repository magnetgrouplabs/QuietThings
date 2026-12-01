"""The QuietThings integration: power, volume and HDMI input for a Samsung TV."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import re

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import QuietThingsApi
from .const import (
    CONF_API_PORT,
    CONF_API_TOKEN,
    CONF_BROADCAST,
    CONF_HOST,
    CONF_MAC,
    CONF_SCAN_INTERVAL,
    CONF_WS_TOKEN,
    DEFAULT_API_PORT,
    DEFAULT_BROADCAST,
    DEFAULT_SCAN_INTERVAL,
)
from .coordinator import ApiCoordinator, StockCoordinator
from .stock import StockTv

PLATFORMS = [Platform.MEDIA_PLAYER, Platform.SELECT, Platform.SENSOR]

# samsungtvws logs the pairing token (the 8002 URL at DEBUG, a new token at INFO).
# Keep those lines out of logs users paste into issues.
for _name in (
    "samsungtvws",
    "samsungtvws.async_connection",
    "samsungtvws.connection",
):
    logging.getLogger(_name).setLevel(logging.WARNING)

_TOKEN_RE = re.compile(r"(token=)[^&\s'\"]+")
# JSON "token": "value", also when the value is cut short by websockets' frame elision.
_JSON_TOKEN_RE = re.compile(r'(\\?"token\\?"\s*:\s*\\?")[^"\\]*')


def _redact(text: str) -> str:
    text = _TOKEN_RE.sub(r"\1REDACTED", text)
    return _JSON_TOKEN_RE.sub(r"\1REDACTED", text)


class _TokenRedactFilter(logging.Filter):
    """Blank the pairing token in websockets.client DEBUG lines.

    Covers the request line `"> GET %s HTTP/1.1"` (token in the query string) and
    received frames `"< %s"` (the ms.channel.connect reply carries a JSON token).
    Never drops a record; leaves it untouched when it cannot be formatted.
    """

    quietthings_token_redact = True

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
            redacted = _redact(message)
        except Exception:  # noqa: BLE001
            return True
        if redacted != message:
            record.msg = redacted
            record.args = None
        return True


_ws_logger = logging.getLogger("websockets.client")
if not any(getattr(f, "quietthings_token_redact", False) for f in _ws_logger.filters):
    _ws_logger.addFilter(_TokenRedactFilter())


@dataclass
class QuietThingsData:
    """Runtime objects of one config entry."""

    stock: StockTv
    api: QuietThingsApi
    stock_coordinator: StockCoordinator
    api_coordinator: ApiCoordinator


type QuietThingsConfigEntry = ConfigEntry[QuietThingsData]


async def async_setup_entry(hass: HomeAssistant, entry: QuietThingsConfigEntry) -> bool:
    """Set up from a config entry. Succeeds even when the API is down."""
    session = async_get_clientsession(hass)
    data = entry.data

    def store_token(token: str) -> None:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_WS_TOKEN: token}
        )

    stock = StockTv(
        session,
        data[CONF_HOST],
        data[CONF_MAC],
        data.get(CONF_BROADCAST, DEFAULT_BROADCAST),
        data.get(CONF_WS_TOKEN),
        store_token,
    )
    api = QuietThingsApi(
        session,
        data[CONF_HOST],
        data.get(CONF_API_PORT, DEFAULT_API_PORT),
        data[CONF_API_TOKEN],
    )
    interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    stock_coordinator = StockCoordinator(hass, entry, stock, interval)
    api_coordinator = ApiCoordinator(hass, entry, api, interval)

    # Neither refresh may block setup: stock power must work without the API.
    await stock_coordinator.async_refresh()
    await api_coordinator.async_refresh()

    entry.runtime_data = QuietThingsData(
        stock, api, stock_coordinator, api_coordinator
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: QuietThingsConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
