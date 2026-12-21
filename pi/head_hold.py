"""При потере связи с ядром срок удержания истекает и привод освобождается."""
import argparse
import fcntl
import json
import math
import os
import re
import signal
import socket
import time

import head

UNIT = 'vpc-head-hold.service'
LEASE_SEC = 45.0
POLL_SEC = 0.1
CENTER_SETTLE_SEC = 0.5


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def lease_path():
    return head.runtime_dir() / 'hold-lease.json'


def lease_alive(session):
    data = read_json(lease_path())
    if not isinstance(data, dict) or data.get('session') != session:
        return False
    deadline = data.get('expires_mono')
    return (type(deadline) in (int, float) and math.isfinite(deadline)
            and 0 < deadline - time.monotonic() <= LEASE_SEC + 1)


def renew_lease(session):
    if not isinstance(session, str) or re.fullmatch(r'[0-9a-f]{32}', session) is None:
        raise head.HeadError('head-hold-session-invalid')
    head.atomic_json(lease_path(), {'session': session, 'expires_mono': time.monotonic() + LEASE_SEC})


def drop_lease(session=None):
    path = lease_path()
    data = read_json(path)
    if session is None or isinstance(data, dict) and data.get('session') == session:
        path.unlink(missing_ok=True)


def supervised():
    try:
        timeout = int(os.environ.get('WATCHDOG_USEC', '0'))
        pid = int(os.environ.get('WATCHDOG_PID', str(os.getpid())))
    except ValueError as error:
        raise head.HeadError('head-hold-watchdog-invalid') from error
    if not 6_000_000 <= timeout <= 10_000_000 or pid != os.getpid() or not os.getenv('NOTIFY_SOCKET'):
        raise head.HeadError('head-hold-requires-systemd-watchdog')


def notify():
    address = os.environ.get('NOTIFY_SOCKET', '')
    if not address.startswith(('/', '@')):
        raise head.HeadError('head-hold-notify-unavailable')
    if address.startswith('@'):
        address = '\0' + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.settimeout(.2)
        sock.connect(address)
        sock.sendall(b'WATCHDOG=1')


def cleanup():
    owner = read_json(head.runtime_dir() / 'owner.json')
    if not isinstance(owner, dict) or owner.get('controller') != 'hold':
        return
    if owner.get('invocation') != head.invocation():
        return
    head.cleanup(owner['direction'], discard_photo=True)
    drop_lease(owner.get('hold_session'))


class HoldWorker:
    def __init__(self):
        self.root = head.runtime_dir()
        self.cycle = head.invocation()
        self.session = None

    def wait(self, duration):
        until = time.monotonic() + duration
        while time.monotonic() < until:
            if not lease_alive(self.session):
                raise head.HeadError('head-hold-lease-expired')
            notify()
            time.sleep(min(POLL_SEC, max(0, until - time.monotonic())))

    def execute(self, request):
        image_path = None
        try:
            if not isinstance(request, dict):
                raise head.HeadError('head-hold-request-invalid')
            direction, mode = request.get('direction'), request.get('mode')
            if direction not in head.DIRECTIONS or mode not in ('turn', 'look', 'idle'):
                raise head.HeadError('head-hold-direction-or-mode')
            keys = {'command_id', 'nonce', 'direction', 'mode', 'expires_at', 'hold_session'} | ({'rotate'} if mode == 'look' else set())
            if set(request) != keys:
                raise head.HeadError('head-hold-request-invalid')
            if (not isinstance(request['command_id'], str) or re.fullmatch(r'[a-zA-Z0-9_.-]{1,32}', request['command_id']) is None
                    or not isinstance(request['nonce'], str) or re.fullmatch(r'[0-9a-f]{32}', request['nonce']) is None
                    or not isinstance(request['hold_session'], str) or re.fullmatch(r'[0-9a-f]{32}', request['hold_session']) is None):
                raise head.HeadError('head-hold-request-id-invalid')
            minimum = head.LOOK_MIN_REMAINING_SEC if mode == 'look' else head.MIN_REMAINING_SEC
            maximum = head.LOOK_MAX_LIFETIME_SEC if mode == 'look' else head.MAX_LIFETIME_SEC
            head.fresh(request['expires_at'], minimum, maximum)
            calibration = head.Calibration.load()
            if not calibration.hold_position:
                raise head.HeadError('head-hold-disabled')
            if self.session is not None and self.session != request['hold_session']:
                raise head.HeadError('head-hold-session-changed')
            if not lease_alive(request['hold_session']):
                raise head.HeadError('head-hold-lease-expired')
            if mode == 'look' and (type(request['rotate']) is not int or request['rotate'] not in (0, 180)):
                raise head.HeadError('head-camera-rotation-invalid')
            head.legacy_inactive()
            pulse = calibration.idle_pulse(direction) if mode == 'idle' else calibration.pulse(direction)
            first = self.session is None
            old = None
            if first:
                head.hardware_ready()
            else:
                old = read_json(self.root / 'owner.json')
                if (not isinstance(old, dict) or old.get('controller') != 'hold'
                        or old.get('invocation') != self.cycle or old.get('hold_session') != self.session
                        or type(old.get('pulse_us')) is not int
                        or not head.CHANNEL.exists() or (head.CHANNEL / 'enable').read_text().strip() != '1'
                        or (head.CHANNEL / 'duty_cycle').read_text().strip() != str(old['pulse_us'] * 1000)):
                    raise head.HeadError('head-hold-owner-lost')
            # Датчика угла нет. Если исходная поза неизвестна, идём через центр.
            via_center = direction != 'center' and (first or
                old['pulse_us'] < calibration.center < pulse or pulse < calibration.center < old['pulse_us'])
            initial_direction = 'center' if via_center else direction
            initial_pulse = calibration.center if via_center else pulse
            target_needed = head.LOOK_SETTLE_SEC + head.LOOK_CAPTURE_TIMEOUT_SEC + .05 if mode == 'look' else head.HOLD_SEC + .05
            head.fresh(request['expires_at'], target_needed + (CENTER_SETTLE_SEC if via_center else 0), maximum)
            self.session = request['hold_session']
            owner = {'controller': 'hold', 'invocation': self.cycle, 'hold_session': self.session,
                     'nonce': request['nonce'], 'direction': initial_direction, 'pulse_us': initial_pulse,
                     'chip': str(head.CHIP), 'channel': 1}
            if mode == 'look':
                image_path = self.root / f'image.look.{direction}.{request["nonce"]}.jpg'
                if not via_center:
                    owner['image_name'] = image_path.name
            head.atomic_json(self.root / 'owner.json', owner)
            if first:
                # Record ownership before export so ExecStopPost can clean a killed worker.
                (head.CHIP / 'export').write_text('1')
                until = time.monotonic() + .5
                while not all(os.access(head.CHANNEL / n, os.W_OK) for n in ('enable', 'polarity', 'period', 'duty_cycle')):
                    if time.monotonic() >= until:
                        raise head.HeadError('head-pwm-permissions-timeout')
                    time.sleep(.01)
                for name, value in {'enable': '0', 'polarity': 'normal', 'period': '20000000'}.items():
                    (head.CHANNEL / name).write_text(value)
                    if (head.CHANNEL / name).read_text().strip() != value:
                        raise head.HeadError('head-pwm-readback-failed')
            # При переходе через центр PWM остаётся включённым.
            def set_pulse(value):
                if not lease_alive(self.session):
                    raise head.HeadError('head-hold-lease-expired')
                (head.CHANNEL / 'duty_cycle').write_text(str(value * 1000))
                if (head.CHANNEL / 'duty_cycle').read_text().strip() != str(value * 1000):
                    raise head.HeadError('head-pwm-readback-failed')

            set_pulse(initial_pulse)
            if first:
                (head.CHANNEL / 'enable').write_text('1')
            if via_center:
                self.wait(CENTER_SETTLE_SEC)
                head.fresh(request['expires_at'], target_needed, maximum)
                owner.update(direction=direction, pulse_us=pulse)
                if image_path is not None:
                    owner['image_name'] = image_path.name
                head.atomic_json(self.root / 'owner.json', owner)
                set_pulse(pulse)
            enabled_at = time.monotonic()
            if mode == 'look':
                from camera import take_photo, read_jpeg
                self.wait(head.LOOK_SETTLE_SEC)
                notify()
                take_photo(image_path, request['rotate'], timeout_sec=head.LOOK_CAPTURE_TIMEOUT_SEC)
                read_jpeg(image_path)
            else:
                self.wait(head.HOLD_SEC)
            if not lease_alive(self.session) or (head.CHANNEL / 'enable').read_text().strip() != '1':
                raise head.HeadError('head-hold-lost-before-ack')
            data = {'direction': direction, 'pulse_us': pulse, 'held_ms': round((time.monotonic() - enabled_at) * 1000),
                    'holding': True, 'hold_protocol': 1, 'watchdog_sec': LEASE_SEC, 'pwm_off': False,
                    'position_measured': False, 'direction_reference': 'observer_facing_robot',
                    'idle_motion': mode == 'idle', 'via_center': via_center, 'center_hold_ms': round(CENTER_SETTLE_SEC * 1000) if via_center else 0}
            result = {'command_id': request['command_id'], 'nonce': request['nonce'], 'data': data}
            if image_path is not None:
                data['captured_while_held'] = True
                result['image_file'] = image_path.name
            head.atomic_json(self.root / f'result.hold.{request["nonce"]}.json', result)
            return result
        except BaseException:
            cleanup()
            if image_path is not None:
                image_path.unlink(missing_ok=True)
            raise


def run():
    supervised()
    root = head.runtime_dir()
    with (root / 'pwm.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (root / 'owner.json').exists():
            raise head.HeadError('head-owner-already-exists')
        worker = HoldWorker()
        try:
            while True:
                notify()
                request = root / 'request.hold.json'
                if request.exists():
                    values = read_json(request)
                    request.unlink()
                    worker.execute(values)
                if worker.session is None:
                    raise head.HeadError('head-hold-no-initial-request')
                if not lease_alive(worker.session):
                    return
                time.sleep(POLL_SEC)
        finally:
            cleanup()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cleanup', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    if args.cleanup:
        cleanup()
        return
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, head.interrupted)
    run()


if __name__ == '__main__':
    main()
