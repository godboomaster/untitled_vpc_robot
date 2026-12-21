import asyncio
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'pi'))
import device
import power


@pytest.fixture
def pi(tmp_path, monkeypatch):
    monkeypatch.setenv('VPC_POWEROFF_ENABLED', '1')
    monkeypatch.delenv('VPC_HEAD_ENABLED', raising=False)
    model = tmp_path / 'model'
    model.write_text('Raspberry Pi 4 Model B Rev 1.1\x00')
    monkeypatch.setattr(power, 'MODEL', model)
    monkeypatch.setattr(power, 'sys', SimpleNamespace(platform='linux'))
    calls = []
    def run(args, **kwargs):
        assert args[0] == '/usr/bin/busctl'
        assert '--allow-interactive-authorization=no' in args
        assert kwargs['check'] is True and kwargs['timeout'] == 3
        calls.append(args)
        if 'CanPowerOff' in args:
            output = 's "yes"\n'
        elif 'ScheduledShutdown' in args:
            output = '(st) "" 18446744073709551615\n'
        elif 'ScheduleShutdown' in args:
            assert args[-3:-1] == ['st', 'poweroff']
            assert 8 < int(args[-1]) / 1_000_000 - time.time() <= 10
            output = ''
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess(args, 0, output, '')
    monkeypatch.setattr(power.subprocess, 'run', run)
    return power.PowerController(tmp_path / 'state/power.json'), calls


def fresh_args():
    return {'expires_at': time.time() + 5}


def test_shutdown_only_schedules_normal_poweroff_and_remembers_id(pi):
    control, calls = pi
    result = control.shutdown(fresh_args(), command_id='command-1')
    assert result['data']['status'] == 'scheduled'
    assert result['data']['hardware_power_cut'] is False
    assert len([call for call in calls if 'ScheduleShutdown' in call]) == 1
    restarted = power.PowerController(control.state)
    with pytest.raises(power.PowerError, match='already-requested'):
        restarted.shutdown(fresh_args(), command_id='command-1')
    assert len([call for call in calls if 'ScheduleShutdown' in call]) == 1
    assert json.loads(control.state.read_text()) == ['command-1']
    assert control.state.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize('platform,model', [('darwin', 'Raspberry Pi 4 Model B'),
    ('linux', 'Ordinary PC'), ('linux', 'Raspberry Pi 5 Model B')])
def test_never_shuts_down_core_or_another_platform(pi, monkeypatch, platform, model):
    control, calls = pi
    monkeypatch.setattr(power, 'sys', SimpleNamespace(platform=platform))
    power.MODEL.write_text(model)
    with pytest.raises(power.PowerError, match='requires-raspberry-pi-4'):
        control.shutdown(fresh_args(), command_id='c1')
    assert not calls


@pytest.mark.parametrize('value', [None, True, 'now', float('nan'), float('inf'), -1, 2**63])
def test_invalid_or_stale_commands_do_not_reach_os(pi, value):
    control, calls = pi
    with pytest.raises(power.PowerError, match='expired-or-invalid'):
        control.shutdown({'expires_at': value}, command_id='c1')
    assert not calls


def test_extra_args_or_shell_text_cannot_become_os_commands(pi):
    control, calls = pi
    for args, command_id in [(dict(fresh_args(), force=True), 'c1'), (fresh_args(), 'a;poweroff'),
                              ({}, 'c1'), (fresh_args(), '../power')]:
        with pytest.raises(power.PowerError, match='invalid-shutdown-request'):
            control.shutdown(args, command_id=command_id)
    assert not calls


@pytest.mark.parametrize('permission', ['challenge', 'no', 'na', 'inhibited'])
def test_no_password_prompt_privilege_fallback_or_force(pi, monkeypatch, permission):
    control, calls = pi
    monkeypatch.setattr(power, 'bus', lambda *args, **kw: 's "' + permission + '"')
    with pytest.raises(power.PowerError, match='not-authorized'):
        control.shutdown(fresh_args(), command_id='c1')
    assert not control.state.exists() and not calls


def test_default_has_no_power_capability_and_enabling_does_not_schedule(pi, monkeypatch):
    control, calls = pi
    monkeypatch.delenv('VPC_POWEROFF_ENABLED')
    assert set(device.configured_actions()) == {'camera.snapshot'}
    with pytest.raises(power.PowerError, match='disabled'):
        control.shutdown(fresh_args(), command_id='c1')
    monkeypatch.setenv('VPC_POWEROFF_ENABLED', '1')
    assert set(device.configured_actions()) == {'camera.snapshot', 'robot.poweroff'}
    assert all('ScheduleShutdown' not in call for call in calls)
    monkeypatch.setattr(power, 'bus', lambda *args, **kw: 's "challenge"')
    # Authorization may become available after login; registration is read-only.
    actions = device.configured_actions()
    assert 'robot.poweroff' in actions
    with pytest.raises(power.PowerError, match='not-authorized'):
        actions['robot.poweroff'](fresh_args(), command_id='c1')


def test_does_not_overwrite_an_existing_os_schedule(pi, monkeypatch):
    control, _ = pi
    monkeypatch.setattr(power, 'bus', lambda method, *args, **kw:
                        's "yes"' if method == 'CanPowerOff' else '(st) "reboot" 123456')
    with pytest.raises(power.PowerError, match='already-scheduled'):
        control.shutdown(fresh_args(), command_id='c1')
    assert not control.state.exists()


def test_ambiguous_os_failure_is_not_retried_after_restart(pi, monkeypatch):
    control, _ = pi
    original = power.bus
    def bus(method, *args, **kwargs):
        if method == 'ScheduleShutdown':
            raise subprocess.TimeoutExpired('busctl', 3)
        return original(method, *args, **kwargs)
    monkeypatch.setattr(power, 'bus', bus)
    with pytest.raises(subprocess.TimeoutExpired):
        control.shutdown(fresh_args(), command_id='c1')
    with pytest.raises(power.PowerError, match='already-requested'):
        power.PowerController(control.state).shutdown(fresh_args(), command_id='c1')


def test_busy_or_corrupt_ledger_fails_without_scheduling(pi):
    control, calls = pi
    control.state.parent.mkdir(mode=0o700)
    with control.state.with_suffix('.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(power.PowerError, match='already-being-processed'):
            control.shutdown(fresh_args(), command_id='c1')
    control.state.write_text('broken')
    with pytest.raises(json.JSONDecodeError):
        control.shutdown(fresh_args(), command_id='c1')
    assert all('ScheduleShutdown' not in call for call in calls)


def test_deadline_expiring_during_preflight_never_schedules(pi, monkeypatch):
    control, calls = pi
    clock = [time.time()]
    original = power.bus
    def bus(method, *args, **kwargs):
        result = original(method, *args, **kwargs)
        if method == 'ScheduledShutdown':
            clock[0] += 6
        return result
    monkeypatch.setattr(power, 'time', SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(power, 'bus', bus)
    with pytest.raises(power.PowerError, match='expired-or-invalid'):
        control.shutdown({'expires_at': clock[0] + 5}, command_id='c1')
    assert all('ScheduleShutdown' not in call for call in calls)


def test_os_rejection_returns_failure_and_keeps_client_available(pi, monkeypatch):
    control, _ = pi
    original = power.bus
    def bus(method, *args, **kwargs):
        if method == 'ScheduleShutdown':
            raise subprocess.CalledProcessError(1, 'busctl', stderr='Access denied')
        return original(method, *args, **kwargs)
    monkeypatch.setattr(power, 'bus', bus)
    class Core:
        result = None
        def post(self, path, body, **kwargs):
            assert path.endswith('/result')
            self.result = body
            return {'ok': True}
    core = Core()
    stopped = device.execute(core, 'pi', {'id': 'c1', 'action': 'robot.poweroff', 'args': fresh_args()},
                             {'robot.poweroff': control.shutdown})
    assert stopped is False
    assert core.result['ok'] is False
    assert 'CalledProcessError' in core.result['error']


@pytest.mark.parametrize('http_failure', [False, True])
def test_after_scheduling_client_posts_ack_and_bye_then_stops_polling(pi, http_failure):
    control, calls = pi
    other_action = MagicMock()
    class Core:
        url = 'http://offline-test.invalid'
        events = []
        def connect(self, hello):
            return ''
        def get(self, *args, **kwargs):
            self.events.append('poll')
            assert self.events.count('poll') == 1
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {'commands': [
                {'id': 'c1', 'action': 'robot.poweroff', 'args': fresh_args()},
                {'id': 'c2', 'action': 'head.turn', 'args': {}}]})
        def post(self, path, body, **kwargs):
            assert any('ScheduleShutdown' in call for call in calls)
            self.events.append(path.rsplit('/', 1)[-1])
            if path.endswith('/result'):
                assert body['ok'] is True and body['data']['status'] == 'scheduled'
                if http_failure:
                    raise device.requests.Timeout('lost ACK')
            return {'ok': True}
    core = Core()
    device.run(core, 'pi', 'Робот', ['робот'],
               {'robot.poweroff': control.shutdown, 'head.turn': other_action})
    assert core.events == ['poll', 'result', 'bye']
    other_action.assert_not_called()


def test_queue_to_robot_ack_roundtrip_without_network_or_real_power(pi, tmp_path, monkeypatch):
    monkeypatch.setenv('VPC_DATA_DIR', str(tmp_path / 'core'))
    monkeypatch.setenv('DATA_DIR', str(tmp_path / 'core'))
    from app.core import devices
    from app.features import device_power
    control, _ = pi
    with devices._lock:
        devices._devices = {}
        devices._seen.clear()
        devices._queues.clear()
        devices._cmds.clear()
    try:
        devices.register('pi', 'Робот', ['робот'], ['robot.poweroff'])
        result = {}
        thread = threading.Thread(target=lambda: result.update(reply=device_power.execute(device_power.find_request('выключи себя'))))
        thread.start()
        for _ in range(100):
            if devices._queues.get('pi'):
                break
            time.sleep(.01)
        commands = asyncio.run(devices.next_commands('pi', 0))
        assert len(commands) == 1
        class Core:
            def post(self, path, body, **kwargs):
                if path.endswith('/bye'):
                    return {'ok': devices.leave('pi')}
                return {'ok': devices.complete('pi', body['command_id'], body['ok'],
                                                data=body.get('data'), error=body.get('error'))}
        assert device.execute(Core(), 'pi', commands[0], {'robot.poweroff': control.shutdown}) is True
        thread.join(2)
        assert not thread.is_alive()
        assert 'принял запрос' in result['reply']
        assert not devices.online('pi')
    finally:
        with devices._lock:
            devices._devices = None
            devices._seen.clear()
            devices._queues.clear()
            devices._cmds.clear()
