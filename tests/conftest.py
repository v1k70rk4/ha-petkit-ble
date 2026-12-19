"""Shared fixtures for the Petkit BLE tests."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant.common import MockConfigEntry

from custom_components.petkit_ble.const import DOMAIN

ADDRESS = "A4:C1:38:00:11:22"


def frame(cmd: int, data: list[int] | bytes, type_: int = 2, seq: int = 0) -> bytearray:
    """Build a notification frame the way the fountain sends it."""
    data = list(data)
    return bytearray([0xFA, 0xFC, 0xFD, cmd, type_, seq, len(data), 0, *data, 0xFB])


def w5_config_payload(*, is_locked: int | None = 0) -> list[int]:
    """CMD 211 payload of a W4/W5: 13 bytes, plus the child lock byte."""
    payload = [30, 60, 1, 80, 0x01, 0xE0, 0x05, 0x28, 0, 0x05, 0x28, 0x01, 0xE0]
    if is_locked is not None:
        payload.append(is_locked)
    return payload


# CMD 211 answer of an Eversweet 3 Pro (W4X, firmware 2.47): 13 bytes, no child
# lock byte. Smart mode 3 / 10 minutes.
W4X_247_CONFIG = bytes.fromhex("030a0102000005a00005280100")


def w5_status_payload(*, pump_runtime: int = 3600, pump_runtime_today: int = 600) -> list[int]:
    """CMD 230 payload of a W4/W5 (29 bytes)."""
    return [
        1, 2, 0, 0, 0, 0,
        *pump_runtime.to_bytes(4, "big"),
        97, 1,
        *pump_runtime_today.to_bytes(4, "big"),
        30, 60, 1, 80,
        0x01, 0xE0, 0x05, 0x28,
        0,
        0x05, 0x28, 0x01, 0xE0,
    ]


# Frames of an Eversweet Max 2 (CTW3, firmware 1.111), from the log in issue #25.
CTW3_CONFIG = bytes.fromhex("0303003c0708010100000100")
CTW3_STATE = bytes.fromhex("01010202000000000000003ed5640100009a9b001401108c640070075707")
CTW3_STATUS = bytes.fromhex(
    "01010202000000000000003ed0640100009a96001407108f640070075f07" + CTW3_CONFIG.hex()
)


def registry_device_id(hass, config_entry) -> str:
    """Return the device registry id of the fountain of this entry."""
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, ADDRESS), config_entry.entry_id
    )
    assert device is not None
    return device.id


def make_writable(coordinator) -> AsyncMock:
    """Pretend the W5 is connected and has answered CMD 211; return the write queue mock."""
    client = MagicMock()
    client.stop_notify = AsyncMock()
    client.disconnect = AsyncMock()
    coordinator.device.device_type = 14
    coordinator.device.name = "Petkit_W5"
    coordinator._model_identified = True
    coordinator.ble_manager.connected_devices[ADDRESS] = client
    coordinator.device.config_received = True
    coordinator.device.child_lock_supported = True
    coordinator.ble_manager.message_producer = AsyncMock()
    coordinator.async_request_refresh = AsyncMock()
    return coordinator.ble_manager.message_producer


def advertisement(age: float = 0.0) -> MagicMock:
    """Service info of an advertisement received ``age`` seconds ago."""
    from homeassistant.components import bluetooth

    return MagicMock(time=bluetooth.MONOTONIC_TIME() - age)


@pytest.fixture(autouse=True)
def fountain_advertising():
    """The fountain has just advertised, so connection attempts go ahead.

    The preferred scanner's service info says so; no other scanner reports it.
    """
    with (
        patch(
            "custom_components.petkit_ble.ha_bluetooth_adapter.bluetooth.async_last_service_info",
            side_effect=lambda *args, **kwargs: advertisement(),
        ) as last_service_info,
        patch(
            "custom_components.petkit_ble.ha_bluetooth_adapter.bluetooth.async_scanner_devices_by_address",
            return_value=[],
        ),
    ):
        yield last_service_info


@pytest.fixture
def entry(hass) -> MockConfigEntry:
    """A config entry for one fountain, not yet set up."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS.lower(),
        data={"address": ADDRESS},
        options={"update_interval": 10},
        title="Petkit Water Fountain",
    )
    config_entry.add_to_hass(hass)
    return config_entry


@pytest.fixture
async def loaded_entry(hass, entry, enable_bluetooth):
    """The entry set up through Home Assistant, with the BLE loops switched off."""
    with patch(
        "custom_components.petkit_ble.coordinator.PetkitBLECoordinator.async_start",
        AsyncMock(),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    yield entry
    if entry.entry_id in hass.data.get(DOMAIN, {}):
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
