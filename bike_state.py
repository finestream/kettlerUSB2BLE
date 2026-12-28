"""
BikeState - Manages the state of the Kettler bike trainer
Handles modes (ERG/SIM), the virtual drivetrain, target power and physics
"""

import logging
import threading
from pyee.base import EventEmitter

import drivetrain
from drivetrain import Drivetrain, Profile

logger = logging.getLogger(__name__)

# One built-in profile so BikeState works without a config file.
DEFAULT_PROFILE = Profile('Default 1x', [42], [11, 12, 13, 14, 15, 17, 19, 21, 24, 28],
                          2105, start_gear=5)


class BikeState(EventEmitter):
    """
    Manages bike trainer state and calculations
    Supports ERG mode (fixed power) and SIM mode (gear ratio + road load)
    """

    def __init__(self, profiles=None, active=None, rider_mass_kg=drivetrain.DEFAULT_RIDER_MASS_KG):
        super().__init__()
        logger.info('[BikeState] Starting')
        self._lock = threading.RLock()

        # Current sensor data from bike
        self.data = None

        # External conditions for simulation mode
        self.external = None

        # Mode: 'ERG' (fixed power) or 'SIM' (physics simulation)
        self.mode = 'ERG'

        # Target power in watts (ERG mode)
        self.target_power = None

        self.rider_mass_kg = rider_mass_kg
        self.profiles = profiles or {DEFAULT_PROFILE.name: DEFAULT_PROFILE}
        self.drivetrain = Drivetrain(self.profiles[active or next(iter(self.profiles))])
        self._last_vspeed = None

    @property
    def gear(self):
        return self.drivetrain.gear

    def get_profile(self):
        return self.drivetrain.profile

    def restart(self):
        """Reset the trainer to initial state"""
        self.mode = 'ERG'
        self.emit('mode', self.mode)
        self.data = None

    def set_control(self):
        """Called when BLE client takes control"""
        pass

    def set_data(self, data):
        """
        Update current bike data from USB serial

        Args:
            data: Dict with speed, power, rpm, hr, targetPower, etc.
        """
        with self._lock:
            self.data = data

            # Initialize target_power from bike data on first reception
            if self.target_power is None and 'targetPower' in data:
                self.target_power = data['targetPower']
                logger.info(f'[BikeState] Initialized targetPower from bike: {self.target_power}')
                self.emit('targetPower', self.target_power)

            # Trigger calculations (a reading is not a deliberate change)
            self.compute(urgent=False)

    # -- drivetrain
    def shift(self, direction, kind='short'):
        """Shift the virtual drivetrain; takes effect at once."""
        with self._lock:
            if self.drivetrain.shift(direction, kind):
                logger.info(f'[BikeState] shift {direction}/{kind}: {self.drivetrain.info()}')
                self._emit_drivetrain()
                self.compute(urgent=True)

    def set_profile(self, name):
        """Switch the bike profile; the gear returns to its start gear."""
        with self._lock:
            if name not in self.profiles:
                logger.warning(f'[BikeState] Unknown profile {name!r}')
                return False
            self.drivetrain = Drivetrain(self.profiles[name])
            logger.info(f'[BikeState] profile {name}: {self.drivetrain.info()}')
            self._emit_drivetrain()
            self.compute(urgent=True)
            return True

    def drivetrain_info(self):
        with self._lock:
            info = self.drivetrain.info()
            info['profiles'] = list(self.profiles)
            info['vspeed'] = self._last_vspeed
            return info

    def _emit_drivetrain(self):
        self.emit('gear', self.drivetrain.gear)
        self.emit('drivetrain', self.drivetrain_info())

    def set_target_power(self, power):
        """
        Set target power in ERG mode

        Args:
            power: Power in watts
        """
        self.mode = 'ERG'
        self.emit('mode', self.mode)
        self.target_power = int(power)
        self.emit('targetPower', self.target_power)
        self.emit('simpower', self.target_power, True)

    def add_power(self, increment):
        """
        Adjust target power by increment

        Args:
            increment: Power change in watts (can be negative)
        """
        if self.target_power is None:
            self.target_power = 100

        self.target_power += increment
        # Clamp between 0 and 1000W
        self.target_power = max(0, min(1000, self.target_power))
        self.emit('targetPower', self.target_power)
        self.emit('simpower', self.target_power, True)

    def set_external_condition(self, windspeed, grade, crr, cw):
        """
        Set external conditions for SIM mode

        Args:
            windspeed: Wind speed in m/s (positive = headwind)
            grade: Grade in percent
            crr: Rolling resistance coefficient
            cw: Wind resistance coefficient (kg/m)
        """
        with self._lock:
            self.mode = 'SIM'
            self.emit('mode', self.mode)

            self.external = {
                'windspeed': windspeed,
                'grade': grade,
                'crr': crr,
                'cw': cw
            }

            self.emit('windspeed', round(windspeed * 3.6, 1))
            self.emit('grade', round(grade, 1))
            self.compute(urgent=True)

    def compute(self, urgent=False):
        """
        Virtual speed from cadence and gear ratio (any mode), and in SIM mode
        the road-load power for it. Called on every USB reading and at once
        on every shift or new simulation parameter.

        urgent is True for a deliberate change (shift, profile, simulation
        parameters): the power is then sent to the trainer at once. A reading
        is not urgent; the trainer answers every PW with a status line, so
        waking on readings could loop.
        """
        with self._lock:
            if self.data is None:
                return

            rpm = self.data.get('rpm') or 0
            speed = self.drivetrain.speed(rpm)
            vspeed = round(speed * 3.6, 1)
            if vspeed != self._last_vspeed:
                self._last_vspeed = vspeed
                self.emit('vspeed', vspeed)

            # ERG: the app's power stands; gear state is only kept and shown
            if self.mode == 'ERG' or self.external is None:
                return

            ext = self.external
            power = drivetrain.road_load_power(speed, ext['grade'], ext['crr'], ext['cw'],
                                               ext['windspeed'],
                                               self.rider_mass_kg + self.drivetrain.profile.bike_mass_kg)
            simpower = int(round(drivetrain.clamp_power(power)))

            logger.debug(f'[BikeState] SIM - rpm: {rpm}, v: {vspeed}km/h, '
                         f'gear: {self.drivetrain.gear}, power: {simpower}')

            self.emit('simpower', simpower, urgent)
