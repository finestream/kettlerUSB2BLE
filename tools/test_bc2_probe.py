"""Tests for the BC2 packet decoder and log analysis (no Bluetooth needed).

    python3 -m unittest tools/test_bc2_probe.py
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
import bc2_probe  # noqa: E402


# Captured from a real shifter (issue #10).
CAPTURED = ['feefffee02060103050464000077', 'feefffee0206030306046400007a',
            'feefffee02060301060564000079',
            'feefffee02060403421e640000d1',  # + held (long press)
            'feefffee02060503431e640000d3']  # + released after long press


def pkt(plus_state, minus_state, plus_cnt, minus_cnt, battery=100):
    b = bytearray.fromhex('FEEFFFEE02060303000064000000')
    b[6], b[7], b[8], b[9], b[10] = plus_state, minus_state, plus_cnt, minus_cnt, battery
    b[13] = sum(b[5:13]) & 0xFF
    return bytes(b)


class DecoderTest(unittest.TestCase):
    def test_captured_packet_first(self):
        d = bc2_probe.Decoder()
        out = d.feed(bytes.fromhex(CAPTURED[0]))
        self.assertEqual(out['len'], 14)
        self.assertEqual(out['states'], ['pressed', 'released'])
        self.assertEqual(out['battery'], 100)
        self.assertTrue(out['checksum_ok'])
        self.assertEqual(out['events'], [{'lever': 'plus', 'state': 'pressed', 'steps': None}])

    def test_checksum_of_captured_packets(self):
        for h in CAPTURED:
            self.assertTrue(bc2_probe.checksum_ok(bytes.fromhex(h)), h)

    def test_bad_checksum_is_flagged(self):
        b = bytearray(pkt(1, 3, 1, 0))
        b[13] ^= 0x01
        out = bc2_probe.Decoder().feed(bytes(b))
        self.assertFalse(out['checksum_ok'])
        self.assertEqual(out['unexpected'], 'bad checksum')

    def test_release_after_long_press(self):
        d = bc2_probe.Decoder()
        d.feed(bytes.fromhex('feefffee02060103411e640000cd'))
        out = d.feed(bytes.fromhex(CAPTURED[3]))
        self.assertEqual(out['events'], [{'lever': 'plus', 'state': 'held', 'steps': 1}])
        out = d.feed(bytes.fromhex(CAPTURED[4]))
        self.assertEqual(out['events'], [{'lever': 'plus', 'state': 'released', 'steps': 1}])

    def test_press_release_and_repeat(self):
        d = bc2_probe.Decoder()
        d.feed(pkt(0, 0, 10, 20))
        out = d.feed(pkt(1, 0, 11, 20))
        self.assertEqual(out['events'], [{'lever': 'plus', 'state': 'pressed', 'steps': 1}])
        out = d.feed(pkt(1, 0, 11, 20))
        self.assertTrue(out['repeat'])
        self.assertEqual(out['events'], [])
        out = d.feed(pkt(0, 0, 12, 20))
        self.assertEqual(out['events'], [{'lever': 'plus', 'state': 'released', 'steps': 1}])

    def test_minus_and_wraparound(self):
        d = bc2_probe.Decoder()
        d.feed(pkt(0, 0, 0, 255))
        out = d.feed(pkt(0, 1, 0, 0))
        self.assertEqual(out['events'], [{'lever': 'minus', 'state': 'pressed', 'steps': 1}])

    def test_long_press_shows_on_repeat(self):
        d = bc2_probe.Decoder()
        d.feed(pkt(0, 0, 0, 0))
        d.feed(pkt(1, 0, 1, 0))
        out = d.feed(pkt(4, 0, 1, 0))
        self.assertTrue(out['repeat'])
        self.assertEqual(out['events'], [{'lever': 'plus', 'state': 'held', 'steps': 0}])

    def test_missed_packets_show_as_jump(self):
        d = bc2_probe.Decoder()
        d.feed(pkt(0, 0, 0, 0))
        out = d.feed(pkt(0, 0, 4, 0))
        self.assertEqual(out['events'], [{'lever': 'plus', 'state': 'released', 'steps': 4}])

    def test_short_packet_releases(self):
        d = bc2_probe.Decoder()
        d.feed(pkt(0, 0, 0, 0))
        d.feed(pkt(0, 1, 0, 1))
        out = d.feed(b'\x01\x02\x03')
        self.assertEqual(out['unexpected'], 'short packet')
        self.assertEqual(out['events'],
                         [{'lever': 'minus', 'state': 'released', 'steps': None, 'assumed': True}])


class AnalyzeTest(unittest.TestCase):
    def test_summary(self):
        d = bc2_probe.Decoder()
        lines = [{'t': 0.0, 'wall': 'w', 'ev': 'start'}]
        seq = [(0.0, pkt(0, 0, 0, 0)), (1.0, pkt(1, 0, 1, 0)), (1.6, pkt(4, 0, 1, 0)),
               (2.0, pkt(0, 0, 2, 0)), (2.2, pkt(1, 0, 3, 0))]
        for t, p in seq:
            lines.append({'t': t, 'wall': 'w', 'ev': 'pkt', 'hex': p.hex(), **d.feed(p)})
        lines.append({'t': 120.0, 'wall': 'w', 'ev': 'disconnected', 'idle_since_last_packet': 117.8})
        with tempfile.NamedTemporaryFile('w', suffix='.jsonl', delete=False) as f:
            for rec in lines:
                f.write(json.dumps(rec) + '\n')
        try:
            s = bc2_probe.analyze(f.name)
        finally:
            os.unlink(f.name)
        self.assertEqual(s['packets'], 5)
        self.assertEqual(s['presses'], {'plus': 2, 'minus': 0})
        self.assertEqual(s['press_to_held_s'], [0.6])
        self.assertEqual(s['min_press_gap_s']['plus'], 1.2)
        self.assertEqual(s['bc2_disconnects'], [{'wall': 'w', 'idle_s': 117.8}])


if __name__ == '__main__':
    unittest.main()
