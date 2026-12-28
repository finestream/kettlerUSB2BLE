"""
KettlerUSB - Serial communication with Kettler bike trainer
Handles USB serial protocol, auto-reconnect, and data parsing
"""

import glob
import time
import logging
import threading
from pyee.base import EventEmitter
import serial

logger = logging.getLogger(__name__)

EOL = '\r\n'
AUTO_PORT = 'auto'
BY_ID_GLOB = '/dev/serial/by-id/usb-FTDI_*'
TTY_GLOB = '/dev/ttyUSB*'
DEBUG = True

# Poll cycle: one command (PW if a power is waiting, else ST) every 2 s.
POLL_INTERVAL = 2.0
# Fixed minimum distance between two commands to the trainer. An urgent power
# (a shift etc.) is sent as soon as this has passed; changes within it merge.
MIN_COMMAND_GAP = 0.5


def resolve_port(configured=AUTO_PORT):
    """Return the serial port path to open, or None if no adapter is present.

    A configured path other than 'auto' is returned unchanged. 'auto' looks at
    the system again on every call: the FTDI by-id link first, else the first
    /dev/ttyUSB*.
    """
    if configured and configured != AUTO_PORT:
        return configured
    by_id = sorted(glob.glob(BY_ID_GLOB))
    if by_id:
        return by_id[0]
    tty = sorted(glob.glob(TTY_GLOB))
    return tty[0] if tty else None


class KettlerUSB(EventEmitter):
    """
    Manages serial communication with Kettler bike via USB
    """
    
    def __init__(self, port_name=AUTO_PORT):
        super().__init__()
        logger.info('[KettlerUSB] Constructor')

        self.port_name = port_name or AUTO_PORT
        self.port = None
        self.running = False
        self.read_thread = None
        self.poll_thread = None
        
        # Initialization sequence
        self.init_messages = ["VE", "ID", "VE", "KI", "CA", "RS", "CM", "SP1"]
        
        # Power control
        self.write_power = False
        self.power = -1
        self._restoring = False
        self._urgent = False
        self._cond = threading.Condition()
        self._clock = time.monotonic

        # Debug timing
        self.last_time = None
        
    def direct_write(self, data):
        """Write command to serial port. Return True if the write succeeded."""
        if DEBUG:
            logger.info(f'[KettlerUSB] write: {data}')
        try:
            if self.port and self.port.is_open:
                self.port.write((data + EOL).encode('ascii'))
                return True
        except Exception as e:
            logger.error(f'[KettlerUSB] Write error: {e}')
        return False
            
    def read_and_dispatch(self, data):
        """
        Parse incoming serial data and emit events
        
        Args:
            data: String received from serial port
        """
        if not isinstance(data, str):
            logger.error('[KettlerUSB] Strange data type')
            logger.error(data)
            return
            
        if DEBUG:
            if self.last_time is None:
                self.last_time = time.time()
            delta = int((time.time() - self.last_time) * 1000)
            logger.info(f'[KettlerUSB] read [{delta}ms]: {data}')
            self.last_time = time.time()
            
        states = data.split('\t')
        
        # Parse ST response (8 fields)
        # Format: HR\tRPM\tSpeed\tDistance\tPower\tEnergy\tTime\tCurrentPower
        # Example: 101\t047\t074\t002\t025\t0312\t01:12\t025
        if len(states) == 8:
            data_out = {}
            
            # Speed (column 3, in tenths of km/h)
            try:
                speed = int(states[2])
                data_out['speed'] = speed * 0.1
            except (ValueError, IndexError):
                pass
                
            # Current power on brake (column 8)
            try:
                power = int(states[7])
                data_out['power'] = power
            except (ValueError, IndexError):
                pass
                
            # Target power (column 5)
            try:
                target_power = int(states[4])
                data_out['targetPower'] = target_power
            except (ValueError, IndexError):
                pass
                
            # Cadence/RPM (column 2)
            try:
                cadence = int(states[1])
                data_out['cadence'] = cadence
                data_out['rpm'] = cadence
            except (ValueError, IndexError):
                pass
                
            # Heart rate (column 1)
            try:
                hr = int(states[0])
                data_out['hr'] = hr
            except (ValueError, IndexError):
                pass
                
            if data_out:
                self.emit('data', data_out)
                
        # Parse key press response (4 fields)
        elif len(states) == 4:
            try:
                key = int(states[3])
                self.emit('key', key)
            except (ValueError, IndexError):
                pass
        else:
            if DEBUG:
                logger.info('[KettlerUSB] Unrecognized packet')
                
    def open(self):
        """Open serial port and start communication"""
        logger.info('[KettlerUSB] Opening port')
        self.emit('connecting')
        self.running = True
        
        # Start connection thread
        self.read_thread = threading.Thread(target=self._connection_loop, daemon=True)
        self.read_thread.start()
        
    def _connection_loop(self):
        """Main connection loop with auto-reconnect"""
        while self.running:
            try:
                self._internal_open()
            except Exception as e:
                logger.error(f'[KettlerUSB] Connection error: {e}')
                time.sleep(10)
                
    def _internal_open(self):
        """Try to open serial port"""
        try:
            path = resolve_port(self.port_name)
            if path is None:
                raise serial.SerialException(f'no serial adapter found ({self.port_name})')
            logger.info(f'[KettlerUSB] Attempting to open {path}')
            self.port = serial.Serial(
                port=path,
                baudrate=9600,
                timeout=1
            )
            
            logger.info('[KettlerUSB] Port opened')
            self.emit('open')
            
            # Initialize
            self._init()
            time.sleep(0.5)
            
            self.emit('start')
            
            # Start polling after 3 seconds
            time.sleep(3)
            self._start_polling()
            
            # Read loop
            while self.running and self.port and self.port.is_open:
                try:
                    # Blocks up to the port timeout (1s); empty result = timeout
                    raw = self.port.readline()
                    if raw:
                        line = raw.decode('ascii').strip()
                        if line:
                            self.read_and_dispatch(line)
                except Exception as e:
                    logger.error(f'[KettlerUSB] Read error: {e}')
                    break
                    
            logger.info('[KettlerUSB] Connection closed')
            
        except serial.SerialException as e:
            logger.error(f'[KettlerUSB] Port open failed: {e}')
            logger.info('[KettlerUSB] Will retry in 10s')
            time.sleep(10)
        except Exception as e:
            logger.error(f'[KettlerUSB] Unexpected error: {e}')
            time.sleep(10)
        finally:
            # Release the device node fully so a re-enumerated adapter can reuse it
            port, self.port = self.port, None
            self._wake()
            if port is not None:
                try:
                    port.close()
                except Exception as e:
                    logger.error(f'[KettlerUSB] Close error: {e}')

    def _init(self):
        """Send initialization sequence"""
        logger.info('[KettlerUSB] Initializing bike')
        for msg in self.init_messages:
            self.direct_write(msg)
            time.sleep(0.15)
        # RS above cleared the trainer's target power: send the last one again
        with self._cond:
            if self.power >= 0:
                self.write_power = True
                self._restoring = True
            
    def _start_polling(self):
        """Start polling thread for bike state"""
        if self.poll_thread and self.poll_thread.is_alive():
            return
            
        self.poll_thread = threading.Thread(target=self._poll_loop, daemon=True)
        self.poll_thread.start()
        
    def _wait(self, timeout):
        """Sleep up to timeout seconds or until woken. Caller holds _cond."""
        self._cond.wait(timeout)

    def _wake(self):
        with self._cond:
            self._cond.notify_all()

    def _alive(self):
        return self.running and self.port is not None and self.port.is_open

    def _next_command(self, last_sent, next_cycle):
        """Block until a command is due; return 'PWn' or 'ST', or None to end.

        The power is taken and its flag cleared in one step under the lock,
        so a power set during the following write is not lost.
        """
        with self._cond:
            while True:
                if not self._alive():
                    return None
                now = self._clock()
                earliest = last_sent + MIN_COMMAND_GAP if last_sent is not None else now
                wake_at = next_cycle
                if self._urgent and self.write_power:
                    wake_at = min(wake_at, earliest)
                wake_at = max(wake_at, earliest)
                if now >= wake_at:
                    break
                self._wait(wake_at - now)
            if self.write_power:
                self.write_power = False
                self._urgent = False
                return f"PW{self.power}"
            return "ST"

    def _poll_loop(self):
        """Poll the bike every 2 s; send a deliberate power change at once.

        Only this thread writes to the port after the start sequence.
        """
        last_sent = None
        next_cycle = self._clock()
        while self._alive():
            try:
                cmd = self._next_command(last_sent, next_cycle)
                if cmd is None:
                    break
                ok = self.direct_write(cmd)
                last_sent = self._clock()
                next_cycle = last_sent + POLL_INTERVAL
                if cmd.startswith("PW"):
                    with self._cond:
                        if ok:
                            if self._restoring:
                                self._restoring = False
                                logger.info(f'[KettlerUSB] Restored target power {cmd[2:]}')
                        else:
                            self.write_power = True
            except Exception as e:
                logger.error(f'[KettlerUSB] Poll error: {e}')
                break
                
    def restart(self):
        """Restart connection"""
        logger.info('[KettlerUSB] Restarting')
        if self.port and self.port.is_open:
            self.stop()
            self.port.close()
            self.emit('stop')
        time.sleep(1)
        
    def stop(self):
        """Stop communication and close port"""
        logger.info('[KettlerUSB] Stopping')
        self.direct_write("VE")
        self.direct_write("ID")
        self.direct_write("VE")
        
    def set_power(self, power, urgent=False):
        """
        Set target power resistance on bike

        Args:
            power: Target power in watts
            urgent: a deliberate change (shift etc.): send at once instead of
                at the next poll cycle
        """
        p = max(0, int(power))
        with self._cond:
            if p != self.power:
                self.power = p
                self.write_power = True
                if urgent:
                    self._urgent = True
                    self._cond.notify_all()

    def close(self):
        """Close serial port and stop threads"""
        self.running = False
        self._wake()
        if self.port and self.port.is_open:
            self.stop()
            self.port.close()
