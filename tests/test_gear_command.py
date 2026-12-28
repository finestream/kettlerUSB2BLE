"""on_gear_change tests (no hardware).

    python3 -m unittest discover -s tests
"""

import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import drivetrain as dt  # noqa: E402
from gear_command import GearCommand, gear_env  # noqa: E402

INFO = {'gear': 14, 'gears': 20, 'front': 50, 'rear': 17, 'profile': 'Road 2x',
        'chainrings': [34, 50], 'cogs': [28, 24, 21, 19, 17, 15, 14, 13, 12, 11]}


def make_profile(name, chainrings, cassette):
    return dt.Profile(name, chainrings, cassette, 2100)


def wait_for(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def sh(script):
    return ['/bin/sh', '-c', script]


def pid_dead(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return True
    try:  # a zombie counts as dead
        with open('/proc/%d/stat' % pid) as f:
            return f.read().rsplit(')', 1)[-1].split()[0] == 'Z'
    except OSError:
        return True


class GearCommandTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.out = os.path.join(self.dir.name, 'out')
        os.environ['OUT'] = self.out
        self.addCleanup(os.environ.pop, 'OUT', None)

    def make(self, argv, **kw):
        c = GearCommand(argv, **kw).start()
        self.addCleanup(c.stop)
        return c

    def lines(self):
        try:
            with open(self.out) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def test_environment(self):
        c = self.make(sh('echo "$GEAR $GEARS $CHAINRING $COG $PROFILE" >> "$OUT"'))
        c.notify(gear_env(INFO))
        self.assertTrue(wait_for(lambda: self.lines()))
        self.assertEqual(self.lines(), ['14 20 50 17 Road 2x'])

    def test_notify_returns_at_once(self):
        c = self.make(sh('sleep 2'))
        c.notify(gear_env(INFO))
        time.sleep(0.2)
        t = time.time()
        c.notify(gear_env(INFO))
        self.assertLess(time.time() - t, 0.1)

    def test_latest_wins(self):
        c = self.make(sh('echo $GEAR >> "$OUT"; sleep 0.6'))
        c.notify(gear_env(dict(INFO, gear=1)))
        self.assertTrue(wait_for(lambda: self.lines()))
        for g in (2, 3, 4):
            c.notify(gear_env(dict(INFO, gear=g)))
        self.assertTrue(wait_for(lambda: len(self.lines()) == 2))
        time.sleep(1.0)
        self.assertEqual(self.lines(), ['1', '4'])

    def test_timeout_kills_children_and_next_runs(self):
        child = os.path.join(self.dir.name, 'child')
        script = ('if [ "$GEAR" = 1 ]; then (sleep 30 & echo $! > "%s"; wait); '
                  'else echo $GEAR >> "$OUT"; fi' % child)
        c = self.make(sh(script), timeout=0.5)
        with self.assertLogs('gear_command', 'ERROR'):
            c.notify(gear_env(dict(INFO, gear=1)))
            self.assertTrue(wait_for(lambda: os.path.exists(child)
                                     and open(child).read().strip()))
            pid = int(open(child).read())
            self.assertTrue(wait_for(lambda: pid_dead(pid)))
        c.notify(gear_env(dict(INFO, gear=2)))
        self.assertTrue(wait_for(lambda: self.lines() == ['2']))

    def test_errors_logged_once_until_success(self):
        flag = os.path.join(self.dir.name, 'ok')
        c = self.make(sh('[ -e "%s" ]' % flag))
        with self.assertLogs('gear_command', 'ERROR') as cm:
            for g in (1, 2, 3):
                c.notify(gear_env(dict(INFO, gear=g)))
                time.sleep(0.3)
            self.assertEqual(len(cm.records), 1)
            open(flag, 'w').close()
            c.notify(gear_env(INFO))
            time.sleep(0.3)
            os.remove(flag)
            c.notify(gear_env(INFO))
            self.assertTrue(wait_for(lambda: len(cm.records) == 2))

    def test_missing_program_logged_once(self):
        c = self.make([os.path.join(self.dir.name, 'nope')])
        with self.assertLogs('gear_command', 'ERROR') as cm:
            for g in (1, 2, 3):
                c.notify(gear_env(dict(INFO, gear=g)))
                time.sleep(0.2)
            self.assertTrue(wait_for(lambda: len(cm.records) >= 1))
            time.sleep(0.3)
            self.assertEqual(len(cm.records), 1)

    def test_values_are_literal(self):
        evil = '$(touch x); y'
        marker = os.path.join(self.dir.name, 'x')
        script = 'printf "%s\\n%s\\n" "$1" "$PROFILE" >> "$OUT"'
        c = self.make(['/bin/sh', '-c', script, 'sh', evil.replace('x', marker)])
        c.notify(gear_env(dict(INFO, profile=evil.replace('x', marker))))
        self.assertTrue(wait_for(lambda: len(self.lines()) == 2))
        self.assertEqual(self.lines(), [evil.replace('x', marker)] * 2)
        self.assertFalse(os.path.exists(marker))

    def test_start_gear_sent_once(self):
        from bike_state import BikeState
        bs = BikeState()
        c = self.make(sh('echo $GEAR >> "$OUT"'))
        bs.on('gear', lambda _g: c.notify(gear_env(bs.drivetrain.info())))
        c.notify(gear_env(bs.drivetrain.info()))
        self.assertTrue(wait_for(lambda: self.lines()))
        time.sleep(0.4)
        self.assertEqual(self.lines(), [str(bs.gear)])
        bs.shift('up')
        self.assertTrue(wait_for(lambda: len(self.lines()) == 2))
        self.assertEqual(self.lines()[1], str(bs.gear))


class GearEnvListsTest(unittest.TestCase):
    def env(self, profile):
        return gear_env(dt.Drivetrain(profile).info())

    def test_two_and_one_chainring(self):
        e = self.env(make_profile('a', [34, 50], [11, 12, 13, 14, 15, 17, 19, 21, 24, 28]))
        self.assertEqual(e['CHAINRINGS'], '34 50')
        self.assertEqual(e['COGS'], '28 24 21 19 17 15 14 13 12 11')
        e = self.env(make_profile('b', [42], [11, 13]))
        self.assertEqual(e['CHAINRINGS'], '42')
        self.assertEqual(e['COGS'], '13 11')
        self.assertIn(e['CHAINRING'], e['CHAINRINGS'].split())
        self.assertIn(e['COG'], e['COGS'].split())

    def test_unsorted_config(self):
        e = self.env(make_profile('a', [50, 34], [15, 11, 13]))
        self.assertEqual(e['CHAINRINGS'], '34 50')
        self.assertEqual(e['COGS'], '15 13 11')

    def test_profile_switch(self):
        from bike_state import BikeState
        a = make_profile('a', [34, 50], [11, 13])
        b = make_profile('b', [42], [11, 12, 14])
        bs = BikeState(profiles={'a': a, 'b': b}, active='a')
        self.assertEqual(gear_env(bs.drivetrain.info())['CHAINRINGS'], '34 50')
        bs.set_profile('b')
        e = gear_env(bs.drivetrain.info())
        self.assertEqual((e['CHAINRINGS'], e['COGS']), ('42', '14 12 11'))
        self.assertEqual((e['CHAINRING'], e['PROFILE']), ('42', 'b'))


class ParseConfigTest(unittest.TestCase):
    BASE = {'profile': [{'name': 'a', 'chainrings': [42], 'cassette': [11, 12],
                         'wheel_circumference_mm': 2100}]}

    def parse(self, **kw):
        return dt.parse_config(dict(self.BASE, **kw))[0]

    def test_absent(self):
        self.assertNotIn('on_gear_change', self.parse())

    def test_valid(self):
        self.assertEqual(self.parse(on_gear_change=['/x', 'a'])['on_gear_change'], ['/x', 'a'])

    def test_rejected(self):
        for bad in ('/x', [], [1], ['/x', ''], ['']):
            with self.assertRaises(dt.ConfigError, msg=repr(bad)):
                self.parse(on_gear_change=bad)


if __name__ == '__main__':
    unittest.main()
