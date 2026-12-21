import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import signal
import threading
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'pi'))
import head
import head_client
import device


@pytest.fixture(autouse=True)
def restore_signal_handlers():
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    yield
    for sig, handler in previous.items():
        signal.signal(sig, handler)


@pytest.fixture
def profile(tmp_path, monkeypatch):
    path = tmp_path / 'head-calibration.json'
    head.atomic_json(path, {'min_us': 1400, 'neutral_us': 1500, 'max_us': 1600,
                           'gpio_bcm': 13, 'period_us': 20000,
                           'direction_convention_calibrated': True,
                           'direction_reference': 'observer_facing_robot',
                           'direction_mapping_us': {'left': 1400, 'centre': 1500, 'right': 1600}})
    monkeypatch.setattr(head, 'PROFILE', path)
    runtime = tmp_path / 'runtime'
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(runtime))
    monkeypatch.setenv('INVOCATION_ID', 'a' * 32)
    return path


@pytest.fixture
def controller(profile, tmp_path, monkeypatch):
    client = head_client.HeadController(profile, tmp_path / 'state/commands.json')
    monkeypatch.setattr(client, 'ready', lambda **kw: head.Calibration.load(profile))
    calls = []

    def run(args, **kwargs):
        if 'is-active' in args:
            return subprocess.CompletedProcess(args, 3, 'inactive\n', '')
        if 'start' in args:
            direction = args[-1].split('@')[1].split('.')[0]
            is_look = args[-1].startswith('vpc-head-look@')
            calls.append('look:' + direction if is_look else direction)
            root = head.runtime_dir()
            key = 'look.' + direction if is_look else direction
            request = json.loads((root / f'request.{key}.json').read_text())
            result = {
                'command_id': request['command_id'], 'nonce': request['nonce'],
                'data': {'direction': direction, 'pulse_us': client.ready().pulse(direction),
                         'pwm_off': True, 'held_ms': 1000, 'position_measured': False}}
            if is_look:
                image = root / f'image.look.{direction}.{request["nonce"]}.jpg'
                image.write_bytes(b'\xff\xd8LOOK-' + direction.encode() + b'\xff\xd9')
                result['image_file'] = image.name
                result['data'].update(captured_while_held=True, direction_reference='observer_facing_robot')
            head.atomic_json(root / f'result.{key}.json', result)
            return subprocess.CompletedProcess(args, 0, '', '')
        raise AssertionError('Unexpected subprocess: ' + str(args))

    # Глобальная подмена subprocess.run ломает проверку платформы при импорте API.
    monkeypatch.setattr(head_client, 'subprocess', SimpleNamespace(
        run=run, TimeoutExpired=subprocess.TimeoutExpired))
    return client, calls


def arguments(direction='right'):
    return {'direction': direction, 'expires_at': time.time() + 4}


def test_duplicate_after_client_restart_is_not_executed_twice(controller):
    client, calls = controller
    args = arguments()
    result = client.turn(args, command_id='command-1')
    restarted = head_client.HeadController(client.profile, client.state_file)
    assert restarted.turn(args, command_id='command-1') == result
    assert calls == ['right']
    assert not list(head.runtime_dir().glob('request.*.json'))


@pytest.mark.parametrize('args', [
    {'direction': 'right', 'expires_at': 1},
    {'direction': 'right', 'expires_at': float('inf')},
    {'direction': 'right', 'expires_at': time.time() + 3600},
    {'direction': 'right', 'expires_at': True},
    {'direction': 'up', 'expires_at': time.time() + 4},
    {'direction': 'right', 'expires_at': time.time() + 4, 'pulse_us': 2500},
])
def test_stale_or_raw_motor_arguments_never_start_worker(controller, args):
    client, calls = controller
    with pytest.raises(head.HeadError):
        client.turn(args, command_id='command-1')
    assert calls == []


def test_interrupted_command_is_not_replayed(controller):
    client, calls = controller
    args = arguments()
    client.state_file.parent.mkdir()
    fingerprint = hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()
    head.atomic_json(client.state_file, {'command-1': {'fingerprint': fingerprint, 'data': None}})
    with pytest.raises(head.HeadError, match='no-retry'):
        client.turn(args, command_id='command-1')
    assert calls == []


def test_legacy_controller_blocks_head(controller, monkeypatch):
    client, calls = controller
    def refuse():
        raise head.HeadError('head-other-controller-active')
    monkeypatch.setattr(client, 'ready', refuse)
    with pytest.raises(head.HeadError, match='other-controller'):
        client.turn(arguments(), command_id='command-1')
    assert calls == []
    assert not client.state_file.exists()


def test_timeout_stops_unit_and_prevents_retry(controller, monkeypatch):
    client, calls = controller
    stopped = []
    def run(args, **kwargs):
        if 'is-active' in args:
            return subprocess.CompletedProcess(args, 3, 'inactive', '')
        if 'start' in args:
            calls.append('start')
            raise subprocess.TimeoutExpired(args, 4)
        if 'stop' in args:
            stopped.append(args[-1])
            return subprocess.CompletedProcess(args, 0, '', '')
        raise AssertionError(args)
    monkeypatch.setattr(head_client.subprocess, 'run', run)
    args = arguments()
    with pytest.raises(head.HeadError, match='timeout'):
        client.turn(args, command_id='command-1')
    with pytest.raises(head.HeadError, match='no-retry'):
        client.turn(args, command_id='command-1')
    assert calls == ['start'] and stopped == ['vpc-head-turn@right.service']
    assert not list(head.runtime_dir().glob('request.*.json'))


@pytest.fixture
def gpio(profile, tmp_path, monkeypatch):
    chip = tmp_path / 'pwmchip0'
    chip.mkdir()
    for name, value in [('export', ''), ('unexport', ''), ('npwm', '2')]:
        (chip / name).write_text(value)
    channel = chip / 'pwm1'
    monkeypatch.setattr(head, 'CHIP', chip)
    monkeypatch.setattr(head, 'CHANNEL', channel)
    monkeypatch.setattr(head, 'CHIP_REAL', str(chip.resolve()))
    model = tmp_path / 'model'
    model.write_text('Raspberry Pi 4 Model B Rev 1.1\0')
    monkeypatch.setattr(head, 'MODEL', model)
    writes = []
    write = Path.write_text
    def write_text(path, value, *args, **kwargs):
        if path == chip / 'export':
            channel.mkdir()
            for n, v in [('enable', '0'), ('period', '0'), ('duty_cycle', '0'), ('polarity', 'normal')]:
                write(channel / n, v)
        if path.parent == channel:
            writes.append((path.name, value, (head.runtime_dir() / 'owner.json').exists()))
        result = write(path, value, *args, **kwargs)
        if path == chip / 'unexport':
            shutil.rmtree(channel)
        return result
    monkeypatch.setattr(Path, 'write_text', write_text)
    def run(args, **kwargs):
        if args[0] == 'pinctrl':
            return subprocess.CompletedProcess(args, 0, '13: a0 pd | lo // GPIO13 = PWM0_1', '')
        if args[:2] == ['systemctl', 'show']:
            return subprocess.CompletedProcess(args, 0, 'LoadState=loaded\nActiveState=inactive\n', '')
        raise AssertionError(args)
    monkeypatch.setattr(head.subprocess, 'run', run)
    monkeypatch.setattr(head.time, 'sleep', lambda seconds: None)
    root = head.runtime_dir()
    request = {'command_id': 'command-1', 'nonce': 'b' * 32,
               'direction': 'right', 'expires_at': time.time() + 4}
    head.atomic_json(root / 'request.right.json', request)
    return chip, channel, writes


def test_worker_sets_target_before_enable_and_disables_afterward(gpio):
    chip, channel, writes = gpio
    head.worker('right')
    enabled = next(i for i, (name, value, owned) in enumerate(writes) if (name, value) == ('enable', '1'))
    assert writes[enabled][2] is True
    assert ('duty_cycle', '1600000', True) in writes[:enabled]
    assert writes[-1][:2] == ('enable', '0')
    assert not channel.exists() and not (head.runtime_dir() / 'owner.json').exists()
    result = json.loads((head.runtime_dir() / 'result.right.json').read_text())
    assert result['data']['pwm_off'] is True
    assert result['data']['position_measured'] is False


def test_worker_cleans_pwm_on_termination(gpio, monkeypatch):
    _, channel, writes = gpio
    def terminate(seconds):
        raise SystemExit(143)
    monkeypatch.setattr(head.time, 'sleep', terminate)
    with pytest.raises(SystemExit):
        head.worker('right')
    assert not channel.exists() and writes[-1][:2] == ('enable', '0')
    assert not (head.runtime_dir() / 'result.right.json').exists()


def test_expired_worker_request_never_exports(gpio):
    _, channel, writes = gpio
    path = head.runtime_dir() / 'request.right.json'
    request = json.loads(path.read_text());request['expires_at'] = time.time() - 1
    head.atomic_json(path, request)
    with pytest.raises(head.HeadError, match='expired'):
        head.worker('right')
    assert not channel.exists() and writes == []


def test_cleanup_does_not_touch_another_invocation(gpio):
    chip, channel, writes = gpio
    (chip / 'export').write_text('1')
    (channel / 'enable').write_text('1')
    head.atomic_json(head.runtime_dir() / 'owner.json', {
        'invocation': 'c' * 32, 'direction': 'right', 'chip': str(chip), 'channel': 1})
    head.cleanup('right')
    assert (channel / 'enable').read_text() == '1'
    assert (head.runtime_dir() / 'owner.json').exists()


def test_stop_post_cleans_owned_pwm_without_worker_finally(gpio):
    chip, channel, writes = gpio
    (chip / 'export').write_text('1')
    head.atomic_json(head.runtime_dir() / 'owner.json', {
        'invocation': 'a' * 32, 'direction': 'right', 'chip': str(chip), 'channel': 1})
    (channel / 'enable').write_text('1')
    head.cleanup('right')
    assert not channel.exists() and not (head.runtime_dir() / 'owner.json').exists()
    assert writes[-1][:2] == ('enable', '0')


def test_bad_readback_never_enables_output(gpio, monkeypatch):
    _, channel, writes = gpio
    read = Path.read_text
    def read_text(path, *args, **kwargs):
        return '2500000' if path == channel / 'duty_cycle' else read(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', read_text)
    with pytest.raises(head.HeadError, match='readback'):
        head.worker('right')
    assert not any((name, value) == ('enable', '1') for name, value, _ in writes)
    assert not channel.exists()


@pytest.mark.parametrize('status', ['active', 'activating', 'deactivating', 'reloading', ''])
def test_live_legacy_state_is_rejected(monkeypatch, status):
    monkeypatch.setattr(head.subprocess, 'run', lambda args, **kw:
                        subprocess.CompletedProcess(args, 0, 'LoadState=loaded\nActiveState=' + status, ''))
    with pytest.raises(head.HeadError, match='other-controller'):
        head.legacy_inactive()


def test_camera_only_default_and_disabled_head_fallback(monkeypatch):
    monkeypatch.delenv('VPC_HEAD_ENABLED', raising=False)
    assert set(device.configured_actions()) == {'camera.snapshot'}
    monkeypatch.setenv('VPC_HEAD_ENABLED', '1')
    monkeypatch.setattr(head_client.HeadController, 'ready', lambda self: (_ for _ in ()).throw(head.HeadError('busy')))
    assert set(device.configured_actions()) == {'camera.snapshot'}


def test_enabling_only_advertises_capability_without_moving(monkeypatch):
    calls = []
    monkeypatch.setenv('VPC_HEAD_ENABLED', '1')

    def ready(self, mode='turn'):
        calls.append(mode)
        return head.Calibration(1400, 1500, 1600)

    monkeypatch.setattr(head_client.HeadController, 'ready', ready)
    monkeypatch.setattr(head_client.HeadController, 'turn', lambda *a, **kw: calls.append('move'))
    assert set(device.configured_actions()) == {'camera.snapshot', 'head.turn', 'head.look'}
    assert calls == ['turn', 'look']


def test_dispatcher_keeps_command_id_and_returns_result(monkeypatch):
    class Core:
        result = None
        def post(self, path, body):
            self.result = body
            return {'ok': True}
    calls = []
    def handler(args, *, command_id):
        calls.append((args, command_id))
        return {'data': {'direction': 'left', 'pwm_off': True}}
    core = Core()
    device.execute(core, 'pi', {'id': 'command-1', 'action': 'head.turn', 'args': {'direction': 'left'}}, {'head.turn': handler})
    assert calls == [({'direction': 'left'}, 'command-1')]
    assert core.result['ok'] is True


def test_chat_to_device_http_roundtrip(controller, tmp_path, monkeypatch):
    # Isolate storage before importing any core/API module.
    monkeypatch.setenv('VPC_DATA_DIR', str(tmp_path / 'core-data'))
    monkeypatch.setenv('DATA_DIR', str(tmp_path / 'core-data'))
    devices = pytest.importorskip('app.core.devices')
    from app.features import device_head
    from app.api import server
    from fastapi.testclient import TestClient
    client_head, moves = controller
    monkeypatch.setattr(server, '_api_token', 'test-head-token')
    with devices._lock:
        devices._devices = {};devices._seen.clear();devices._queues.clear();devices._cmds.clear()
    api = TestClient(server.app, base_url='http://127.0.0.1', client=('192.168.1.20', 50000))
    auth = {'Authorization': 'Bearer test-head-token'}
    response = api.post('/api/devices/hello', headers=auth,
                        json={'id': 'pi', 'name': 'Робот', 'names': ['робот'],
                              'capabilities': ['camera.snapshot', 'head.turn']})
    assert response.status_code == 200
    reply = {}
    thread = threading.Thread(target=lambda: reply.update(text=device_head.execute(
        device_head.find_request('поверни голову вправо'))))
    thread.start()
    try:
        for _ in range(100):
            if devices._queues.get('pi'):
                break
            time.sleep(0.01)
        commands = api.get('/api/devices/pi/commands', headers=auth).json()['commands']
        assert len(commands) == 1
        class CoreAdapter:
            def post(self, path, body):
                result = api.post(path, json=body, headers=auth)
                assert result.status_code == 200
                return result.json()
        device.execute(CoreAdapter(), 'pi', commands[0], {'head.turn': client_head.turn})
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert moves == ['right']
        assert 'подтвердил выполнение' in reply['text']
    finally:
        thread.join(timeout=6)
        with devices._lock:
            devices._devices = None;devices._seen.clear();devices._queues.clear();devices._cmds.clear()
