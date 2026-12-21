import fcntl
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time

MODEL = Path('/proc/device-tree/model')
DELAY_SEC = 10
BUS = ['/usr/bin/busctl', '--system', '--timeout=2', '--allow-interactive-authorization=no']
DEST = ['org.freedesktop.login1', '/org/freedesktop/login1',
        'org.freedesktop.login1.Manager']


class PowerError(RuntimeError):
    pass


def bus(method, *args, property=False):
    result = subprocess.run(BUS + ['get-property' if property else 'call'] + DEST + [method, *args],
                            check=True, capture_output=True, text=True, timeout=3)
    return result.stdout.strip()


def fresh(deadline):
    if (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
            or not math.isfinite(deadline) or not 0.5 <= deadline - time.time() <= 6):
        raise PowerError('expired-or-invalid-shutdown-request')


class PowerController:
    def __init__(self, state=None):
        self.state = Path(state) if state else Path.home() / '.local/state/vpc-robot/power-commands.json'

    def ready(self):
        if os.getenv('VPC_POWEROFF_ENABLED') != '1':
            raise PowerError('shutdown-disabled')
        # Защита от выключения компьютера при локальном запуске клиента.
        if sys.platform != 'linux' or not MODEL.read_text().rstrip('\x00\n').startswith('Raspberry Pi 4 Model B'):
            raise PowerError('shutdown-requires-raspberry-pi-4')

    def shutdown(self, args, *, command_id):
        if (not isinstance(args, dict) or set(args) != {'expires_at'}
                or not isinstance(command_id, str)
                or re.fullmatch(r'[A-Za-z0-9_-]{1,64}', command_id) is None):
            raise PowerError('invalid-shutdown-request')
        fresh(args['expires_at'])
        self.ready()
        # Проверяем права при получении команды, поскольку служба может запуститься до входа пользователя.
        if bus('CanPowerOff') != 's "yes"':
            raise PowerError('shutdown-not-authorized-without-password')
        self.state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.state.parent.stat()
        if self.state.parent.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise PowerError('insecure-shutdown-state-directory')
        lock_fd = os.open(self.state.with_suffix('.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(lock_fd, 'a') as lock:
            # Пока ждём блокировку, команда может устареть.
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise PowerError('shutdown-already-being-processed') from error
            seen = json.loads(self.state.read_text()) if self.state.exists() else []
            if not isinstance(seen, list) or any(not isinstance(item, str) for item in seen):
                raise PowerError('invalid-shutdown-ledger')
            if command_id in seen:
                raise PowerError('shutdown-already-requested-no-retry')
            # Сохраняем уже назначенное выключение или перезагрузку.
            scheduled = shlex.split(bus('ScheduledShutdown', property=True))
            if (len(scheduled) != 3 or scheduled[:2] != ['(st)', '']
                    or scheduled[2] not in {'0', str(2**64 - 1)}):
                raise PowerError('another-shutdown-already-scheduled')
            fresh(args['expires_at'])
            # Записываем команду до вызова D-Bus на случай потери ответа.
            fd, path = tempfile.mkstemp(dir=self.state.parent, prefix='.power-')
            try:
                with os.fdopen(fd, 'w') as output:
                    json.dump((seen + [command_id])[-256:], output)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(path, self.state)
            finally:
                Path(path).unlink(missing_ok=True)
            fresh(args['expires_at'])
            shutdown_at = time.time() + DELAY_SEC
            # После выхода клиента logind всё равно выполнит запланированное выключение.
            bus('ScheduleShutdown', 'st', 'poweroff', str(int(shutdown_at * 1_000_000)))
            return {'data': {'status': 'scheduled', 'scheduled_for': shutdown_at,
                             'platform': 'raspberry_pi_4', 'hardware_power_cut': False}}
