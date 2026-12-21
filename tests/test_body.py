from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'pi'))
import body
import device
import head


@pytest.fixture
def controller(tmp_path, monkeypatch):
    ctrl = body.BodyController(head_enabled=True)
    monkeypatch.setattr(ctrl, 'ready', MagicMock())
    monkeypatch.setattr(ctrl, 'stop_head', MagicMock())
    monkeypatch.setattr(head, 'CHANNEL', tmp_path / 'unused-pwm-channel')
    return ctrl


def args(ctrl):
    return {'expires_at': time.time() + 10, '_body_session': ctrl.session}


def test_startup_and_restart_are_asleep_and_invalidate_old_wake(controller):
    old = args(controller)
    assert controller.status()['state'] == 'asleep'
    restarted = body.BodyController()
    assert restarted.status()['state'] == 'asleep' and restarted.session != old['_body_session']
    with pytest.raises(body.BodyError, match='stale-session'):
        restarted.wake(old, command_id='old-wake')


def test_wake_does_not_move_or_capture_and_sleep_keeps_listener(controller):
    camera, motor = MagicMock(), MagicMock()
    actions = controller.wrap({'camera.snapshot': camera, 'head.turn': motor})
    start = controller.session
    ack = actions['body.wake'](args(controller), command_id='wake')
    assert ack['data']['state'] == 'awake' and ack['data']['head_enabled'] is True
    assert controller.session != start
    camera.assert_not_called();motor.assert_not_called()
    sleeping = actions['body.sleep'](args(controller), command_id='sleep')
    assert sleeping['data']['state'] == 'asleep' and sleeping['data']['pwm_off'] is True
    controller.stop_head.assert_called_once()
    assert actions.body_status() == controller.status()
    assert set(actions) == {'camera.snapshot', 'head.turn', 'body.wake', 'body.sleep'}


@pytest.mark.parametrize('action', ['camera.snapshot', 'head.turn', 'head.look'])
def test_asleep_or_missing_session_never_calls_a_physical_handler(controller, action):
    handler = MagicMock();actions = controller.wrap({action: handler})
    with pytest.raises(body.BodyError, match='asleep'):
        actions[action]({}, command_id='c1')
    controller.wake(args(controller), command_id='wake')
    with pytest.raises(body.BodyError, match='stale-session'):
        actions[action]({}, command_id='c2')
    handler.assert_not_called()


def test_current_session_is_removed_before_calling_existing_head_handler(controller):
    controller.wake(args(controller), command_id='wake')
    handler = MagicMock(return_value={'data': {'pwm_off': True}})
    actions = controller.wrap({'head.turn': handler})
    values = {'direction': 'right', 'expires_at': time.time() + 4, '_body_session': controller.session}
    actions['head.turn'](values, command_id='turn')
    assert handler.call_args.args[0] == {'direction': 'right', 'expires_at': values['expires_at']}
    assert values['_body_session'] == controller.session


def test_sleep_and_rewake_reject_old_camera_and_head_commands(controller):
    controller.wake(args(controller), command_id='wake1')
    old = controller.session
    controller.sleep(args(controller), command_id='sleep')
    controller.wake(args(controller), command_id='wake2')
    handler = MagicMock();actions = controller.wrap({'camera.snapshot': handler, 'head.turn': handler})
    for action in ('camera.snapshot', 'head.turn'):
        with pytest.raises(body.BodyError, match='stale-session'):
            actions[action]({'_body_session': old}, command_id='old')
    handler.assert_not_called()


def test_camera_requires_fresh_start_deadline(controller):
    controller.wake(args(controller), command_id='wake')
    handler = MagicMock();actions = controller.wrap({'camera.snapshot': handler})
    for deadline in [None, time.time() - 1, float('nan'), time.time() + 100]:
        with pytest.raises(body.BodyError, match='expired-or-invalid'):
            actions['camera.snapshot']({'_body_session': controller.session, '_body_expires_at': deadline}, command_id='c1')
    handler.assert_not_called()
    actions['camera.snapshot']({'_body_session': controller.session, '_body_expires_at': time.time() + 4}, command_id='c2')
    assert handler.call_args.args[0] == {}


def test_duplicate_wake_after_sleep_cannot_reawaken_body(controller):
    request = args(controller)
    first = controller.wake(request, command_id='wake')
    assert controller.wake(request, command_id='wake') == first
    controller.sleep(args(controller), command_id='sleep')
    with pytest.raises(body.BodyError, match='already-handled'):
        controller.wake(request, command_id='wake')
    assert controller.state == 'asleep'


def test_sleep_discards_cached_directional_photos_even_if_cleanup_fails(controller, monkeypatch, tmp_path):
    from head_client import HeadController
    head_client = HeadController(state_file=tmp_path / 'head-ledger.json')
    head_client._photo_results['old'] = {'image': 'previous-view'}
    controller.forget_photos = head_client.forget_photos
    controller.wake(args(controller), command_id='wake')
    monkeypatch.setattr(controller, 'stop_head', MagicMock(side_effect=body.BodyError('cleanup-failed')))
    with pytest.raises(body.BodyError):
        controller.sleep(args(controller), command_id='sleep')
    assert head_client._photo_results == {} and controller.state == 'asleep'


@pytest.mark.parametrize('values', [{}, {'expires_at': -1, '_body_session': 'a' * 32},
    {'expires_at': float('inf'), '_body_session': 'a' * 32}, {'force': True}])
def test_invalid_lifecycle_request_does_not_touch_hardware(controller, values):
    with pytest.raises(body.BodyError):
        controller.wake(values, command_id='c1')
    controller.ready.assert_not_called();controller.stop_head.assert_not_called()


def test_failed_wake_stays_asleep_and_failed_sleep_blocks_handlers(controller, monkeypatch):
    monkeypatch.setattr(controller, 'ready', MagicMock(side_effect=body.BodyError('legacy-active')))
    with pytest.raises(body.BodyError):controller.wake(args(controller), command_id='wake1')
    assert controller.state == 'asleep'
    monkeypatch.setattr(controller, 'ready', MagicMock())
    controller.wake(args(controller), command_id='wake2')
    monkeypatch.setattr(controller, 'stop_head', MagicMock(side_effect=body.BodyError('cleanup-failed')))
    with pytest.raises(body.BodyError):controller.sleep(args(controller), command_id='sleep')
    assert controller.state == 'asleep'


def test_only_known_head_workers_are_stopped_without_gpio_writes(controller, monkeypatch):
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        output = 'vpc-head-look@right.service loaded active running camera\nother.service loaded active running other\n'
        return subprocess.CompletedProcess(argv, 0, output, '')
    monkeypatch.setattr(body.subprocess, 'run', run)
    body.BodyController.stop_head(controller)
    assert calls[-1] == ['systemctl', '--user', 'stop', 'vpc-head-look@right.service']
    assert not head.CHANNEL.exists()
    head.CHANNEL.mkdir()
    with pytest.raises(body.BodyError, match='pwm-still-present'):
        body.BodyController.stop_head(controller)


def test_legacy_controller_or_non_pi_prevents_activation(controller, monkeypatch, tmp_path):
    model = tmp_path / 'model';model.write_text('Raspberry Pi 4 Model B Rev 1.1\0')
    monkeypatch.setattr(body, 'MODEL', model)
    monkeypatch.setattr(body, 'sys', SimpleNamespace(platform='darwin'))
    legacy = MagicMock(side_effect=head.HeadError('legacy-active'))
    monkeypatch.setattr(head, 'legacy_inactive', legacy)
    with pytest.raises(body.BodyError, match='requires-raspberry'):
        body.BodyController.ready(controller)
    legacy.assert_not_called()
    monkeypatch.setattr(body, 'sys', SimpleNamespace(platform='linux'))
    with pytest.raises(head.HeadError, match='legacy-active'):
        body.BodyController.ready(controller)


def test_body_is_opt_in_and_camera_capture_is_bounded(monkeypatch, tmp_path):
    for key in ('VPC_BODY_ENABLED', 'VPC_HEAD_ENABLED', 'VPC_POWEROFF_ENABLED'):
        monkeypatch.delenv(key, raising=False)
    assert set(device.configured_actions()) == {'camera.snapshot'}
    monkeypatch.setenv('VPC_BODY_ENABLED', '1')
    actions = device.configured_actions()
    assert actions.body_status()['state'] == 'asleep'
    with pytest.raises(body.BodyError):actions['camera.snapshot']({}, command_id='shot')
    capture = MagicMock(side_effect=lambda path, rotate, **kwargs: path.write_bytes(b'jpeg'))
    monkeypatch.setattr(device, 'take_photo', capture)
    monkeypatch.setattr(body.BodyController, 'ready', lambda self: None)
    monkeypatch.setattr(head, 'CHANNEL', tmp_path / 'no-pwm')
    ack = actions['body.wake']({'expires_at': time.time() + 10,
                                '_body_session': actions.body_status()['session']}, command_id='wake')
    actions['camera.snapshot']({'_body_session': ack['data']['session'],
                               '_body_expires_at': time.time() + 4}, command_id='shot')
    assert capture.call_args.kwargs['timeout_sec'] == 4


def test_http_wake_photo_sleep_roundtrip_includes_observed_state(controller, tmp_path, monkeypatch):
    monkeypatch.setenv('VPC_DATA_DIR', str(tmp_path / 'data'))
    monkeypatch.setenv('DATA_DIR', str(tmp_path / 'data'))
    from app.core import devices, device_bodies
    from app.features import device_body
    from app.api import server
    from fastapi.testclient import TestClient
    personas = tmp_path / 'personas';personas.mkdir()
    (personas / 'iron.yaml').write_text('body: {device_id: pi}\n')
    monkeypatch.setattr(device_bodies, 'persona_dirs', lambda: [personas])
    monkeypatch.setattr(server, '_api_token', 'test-body-token')
    auth = {'Authorization': 'Bearer test-body-token'}
    api = TestClient(server.app, base_url='http://127.0.0.1', client=('192.168.1.20', 50000))
    with devices._lock:
        devices._devices = {};devices._seen.clear();devices._queues.clear();devices._cmds.clear()
    shot = MagicMock(return_value={'image': '/9j/2Q=='})
    actions = controller.wrap({'camera.snapshot': shot})
    hello = {'id': 'pi', 'name': 'Робот', 'names': ['робот'], 'capabilities': sorted(actions), 'body': actions.body_status()}
    assert api.post('/api/devices/hello', json=hello).status_code == 401
    assert api.post('/api/devices/hello', json=hello, headers=auth).json()['device']['body']['state'] == 'asleep'
    class Core:
        def post(self, path, result, **kwargs):
            response = api.post(path, json=result, headers=auth)
            assert response.status_code == 200
            return response.json()
    try:
        for text, state in [('включи тело', 'awake'), ('усни', 'asleep')]:
            reply = {}
            thread = threading.Thread(target=lambda: reply.update(text=device_body.execute(device_body.find_request(text, 'iron'))))
            thread.start()
            for _ in range(100):
                if devices._queues.get('pi'):break
                time.sleep(.01)
            commands = api.get('/api/devices/pi/commands', headers=auth).json()['commands']
            assert len(commands) == 1
            assert device.execute(Core(), 'pi', commands[0], actions) is False
            thread.join(2);assert not thread.is_alive()
            assert ('включено' if state == 'awake' else 'уснуло') in reply['text']
            assert api.get('/api/devices', headers=auth).json()['devices'][0]['body']['state'] == state
            if state == 'awake':
                shot.assert_not_called()
                captured = {}
                thread = threading.Thread(target=lambda: captured.update(result=devices.command('pi', 'camera.snapshot', timeout=2)))
                thread.start()
                for _ in range(100):
                    if devices._queues.get('pi'):break
                    time.sleep(.01)
                command = api.get('/api/devices/pi/commands', headers=auth).json()['commands'][0]
                assert device.execute(Core(), 'pi', command, actions) is False
                thread.join(2);assert not thread.is_alive()
                assert captured['result']['image'] == b'\xff\xd8\xff\xd9'
        shot.assert_called_once()
        assert devices.online('pi') is True
    finally:
        with devices._lock:
            devices._devices = None;devices._seen.clear();devices._queues.clear();devices._cmds.clear()
