"""Run a user command whenever the gear changes (setting `on_gear_change`).

No BlueZ or Flask imports, so it can be tested on a PC.

The event handler only calls `GearCommand.notify()`, which stores the latest
values and wakes a worker thread; it never waits for the command. While the
command runs, further notifications only replace the waiting values (latest
wins). The command is run without a shell, values are passed as environment
variables, stdout is discarded, and after GEAR_COMMAND_TIMEOUT_S the command
and its children are killed (own process group).
"""

import logging
import os
import signal
import subprocess
import threading

logger = logging.getLogger(__name__)

# Fixed limit for one run of the command, seconds (documented in the README).
GEAR_COMMAND_TIMEOUT_S = 3.0


def gear_env(info):
    """Environment variable values from Drivetrain.info()."""
    return {'GEAR': str(info['gear']), 'GEARS': str(info['gears']),
            'CHAINRING': str(info['front']), 'COG': str(info['rear']),
            'CHAINRINGS': ' '.join(str(t) for t in info['chainrings']),
            'COGS': ' '.join(str(t) for t in info['cogs']),
            'PROFILE': str(info['profile'])}


class GearCommand:
    def __init__(self, argv, timeout=GEAR_COMMAND_TIMEOUT_S):
        self.argv = list(argv)
        self.timeout = timeout
        self._cond = threading.Condition()
        self._pending = None
        self._stop = False
        self._failing = False  # an error was logged and no run succeeded since
        self._thread = threading.Thread(target=self._run_loop, name='gear-command', daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        with self._cond:
            self._stop = True
            self._cond.notify()

    def notify(self, values):
        """Store the latest values (dict of env variables) and return at once."""
        with self._cond:
            self._pending = dict(values)
            self._cond.notify()

    def _run_loop(self):
        while True:
            with self._cond:
                while self._pending is None and not self._stop:
                    self._cond.wait()
                if self._stop:
                    return
                values, self._pending = self._pending, None
            self._run_once(values)

    def _error(self, reason):
        if not self._failing:
            self._failing = True
            logger.error(f'[GearCommand] {self.argv[0]}: {reason}')

    def _run_once(self, values):
        env = dict(os.environ)
        env.update(values)
        try:
            proc = subprocess.Popen(self.argv, env=env, shell=False,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            self._error(f'cannot run: {e}')
            return
        try:
            code = proc.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.wait()
            self._error(f'killed after {self.timeout} s')
            return
        if code != 0:
            self._error(f'exit status {code}')
        else:
            self._failing = False
