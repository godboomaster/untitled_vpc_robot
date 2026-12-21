"""Автоповороты выполняются, когда ядро ответило без команд."""
from collections import deque
import logging
import random
import re
import time
import uuid

from head_idle_settings import Settings, load_settings

PATTERNS = (('right', 'center'), ('right', 'left', 'center'))
log = logging.getLogger('device')


class IdleHead:
    def __init__(self, turn, body_status, *, release=None, clock=None, rng=None, settings_loader=None):
        self.turn = turn
        self.release = release
        self.body_status = body_status
        self.clock = clock or time.monotonic
        self.rng = rng or random.SystemRandom()
        self.settings_loader = settings_loader or load_settings
        self.settings = Settings()
        self.settings_error = False
        self.connected = False
        self.session = None
        self.next_check = None
        self.plan = deque()
        self.displaced = False

    def reset(self):
        self.session = None
        self.next_check = None
        self.plan.clear()
        self.displaced = False

    @property
    def interval_sec(self):
        return self.settings.interval_minutes * 60.0

    def reload_settings(self):
        try:
            settings = self.settings_loader().validate()
        except (OSError, ValueError):
            if not self.settings_error:
                log.exception('Не удалось прочитать настройки автоповоротов; сохранены последние корректные значения')
            self.settings_error = True
            return
        self.settings_error = False
        if settings != self.settings:
            self.settings = settings
            self.next_check = self.clock() + self.interval_sec if self.next_check is not None else None
            # Если настройки поменялись во время поворота, возвращаем голову в центр.
            self.plan.clear()
            if self.displaced:
                self.plan.append('center')
            log.info('Настройки автоповоротов: каждые %s мин, вероятность %s%%',
                     settings.interval_minutes, settings.probability_percent)

    def sync(self):
        self.reload_settings()
        body = self.body_status()
        if (not self.connected or not isinstance(body, dict) or body.get('state') != 'awake'
                or not isinstance(body.get('session'), str) or re.fullmatch(r'[0-9a-f]{32}', body['session']) is None):
            self.reset()
            return False
        if self.session != body.get('session'):
            self.reset()
            self.session = body['session']
        if self.next_check is None:
            self.next_check = self.clock() + self.interval_sec
        return True

    def connection_ok(self):
        self.connected = True
        self.sync()

    def connection_lost(self):
        self.connected = False
        self.reset()

    def poll_wait(self, maximum):
        if not self.sync():
            return maximum
        return 0 if self.plan else min(maximum, max(0, self.next_check - self.clock()))

    def move(self, direction):
        if not self.sync():
            raise RuntimeError('idle-body-not-awake-or-connected')
        self.turn({'direction': direction, 'expires_at': time.time() + 4,
                   '_body_session': self.session}, command_id='idle-' + uuid.uuid4().hex[:24])
        self.displaced = direction != 'center'

    def before_command(self, action):
        restore = self.displaced and action not in {'head.turn', 'head.look', 'body.sleep', 'robot.poweroff'}
        self.plan.clear()
        self.displaced = False
        self.next_check = self.clock() + self.interval_sec if self.sync() else None
        if restore:
            self.move('center')

    def tick(self):
        if not self.sync():
            return
        if not self.plan:
            if self.clock() < self.next_check:
                return
            self.next_check = self.clock() + self.interval_sec
            if self.rng.random() >= self.settings.probability_percent / 100:
                log.info('Автодвижение головы: пропуск; следующая проверка через %s с', self.interval_sec)
                return
            self.plan.extend(self.rng.choice(PATTERNS))
            log.info('Автодвижение головы: %s', ' -> '.join(self.plan))
        try:
            self.move(self.plan.popleft())
        except Exception:
            self.plan.clear()
            self.displaced = False
            self.next_check = self.clock() + self.interval_sec
            if self.release is not None:
                try:
                    self.release()
                except Exception:
                    log.exception('Не удалось освободить голову после ошибки автодвижения')
            log.exception('Автодвижение головы остановлено')
