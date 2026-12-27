from .utils import Utils

class Commands:
    def __init__(self, ble_manager, device, logger):
        self.ble_manager = ble_manager
        self.device = device
        self.logger = logger  # Use the centralized logger
        self.sequence = 0
        
    def increment_sequence(self):
        self.sequence += 1
        
        # If sequence is too large, we'll reset
        if self.sequence > 255:
            self.sequence = 0
    
    def init_device_data(self):
        connection = self.ble_manager.connectiondata[self.device.mac]
        connectiondata = connection.details
        self.device.status = {"rssi": connectiondata['props']['RSSI']}
        
        service_data = connectiondata['props']['ServiceData']
        # Advertisement data is untrusted: a short one must not fail every
        # initialization attempt.
        device_integer_identifier = Utils.model_byte(service_data)

        self.logger.debug(
            "Received ServiceData %s, model byte %s",
            [Utils.bytes_to_unsigned_integers(value) for value in service_data.values()],
            device_integer_identifier,
        )

        if device_integer_identifier is None and self.device.device_type:
            # A model identified on an earlier connection stands: incomplete
            # data must not turn a CTW3 into an unknown model, which would be
            # parsed with the W4/W5 layout.
            return

        device_properties = Utils.get_device_properties(
            device_integer_identifier, getattr(connection, "name", None)
        )

        self.device.name = device_properties['name']
        self.device.name_readable = device_properties['name'].replace("_", " ") # Replace _ with space
        self.device.alias = device_properties['alias']
        self.device.product_name = device_properties['product_name']
        self.device.device_type = device_properties['device_type']
        self.device.type_code = device_properties['type_code']
    
    async def get_battery(self):
        cmd = 66                            # Command for getting device details
        type = 1                            # Sending 1
        seq = self.sequence                 # Example sequence number       
        data = [0, 0]                       # Placeholders
        
        bytes = Utils.build_command(seq, cmd, type, data)
        await self.ble_manager.message_producer(bytes)
        
        self.increment_sequence()
        
        self.logger.debug("Queued command: %s", cmd)
        return

    async def init_device(self):
        cmd = 73                            # Command for getting device details
        type = 1                            # Sending 1
        seq = self.sequence                 # Example sequence number       

        # In case you initialize the device using this class
        # the device_id will be erased after CMD 73
        # there seems to be somekind of validation of device_id vs secret
        # Should you want to control the device through 
        # the Petkit app, of some strange reason you will need to power cycle the device

        # Reverse the device_id_bytes array
        # replace the last two zeroes with 13 37 
        # and pad the array with zeroes to use as secret
        self.secret = Utils.pad_array(Utils.replace_last_two_if_zero(Utils.reverse_unsigned_array(self.device.device_id_bytes)), 8)
        
        # Pad the device_id_bytes with zeroes
        device_id = Utils.pad_array(self.device.device_id_bytes, 8)
        
        data = [0, 0] + device_id + self.secret    # Placeholders
        
        bytes = Utils.build_command(seq, cmd, type, data)
        await self.ble_manager.message_producer(bytes)
        
        self.increment_sequence()
        
        self.logger.debug("Queued command: %s", cmd)
        return

    async def set_datetime(self):
        cmd = 84                            # Command for getting device details
        type = 1                            # Sending 1
        seq = self.sequence                 # Example sequence number       
        data = Utils.time_in_bytes()        # Datetime data
        
        bytes = Utils.build_command(seq, cmd, type, data)
        await self.ble_manager.message_producer(bytes)
        
        self.increment_sequence()
        
        self.logger.debug("Queued command: %s", cmd)
        return

    async def get_device_info(self):
        cmd = 200                           # Command for getting device details
        type = 1                            # Type is 1 for sending - 2 for receiving
        seq = self.sequence                 # Example sequence number
        data = [] 
        
        bytes = Utils.build_command(seq, cmd, type, data)
        await self.ble_manager.message_producer(bytes)
        
        self.increment_sequence()
        
        self.logger.debug("Queued command: %s", cmd)
        return
        
    async def get_device_state(self):
        cmd = 210                           # Command for getting device details
        type = 1                            # Type is 1 for sending - 2 for receiving
        seq = self.sequence                 # Example sequence number
        data = [0, 0] 
        
        bytes = Utils.build_command(seq, cmd, type, data)
        await self.ble_manager.message_producer(bytes)
        
        self.increment_sequence()
        
        self.logger.debug("Queued command: %s", cmd)
        return
        
    async def get_device_config(self):
        cmd = 211                           # Command for getting device details
        type = 1                            # Type is 1 for sending - 2 for receiving
        seq = self.sequence                 # Example sequence number
        data = [0, 0] 
        
        bytes = Utils.build_command(seq, cmd, type, data)
        await self.ble_manager.message_producer(bytes)
        
        self.increment_sequence()
        
        self.logger.debug("Queued command: %s", cmd)
        return

    async def get_device_details(self, force: bool = False):
    
        # force=True re-asks even with a cached id, e.g. to recover the serial
        if self.device.device_id and not force:
            return
        
        cmd = 213                           # Command for getting device details
        type = 1                            # Type is 1 for sending - 2 for receiving
        seq = self.sequence                 # Example sequence number
        data = [0, 0]                       # No additional data for this command
        
        bytes = Utils.build_command(seq, cmd, type, data)
        await self.ble_manager.message_producer(bytes)
        
        self.increment_sequence()
        
        self.logger.debug("Queued command: %s", cmd)
        return
    
    async def set_device_mode(self, state, mode, suspend=None):
        cmd = 220                           # Command for getting device details
        type = 1                            # Type is 1 for sending - 2 for receiving
        seq = self.sequence                 # Example sequence number
        # State 1 for on, 0 for off - Mode 1 for normal, 2 for smart.
        # The CTW3 takes [power, suspend, mode]: suspend 1 runs the pump, 0 pauses it.
        data = [state, mode] if suspend is None else [state, suspend, mode]
        
        bytes = Utils.build_command(seq, cmd, type, data)
        await self.ble_manager.message_producer(bytes)
        
        self.increment_sequence()
        
        self.logger.debug("Queued command: %s", cmd)
        return

    #async def set_device_config(self, smart_time_on, smart_time_off, led_switch, led_brightness, led_light_time_on_1, led_light_time_on_2, led_light_time_off_1, led_light_time_off_2, do_not_disturb_switch, do_not_disturb_time_start_1, do_not_disturb_time_start_2, do_not_disturb_time_end_1, do_not_disturb_time_end_2, is_locked):
    async def set_device_config(self, data):
        cmd = 221                           # Command for getting device details
        type = 1                            # Type is 1 for sending - 2 for receiving
        seq = self.sequence                 # Example sequence number       
        #data = [smart_time_on, smart_time_off, led_switch, led_brightness, led_light_time_on_1, led_light_time_on_2, led_light_time_off_1, led_light_time_off_2, do_not_disturb_switch, do_not_disturb_time_start_1, do_not_disturb_time_start_2, do_not_disturb_time_end_1, do_not_disturb_time_end_2, is_locked]                # State 1 for on, 0 for off - Mode 1 for normal, 2 for smart
        
        bytes = Utils.build_command(seq, cmd, type, data)
        await self.ble_manager.message_producer(bytes)
        
        self.increment_sequence()
        
        self.logger.debug("Queued command: %s", cmd)
        return

    async def set_reset_filter(self):
        cmd = 222                           # Command for getting device details
        type = 1                            # Type is 1 for sending - 2 for receiving
        seq = self.sequence                 # Example sequence number
        data = [0]                          # 0 resets it

        bytes = Utils.build_command(seq, cmd, type, data)
        await self.ble_manager.message_producer(bytes)

        self.increment_sequence()

        self.logger.debug("Queued command: %s", cmd)
        return

        
    async def get_device_update(self):
        cmd = 230                           # Command for getting device details
        type = 2                            # Type is 1 for sending - 2 for receiving
        seq = self.sequence                 # Example sequence number
        data = [1]                      # No additional data for this command
        
        bytes = Utils.build_command(seq, cmd, type, data)
        await self.ble_manager.message_producer(bytes)
        
        self.increment_sequence()
        
        self.logger.debug("Queued command: %s", cmd)
        return
