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
"""

import base64
import logging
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


def snapshot(args: dict) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "shot.jpg"
        take_photo(path, int(args.get("rotate") or os.getenv("VPC_ROTATE") or 0))
        return {"image": base64.b64encode(path.read_bytes()).decode()}


ACTIONS = {"camera.snapshot": snapshot}


def run(core: Core, device_id: str, name: str, names: list[str]) -> None:
    hello = {"id": device_id, "name": name, "names": names, "capabilities": sorted(ACTIONS)}
    backoff = 1
    need_hello = True
    checked = time.monotonic()
    while True:
        try:
            if not need_hello and time.monotonic() - checked > BETTER_ROUTE_CHECK_SEC:
                checked = time.monotonic()
                need_hello = core.better_route()
            if need_hello:
                iface = core.connect(hello)
                log.info(f"На связи с {core.url} как «{name}» ({device_id}) {describe(iface)}".rstrip())
                need_hello = False
                backoff = 1
            resp = core.get(f"/api/devices/{device_id}/commands", {"wait": POLL_WAIT_SEC},
                            timeout=POLL_WAIT_SEC + 15)
            if resp.status_code == 404:
                need_hello = True  # ядро нас не знает (данные ядра сбросили)
                continue
            resp.raise_for_status()
            for cmd in resp.json().get("commands", []):
                execute(core, device_id, cmd)
        except requests.RequestException as e:
            # connect() сам перечисляет пути с причинами
            why = str(e) if need_hello else f"{core.url} — {reason(e)}"
            log.warning(f"Нет связи с ядром: {why}; повтор через {backoff} с")
            need_hello = True
            time.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_SEC)


def execute(core: Core, device_id: str, cmd: dict) -> None:
    action = cmd.get("action")
    started = time.monotonic()
    result = {"command_id": cmd["id"], "ok": False}
    handler = ACTIONS.get(action)
    if handler is None:
        result["error"] = f"не умею «{action}»"
    else:
        try:
            result.update(handler(cmd.get("args") or {}), ok=True)
        except Exception as e:
            result["error"] = f"{e.__class__.__name__}: {e}"[:500]
    log.info(f"{action}: {'готово' if result['ok'] else result['error']} "
             f"за {time.monotonic() - started:.1f} с")
    accepted = core.post(f"/api/devices/{device_id}/result", result).get("ok")
    if not accepted:
        log.info(f"{action}: ядро уже не ждало итог")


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
