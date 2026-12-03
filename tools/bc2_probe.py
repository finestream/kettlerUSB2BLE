#!/usr/bin/env python3
"""
bc2_probe - read a CYCPLUS BC2 shifter over BLE next to the running bridge.

The bridge (server.py) is a BLE peripheral (FTMS + Cycling Power). This probe
makes the same adapter act as a central at the same time: it scans for the
BC2, connects, subscribes to its button notifications, decodes them and logs
every packet as one JSON line. It reconnects by itself when the shifter
sleeps or drops. It changes nothing in the bridge.

It uses only what the bridge already needs: BlueZ over D-Bus through
dbus-python and PyGObject (both pulled in by bluezero). Run it as the bridge's
user, not root.

    python3 tools/bc2_probe.py run --log ~/bc2.jsonl          # probe
    python3 tools/bc2_probe.py analyze ~/bc2.jsonl            # summary
    python3 tools/bc2_probe.py run --dry-decode HEX           # decode one packet

Every log line has "t" (monotonic seconds, for intervals), "wall" (ISO time,
to match the journal) and "ev" (the kind of line).

BC2 packet (14 bytes, e.g. FEEFFFEE02060103050464000077), see issue #10:
  bytes 0-5  fixed header FE EF FF EE 02 06
  byte 6     state of the + lever, byte 7 state of the - lever:
             0x01 pressed, 0x04 held (sent once, ~4.5 s after the press),
             anything else released (seen: 0x02, 0x03, 0x05 = released
             after a long press)
  byte 8     event counter of +, byte 9 event counter of -:
             incremented on every press, held and release; a packet with
             both counters unchanged is a repeat.
  byte 10    battery in percent
  bytes 11-12 0x00
  byte 13    checksum: sum of bytes 5-12, low byte
"""

import argparse
import datetime
import json
import os
import sys
import time

NUS_SERVICE = '6e400001-b5a3-f393-e0a9-e50e24dcca9e'
NUS_TX = '6e400003-b5a3-f393-e0a9-e50e24dcca9e'
BATTERY_SERVICE = '0000180f-0000-1000-8000-00805f9b34fb'
BATTERY_LEVEL = '00002a19-0000-1000-8000-00805f9b34fb'

LEVERS = (('plus', 6, 8), ('minus', 7, 9))  # name, state byte, counter byte
PACKET_LEN = 14


def checksum_ok(data):
    """Byte 13 is the low byte of the sum of bytes 5-12."""
    return len(data) >= PACKET_LEN and (sum(data[5:13]) & 0xFF) == data[13]


# ---------------------------------------------------------------- decoding

def lever_state(byte):
    if byte == 0x01:
        return 'pressed'
    if byte == 0x04:
        return 'held'
    return 'released'


class Decoder:
    """Turns raw packets into lever events; keeps the last counters."""

    def __init__(self):
        self.counters = None  # (plus, minus) of the last packet
        self.states = {'plus': 'released', 'minus': 'released'}

    def reset(self):
        """After a reconnect the counters are unknown again."""
        self.counters = None

    def feed(self, data):
        """Return a dict describing the packet and the events in it."""
        data = bytes(data)
        out = {'len': len(data), 'events': []}
        if len(data) < 10:
            out['unexpected'] = 'short packet'
            for name in self.states:
                if self.states[name] != 'released':
                    out['events'].append({'lever': name, 'state': 'released',
                                          'steps': None, 'assumed': True})
                    self.states[name] = 'released'
            return out

        if len(data) >= PACKET_LEN:
            out['battery'] = data[10]
            out['checksum_ok'] = checksum_ok(data)
            if not out['checksum_ok']:
                out['unexpected'] = 'bad checksum'
        else:
            out['unexpected'] = 'packet shorter than %d bytes' % PACKET_LEN
        counters = (data[8], data[9])
        out['counters'] = list(counters)
        out['states'] = [lever_state(data[6]), lever_state(data[7])]
        if self.counters is not None and counters == self.counters:
            out['repeat'] = True
            # A repeat that changes the state (e.g. 0x01 -> 0x04 while held)
            # is still worth an event: that is how a long press shows.
            for name, sbyte, _ in LEVERS:
                state = lever_state(data[sbyte])
                if state != self.states[name]:
                    out['events'].append({'lever': name, 'state': state,
                                          'steps': 0})
                    self.states[name] = state
            self.counters = counters
            return out

        for i, (name, sbyte, _) in enumerate(LEVERS):
            state = lever_state(data[sbyte])
            if self.counters is None:
                steps = None  # first packet after connect: no reference
                changed = state != self.states[name]
            else:
                steps = (counters[i] - self.counters[i]) % 256
                changed = steps > 0 or state != self.states[name]
            if changed:
                out['events'].append({'lever': name, 'state': state,
                                      'steps': steps})
            self.states[name] = state
        self.counters = counters
        return out


# ------------------------------------------------------------------ logging

class Log:
    def __init__(self, path):
        self.fh = open(path, 'a', buffering=1) if path else None

    def __call__(self, ev, **fields):
        rec = {'t': round(time.monotonic(), 4),
               'wall': datetime.datetime.now().isoformat(timespec='milliseconds'),
               'ev': ev}
        rec.update(fields)
        line = json.dumps(rec, separators=(',', ':'))
        print(line, flush=True)
        if self.fh:
            self.fh.write(line + '\n')


# --------------------------------------------------------------- load (M9)

def _proc_ticks(pid):
    try:
        with open(f'/proc/{pid}/stat') as f:
            parts = f.read().rsplit(')', 1)[1].split()
        return int(parts[11]) + int(parts[12])  # utime + stime
    except OSError:
        return None


def _proc_rss_kb(pid):
    try:
        with open(f'/proc/{pid}/status') as f:
            for line in f:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1])
    except OSError:
        pass
    return None


def find_pids(needle):
    pids = []
    for name in os.listdir('/proc'):
        if not name.isdigit():
            continue
        try:
            with open(f'/proc/{name}/cmdline', 'rb') as f:
                cmd = f.read().replace(b'\0', b' ').decode(errors='replace')
        except OSError:
            continue
        if needle in cmd:
            pids.append(int(name))
    return pids


class Load:
    """CPU % and RSS of named processes between two samples."""

    def __init__(self):
        self.hz = os.sysconf('SC_CLK_TCK')
        self.last = {}

    def sample(self, procs):
        now = time.monotonic()
        out = {}
        for label, pid in procs.items():
            if pid is None:
                continue
            ticks = _proc_ticks(pid)
            if ticks is None:
                continue
            prev = self.last.get(pid)
            self.last[pid] = (now, ticks)
            cpu = None
            if prev and now > prev[0]:
                cpu = round(100.0 * (ticks - prev[1]) / self.hz / (now - prev[0]), 1)
            out[label] = {'pid': pid, 'cpu': cpu, 'rss_kb': _proc_rss_kb(pid)}
        try:
            with open('/proc/loadavg') as f:
                out['loadavg'] = float(f.read().split()[0])
            with open('/proc/meminfo') as f:
                for line in f:
                    if line.startswith('MemAvailable:'):
                        out['mem_avail_kb'] = int(line.split()[1])
        except OSError:
            pass
        return out


# -------------------------------------------------------------------- probe

class Probe:
    def __init__(self, args, log):
        import dbus
        import dbus.mainloop.glib
        from gi.repository import GLib

        self.dbus = dbus
        self.GLib = GLib
        self.args = args
        self.log = log
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        self.bus = dbus.SystemBus()
        self.om = dbus.Interface(self.bus.get_object('org.bluez', '/'),
                                 'org.freedesktop.DBus.ObjectManager')
        self.adapter_path = '/org/bluez/' + args.adapter
        self.adapter = dbus.Interface(self.bus.get_object('org.bluez', self.adapter_path),
                                      'org.bluez.Adapter1')
        self.decoder = Decoder()
        self.loadmon = Load()
        self.dev_path = None
        self.tx_path = None
        self.state = 'idle'       # idle, scanning, connecting, connected
        self.connect_started = None
        self.disconnected_at = None
        self.last_packet = None
        self.loop = GLib.MainLoop()

    # -- helpers

    def props(self, path, iface):
        obj = self.bus.get_object('org.bluez', path)
        return self.dbus.Interface(obj, 'org.freedesktop.DBus.Properties').GetAll(iface)

    @staticmethod
    def is_bc2(name):
        return bool(name) and name.upper().startswith('CYCPLUS') and 'BC2' in name.upper()

    def objects(self):
        return self.om.GetManagedObjects()

    def connected_devices(self):
        out = []
        for path, ifaces in self.objects().items():
            d = ifaces.get('org.bluez.Device1')
            if d and d.get('Connected') and path.startswith(self.adapter_path + '/'):
                out.append({'addr': str(d.get('Address')),
                            'name': str(d.get('Name', d.get('Alias', '')))})
        return out

    # -- scanning

    def start_scan(self):
        if self.state in ('scanning', 'connecting', 'connected'):
            return False
        self.state = 'scanning'
        # A device already known to BlueZ (seen before, maybe asleep) can be
        # connected directly; BlueZ then waits for its advertisement.
        for path, ifaces in self.objects().items():
            d = ifaces.get('org.bluez.Device1')
            if d and path.startswith(self.adapter_path + '/') and self.is_bc2(str(d.get('Name', ''))):
                if self.args.address and str(d.get('Address')).upper() != self.args.address.upper():
                    continue
                self.log('known', addr=str(d.get('Address')), name=str(d.get('Name')),
                         paired=bool(d.get('Paired')), bonded=bool(d.get('Bonded', False)),
                         connected=bool(d.get('Connected')))
                if d.get('Connected'):
                    # Still linked (e.g. an earlier probe was killed): a
                    # connected BC2 does not advertise, so take the link over.
                    self.dev_path = str(path)
                    self.state = 'connecting'
                    self.connect_started = time.monotonic()
                    self.log('adopt', path=self.dev_path)
                    if d.get('ServicesResolved'):
                        self.on_services_resolved()
                    return False
        try:
            self.adapter.SetDiscoveryFilter({'Transport': 'le',
                                             'DuplicateData': self.dbus.Boolean(False)})
        except self.dbus.DBusException as e:
            self.log('warn', what='SetDiscoveryFilter', err=str(e))
        try:
            self.adapter.StartDiscovery()
            self.log('scan_start')
        except self.dbus.DBusException as e:
            # InProgress is fine: someone else is scanning.
            self.log('warn', what='StartDiscovery', err=str(e))
        return False

    def stop_scan(self):
        try:
            self.adapter.StopDiscovery()
            self.log('scan_stop')
        except self.dbus.DBusException:
            pass

    def on_interfaces_added(self, path, ifaces):
        d = ifaces.get('org.bluez.Device1')
        if d is not None:
            self.consider(str(path), d)

    def consider(self, path, d):
        if self.state != 'scanning':
            return
        name = str(d.get('Name', ''))
        if not self.is_bc2(name):
            return
        addr = str(d.get('Address', ''))
        if self.args.address and addr.upper() != self.args.address.upper():
            return
        self.log('found', addr=addr, name=name, rssi=int(d['RSSI']) if 'RSSI' in d else None,
                 uuids=[str(u) for u in d.get('UUIDs', [])],
                 manufacturer={str(k): bytes(v).hex() for k, v in d.get('ManufacturerData', {}).items()})
        self.connect(path)

    # -- connecting

    def connect(self, path):
        self.dev_path = path
        self.state = 'connecting'
        self.stop_scan()
        self.connect_started = time.monotonic()
        dev = self.dbus.Interface(self.bus.get_object('org.bluez', path), 'org.bluez.Device1')
        self.log('connect_start', path=path)
        dev.Connect(reply_handler=self.on_connect_ok, error_handler=self.on_connect_err,
                    timeout=40)

    def on_connect_ok(self):
        self.log('connect_ok', took=round(time.monotonic() - self.connect_started, 3))
        p = self.props(self.dev_path, 'org.bluez.Device1')
        if p.get('ServicesResolved'):
            self.on_services_resolved()

    def on_connect_err(self, err):
        self.log('connect_err', err=str(err),
                 took=round(time.monotonic() - self.connect_started, 3))
        self.state = 'idle'
        self.GLib.timeout_add_seconds(self.args.retry, self.start_scan)

    def on_device_props(self, iface, changed, invalidated, path=None):
        if iface != 'org.bluez.Device1':
            if iface == 'org.bluez.Battery1' and path == self.dev_path and 'Percentage' in changed:
                self.log('battery', percent=int(changed['Percentage']), via='Battery1')
            return
        if path != self.dev_path:
            # Another device on this adapter: the app connected to the bridge.
            if 'Connected' in changed:
                self.log('other_link', path=path, connected=bool(changed['Connected']))
            # A device BlueZ already knows fires no InterfacesAdded; its
            # advertisements show up as RSSI changes instead.
            if self.state == 'scanning' and ('Name' in changed or 'RSSI' in changed):
                try:
                    self.consider(path, self.props(path, 'org.bluez.Device1'))
                except self.dbus.DBusException:
                    pass
            return
        if 'Connected' in changed:
            self.log('link', connected=bool(changed['Connected']))
            if not changed['Connected']:
                self.on_disconnected()
        if changed.get('ServicesResolved') and self.state == 'connecting':
            self.on_services_resolved()

    def on_services_resolved(self):
        if self.state == 'connected':
            return
        objs = self.objects()
        services = []
        tx = battery = None
        for path, ifaces in objs.items():
            if not str(path).startswith(self.dev_path + '/'):
                continue
            s = ifaces.get('org.bluez.GattService1')
            if s:
                services.append(str(s['UUID']))
            c = ifaces.get('org.bluez.GattCharacteristic1')
            if c:
                if str(c['UUID']).lower() == NUS_TX:
                    tx = str(path)
                elif str(c['UUID']).lower() == BATTERY_LEVEL:
                    battery = str(path)
        dev = self.props(self.dev_path, 'org.bluez.Device1')
        self.log('services', uuids=sorted(services),
                 paired=bool(dev.get('Paired')), bonded=bool(dev.get('Bonded', False)),
                 battery_service=BATTERY_SERVICE in services,
                 battery1=('org.bluez.Battery1' in objs.get(self.dbus.ObjectPath(self.dev_path), {})),
                 since_connect=round(time.monotonic() - self.connect_started, 3))
        if battery:
            try:
                ch = self.dbus.Interface(self.bus.get_object('org.bluez', battery),
                                         'org.bluez.GattCharacteristic1')
                val = ch.ReadValue({})
                self.log('battery', percent=int(val[0]), via='2A19')
            except self.dbus.DBusException as e:
                self.log('warn', what='battery read', err=str(e))
        if not tx:
            self.log('error', what='NUS TX characteristic not found')
            self.disconnect()
            return
        self.tx_path = tx
        ch = self.dbus.Interface(self.bus.get_object('org.bluez', tx),
                                 'org.bluez.GattCharacteristic1')
        self.decoder.reset()
        self.state = 'connected'
        ch.StartNotify(reply_handler=lambda: self.log(
            'subscribed', since_connect=round(time.monotonic() - self.connect_started, 3),
            since_disconnect=(round(time.monotonic() - self.disconnected_at, 3)
                              if self.disconnected_at else None)),
                       error_handler=lambda e: self.log('error', what='StartNotify', err=str(e)))

    def on_char_props(self, iface, changed, invalidated, path=None):
        if iface != 'org.bluez.GattCharacteristic1' or path != self.tx_path:
            return
        if 'Value' not in changed:
            return
        now = time.monotonic()
        data = bytes(changed['Value'])
        dec = self.decoder.feed(data)
        gap = round(now - self.last_packet, 4) if self.last_packet else None
        self.last_packet = now
        self.log('pkt', hex=data.hex(), gap=gap, **dec)

    def on_disconnected(self):
        self.disconnected_at = time.monotonic()
        idle = round(self.disconnected_at - self.last_packet, 1) if self.last_packet else None
        self.log('disconnected', idle_since_last_packet=idle)
        self.state = 'idle'
        self.tx_path = None
        self.GLib.timeout_add_seconds(1, self.start_scan)

    def disconnect(self):
        try:
            dev = self.dbus.Interface(self.bus.get_object('org.bluez', self.dev_path),
                                      'org.bluez.Device1')
            dev.Disconnect()
        except self.dbus.DBusException as e:
            self.log('warn', what='Disconnect', err=str(e))

    # -- periodic

    def stats(self):
        bridge = find_pids('server.py')
        procs = {'probe': os.getpid(), 'bridge': bridge[0] if bridge else None}
        bt = find_pids('bluetoothd')
        if bt:
            procs['bluetoothd'] = bt[0]
        self.log('stats', state=self.state, links=self.connected_devices(),
                 load=self.loadmon.sample(procs))
        return True

    def watchdog(self):
        # A Connect that hangs, or a scan that never finds anything, is
        # restarted so the probe never sits still for good.
        if self.state == 'scanning':
            try:
                disc = self.props(self.adapter_path, 'org.bluez.Adapter1').get('Discovering')
            except self.dbus.DBusException:
                disc = None
            if not disc:
                self.log('warn', what='discovery stopped; restarting')
                self.state = 'idle'
                self.start_scan()
        return True

    def run(self):
        self.bus.add_signal_receiver(self.on_interfaces_added,
                                     dbus_interface='org.freedesktop.DBus.ObjectManager',
                                     signal_name='InterfacesAdded')
        self.bus.add_signal_receiver(self.on_device_props,
                                     dbus_interface='org.freedesktop.DBus.Properties',
                                     signal_name='PropertiesChanged',
                                     arg0='org.bluez.Device1', path_keyword='path')
        self.bus.add_signal_receiver(self.on_device_props,
                                     dbus_interface='org.freedesktop.DBus.Properties',
                                     signal_name='PropertiesChanged',
                                     arg0='org.bluez.Battery1', path_keyword='path')
        self.bus.add_signal_receiver(self.on_char_props,
                                     dbus_interface='org.freedesktop.DBus.Properties',
                                     signal_name='PropertiesChanged',
                                     arg0='org.bluez.GattCharacteristic1', path_keyword='path')
        ad = self.props(self.adapter_path, 'org.bluez.Adapter1')
        self.log('start', adapter=str(ad.get('Address')), powered=bool(ad.get('Powered')),
                 links=self.connected_devices(), pid=os.getpid(), user=os.getuid())
        self.stats()
        self.GLib.timeout_add_seconds(self.args.stats, self.stats)
        self.GLib.timeout_add_seconds(30, self.watchdog)
        self.GLib.idle_add(self.start_scan)
        # pkill sends SIGTERM: leave the loop so the link is closed cleanly.
        import signal
        self.GLib.unix_signal_add(self.GLib.PRIORITY_HIGH, signal.SIGTERM,
                                  lambda: (self.loop.quit(), False)[1])
        try:
            self.loop.run()
        except KeyboardInterrupt:
            pass
        finally:
            self.log('stop')
            if self.state == 'scanning':
                self.stop_scan()
            if self.state == 'connected':
                self.disconnect()


# ----------------------------------------------------------------- analysis

def analyze(path):
    """Summarise a probe log into the figures M1-M9 ask for."""
    recs = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line.startswith('{'):
                try:
                    recs.append(json.loads(line))
                except ValueError:
                    pass
    if not recs:
        return {'error': 'no records'}

    s = {'span_min': round((recs[-1]['t'] - recs[0]['t']) / 60, 1)}
    disc = [r for r in recs if r['ev'] == 'disconnected']
    s['bc2_disconnects'] = [{'wall': r['wall'], 'idle_s': r.get('idle_since_last_packet')}
                            for r in disc]
    s['other_link_changes'] = [{'wall': r['wall'], 'connected': r['connected']}
                               for r in recs if r['ev'] == 'other_link']
    subs = [r for r in recs if r['ev'] == 'subscribed']
    s['reconnect_s'] = [r['since_disconnect'] for r in subs if r.get('since_disconnect') is not None]
    s['connect_to_subscribed_s'] = [r['since_connect'] for r in subs]

    pkts = [r for r in recs if r['ev'] == 'pkt']
    s['packets'] = len(pkts)
    s['packet_lengths'] = sorted({r['len'] for r in pkts})
    s['short_packets'] = sum(1 for r in pkts if r['len'] < PACKET_LEN)
    s['bad_checksums'] = sum(1 for r in pkts if r.get('checksum_ok') is False)
    batt = [r['battery'] for r in pkts if 'battery' in r]
    s['battery_in_packets'] = (min(batt), max(batt)) if batt else None
    s['repeats'] = sum(1 for r in pkts if r.get('repeat'))
    s['multi_step_jumps'] = sum(1 for r in pkts for e in r['events']
                                if e.get('steps') and e['steps'] > 1)
    # bytes that are not lever state/counter: do they ever change?
    const = {}
    for r in pkts:
        b = bytes.fromhex(r['hex'])
        for i, v in enumerate(b):
            if i in (6, 7, 8, 9):
                continue
            const.setdefault(i, set()).add(v)
    s['other_bytes_seen'] = {i: sorted(hex(v) for v in vals) for i, vals in sorted(const.items())}

    # long press: time from pressed to held, and presses per lever
    hold = []
    pressed_at = {}
    presses = {'plus': 0, 'minus': 0}
    press_times = {'plus': [], 'minus': []}
    for r in pkts:
        for e in r['events']:
            lv = e['lever']
            if e['state'] == 'pressed':
                pressed_at[lv] = r['t']
                presses[lv] += 1
                press_times[lv].append(r['t'])
            elif e['state'] == 'held' and lv in pressed_at:
                hold.append(round(r['t'] - pressed_at[lv], 3))
    s['presses'] = presses
    s['press_to_held_s'] = hold
    # fast presses: shortest gap between consecutive presses of one lever
    fast = {}
    for lv, ts in press_times.items():
        gaps = [round(b - a, 3) for a, b in zip(ts, ts[1:])]
        fast[lv] = min(gaps) if gaps else None
    s['min_press_gap_s'] = fast
    s['battery'] = [r for r in recs if r['ev'] == 'battery'][-1:] or None
    sv = [r for r in recs if r['ev'] == 'services']
    if sv:
        s['services'] = sv[0]['uuids']
        s['paired'] = sv[0]['paired']
        s['bonded'] = sv[0]['bonded']

    st = [r for r in recs if r['ev'] == 'stats' and r.get('load')]
    for label in ('probe', 'bridge', 'bluetoothd'):
        cpu = [r['load'][label]['cpu'] for r in st
               if label in r['load'] and r['load'][label]['cpu'] is not None]
        rss = [r['load'][label]['rss_kb'] for r in st
               if label in r['load'] and r['load'][label]['rss_kb']]
        if cpu:
            s[f'cpu_{label}'] = {'avg': round(sum(cpu) / len(cpu), 1), 'max': max(cpu)}
        if rss:
            s[f'rss_kb_{label}'] = max(rss)
    avail = [r['load']['mem_avail_kb'] for r in st if 'mem_avail_kb' in r['load']]
    if avail:
        s['mem_avail_kb_min'] = min(avail)
    s['links_seen'] = sorted({f"{d['name']} {d['addr']}" for r in st for d in r.get('links', [])})
    s['errors'] = [r for r in recs if r['ev'] in ('error', 'connect_err')][:20]
    return s


# --------------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('run', help='scan, connect, log')
    r.add_argument('--adapter', default='hci0')
    r.add_argument('--address', help='only this BC2 (AA:BB:...)')
    r.add_argument('--log', help='append JSON lines here as well as stdout')
    r.add_argument('--stats', type=int, default=30, help='seconds between load samples')
    r.add_argument('--retry', type=int, default=3, help='seconds before rescanning after an error')
    r.add_argument('--dry-decode', metavar='HEX', nargs='+',
                   help='decode these packets and exit (no Bluetooth)')
    a = sub.add_parser('analyze', help='summarise a log')
    a.add_argument('log')
    args = ap.parse_args(argv)

    if args.cmd == 'analyze':
        print(json.dumps(analyze(args.log), indent=1))
        return 0
    if args.dry_decode:
        d = Decoder()
        for h in args.dry_decode:
            print(json.dumps({'hex': h, **d.feed(bytes.fromhex(h))}))
        return 0
    Probe(args, Log(args.log)).run()
    return 0


if __name__ == '__main__':
    sys.exit(main())
