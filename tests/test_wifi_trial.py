import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

spec = importlib.util.spec_from_file_location('wifi_trial', Path(__file__).resolve().parents[1]/'tools/wifi_trial.py')
trial = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trial)


@pytest.fixture(autouse=True)
def network(monkeypatch):
    monkeypatch.setattr(trial, 'HOME', 'home')
    monkeypatch.setattr(trial, 'PHONE', 'phone')
    monkeypatch.setattr(trial, 'CORE_HOST', 'computer.local')



@pytest.mark.parametrize('starting_home,return_ok', [(True,True),(False,True),(False,False)])
def test_cleanup_restores_original_logging_even_when_return_home_fails(tmp_path,monkeypatch,starting_home,return_ok):
    (tmp_path/'initial.json').write_text(json.dumps({'logging_level':'WARN','logging_domains':'WIFI,CORE'}))
    monkeypatch.setattr(trial,'share',lambda path:None)
    states=iter([trial.HOME if starting_home else trial.PHONE, trial.HOME if return_ok else None])
    monkeypatch.setattr(trial,'active',lambda:next(states))
    commands=[]
    def run(argv,timeout=15):
        commands.append(argv)
        return {'rc':0 if 'logging' in argv or return_ok else 1,'out':'','err':''}
    monkeypatch.setattr(trial,'run',run)
    result=trial.cleanup(tmp_path)
    assert result['returned_home'] is return_ok
    assert commands[-1]==[trial.NM,'general','logging','level','WARN','domains','WIFI,CORE']
    assert len([a for a in commands if 'up' in a])==(0 if starting_home else 1)
    assert json.loads((tmp_path/'cleanup.json').read_text())==result


def test_interrupted_worker_recovers_network_before_collecting_logs(tmp_path,monkeypatch):
    monkeypatch.setattr(trial,'share',lambda path:None)
    events=[]
    def sleep(seconds):
        if seconds==trial.DELAY:raise RuntimeError('interrupted')
    monkeypatch.setattr(trial.time,'sleep',sleep)
    monkeypatch.setattr(trial,'cleanup',lambda output:events.append('cleanup') or {'returned_home':True})
    def run(argv,timeout=15):
        events.append(argv[0]);return {'rc':0,'out':'','err':''}
    monkeypatch.setattr(trial,'run',run)
    trial.worker(tmp_path)
    assert events[0]=='cleanup'
    result=json.loads((tmp_path/'result.json').read_text())
    assert result['phase']=='error-or-interrupted' and result['cleanup']['returned_home']


def test_http_error_is_recorded_as_response_code_not_a_link_failure(monkeypatch):
    import urllib.error
    opener=MagicMock();opener.open.side_effect=urllib.error.HTTPError('https://example.com',403,'Forbidden',None,None)
    monkeypatch.setattr(trial.urllib.request,'build_opener',lambda *args:opener)
    assert trial.http_status('https://example.com')==403
    request=opener.open.call_args.args[0]
    assert request.get_header('User-agent')=='vpc-robot-network-check/1.0'


def test_passive_stage_does_not_generate_gateway_or_http_probes(tmp_path,monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(trial,'share',lambda path:None)
    monkeypatch.setattr(trial,'active',lambda:trial.PHONE)
    monotonic=iter([0,301,601])
    monkeypatch.setattr(trial,'time',SimpleNamespace(time=lambda:1000,monotonic=lambda:next(monotonic),sleep=lambda s:None))
    monkeypatch.setattr(trial,'run',lambda *a,**kw:{'rc':0,'out':'','err':''})
    monkeypatch.setattr(trial,'cleanup',lambda output:{'returned_home':True})
    monkeypatch.setattr(trial.subprocess,'Popen',lambda *a,**kw:MagicMock())
    for name in ['http_status','core_status','gateway_ping']:
        monkeypatch.setattr(trial,name,MagicMock(side_effect=AssertionError('No active probes in passive stage')))
    trial.worker(tmp_path)
    result=json.loads((tmp_path/'result.json').read_text())
    assert result['phase']=='completed-duration'
    assert result['samples'][0]['probe_mode']=='passive'
    assert 'gateway' not in result['samples'][0] and 'internet_http' not in result['samples'][0]


@pytest.mark.parametrize('nested',[False,True])
def test_core_probe_resolves_in_both_source_and_deployed_layouts(tmp_path,monkeypatch,nested):
    import sys
    root=tmp_path/'robot';(root/'tools').mkdir(parents=True)
    location=root/'pi' if nested else root
    location.mkdir(exist_ok=True)
    (location/'core_addr.py').write_text("def resolve(host,iface): assert host == 'computer.local'; return '10.0.0.2'\n")
    monkeypatch.setattr(trial,'__file__',str(root/'tools/wifi_trial.py'))
    monkeypatch.setattr(sys,'path',list(sys.path))
    monkeypatch.setattr(trial,'http_status',lambda url:200 if url=='http://10.0.0.2:8000/api/health' else 500)
    original=sys.modules.pop('core_addr',None)
    try:
        assert trial.core_status()=={'address':'10.0.0.2','http':200}
    finally:
        sys.modules.pop('core_addr',None)
        if original is not None:sys.modules['core_addr']=original


def test_trial_passes_settings_to_worker_and_cleanup(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from uuid import UUID

    home, phone = str(UUID(int=1)), str(UUID(int=2))
    args = ['--home-uuid', home, '--phone-uuid', phone, '--core-host', 'computer.local']
    assert trial.trial_args(args) == (home, phone, 'computer.local')
    monkeypatch.setattr(trial, 'HOME', home)
    monkeypatch.setattr(trial, 'PHONE', phone)
    monkeypatch.setattr(trial, 'active', lambda: home)
    monkeypatch.setattr(trial, 'share', lambda path: None)
    monkeypatch.setattr(trial.pwd, 'getpwnam', lambda _: SimpleNamespace(pw_dir=str(tmp_path)))
    run = MagicMock(return_value={'rc': 0, 'out': 'INFO'})
    monkeypatch.setattr(trial, 'run', run)
    trial.start()
    command = run.call_args.args[0]
    assert '--setenv=VPC_WIFI_HOME_UUID=' + home in command
    assert '--setenv=VPC_WIFI_PHONE_UUID=' + phone in command
    assert '--setenv=VPC_WIFI_CORE_HOST=computer.local' in command
    assert any('ExecStopPost=' in arg and ' cleanup ' in arg for arg in command)


@pytest.mark.parametrize('phone,host', [(1, 'computer.local'), (2, 'https://computer.local'), (2, '')])
def test_bad_trial_settings_are_rejected(phone, host):
    from uuid import UUID
    with pytest.raises(SystemExit):
        trial.trial_args(['--home-uuid', str(UUID(int=1)), '--phone-uuid', str(UUID(int=phone)),
                          '--core-host', host])
