import base64
import json
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from test_head import profile, gpio, controller, restore_signal_handlers
import head
import head_client
import camera
import device


def gaze_args(direction='right'):
    return {'direction': direction, 'expires_at': time.time() + 8}


def look_request(direction='right'):
    root = head.runtime_dir()
    head.atomic_json(root / f'request.look.{direction}.json', {
        'command_id': 'gaze-1', 'nonce': 'b' * 32, 'rotate': 180, **gaze_args(direction)})
    return root


@pytest.mark.parametrize('direction,pulse', [('right',1600),('center',1500)])
def test_photo_is_taken_with_pwm_on_at_requested_position(gpio, monkeypatch,direction,pulse):
    _, channel, writes = gpio
    root = look_request(direction)
    captured = []
    def photo(path, rotate, *, timeout_sec):
        assert (channel / 'enable').read_text() == '1'
        assert (channel / 'duty_cycle').read_text() == str(pulse*1000)
        assert rotate == 180 and timeout_sec == 4
        captured.append(path)
        path.write_bytes(b'\xff\xd8HELD-FRAME\xff\xd9')
    monkeypatch.setattr(camera, 'take_photo', photo)
    head.worker(direction, mode='look')
    assert len(captured) == 1
    assert not channel.exists() and writes[-1][:2] == ('enable', '0')
    result = json.loads((root / f'result.look.{direction}.json').read_text())
    assert result['data']['captured_while_held'] is True and result['data']['pwm_off'] is True
    assert (root / result['image_file']).read_bytes() == b'\xff\xd8HELD-FRAME\xff\xd9'
    head.cleanup(direction, discard_photo=True)  # Stop-post must preserve a successful result.
    assert captured[0].exists()


@pytest.mark.parametrize('failure', ['timeout', 'camera-error', 'invalid-jpeg', 'pwm-dropped'])
def test_capture_failures_release_gpio_and_remove_partial_photo(gpio, monkeypatch, failure):
    _, channel, _ = gpio
    root = look_request()
    def photo(path, rotate, *, timeout_sec):
        path.write_bytes(b'PARTIAL')
        if failure == 'timeout':
            raise subprocess.TimeoutExpired('rpicam-still', timeout_sec)
        if failure == 'camera-error':
            raise RuntimeError('camera is busy')
        if failure == 'pwm-dropped':
            path.write_bytes(b'\xff\xd8FRAME\xff\xd9')
            (channel / 'enable').write_text('0')
    monkeypatch.setattr(camera, 'take_photo', photo)
    with pytest.raises((RuntimeError, ValueError, subprocess.TimeoutExpired)):
        head.worker('right', mode='look')
    assert not channel.exists() and not (root / 'owner.json').exists()
    assert not list(root.glob('image.look.*.jpg'))
    assert not (root / 'result.look.right.json').exists()


def test_stop_post_removes_owned_partial_photo(gpio):
    chip, channel, _ = gpio
    root = head.runtime_dir()
    image = root / ('image.look.right.' + 'b' * 32 + '.jpg')
    image.write_bytes(b'PARTIAL')
    (chip / 'export').write_text('1')
    head.atomic_json(root / 'owner.json', {'invocation': 'a' * 32, 'direction': 'right',
                                         'chip': str(chip), 'channel': 1, 'image_name': image.name})
    (channel / 'enable').write_text('1')
    head.cleanup('right', discard_photo=True)
    assert not channel.exists() and not image.exists()


@pytest.mark.parametrize('direction',['right','center'])
def test_gaze_client_returns_jpeg_only_after_worker_ack_and_cleans_files(controller,direction):
    client, calls = controller
    result = client.look(gaze_args(direction), command_id='gaze-1')
    assert calls == ['look:'+direction]
    assert base64.b64decode(result['image']) == b'\xff\xd8LOOK-'+direction.encode()+b'\xff\xd9'
    assert result['data']['pwm_off'] and result['data']['captured_while_held']
    assert not list(head.runtime_dir().glob('image.*.jpg'))
    assert not list(head.runtime_dir().glob('request.*.json'))
    assert 'image' not in json.loads(client.state_file.read_text())['gaze-1']


def test_gaze_duplicates_do_not_move_again_even_after_restart(controller):
    client, calls = controller
    args = gaze_args()
    result = client.look(args, command_id='gaze-1')
    assert client.look(args, command_id='gaze-1') == result
    restarted = head_client.HeadController(client.profile, client.state_file)
    with pytest.raises(head.HeadError, match='already-executed-no-retry'):
        restarted.look(args, command_id='gaze-1')
    assert calls == ['look:right']


def test_evicted_photo_is_not_recaptured(controller):
    client,calls=controller
    requests=[gaze_args() for _ in range(5)]
    for index,args in enumerate(requests):
        client.look(args,command_id=f'gaze-{index}')
    assert len(client._photo_results)==4
    with pytest.raises(head.HeadError,match='already-executed-no-retry'):
        client.look(requests[0],command_id='gaze-0')
    assert len(calls)==5


def test_worker_starting_too_late_never_exports(gpio,monkeypatch):
    _,channel,writes=gpio
    root=look_request()
    path=root/'request.look.right.json';request=json.loads(path.read_text())
    request['expires_at']=time.time()+1;head.atomic_json(path,request)
    with pytest.raises(head.HeadError,match='expired'):
        head.worker('right',mode='look')
    assert not channel.exists() and writes==[]


@pytest.mark.parametrize('tamper', ['outside-path', 'not-held'])
def test_unconfirmed_or_untrusted_image_result_is_rejected(controller, monkeypatch, tamper):
    client, _ = controller
    run = head_client.subprocess.run
    def corrupt(args, **kw):
        result = run(args, **kw)
        if 'start' in args:
            path = head.runtime_dir() / 'result.look.right.json'
            value = json.loads(path.read_text())
            if tamper == 'outside-path': value['image_file'] = '../../secret.jpg'
            else: value['data']['captured_while_held'] = False
            head.atomic_json(path, value)
        return result
    monkeypatch.setattr(head_client.subprocess, 'run', corrupt)
    with pytest.raises(head.HeadError, match='photo-result-invalid'):
        client.look(gaze_args(), command_id='gaze-1')
    assert not list(head.runtime_dir().glob('image.*.jpg'))


def test_insufficient_capture_deadline_never_starts(controller):
    client, calls = controller
    with pytest.raises(head.HeadError, match='expired'):
        client.look({'direction': 'right', 'expires_at': time.time() + 4}, command_id='gaze-1')
    assert calls == []


def test_missing_look_unit_keeps_camera_and_plain_turn(monkeypatch):
    monkeypatch.setenv('VPC_HEAD_ENABLED', '1')

    def ready(self, mode='turn'):
        if mode == 'look':
            raise head.HeadError('look unit is not installed')
        return head.Calibration(1400, 1500, 1600)

    monkeypatch.setattr(head_client.HeadController, 'ready', ready)
    assert set(device.configured_actions()) == {'camera.snapshot', 'head.turn'}


def test_camera_profile_is_local_and_optional(tmp_path, monkeypatch):
    profile = tmp_path / 'ov5647_noir.json'
    profile.write_text('{}')
    link = tmp_path / 'camera-tuning.json'
    monkeypatch.setattr(camera, 'TUNING_FILE', link)
    calls = []
    monkeypatch.setattr(camera.subprocess, 'run', lambda args, **kwargs: calls.append(args))
    camera.take_photo(tmp_path / 'shot.jpg')
    assert '--tuning-file' not in calls[-1]
    link.symlink_to(profile)
    camera.take_photo(tmp_path / 'shot.jpg', 180, timeout_sec=4)
    cmd = calls[-1]
    assert cmd[cmd.index('--tuning-file') + 1] == str(profile.resolve())
    assert cmd[-2:] == ['--rotation', '180']
    profile.unlink()
    camera.take_photo(tmp_path / 'shot.jpg')
    assert '--tuning-file' not in calls[-1]


def test_camera_helper_has_finite_process_timeout(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(camera.subprocess, 'run', lambda args, **kwargs: calls.append((args, kwargs)))
    camera.take_photo(tmp_path / 'shot.jpg', 180, timeout_sec=4)
    args, kwargs = calls[0]
    assert args[0] == 'rpicam-still' and args[args.index('-t') + 1] == '1500'
    assert kwargs['timeout'] == 4 and args[-2:] == ['--rotation', '180']


@pytest.mark.parametrize('direction,phrase',[('right','вправо'),('center','прямо')])
def test_gaze_through_http_returns_held_photo_to_local_description(controller, tmp_path, monkeypatch,direction,phrase):
    monkeypatch.setenv('VPC_DATA_DIR', str(tmp_path / 'core'))
    monkeypatch.setenv('DATA_DIR', str(tmp_path / 'core'))
    devices = pytest.importorskip('app.core.devices')
    from app.api import server
    from app.api.schemas import ChatRequest
    from fastapi.testclient import TestClient
    client_head, moves = controller
    monkeypatch.setattr(server, '_api_token', 'test-gaze-token')
    with devices._lock:
        devices._devices = {};devices._seen.clear();devices._queues.clear();devices._cmds.clear()
    api = TestClient(server.app, base_url='http://127.0.0.1', client=('192.168.1.20', 50000))
    auth = {'Authorization': 'Bearer test-gaze-token'}
    assert api.post('/api/devices/hello', headers=auth, json={
        'id': 'pi', 'name': 'Робот', 'names': ['робот'], 'capabilities': ['camera.snapshot', 'head.turn', 'head.look']}).status_code == 200
    seen = []
    class Local:
        _available = True
        def ocr_image(self, image_bytes, question='', lang=None, **kwargs):
            seen.append(image_bytes)
            return 'TEXT: нет\nDESCRIPTION: справа стоит шкаф'
    bot = SimpleNamespace(_local_router=Local(), _address_names=lambda: [],
                          _cc_allowed=lambda *a: True, control_mode_on=lambda *a: False,
                          chat_user_language=lambda *a: 'ru')
    out = {};photos=[]
    def prepare():
        out['value'] = server._prepare_turn_input(bot, ChatRequest(persona='connor', message='посмотри '+phrase), photos)
    thread = threading.Thread(target=prepare);thread.start()
    try:
        for _ in range(100):
            if devices._queues.get('pi'): break
            time.sleep(0.01)
        commands = api.get('/api/devices/pi/commands', headers=auth).json()['commands']
        assert len(commands) == 1 and commands[0]['action'] == 'head.look'
        class Core:
            def post(self, path, body):
                response = api.post(path, json=body, headers=auth)
                assert response.status_code == 200
                return response.json()
        device.execute(Core(), 'pi', commands[0], {'head.look': client_head.look})
        thread.join(timeout=2)
        assert not thread.is_alive() and moves == ['look:'+direction]
        text, shown = out['value']
        assert 'справа стоит шкаф' in text and 'Requested view: '+direction in text
        assert shown == '📷 посмотри '+phrase and len(seen) == 1
        assert photos == [(seen[0], 'Робот · '+phrase)]
        assert not devices._queues.get('pi')
    finally:
        thread.join(timeout=13)
        with devices._lock:
            devices._devices=None;devices._seen.clear();devices._queues.clear();devices._cmds.clear()
