"""Serial port resolution (issue #19)."""

import os
import sys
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


if __name__ == '__main__':
    unittest.main()
