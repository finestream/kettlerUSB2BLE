"""
Virtual drivetrain: bike profiles, gear sequences and the road-load physics.

Pure Python, standard library only, no hardware: it runs and is tested on a PC.

Conventions
  * chainrings are sorted small -> big (index 0 = smallest ring);
  * the cassette is sorted big -> small (index 0 = biggest cog = easiest gear);
  * "harder" (the + lever) = bigger ratio = front up / rear to a smaller cog.
"""

import json
import math
import os

try:  # Python 3.11+ (Raspberry Pi OS Bookworm/Trixie)
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None

SHIFT_MODES = ('long-press', 'synchro')

GRAVITY = 9.80665

# The trainer's range, as advertised in the FTMS Supported Power Range.
MIN_POWER = 50
MAX_POWER = 600

DEFAULT_RIDER_MASS_KG = 75.0
DEFAULT_BIKE_MASS_KG = 10.0
DEFAULT_LONG_PRESS_MS = 600
DEFAULT_MULTI_SHIFT = 3
DEFAULT_REPEAT_MS = 400


class ConfigError(ValueError):
    pass


# ---------------------------------------------------------------- physics

def virtual_speed(cadence_rpm, chainring, cog, circumference_mm):
    """Speed in m/s: cadence/60 x chainring/cog x wheel circumference."""
    return cadence_rpm / 60.0 * chainring / cog * circumference_mm / 1000.0


def road_load_power(speed, grade, crr, cw, wind, mass_kg):
    """
    Power in W needed to hold `speed` (m/s) on the road.

    grade: percent. crr: rolling resistance coefficient. cw: wind resistance
    coefficient in kg/m (0.5 x rho x CdA, as in FTMS). wind: m/s, positive =
    headwind, added to the speed for the air drag. Never below 0.
    """
    if speed <= 0:
        return 0.0
    theta = math.atan(grade / 100.0)
    f_roll = crr * mass_kg * GRAVITY * math.cos(theta)
    f_slope = mass_kg * GRAVITY * math.sin(theta)
    air = speed + wind
    f_air = cw * air * abs(air)
    return max(0.0, (f_roll + f_slope + f_air) * speed)


def clamp_power(power):
    return max(MIN_POWER, min(MAX_POWER, power))


# --------------------------------------------------------------- profiles

class Profile:
    def __init__(self, name, chainrings, cassette, circumference_mm,
                 start_gear=1, shift_mode='long-press', long_press_ms=DEFAULT_LONG_PRESS_MS,
                 multi_shift=DEFAULT_MULTI_SHIFT, repeat_ms=DEFAULT_REPEAT_MS,
                 shift_points=None, compensation=None,
                 bike_mass_kg=DEFAULT_BIKE_MASS_KG):
        chainrings = sorted(int(c) for c in chainrings)
        cassette = sorted((int(c) for c in cassette), reverse=True)
        if not 1 <= len(chainrings) <= 3:
            raise ConfigError(f'{name}: 1 to 3 chainrings, got {len(chainrings)}')
        if not cassette:
            raise ConfigError(f'{name}: empty cassette')
        if min(chainrings + cassette) <= 0:
            raise ConfigError(f'{name}: tooth counts must be positive')
        if circumference_mm <= 0:
            raise ConfigError(f'{name}: wheel circumference must be positive')
        if shift_mode not in SHIFT_MODES:
            raise ConfigError(f'{name}: shift mode must be one of {SHIFT_MODES}')
        if long_press_ms <= 0 or repeat_ms <= 0 or multi_shift < 1:
            raise ConfigError(f'{name}: long_press_ms, repeat_ms, multi_shift must be positive')
        try:
            bike_mass_kg = float(bike_mass_kg)
        except (TypeError, ValueError):
            raise ConfigError(f'{name}: bike_mass_kg must be a number')
        if not 0 < bike_mass_kg < float('inf'):
            raise ConfigError(f'{name}: bike_mass_kg must be positive')
        self.name = name
        self.bike_mass_kg = bike_mass_kg
        self.chainrings = chainrings
        self.cassette = cassette
        self.circumference_mm = float(circumference_mm)
        self.start_gear = int(start_gear)
        self.shift_mode = shift_mode
        self.long_press_ms = long_press_ms
        self.multi_shift = int(multi_shift)
        self.repeat_ms = repeat_ms
        n = len(chainrings) - 1
        self.shift_points = self._default_points(n, len(cassette)) if shift_points is None \
            else self._points_to_index(name, shift_points, n)
        self.compensation = [DEFAULT_MULTI_SHIFT] * n if compensation is None \
            else [int(c) for c in compensation]
        if len(self.compensation) != n or min(self.compensation + [0]) < 0:
            raise ConfigError(f'{name}: compensation needs {n} values >= 0')

    @staticmethod
    def _default_points(n, ncogs):
        # Front shifts spread evenly over the cassette.
        return [min(ncogs - 1, max(0, round((k + 1) * ncogs / (n + 1)) - 1)) for k in range(n)]

    def _points_to_index(self, name, points, n):
        """shift_points are cog teeth; return cassette indexes."""
        if len(points) != n:
            raise ConfigError(f'{name}: shift_points needs {n} values (one per front shift)')
        out = []
        for teeth in points:
            if int(teeth) not in self.cassette:
                raise ConfigError(f'{name}: shift point {teeth}T is not on the cassette')
            out.append(self.cassette.index(int(teeth)))
        return out

    @classmethod
    def from_dict(cls, d):
        try:
            name = d['name']
            kw = dict(chainrings=d['chainrings'], cassette=d['cassette'],
                      circumference_mm=d['wheel_circumference_mm'])
        except KeyError as e:
            raise ConfigError(f'profile {d.get("name", "?")}: missing {e.args[0]}')
        shift = d.get('shift', {})
        if 'bike_mass_kg' in d:
            kw['bike_mass_kg'] = d['bike_mass_kg']
        if 'start_gear' in d:
            kw['start_gear'] = d['start_gear']
        for key in ('long_press_ms', 'multi_shift', 'repeat_ms', 'shift_points', 'compensation'):
            if key in shift:
                kw[key] = shift[key]
        kw['shift_mode'] = shift.get('mode', 'long-press')
        return cls(name, **kw)

    def ratio(self, front, rear):
        return self.chainrings[front] / self.cassette[rear]


def load_config(path):
    """Read a .toml or .json config; return (settings, profiles, active_name)."""
    with open(path, 'rb') as f:
        raw = f.read()
    if path.lower().endswith('.json'):
        cfg = json.loads(raw.decode('utf-8'))
    else:
        if tomllib is None:
            raise ConfigError('TOML needs Python 3.11+; use a .json config')
        cfg = tomllib.loads(raw.decode('utf-8'))
    return parse_config(cfg)


def parse_config(cfg):
    profiles = {}
    for d in cfg.get('profile', []):
        p = Profile.from_dict(d)
        if p.name in profiles:
            raise ConfigError(f'duplicate profile {p.name}')
        profiles[p.name] = p
    if not profiles:
        raise ConfigError('no [[profile]] in the config')
    active = cfg.get('active_profile', next(iter(profiles)))
    if active not in profiles:
        raise ConfigError(f'active_profile {active!r} is not defined')
    # total_mass_kg is the former name of rider_mass_kg
    rider = cfg.get('rider_mass_kg', cfg.get('total_mass_kg', DEFAULT_RIDER_MASS_KG))
    try:
        settings = {'rider_mass_kg': float(rider)}
    except (TypeError, ValueError):
        raise ConfigError('rider_mass_kg must be a number')
    if not 0 < settings['rider_mass_kg'] < float('inf'):
        raise ConfigError('rider_mass_kg must be positive')
    for key in ('bc2_enabled', 'bc2_address'):
        if key in cfg:
            settings[key] = cfg[key]
    if 'serial_port' in cfg:
        if not isinstance(cfg['serial_port'], str) or not cfg['serial_port']:
            raise ConfigError('serial_port must be a path or "auto"')
        settings['serial_port'] = cfg['serial_port']
    if 'on_gear_change' in cfg:
        cmd = cfg['on_gear_change']
        if (not isinstance(cmd, list) or not cmd
                or not all(isinstance(a, str) and a for a in cmd)):
            raise ConfigError('on_gear_change must be a non-empty list of non-empty strings')
        settings['on_gear_change'] = list(cmd)
    return settings, profiles, active


def default_config_path():
    return os.environ.get('KETTLER_CONFIG') or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                            'kettler.toml')


# ------------------------------------------------------------- drivetrain

class Drivetrain:
    """Gear state of one profile and the shifts on it."""

    def __init__(self, profile):
        self.profile = profile
        p = profile
        if p.shift_mode == 'synchro':
            self.sequence = self._build_sequence()
        else:
            combos = [(f, r) for f in range(len(p.chainrings)) for r in range(len(p.cassette))]
            self.sequence = sorted(combos, key=lambda fr: (p.ratio(*fr), fr[0]))
        self.index = max(0, min(len(self.sequence) - 1, p.start_gear - 1))

    def _build_sequence(self):
        p = self.profile
        f, r = 0, 0
        seq = [(f, r)]
        last = len(p.cassette) - 1
        while (f, r) != (len(p.chainrings) - 1, last):
            if f < len(p.chainrings) - 1 and r == p.shift_points[f]:
                r = max(0, r - p.compensation[f])
                f += 1
            else:
                r += 1
            seq.append((f, r))
        return seq

    # -- state
    @property
    def front(self):
        return self.sequence[self.index][0]

    @property
    def rear(self):
        return self.sequence[self.index][1]

    @property
    def chainring(self):
        return self.profile.chainrings[self.front]

    @property
    def cog(self):
        return self.profile.cassette[self.rear]

    @property
    def ratio(self):
        return self.chainring / self.cog

    @property
    def gear(self):
        """Gear number, 1 = easiest."""
        return self.index + 1

    @property
    def gear_count(self):
        return len(self.sequence)

    def speed(self, rpm):
        return virtual_speed(rpm, self.chainring, self.cog, self.profile.circumference_mm)

    # -- shifting; each returns True when the gear changed
    def shift(self, direction, kind):
        """direction: 'up' (harder) or 'down'; kind: 'short' or 'long'."""
        sign = 1 if direction == 'up' else -1
        if self.profile.shift_mode == 'synchro':
            return self._to(self.index + sign)
        if kind == 'short':
            return self._to_combo(self.front, self.rear + sign)
        if len(self.profile.chainrings) > 1:
            return self._to_combo(self.front + sign, self.rear)
        return self._to_combo(self.front, self.rear + sign * self.profile.multi_shift)

    def _to(self, index):
        index = max(0, min(len(self.sequence) - 1, index))
        changed = index != self.index
        self.index = index
        return changed

    def _to_combo(self, front, rear):
        front = max(0, min(len(self.profile.chainrings) - 1, front))
        rear = max(0, min(len(self.profile.cassette) - 1, rear))
        return self._to(self.sequence.index((front, rear)))

    def info(self):
        return {'profile': self.profile.name, 'front': self.chainring, 'rear': self.cog,
                'label': f'{self.chainring}×{self.cog}', 'gear': self.gear,
                'gears': self.gear_count, 'ratio': round(self.ratio, 2),
                'shiftMode': self.profile.shift_mode,
                'chainrings': list(self.profile.chainrings), 'cogs': list(self.profile.cassette)}
