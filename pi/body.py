from collections import OrderedDict
import math
from pathlib import Path
import re
import subprocess
import sys
import uuid
import time

MODEL = Path('/proc/device-tree/model')
PROTECTED = {'camera.snapshot', 'camera.watch', 'camera.watch_object', 'head.position', 'head.turn', 'head.look', '_head_idle'}
HEAD_UNITS = {f'vpc-head-turn@{direction}.service' for direction in ('left', 'center', 'right')} | {
    f'vpc-head-look@{direction}.service' for direction in ('left', 'center', 'right')} | {'vpc-head-hold.service'}


class BodyError(RuntimeError):
    pass


def fresh(deadline, maximum=11):
    if (type(deadline) not in (int, float) or not math.isfinite(deadline)
            or not .25 <= deadline - time.time() <= maximum):
        raise BodyError('body-command-expired-or-invalid')


class BodyActions(dict):
    def __init__(self, actions, controller):
        super().__init__(actions)
        self.body_status = controller.status


class BodyController:
    def __init__(self, head_enabled=False, forget_photos=None):
        # После перезапуска прежняя сессия больше не даёт доступ к камере и приводу.
        self.state = 'asleep'
        self.session = uuid.uuid4().hex
        self.head_enabled = head_enabled
        self.forget_photos = forget_photos or (lambda: None)
        self.seen = OrderedDict()

    def status(self):
        return {'state': self.state, 'session': self.session}

    def ready(self):
        if sys.platform != 'linux' or not MODEL.read_text().rstrip('\x00\n').startswith('Raspberry Pi 4 Model B'):
            raise BodyError('body-requires-raspberry-pi-4')
        from head import legacy_inactive
        legacy_inactive()

    def stop_head(self):
        # Каждая служба освобождает свой канал PWM в ExecStopPost.
        result = subprocess.run(['systemctl', '--user', 'list-units', '--type=service',
                                 '--state=active,activating,deactivating,reloading', '--no-legend', '--plain'],
                                check=True, capture_output=True, text=True, timeout=2)
        active = sorted({line.split()[0] for line in result.stdout.splitlines() if line.split()} & HEAD_UNITS)
        if active:
            subprocess.run(['systemctl', '--user', 'stop', *active], check=True,
                           capture_output=True, text=True, timeout=3)
        from head import CHANNEL
        if CHANNEL.exists():
            raise BodyError('body-head-pwm-still-present')

    def wrap(self, actions):
        result = BodyActions(actions, self)
        for action in PROTECTED & actions.keys():
            handler = actions[action]
            def guarded(args, *, command_id, _handler=handler, _action=action):
                if not isinstance(args, dict):
                    raise BodyError('body-arguments-invalid')
                values = dict(args)
                session = values.pop('_body_session', None)
                if self.state != 'awake' or session != self.session:
                    raise BodyError('body-asleep-or-stale-session')
                if _action in {'camera.snapshot', 'camera.watch', 'camera.watch_object', 'head.position'}:
                    fresh(values.pop('_body_expires_at', None), maximum=5)
                return _handler(values, command_id=command_id)
            result[action] = guarded
        result['body.wake'] = self.wake
        result['body.sleep'] = self.sleep
        return result

    def wake(self, args, *, command_id):
        return self._change('awake', args, command_id)

    def sleep(self, args, *, command_id):
        return self._change('asleep', args, command_id)

    def _change(self, target, args, command_id):
        if (not isinstance(args, dict) or set(args) != {'expires_at', '_body_session'}
                or not isinstance(command_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', command_id)):
            raise BodyError('body-command-invalid')
        fresh(args['expires_at'])
        fingerprint = (target, args['expires_at'], args['_body_session'])
        if command_id in self.seen:
            previous = self.seen[command_id]
            if (previous['fingerprint'] != fingerprint or previous['result'] is None
                    or previous['result']['data']['session'] != self.session):
                raise BodyError('body-command-already-handled-no-retry')
            return previous['result']
        if args['_body_session'] != self.session:
            raise BodyError('body-stale-session')
        self.seen[command_id] = {'fingerprint': fingerprint, 'result': None}
        while len(self.seen) > 256:
            self.seen.popitem(last=False)
        if target == 'asleep':
            # Закрываем доступ до остановки привода на случай ошибки systemd.
            self.state, self.session = 'asleep', uuid.uuid4().hex
            self.forget_photos()
        self.ready()
        from head import CHANNEL
        if target == 'asleep':
            self.stop_head()
        else:
            if self.state != 'awake' and CHANNEL.exists():
                raise BodyError('body-head-pwm-already-present')
            fresh(args['expires_at'])
            if self.state != 'awake':
                self.state, self.session = 'awake', uuid.uuid4().hex
        result = {'data': {**self.status(), 'camera_enabled': target == 'awake',
                           'head_enabled': target == 'awake' and self.head_enabled,
                           'pwm_off': not CHANNEL.exists()}}
        self.seen[command_id]['result'] = result
        return result
