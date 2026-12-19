"""Connection handling rules of the Home Assistant Bluetooth adapter."""
from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components import bluetooth

from custom_components.petkit_ble.ha_bluetooth_adapter import (
    ADVERTISEMENT_MAX_AGE,
    HOLD_OFF_AFTER,
    HOLD_OFF_MAX,
    HOLD_OFF_POLL,
    HOLD_OFF_START,
    HABluetoothAdapter,
)
from custom_components.petkit_ble.PetkitW5BLEMQTT.device import Device
from custom_components.petkit_ble.PetkitW5BLEMQTT.event_handlers import EventHandlers

from .conftest import ADDRESS, advertisement, frame

ADAPTER = "custom_components.petkit_ble.ha_bluetooth_adapter"


@pytest.fixture
def device() -> Device:
    return Device(ADDRESS)


@pytest.fixture
def adapter(hass, device) -> HABluetoothAdapter:
    handlers = EventHandlers(
        device=device, commands=None, logger=logging.getLogger("custom_components.petkit_ble")
    )
    return HABluetoothAdapter(
        hass=hass,
        address=ADDRESS,
        event_handler=handlers,
        logger=logging.getLogger("custom_components.petkit_ble"),
    )


async def _connect(adapter: HABluetoothAdapter, client: MagicMock):
    """Run connect_device against a fake client; return the disconnect callback."""
    with (
        patch(f"{ADAPTER}.bluetooth.async_ble_device_from_address", return_value=MagicMock()),
        patch(f"{ADAPTER}.establish_connection", AsyncMock(return_value=client)) as establish,
    ):
        assert await adapter.connect_device(ADDRESS) is True
    return establish.await_args.kwargs["disconnected_callback"], establish.await_args.args


async def test_connect_drops_queued_commands_and_blocks_config_writes(adapter, device):
    device.config_received = True
    await adapter.message_producer(b"stale-1")
    await adapter.message_producer(b"stale-2")

    client = MagicMock()
    _, args = await _connect(adapter, client)

    assert adapter.queue.empty()
    assert device.config_received is False
    assert adapter.connected_devices[ADDRESS] is client
    assert adapter.connection_status == "connected"
    # bleak-retry-connector#302 workaround: the lowercase address is passed on.
    assert args[2] == ADDRESS.lower()


async def test_late_disconnect_of_a_previous_client_keeps_the_current_one(adapter):
    old_client, new_client = MagicMock(), MagicMock()
    old_callback, _ = await _connect(adapter, old_client)
    new_callback, _ = await _connect(adapter, new_client)

    old_callback(old_client)
    assert adapter.connected_devices[ADDRESS] is new_client

    new_callback(new_client)
    assert ADDRESS not in adapter.connected_devices
    assert adapter.connection_status == "disconnected"


async def test_connect_fails_cleanly_when_the_device_is_not_advertising(adapter):
    with patch(f"{ADAPTER}.bluetooth.async_ble_device_from_address", return_value=None):
        assert await adapter.connect_device(ADDRESS) is False
    assert ADDRESS not in adapter.connected_devices
    assert adapter.connection_attempts == 1


async def test_producer_never_blocks_on_a_full_queue(adapter):
    for i in range(25):
        await adapter.message_producer(bytes([i]))
    assert adapter.queue.qsize() == 10


async def test_failed_write_disconnects_the_dead_client(adapter):
    client = MagicMock()
    client.is_connected = True
    client.write_gatt_char = AsyncMock(side_effect=OSError("gone"))
    client.disconnect = AsyncMock()
    adapter.connected_devices[ADDRESS] = client

    with patch.object(adapter, "ensure_connected", AsyncMock(return_value=False)):
        assert await adapter.write_characteristic(ADDRESS, "uuid", b"\x00") is False

    client.disconnect.assert_awaited_once()
    assert ADDRESS not in adapter.connected_devices


async def test_only_well_formed_frames_count_as_a_sign_of_life(adapter):
    await adapter._on_notification("s", b"\x00\x01garbage")
    assert adapter.last_notification is None
    await adapter._on_notification("s", frame(66, [0x0F, 0xA0, 87]))
    assert adapter.last_notification is not None


async def test_cmd_213_payload_never_reaches_the_log(adapter, device, caplog):
    device_id = [0xDE, 0xAD, 0xBE, 0xEF, 0x12, 0x34]
    raw = frame(213, [0, 0, *device_id, *b"20240101A12345\x00"])
    with caplog.at_level(logging.DEBUG):
        await adapter._on_notification("s", raw)

    assert device.device_id_bytes == device_id
    assert bytes(raw).hex() not in caplog.text
    assert bytes(device_id).hex() not in caplog.text
    assert str(device_id) not in caplog.text
    assert str(device.device_id) not in caplog.text


async def test_reconnect_loop_connects_again_after_a_ble_reset(adapter):
    """At a multiple of RESET_EVERY the loop resets once, then tries to connect.

    It used to `continue` after the reset with the counter unchanged, so it
    reset every ten seconds and never tried to connect again.
    """
    adapter._connection_attempts = 50
    connects = 0

    async def connect(address):
        nonlocal connects
        connects += 1
        if connects == 1:
            adapter._connection_attempts += 1
            return False
        adapter.connected_devices[address] = MagicMock()
        return True

    async def reset_once(address):
        # The old loop reset forever; fail instead of hanging the test.
        if reset.await_count > 2:
            raise AssertionError("reset again without a connection attempt")

    with (
        patch.object(adapter, "_reset_ble_stack", AsyncMock(side_effect=reset_once)) as reset,
        patch.object(adapter, "connect_device", side_effect=connect),
        patch.object(adapter, "start_notifications", AsyncMock(return_value=True)),
        patch(f"{ADAPTER}.asyncio.sleep", AsyncMock()),
    ):
        assert await adapter._reconnection_loop(ADDRESS) is True

    assert reset.await_count == 1
    assert connects == 2


async def test_reconnect_loop_backs_off_after_failed_notifications(adapter):
    """A link without working notifications is retried after a pause, not at once."""
    subscribed = iter([False, True])
    sleeps: list[float] = []

    async def connect(address):
        adapter.connected_devices[address] = MagicMock()
        return True

    async def sleep(delay):
        sleeps.append(delay)

    with (
        patch.object(adapter, "connect_device", side_effect=connect),
        patch.object(adapter, "start_notifications", AsyncMock(side_effect=lambda *a: next(subscribed))),
        patch.object(adapter, "_disconnect_client", AsyncMock(side_effect=lambda a: adapter.connected_devices.pop(a, None))),
        patch(f"{ADAPTER}.asyncio.sleep", side_effect=sleep),
    ):
        assert await adapter._reconnection_loop(ADDRESS) is True

    assert sleeps and min(sleeps) >= 10.0


async def test_next_outage_resets_at_attempt_50_again(adapter):
    """A successful connection clears the reset marker along with the counter."""
    adapter._last_reset_at = 50  # a reset at attempt 50 in an earlier outage
    client = MagicMock()
    client.disconnect = AsyncMock()
    await _connect(adapter, client)
    assert adapter._connection_attempts == 0
    assert adapter._last_reset_at == 0

    # The next outage reaches attempt 50 and resets there, not at 100.
    adapter.connected_devices.clear()
    adapter._connection_attempts = 50

    async def connect(address):
        adapter.connected_devices[address] = MagicMock()
        return True

    with (
        patch.object(adapter, "_reset_ble_stack", AsyncMock()) as reset,
        patch.object(adapter, "connect_device", side_effect=connect),
        patch.object(adapter, "start_notifications", AsyncMock(return_value=True)),
        patch(f"{ADAPTER}.asyncio.sleep", AsyncMock()),
    ):
        assert await adapter._reconnection_loop(ADDRESS) is True
    assert reset.await_count == 1


async def test_connect_resets_the_status_received_flag(adapter, device):
    """A new connection waits for its own status frame before power/mode writes."""
    device.status_received = True
    client = MagicMock()
    client.disconnect = AsyncMock()
    await _connect(adapter, client)
    assert device.status_received is False


async def test_no_connection_attempt_without_a_recent_advertisement(adapter, fountain_advertising):
    """A fountain heard only now and again must not tie up the adapter."""
    fountain_advertising.side_effect = lambda *a, **k: advertisement(age=ADVERTISEMENT_MAX_AGE + 1)
    with (
        patch(f"{ADAPTER}.bluetooth.async_ble_device_from_address", return_value=MagicMock()),
        patch(f"{ADAPTER}.establish_connection", AsyncMock()) as establish,
    ):
        assert await adapter.connect_device(ADDRESS) is False
        fountain_advertising.side_effect = lambda *a, **k: None
        assert await adapter.connect_device(ADDRESS) is False

    establish.assert_not_awaited()
    assert adapter.connection_attempts == 2


async def test_failed_connects_in_a_row_hold_off_the_next_attempts(adapter):
    clock = [1000.0]
    client = MagicMock()
    establish = AsyncMock(side_effect=OSError("out of slots"))

    async def attempt():
        return await adapter.connect_device(ADDRESS)

    with (
        patch(f"{ADAPTER}.bluetooth.MONOTONIC_TIME", side_effect=lambda: clock[0]),
        patch(f"{ADAPTER}.bluetooth.async_last_service_info", side_effect=lambda *a, **k: MagicMock(time=clock[0])),
        patch(f"{ADAPTER}.bluetooth.async_ble_device_from_address", return_value=MagicMock()),
        patch(f"{ADAPTER}.establish_connection", establish),
    ):
        for _ in range(HOLD_OFF_AFTER - 1):
            assert await attempt() is False
        assert adapter.hold_off_remaining() == 0
        assert await attempt() is False
        assert establish.await_count == HOLD_OFF_AFTER
        assert adapter.hold_off_remaining() == HOLD_OFF_START

        # Skipped without touching the radio while the hold-off runs.
        clock[0] += HOLD_OFF_START - 1
        assert await attempt() is False
        assert establish.await_count == HOLD_OFF_AFTER

        # The next failure doubles the wait, up to the maximum.
        clock[0] += 1
        assert await attempt() is False
        assert adapter.hold_off_remaining() == 2 * HOLD_OFF_START
        for _ in range(10):
            clock[0] += adapter.hold_off_remaining()
            assert await attempt() is False
        assert adapter.hold_off_remaining() == HOLD_OFF_MAX

        # A connection alone does not end the hold-off: notifications do.
        clock[0] += HOLD_OFF_MAX
        establish.side_effect = None
        establish.return_value = client
        assert await attempt() is True
        assert adapter._failed_connects > 0
        client.start_notify = AsyncMock()
        assert await adapter.start_notifications(ADDRESS, "uuid") is True
    assert adapter.hold_off_remaining() == 0
    assert adapter._failed_connects == 0


async def test_reconnect_loop_wakes_during_the_hold_off(adapter):
    """It does not sleep through a long hold-off in one go."""
    sleeps: list[float] = []

    async def connect(address):
        if sleeps:
            adapter.connected_devices[address] = MagicMock()
            return True
        return False

    async def sleep(delay):
        sleeps.append(delay)

    with (
        patch.object(adapter, "connect_device", side_effect=connect),
        patch.object(adapter, "start_notifications", AsyncMock(return_value=True)),
        patch.object(adapter, "hold_off_remaining", return_value=120.0),
        patch(f"{ADAPTER}.asyncio.sleep", side_effect=sleep),
    ):
        assert await adapter._reconnection_loop(ADDRESS) is True

    assert sleeps == [HOLD_OFF_POLL]


def _scanner_device(address: str, heard_at: float) -> MagicMock:
    """A scanner that last heard ``address`` at monotonic time ``heard_at``."""
    scanner_device = MagicMock()
    scanner_device.ble_device.address = address
    scanner_device.scanner.discovered_device_timestamps = {address: heard_at}
    return scanner_device


async def test_a_fresh_advertisement_from_any_scanner_counts(adapter, fountain_advertising):
    """The preferred scanner's stale advertisement must not hide a fresh one.

    Home Assistant keeps the stronger, older advertisement of scanner A while
    scanner B (a proxy) hears the fountain now at a weaker signal.
    """
    now = bluetooth.MONOTONIC_TIME()
    fountain_advertising.side_effect = lambda *a, **k: advertisement(age=ADVERTISEMENT_MAX_AGE + 1)
    scanners = [
        _scanner_device(ADDRESS, now - ADVERTISEMENT_MAX_AGE - 1),
        _scanner_device(ADDRESS, now),
    ]
    with (
        patch(f"{ADAPTER}.bluetooth.async_scanner_devices_by_address", return_value=scanners),
        patch(f"{ADAPTER}.bluetooth.async_ble_device_from_address", return_value=MagicMock()),
        patch(f"{ADAPTER}.establish_connection", AsyncMock(return_value=MagicMock())) as establish,
    ):
        assert await adapter.connect_device(ADDRESS) is True
    establish.assert_awaited_once()


async def test_a_fountain_heard_during_the_hold_off_is_tried_when_it_ends(adapter):
    """An advertisement older than a minute still counts if it came after the last failure."""
    clock = [1000.0]
    heard_at = [clock[0]]
    handle = MagicMock()
    establish = AsyncMock(side_effect=OSError("out of slots"))

    def lookup(*args, **kwargs):
        # Home Assistant forgets the device handle with the advertisement.
        return None if heard_at[0] is None else handle

    with (
        patch(f"{ADAPTER}.bluetooth.MONOTONIC_TIME", side_effect=lambda: clock[0]),
        patch(f"{ADAPTER}.bluetooth.async_last_service_info", side_effect=lambda *a, **k: None if heard_at[0] is None else MagicMock(time=heard_at[0])),
        patch(f"{ADAPTER}.bluetooth.async_ble_device_from_address", side_effect=lookup),
        patch(f"{ADAPTER}.establish_connection", establish),
    ):
        for _ in range(HOLD_OFF_AFTER + 2):
            clock[0] += adapter.hold_off_remaining()
            heard_at[0] = clock[0]
            assert await adapter.connect_device(ADDRESS) is False
        wait = adapter.hold_off_remaining()
        assert wait == 4 * HOLD_OFF_START > ADVERTISEMENT_MAX_AGE

        # Heard once, early in the hold-off, then quiet until it ends.
        heard_at[0] = clock[0] + 1
        clock[0] += wait
        assert await adapter.connect_device(ADDRESS) is False
        assert establish.await_count == HOLD_OFF_AFTER + 3

        # Heard during the hold-off and recorded by a wake, then forgotten by
        # Home Assistant before the hold-off ends: still tried at its end.
        clock[0] += 10
        heard_at[0] = clock[0]
        assert await adapter.connect_device(ADDRESS) is False  # a wake
        assert establish.await_count == HOLD_OFF_AFTER + 3
        heard_at[0] = None
        clock[0] += adapter.hold_off_remaining()
        assert await adapter.connect_device(ADDRESS) is False
        assert establish.await_count == HOLD_OFF_AFTER + 4
        assert establish.await_args.args[1] is handle  # the handle kept

        # Not heard at all since the last failure: no attempt.
        clock[0] += adapter.hold_off_remaining()
        assert await adapter.connect_device(ADDRESS) is False
    assert establish.await_count == HOLD_OFF_AFTER + 4


async def test_failed_notifications_count_toward_the_hold_off(adapter):
    """A link that connects but cannot subscribe is a failed attempt, counted once."""

    async def connect(address):
        client = MagicMock(is_connected=True)
        client.start_notify = AsyncMock(side_effect=OSError("cannot subscribe"))
        adapter.connected_devices[address] = client
        return True

    async def sleep(delay):
        if adapter.hold_off_remaining() > 0:
            raise asyncio.CancelledError

    with (
        patch.object(adapter, "connect_device", side_effect=connect),
        patch.object(adapter, "_disconnect_client", AsyncMock(side_effect=lambda a: adapter.connected_devices.pop(a, None))),
        patch(f"{ADAPTER}.asyncio.sleep", side_effect=sleep),
        pytest.raises(asyncio.CancelledError),
    ):
        await adapter._reconnection_loop(ADDRESS)

    assert adapter._failed_connects == HOLD_OFF_AFTER
    assert adapter.connection_attempts == HOLD_OFF_AFTER
    assert adapter.hold_off_remaining() > 0

async def test_the_kept_handle_is_used_only_after_a_hold_off(adapter):
    """Outside a hold-off, a fountain Home Assistant has no handle for is not tried."""
    adapter._last_ble_device = MagicMock()
    with (
        patch(f"{ADAPTER}.bluetooth.async_ble_device_from_address", return_value=None),
        patch(f"{ADAPTER}.establish_connection", AsyncMock()) as establish,
    ):
        assert await adapter.connect_device(ADDRESS) is False
    establish.assert_not_awaited()


async def test_a_ble_reset_drops_the_kept_handle(adapter):
    adapter._ble_device = adapter._last_ble_device = MagicMock()
    with patch.object(adapter, "scan", AsyncMock(return_value={})):
        await adapter._reset_ble_stack(ADDRESS)
    assert adapter._ble_device is None
    assert adapter._last_ble_device is None


async def test_a_hanging_unsubscribe_does_not_block_the_disconnect(adapter):
    async def hang(*args):
        await asyncio.Event().wait()

    client = MagicMock()
    client.stop_notify = AsyncMock(side_effect=hang)
    adapter.connected_devices[ADDRESS] = client
    with patch(f"{ADAPTER}.STOP_NOTIFY_TIMEOUT", 0.01):
        assert await adapter.stop_notifications(ADDRESS, "uuid") is False
