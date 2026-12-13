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


if __name__ == '__main__':
    unittest.main()
