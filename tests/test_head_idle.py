import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import body
import device
import head
from head_idle import IdleHead, PATTERNS
from head_idle_settings import Settings
from test_head import profile, gpio, restore_signal_handlers
from test_head_hold import held, held_client, args


class Clock:
    now = 0.0
    def __call__(self): return self.now
    def advance(self, seconds): self.now += seconds


class Random:
    def __init__(self, chance=0.49, pattern=0):
        self.chance, self.pattern, self.calls = chance, pattern, 0
    def random(self):
        self.calls += 1
        return self.chance
    def choice(self, choices):
        assert choices == PATTERNS
        return choices[self.pattern]


@pytest.fixture
def idle():
    clock, rng, moves = Clock(), Random(), []
    status = {'state':'awake', 'session':'a'*32}
    def turn(values, *, command_id):
        assert values['_body_session'] == status['session']
        assert len(command_id) <= 32
        moves.append(values['direction'])
    release = MagicMock()
    scheduler = IdleHead(turn, lambda:status, release=release, clock=clock, rng=rng, settings_loader=lambda:Settings())
    return scheduler, clock, rng, moves, status, release


@pytest.mark.parametrize('pattern,expected', [(0,['right','center']), (1,['right','left','center'])])
def test_two_minute_lottery_and_sequences_always_return_center(idle, pattern, expected):
    scheduler, clock, rng, moves, _, _ = idle
    rng.pattern = pattern
    scheduler.connection_ok()
    assert scheduler.poll_wait(25) == 25
    clock.advance(119.5)
    assert scheduler.poll_wait(25) == .5
    scheduler.tick()
    assert not moves and rng.calls == 0
    clock.advance(.5)
    for _ in expected:
        scheduler.tick()
        if scheduler.plan: assert scheduler.poll_wait(25) == 0
    assert moves == expected and not scheduler.displaced
    scheduler.tick()
    assert moves == expected and rng.calls == 1
    assert scheduler.poll_wait(25) == 25


def test_half_probability_skip_has_no_catch_up_or_busy_loop(idle):
    scheduler, clock, rng, moves, _, _ = idle
    rng.chance = .5
    scheduler.connection_ok()
    clock.advance(1000)
    scheduler.tick()
    scheduler.tick()
    assert not moves and rng.calls == 1 and scheduler.next_check == 1120
    assert scheduler.poll_wait(25) == 25


@pytest.mark.parametrize('state', [None, {}, {'state':'asleep','session':'a'*32},
                                   {'state':'awake','session':'bad'}])
def test_asleep_offline_or_invalid_body_never_moves(idle, state):
    scheduler, clock, _, moves, _, _ = idle
    scheduler.body_status = lambda:state
    scheduler.connection_ok()
    clock.advance(500)
    scheduler.tick()
    assert not moves and scheduler.next_check is None


def test_link_loss_drops_sequence_and_reconnect_waits_full_interval(idle):
    scheduler, clock, _, moves, _, _ = idle
    clock.advance(500)
    scheduler.tick()
    assert not moves
    scheduler.connection_ok()
    clock.advance(120)
    scheduler.tick()
    assert moves == ['right']
    scheduler.connection_lost()
    clock.advance(1000)
    scheduler.connection_ok()
    scheduler.tick()
    assert moves == ['right'] and not scheduler.plan
    assert scheduler.next_check == clock.now + 120


@pytest.mark.parametrize('action,restore', [('head.turn',False),('head.look',False),
    ('body.sleep',False),('robot.poweroff',False),('camera.snapshot',True),('body.wake',True)])
def test_manual_commands_cancel_sequence_and_reset_timer(idle, action, restore):
    scheduler, clock, rng, moves, _, _ = idle
    rng.pattern = 1
    scheduler.connection_ok()
    clock.advance(120)
    scheduler.tick()
    clock.advance(3)
    scheduler.before_command(action)
    scheduler.tick()
    assert moves == (['right','center'] if restore else ['right'])
    assert not scheduler.plan and scheduler.next_check == 243


def test_sleep_and_new_body_session_restart_interval(idle):
    scheduler, clock, _, moves, status, _ = idle
    scheduler.connection_ok()
    clock.advance(120)
    scheduler.tick()
    status.update(state='asleep', session='b'*32)
    scheduler.tick()
    assert not scheduler.plan and scheduler.next_check is None
    status.update(state='awake',session='c'*32)
    scheduler.connection_ok()
    scheduler.tick()
    assert moves == ['right'] and scheduler.next_check == 240


def test_step_error_releases_motor_and_does_not_retry(idle):
    scheduler, clock, _, moves, _, release = idle
    scheduler.turn = MagicMock(side_effect=RuntimeError('worker stopped'))
    scheduler.connection_ok()
    clock.advance(120)
    scheduler.tick()
    scheduler.tick()
    assert scheduler.turn.call_count == 1 and not scheduler.plan
    assert scheduler.next_check == 240
    release.assert_called_once_with()


def test_idle_mode_clamps_real_worker_but_keeps_manual_calibration(held_client):
    client, (_, channel, writes) = held_client
    data=json.loads(head.PROFILE.read_text())
    data.update(min_us=1400,max_us=1600,direction_mapping_us={'left':1400,'centre':1500,'right':1600})
    head.atomic_json(head.PROFILE,data)
    for i,(direction,pulse) in enumerate([('center',1500),('right',1575),('right',1575),('left',1425),('center',1500)]):
        result=client.idle_turn(args(direction),command_id='idle-'+str(i))
        assert result['data']['pulse_us'] == pulse and result['data']['idle_motion'] is True
        assert (channel/'enable').read_text() == '1'
        assert (channel/'duty_cycle').read_text() == str(pulse*1000)
        if i == 0: initial_writes = len(writes)
    assert not any(name=='enable' and value=='0' for name,value,_ in writes[initial_writes:])
    assert all(1425000 <= int(value) <= 1575000 for name,value,_ in writes if name=='duty_cycle')
    result=client.turn(args('right'),command_id='manual')
    assert result['data']['pulse_us'] == 1600
    client.release()
    assert not channel.exists()


def test_internal_idle_action_is_body_guarded_and_not_advertised():
    ctrl=body.BodyController()
    handler=MagicMock()
    actions=ctrl.wrap({'_head_idle':handler})
    wrapped=actions.pop('_head_idle')
    runtime=device.RuntimeActions(actions,SimpleNamespace(),wrapped)
    assert '_head_idle' not in runtime
    with pytest.raises(body.BodyError,match='asleep'):
        wrapped({'_body_session':ctrl.session},command_id='idle')
    handler.assert_not_called()


def test_lost_hold_keepalive_cancels_sequence(idle):
    scheduler, clock, _, moves, _, _ = idle
    runtime=device.RuntimeActions({},SimpleNamespace(keepalive=lambda:False))
    runtime.idle=scheduler
    scheduler.connection_ok()
    clock.advance(120)
    scheduler.tick()
    runtime.connection_ok()
    scheduler.tick()
    assert moves == ['right'] and not scheduler.plan
    assert scheduler.next_check == 240


def test_poll_prioritizes_new_manual_command_between_idle_steps(idle):
    scheduler, clock, _, moves, _, _ = idle
    actions=device.RuntimeActions({'camera.snapshot':lambda *a,**k: {'data':{}}},SimpleNamespace())
    actions.idle=scheduler
    class Core:
        url='fake'
        count=0
        def connect(self, hello): return ''
        def get(self, path, params, **kwargs):
            self.count+=1
            if self.count==1:
                clock.advance(120)
                commands=[]
            elif self.count==2:
                assert params['wait']==0
                commands=[{'id':'photo','action':'camera.snapshot','args':{}}]
            else: raise KeyboardInterrupt
            return SimpleNamespace(status_code=200,raise_for_status=lambda:None,json=lambda:{'commands':commands})
        def post(self,*a,**kwargs): return {'ok':True}
    with pytest.raises(KeyboardInterrupt):device.run(Core(),'pi','Robot',[],actions)
    assert moves == ['right','center'] and not scheduler.plan


def test_manual_head_ack_announces_idle_mode(idle):
    scheduler, *_ = idle
    actions=device.RuntimeActions({'head.turn':lambda *a,**k:{'data':{'holding':True}}},SimpleNamespace())
    actions.idle=scheduler
    core=SimpleNamespace(post=MagicMock(return_value={'ok':True}))
    device.execute(core,'pi',{'id':'turn','action':'head.turn','args':{}},actions)
    assert core.post.call_args.args[1]['data']['idle_enabled'] is True
