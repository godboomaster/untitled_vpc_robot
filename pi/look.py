"""Снимок с камеры Pi → ядро virtual-persona-core → ответ персоны.

Запуск на Pi:
    VPC_CORE_URL=http://<адрес ядра>:8000 VPC_TOKEN=<API_TOKEN ядра> python3 look.py "что ты видишь?"

Кадр уходит в /api/chat с image_source=camera: его смотрит только локальная
модель ядра (Ollama), модели персоны достаётся текстовое описание.
Снимок остаётся в ~/vpc-robot/shots — его можно забрать на компьютер scp.
"""

import argparse
import base64
import os
import subprocess
import sys
import time
from pathlib import Path

import requests

SHOTS_DIR = Path.home() / "vpc-robot" / "shots"


def take_photo(path: Path, rotate: int = 0) -> None:
    # rpicam-still идёт с системой (picamera2 на Lite нет). -t 1500 — камера
    # успевает подстроить яркость; 1600 по длинной стороне, как камера веба
    cmd = ["rpicam-still", "-n", "-t", "1500", "--width", "1600", "--height", "1200",
           "-q", "85", "-o", str(path)]
    if rotate:
        cmd += ["--rotation", str(rotate)]
    subprocess.run(cmd, check=True, capture_output=True, timeout=30)


def ask_core(url: str, token: str, persona: str, question: str, jpeg: bytes) -> dict:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    resp = requests.post(
        f"{url.rstrip('/')}/api/chat",
        json={
            "persona": persona,
            "message": question,
            "user_id": "robot",
            "image": base64.b64encode(jpeg).decode(),
            "image_source": "camera",
        },
        headers=headers,
        # Локальная модель смотрит кадр до 2 минут, потом отвечает персона
        timeout=300,
    )
    if resp.status_code != 200:
        try:
            detail = resp.json().get("detail")
        except ValueError:
            detail = resp.text[:300]
        raise RuntimeError(f"ядро ответило {resp.status_code}: {detail}")
    return resp.json()


def main() -> int:
    parser = argparse.ArgumentParser(description="Снять кадр и спросить персону, что на нём")
    parser.add_argument("question", nargs="?", default="Что ты видишь?")
    parser.add_argument("--persona", default=os.getenv("VPC_PERSONA", "connor"))
    parser.add_argument("--rotate", type=int, default=0, choices=[0, 180],
                        help="180 — камера стоит вверх ногами")
    args = parser.parse_args()

    url = os.getenv("VPC_CORE_URL")
    if not url:
        print("Нет адреса ядра: задайте VPC_CORE_URL, например http://192.168.1.199:8000")
        return 2

    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    shot = SHOTS_DIR / time.strftime("%Y%m%d-%H%M%S.jpg")
    print("Снимаю…")
    take_photo(shot, args.rotate)
    print(f"Кадр: {shot} ({shot.stat().st_size // 1024} КБ). Спрашиваю {args.persona}…")

    started = time.monotonic()
    try:
        answer = ask_core(url, os.getenv("VPC_TOKEN", ""), args.persona,
                          args.question, shot.read_bytes())
    except requests.ConnectionError:
        print(f"Ядро не отвечает по {url}: оно запущено и слушает сеть (API_HOST=0.0.0.0)?")
        return 1
    except (requests.Timeout, RuntimeError) as e:
        print(f"Ошибка: {e}")
        return 1

    print(f"\n{args.persona} ({time.monotonic() - started:.0f} с):")
    for part in [answer["reply"], *answer.get("extra_messages", [])]:
        print(part)
    return 0


if __name__ == "__main__":
    sys.exit(main())
