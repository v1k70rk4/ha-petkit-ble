"""Data update coordinator for Petkit BLE integration."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
import time
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth.active_update_processor import ActiveBluetoothProcessorCoordinator
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import UpdateFailed

from .const import (
    CONF_ADDRESS,
    CONF_MODEL_NAME,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    MODE_NORMAL,
    MODE_SMART,
    POWER_ON,
    is_supported_device_name,
)
from .ha_bluetooth_adapter import HABluetoothAdapter
from .PetkitW5BLEMQTT.commands import Commands
from .PetkitW5BLEMQTT.constants import Constants
from .PetkitW5BLEMQTT.device import Device
from .PetkitW5BLEMQTT.event_handlers import EventHandlers
from .PetkitW5BLEMQTT.parsers import Parsers
from .PetkitW5BLEMQTT.utils import Utils

_LOGGER = logging.getLogger(__name__)

# The settings a CTW3 config write can change (see Parsers.ctw3_configuration).
CTW3_CONFIG_FIELDS = frozenset(
    {
        "smart_time_on",
        "smart_time_off",
        "led_switch",
        "led_brightness",
        "do_not_disturb_switch",
        "is_locked",
    }
)
# Every value a CTW3 config write sends.
CTW3_CONFIG_LAYOUT = (
    "smart_time_on",
    "smart_time_off",
    "battery_working_time",
    "battery_sleep_time",
    "led_switch",
    "led_brightness",
    "do_not_disturb_switch",
    "is_locked",
    "smart_inductive_switch",
    "battery_inductive_switch",
)
# The CTW3 has three LED brightness levels.
CTW3_LED_BRIGHTNESS_RANGE = (1, 3)

# Placeholder serial used until the device answers CMD 213.
FALLBACK_SERIAL_PREFIX = "PETKIT_"

# Raise a repair issue when the fountain keeps advertising but has sent no data
# for this long: it is in range, so the Bluetooth stack on the host is stuck
# (seen as bluetoothd "No matching connection for device" until a host reboot).
UNREACHABLE_AFTER = 3600.0  # seconds
REACHABILITY_CHECK_INTERVAL = timedelta(minutes=5)

# Failed initialization attempts are logged as a warning once, then every this
# many attempts (about five minutes at the slowest retry pace).
INIT_WARNING_EVERY = 60


class PetkitBLEData:
    """Data class for Petkit BLE device."""

    def __init__(self, device: Device) -> None:
        self.device = device

    def update(self, service_info: bluetooth.BluetoothServiceInfoBleak) -> None:
        """Update RSSI from bluetooth advertisement."""
        if hasattr(self.device, '_rssi'):
            self.device.status = {"rssi": service_info.rssi}


class PetkitBLECoordinator(ActiveBluetoothProcessorCoordinator[PetkitBLEData]):
    """Petkit BLE data update coordinator."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        self.address = entry.data[CONF_ADDRESS]
        self.update_interval = entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)

        # Core BLE components
        self.device = Device(self.address)
        self.commands = Commands(ble_manager=None, device=self.device, logger=_LOGGER)
        self.event_handlers = EventHandlers(
            device=self.device, commands=self.commands, logger=_LOGGER
        )
        self.ble_manager = HABluetoothAdapter(
            hass=hass, address=self.address,
            event_handler=self.event_handlers, logger=_LOGGER,
        )

        # Wire up circular refs
        self.commands.ble_manager = self.ble_manager
        self.commands.mac = self.address
        self.device.set_ble_manager(self.ble_manager)

        self.data = PetkitBLEData(self.device)

        # ── Poll callbacks (required by ActiveBluetoothProcessorCoordinator) ──
        # We do our own polling in _start_regular_polling, so _async_poll
        # just returns existing data without issuing BLE commands.
        async def _async_poll(service_info: bluetooth.BluetoothServiceInfoBleak) -> PetkitBLEData:
            self.data.update(service_info)
            return self.data

        def _needs_poll(service_info: bluetooth.BluetoothServiceInfoBleak, last_poll: float | None) -> bool:
            return False  # We poll on our own schedule

        super().__init__(
            hass, _LOGGER,
            address=self.address,
            mode=bluetooth.BluetoothScanningMode.ACTIVE,
            update_method=self.data.update,
            needs_poll_method=_needs_poll,
            poll_method=_async_poll,
            connectable=True,
        )

        self._consumer_task: asyncio.Task | None = None
        self._polling_task: asyncio.Task | None = None
        self._initialized = False
        self._listeners: set = set()
        self._initialization_task: asyncio.Task | None = None
        self._reconnect_task: asyncio.Task | None = None
        self._poll_count: int = 0
        # Force a reconnect if no real data arrives for this long. Time-based so
        # detection doesn't depend on the (possibly large) poll interval.
        self._data_timeout: float = max(30.0, self.update_interval * 3)
        # Baseline for the reachability check until the first notification.
        self._started_at: float = time.monotonic()
        # False until the model is known. The W4/W5 and the CTW3 lay out their
        # status and config frames differently, so nothing that depends on the
        # layout is requested or written before that.
        self._model_identified = False
        self._issue_id = f"cannot_connect_in_range_{entry.entry_id}"

        entry.async_on_unload(entry.add_update_listener(self._on_options_updated))
        entry.async_on_unload(
            async_track_time_interval(
                hass, self._check_reachability, REACHABILITY_CHECK_INTERVAL
            )
        )

    # ── Lifecycle ──────────────────────────────────────────────────

    async def async_start(self) -> None:
        """Start the coordinator and kick off initialization."""
        super().async_start()
        if not self._initialized:
            self._initialization_task = asyncio.create_task(self._initialization_loop())

    async def async_shutdown(self) -> None:
        """Shutdown and release resources."""
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
        # Close first, so nothing cancelled below can start a new reconnect.
        await self.ble_manager.async_close()
        await self._cleanup()

    @callback
    def _check_reachability(self, _now=None) -> None:
        """Raise or clear the "in range but unreachable" repair issue.

        A fountain that is off or out of range stops advertising and its
        entities go unavailable, which needs no issue. One that keeps
        advertising but sends no data for an hour points at the host's
        Bluetooth stack, which only a host or adapter restart fixes.
        """
        last = self.ble_manager.last_notification or self._started_at
        silent = time.monotonic() - last
        in_range = bluetooth.async_address_present(
            self.hass, self.address, connectable=True
        )
        if in_range and silent >= UNREACHABLE_AFTER:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="cannot_connect_in_range",
                translation_placeholders={
                    "name": self.entry.title,
                    "hours": str(int(silent // 3600)),
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)

    # ── Initialization ─────────────────────────────────────────────

    async def _initialization_loop(self) -> None:
        """Retry initialization until successful."""
        attempt = 0
        while not self._initialized:
            try:
                attempt += 1
                _LOGGER.debug("Initialization attempt %s", attempt)
                await self._initialize_device()
                if self._initialized:
                    _LOGGER.info("✅ Device initialization successful")
                    return
            except Exception as err:
                # A fountain that is off or out of range fails every attempt,
                # every few seconds, for as long as it stays away: warn on the
                # first failure and then only now and again.
                level = (
                    logging.WARNING
                    if attempt == 1 or attempt % INIT_WARNING_EVERY == 0
                    else logging.DEBUG
                )
                _LOGGER.log(level, "Initialization attempt %s failed: %s", attempt, err)
                _LOGGER.debug("Initialization failure details", exc_info=True)

            # Progressive delay: 0.5s → 1s → 2s → 5s
            delay = 0.5 if attempt < 5 else (1.0 if attempt < 10 else (2.0 if attempt < 20 else 5.0))
            await asyncio.sleep(delay)

    async def _initialize_device(self) -> None:
        """Initialize the BLE connection and device."""
        try:
            _LOGGER.debug("Connecting to %s", self.address)

            # Discover device
            await self.ble_manager.scan()

            # Connect
            if not await self.ble_manager.connect_device(self.address):
                raise UpdateFailed(f"Could not connect to {self.address}")

            # Start message consumer
            self._consumer_task = asyncio.create_task(
                self.ble_manager.message_consumer(self.address, Constants.WRITE_UUID)
            )

            # Start notifications. Without them the link delivers nothing; the
            # failure tears it down (below) and counts toward the hold-off.
            if not await self.ble_manager.start_notifications(
                self.address, Constants.READ_UUID
            ):
                raise UpdateFailed(f"Could not start notifications on {self.address}")
            await asyncio.sleep(0.2)

            # Wait for client readiness
            client = self.ble_manager.connected_devices.get(self.address)
            if client and hasattr(client, 'is_connected'):
                for _ in range(5):
                    if client.is_connected:
                        break
                    await asyncio.sleep(0.2)
                else:
                    raise UpdateFailed("Client not ready after 5 checks")

            # The model, from the advertisement or from an earlier setup. If
            # neither tells it, the polling loop keeps looking; no W5 is assumed.
            if not self._identify_model():
                _LOGGER.debug(
                    "Model of %s not known yet, waiting for its advertisement",
                    self.address,
                )

            # Minimal BLE handshake
            await self.commands.get_device_details()
            await asyncio.sleep(1.0)

            if not self.device.device_initialized:
                await self.commands.init_device()
                await asyncio.sleep(1.5)

            # The device only answers CMD 213 (device id + serial) once the
            # session is authenticated, so ask again after CMD 73.
            await self.commands.get_device_details(force=True)
            await asyncio.sleep(1.0)

            await self.commands.get_device_info()
            await asyncio.sleep(0.75)

            # Read the settings (CMD 211); config writes wait for this answer.
            if self._model_identified:
                await self.commands.get_device_config()
                await asyncio.sleep(0.5)

            # Fill in defaults for any uninitialized fields
            if self.device.serial == "Uninitialized":
                self.device.serial = f"{FALLBACK_SERIAL_PREFIX}{self.address.replace(':', '')[-6:]}"
            if self.device.name == "Uninitialized":
                self.device.name = "Water Fountain"
                self.device.name_readable = "Water Fountain"
            if not self.device.product_name or self.device.product_name == "Uninitialized":
                self.device.product_name = "Petkit BLE Water Fountain"
            # Firmware intentionally left as reported — no fake default, so the
            # firmware sensor shows "unknown" until the device reports a version

            self._initialized = True
            _LOGGER.info(f"Device ready: {self.device.name_readable} ({self.device.serial})")
            self._sync_device_registry()

            self.async_update_listeners()

            # Start the single polling loop
            self._polling_task = asyncio.create_task(self._polling_loop())

        except Exception:
            # The retry loop logs the failure, throttled.
            await self._cleanup()
            raise

    # ── Polling ────────────────────────────────────────────────────

    async def _polling_loop(self) -> None:
        """Single polling loop that periodically refreshes device data."""
        _LOGGER.info(f"Polling started (interval: {self.update_interval}s)")
        while self._initialized:
            try:
                await asyncio.sleep(self.update_interval)
                if not self._initialized:
                    break
                await self._poll_device()
            except asyncio.CancelledError:
                _LOGGER.info("Polling stopped")
                break
            except Exception as err:
                _LOGGER.warning(f"Poll error: {err}")
                await asyncio.sleep(5)

    def _trigger_reconnect(self, *, force: bool = False) -> None:
        """Kick off reconnection in the background (never blocks the poll loop).

        A single guarded task does the work; repeated calls while it's running
        are no-ops. Keeping this off the poll loop is what lets the liveness
        check keep running every interval instead of stalling on the reconnect
        lock for minutes.
        """
        if self._reconnect_task and not self._reconnect_task.done():
            return

        async def _run() -> None:
            try:
                if force:
                    ok = await self.ble_manager.force_reconnect(self.address)
                else:
                    ok = await self.ble_manager.ensure_connected(self.address)
                # A reconnect only opens the link + notifications. If the device
                # power-cycled it has forgotten its authenticated session (CMD 73)
                # and will drop us after a few seconds → connect/disconnect flap.
                # Re-run the auth handshake, exactly like a fresh setup does.
                if ok and self.ble_manager.connected_devices.get(self.address):
                    await self._reinit_device()
            except Exception as err:
                _LOGGER.warning(f"Reconnect task error: {err}")

        self._reconnect_task = asyncio.create_task(_run())

    def _identify_model(self) -> bool:
        """Work out the fountain model; return True once it is known.

        From the advertisement's model byte or Petkit name when it has one,
        else from the name remembered from an earlier identification. Without
        either the model stays unknown: guessing a W5 would parse a CTW3 with
        the wrong layout and let config writes through to it.

        A model byte that is in no table tells nothing by itself. A Petkit
        name that is in no table still tells the frame layout (CTW3 or not),
        so such a fountain is read, but its config is never written.
        """
        if self._model_identified:
            return True

        connection = self.ble_manager.connectiondata.get(self.address)
        name = getattr(connection, "name", None)
        model_byte = None
        if connection is not None:
            model_bytes = Utils.combine_byte_arrays(
                connection.details["props"]["ServiceData"]
            )
            if len(model_bytes) > 5:
                model_byte = model_bytes[5]
        advertised = Utils.get_device_properties(model_byte, name)

        if advertised["device_type"] or is_supported_device_name(name):
            self.commands.init_device_data()
        elif stored_name := self.entry.data.get(CONF_MODEL_NAME):
            properties = Utils.get_device_properties(None, stored_name)
            self.device.name = properties["name"]
            self.device.name_readable = properties["name"].replace("_", " ")
            self.device.alias = properties["alias"]
            self.device.product_name = properties["product_name"]
            self.device.device_type = properties["device_type"]
            self.device.type_code = properties["type_code"]
        else:
            return False

        self._model_identified = True
        _LOGGER.debug(
            "Model identified: %s (type %s)", self.device.name, self.device.device_type
        )
        if (
            is_supported_device_name(self.device.name)
            and self.entry.data.get(CONF_MODEL_NAME) != self.device.name
        ):
            self.hass.config_entries.async_update_entry(
                self.entry,
                data={**self.entry.data, CONF_MODEL_NAME: self.device.name},
            )
        return True

    def _sync_device_registry(self) -> None:
        """Push the reported serial and firmware into the device registry.

        Entity device_info is only read when the entities are added, which is
        before the device has answered, so the registry would otherwise keep
        an empty serial and "Unknown" firmware forever.
        """
        dev_reg = dr.async_get(self.hass)
        entry = dev_reg.async_get_device_by_identifier(
            (DOMAIN, self.address), self.entry.entry_id
        )
        if entry is None:
            return
        changes: dict[str, str] = {}
        serial = self._clean_serial()
        if self._serial_known() and entry.serial_number != serial:
            changes["serial_number"] = serial
        if self.device.firmware and entry.sw_version != str(self.device.firmware):
            changes["sw_version"] = str(self.device.firmware)
        model = self.device.product_name
        if self._model_identified and model and entry.model != model:
            changes["model"] = model
        if changes:
            dev_reg.async_update_device(entry.id, **changes)

    def _clean_serial(self) -> str:
        """Return the serial without the NUL/space padding of the CMD 213 field."""
        return str(self.device.serial or "").strip("\x00 ")

    def _serial_known(self) -> bool:
        """Return True once the device has reported its real serial (CMD 213)."""
        serial = self._clean_serial()
        return (
            bool(serial)
            and serial != "Uninitialized"
            and not serial.startswith(FALLBACK_SERIAL_PREFIX)
        )

    async def _reinit_device(self) -> None:
        """Re-authenticate after every reconnect.

        A power-cycled fountain forgets its CMD 73 session and drops the link a
        few seconds later. Nothing reports that state on this path: CMD 213
        carries no init flag and is only answered after authentication, and
        CMD 86 is never sent. So CMD 73 is always re-sent; it is harmless on a
        device that only briefly dropped. It is built from the device's fixed
        id, so the cached id stays valid across reconnects.
        """
        try:
            _LOGGER.info("Re-authenticating after reconnect")
            await self.commands.init_device()
            await asyncio.sleep(1.0)
            # The serial is only answered after CMD 73.
            if not self._serial_known():
                await self.commands.get_device_details(force=True)
                await asyncio.sleep(1.0)
        except Exception as err:
            _LOGGER.warning(f"Re-init after reconnect failed: {err}")

    async def _poll_device(self) -> None:
        """Send BLE commands to refresh device data."""
        if not self.ble_manager.connected_devices.get(self.address):
            _LOGGER.debug("Device not connected, requesting reconnect")
            self._trigger_reconnect()
            self.async_update_listeners()  # push connecting/reconnecting status
            return

        _LOGGER.debug("Polling device...")

        if not self._model_identified:
            await self.ble_manager.scan()
            if self._identify_model():
                self._sync_device_registry()

        # The battery answer has one layout on every model and keeps the
        # liveness check fed while the model is still unknown.
        await self.commands.get_battery()
        await asyncio.sleep(0.4)
        if self._model_identified:
            await self.commands.get_device_state()
            await asyncio.sleep(0.4)
            await self.commands.get_device_update()
            await asyncio.sleep(0.4)
            # The status frames carry no child lock byte, so read the config too.
            await self.commands.get_device_config()
            await asyncio.sleep(0.4)

        # Device info (firmware/serial) is only fetched once at init. If that
        # handshake was interrupted (e.g. a flapping connection), re-fetch it
        # here until firmware is known, so it self-heals without a reload.
        if not self.device.firmware:
            await self.commands.get_device_info()
            await asyncio.sleep(0.4)
        # The device clears its id after CMD 73, so the serial (not device_id)
        # tells whether CMD 213 has been answered.
        if not self._serial_known():
            await self.commands.get_device_details(force=True)
            await asyncio.sleep(0.4)

        # Liveness check (time-based): writes to a vanished-but-"connected"
        # device can silently "succeed" without ever returning data, so we can't
        # rely on write failures. If no notification has arrived for too long,
        # the device is gone (e.g. unplugged) — force a reconnect so recovery
        # (and detecting a replug) doesn't require an HA restart. Non-blocking so
        # the next poll still runs and re-evaluates.
        last = self.ble_manager.last_notification
        idle = None if last is None else (time.monotonic() - last)
        if idle is None or idle > self._data_timeout:
            _LOGGER.warning(
                "No data for %s — forcing reconnect",
                "ever" if idle is None else f"{idle:.0f}s",
            )
            self._trigger_reconnect(force=True)
            self.async_update_listeners()  # push reconnecting status
            return

        # Sync device clock every ~60 minutes to prevent drift
        self._poll_count += 1
        polls_per_hour = max(1, 3600 // self.update_interval)
        if self._poll_count % polls_per_hour == 0:
            _LOGGER.debug("Periodic time sync")
            await self.commands.set_datetime()
            await asyncio.sleep(0.2)

        self.async_update_listeners()
        self._sync_device_registry()
        _LOGGER.debug("Poll complete")

    # ── Public actions ─────────────────────────────────────────────

    @property
    def mode_writable(self) -> bool:
        """Return True when a CMD 220 power/mode write is safe to send.

        The write carries both the power state and the mode. Until a status
        frame has arrived on this connection, the one not being changed would
        be the initial 0: turning on smart mode would switch the pump off.
        """
        return self.device.status_received and bool(
            self.ble_manager.connected_devices.get(self.address)
        )

    async def async_set_device_mode(self, state: int, mode: int) -> None:
        if not self.mode_writable:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="status_not_received"
            )
        if not self.is_ctw3:
            await self.commands.set_device_mode(state, mode)
            return
        # The CTW3 takes [power, suspend, mode]. With only [power, mode] it
        # keeps its mode, so smart mode could not be turned off. Suspend 1 runs
        # the pump (normal, or smart on its own timer); it is 0 when powering off.
        if mode not in (MODE_NORMAL, MODE_SMART):
            mode = MODE_NORMAL
        await self.commands.set_device_mode(
            state, mode, suspend=1 if state == POWER_ON else 0
        )

    @property
    def power_for_mode_change(self) -> int:
        """Return the power state to send with a mode change.

        A mode change keeps the current power state. On the CTW3 it always
        runs: its status can report power 0 while smart mode sleeps, and
        sending that back would switch the fountain off.
        """
        if self.is_ctw3:
            return POWER_ON
        return self.current_data.get("status", {}).get("power_status", POWER_ON)

    async def async_reset_filter(self) -> None:
        await self.commands.set_reset_filter()

    @property
    def is_ctw3(self) -> bool:
        """Return True for the CTW3 (Eversweet Max), whose frames differ."""
        return Parsers._is_ctw3(
            {"device_type": self.device.device_type, "name": self.device.name}
        )

    @property
    def config_writable(self) -> bool:
        """Return True when a CMD 221 config write is safe to send."""
        return (
            self._model_identified
            and bool(self.device.device_type)
            and self.device.config_received
            and bool(self.ble_manager.connected_devices.get(self.address))
        )

    @property
    def schedule_writable(self) -> bool:
        """Return True when the LED and do not disturb times can be written.

        The CTW3 config has no such times.
        """
        return self.config_writable and not self.is_ctw3

    @property
    def child_lock_writable(self) -> bool:
        """Return True when the child lock can be written.

        Older W4/W5 firmware (W4X 2.47) reports no child lock byte in its
        config; the CTW3 config always carries one.
        """
        return self.config_writable and (
            self.is_ctw3 or self.device.child_lock_supported
        )

    @property
    def led_brightness_range(self) -> tuple[int, int]:
        """Return the lowest and highest LED brightness of this model."""
        return CTW3_LED_BRIGHTNESS_RANGE if self.is_ctw3 else (0, 100)

    def _ensure_config_writable(self) -> None:
        """Refuse a config write that would send wrong or default settings."""
        if not self._model_identified:
            # Could still be a CTW3, whose config has a different layout.
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="model_unknown"
            )
        if not self.device.device_type:
            # A model that is in no table has no known write layout.
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="config_write_unsupported"
            )
        # Without a live link the write would sit in the queue and go out after
        # the next reconnect, before that connection's CMD 211 answer.
        if not self.device.config_received or not self.ble_manager.connected_devices.get(
            self.address
        ):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="config_not_received"
            )

    def _ctw3_config_data(self, overrides: dict[str, int]) -> list[int]:
        """Return the CTW3 config (12 bytes) with the overrides applied.

        The CTW3 layout is the one it reports in CMD 211: battery work and
        sleep times instead of the LED and do not disturb times, and two
        inductive switch bytes at the end.
        """
        unsupported = overrides.keys() - CTW3_CONFIG_FIELDS
        if unsupported:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="config_write_unsupported"
            )
        low, high = CTW3_LED_BRIGHTNESS_RANGE
        if not low <= overrides.get("led_brightness", low) <= high:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="led_brightness_out_of_range",
                translation_placeholders={"min": str(low), "max": str(high)},
            )
        config = {**self.device.config, **overrides}
        if any(config[field] is None for field in CTW3_CONFIG_LAYOUT):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="config_not_received"
            )
        return [
            config["smart_time_on"],
            config["smart_time_off"],
            # Masked: the times are parsed as signed shorts, and the bytes
            # the fountain reported must go back unchanged.
            *(config["battery_working_time"] & 0xFFFF).to_bytes(2, "big"),
            *(config["battery_sleep_time"] & 0xFFFF).to_bytes(2, "big"),
            config["led_switch"],
            config["led_brightness"],
            config["do_not_disturb_switch"],
            config["is_locked"],
            config["smart_inductive_switch"],
            config["battery_inductive_switch"],
        ]

    async def async_update_config(self, **overrides) -> None:
        """Update device config with overrides, keeping everything else unchanged."""
        self._ensure_config_writable()
        if self.is_ctw3:
            await self.commands.set_device_config(self._ctw3_config_data(overrides))
            return
        if "is_locked" in overrides and not self.device.child_lock_supported:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="config_write_unsupported"
            )
        config = self.device.config
        config_data = [
            overrides.get("smart_time_on", config.get("smart_time_on", 30)),
            overrides.get("smart_time_off", config.get("smart_time_off", 60)),
            overrides.get("led_switch", config.get("led_switch", 1)),
            overrides.get("led_brightness", config.get("led_brightness", 80)),
            overrides.get("led_on_byte1", config.get("led_on_byte1", 0)),
            overrides.get("led_on_byte2", config.get("led_on_byte2", 0)),
            overrides.get("led_off_byte1", config.get("led_off_byte1", 0)),
            overrides.get("led_off_byte2", config.get("led_off_byte2", 0)),
            overrides.get("do_not_disturb_switch", config.get("do_not_disturb_switch", 0)),
            overrides.get("dnd_on_byte1", config.get("dnd_on_byte1", 0)),
            overrides.get("dnd_on_byte2", config.get("dnd_on_byte2", 0)),
            overrides.get("dnd_off_byte1", config.get("dnd_off_byte1", 0)),
            overrides.get("dnd_off_byte2", config.get("dnd_off_byte2", 0)),
        ]
        # Firmware that reports no child lock byte gets none back, as it
        # sent its config: 13 bytes.
        if self.device.child_lock_supported:
            config_data.append(overrides.get("is_locked", config.get("is_locked", 0)))
        await self.commands.set_device_config(config_data)

    async def async_request_refresh(self) -> None:
        """On-demand refresh (e.g. after a switch toggle)."""
        if not self._initialized:
            return
        try:
            await self._poll_device()
        except Exception as err:
            _LOGGER.warning(f"Refresh failed: {err}")

    # ── Options ────────────────────────────────────────────────────

    async def _on_options_updated(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        old = self.update_interval
        self.update_interval = entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
        self._data_timeout = max(30.0, self.update_interval * 3)
        if old != self.update_interval:
            _LOGGER.info(f"Update interval changed: {old}s → {self.update_interval}s")

    # ── Cleanup ────────────────────────────────────────────────────

    async def _cleanup(self) -> None:
        """Cancel tasks and disconnect."""
        current_task = asyncio.current_task()
        tasks = (
            ("_consumer_task", self._consumer_task),
            ("_polling_task", self._polling_task),
            ("_initialization_task", self._initialization_task),
            ("_reconnect_task", self._reconnect_task),
        )
        for attr, task in tasks:
            if task is current_task:
                continue
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            if task is not current_task:
                setattr(self, attr, None)

        await self.ble_manager.async_cancel_reconnects()

        if self.address in self.ble_manager.connected_devices:
            await self.ble_manager.stop_notifications(self.address, Constants.READ_UUID)
            await self.ble_manager.disconnect_device(self.address)

        self._initialized = False

    # ── Listener management ────────────────────────────────────────

    def async_add_listener(self, update_callback, context=None) -> callable:
        self._listeners.add(update_callback)
        def remove():
            self._listeners.discard(update_callback)
        return remove

    def async_remove_listener(self, update_callback) -> None:
        self._listeners.discard(update_callback)

    def async_update_listeners(self) -> None:
        # A copy: a listener may remove itself (or another one) while it runs.
        for cb in list(self._listeners):
            cb()

    # ── Data access ────────────────────────────────────────────────

    @property
    def current_data(self) -> dict[str, Any]:
        return {
            "status": self.device.status,
            "config": self.device.config,
            "info": self.device.info,
            "name": self.device.name_readable,
            "product_name": self.device.product_name,
            "firmware": self.device.firmware,
            "serial": self.device.serial,
        }
