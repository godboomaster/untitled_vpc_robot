"""Адреса ядра для Pi: сначала по USB-проводу, потом по Wi-Fi.

VPC_CORE_URL — один адрес или несколько через запятую, в порядке попыток.
Имя *.local (имя компьютера с ядром) Pi ищет
через avahi в каждой своей сети отдельно — сначала на USB-проводе (usb0),
потом в остальных. Так к ядру Pi идёт по проводу, а без него — по Wi-Fi, и
адрес компьютера на проводе (169.254.x.x он выбирает сам) знать не нужно.
"""

import json
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

NET = Path("/sys/class/net")
# Сколько avahi ищет имя в одной сети; не нашёл — значит, там его нет
RESOLVE_TIMEOUT_SEC = 2


def interfaces() -> list[str]:
    # Сети, где сейчас есть связь; USB-провод первым
    names = [d.name for d in sorted(NET.iterdir())
             if d.name != "lo" and (d / "operstate").read_text().strip() == "up"]
    return sorted(names, key=lambda n: not n.startswith("usb"))


def resolve(host: str, iface: str) -> str | None:
    # IPv4-адрес имени в одной сети. Через avahi напрямую: системный поиск
    # имён (getent, requests) на Pi .local не находит, да и сеть не выбирает
    index = (NET / iface / "ifindex").read_text().strip()
    try:
        out = subprocess.run(
            ["busctl", "--json=short", f"--timeout={RESOLVE_TIMEOUT_SEC}", "call",
             "org.freedesktop.Avahi", "/", "org.freedesktop.Avahi.Server",
             "ResolveHostName", "iisiu", index, "0", host, "0", "0"],
            capture_output=True, text=True, timeout=RESOLVE_TIMEOUT_SEC + 3)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    # {"type":"iisisu","data":[ifindex, протокол, имя, протокол адреса, адрес, флаги]}
    return json.loads(out.stdout)["data"][4]


def core_urls(spec: str) -> list[tuple[str, str]]:
    """Адреса ядра в порядке попыток: [(url, сеть)], сеть — "usb0", "wlan0" или ""."""
    urls = []
    for url in (u.strip().rstrip("/") for u in spec.split(",")):
        if not url:
            continue
        parts = urlsplit(url)
        host = parts.hostname or ""
        found = False
        if host.endswith(".local"):
            port = f":{parts.port}" if parts.port else ""
            for iface in interfaces():
                ip = resolve(host, iface)
                if ip:
                    urls.append((parts._replace(netloc=ip + port).geturl(), iface))
                    found = True
        if not found:
            urls.append((url, ""))
    unique = {}
    for url, iface in urls:
        unique.setdefault(url, iface)
    return list(unique.items())


def describe(iface: str) -> str:
    if iface.startswith("usb"):
        return f"по проводу ({iface})"
    if iface.startswith("wlan"):
        return f"по Wi-Fi ({iface})"
    return f"через {iface}" if iface else ""
