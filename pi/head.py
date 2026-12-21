import argparse
from dataclasses import dataclass
import fcntl
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time

DIRECTIONS = ("left", "center", "right")
HOLD_SEC = 1.0
LOOK_SETTLE_SEC = 0.35
LOOK_CAPTURE_TIMEOUT_SEC = 4.0
LOOK_MIN_REMAINING_SEC = 5.0
LOOK_MAX_LIFETIME_SEC = 9.0
MAX_LIFETIME_SEC = 5.0
MIN_REMAINING_SEC = 1.6
CHIP = Path('/sys/class/pwm/pwmchip0')
CHANNEL = CHIP / 'pwm1'
CHIP_REAL = '/sys/devices/platform/soc/fe20c000.pwm/pwm/pwmchip0'
PROFILE = Path(__file__).with_name('head-calibration.json')
MODEL = Path('/proc/device-tree/model')
LEGACY_SERVICE = 'motya-camera-agent.service'


class HeadError(RuntimeError):
    pass


def atomic_json(path, value):
    fd, name = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def runtime_dir():
    base = Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}'))
    root = base / 'vpc-head'
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise HeadError('head-runtime-permissions')
    return root


@dataclass(frozen=True)
class Calibration:
    left: int
    center: int
    right: int
    hold_position: bool = False

    @classmethod
    def load(cls, path=None):
        data = json.loads(Path(path or PROFILE).read_text())
        values = [data.get(k) for k in ('min_us', 'neutral_us', 'max_us')]
        if any(type(v) is not int for v in values) or not 1400 <= values[0] < values[1] < values[2] <= 1600:
            raise HeadError('head-calibration-outside-verified-envelope')
        if data.get('gpio_bcm') != 13 or data.get('period_us') != 20000:
            raise HeadError('head-calibration-pin-or-period')
        if data.get('direction_convention_calibrated') is not True or data.get('direction_reference') != 'observer_facing_robot':
            raise HeadError('head-direction-not-calibrated')
        mapping = data.get('direction_mapping_us') or {}
        if mapping.get('left') != values[0] or mapping.get('right') != values[2] or mapping.get('center', mapping.get('centre')) != values[1]:
            raise HeadError('head-direction-map-mismatch')
        hold = data.get('hold_position', False)
        if type(hold) is not bool:
            raise HeadError('head-hold-setting-invalid')
        return cls(*values, hold_position=hold)

    def pulse(self, direction):
        if direction not in DIRECTIONS:
            raise HeadError('head-direction-invalid')
        return getattr(self, direction)

    def idle_pulse(self, direction):
        # Для автоповоротов оставляем узкий диапазон даже при расширенной ручной калибровке.
        if self.center != 1500:
            raise HeadError('head-idle-center-not-verified')
        pulse = self.pulse(direction)
        return max(1425, min(1575, pulse))


def fresh(expires_at, minimum=MIN_REMAINING_SEC, maximum=MAX_LIFETIME_SEC):
    if type(expires_at) not in (int, float) or not math.isfinite(expires_at):
        raise HeadError('head-command-deadline-invalid')
    remaining = expires_at - time.time()
    if remaining < minimum or remaining > maximum:
        raise HeadError('head-command-expired-or-clock-skew')


def legacy_inactive():
    p = subprocess.run(['systemctl', 'show', LEGACY_SERVICE, '-p', 'LoadState', '-p', 'ActiveState'],
                       capture_output=True, text=True, timeout=2)
    props = dict(line.split('=', 1) for line in p.stdout.splitlines() if '=' in line)
    if p.returncode or props.get('ActiveState') not in ('inactive', 'failed'):
        raise HeadError('head-other-controller-active-or-status-unavailable')
    return True


def hardware_ready():
    model = MODEL.read_text().strip('\0')
    if not model.startswith('Raspberry Pi 4 Model B') or str(CHIP.resolve()) != CHIP_REAL:
        raise HeadError('head-unexpected-hardware')
    if (CHIP / 'npwm').read_text().strip() != '2' or CHANNEL.exists():
        raise HeadError('head-pwm-busy-or-unexpected')
    p = subprocess.run(['pinctrl', 'get', '13'], capture_output=True, text=True, timeout=1)
    if p.returncode or 'GPIO13 = PWM0_1' not in p.stdout:
        raise HeadError('head-pinmux-invalid')
    if not os.access(CHIP / 'export', os.W_OK):
        raise HeadError('head-pwm-permission')


def invocation():
    value = os.environ.get('INVOCATION_ID', '')
    if not re.fullmatch(r'[0-9a-f]{32}', value):
        raise HeadError('head-worker-requires-systemd')
    return value


def cleanup(direction, discard_photo=False):
    owner_path = runtime_dir() / 'owner.json'
    if not owner_path.exists():
        return
    owner = json.loads(owner_path.read_text())
    if owner.get('invocation') != invocation() or owner.get('direction') != direction:
        return  # A failed competing instance must not stop the current owner.
    if owner.get('chip') != str(CHIP) or owner.get('channel') != 1:
        raise HeadError('head-owner-invalid')
    if CHANNEL.exists():
        (CHANNEL / 'enable').write_text('0')
        (CHIP / 'unexport').write_text('1')
    if CHANNEL.exists():
        raise HeadError('head-pwm-cleanup-failed')
    if discard_photo and owner.get('image_name'):
        name = owner['image_name']
        if not re.fullmatch(r'image\.look\.' + direction + r'\.[0-9a-f]{32}\.jpg', name):
            raise HeadError('head-owned-photo-name-invalid')
        (runtime_dir() / name).unlink(missing_ok=True)
    owner_path.unlink()


def interrupted(signum, frame):
    raise SystemExit(128 + signum)


def worker(direction, mode='turn'):
    if direction not in DIRECTIONS:
        raise HeadError('head-direction-invalid')
    if mode not in ('turn', 'look'):
        raise HeadError('head-mode-invalid')
    cycle = invocation()
    root = runtime_dir()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, interrupted)
    with (root / 'pwm.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (root / 'owner.json').exists():
            raise HeadError('head-owner-already-exists')
        calibration = Calibration.load()
        pulse = calibration.pulse(direction)
        legacy_inactive()
        hardware_ready()
        key = f'look.{direction}' if mode == 'look' else direction
        request_path = root / f'request.{key}.json'
        request = json.loads(request_path.read_text())
        keys = {'command_id', 'nonce', 'direction', 'expires_at'} | ({'rotate'} if mode == 'look' else set())
        if set(request) != keys or request['direction'] != direction:
            raise HeadError('head-request-invalid')
        if not re.fullmatch(r'[a-zA-Z0-9_.-]{1,32}', str(request['command_id'])) or not re.fullmatch(r'[0-9a-f]{32}', str(request['nonce'])):
            raise HeadError('head-request-id-invalid')
        minimum = LOOK_MIN_REMAINING_SEC if mode == 'look' else MIN_REMAINING_SEC
        maximum = LOOK_MAX_LIFETIME_SEC if mode == 'look' else MAX_LIFETIME_SEC
        fresh(request['expires_at'], minimum, maximum)
        if mode == 'look' and (type(request['rotate']) is not int or request['rotate'] not in (0, 180)):
            raise HeadError('head-camera-rotation-invalid')
        image_path = root / f'image.look.{direction}.{request["nonce"]}.jpg' if mode == 'look' else None
        request_path.unlink()  # A restart cannot replay this request.
        exported = False
        captured = False
        held_ms = 1000
        try:
            (CHIP / 'export').write_text('1')
            exported = True
            owner = {'invocation': cycle, 'direction': direction, 'chip': str(CHIP), 'channel': 1}
            if image_path is not None:
                owner['image_name'] = image_path.name
            atomic_json(root / 'owner.json', owner)
            until = time.monotonic() + 0.5
            while not all(os.access(CHANNEL / name, os.W_OK) for name in ('enable', 'polarity', 'period', 'duty_cycle')):
                if time.monotonic() >= until:
                    raise HeadError('head-pwm-permissions-timeout')
                time.sleep(0.01)
            needed = LOOK_SETTLE_SEC + LOOK_CAPTURE_TIMEOUT_SEC + 0.05 if mode == 'look' else HOLD_SEC + 0.05
            fresh(request['expires_at'], needed, maximum)
            expected = {'enable': '0', 'polarity': 'normal', 'period': '20000000',
                        'duty_cycle': str(pulse * 1000)}
            for name, value in expected.items():
                (CHANNEL / name).write_text(value)
            if any((CHANNEL / name).read_text().strip() != value for name, value in expected.items()):
                raise HeadError('head-pwm-readback-failed')
            (CHANNEL / 'enable').write_text('1')
            if (CHANNEL / 'enable').read_text().strip() != '1':
                raise HeadError('head-pwm-enable-failed')
            if mode == 'look':
                from camera import take_photo, read_jpeg
                enabled_at = time.monotonic()
                time.sleep(LOOK_SETTLE_SEC)
                # The whole camera operation is inside the PWM-on interval.
                take_photo(image_path, request['rotate'], timeout_sec=LOOK_CAPTURE_TIMEOUT_SEC)
                read_jpeg(image_path)
                if (CHANNEL / 'enable').read_text().strip() != '1':
                    raise HeadError('head-photo-not-held')
                held_ms = round((time.monotonic() - enabled_at) * 1000)
                captured = True
            else:
                time.sleep(HOLD_SEC)
        finally:
            try:
                if (root / 'owner.json').exists():
                    cleanup(direction)
                elif exported and CHANNEL.exists():
                    (CHANNEL / 'enable').write_text('0')
                    (CHIP / 'unexport').write_text('1')
            finally:
                if image_path is not None and not captured:
                    image_path.unlink(missing_ok=True)
        data = {'direction': direction, 'pulse_us': pulse, 'held_ms': held_ms,
                'pwm_off': True, 'position_measured': False,
                'direction_reference': 'observer_facing_robot'}
        result = {'command_id': request['command_id'], 'nonce': request['nonce'], 'data': data}
        if image_path is not None:
            data['captured_while_held'] = True
            result['image_file'] = image_path.name
        try:
            atomic_json(root / f'result.{key}.json', result)
        except BaseException:
            if image_path is not None:
                image_path.unlink(missing_ok=True)
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--worker', choices=DIRECTIONS)
    group.add_argument('--look', choices=DIRECTIONS)
    group.add_argument('--cleanup', choices=DIRECTIONS)
    args = parser.parse_args()
    os.umask(0o077)
    if args.cleanup:
        cleanup(args.cleanup, discard_photo=True)
    elif args.look:
        worker(args.look, mode='look')
    else:
        worker(args.worker)


if __name__ == '__main__':
    main()
