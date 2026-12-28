"""ShiftController and BikeState integration tests (no hardware, fake clock)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import drivetrain as dt  # noqa: E402
from bike_state import BikeState  # noqa: E402
from drivetrain import Profile  # noqa: E402
from shift_control import ShiftController  # noqa: E402

CASSETTE = [11, 12, 13, 14, 15, 17, 19, 21, 24, 28]


class FakeClock:
    """schedule() that fires when advance() passes the time."""

    def __init__(self):
        self.now = 0.0
        self.jobs = []

    def schedule(self, delay, fn):
        job = [self.now + delay, fn, True]
        self.jobs.append(job)

        def cancel():
            job[2] = False
        return cancel

    def advance(self, seconds):
        end = self.now + seconds
        while True:
            due = sorted((j for j in self.jobs if j[2] and j[0] <= end), key=lambda j: j[0])
            if not due:
                break
            job = due[0]
            job[2] = False
            self.now = job[0]
            job[1]()
        self.now = end


class Rig:
    def __init__(self, profile):
        self.clock = FakeClock()
        self.shifts = []
        self.ctl = ShiftController(lambda d, k: self.shifts.append((d, k)),
                                   lambda: profile, self.clock.schedule)


class LongPressModeTest(unittest.TestCase):
    def rig(self):
        return Rig(Profile('t', [34, 50], CASSETTE, 2105, long_press_ms=600))

    def test_short_press_shifts_on_release(self):
        r = self.rig()
        r.ctl.lever('up', 'press')
        r.clock.advance(0.2)
        self.assertEqual(r.shifts, [])
        r.ctl.lever('up', 'release')
        self.assertEqual(r.shifts, [('up', 'short')])

    def test_long_press_shifts_once_when_the_time_is_up(self):
        r = self.rig()
        r.ctl.lever('down', 'press')
        r.clock.advance(0.59)
        self.assertEqual(r.shifts, [])
        r.clock.advance(0.02)
        self.assertEqual(r.shifts, [('down', 'long')])
        r.clock.advance(5)
        r.ctl.lever('down', 'release')
        self.assertEqual(r.shifts, [('down', 'long')])  # no extra short shift, no repeat

    def test_hold_event_from_a_source_forces_a_long_press(self):
        r = self.rig()
        r.ctl.lever('up', 'press')
        r.ctl.lever('up', 'hold')
        r.ctl.lever('up', 'release')
        self.assertEqual(r.shifts, [('up', 'long')])

    def test_levers_are_independent(self):
        r = self.rig()
        r.ctl.lever('up', 'press')
        r.ctl.lever('down', 'press')
        r.ctl.lever('up', 'release')
        r.ctl.lever('down', 'release')
        self.assertEqual(r.shifts, [('up', 'short'), ('down', 'short')])

    def test_release_without_press_is_ignored(self):
        r = self.rig()
        r.ctl.lever('up', 'release')
        self.assertEqual(r.shifts, [])

    def test_release_all_drops_pending_presses(self):
        r = self.rig()
        r.ctl.lever('up', 'press')
        r.ctl.release_all()
        r.clock.advance(5)
        self.assertEqual(r.shifts, [])

    def test_bad_input(self):
        r = self.rig()
        with self.assertRaises(ValueError):
            r.ctl.lever('left', 'press')
        with self.assertRaises(ValueError):
            r.ctl.lever('up', 'tap')


class SynchroModeTest(unittest.TestCase):
    def rig(self):
        return Rig(Profile('t', [34, 50], CASSETTE, 2105, shift_mode='synchro',
                           long_press_ms=600, repeat_ms=400))

    def test_press_shifts_at_once(self):
        r = self.rig()
        r.ctl.lever('up', 'press')
        self.assertEqual(r.shifts, [('up', 'short')])
        r.ctl.lever('up', 'release')
        r.clock.advance(5)
        self.assertEqual(r.shifts, [('up', 'short')])

    def test_long_press_repeats_until_release(self):
        r = self.rig()
        r.ctl.lever('up', 'press')
        r.clock.advance(0.6)   # long press detected: first repeat
        self.assertEqual(len(r.shifts), 2)
        r.clock.advance(0.85)  # two more intervals (at 1.0 s and 1.4 s)
        self.assertEqual(len(r.shifts), 4)
        r.ctl.lever('up', 'release')
        r.clock.advance(5)
        self.assertEqual(len(r.shifts), 4)

    def test_release_all_stops_the_repeat(self):
        r = self.rig()
        r.ctl.lever('down', 'press')
        r.clock.advance(1.0)
        n = len(r.shifts)
        r.ctl.release_all()
        r.clock.advance(5)
        self.assertEqual(len(r.shifts), n)


class BikeStateTest(unittest.TestCase):
    def setUp(self):
        self.profiles = {
            'one': Profile('one', [50], CASSETTE, 2105, start_gear=5, bike_mass_kg=10),
            'two': Profile('two', [34, 50], CASSETTE, 2105, start_gear=1, bike_mass_kg=14),
        }
        self.bs = BikeState(self.profiles, 'one', rider_mass_kg=75)
        self.power = []
        self.urgent = []
        self.bs.on('simpower', lambda p, urgent=False: (self.power.append(p),
                                                        self.urgent.append(urgent)))

    def sim(self, rpm=90, grade=0.0, wind=0.0):
        self.bs.set_data({'rpm': rpm, 'speed': 20, 'power': 100})
        self.bs.set_external_condition(wind, grade, 0.005, 0.39)

    def expected(self, rpm, cog, grade=0.0, wind=0.0, mass=85):
        v = dt.virtual_speed(rpm, 50, cog, 2105)
        return int(round(dt.clamp_power(dt.road_load_power(v, grade, 0.005, 0.39, wind, mass))))

    def test_urgent_only_for_deliberate_changes(self):
        self.bs.set_data({'rpm': 90, 'speed': 20, 'power': 100})
        self.bs.set_external_condition(0.0, 2.0, 0.005, 0.39)
        self.assertEqual(self.urgent[-1:], [True])          # new simulation parameters
        self.bs.set_data({'rpm': 80, 'speed': 20, 'power': 100})
        self.assertEqual(self.urgent[-1:], [False])         # a reading
        self.bs.shift('up')
        self.assertEqual(self.urgent[-1:], [True])          # a shift
        self.bs.set_data({'rpm': 95, 'speed': 20, 'power': 100})
        self.assertEqual(self.urgent[-1:], [False])
        self.bs.set_profile('two')
        self.assertEqual(self.urgent[-1:], [True])          # a profile switch
        self.bs.set_target_power(150)
        self.assertEqual((self.power[-1], self.urgent[-1]), (150, True))
        self.bs.add_power(20)
        self.assertEqual((self.power[-1], self.urgent[-1]), (170, True))

    def test_mass_is_rider_plus_bike_of_the_active_profile(self):
        self.sim(grade=4.0)
        self.assertEqual(self.power[-1], self.expected(90, 17, grade=4.0, mass=85))
        n = len(self.power)
        self.bs.set_profile('two')   # bike 14 kg, no new USB reading
        self.assertGreater(len(self.power), n)
        v = dt.virtual_speed(90, 34, self.profiles['two'].cassette[0], 2105)
        want = int(round(dt.clamp_power(dt.road_load_power(v, 4.0, 0.005, 0.39, 0.0, 89))))
        self.assertEqual(self.power[-1], want)

    def test_sim_power_comes_from_the_gear_ratio(self):
        self.sim()
        self.assertEqual(self.power[-1], self.expected(90, 17))

    def test_shift_recomputes_at_once(self):
        self.sim()
        n = len(self.power)
        self.bs.shift('up', 'short')   # 17T -> 15T, no new USB reading
        self.assertEqual(len(self.power), n + 1)
        self.assertEqual(self.power[-1], self.expected(90, 15))
        self.assertGreater(self.power[-1], self.power[n - 1])

    def test_new_simulation_parameters_recompute_at_once(self):
        self.sim()
        n = len(self.power)
        self.bs.set_external_condition(0, 4.0, 0.005, 0.39)
        self.assertEqual(len(self.power), n + 1)
        self.assertEqual(self.power[-1], self.expected(90, 17, grade=4.0))

    def test_wind_crr_and_cw_are_used(self):
        self.sim(wind=3.0)
        self.assertEqual(self.power[-1], self.expected(90, 17, wind=3.0))
        self.bs.set_external_condition(0, 0, 0.01, 0.39)
        self.assertGreater(self.power[-1], self.expected(90, 17))

    def test_power_is_clamped_to_the_trainer_range(self):
        self.sim(rpm=10)
        self.assertEqual(self.power[-1], dt.MIN_POWER)
        self.sim(rpm=200, grade=10)
        self.assertEqual(self.power[-1], dt.MAX_POWER)

    def test_erg_keeps_the_gear_but_not_the_power(self):
        self.bs.set_data({'rpm': 90})
        self.bs.set_target_power(150)
        self.power.clear()
        gears = []
        self.bs.on('gear', gears.append)
        self.bs.shift('up', 'short')
        self.assertEqual(gears, [6])
        self.assertEqual(self.bs.gear, 6)
        self.assertEqual(self.power, [])   # target power untouched
        self.assertEqual(self.bs.target_power, 150)

    def test_virtual_speed_is_emitted(self):
        speeds = []
        self.bs.on('vspeed', speeds.append)
        self.bs.set_data({'rpm': 90})
        self.assertAlmostEqual(speeds[-1], 9.286765 * 3.6, places=1)

    def test_profile_switch(self):
        self.bs.set_profile('two')
        info = self.bs.drivetrain_info()
        self.assertEqual((info['label'], info['gear']), ('34×28', 1))
        self.assertFalse(self.bs.set_profile('missing'))

    def test_controller_drives_bike_state(self):
        clock = FakeClock()
        ctl = ShiftController(self.bs.shift, self.bs.get_profile, clock.schedule)
        ctl.lever('up', 'press')
        ctl.lever('up', 'release')
        self.assertEqual(self.bs.gear, 6)


if __name__ == '__main__':
    unittest.main()
