"""Drivetrain, profile and physics tests (no hardware).

    python3 -m unittest discover -s tests
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import drivetrain as dt  # noqa: E402
from drivetrain import Drivetrain, Profile, ConfigError  # noqa: E402

ROAD_CASSETTE = [11, 12, 13, 14, 15, 17, 19, 21, 24, 28]


def profile(chainrings, cassette=ROAD_CASSETTE, **kw):
    return Profile('t', chainrings, cassette, 2105, **kw)


def combos(d, steps):
    """Run the shifts, return the (chainring, cog) after each one."""
    out = []
    for direction, kind in steps:
        d.shift(direction, kind)
        out.append((d.chainring, d.cog))
    return out


class PhysicsTest(unittest.TestCase):
    def test_virtual_speed(self):
        # 90 rpm = 1.5 rev/s; 50/17 = 2.941176; x 2.105 m = 9.28676 m/s
        self.assertAlmostEqual(dt.virtual_speed(90, 50, 17, 2105), 9.28676, places=4)
        self.assertEqual(dt.virtual_speed(0, 50, 17, 2105), 0)

    def test_flat_power(self):
        # 10 m/s, 85 kg: roll 0.005*85*9.80665 = 4.16784 N, air 0.39*10^2 = 39 N
        self.assertAlmostEqual(dt.road_load_power(10, 0, 0.005, 0.39, 0, 85), 431.68, delta=0.1)

    def test_headwind_is_added_to_speed(self):
        # air speed 13 m/s: 0.39*169 = 65.91 N -> (4.16784 + 65.91) * 10
        self.assertAlmostEqual(dt.road_load_power(10, 0, 0.005, 0.39, 3, 85), 700.78, delta=0.1)

    def test_tailwind_lowers_power(self):
        # air speed 7 m/s: 0.39*49 = 19.11 N -> (4.16784 + 19.11) * 10
        self.assertAlmostEqual(dt.road_load_power(10, 0, 0.005, 0.39, -3, 85), 232.78, delta=0.1)

    def test_grade(self):
        # 5%: slope 833.568*0.0499376 = 41.626 N, roll 4.16784*0.998752 = 4.1626 N, air 39 N
        self.assertAlmostEqual(dt.road_load_power(10, 5, 0.005, 0.39, 0, 85), 847.89, delta=0.2)

    def test_never_negative_and_zero_at_standstill(self):
        self.assertEqual(dt.road_load_power(0, 5, 0.005, 0.39, 0, 85), 0)
        self.assertEqual(dt.road_load_power(5, -20, 0.005, 0.39, 0, 85), 0)

    def test_clamp(self):
        self.assertEqual(dt.clamp_power(0), dt.MIN_POWER)
        self.assertEqual(dt.clamp_power(5000), dt.MAX_POWER)
        self.assertEqual(dt.clamp_power(200), 200)


class ProfileTest(unittest.TestCase):
    def test_sorting(self):
        p = profile([50, 34])
        self.assertEqual(p.chainrings, [34, 50])
        self.assertEqual(p.cassette[0], 28)  # biggest cog first = easiest

    def test_limits(self):
        with self.assertRaises(ConfigError):
            profile([30, 39, 52, 60])
        with self.assertRaises(ConfigError):
            profile([])
        with self.assertRaises(ConfigError):
            profile([42], shift_mode='nope')
        with self.assertRaises(ConfigError):
            profile([34, 50], shift_mode='synchro', shift_points=[16])  # not on the cassette

    def test_shipped_config(self):
        path = os.path.join(os.path.dirname(__file__), '..', 'kettler.toml')
        settings, profiles, active = dt.load_config(path)
        self.assertEqual(settings['rider_mass_kg'], 75)
        self.assertEqual([p.bike_mass_kg for p in profiles.values()], [8, 10, 14])
        self.assertEqual([len(p.chainrings) for p in profiles.values()], [2, 1, 3])
        self.assertIn(active, profiles)
        self.assertEqual(profiles['Road 2x'].shift_mode, 'synchro')
        self.assertEqual(profiles['Road 2x'].cassette[profiles['Road 2x'].shift_points[0]], 15)

    def test_json_config(self):
        cfg = {'profile': [{'name': 'a', 'chainrings': [40], 'cassette': [11, 28],
                            'wheel_circumference_mm': 2100}]}
        _, profiles, active = dt.parse_config(cfg)
        self.assertEqual(active, 'a')
        self.assertEqual(profiles['a'].shift_mode, 'long-press')

    def test_mass_defaults_and_validation(self):
        cfg = {'profile': [{'name': 'a', 'chainrings': [40], 'cassette': [11, 28],
                            'wheel_circumference_mm': 2100}]}
        settings, profiles, _ = dt.parse_config(cfg)
        self.assertEqual(settings['rider_mass_kg'], 75)
        self.assertEqual(profiles['a'].bike_mass_kg, 10)
        with self.assertRaises(ConfigError):
            dt.parse_config(dict(cfg, rider_mass_kg=0))
        bad = {'profile': [dict(cfg['profile'][0], bike_mass_kg=-1)]}
        with self.assertRaises(ConfigError):
            dt.parse_config(bad)


class LongPressSequenceTest(unittest.TestCase):
    def test_1x_short_shifts_walk_the_cassette(self):
        d = Drivetrain(profile([42], start_gear=1))
        self.assertEqual((d.chainring, d.cog), (42, 28))
        self.assertEqual(combos(d, [('up', 'short')] * 3), [(42, 24), (42, 21), (42, 19)])
        self.assertEqual(combos(d, [('down', 'short')] * 2), [(42, 21), (42, 24)])

    def test_1x_ends_clamp(self):
        d = Drivetrain(profile([42], start_gear=1))
        self.assertFalse(d.shift('down', 'short'))
        d = Drivetrain(profile([42], start_gear=10))
        self.assertEqual(d.cog, 11)
        self.assertFalse(d.shift('up', 'short'))
        self.assertEqual(d.gear, 10)

    def test_1x_long_press_is_a_multi_shift(self):
        d = Drivetrain(profile([42], start_gear=5, multi_shift=3))
        self.assertEqual(d.cog, 17)  # gear 5 = 5th easiest = 5th biggest cog (28,24,21,19,17)
        d.shift('up', 'long')
        self.assertEqual(d.cog, 13)  # 3 cogs harder: 14, 13... 17 -> 15, 14, 13
        d.shift('down', 'long')
        self.assertEqual(d.cog, 17)

    def test_1x_multi_shift_clamps_at_the_end(self):
        d = Drivetrain(profile([42], start_gear=9, multi_shift=3))
        d.shift('up', 'long')
        self.assertEqual(d.cog, 11)

    def test_2x_long_press_changes_the_front_without_compensation(self):
        d = Drivetrain(profile([34, 50], start_gear=1))
        self.assertEqual((d.chainring, d.cog), (34, 28))
        d.shift('up', 'short')
        d.shift('up', 'short')
        self.assertEqual((d.chainring, d.cog), (34, 21))
        d.shift('up', 'long')
        self.assertEqual((d.chainring, d.cog), (50, 21))  # rear unchanged
        d.shift('up', 'long')
        self.assertEqual((d.chainring, d.cog), (50, 21))  # already the biggest ring
        d.shift('down', 'long')
        self.assertEqual((d.chainring, d.cog), (34, 21))

    def test_3x_front_walks_through_all_rings(self):
        d = Drivetrain(profile([30, 39, 52], start_gear=1))
        self.assertEqual(combos(d, [('up', 'long')] * 3), [(39, 28), (52, 28), (52, 28)])
        self.assertEqual(combos(d, [('down', 'long')] * 3), [(39, 28), (30, 28), (30, 28)])

    def test_gear_numbers_follow_the_ratio(self):
        d = Drivetrain(profile([34, 50]))
        self.assertEqual(d.gear_count, 20)
        ratios = [d.profile.ratio(*fr) for fr in d.sequence]
        self.assertEqual(ratios, sorted(ratios))
        d.shift('up', 'long')
        self.assertGreater(d.gear, 1)

    def test_start_gear_is_clamped(self):
        self.assertEqual(Drivetrain(profile([42], start_gear=99)).gear, 10)
        self.assertEqual(Drivetrain(profile([42], start_gear=0)).gear, 1)


class SynchroSequenceTest(unittest.TestCase):
    def road(self, **kw):
        return profile([34, 50], shift_mode='synchro', shift_points=[15], compensation=[3], **kw)

    def test_1x_is_just_the_cassette(self):
        d = Drivetrain(profile([42], shift_mode='synchro'))
        self.assertEqual([c for _, c in (d.sequence)], list(range(10)))
        self.assertEqual(d.gear_count, 10)

    def test_2x_sequence_shift_point_and_compensation(self):
        d = Drivetrain(self.road())
        seq = [(d.profile.chainrings[f], d.profile.cassette[r]) for f, r in d.sequence]
        self.assertEqual(seq, [
            (34, 28), (34, 24), (34, 21), (34, 19), (34, 17), (34, 15),
            # on 15T the next + changes the front and moves the rear 3 cogs back
            (50, 21), (50, 19), (50, 17), (50, 15), (50, 14), (50, 13), (50, 12), (50, 11)])

    def test_plus_and_minus_walk_the_same_sequence(self):
        d = Drivetrain(self.road(start_gear=6))
        self.assertEqual((d.chainring, d.cog), (34, 15))
        d.shift('up', 'short')
        self.assertEqual((d.chainring, d.cog), (50, 21))
        d.shift('down', 'short')
        self.assertEqual((d.chainring, d.cog), (34, 15))

    def test_ratio_step_at_the_shift_is_small(self):
        d = Drivetrain(self.road(start_gear=6))
        before = d.ratio
        d.shift('up', 'short')
        self.assertGreater(d.ratio, before)
        self.assertLess(d.ratio / before, 1.1)

    def test_ends_clamp(self):
        d = Drivetrain(self.road(start_gear=1))
        self.assertFalse(d.shift('down', 'short'))
        d = Drivetrain(self.road(start_gear=99))
        self.assertEqual(d.gear, 14)
        self.assertFalse(d.shift('up', 'short'))

    def test_long_kind_is_the_same_as_short(self):
        d = Drivetrain(self.road(start_gear=1))
        d.shift('up', 'long')
        self.assertEqual(d.gear, 2)

    def test_3x_two_front_shifts(self):
        p = profile([30, 39, 52], [11, 13, 15, 17, 20, 23, 26], shift_mode='synchro',
                    shift_points=[17, 15], compensation=[2, 2])
        d = Drivetrain(p)
        fronts = [p.chainrings[f] for f, _ in d.sequence]
        self.assertEqual(fronts, sorted(fronts))
        self.assertEqual(sorted(set(fronts)), [30, 39, 52])
        self.assertEqual(d.sequence[-1], (2, 6))

    def test_default_shift_points_reach_every_ring(self):
        p = profile([30, 39, 52], shift_mode='synchro')
        self.assertEqual(sorted({f for f, _ in Drivetrain(p).sequence}), [0, 1, 2])


if __name__ == '__main__':
    unittest.main()
