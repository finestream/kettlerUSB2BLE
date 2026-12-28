"""Serial port resolution (issue #19)."""

import os
import sys
import time
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), '..')
sys.path.insert(0, ROOT)
import kettler_usb  # noqa: E402

BY_ID = '/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A1-if00-port0'


def fake_glob(by_id, tty):
    def g(pattern):
        return {kettler_usb.BY_ID_GLOB: by_id, kettler_usb.TTY_GLOB: tty}[pattern]
    return g


class ResolvePortTest(unittest.TestCase):
    def resolve(self, by_id, tty, configured='auto'):
        with mock.patch('kettler_usb.glob.glob', fake_glob(by_id, tty)):
            return kettler_usb.resolve_port(configured)

    def test_by_id_preferred(self):
        self.assertEqual(self.resolve([BY_ID], ['/dev/ttyUSB1']), BY_ID)

    def test_falls_back_to_ttyusb(self):
        self.assertEqual(self.resolve([], ['/dev/ttyUSB1', '/dev/ttyUSB0']), '/dev/ttyUSB0')

    def test_none_when_absent(self):
        self.assertIsNone(self.resolve([], []))

    def test_fixed_path_unchanged(self):
        self.assertEqual(self.resolve([BY_ID], [], '/dev/ttyACM0'), '/dev/ttyACM0')


class FakePort:
    def __init__(self, on_write=None):
        self.is_open = True
        self.sent = []
        self.fail = False
        self.on_write = on_write

    def close(self):
        self.is_open = False

    def write(self, b):
        if self.fail:
            raise OSError('boom')
        self.sent.append(b.decode('ascii').strip())
        if self.on_write:
            self.on_write(self, self.sent[-1])


class PowerRestoreTest(unittest.TestCase):
    def setUp(self):
        p = mock.patch('kettler_usb.time.sleep')
        p.start()
        self.addCleanup(p.stop)
        self.usb = kettler_usb.KettlerUSB()
        self.usb.running = True
        self.fake_now = [0.0]
        self.usb._clock = lambda: self.fake_now[0]
        self.usb._wait = lambda t: self.fake_now.__setitem__(0, self.fake_now[0] + t)

    def connect(self, polls=1):
        """Fake a (re)connect: start sequence, then `polls` poll iterations."""
        count = [0]

        def stop_after(port, cmd):
            if cmd == 'ST' or cmd.startswith('PW'):
                count[0] += 1
                if count[0] >= polls:
                    port.is_open = False
        port = FakePort(stop_after)
        self.usb.port = port
        self.usb._init()
        self.usb._poll_loop()
        self.usb.port = None
        return port.sent

    def pw(self, sent):
        return [c for c in sent if c.startswith('PW')]

    def test_same_power_sent_after_reconnect(self):
        self.usb.set_power(150)
        self.connect()
        sent = self.connect(polls=2)
        self.assertEqual(self.pw(sent), ['PW150'])
        self.assertEqual(sent.index('PW150'), len(self.usb.init_messages))

    def test_power_changed_while_closed(self):
        self.usb.set_power(150)
        self.connect()
        self.usb.set_power(200)
        self.assertEqual(self.pw(self.connect(polls=2)), ['PW200'])

    def test_write_error_leaves_power_waiting(self):
        self.usb.set_power(150)
        port = FakePort()
        port.fail = True
        self.usb.port = port
        self.assertFalse(self.usb.direct_write('PW150'))
        self.assertTrue(self.usb.write_power)
        self.usb.port = None
        self.assertFalse(self.usb.direct_write('PW150'))
        self.assertTrue(self.usb.write_power)

    def test_first_connect_without_power(self):
        self.assertEqual(self.pw(self.connect(polls=2)), [])

    def test_two_dropouts(self):
        self.usb.set_power(150)
        self.connect()
        for _ in range(2):
            self.assertEqual(self.pw(self.connect(polls=2)), ['PW150'])


class FakeClockUSB(kettler_usb.KettlerUSB):
    """Poll loop on a fake clock: _wait advances time instead of sleeping."""

    def __init__(self):
        super().__init__()
        self.now = 100.0
        self._clock = lambda: self.now
        self.running = True
        self.events = []      # (time, action) callbacks: [(t, fn)] run when time passes t
        self.end = 0

    def _wait(self, timeout):
        target = self.now + timeout
        for ev in sorted(self.events, key=lambda e: e[0]):
            if ev[0] <= target:
                self.events.remove(ev)
                self.now = max(self.now, ev[0])
                ev[1]()
                return          # woken: caller re-evaluates
        self.now = target
        if self.now >= self.end:
            self.running = False


class UrgentPowerTest(unittest.TestCase):
    def setUp(self):
        self.usb = FakeClockUSB()
        self.t0 = self.usb.now
        self.times = []
        self.port = FakePort(lambda p, c: self.times.append((round(self.usb.now - self.t0, 3), c)))
        self.usb.port = self.port

    def run_loop(self, seconds):
        self.usb.end = self.t0 + seconds
        self.usb._poll_loop()
        return self.times

    def at(self, t, fn):
        self.usb.events.append((self.t0 + t, fn))

    def test_urgent_after_st_sent_after_min_gap(self):
        self.at(0.1, lambda: self.usb.set_power(150, urgent=True))
        self.assertEqual(self.run_loop(1)[:2], [(0.0, 'ST'), (0.5, 'PW150')])

    def test_non_urgent_waits_for_cycle(self):
        self.at(0.1, lambda: self.usb.set_power(150))
        self.assertEqual(self.run_loop(3), [(0.0, 'ST'), (2.0, 'PW150')])

    def test_urgent_changes_merge(self):
        for i in range(5):
            self.at(0.05 * (i + 1), lambda i=i: self.usb.set_power(100 + i, urgent=True))
        sent = self.run_loop(1.9)
        self.assertEqual(sent, [(0.0, 'ST'), (0.5, 'PW104')])

    def test_power_set_during_write_is_sent_next(self):
        def on_write(port, cmd):
            if cmd == 'PW150':
                self.usb.set_power(200, urgent=True)
        self.usb.set_power(150, urgent=True)
        self.port.on_write = lambda p, c: (self.times.append((round(self.usb.now - self.t0, 3), c)),
                                           on_write(p, c))
        sent = self.run_loop(1.9)
        self.assertEqual([c for _, c in sent], ['PW150', 'PW200'])
        self.assertEqual(sent[1][0], 0.5)

    def test_st_every_two_seconds(self):
        self.assertEqual(self.run_loop(5), [(0.0, 'ST'), (2.0, 'ST'), (4.0, 'ST')])

    def test_same_power_not_sent_twice(self):
        self.usb.set_power(150, urgent=True)
        self.at(0.7, lambda: self.usb.set_power(150, urgent=True))
        self.assertEqual([c for _, c in self.run_loop(1.9)], ['PW150'])

    def test_close_ends_loop_without_waiting(self):
        usb = kettler_usb.KettlerUSB()
        usb.running = True
        usb.port = FakePort()
        t = kettler_usb.threading.Thread(target=usb._poll_loop, daemon=True)
        t.start()
        time.sleep(0.2)          # loop is now waiting for the next 2 s cycle
        start = time.monotonic()
        usb.close()
        t.join(1.0)
        self.assertFalse(t.is_alive())
        self.assertLess(time.monotonic() - start, 1.0)

    def test_port_closed_ends_loop(self):
        usb = kettler_usb.KettlerUSB()
        usb.running = True
        usb.port = FakePort()
        t = kettler_usb.threading.Thread(target=usb._poll_loop, daemon=True)
        t.start()
        time.sleep(0.2)
        usb.port.is_open = False
        usb._wake()
        t.join(1.0)
        self.assertFalse(t.is_alive())


if __name__ == '__main__':
    unittest.main()
