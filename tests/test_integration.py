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

from .conftest import (
    ADDRESS,
    CTW3_CONFIG,
    CTW3_STATE,
    CTW3_STATUS,
    W4X_247_CONFIG,
    frame,
    make_writable,
    registry_device_id,
    w5_config_payload,
)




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


async def _ctw3_with_config(hass, loaded_entry, config=CTW3_CONFIG):
    """A connected CTW3 that has answered CMD 211; return it and the write queue mock."""
    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    producer = make_writable(coordinator)
    coordinator.device.device_type = 24
    coordinator.device.config_received = False
    await coordinator.event_handlers.handle_notification("s", frame(211, list(config)))
    return coordinator, producer


def _sent_config(producer) -> list[int]:
    sent = Utils.parse_bytearray(producer.await_args.args[0])
    assert sent["cmd"] == 221
    return list(sent["data"])


@pytest.mark.parametrize(
    ("override", "index", "value"),
    [
        ({"smart_time_on": 5}, 0, 5),
        ({"smart_time_off": 10}, 1, 10),
        ({"led_switch": 0}, 6, 0),
        ({"led_brightness": 3}, 7, 3),
        ({"do_not_disturb_switch": 1}, 8, 1),
        ({"is_locked": 1}, 9, 1),
    ],
)
async def test_ctw3_config_write_resends_the_config_it_reported(
    hass, loaded_entry, override, index, value
):
    """The CTW3 write is its own 12 byte CMD 211 answer with one byte changed."""
    coordinator, producer = await _ctw3_with_config(hass, loaded_entry)
    assert coordinator.config_writable is True

    await coordinator.async_update_config(**override)

    expected = list(CTW3_CONFIG)
    expected[index] = value
    assert _sent_config(producer) == expected


async def test_ctw3_set_device_config_service_uses_the_ctw3_layout(hass, loaded_entry):
    coordinator, producer = await _ctw3_with_config(hass, loaded_entry)

    await hass.services.async_call(
        DOMAIN,
        "set_device_config",
        {
            "device_id": registry_device_id(hass, loaded_entry),
            "do_not_disturb": True,
            "smart_time_off": 20,
        },
        blocking=True,
    )

    assert _sent_config(producer) == [3, 20, 0, 60, 7, 8, 1, 1, 1, 0, 1, 0]


@pytest.mark.parametrize("length", [9, 10, 11])
async def test_ctw3_config_write_waits_for_all_twelve_bytes(hass, loaded_entry, length):
    """A shorter answer leaves bytes of the write unknown, so nothing is sent."""
    coordinator, producer = await _ctw3_with_config(hass, loaded_entry, CTW3_CONFIG[:length])

    assert coordinator.config_writable is False
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_update_config(is_locked=1)
    assert err.value.translation_key == "config_not_received"
    producer.assert_not_awaited()


async def test_ctw3_has_no_led_and_do_not_disturb_times(hass, loaded_entry):
    coordinator, producer = await _ctw3_with_config(hass, loaded_entry)

    assert coordinator.schedule_writable is False
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_update_config(led_on_byte1=1, led_on_byte2=224)
    assert err.value.translation_key == "config_write_unsupported"
    producer.assert_not_awaited()


@pytest.mark.parametrize("brightness", [0, 4, 80])
async def test_ctw3_led_brightness_has_three_levels(hass, loaded_entry, brightness):
    coordinator, producer = await _ctw3_with_config(hass, loaded_entry)

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_update_config(led_brightness=brightness)
    assert err.value.translation_key == "led_brightness_out_of_range"
    assert err.value.translation_placeholders == {"min": "1", "max": "3"}
    producer.assert_not_awaited()


async def test_ctw3_config_entities_are_available_and_the_time_entities_are_not(
    hass, loaded_entry
):
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, loaded_entry.entry_id):
        if entity.domain == "time" and entity.disabled_by:
            registry.async_update_entity(entity.entity_id, disabled_by=None)
    await hass.config_entries.async_reload(loaded_entry.entry_id)
    await hass.async_block_till_done()

    coordinator, _ = await _ctw3_with_config(hass, loaded_entry)
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    states = {
        entity.unique_id.split("_", 1)[1]: hass.states.get(entity.entity_id)
        for entity in er.async_entries_for_config_entry(registry, loaded_entry.entry_id)
        if entity.domain in ("switch", "number", "time")
    }
    assert states["led_switch"].state == "on"
    assert states["child_lock"].state == "off"
    assert states["dnd_switch"].state == "off"
    assert states["smart_work_minutes"].state == "3"
    assert states["smart_sleep_minutes"].state == "3"

    brightness = states["led_brightness"]
    assert brightness.state == "1"
    assert (brightness.attributes["min"], brightness.attributes["max"]) == (1, 3)
    assert "unit_of_measurement" not in brightness.attributes

    times = [state for key, state in states.items() if key.endswith("_time")]
    assert len(times) == 4
    assert all(state.state == "unavailable" for state in times)


async def test_w5_led_brightness_stays_a_percentage(hass, loaded_entry):
    from homeassistant.helpers import entity_registry as er

    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    make_writable(coordinator)
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    entity_id = next(
        entity.entity_id
        for entity in er.async_entries_for_config_entry(er.async_get(hass), loaded_entry.entry_id)
        if entity.unique_id.endswith("_led_brightness")
    )
    brightness = hass.states.get(entity_id)
    assert (brightness.attributes["min"], brightness.attributes["max"]) == (0, 100)
    assert brightness.attributes["unit_of_measurement"] == "%"


CTW3_CONTEXT = {"alias": "W5C", "device_type": 24, "name": "Petkit_CTW3_100"}
CTW3_CONFIG_VALUES = {
    "smart_time_on": 3,
    "smart_time_off": 3,
    "battery_working_time": 60,
    "battery_sleep_time": 1800,
    "led_switch": 1,
    "led_brightness": 1,
    "do_not_disturb_switch": 0,
    "is_locked": 0,
    "smart_inductive_switch": 1,
    "battery_inductive_switch": 0,
}


def test_ctw3_status_frame_carries_the_config_after_the_30_byte_state():
    """Issue #25: the config was read 4 bytes early (112 / 7 instead of 3 / 3)."""
    from custom_components.petkit_ble.PetkitW5BLEMQTT.parsers import Parsers

    assert len(CTW3_STATUS) == 42
    status = Parsers.device_status(CTW3_STATUS, CTW3_CONTEXT)
    config = Parsers.device_configuration(CTW3_CONFIG, CTW3_CONTEXT)

    for key, value in CTW3_CONFIG_VALUES.items():
        assert status[key] == value, key
        assert config[key] == value, key
    assert (status["power_status"], status["suspend_status"], status["mode"]) == (1, 1, 2)
    assert status["pump_runtime"] == 16080
    assert status["filter_percentage"] == 1.0
    # Smart mode 3 min on / 3 min off: a full filter lasts 60 days, not 30.
    assert status["filter_time_left"] == 60


def test_ctw3_status_frame_with_a_26_byte_state():
    """Older firmware: the config follows a 26 byte state."""
    from custom_components.petkit_ble.PetkitW5BLEMQTT.parsers import Parsers

    status = Parsers.device_status(CTW3_STATUS[:26] + CTW3_CONFIG, CTW3_CONTEXT)
    for key, value in CTW3_CONFIG_VALUES.items():
        assert status[key] == value, key


def test_ctw3_status_frame_without_a_config_reports_none_of_it():
    from custom_components.petkit_ble.PetkitW5BLEMQTT.parsers import Parsers

    status = Parsers.device_status(CTW3_STATUS[:30], CTW3_CONTEXT)
    assert "error" not in status
    assert status["mode"] == 2
    assert not CTW3_CONFIG_VALUES.keys() & status.keys()


def test_ctw3_state_and_status_report_the_filter_the_same_way():
    from custom_components.petkit_ble.PetkitW5BLEMQTT.parsers import Parsers

    state = Parsers.device_state(CTW3_STATE, CTW3_CONTEXT)
    status = Parsers.device_status(CTW3_STATUS, CTW3_CONTEXT)
    assert state["filter_percentage"] == status["filter_percentage"] == 1.0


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


async def _w4x_without_child_lock(hass, loaded_entry):
    """A connected W4X (firmware 2.47) that has answered CMD 211 without a child lock byte."""
    coordinator = hass.data[DOMAIN][loaded_entry.entry_id]
    producer = make_writable(coordinator)
    coordinator.device.config_received = False
    await coordinator.event_handlers.handle_notification("s", frame(211, list(W4X_247_CONFIG)))
    return coordinator, producer


async def test_config_write_without_a_child_lock_byte_sends_none(hass, loaded_entry):
    coordinator, producer = await _w4x_without_child_lock(hass, loaded_entry)
    assert coordinator.config_writable

    await hass.services.async_call(
        DOMAIN,
        "set_device_config",
        {"device_id": registry_device_id(hass, loaded_entry), "smart_time_off": 11},
        blocking=True,
    )

    expected = list(W4X_247_CONFIG)
    expected[1] = 11
    assert _sent_config(producer) == expected


async def test_child_lock_write_is_refused_without_a_child_lock_byte(hass, loaded_entry):
    coordinator, producer = await _w4x_without_child_lock(hass, loaded_entry)

    with pytest.raises(HomeAssistantError):
        await coordinator.async_update_config(is_locked=1)
    producer.assert_not_awaited()


async def test_child_lock_is_unavailable_without_a_child_lock_byte(hass, loaded_entry):
    from homeassistant.helpers import entity_registry as er

    coordinator, _ = await _w4x_without_child_lock(hass, loaded_entry)
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    states = {
        entity.unique_id.split("_", 1)[1]: hass.states.get(entity.entity_id)
        for entity in er.async_entries_for_config_entry(registry, loaded_entry.entry_id)
        if entity.domain in ("switch", "number")
    }
    assert states["child_lock"].state == "unavailable"
    assert states["smart_work_minutes"].state == "3"
    assert states["smart_sleep_minutes"].state == "10"
    assert states["dnd_switch"].state == "off"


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


async def test_ctw3_config_write_resends_battery_times_with_the_high_bit_set(
    hass, loaded_entry
):
    """The times are parsed as signed shorts; FF FF must not break the write."""
    reported = bytes([3, 3, 0xFF, 0xFF, 0x80, 0x00, 1, 1, 0, 0, 1, 0])
    coordinator, producer = await _ctw3_with_config(hass, loaded_entry, reported)

    await coordinator.async_update_config(is_locked=1)

    expected = list(reported)
    expected[9] = 1
    assert _sent_config(producer) == expected


@pytest.mark.parametrize("tail_length", [9, 10, 11])
async def test_ctw3_short_status_tail_keeps_the_reported_config(
    hass, loaded_entry, tail_length
):
    """A CMD 230 frame with a short config must not blank the child lock or the switches."""
    coordinator, producer = await _ctw3_with_config(hass, loaded_entry)
    short_status = CTW3_STATUS[:26] + CTW3_CONFIG[:tail_length]

    await coordinator.event_handlers.handle_notification("s", frame(230, list(short_status)))

    config = coordinator.device.config
    assert config["is_locked"] == 0
    assert config["smart_inductive_switch"] == 1
    assert config["battery_inductive_switch"] == 0

    await coordinator.async_update_config(led_switch=0)
    expected = list(CTW3_CONFIG)
    expected[6] = 0
    assert _sent_config(producer) == expected


async def test_ctw3_config_write_never_sends_an_unknown_byte(hass, loaded_entry):
    coordinator, producer = await _ctw3_with_config(hass, loaded_entry)
    coordinator.device._battery_inductive_switch = None

    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_update_config(is_locked=1)
    assert err.value.translation_key == "config_not_received"
    producer.assert_not_awaited()
