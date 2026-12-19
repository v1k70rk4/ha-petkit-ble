"""Home Assistant Bluetooth adapter for Petkit BLE integration."""
from __future__ import annotations

import asyncio
import logging
import time
from enum import Enum
from typing import Any

from bleak_retry_connector import establish_connection
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DATA_UNDISCONNECTED

_LOGGER = logging.getLogger(__name__)

# After an unload: the waits, in seconds, before each further attempt to
# disconnect a client whose disconnect keeps failing.
LEFTOVER_DISCONNECT_DELAYS = (1.0, 5.0, 15.0, 60.0)

# Every this many failed attempts, the reconnect loop resets its BLE handles
# and re-scans before the next attempt.
RESET_EVERY = 50
# Wait at least this long after a connection that came up without working
# notifications. Reconnecting at full speed into a Bluetooth daemon that is
# failing (or has just restarted) adds load where it can least take it.
NOTIFY_FAILURE_DELAY = 10.0

# Only connect to a fountain that has advertised this recently. One out of
# range, or in range only now and again (a neighbour's), fails every attempt,
# and each failed attempt holds the host's Bluetooth adapter for up to a
# minute: other devices on that adapter cannot connect meanwhile.
ADVERTISEMENT_MAX_AGE = 60.0  # seconds
# After this many failed connection attempts in a row, wait before the next
# one: HOLD_OFF_START seconds at first, doubling up to HOLD_OFF_MAX. A
# successful connection ends the wait.
HOLD_OFF_AFTER = 5
HOLD_OFF_START = 30.0
HOLD_OFF_MAX = 300.0
# During a hold-off the reconnect loop wakes at least this often. Each wake
# records the fountain's latest advertisement and retries a failed disconnect,
# so neither waits for the whole hold-off. It is the longest ordinary retry
# delay, so a failed disconnect is retried as often as without a hold-off.
HOLD_OFF_POLL = 15.0
# Longest wait for unsubscribing before a link is disconnected anyway.
STOP_NOTIFY_TIMEOUT = 5.0

class ConnectionStatus(Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"


class HABluetoothAdapter:
    """Adapter to bridge HA's bluetooth integration with existing Petkit BLE library."""

    def __init__(self, hass: HomeAssistant, address: str, event_handler=None, logger=None):
        """Initialize the HA Bluetooth adapter."""
        self.hass = hass
        self.address = address
        self.event_handler = event_handler
        self.logger = logger or _LOGGER
        self.connected_devices: dict[str, Any] = {}
        self.connectiondata: dict[str, Any] = {}
        self.queue: asyncio.Queue = asyncio.Queue(10)
        self._ble_device = None

        # Connection state
        self._connection_status = ConnectionStatus.DISCONNECTED
        self._last_seen: str | None = None
        self._last_notification: float | None = None  # monotonic; set only on real data
        self._connection_attempts = 0
        self._connection_error: str | None = None
        self._reconnect_lock = asyncio.Lock()
        # The attempt count at the last BLE reset, so each multiple of
        # RESET_EVERY resets once.
        self._last_reset_at = 0
        # Connection attempts that reached the radio and failed, in a row, the
        # monotonic time of the last one, and the time before which no further
        # attempt is made.
        self._failed_connects = 0
        self._last_failed_at = 0.0
        self._hold_off_until = 0.0
        # Monotonic time of the latest advertisement seen by any scanner; 0.0
        # until one is seen. With it, the last device handle Home Assistant
        # gave for the fountain, for when it has forgotten the fountain.
        self._last_heard = 0.0
        self._last_ble_device = None
        # Reconnects started from the write path. They are tracked so that an
        # unload can cancel them; an untracked one would keep reconnecting and
        # hold the fountain's only connection after the entry is gone.
        self._background_tasks: set[asyncio.Task] = set()
        self._closed = False
        # Clients whose disconnect() raised. One may still hold the fountain's
        # only connection, so it is kept here, never used as a connection, and
        # disconnected again before the next connect and on unload. The list
        # lives in hass.data, per address: if it cannot be disconnected even
        # after the unload, the adapter of the entry's next setup inherits it.
        self._undisconnected: list[Any] = hass.data.setdefault(
            DATA_UNDISCONNECTED, {}
        ).setdefault(address, [])
        self._leftover_task: asyncio.Task | None = None

    # ── Public properties ──────────────────────────────────────────

    @property
    def connection_status(self) -> str:
        return self._connection_status.value

    @property
    def last_seen(self) -> str | None:
        return self._last_seen

    @property
    def last_notification(self) -> float | None:
        """Monotonic timestamp of the last received notification (real data)."""
        return self._last_notification

    @property
    def connection_attempts(self) -> int:
        return self._connection_attempts

    @property
    def connection_error(self) -> str | None:
        return self._connection_error

    # ── Scan ───────────────────────────────────────────────────────

    async def scan(self) -> dict[str, Any]:
        """Scan for Petkit BLE devices using HA's bluetooth integration."""
        try:
            discovered = bluetooth.async_discovered_service_info(self.hass)
            petkit_devices: dict[str, Any] = {}

            for info in discovered:
                # By address, not by name: this only reads the model of the
                # fountain that is already configured, and a passive scanner
                # has no name for it until its next active scan.
                if info.address.upper() == self.address.upper():
                    # No made-up model byte when there is no service data: the
                    # model then comes from an earlier connection or the name.
                    service_data = info.service_data or {}
                    mock = type('MockDevice', (), {
                        'name': info.name,
                        'address': info.address,
                        'rssi': info.rssi,
                        'details': {
                            'props': {
                                'RSSI': info.rssi,
                                'ServiceData': service_data,
                            }
                        }
                    })()
                    # Keyed by the configured address, whatever the casing of
                    # the advertised one: that is the key everything reads.
                    petkit_devices[self.address] = mock
                    self.connectiondata[self.address] = mock

            for addr, dev in petkit_devices.items():
                self.logger.debug("Found device: %s (%s)", dev.name, addr)
            return petkit_devices

        except Exception as err:
            self.logger.error(f"Error scanning for devices: {err}")
            return {}

    # ── Connect / Disconnect ───────────────────────────────────────

    async def connect_device(self, address: str) -> bool:
        """Connect to device using HA's bluetooth integration."""
        try:
            self._set_status(ConnectionStatus.CONNECTING if self._connection_attempts == 0
                             else ConnectionStatus.RECONNECTING)

            # A client that could not be disconnected earlier may still hold
            # the fountain's only connection; this connect would fail behind it.
            await self._retry_failed_disconnects()

            self._ble_device = bluetooth.async_ble_device_from_address(
                self.hass, address, connectable=True
            )
            if not self._ble_device:
                # bleak-retry-connector#302: recent versions (HA 2026.7 beta)
                # regressed on MAC case — also try the lowercase form for lookup.
                self._ble_device = bluetooth.async_ble_device_from_address(
                    self.hass, address.lower(), connectable=True
                )
            # Asked before the lookup result is used: it also records the
            # fountain's latest advertisement.
            eligible = self._advertised_recently(address)
            if self._ble_device:
                self._last_ble_device = self._ble_device
            elif eligible and self._failed_connects >= HOLD_OFF_AFTER:
                # Home Assistant forgets a fountain soon after it stops
                # advertising, device handle and all. One heard during a
                # hold-off is still tried when it ends, with the handle kept
                # from then; a fresh one from Home Assistant is used when it
                # has one. Outside a hold-off, no handle means no attempt.
                self._ble_device = self._last_ble_device
            if not self._ble_device:
                self._connection_attempts += 1
                if self._connection_attempts % 5 == 0:
                    self.logger.warning(f"Device not found after {self._connection_attempts} attempts")
                return False

            # Neither check uses the radio, so a fountain that cannot be
            # reached leaves the adapter to the other devices.
            if not eligible:
                self._connection_attempts += 1
                self.logger.debug(
                    "%s has not advertised in the last %ss; not connecting",
                    address, int(ADVERTISEMENT_MAX_AGE),
                )
                return False
            if self.hold_off_remaining() > 0:
                self._connection_attempts += 1
                self.logger.debug(
                    "Waiting %.0fs before the next connection attempt",
                    self.hold_off_remaining(),
                )
                return False

            def _on_disconnect(disconnected_client) -> None:
                # Fires on a clean disconnect — drop the stale client so the next
                # poll/consumer cycle triggers reconnection instead of writing to a
                # dead handle. (Ungraceful power loss may not fire this — the
                # coordinator's liveness check covers that case.)
                #
                # Identity check is critical: a late callback from a PREVIOUS
                # client must not evict the current healthy one (which would
                # leave that client connected but untracked, holding the single
                # allowed BLE slot forever).
                if self.connected_devices.get(address) is not disconnected_client:
                    return
                self.logger.info(f"🔌 {address} disconnected")
                self.connected_devices.pop(address, None)
                self._set_status(ConnectionStatus.DISCONNECTED)

            from bleak import BleakClient
            # Workaround for bleak-retry-connector#302: an uppercase MAC fails to
            # connect on recent versions (HA 2026.7 beta) while lowercase works.
            # Harmless on older versions (matched case-insensitively there).
            self.logger.debug(
                "establish_connection: ble_device.address=%r name=%r details=%r passing addr=%r",
                getattr(self._ble_device, "address", None),
                getattr(self._ble_device, "name", None),
                getattr(self._ble_device, "details", None),
                address.lower(),
            )
            client = await establish_connection(
                BleakClient, self._ble_device, address.lower(), timeout=10.0,
                disconnected_callback=_on_disconnect,
            )

            # Drop commands queued for the previous link before the consumer
            # can send them: a config write among them would overwrite settings
            # changed while disconnected. Polls are re-queued on the next cycle.
            dropped = 0
            while not self.queue.empty():
                self.queue.get_nowait()
                self.queue.task_done()
                dropped += 1
            if dropped:
                self.logger.debug("Dropped %s command(s) queued before reconnect", dropped)
            # Settings may have changed while the link was down; config writes
            # wait for a fresh CMD 211 answer on this connection.
            self.event_handler.device.config_received = False
            # Power and mode writes wait for this connection's status frame too.
            self.event_handler.device.status_received = False
            self.connected_devices[address] = client
            self._set_status(ConnectionStatus.CONNECTED)
            self._touch()
            self.logger.info(
                f"✅ Connected to {address} (attempt {self._connection_attempts + 1})"
            )
            self._connection_attempts = 0
            # A new outage starts counting from zero, resets included.
            self._last_reset_at = 0
            # The hold-off ends when notifications start: a link without them
            # delivers nothing and counts as a failed attempt.
            return True

        except asyncio.TimeoutError:
            self._connection_attempts += 1
            self._note_failed_connect()
            self.logger.debug("Connect timeout (attempt %s)", self._connection_attempts)
            if self._connection_attempts % 3 == 0:
                self.logger.warning(f"⏱️ Timeout after {self._connection_attempts} attempts")
            return False

        except Exception as err:
            self._connection_attempts += 1
            self._note_failed_connect()
            # Full detail every attempt at debug level for diagnosing connect failures.
            self.logger.debug(
                "Connect failed (attempt %s): %s: %s",
                self._connection_attempts, type(err).__name__, err,
            )
            if self._connection_attempts % 5 == 0:
                self.logger.warning(
                    f"❌ Connection failed ({self._connection_attempts}x): {type(err).__name__}: {err}"
                )
            return False

    def _last_advertisement_time(self, address: str) -> float | None:
        """Monotonic time the fountain was last heard by any connectable scanner.

        The last service info alone is not enough: Home Assistant keeps the
        advertisement of its preferred scanner, which can be older than a
        weaker one another scanner (a proxy) has just received.
        """
        times: list[float] = []
        for addr in {address, address.upper(), address.lower()}:
            info = bluetooth.async_last_service_info(self.hass, addr, connectable=True)
            if info is not None:
                times.append(info.time)
            for scanner_device in bluetooth.async_scanner_devices_by_address(
                self.hass, addr, connectable=True
            ):
                heard = scanner_device.scanner.discovered_device_timestamps.get(
                    scanner_device.ble_device.address
                )
                if heard is not None:
                    times.append(heard)
        return max(times, default=None)

    def _advertised_recently(self, address: str) -> bool:
        """True if the fountain advertised recently enough to try connecting.

        Before the hold-off starts, recently is ADVERTISEMENT_MAX_AGE. Once
        attempts are held off, it is since the last failed attempt: a fountain
        heard back during a long hold-off is tried when it ends, even if it
        went quiet again, and one not heard since is not tried.

        Home Assistant forgets a device that stops advertising, so the latest
        reception is also kept here. The reconnect loop wakes at least every
        HOLD_OFF_POLL seconds of a hold-off and calls this, which records an
        advertisement before Home Assistant can forget it.
        """
        heard = self._last_advertisement_time(address)
        if heard is not None:
            self._last_heard = max(self._last_heard, heard)
        if not self._last_heard:
            return False
        if self._failed_connects >= HOLD_OFF_AFTER:
            return self._last_heard >= self._last_failed_at
        return bluetooth.MONOTONIC_TIME() - self._last_heard <= ADVERTISEMENT_MAX_AGE

    def hold_off_remaining(self) -> float:
        """Seconds until the next connection attempt may reach the radio."""
        return max(0.0, self._hold_off_until - bluetooth.MONOTONIC_TIME())

    def _note_failed_connect(self) -> None:
        """Count a failed attempt; past HOLD_OFF_AFTER, wait before the next."""
        self._failed_connects += 1
        self._last_failed_at = bluetooth.MONOTONIC_TIME()
        if self._failed_connects < HOLD_OFF_AFTER:
            return
        doublings = min(self._failed_connects - HOLD_OFF_AFTER, 10)
        wait = min(HOLD_OFF_MAX, HOLD_OFF_START * 2**doublings)
        self._hold_off_until = self._last_failed_at + wait
        level = logging.INFO if self._failed_connects == HOLD_OFF_AFTER else logging.DEBUG
        self.logger.log(
            level,
            "%s connection attempts to %s failed in a row; waiting %.0fs before "
            "the next one, so other devices can use the Bluetooth adapter",
            self._failed_connects, self.address, wait,
        )

    async def _disconnect_client(self, address: str) -> bool:
        """Disconnect the tracked client, then stop tracking it.

        The client stays in connected_devices while its disconnect is awaited.
        A task cancelled at that point (an unload during a reconnect) then
        leaves it tracked, so the cleanup that follows can still disconnect
        it; untracked, it would keep the fountain's only connection.

        A client whose disconnect raises may be connected still. It leaves
        connected_devices, so nothing writes to it or takes it for a working
        link, and goes to _undisconnected to be disconnected again later.
        Returns False in that case.
        """
        client = self.connected_devices.get(address)
        if client is None:
            return True
        ok = True
        try:
            await client.disconnect()
        except Exception as err:
            ok = False
            self.logger.debug("Disconnect failed: %s: %s", type(err).__name__, err)
        # Only if it is still the tracked one: a reconnect may have replaced it.
        if self.connected_devices.get(address) is client:
            self.connected_devices.pop(address, None)
        if not ok and client not in self._undisconnected:
            self._undisconnected.append(client)
        return ok

    async def _retry_failed_disconnects(self) -> bool:
        """Disconnect again the clients whose disconnect failed; True if none is left."""
        for client in list(self._undisconnected):
            if getattr(client, "is_connected", True):
                try:
                    await client.disconnect()
                except Exception as err:
                    self.logger.debug(
                        "Disconnect failed again: %s: %s", type(err).__name__, err
                    )
                    continue
            # The list is shared with a closed adapter that may still retry.
            if client in self._undisconnected:
                self._undisconnected.remove(client)
        return not self._undisconnected

    async def disconnect_device(self, address: str) -> bool:
        """Disconnect from device; False if a client could not be disconnected."""
        await self._disconnect_client(address)
        clean = await self._retry_failed_disconnects()
        if not clean:
            self.logger.warning("Error during disconnect")
            self._schedule_leftover_disconnects()
        self._set_status(ConnectionStatus.DISCONNECTED)
        return clean

    def _schedule_leftover_disconnects(self) -> None:
        """Once closed, keep trying for a while to disconnect what is left.

        While the entry is loaded the next connect retries a failed disconnect.
        After the unload nothing would, and a client left connected would keep
        the fountain's only connection, also from the entry's next setup.
        """
        if not self._closed or not self._undisconnected:
            return
        if self._leftover_task and not self._leftover_task.done():
            return
        self._leftover_task = self.hass.async_create_background_task(
            self._disconnect_leftovers(), name=f"petkit_ble disconnect {self.address}"
        )

    async def _disconnect_leftovers(self) -> None:
        """Retry the failed disconnects a few times, then say so and stop."""
        for delay in LEFTOVER_DISCONNECT_DELAYS:
            await asyncio.sleep(delay)
            if await self._retry_failed_disconnects():
                return
        # Still owned: it stays in hass.data, and the next setup of this
        # address tries again before it connects.
        self.logger.warning(
            "Could not disconnect from %s after unloading; the next setup tries "
            "again. If it cannot be reached then, restart the Bluetooth adapter "
            "or Home Assistant",
            self.address,
        )

    # ── Read / Write ───────────────────────────────────────────────

    async def write_characteristic(self, address: str, characteristic_uuid: str, data: bytes) -> bool:
        """Write a GATT characteristic. Triggers reconnection on failure."""
        client = self.connected_devices.get(address)
        if not client:
            self.logger.debug("Device not connected for write, requesting reconnect")
            self._request_reconnect(address)
            return False

        if hasattr(client, 'is_connected') and not client.is_connected:
            self.logger.warning("Client stale, requesting reconnect")
            await self._disconnect_client(address)
            self._set_status(ConnectionStatus.RECONNECTING)
            self._request_reconnect(address)
            return False

        try:
            # Bound the write — a vanished-but-"connected" device can otherwise
            # hang write_gatt_char forever, stalling the consumer and the whole
            # poll loop until an HA restart.
            await asyncio.wait_for(
                client.write_gatt_char(characteristic_uuid, data),
                timeout=10.0,
            )
            self._touch()
            return True
        except (Exception, asyncio.TimeoutError) as err:
            self.logger.warning(f"Write failed: {err}")
            # Physically disconnect the dead client — popping alone leaves it
            # holding the device's single BLE connection slot as an untracked
            # ghost, which blocks every future reconnect until an HA restart.
            await self._disconnect_client(address)
            self._set_status(ConnectionStatus.RECONNECTING)
            self._request_reconnect(address)
            return False

    # ── Notifications ──────────────────────────────────────────────

    async def start_notifications(self, address: str, characteristic_uuid: str) -> bool:
        """Start GATT notifications on the fountain's link.

        A link without them delivers nothing, so the outcome settles the
        connection attempt, on every path that connects (the reconnect loop
        and the coordinator's initialization): success ends the hold-off, and
        failure counts as a failed attempt toward it.
        """
        if await self._subscribe(address, characteristic_uuid):
            self._failed_connects = 0
            self._hold_off_until = 0.0
            return True
        self._note_failed_connect()
        return False

    async def _subscribe(self, address: str, characteristic_uuid: str) -> bool:
        """Start GATT notifications, retrying while BlueZ resolves the GATT tree.

        Right after a reconnect the device's characteristics may not be resolved
        yet, which surfaces as 'UnknownObject' / 'Unlikely Error'. Those are
        transient — a short wait and retry usually succeeds. Returns False only
        if it genuinely can't subscribe, so the caller can tear the link down.
        """
        client = self.connected_devices.get(address)
        if not client:
            self.logger.error(f"Device {address} not connected")
            return False

        for attempt in range(4):
            if hasattr(client, "is_connected") and not client.is_connected:
                self.logger.debug("Client disconnected before notifications could start")
                return False

            try:
                await client.start_notify(characteristic_uuid, self._on_notification)
                self.logger.info(f"Notifications started ({characteristic_uuid})")
                return True
            except Exception as err:
                msg = str(err)

                if "NotPermitted" in msg or "acquired" in msg.lower():
                    # BlueZ still holds a stale subscription — clear it and retry.
                    self.logger.warning("Notifications still acquired, clearing and retrying...")
                    try:
                        await client.stop_notify(characteristic_uuid)
                    except Exception:
                        pass
                    await asyncio.sleep(0.3)
                    continue

                if any(s in msg for s in ("UnknownObject", "Unlikely", "UNLIKELY")) \
                        or "not connected" in msg.lower():
                    # GATT services not resolved yet — wait briefly and retry.
                    self.logger.debug(f"GATT not ready (attempt {attempt + 1}/4): {err}")
                    await asyncio.sleep(0.5)
                    continue

                self.logger.error(f"Error starting notifications: {err}")
                return False

        self.logger.warning("Could not start notifications after retries")
        return False

    async def stop_notifications(self, address: str, characteristic_uuid: str) -> bool:
        """Stop GATT notifications."""
        client = self.connected_devices.get(address)
        if not client:
            return False
        try:
            # Bounded: the caller disconnects next, and a link that hangs here
            # would otherwise never be disconnected.
            await asyncio.wait_for(
                client.stop_notify(characteristic_uuid), STOP_NOTIFY_TIMEOUT
            )
            return True
        except TimeoutError:
            self.logger.debug("Stopping notifications timed out")
            return False
        except Exception as err:
            self.logger.error(f"Error stopping notifications: {err}")
            return False

    async def _on_notification(self, sender, data):
        """Handle incoming BLE notification."""
        self._touch()
        # CMD 213 (0xD5) replies carry the device id the auth secret is
        # derived from; never log their raw bytes.
        if data and len(data) > 3 and data[3] == 0xD5:
            shown = f"<CMD 213, {len(data)} bytes redacted>"
        else:
            shown = data.hex() if data else "None"
        self.logger.debug(f"📨 Notification from {sender}: {shown}")
        if not self.event_handler:
            return
        # Only a well-formed frame proves the device is alive; the handler
        # returns None for empty or malformed notifications, which must not
        # postpone the liveness reconnect. A handler error happens after the
        # frame was validated, so it still counts as a sign of life.
        try:
            parsed = await self.event_handler.handle_notification(sender, data)
        except Exception as err:
            self.logger.error(f"Error processing notification: {err}")
            parsed = True
        if parsed is not None:
            self._last_notification = time.monotonic()

    # ── Message queue ──────────────────────────────────────────────

    async def message_producer(self, message: bytes) -> None:
        """Add message to the write queue.

        Non-blocking: if the queue is full the consumer is stuck on a dead
        connection, so dropping the message is correct — blocking here would
        freeze the poll loop (and anything else awaiting a command).
        """
        try:
            self.queue.put_nowait(message)
        except asyncio.QueueFull:
            self.logger.warning("Write queue full — dropping command (device unresponsive?)")

    async def message_consumer(self, address: str, characteristic_uuid: str) -> None:
        """Consume messages from the queue and write them to the device."""
        while True:
            try:
                if not self.connected_devices.get(address):
                    await self.ensure_connected(address)
                    await asyncio.sleep(0.1)
                    continue

                message = await self.queue.get()
                await self.write_characteristic(address, characteristic_uuid, message)
                self.queue.task_done()

            except asyncio.CancelledError:
                break
            except Exception as err:
                self.logger.error(f"Message consumer error: {err}")
                await asyncio.sleep(1)

    # ── Reconnection (single entry point) ──────────────────────────

    def _request_reconnect(self, address: str) -> None:
        """Start a tracked background reconnect, unless the adapter is closed.

        One at a time: while one is pending, further requests are covered by it.
        """
        if self._closed or any(not task.done() for task in self._background_tasks):
            return
        task = self.hass.async_create_background_task(
            self.ensure_connected(address), name=f"petkit_ble reconnect {address}"
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def async_cancel_reconnects(self) -> None:
        """Cancel the background reconnects started from the write path."""
        current = asyncio.current_task()
        tasks = [
            task
            for task in self._background_tasks
            if task is not current and not task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def async_close(self) -> None:
        """Stop reconnecting for good; called when the config entry unloads."""
        self._closed = True
        await self.async_cancel_reconnects()
        if not await self._retry_failed_disconnects():
            self._schedule_leftover_disconnects()

    async def force_reconnect(self, address: str) -> bool:
        """Tear down a stale-but-'connected' client and reconnect from scratch.

        Used when the device stops responding (e.g. unplugged) but the BLE stack
        still reports the client as connected, so the normal write-failure path
        never fires. Dropping the client makes ensure_connected actually run the
        reconnection loop again (and the attempt counter starts climbing).
        """
        self.logger.warning(f"💀 {address} unresponsive — forcing reconnect")
        await self._disconnect_client(address)
        self._set_status(ConnectionStatus.RECONNECTING)
        return await self.ensure_connected(address)

    async def ensure_connected(self, address: str) -> bool:
        """Single entry point for reconnection. Uses a lock to prevent parallel attempts."""
        if self.connected_devices.get(address):
            return True
        if self._closed:
            return False

        if self._reconnect_lock.locked():
            # Another reconnection is already running — wait for it
            async with self._reconnect_lock:
                return bool(self.connected_devices.get(address))

        async with self._reconnect_lock:
            return await self._reconnection_loop(address)

    async def _reconnection_loop(self, address: str) -> bool:
        """Attempt reconnection with progressive delays and periodic BLE reset."""
        while not self._closed and not self.connected_devices.get(address):
            if self._connection_attempts % 5 == 0 or self._connection_attempts < 3:
                self.logger.info(f"🔁 Reconnection attempt #{self._connection_attempts + 1}")

            # Every RESET_EVERY attempts, reset the BLE handles and re-scan to
            # recover from a corrupted BlueZ state. The attempt that follows
            # runs right after it: a `continue` here would leave the counter
            # on the multiple and reset forever without connecting again.
            if (
                self._connection_attempts > 0
                and self._connection_attempts % RESET_EVERY == 0
                and self._connection_attempts != self._last_reset_at
            ):
                self._last_reset_at = self._connection_attempts
                self.logger.warning(
                    "%s failed attempts, resetting the Bluetooth connection",
                    self._connection_attempts,
                )
                await self._reset_ble_stack(address)
                await asyncio.sleep(10)  # Give BlueZ time to recover
                if self._closed:
                    break

            notify_failed = False
            if await self.connect_device(address):
                # A connection without working notifications is useless (no data
                # flows), so only count it as success if the subscribe works too.
                from .PetkitW5BLEMQTT.constants import Constants
                if await self.start_notifications(address, Constants.READ_UUID):
                    self.logger.info("📡 Notifications restarted")
                    return True

                # Connected but couldn't subscribe — tear it down and retry from
                # scratch instead of declaring a false success.
                self.logger.warning("Reconnected but notifications failed; tearing down to retry")
                await self._disconnect_client(address)
                self._connection_attempts += 1
                notify_failed = True

            delay = self._retry_delay()
            if notify_failed:
                delay = max(delay, NOTIFY_FAILURE_DELAY)
            # An attempt before the hold-off ends is skipped, so wait for its
            # end, but wake every HOLD_OFF_POLL seconds to record advertisements
            # and retry a failed disconnect.
            hold_off = self.hold_off_remaining()
            if hold_off > delay:
                delay = min(hold_off, max(delay, HOLD_OFF_POLL))
            if self._connection_attempts % 10 == 0:
                self.logger.debug(f"Next retry in {delay:.1f}s (attempt #{self._connection_attempts})")
            await asyncio.sleep(delay)

        return bool(self.connected_devices.get(address))

    async def _reset_ble_stack(self, address: str) -> None:
        """Full BLE stack reset — disconnect, discard client, re-discover device."""
        try:
            # Force disconnect stale client
            await self._disconnect_client(address)

            # Discard cached BLE device references, the kept one included,
            # so the next attempt uses a handle HA gives after the reset.
            self._ble_device = None
            self._last_ble_device = None

            # Re-scan to get a fresh BLE device handle from HA's bluetooth stack
            self.logger.info("🔍 Re-scanning for device...")
            await self.scan()

        except Exception as err:
            self.logger.warning(f"BLE stack reset error: {err}")

    def _retry_delay(self) -> float:
        """Progressive retry delay: fast at first, then backs off."""
        n = self._connection_attempts
        if n < 5:
            return 0.1
        if n < 10:
            return 0.5
        if n < 20:
            return 1.0
        if n < 50:
            return min(5.0, 1.0 + (n - 20) * 0.5)
        # After 50+ attempts, slow down significantly to avoid hammering
        return 15.0

    # ── Internal helpers ───────────────────────────────────────────

    def _set_status(self, status: ConnectionStatus, error: str | None = None):
        """Update connection status, log only on change."""
        old = self._connection_status
        self._connection_status = status
        if error:
            self._connection_error = error
        if old != status:
            self.logger.info(f"Connection status: {old.value} → {status.value}")

    def _touch(self):
        """Update last-seen timestamp."""
        self._last_seen = dt_util.now().isoformat()

