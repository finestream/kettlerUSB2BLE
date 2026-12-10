"""
BLE shifter source (CYCPLUS BC2) for the shift controller.

The bridge's BLE peripheral owns the GLib main loop of the server process. The
shifter needs a BLE *central* with its own loop, so it runs in its own process:

    server.py --spawns--> python3 bc2_source.py   (child: scan, connect, decode)
              <--stdout-- one JSON line per lever event / status change

The child reuses the scan/connect/reconnect logic and the packet decoder of
tools/bc2_probe.py (issue #9/#10); this module only translates its log lines.
Only press and release are forwarded: the shifter's own "held" state comes
after ~4.5 s, so the ShiftController times long presses itself.

Lines from the child:
    {"ev": "lever", "lever": "up"|"down", "event": "press"|"release"}
    {"ev": "status", "state": "connected"|"disconnected"|"scanning", "battery": 87}
"""

import json
import logging
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

logger = logging.getLogger(__name__)

HERE = os.path.dirname(os.path.abspath(__file__))
LEVER_NAMES = {'plus': 'up', 'minus': 'down'}  # + = harder = up
STATE_EVENTS = {'pressed': 'press', 'released': 'release'}  # 'held' is dropped


def translate(ev, fields):
    """Map one probe log record to zero or more source records."""
    out = []
    if ev == 'pkt':
        for e in fields.get('events', []):
            event = STATE_EVENTS.get(e['state'])
            if event and e['lever'] in LEVER_NAMES:
                out.append({'ev': 'lever', 'lever': LEVER_NAMES[e['lever']], 'event': event})
        if 'battery' in fields:
            out.append({'ev': 'status', 'battery': fields['battery']})
    elif ev == 'battery':
        out.append({'ev': 'status', 'battery': fields['percent']})
    elif ev == 'subscribed':
        out.append({'ev': 'status', 'state': 'connected'})
    elif ev == 'disconnected':
        out.append({'ev': 'status', 'state': 'disconnected'})
    elif ev == 'scan_start':
        out.append({'ev': 'status', 'state': 'scanning'})
    return out


def child_main(adapter='hci0', address=None):
    """Run in the child process: the probe, with its log turned into events."""
    sys.path.insert(0, os.path.join(HERE, 'tools'))
    import bc2_probe

    def emit(ev, **fields):
        for rec in translate(ev, fields):
            print(json.dumps(rec, separators=(',', ':')), flush=True)

    args = SimpleNamespace(adapter=adapter, address=address, stats=3600, retry=3, log=None)
    bc2_probe.Probe(args, emit).run()


class BC2Source:
    """Parent side: keeps the child running and forwards what it reports."""

    def __init__(self, on_lever, on_status, adapter='hci0', address=None):
        """
        on_lever(lever, event)   -> ShiftController.lever
        on_status(dict)          -> {'state': ..., 'battery': ...} partial updates
        """
        self.on_lever = on_lever
        self.on_status = on_status
        self.adapter = adapter
        self.address = address
        self.proc = None
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, name='bc2-source', daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()

    def handle_line(self, line):
        try:
            rec = json.loads(line)
        except ValueError:
            return
        if rec.get('ev') == 'lever':
            self.on_lever(rec['lever'], rec['event'])
        elif rec.get('ev') == 'status':
            self.on_status({k: v for k, v in rec.items() if k != 'ev'})

    def _run(self):
        backoff = 2
        while not self._stop.is_set():
            cmd = [sys.executable, os.path.abspath(__file__), '--adapter', self.adapter]
            if self.address:
                cmd += ['--address', self.address]
            started = time.monotonic()
            try:
                self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, bufsize=1)
                for line in self.proc.stdout:
                    self.handle_line(line)
                self.proc.wait()
            except Exception as e:  # keep the service up whatever the shifter does
                logger.error(f'[BC2] source failed: {e}')
            if self._stop.is_set():
                break
            logger.warning('[BC2] shifter process ended; restarting')
            self.on_status({'state': 'disconnected'})
            backoff = 2 if time.monotonic() - started > 60 else min(backoff * 2, 60)
            self._stop.wait(backoff)


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('--adapter', default='hci0')
    ap.add_argument('--address')
    a = ap.parse_args()
    child_main(a.adapter, a.address)
