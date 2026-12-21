import logging
import subprocess
from pathlib import Path

MAX_JPEG_BYTES = 4 * 1024 * 1024
TUNING_FILE = Path(__file__).with_name('camera-tuning.json')


def take_photo(path: Path, rotate: int = 0, *, timeout_sec: float = 30) -> None:
    if rotate not in (0, 180):
        raise ValueError('camera-rotation-invalid')
    cmd = ['rpicam-still', '-n', '-t', '1500', '--width', '1600', '--height', '1200',
           '-q', '85', '-o', str(path)]
    if TUNING_FILE.is_file():
        cmd += ['--tuning-file', str(TUNING_FILE.resolve())]
    if rotate:
        cmd += ['--rotation', str(rotate)]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=timeout_sec)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
        detail = error.stderr or b''
        if isinstance(detail, bytes):
            detail = detail.decode('utf-8', errors='replace')
        if detail:
            logging.getLogger(__name__).warning('Camera capture failed: %s', detail[-3500:].strip())
        raise


def read_jpeg(path: Path) -> bytes:
    if not 4 <= path.stat().st_size <= MAX_JPEG_BYTES:
        raise ValueError('camera-image-size-invalid')
    image = path.read_bytes()
    if not image.startswith(b'\xff\xd8') or not image.endswith(b'\xff\xd9'):
        raise ValueError('camera-image-incomplete')
    return image
