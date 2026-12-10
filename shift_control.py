"""
ShiftController - the one interface between lever sources and the shift logic.

A source (BLE shifter, dashboard, later GPIO) calls

    controller.lever(lever, event)      lever: 'up' | 'down'
                                        event: 'press' | 'hold' | 'release'

The controller measures the press duration itself (the BC2's own "held" state
comes after ~4.5 s, too late), so a source only needs to report press and
release. A source that already knows a press is long may send 'hold'.

  long-press mode: a press shorter than the profile's long_press_ms shifts on
                   release (short shift); a press that reaches it shifts once
                   (long shift) when the time is up.
  synchro mode:    shifts on press; when held past long_press_ms it repeats
                   every repeat_ms until release.

`shift(direction, kind)` is the callback that does the shift. Timers go
through `schedule(delay_s, fn)`, which returns a cancel function; the default
uses threading.Timer, tests pass a fake.
"""

import threading


def _thread_timer(delay, fn):
    t = threading.Timer(delay, fn)
    t.daemon = True
    t.start()
    return t.cancel


class ShiftController:
    def __init__(self, shift, get_profile, schedule=_thread_timer):
        """get_profile() returns the active Profile (it can change at runtime)."""
        self._shift = shift
        self._profile = get_profile
        self._schedule = schedule
        self._lock = threading.RLock()
        self._active = {}  # lever -> {'cancel': fn, 'long': bool, 'token': int}
        self._token = 0

    def lever(self, lever, event):
        if lever not in ('up', 'down'):
            raise ValueError(f'unknown lever {lever!r}')
        if event == 'press':
            self._press(lever)
        elif event == 'hold':
            self._hold(lever)
        elif event == 'release':
            self._release(lever)
        else:
            raise ValueError(f'unknown lever event {event!r}')

    def release_all(self):
        """A source lost its link: no lever can still be down."""
        with self._lock:
            for lever in list(self._active):
                self._release(lever, shift_short=False)

    # -- internals
    def _press(self, lever):
        with self._lock:
            if lever in self._active:  # press without release: start over
                self._release(lever, shift_short=False)
            p = self._profile()
            self._token += 1
            st = {'long': False, 'token': self._token, 'cancel': None}
            self._active[lever] = st
            if p.shift_mode == 'synchro':
                self._shift(lever, 'short')
            st['cancel'] = self._schedule(p.long_press_ms / 1000.0,
                                          lambda: self._long_due(lever, st['token']))

    def _long_due(self, lever, token):
        with self._lock:
            st = self._active.get(lever)
            if st is None or st['token'] != token:
                return
            self._hold(lever)

    def _hold(self, lever):
        with self._lock:
            st = self._active.get(lever)
            if st is None or st['long']:
                return
            st['long'] = True
            if st['cancel']:
                st['cancel']()
            p = self._profile()
            if p.shift_mode == 'synchro':
                self._repeat(lever, st['token'])
            else:
                self._shift(lever, 'long')

    def _repeat(self, lever, token):
        with self._lock:
            st = self._active.get(lever)
            if st is None or st['token'] != token:
                return
            self._shift(lever, 'short')
            st['cancel'] = self._schedule(self._profile().repeat_ms / 1000.0,
                                          lambda: self._repeat(lever, token))

    def _release(self, lever, shift_short=True):
        with self._lock:
            st = self._active.pop(lever, None)
            if st is None:
                return
            if st['cancel']:
                st['cancel']()
            if shift_short and not st['long'] and self._profile().shift_mode == 'long-press':
                self._shift(lever, 'short')
