"""Setup, services and config flow through Home Assistant."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
from homeassistant.core import Context
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized

from custom_components.petkit_ble import (
    SERVICE_RESET_FILTER_SCHEMA,
    SERVICE_SET_DEVICE_CONFIG_SCHEMA,
)
from custom_components.petkit_ble.const import DOMAIN
from custom_components.petkit_ble.PetkitW5BLEMQTT.utils import Utils

from .conftest import ADDRESS, frame, make_writable, registry_device_id, w5_config_payload




@pytest.mark.parametrize("schema", [SERVICE_RESET_FILTER_SCHEMA, SERVICE_SET_DEVICE_CONFIG_SCHEMA])
@pytest.mark.parametrize("data", [{}, {"device_id": []}])
def test_services_require_a_device_target(schema, data):
    with pytest.raises(vol.Invalid):
        schema(data)


@pytest.mark.parametrize("value", [-1, 101, "abc"])
def test_led_brightness_is_range_checked(value):
    with pytest.raises(vol.Invalid):
        SERVICE_SET_DEVICE_CONFIG_SCHEMA({"device_id": "x", "led_brightness": value})


async def test_setup_registers_services_and_unload_removes_them(hass, loaded_entry):
    assert hass.services.has_service(DOMAIN, "reset_filter")
    assert hass.services.has_service(DOMAIN, "set_device_config")
    assert await hass.config_entries.async_unload(loaded_entry.entry_id)
    assert not hass.services.has_service(DOMAIN, "reset_filter")
    assert not hass.services.has_service(DOMAIN, "set_device_config")
    assert loaded_entry.entry_id not in hass.data[DOMAIN]


@pytest.mark.parametrize("service", ["reset_filter", "set_device_config"])
async def test_services_are_admin_only(hass, loaded_entry, hass_read_only_user, service):
    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    producer = make_writable(coordinator)
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            service,
            {"device_id": registry_device_id(hass, loaded_entry)},
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    producer.assert_not_awaited()


async def test_service_rejects_a_device_of_another_integration(hass, loaded_entry):
    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    producer = make_writable(coordinator)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "reset_filter", {"device_id": "not-a-petkit-device"}, blocking=True
        )
    producer.assert_not_awaited()


async def test_config_write_is_refused_before_the_config_was_read(hass, loaded_entry):
    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    producer = make_writable(coordinator)
    coordinator.device.config_received = False
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "set_device_config",
            {"device_id": registry_device_id(hass, loaded_entry), "is_locked": True},
            blocking=True,
        )
    producer.assert_not_awaited()


async def test_config_write_is_refused_while_disconnected(hass, loaded_entry):
    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    producer = make_writable(coordinator)
    coordinator.ble_manager.connected_devices.clear()
    with pytest.raises(HomeAssistantError):
        await coordinator.async_update_config(is_locked=1)
    producer.assert_not_awaited()


async def test_config_write_is_refused_on_ctw3(hass, loaded_entry):
    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    producer = make_writable(coordinator)
    coordinator.device.device_type = 24
    with pytest.raises(HomeAssistantError):
        await coordinator.async_update_config(is_locked=1)
    producer.assert_not_awaited()


async def test_config_write_resends_the_values_the_device_reported(hass, loaded_entry):
    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    reported = w5_config_payload(is_locked=0)
    await coordinator.event_handlers.handle_notification("s", frame(211, reported))
    producer = make_writable(coordinator)

    await hass.services.async_call(
        DOMAIN,
        "set_device_config",
        {"device_id": registry_device_id(hass, loaded_entry), "is_locked": True},
        blocking=True,
    )

    sent = Utils.parse_bytearray(producer.await_args.args[0])
    assert sent["cmd"] == 221
    assert list(sent["data"]) == [*reported[:13], 1]


async def test_bluetooth_discovery_of_another_device_is_rejected(hass, enable_bluetooth):
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "bluetooth"},
        data=SimpleNamespace(name="Mi Smart Band", address="11:22:33:44:55:66"),
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_supported"


async def test_bluetooth_discovery_of_a_configured_fountain_aborts(hass, entry, enable_bluetooth):
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "bluetooth"},
        data=SimpleNamespace(name="Petkit_W5", address=ADDRESS),
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_options_flow_bounds_the_update_interval(hass, loaded_entry):
    for bad in (1, 4, 301):
        result = await hass.config_entries.options.async_init(loaded_entry.entry_id)
        with pytest.raises(vol.Invalid):
            await hass.config_entries.options.async_configure(
                result["flow_id"], {"update_interval": bad}
            )
    result = await hass.config_entries.options.async_init(loaded_entry.entry_id)
    with patch("custom_components.petkit_ble.async_setup_entry", AsyncMock(return_value=True)):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"update_interval": 30}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert loaded_entry.options["update_interval"] == 30


async def test_power_and_mode_writes_wait_for_a_status_frame(hass, loaded_entry):
    """Before CMD 210/230, a CMD 220 write would send power 0 or mode 0."""
    from .conftest import w5_status_payload

    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    producer = make_writable(coordinator)
    coordinator.device.status_received = False

    assert coordinator.mode_writable is False
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_set_device_mode(1, 2)
    assert err.value.translation_key == "status_not_received"
    producer.assert_not_awaited()

    await coordinator.event_handlers.handle_notification("s", frame(230, w5_status_payload()))
    assert coordinator.mode_writable is True
    await coordinator.async_set_device_mode(1, 2)
    producer.assert_awaited_once()


async def test_power_and_mode_entities_are_unavailable_until_the_status_is_known(
    hass, loaded_entry
):
    from homeassistant.helpers import entity_registry as er

    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    make_writable(coordinator)
    coordinator.device.status_received = False
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    entity_ids = [
        entity.entity_id
        for entity in er.async_entries_for_config_entry(er.async_get(hass), loaded_entry.entry_id)
        if entity.domain == "switch" and entity.unique_id.endswith(("_power", "_smart_mode"))
    ]
    assert len(entity_ids) == 2
    for entity_id in entity_ids:
        assert hass.states.get(entity_id).state == "unavailable"

    coordinator.device.status_received = True
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    for entity_id in entity_ids:
        assert hass.states.get(entity_id).state != "unavailable"


def _sent_mode_payload(producer) -> list[int]:
    sent = Utils.parse_bytearray(producer.await_args.args[0])
    assert sent["cmd"] == 220
    return list(sent["data"])


async def _smart_mode_switch(hass, loaded_entry) -> str:
    from homeassistant.helpers import entity_registry as er

    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    return next(
        entity.entity_id
        for entity in er.async_entries_for_config_entry(er.async_get(hass), loaded_entry.entry_id)
        if entity.domain == "switch" and entity.unique_id.endswith("_smart_mode")
    )


async def test_w5_mode_write_sends_power_and_mode(hass, loaded_entry):
    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    producer = make_writable(coordinator)
    coordinator.device.status_received = True

    await coordinator.async_set_device_mode(1, 1)
    assert _sent_mode_payload(producer) == [1, 1]


@pytest.mark.parametrize(
    ("state", "mode", "payload"),
    [
        (1, 1, [1, 1, 1]),  # normal, running
        (1, 2, [1, 1, 2]),  # smart, running on its timer
        (0, 2, [0, 0, 2]),  # off: suspended too
        (1, 0, [1, 1, 1]),  # mode 0 (reported while smart mode sleeps) is never sent
    ],
)
async def test_ctw3_mode_write_sends_power_suspend_and_mode(
    hass, loaded_entry, state, mode, payload
):
    """Issue #25: with [power, mode] the Eversweet Max 2 kept smart mode on."""
    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    producer = make_writable(coordinator)
    coordinator.device.device_type = 24
    coordinator.device.status_received = True

    await coordinator.async_set_device_mode(state, mode)
    assert _sent_mode_payload(producer) == payload


async def test_ctw3_smart_mode_off_keeps_the_fountain_running(hass, loaded_entry):
    """The CTW3 can report power 0 while smart mode sleeps; normal mode must still run."""
    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    producer = make_writable(coordinator)
    coordinator.device.device_type = 24
    coordinator.device.status_received = True
    coordinator.device._power_status = 0
    coordinator.device._mode = 2
    entity_id = await _smart_mode_switch(hass, loaded_entry)

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": entity_id}, blocking=True
    )
    assert _sent_mode_payload(producer) == [1, 1, 1]


async def test_w5_smart_mode_change_keeps_the_power_state(hass, loaded_entry):
    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    producer = make_writable(coordinator)
    coordinator.device.status_received = True
    coordinator.device._power_status = 0
    coordinator.device._mode = 1
    entity_id = await _smart_mode_switch(hass, loaded_entry)

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": entity_id}, blocking=True
    )
    assert _sent_mode_payload(producer) == [0, 2]
