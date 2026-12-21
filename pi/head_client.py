import fcntl
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import uuid
import time

from head import (Calibration, DIRECTIONS, HeadError, PROFILE, atomic_json,
                  fresh, legacy_inactive, runtime_dir, LOOK_MAX_LIFETIME_SEC,
                  LOOK_MIN_REMAINING_SEC, MIN_REMAINING_SEC, MAX_LIFETIME_SEC)


class HeadController:
    def __init__(self, profile=PROFILE, state_file=None):
        self.profile = Path(profile)
        state = Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state'))
        self.state_file = Path(state_file) if state_file else state / 'vpc-robot/head-commands.json'
        self._photo_results = {}  # В журнал команд снимки не попадают.
        self._hold_session = uuid.uuid4().hex
        self._holding = None

    def forget_photos(self):
        self._photo_results.clear()

    def ready(self, mode='turn'):
        calibration = Calibration.load(self.profile)
        legacy_inactive()
        unit = 'vpc-head-hold.service' if calibration.hold_position else f'vpc-head-{mode}@right.service'
        p = subprocess.run(['systemctl', '--user', 'show', unit,
                            '-p', 'LoadState', '--value'], text=True, capture_output=True, timeout=2)
        if p.returncode or p.stdout.strip() != 'loaded':
            raise HeadError('head-worker-unit-not-installed')
        return calibration

    def turn(self, args, *, command_id):
        return self._execute(args, command_id=command_id, mode='turn')

    def idle_turn(self, args, *, command_id):
        return self._execute(args, command_id=command_id, mode='idle')

    def look(self, args, *, command_id):
        return self._execute(args, command_id=command_id, mode='look')

    def _execute(self, args, *, command_id, mode):
        if not isinstance(args, dict) or set(args) != {'direction', 'expires_at'}:
            raise HeadError('head-command-arguments-invalid')
        direction = args['direction']
        if direction not in DIRECTIONS or not isinstance(direction, str):
            raise HeadError('head-direction-invalid')
        if not isinstance(command_id, str) or not re.fullmatch(r'[a-zA-Z0-9_.-]{1,32}', command_id):
            raise HeadError('head-command-id-invalid')
        fingerprint_args = {**args, '_mode': mode} if mode != 'turn' else args
        fingerprint = hashlib.sha256(json.dumps(fingerprint_args, sort_keys=True).encode()).hexdigest()
        root = runtime_dir()
        with (root / 'dispatch.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            ledger = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
            previous = ledger.get(command_id)
            if previous:
                if previous['fingerprint'] != fingerprint:
                    raise HeadError('head-command-id-reused')
                if previous.get('data') is None:
                    raise HeadError('head-previous-result-unknown-no-retry')
                if previous['data'].get('holding') is True:
                    if not self._holding or self._holding['command_id'] != command_id or not self._holding_active():
                        raise HeadError('head-previous-hold-ended-no-retry')
                if mode == 'look':
                    if command_id in self._photo_results:
                        return self._photo_results[command_id]
                    raise HeadError('head-photo-already-executed-no-retry')
                return {'data': previous['data']}
            minimum = LOOK_MIN_REMAINING_SEC if mode == 'look' else MIN_REMAINING_SEC
            maximum = LOOK_MAX_LIFETIME_SEC if mode == 'look' else MAX_LIFETIME_SEC
            fresh(args['expires_at'], minimum, maximum)
            calibration = self.ready(mode=mode) if mode == 'look' else self.ready()
            fresh(args['expires_at'], minimum, maximum)
            if mode == 'idle' and not calibration.hold_position:
                raise HeadError('head-idle-requires-held-mode')
            rotate = int(os.getenv('VPC_ROTATE', '0')) if mode == 'look' else 0
            if rotate not in (0, 180):
                raise HeadError('head-camera-rotation-invalid')
            self.state_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            ledger[command_id] = {'fingerprint': fingerprint, 'data': None}
            ledger = dict(list(ledger.items())[-256:])
            atomic_json(self.state_file, ledger)  # При сбое после запуска повторять движение нельзя.
            nonce = uuid.uuid4().hex
            if calibration.hold_position:
                return self._execute_held(args, command_id, mode, calibration, nonce, ledger)
            request = {'command_id': command_id, 'nonce': nonce, **args}
            key = f'look.{direction}' if mode == 'look' else direction
            if mode == 'look':
                request['rotate'] = rotate
            request_path = root / f'request.{key}.json'
            result_path = root / f'result.{key}.json'
            image_path = root / f'image.look.{direction}.{nonce}.jpg' if mode == 'look' else None
            unit = f'vpc-head-{mode}@{direction}.service'
            p = subprocess.run(['systemctl', '--user', 'is-active', unit], text=True,
                               capture_output=True, timeout=1)
            if p.stdout.strip() in ('active', 'activating', 'deactivating', 'reloading'):
                raise HeadError('head-worker-already-active')
            result_path.unlink(missing_ok=True)
            atomic_json(request_path, request)
            try:
                try:
                    p = subprocess.run(['systemctl', '--user', 'start', '--wait', unit],
                                       text=True, capture_output=True, timeout=8 if mode == 'look' else 4)
                except subprocess.TimeoutExpired as exc:
                    subprocess.run(['systemctl', '--user', 'stop', unit],
                                   capture_output=True, timeout=2)
                    raise HeadError('head-worker-timeout-no-retry') from exc
                if p.returncode:
                    raise HeadError('head-worker-failed-no-retry')
                result = json.loads(result_path.read_text())
                data = result.get('data') or {}
                if (result.get('command_id') != command_id or result.get('nonce') != nonce
                        or data.get('direction') != direction or data.get('pwm_off') is not True
                        or data.get('pulse_us') != calibration.pulse(direction)):
                    raise HeadError('head-worker-result-invalid')
                response = {'data': data}
                if image_path is not None:
                    from camera import read_jpeg
                    if (result.get('image_file') != image_path.name or data.get('captured_while_held') is not True
                            or data.get('direction_reference') != 'observer_facing_robot'):
                        raise HeadError('head-photo-result-invalid')
                    response['image'] = base64.b64encode(read_jpeg(image_path)).decode()
                ledger[command_id]['data'] = data
                atomic_json(self.state_file, ledger)
                if image_path is not None:
                    self._photo_results[command_id] = response
                    while len(self._photo_results) > 4:
                        self._photo_results.pop(next(iter(self._photo_results)))
                return response
            finally:
                request_path.unlink(missing_ok=True)
                result_path.unlink(missing_ok=True)
                if image_path is not None:
                    image_path.unlink(missing_ok=True)


    def _holding_active(self):
        from head_hold import lease_alive, read_json
        from head import CHANNEL
        if not self._holding or not lease_alive(self._hold_session):
            return False
        owner = read_json(runtime_dir() / 'owner.json')
        try:
            return (isinstance(owner, dict) and owner.get('controller') == 'hold'
                    and owner.get('hold_session') == self._hold_session
                    and owner.get('nonce') == self._holding['nonce']
                    and owner.get('pulse_us') == self._holding['pulse_us']
                    and (CHANNEL / 'enable').read_text().strip() == '1'
                    and (CHANNEL / 'duty_cycle').read_text().strip() == str(self._holding['pulse_us'] * 1000))
        except OSError:
            return False

    def held_direction(self):
        if self._holding_active():
            return self._holding.get('direction')
        return None

    def position(self, args, *, command_id):
        return {'data': {'direction': self.held_direction()}}

    def keepalive(self):
        from head_hold import renew_lease, drop_lease
        if self._holding is None:
            return True
        if self._holding_active():
            renew_lease(self._hold_session)
            return True
        self._holding = None
        drop_lease(self._hold_session)
        return False

    def release(self):
        from head_hold import drop_lease
        drop_lease(self._hold_session)
        try:
            if self._holding is not None:
                subprocess.run(['systemctl', '--user', 'stop', 'vpc-head-hold.service'],
                               check=True, capture_output=True, text=True, timeout=4)
        finally:
            self._holding = None
            self.forget_photos()

    def _execute_held(self, args, command_id, mode, calibration, nonce, ledger):
        from head_hold import UNIT, LEASE_SEC, read_json, renew_lease
        root = runtime_dir()
        direction = args['direction']
        request_path = root / 'request.hold.json'
        result_path = root / f'result.hold.{nonce}.json'
        image_path = root / f'image.look.{direction}.{nonce}.jpg' if mode == 'look' else None
        owner = read_json(root / 'owner.json')
        if owner is not None and owner.get('controller') != 'hold':
            raise HeadError('head-other-owner-active')
        if owner is not None and owner.get('hold_session') != self._hold_session:
            subprocess.run(['systemctl', '--user', 'stop', UNIT], check=True,
                           capture_output=True, text=True, timeout=4)
        pulse = calibration.idle_pulse(direction) if mode == 'idle' else calibration.pulse(direction)
        self._holding = {'command_id': command_id, 'nonce': nonce, 'pulse_us': pulse,
                         'direction': direction if mode != 'idle' else None}
        request = {'command_id': command_id, 'nonce': nonce, 'mode': mode,
                   'hold_session': self._hold_session, **args}
        if mode == 'look':
            request['rotate'] = int(os.getenv('VPC_ROTATE', '0'))
        try:
            renew_lease(self._hold_session)
            atomic_json(request_path, request)
            subprocess.run(['systemctl', '--user', 'start', UNIT], check=True,
                           capture_output=True, text=True, timeout=2)
            until = time.monotonic() + (7 if mode == 'look' else 3)
            while not result_path.exists():
                if time.monotonic() >= until:
                    raise HeadError('head-hold-ack-timeout-no-retry')
                time.sleep(.02)
            result = json.loads(result_path.read_text())
            data = result.get('data') or {}
            if (result.get('command_id') != command_id or result.get('nonce') != nonce
                    or data.get('direction') != direction or data.get('pulse_us') != pulse
                    or data.get('pwm_off') is not False or data.get('holding') is not True
                    or data.get('hold_protocol') != 1 or data.get('watchdog_sec') != LEASE_SEC
                    or not self._holding_active()):
                raise HeadError('head-hold-result-invalid')
            response = {'data': data}
            if image_path is not None:
                from camera import read_jpeg
                if (result.get('image_file') != image_path.name or data.get('captured_while_held') is not True
                        or data.get('direction_reference') != 'observer_facing_robot'):
                    raise HeadError('head-photo-result-invalid')
                response['image'] = base64.b64encode(read_jpeg(image_path)).decode()
            ledger[command_id]['data'] = data
            atomic_json(self.state_file, ledger)
            if image_path is not None:
                self._photo_results[command_id] = response
                while len(self._photo_results) > 4:
                    self._photo_results.pop(next(iter(self._photo_results)))
            return response
        except BaseException:
            self.release()
            raise
        finally:
            request_path.unlink(missing_ok=True)
            result_path.unlink(missing_ok=True)
            if image_path is not None:
                image_path.unlink(missing_ok=True)


def release_managed():
    from body import HEAD_UNITS
    from head_hold import drop_lease
    from head import CHANNEL
    drop_lease()
    result = subprocess.run(['systemctl', '--user', 'list-units', '--type=service',
                             '--state=active,activating,deactivating,reloading', '--no-legend', '--plain'],
                            check=True, capture_output=True, text=True, timeout=2)
    active = sorted({line.split()[0] for line in result.stdout.splitlines() if line.split()} & HEAD_UNITS)
    if active:
        # Do not wait on dependent stop jobs from the parent's ExecStopPost.
        subprocess.run(['systemctl', '--user', 'stop', '--no-block', *active], check=True,
                       capture_output=True, text=True, timeout=2)
    until = time.monotonic() + 3.5
    while CHANNEL.exists() and time.monotonic() < until:
        time.sleep(.05)
    if CHANNEL.exists():
        raise HeadError('head-pwm-still-present-after-stop')


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Release only managed robot head workers')
    parser.add_argument('--release', required=True, action='store_true')
    parser.parse_args()
    release_managed()
