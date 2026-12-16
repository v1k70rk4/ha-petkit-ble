
class Device:
    def __init__(self, address):
        self.device_initialized = 0
        # True once the device has answered CMD 211, so a config write never
        # sends defaults in place of the real settings.
        self.config_received = False
        # Whether the W4/W5 config (CMD 211) carries the child lock byte. Older
        # firmware leaves it out; the config write then leaves it out too.
        self.child_lock_supported = False
        # True once a status frame (CMD 210 or 230) has arrived on the current
        # connection. A power or mode write (CMD 220) sends both values, so it
        # waits for the real ones instead of the initial zeros.
        self.status_received = False
        self.device_id = 0
        self.device_id_bytes = []
        self.serial = "Uninitialized"
        self.mac = address
        self.mac_readable = address.replace(":", "") # Replace : with nothing
        self.name = "Uninitialized"
        self.name_readable = "Uninitialized"
        self.product_name = "Uninitialized"
        self.alias = "Uninitialized"
        self.firmware = 0
        self.device_type = 0
        self.type_code = 0
        self.rssi = 0
        # Connection tracking (set by the Bluetooth adapter)
        self._ble_manager = None
        self._mac_readable = self.mac_readable
        self._name_readable = self.name_readable
        self._voltage = None
        self._battery = None
        self._low_battery = None
        self._battery_working_time = 0
        self._battery_sleep_time = 0
        # CTW3 only: the last two bytes of its config. None until reported;
        # a config write resends them, so it waits for them.
        self._smart_inductive_switch = None
        self._battery_inductive_switch = None
        self._battery_time_on = 0
        self._battery_time_off = 0
        self._energy_consumed = None
        self._filter_time_left = None
        self._rssi = self.rssi
        self._supply_voltage = 0
        self._battery_voltage = 0
        self._battery_percentage = 0
        self._power_status = 0
        self._suspend_status = None
        self._module_status = 0
        self._mode = 0
        self._detect_status = None
        self._electric_status = None
        self._dnd_state = 0
        self._warning_breakdown = None
        self._warning_water_missing = None
        self._warning_filter = None
        # None until the device reports them, so the sensors stay unknown.
        self._pump_runtime = None
        self._pump_runtime_today = None
        self._pump_runtime_readable = 0
        self._pump_runtime_today_readable = 0
        self._purified_water = None
        self._purified_water_today = None
        self._filter_percentage = None
        self._running_status = None
        self._smart_time_on = 0
        self._smart_time_off = 0
        self._led_switch = 0
        self._led_brightness = 0
        self._led_light_time_on = 0
        self._led_light_time_on_readable = "Uninitialized"
        self._led_light_time_off = 0
        self._led_light_time_off_readable = "Uninitialized"
        self._do_not_disturb_switch = 0
        self._do_not_disturb_time_on = 0
        self._do_not_disturb_time_on_readable = "Uninitialized"
        self._do_not_disturb_time_off = 0
        self._do_not_disturb_time_off_readable = "Uninitialized"
        self._is_locked = 0
        self._led_on_byte1 = 0
        self._led_on_byte2 = 0
        self._led_off_byte1 = 0
        self._led_off_byte2 = 0
        self._dnd_on_byte1 = 0
        self._dnd_on_byte2 = 0
        self._dnd_off_byte1 = 0
        self._dnd_off_byte2 = 0

    @property
    def status(self):
        status_dict = {
            "battery": self._battery,
            "battery_percentage": self._battery_percentage,
            "battery_voltage": self._battery_voltage,
            "detect_status": self._detect_status,
            "dnd_state": self._dnd_state,
            "do_not_disturb_switch": self._do_not_disturb_switch,
            "do_not_disturb_time_off": self._do_not_disturb_time_off,
            "do_not_disturb_time_off_readable": self._do_not_disturb_time_off_readable,
            "do_not_disturb_time_on": self._do_not_disturb_time_on,
            "do_not_disturb_time_on_readable": self._do_not_disturb_time_on_readable,
            "electric_status": self._electric_status,
            "energy_consumed": self._energy_consumed,
            "filter_percentage": self._filter_percentage,
            "filter_time_left": self._filter_time_left,
            "is_locked": self._is_locked,
            "led_brightness": self._led_brightness,
            "led_light_time_off": self._led_light_time_off,
            "led_light_time_off_readable": self._led_light_time_off_readable,
            "led_light_time_on": self._led_light_time_on,
            "led_light_time_on_readable": self._led_light_time_on_readable,
            "led_switch": self._led_switch,
            "low_battery": self._low_battery,
            "mac_readable": self._mac_readable,
            "mode": self._mode,
            "name_readable": self._name_readable,
            "power_status": self._power_status,
            "pump_runtime": self._pump_runtime,
            "pump_runtime_today": self._pump_runtime_today,
            "pump_runtime_readable": self._pump_runtime_readable,
            "pump_runtime_today_readable": self._pump_runtime_today_readable,
            "purified_water": self._purified_water,
            "purified_water_today": self._purified_water_today,
            "rssi": self._rssi,
            "running_status": self._running_status,
            "smart_time_off": self._smart_time_off,
            "smart_time_on": self._smart_time_on,
            "supply_voltage": self._supply_voltage,
            "suspend_status": self._suspend_status,
            "voltage": self._voltage,
            "warning_breakdown": self._warning_breakdown,
            "warning_filter": self._warning_filter,
            "warning_water_missing": self._warning_water_missing,
        }
        
        # Add connection status if BLE manager is available
        if self._ble_manager:
            status_dict.update({
                "connection_status": self._ble_manager.connection_status,
                "last_seen": self._ble_manager.last_seen,
                "connection_attempts": self._ble_manager.connection_attempts,
                "connection_error": self._ble_manager.connection_error,
            })
        
        return status_dict
                
    @property
    def config(self):
        return {
            "smart_time_on": self._smart_time_on, 
            "smart_time_off": self._smart_time_off, 
            "led_switch": self._led_switch, 
            "led_brightness": self._led_brightness,
            "led_on_byte1": self._led_on_byte1, 
            "led_on_byte2": self._led_on_byte2,
            "led_off_byte1": self._led_off_byte1,
            "led_off_byte2": self._led_off_byte2,
            "do_not_disturb_switch": self._do_not_disturb_switch,                
            "dnd_on_byte1": self._dnd_on_byte1,
            "dnd_on_byte2": self._dnd_on_byte2,
            "dnd_off_byte1": self._dnd_off_byte1,
            "dnd_off_byte2": self._dnd_off_byte2,
            "is_locked": self._is_locked,
            # CTW3 only
            "battery_working_time": self._battery_working_time,
            "battery_sleep_time": self._battery_sleep_time,
            "smart_inductive_switch": self._smart_inductive_switch,
            "battery_inductive_switch": self._battery_inductive_switch,
        }
        
    @property
    def info(self):
        return {
            "firmware": self.firmware,
            "serial": self.serial,
            "device_id": self.device_id,
            "device_id_bytes": self.device_id_bytes,
            "name": self.name,
            "name_readable": self.name_readable,
            "product_name": self.product_name,
            "device_type": self.device_type,
            "type_code": self.type_code,
            "mac": self.mac,
            "mac_readable": self.mac_readable
        }

    @status.setter
    def status(self, status_dict):
        for key, value in status_dict.items():
            attribute_name = f'_{key}'
            if hasattr(self, attribute_name):
                setattr(self, attribute_name, value)
            else:
                raise KeyError(f"Invalid device.status key: {key}")

    @config.setter
    def config(self, config_dict):
        for key, value in config_dict.items():
            attribute_name = f'_{key}'
            if hasattr(self, attribute_name):
                setattr(self, attribute_name, value)
            else:
                raise KeyError(f"Invalid device.config key: {key}")

    @info.setter
    def info(self, info_dict):
        for key, value in info_dict.items():
            # Map info keys directly to device attributes (no underscore prefix)
            if hasattr(self, key):
                setattr(self, key, value)
            else:
                raise KeyError(f"Invalid device.info key: {key}")

    def set_ble_manager(self, ble_manager):
        """Set the BLE manager reference for connection status access."""
        self._ble_manager = ble_manager