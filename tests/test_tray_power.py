import json
import os
import subprocess
import sys
from pathlib import Path
import re
import shlex
from types import SimpleNamespace

import pytest

from test_power import pi
import power


def tray_script():
    rust = (Path(__file__).resolve().parents[1] / 'desktop/robot.rs').read_text()
    match = re.search(r'const POWEROFF_SCRIPT: &str = r#"(.*?)"#;', rust, re.S)
    assert match is not None
    return match.group(1)


def tray_code():
    args = shlex.split(tray_script())
    assert args[0] == 'systemd-run' and args[-3:-1] == ['/usr/bin/python3', '-c']
    return compile(args[-1], '<tray-poweroff>', 'exec')


def run_helper(control, monkeypatch):
    monkeypatch.setattr(power, 'PowerController', lambda: control)
    exec(tray_code(), {'__name__': '__main__'})


def test_tray_calls_existing_controller_and_emits_its_ack(pi, monkeypatch, capsys):
    control, calls = pi
    run_helper(control, monkeypatch)
    result = json.loads(capsys.readouterr().out)
    assert result['data']['status'] == 'scheduled'
    assert result['data']['platform'] == 'raspberry_pi_4'
    assert result['data']['hardware_power_cut'] is False
    assert len([args for args in calls if 'ScheduleShutdown' in args]) == 1
    recorded = json.loads(control.state.read_text())
    assert len(recorded) == 1 and recorded[0].startswith('tray-')


@pytest.mark.parametrize('reason', ['disabled', 'wrong-platform', 'permission'])
def test_tray_preserves_guards_and_never_prints_a_false_ack(pi, monkeypatch, capsys, reason):
    control, calls = pi
    if reason == 'disabled':
        monkeypatch.delenv('VPC_POWEROFF_ENABLED')
    elif reason == 'wrong-platform':
        monkeypatch.setattr(power, 'sys', SimpleNamespace(platform='darwin'))
    else:
        monkeypatch.setattr(power, 'bus', lambda *args, **kwargs: 's "challenge"')
    with pytest.raises(power.PowerError):
        run_helper(control, monkeypatch)
    assert capsys.readouterr().out == ''
    assert not calls and not control.state.exists()


@pytest.mark.parametrize('custom_home', [False, True])
def test_remote_shell_passes_absolute_paths_to_systemd_run(tmp_path, custom_home):
    stub=tmp_path/'systemd-run'
    stub.write_text('#!' + sys.executable + '\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\n')
    stub.chmod(0o700)
    env=os.environ.copy()
    env['PATH']=str(tmp_path)+os.pathsep+env.get('PATH','')
    script=tray_script()
    remote_home=str(Path.home())
    if custom_home:
        remote_home=str(tmp_path/'remote user')
        env['VPC_TEST_REMOTE_HOME']=remote_home
        script=script.replace('$HOME', '$VPC_TEST_REMOTE_HOME')
    output=subprocess.run(['/bin/sh','-c',script],env=env,check=True,capture_output=True,text=True)
    args=json.loads(output.stdout)
    assert '--property=EnvironmentFile='+remote_home+'/vpc-robot/device.env' in args
    assert '--property=WorkingDirectory='+remote_home+'/vpc-robot' in args
    assert not any('%h' in arg for arg in args)
    for arg in args:
        if arg.startswith(('--property=EnvironmentFile=', '--property=WorkingDirectory=')):
            assert Path(arg.split('=',2)[2]).is_absolute()
    assert args[-3:-1] == ['/usr/bin/python3','-c']
    assert 'PowerController().shutdown' in args[-1]
