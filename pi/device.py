"""Pi как устройство ядра virtual-persona-core: ждёт команды и выполняет их.

Ядро само к Pi не обращается — Pi держит долгий запрос к ядру
(GET /api/devices/<id>/commands) и отвечает итогом. Так в чате можно
спросить «что видит робот?»: ядро попросит снимок, его посмотрит локальная
модель, а персона ответит текстом и пришлёт кадр.

Запуск на Pi:
    VPC_CORE_URL=http://<имя компьютера>.local:8000 VPC_TOKEN=<API_TOKEN ядра> python3 device.py

К ядру Pi идёт по USB-проводу, если он есть, иначе по Wi-Fi (core_addr.py);
пропала связь — пробует пути заново, воткнули провод — переходит на него.

Команды:
    camera.snapshot — кадр с камеры (JPEG).
    head.turn — поворот с опциональным удержанием, только при VPC_HEAD_ENABLED=1.
    head.look — снимок при удержании повёрнутой головы; режим задаёт калибровка.
    robot.poweroff — штатное выключение Pi, только при VPC_POWEROFF_ENABLED=1.
"""

import base64
import logging
from functools import partial
import os
import re
import socket
import sys
import tempfile
import time
from pathlib import Path

import requests

from core_addr import core_urls, describe
from look import take_photo

log = logging.getLogger("device")

# Сколько ждать команду в одном запросе (ядро держит не дольше 60 с)
POLL_WAIT_SEC = 25
# Пауза после ошибки связи растёт до этого предела
MAX_BACKOFF_SEC = 30
# Не ответил за столько — по этому пути ядра нет, пробуем следующий
CONNECT_TIMEOUT_SEC = 3
# Как часто проверять, не появился ли путь лучше текущего (воткнули провод)
BETTER_ROUTE_CHECK_SEC = 60


def reason(e: requests.RequestException) -> str:
    if isinstance(e, requests.HTTPError) and e.response is not None:
        return f"HTTP {e.response.status_code}"
    if isinstance(e, requests.Timeout):
        return "не отвечает"
    errno = re.search(r"\[Errno -?\d+\] ([^'\")]+)", str(e))
    return f"нет связи ({errno.group(1)})" if errno else "нет связи"


class Core:
    def __init__(self, spec: str, token: str):
        self.spec = spec
        self.url = ""
        self.session = requests.Session()
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"

    def connect(self, hello: dict) -> str:
        # Представиться по первому пути, где ядро отвечает; вернуть сеть пути
        tried = []
        for url, iface in core_urls(self.spec):
            try:
                resp = self.session.post(f"{url}/api/devices/hello", json=hello,
                                         timeout=(CONNECT_TIMEOUT_SEC, 30))
                resp.raise_for_status()
            except requests.RequestException as e:
                tried.append(f"{url} — {reason(e)}")
                continue
            self.url = url
            return iface
        raise requests.ConnectionError("; ".join(tried) or f"не нашёл адрес ядра в «{self.spec}»")

    def better_route(self) -> bool:
        # Первый путь сейчас не тот, по которому мы на связи (Wi-Fi, а провод воткнули позже)
        urls = core_urls(self.spec)
        return bool(urls) and urls[0][0] != self.url

    def post(self, path: str, body: dict, timeout: float = 30) -> dict:
        resp = self.session.post(f"{self.url}{path}", json=body,
                                 timeout=(CONNECT_TIMEOUT_SEC, timeout))
        resp.raise_for_status()
        return resp.json()

    def get(self, path: str, params: dict, timeout: float) -> requests.Response:
        return self.session.get(f"{self.url}{path}", params=params,
                                timeout=(CONNECT_TIMEOUT_SEC, timeout))


def snapshot(args: dict, *, command_id=None, timeout_sec=30) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "shot.jpg"
        take_photo(path, int(args.get("rotate") or os.getenv("VPC_ROTATE") or 0), timeout_sec=timeout_sec)
        return {"image": base64.b64encode(path.read_bytes()).decode()}


ACTIONS = {"camera.snapshot": snapshot}


def configured_actions() -> dict:
    actions = dict(ACTIONS)
    head = None
    watch = None
    if os.getenv('VPC_POWEROFF_ENABLED') == '1':
        try:
            from power import PowerController
            power = PowerController()
            power.ready()
        except Exception as error:
            log.warning('Выключение Pi недоступно: %s; остальные функции сохранены', error)
        else:
            actions['robot.poweroff'] = power.shutdown
    if os.getenv("VPC_HEAD_ENABLED") == "1":
        try:
            from head_client import HeadController
            head = HeadController()
            calibration = head.ready()
        except Exception as error:
            log.warning("Управление головой недоступно: %s; камера продолжает работать", error)
        else:
            actions["head.turn"] = head.turn
            if calibration.hold_position and os.getenv('VPC_BODY_ENABLED') == '1':
                actions['head.position'] = head.position
            try:
                head.ready(mode='look')
            except Exception as error:
                log.warning('Снимок с поворотом недоступен: %s; обычные повороты сохранены', error)
            else:
                actions['head.look'] = head.look
    if os.getenv('VPC_HEAD_IDLE_ENABLED') == '1':
        try:
            if head is None or os.getenv('VPC_BODY_ENABLED') != '1':
                raise RuntimeError('idle-head-requires-body-and-head')
            calibration = head.ready()
            if not calibration.hold_position:
                raise RuntimeError('idle-head-requires-held-mode')
            calibration.idle_pulse('left')
            calibration.idle_pulse('right')
            actions['_head_idle'] = head.idle_turn
        except Exception as error:
            log.warning('Автодвижения головы недоступны: %s', error)
    if os.getenv('VPC_BODY_ENABLED') == '1':
        from body import BodyController
        actions['camera.snapshot'] = partial(snapshot, timeout_sec=4)
        try:
            from camera import read_jpeg
            from table_watch import TableWatch
        except ImportError as error:
            log.warning('Наблюдение за столом недоступно: %s', error)
        else:
            def capture_watch_frame():
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / 'watch.jpg'
                    take_photo(path, int(os.getenv('VPC_ROTATE') or 0), timeout_sec=4)
                    return read_jpeg(path)
            watch = TableWatch(capture_watch_frame, head.held_direction if "head.position" in actions else None)
            actions['camera.watch'] = watch.command
            actions['camera.watch_object'] = partial(watch.command, object_mode=True)
        actions = BodyController(head_enabled='head.turn' in actions,
                                 forget_photos=head.forget_photos if head else None).wrap(actions)
    idle_turn = actions.pop('_head_idle', None)
    return RuntimeActions(actions, head, idle_turn, watch) if head is not None or watch is not None else actions


class RuntimeActions(dict):
    def __init__(self, actions, head, idle_turn=None, watch=None):
        super().__init__(actions)
        status = getattr(actions, 'body_status', None)
        if status is not None:
            self.body_status = status
        self.watch = watch
        self._head = head
        self.idle = None
        if idle_turn is not None and status is not None:
            from head_idle import IdleHead
            self.idle = IdleHead(idle_turn, status, release=getattr(head, 'release', None))
        self.on_connection_ok = self.connection_ok
        self.on_connection_lost = self.connection_lost

    def connection_ok(self):
        callback = getattr(self._head, 'keepalive', None)
        try:
            healthy = callback() if callback is not None else True
        except Exception:
            if self.idle is not None:
                self.idle.connection_lost()
            raise
        if healthy is False and self.watch is not None:
            self.watch.clear()
        if self.idle is not None:
            if healthy is False:
                self.idle.connection_lost()
            self.idle.connection_ok()

    def connection_lost(self):
        if self.watch is not None:
            self.watch.clear()
        if self.idle is not None:
            self.idle.connection_lost()
        callback = getattr(self._head, 'release', None)
        if callback is not None:
            callback()

    def poll_wait(self, maximum):
        if self.watch is not None and self.watch.active():
            return maximum
        return self.idle.poll_wait(maximum) if self.idle is not None else maximum

    def idle_tick(self):
        if self.watch is not None and self.watch.active():
            return
        if self.idle is not None:
            self.idle.tick()


def transport(actions, connected):
    callback = getattr(actions, 'on_connection_ok' if connected else 'on_connection_lost', None)
    if callback is not None:
        try:
            callback()
        except Exception:
            log.exception('Head connection cleanup/keepalive failed')


def run(core: Core, device_id: str, name: str, names: list[str], actions=None) -> None:
    actions = configured_actions() if actions is None else actions
    hello = {"id": device_id, "name": name, "names": names, "capabilities": sorted(actions)}
    backoff = 1
    need_hello = True
    checked = time.monotonic()
    try:
        while True:
            try:
                if not need_hello and time.monotonic() - checked > BETTER_ROUTE_CHECK_SEC:
                    checked = time.monotonic()
                    need_hello = core.better_route()
                if need_hello:
                    watch = getattr(actions, "watch", None)
                    if watch is not None:
                        watch.clear()
                    body_status = getattr(actions, 'body_status', None)
                    if body_status is not None:
                        hello['body'] = body_status()
                    iface = core.connect(hello)
                    log.info(f"На связи с {core.url} как «{name}» ({device_id}) {describe(iface)}".rstrip())
                    transport(actions, True)
                    need_hello = False
                    backoff = 1
                wait = actions.poll_wait(POLL_WAIT_SEC) if hasattr(actions, 'poll_wait') else POLL_WAIT_SEC
                resp = core.get(f"/api/devices/{device_id}/commands", {"wait": wait},
                                timeout=wait + 15)
                if resp.status_code == 404:
                    transport(actions, False)
                    need_hello = True  # ядро нас не знает (данные ядра сбросили)
                    continue
                resp.raise_for_status()
                transport(actions, True)
                commands = resp.json().get("commands", [])
                if not commands and hasattr(actions, 'idle_tick'):
                    actions.idle_tick()
                for cmd in commands:
                    if execute(core, device_id, cmd, actions):
                        return
            except requests.RequestException as e:
                transport(actions, False)
                # connect() сам перечисляет пути с причинами
                why = str(e) if need_hello else f"{core.url} — {reason(e)}"
                log.warning(f"Нет связи с ядром: {why}; повтор через {backoff} с")
                need_hello = True
                time.sleep(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF_SEC)
    finally:
        transport(actions, False)


def execute(core: Core, device_id: str, cmd: dict, actions=None) -> bool:
    action = cmd.get("action")
    started = time.monotonic()
    result = {"command_id": cmd["id"], "ok": False}
    handler = (ACTIONS if actions is None else actions).get(action)
    if handler is None:
        result["error"] = f"не умею «{action}»"
    else:
        try:
            watch = getattr(actions, 'watch', None)
            if watch is not None and action in {'head.turn', 'head.look', 'body.sleep', 'robot.poweroff'}:
                watch.clear()
            idle = getattr(actions, 'idle', None)
            if idle is not None and action != 'head.position':
                idle.before_command(action)
            result.update(handler(cmd.get("args") or {}, command_id=cmd["id"]), ok=True)
            if idle is not None and action in {'head.turn', 'head.look'} and isinstance(result.get('data'), dict):
                result['data'] = dict(result['data'], idle_enabled=True)
        except Exception as e:
            result["error"] = f"{e.__class__.__name__}: {e}"[:500]
    log.info(f"{action}: {'готово' if result['ok'] else result['error']} "
             f"за {time.monotonic() - started:.1f} с")
    body_status = getattr(actions, 'body_status', None)
    if body_status is not None:
        result['body'] = body_status()
    shutting_down = action == 'robot.poweroff' and result['ok']
    try:
        options = {'timeout': 3} if shutting_down else {}
        accepted = core.post(f"/api/devices/{device_id}/result", result, **options).get("ok")
    except requests.RequestException:
        if not shutting_down:
            raise
        # Даже если подтверждение потерялось, logind уже принял команду.
        log.warning('Pi приняла выключение, но подтверждение ядру не доставлено')
        accepted = False
    transport(actions, bool(accepted))
    if not accepted:
        log.info(f"{action}: ядро уже не ждало итог")
    if shutting_down:
        try:
            core.post(f'/api/devices/{device_id}/bye', {}, timeout=2)
        except requests.RequestException:
            pass
    return shutting_down


def main() -> int:
    logging.basicConfig(format="%(asctime)s %(message)s", datefmt="%H:%M:%S", level=logging.INFO)
    url = os.getenv("VPC_CORE_URL")
    if not url:
        print("Нет адреса ядра: задайте VPC_CORE_URL, например http://computer.local:8000")
        return 2
    name = os.getenv("VPC_DEVICE_NAME", "Робот")
    # Как к устройству обращаются в чате: «что видит робот?», «what does the robot see?»
    names = [n.strip() for n in os.getenv("VPC_DEVICE_NAMES", "робот,robot").split(",") if n.strip()]
    device_id = os.getenv("VPC_DEVICE_ID") or socket.gethostname()
    try:
        run(Core(url, os.getenv("VPC_TOKEN", "")), device_id, name, names)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
