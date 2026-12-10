"""BC2 source: decoder output (captured packets) -> lever events -> shifts."""

import os
import sys
import unittest

ROOT = os.path.join(os.path.dirname(__file__), '..')
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'tools'))
import bc2_probe  # noqa: E402
import bc2_source  # noqa: E402

# Captured from a real shifter (issue #10): + pressed, - pressed, - released,
# + held (4.5 s), + released after the long press.
CAPTURED = ['feefffee02060103050464000077', 'feefffee0206030306046400007a',
            'feefffee02060301060564000079', 'feefffee02060403421e640000d1',
            'feefffee02060503431e640000d3']


def run(hexes):
    dec = bc2_probe.Decoder()
    out = []
    for h in hexes:
        d = dec.feed(bytes.fromhex(h))
        out += bc2_source.translate('pkt', d)
    return out


class TranslateTest(unittest.TestCase):
    def test_press_and_release_are_forwarded_held_is_not(self):
        recs = [r for r in run(CAPTURED) if r['ev'] == 'lever']
        self.assertEqual([(r['lever'], r['event']) for r in recs], [
            ('up', 'press'),       # packet 1: + pressed
            ('up', 'release'),     # packet 2: + released
            ('down', 'press'),     # packet 3: - pressed
            # packet 4: + held (0x04) is dropped, the bridge times long presses
            # itself; the jump of the - counter reports a - release
            ('down', 'release'),
            ('up', 'release'),     # packet 5: + released after the long press
        ])
        self.assertNotIn('held', str(recs))

    def test_battery_is_reported(self):
        recs = run(CAPTURED[:1])
        self.assertIn({'ev': 'status', 'battery': 100}, recs)

    def test_link_state(self):
        self.assertEqual(bc2_source.translate('subscribed', {}),
                         [{'ev': 'status', 'state': 'connected'}])
        self.assertEqual(bc2_source.translate('disconnected', {}),
                         [{'ev': 'status', 'state': 'disconnected'}])
        self.assertEqual(bc2_source.translate('stats', {}), [])

    def test_parent_handles_lines(self):
        levers, status = [], []
        src = bc2_source.BC2Source(lambda *a: levers.append(a), status.append)
        src.handle_line('{"ev":"lever","lever":"up","event":"press"}\n')
        src.handle_line('{"ev":"status","state":"connected","battery":80}\n')
        src.handle_line('garbage\n')
        self.assertEqual(levers, [('up', 'press')])
        self.assertEqual(status, [{'state': 'connected', 'battery': 80}])


if __name__ == '__main__':
    unittest.main()
