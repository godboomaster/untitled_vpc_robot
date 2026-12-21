import base64
import json
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from test_head import profile, gpio, restore_signal_handlers
import head
import head_client
import head_hold
import camera
import body
import device


@pytest.fixture
def held(gpio, monkeypatch):
    data = json.loads(head.PROFILE.read_text())
    data.update(hold_position=True, min_us=1450, max_us=1550,
                direction_mapping_us={'left':1450, 'centre':1500, 'right':1550})
    head.atomic_json(head.PROFILE, data)
    monkeypatch.setattr(head_hold, 'notify', lambda: None)
    worker = head_hold.HoldWorker()
    monkeypatch.setattr(worker, 'wait', lambda duration: None)
    yield worker, gpio
    head_hold.cleanup()


def request(direction='center', mode='turn', n='b', session='c'*32):
    head_hold.renew_lease(session)
    result={'command_id':'hold-'+n, 'nonce':n*32, 'direction':direction, 'mode':mode,
            'hold_session':session, 'expires_at':time.time()+(8 if mode=='look' else 4)}
    if mode=='look':result['rotate']=0
    return result


def test_center_stays_enabled_and_next_pose_has_no_release_gap(held):
    worker, (chip, channel, writes) = held
    first=worker.execute(request())
    assert first['data']['holding'] and first['data']['pwm_off'] is False
    assert channel.exists() and (channel/'enable').read_text()=='1'
    count=len(writes)
    second=worker.execute(request('right',n='d'))
    assert second['data']['pulse_us']==1550
    assert (channel/'duty_cycle').read_text()=='1550000'
    assert [(n,v) for n,v,_ in writes[count:]]==[('duty_cycle','1550000')]
    assert channel.exists()
    head_hold.cleanup()
    assert not channel.exists() and writes[-1][:2]==('enable','0')


def test_photo_is_captured_at_held_pose_and_head_stays_there(held,monkeypatch):
    worker, (_,channel,_) = held
    worker.execute(request())
    def photo(path,rotate,*,timeout_sec):
        assert (channel/'enable').read_text()=='1'
        assert (channel/'duty_cycle').read_text()=='1450000'
        assert timeout_sec==4
        path.write_bytes(b'\xff\xd8HELD\xff\xd9')
    monkeypatch.setattr(camera,'take_photo',photo)
    result=worker.execute(request('left','look',n='e'))
    assert result['data']['captured_while_held'] is True
    assert result['data']['holding'] is True and result['data']['pwm_off'] is False
    assert (channel/'enable').read_text()=='1'


@pytest.mark.parametrize('failure',['timeout','invalid-jpeg','expired-lease'])
def test_capture_failure_releases_the_held_motor(held,monkeypatch,failure):
    worker,(_,channel,_)=held
    worker.execute(request())
    def photo(path,rotate,*,timeout_sec):
        path.write_bytes(b'PARTIAL')
        if failure=='timeout':raise subprocess.TimeoutExpired('camera',timeout_sec)
        if failure=='expired-lease':
            path.write_bytes(b'\xff\xd8FRAME\xff\xd9')
            head_hold.drop_lease()
    monkeypatch.setattr(camera,'take_photo',photo)
    with pytest.raises((subprocess.TimeoutExpired,ValueError,head.HeadError)):
        worker.execute(request('right','look',n='f'))
    assert not channel.exists()
    assert not (head.runtime_dir() / ('result.hold.' + 'f'*32 + '.json')).exists()
    assert not list(head.runtime_dir().glob('image.look.*.jpg'))


@pytest.mark.parametrize('kind',['stale','wrong-session','out-of-envelope','disabled'])
def test_invalid_request_cannot_drive_gpio(held,kind):
    worker,(_,channel,writes)=held
    value=request()
    if kind=='stale':value['expires_at']=time.time()-1
    elif kind=='wrong-session':value['hold_session']='d'*32
    else:
        data=json.loads(head.PROFILE.read_text())
        if kind=='disabled':data['hold_position']=False
        else:data['max_us']=2000
        head.atomic_json(head.PROFILE,data)
    with pytest.raises(head.HeadError):worker.execute(value)
    assert not channel.exists() and not writes


def test_expired_connection_lease_releases_gpio_without_a_new_command(held,monkeypatch):
    _,(_,channel,_)=held
    clock=[1000.0]
    monkeypatch.setattr(head_hold,'time',SimpleNamespace(monotonic=lambda:clock[0],
                       sleep=lambda seconds:clock.__setitem__(0,clock[0]+46)))
    monkeypatch.setattr(head_hold,'supervised',lambda:None)
    monkeypatch.setattr(head_hold.HoldWorker,'wait',lambda self,duration:clock.__setitem__(0,clock[0]+duration))
    head.atomic_json(head.runtime_dir()/'request.hold.json',request())
    head_hold.run()
    assert not channel.exists()
    assert not head_hold.lease_path().exists()


def test_hold_daemon_refuses_to_run_without_systemd_watchdog(held,monkeypatch):
    _,(_,channel,writes)=held
    monkeypatch.delenv('WATCHDOG_USEC',raising=False)
    monkeypatch.delenv('NOTIFY_SOCKET',raising=False)
    with pytest.raises(head.HeadError,match='watchdog'):head_hold.run()
    assert not channel.exists() and not writes


@pytest.fixture
def held_client(held,monkeypatch,tmp_path):
    worker,gpio=held
    def run(args,**kwargs):
        if 'show' in args:return subprocess.CompletedProcess(args,0,'loaded\n','')
        if 'start' in args:
            values=json.loads((head.runtime_dir()/'request.hold.json').read_text())
            (head.runtime_dir()/'request.hold.json').unlink()
            worker.execute(values)
        elif 'stop' in args:head_hold.cleanup()
        elif 'list-units' in args:
            return subprocess.CompletedProcess(args,0,'vpc-head-hold.service loaded active running head\nother.service loaded active running other\n','')
        else:raise AssertionError(args)
        return subprocess.CompletedProcess(args,0,'','')
    proxy=SimpleNamespace(run=run,TimeoutExpired=subprocess.TimeoutExpired)
    monkeypatch.setattr(head_client,'subprocess',proxy)
    monkeypatch.setattr(body,'subprocess',proxy)
    client=head_client.HeadController(head.PROFILE,tmp_path/'ledger.json')
    return client,gpio


def args(direction='center',mode='turn'):
    return {'direction':direction,'expires_at':time.time()+(8 if mode=='look' else 4)}


def test_client_ack_and_duplicate_keep_pose_without_new_motion(held_client):
    client,(_,channel,writes)=held_client
    values=args()
    result=client.turn(values,command_id='c1')
    count=len(writes)
    assert client.turn(values,command_id='c1')==result and len(writes)==count
    client.keepalive()
    assert (channel/'enable').read_text()=='1'
    client.turn(args('right'),command_id='c2')
    with pytest.raises(head.HeadError,match='hold-ended'):
        client.turn(values,command_id='c1')


def test_disconnect_releases_and_reconnect_does_not_resume_pose(held_client):
    client,(_,channel,writes)=held_client
    values=args();client.turn(values,command_id='c1')
    client.release()
    assert not channel.exists()
    count=len(writes);client.keepalive()
    assert len(writes)==count and not head_hold.lease_path().exists()
    with pytest.raises(head.HeadError,match='hold-ended'):client.turn(values,command_id='c1')


def test_sleep_stops_holding_and_idempotent_wake_does_not_move(held_client,monkeypatch):
    client,(_,channel,writes)=held_client
    ctrl=body.BodyController(head_enabled=True,forget_photos=client.forget_photos)
    monkeypatch.setattr(ctrl,'ready',lambda:None)
    def life():return {'expires_at':time.time()+10,'_body_session':ctrl.session}
    ctrl.wake(life(),command_id='w1');client.turn(args(),command_id='h1')
    count=len(writes)
    awake=ctrl.wake(life(),command_id='w2')
    assert awake['data']['pwm_off'] is False and len(writes)==count
    asleep=ctrl.sleep(life(),command_id='s1')
    assert asleep['data']['pwm_off'] is True and not channel.exists()
    client.keepalive()
    assert client._holding is None


def test_stop_hook_stops_only_managed_units_and_releases_gpio(held_client):
    client,(_,channel,_)=held_client
    client.turn(args(),command_id='h1')
    head_client.release_managed()
    assert not channel.exists() and not head_hold.lease_path().exists()


def test_held_gaze_returns_jpeg_and_retains_pose(held_client,monkeypatch):
    client,(_,channel,_)=held_client
    monkeypatch.setattr(camera,'take_photo',lambda path,*a,**k:path.write_bytes(b'\xff\xd8LOOK\xff\xd9'))
    result=client.look(args('right','look'),command_id='look1')
    assert base64.b64decode(result['image'])==b'\xff\xd8LOOK\xff\xd9'
    assert result['data']['holding'] and (channel/'enable').read_text()=='1'
    assert not list(head.runtime_dir().glob('image.look.*.jpg'))


def test_transport_error_releases_head_and_never_replays_a_command(monkeypatch):
    hooks=SimpleNamespace(keepalive=MagicMock(),release=MagicMock())
    actions=device.RuntimeActions({},hooks)
    class Core:
        url='fake-core'
        count=0
        def connect(self,hello):
            self.count+=1
            if self.count>1:raise KeyboardInterrupt
            return ''
        def get(self,*a,**k):raise device.requests.ConnectionError('disconnected')
    monkeypatch.setattr(device.time,'sleep',lambda seconds:None)
    with pytest.raises(KeyboardInterrupt):device.run(Core(),'pi','Robot',[],actions)
    assert hooks.keepalive.call_count==1 and hooks.release.call_count>=1


def test_client_stop_does_not_block_on_dependent_unit_stop_jobs(held_client,monkeypatch):
    client,(_,channel,_)=held_client
    client.turn(args(),command_id='h1')
    original=head_client.subprocess.run
    calls=[]
    def run(argv,**kwargs):
        if 'stop' in argv:
            calls.append(argv)
            assert not head_hold.lease_path().exists()
            return subprocess.CompletedProcess(argv,0,'','')
        return original(argv,**kwargs)
    monkeypatch.setattr(head_client.subprocess,'run',run)
    monkeypatch.setattr(head_client.time,'sleep',lambda seconds:head_hold.cleanup())
    head_client.release_managed()
    assert not channel.exists() and '--no-block' in calls[0]


@pytest.mark.parametrize('source,target', [('left','right'), ('right','left')])
def test_opposite_side_turns_hold_center_before_target_without_releasing_pwm(held,monkeypatch,source,target):
    worker,(_,channel,writes)=held
    worker.execute(request(source))
    count=len(writes);observed=[]
    def wait(duration):
        owner=json.loads((head.runtime_dir()/'owner.json').read_text())
        observed.append((duration,owner['direction'],(channel/'duty_cycle').read_text()))
        assert (channel/'enable').read_text()=='1'
    monkeypatch.setattr(worker,'wait',wait)
    result=worker.execute(request(target,n='d'))
    target_pulse=head.Calibration.load().pulse(target)
    assert [(n,v) for n,v,_ in writes[count:]]==[('duty_cycle','1500000'),('duty_cycle',str(target_pulse*1000))]
    assert observed==[(.5,'center','1500000'),(head.HOLD_SEC,target,str(target_pulse*1000))]
    assert result['data']['via_center'] is True and result['data']['center_hold_ms']==500
    assert result['data']['holding'] is True


@pytest.mark.parametrize('source,target', [('left','left'),('right','right'),('center','left'),('center','right'),('left','center'),('right','center')])
def test_same_side_and_center_requests_do_not_add_a_center_pause(held,monkeypatch,source,target):
    worker,(_,channel,writes)=held
    worker.execute(request(source));count=len(writes);waits=[]
    monkeypatch.setattr(worker,'wait',waits.append)
    result=worker.execute(request(target,n='d'))
    assert [(n,v) for n,v,_ in writes[count:]]==[('duty_cycle',str(head.Calibration.load().pulse(target)*1000))]
    assert waits==[head.HOLD_SEC] and result['data']['via_center'] is False


@pytest.mark.parametrize('target',['left','right'])
def test_unknown_starting_position_centers_before_first_side_request(held,monkeypatch,target):
    worker,(_,channel,writes)=held;observed=[]
    def wait(duration):
        observed.append((duration,(channel/'duty_cycle').read_text()))
    monkeypatch.setattr(worker,'wait',wait)
    result=worker.execute(request(target))
    assert observed==[(.5,'1500000'),(head.HOLD_SEC,str(head.Calibration.load().pulse(target)*1000))]
    assert result['data']['via_center'] is True


def test_opposite_side_gaze_captures_only_after_center_and_target_settle(held,monkeypatch):
    worker,(_,channel,_)=held;worker.execute(request('right'));events=[]
    monkeypatch.setattr(worker,'wait',lambda duration:events.append((duration,(channel/'duty_cycle').read_text())))
    def capture(path,rotate,*,timeout_sec):
        assert events==[(.5,'1500000'),(head.LOOK_SETTLE_SEC,'1450000')]
        assert (channel/'enable').read_text()=='1'
        path.write_bytes(b'\xff\xd8FINAL\xff\xd9')
    monkeypatch.setattr(camera,'take_photo',capture)
    result=worker.execute(request('left','look',n='d'))
    assert result['data']['via_center'] and result['data']['captured_while_held']
    assert (channel/'duty_cycle').read_text()=='1450000'


def test_lease_lost_at_center_does_not_move_to_target_or_take_photo(held,monkeypatch):
    worker,(_,channel,writes)=held;worker.execute(request('right'));count=len(writes)
    def wait(duration):
        assert duration==.5 and (channel/'duty_cycle').read_text()=='1500000'
        head_hold.drop_lease()
    monkeypatch.setattr(worker,'wait',wait);photo=MagicMock();monkeypatch.setattr(camera,'take_photo',photo)
    with pytest.raises(head.HeadError,match='lease-expired'):
        worker.execute(request('left','look',n='d'))
    assert [v for n,v,_ in writes[count:] if n=='duty_cycle']==['1500000']
    assert not channel.exists() and not (head.runtime_dir()/('result.hold.'+'d'*32+'.json')).exists()
    assert not list(head.runtime_dir().glob('image.look.*.jpg'));photo.assert_not_called()


def test_delayed_center_stage_cannot_continue_after_command_budget_expires(held,monkeypatch):
    worker,(_,channel,writes)=held;worker.execute(request('right'));count=len(writes);clock=[time.time()]
    values=request('left',n='d');values['expires_at']=clock[0]+2
    monkeypatch.setattr(head,'time',SimpleNamespace(time=lambda:clock[0]))
    monkeypatch.setattr(worker,'wait',lambda duration:clock.__setitem__(0,clock[0]+1.2))
    with pytest.raises(head.HeadError,match='expired'):
        worker.execute(values)
    assert [v for n,v,_ in writes[count:] if n=='duty_cycle']==['1500000']
    assert not channel.exists()


def test_changed_pwm_readback_is_not_used_as_a_known_start_position(held):
    worker,(_,channel,writes)=held;worker.execute(request('right'))
    (channel/'duty_cycle').write_text('1540000');count=len(writes)
    with pytest.raises(head.HeadError,match='owner-lost'):
        worker.execute(request('left',n='d'))
    assert not [v for n,v,_ in writes[count:] if n=='duty_cycle'] and not channel.exists()


def test_center_gaze_returns_from_a_side_and_photographs_while_center_is_held(held_client,monkeypatch):
    client,(_,channel,writes)=held_client
    client.turn(args('right'),command_id='before-center-look');count=len(writes)
    def capture(path,rotate,*,timeout_sec):
        assert (channel/'duty_cycle').read_text()=='1500000' and (channel/'enable').read_text()=='1'
        path.write_bytes(b'\xff\xd8CENTER\xff\xd9')
    monkeypatch.setattr(camera,'take_photo',capture)
    result=client.look(args('center','look'),command_id='center-look')
    assert result['data']['direction']=='center' and result['data']['pulse_us']==1500
    assert result['data']['captured_while_held'] is True and result['data']['holding'] is True
    assert base64.b64decode(result['image'])==b'\xff\xd8CENTER\xff\xd9'
    assert [(n,v) for n,v,_ in writes[count:]]==[('duty_cycle','1500000')]
    assert not list(head.runtime_dir().glob('image.look.*.jpg'))
