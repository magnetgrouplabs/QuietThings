"""Integration load: library loggers that would print the pairing token stay quiet."""

from __future__ import annotations

import logging

import pytest


@pytest.mark.parametrize(
    "name", ["samsungtvws", "samsungtvws.async_connection", "samsungtvws.connection"]
)
async def test_samsungtvws_loggers_at_warning(hass, mock_tv, setup_integration, name):
    await setup_integration()
    assert logging.getLogger(name).getEffectiveLevel() == logging.WARNING


async def test_token_lines_not_emitted(hass, mock_tv, setup_integration, caplog):
    await setup_integration()
    caplog.set_level(logging.DEBUG)
    logging.getLogger("samsungtvws.async_connection").debug("WS url wss://x?token=SECRET")
    logging.getLogger("samsungtvws.connection").info("New token SECRET")
    assert "SECRET" not in caplog.text


def _ws_records(caplog, *calls):
    logger = logging.getLogger("websockets.client")
    old = logger.level
    logger.setLevel(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="websockets.client")
    try:
        for msg, args in calls:
            logger.debug(msg, *args)
    finally:
        logger.setLevel(old)
    return [r.getMessage() for r in caplog.records if r.name == "websockets.client"]


async def test_websockets_token_redacted(hass, mock_tv, setup_integration, caplog):
    await setup_integration()
    path = "/api/v2/channels/samsung.remote.control?name=UXVpZXQ=&token=SECRET123"
    out = _ws_records(caplog, ("> GET %s HTTP/1.1", (path,)))
    assert out == [
        "> GET /api/v2/channels/samsung.remote.control?name=UXVpZXQ=&token=REDACTED HTTP/1.1"
    ]
    assert "SECRET123" not in caplog.text
    assert logging.getLogger("websockets.client").level != logging.WARNING


async def test_websockets_token_in_msg_redacted_and_other_untouched(
    hass, mock_tv, setup_integration, caplog
):
    await setup_integration()
    out = _ws_records(
        caplog,
        ("> GET /x?token=SECRET123&a=1 HTTP/1.1", ()),
        ("> Host: %s", ("192.0.2.10:8002",)),
    )
    assert out == ["> GET /x?token=REDACTED&a=1 HTTP/1.1", "> Host: 192.0.2.10:8002"]


async def test_websockets_filter_added_once():
    import importlib

    import custom_components.quietthings as qt

    importlib.reload(qt)
    importlib.reload(qt)
    flt = [
        f
        for f in logging.getLogger("websockets.client").filters
        if getattr(f, "quietthings_token_redact", False)
    ]
    assert len(flt) == 1


class _Frame:
    def __init__(self, text):
        self.text = text

    def __str__(self):
        return self.text


@pytest.mark.parametrize(
    "payload",
    [
        "TEXT '{\"event\":\"ms.channel.connect\",\"data\":{\"token\":\"SECRET123\"}}' [70 bytes]",
        "TEXT '{\"data\":{\"token\": \"SECRET123\"}}' [30 bytes]",
        "TEXT '{\"event\":\"ms.channel.connect\",\"data\":{\"token\":\"SECRET123...",
    ],
)
async def test_websockets_frame_token_redacted(hass, mock_tv, setup_integration, caplog, payload):
    await setup_integration()
    out = _ws_records(caplog, ("< %s", (_Frame(payload),)))
    assert len(out) == 1
    assert "SECRET123" not in out[0]
    assert "REDACTED" in out[0]
    assert "SECRET123" not in caplog.text


async def test_websockets_frame_without_token_unchanged(
    hass, mock_tv, setup_integration, caplog
):
    await setup_integration()
    out = _ws_records(caplog, ("< %s", (_Frame("TEXT '{\"event\":\"ms.channel.ready\"}'"),)))
    assert out == ["< TEXT '{\"event\":\"ms.channel.ready\"}'"]


def test_unformattable_record_passes_untouched():
    from custom_components.quietthings import _TokenRedactFilter

    record = logging.LogRecord("websockets.client", logging.DEBUG, "f", 1, "bad %d", ("x",), None)
    assert _TokenRedactFilter().filter(record) is True
    assert record.msg == "bad %d"
    assert record.args == ("x",)
