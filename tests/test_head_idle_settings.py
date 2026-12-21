import json
import stat

import pytest
import head_idle_settings as preferences
from head_idle_settings import Settings, load_settings, save_settings
from test_head_idle import idle


def test_defaults_and_persisted_settings_survive_a_new_reader(tmp_path):
    path=tmp_path/'robot/head-idle.json'
    assert load_settings(path) == Settings(2,50)
    assert save_settings(Settings(7,31),path) == Settings(7,31)
    assert load_settings(path).to_dict() == {'intervalMinutes':7,'probabilityPercent':31}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(path.parent.glob('.head-idle-*'))


@pytest.mark.parametrize('value', [
    {}, {'intervalMinutes':2,'probabilityPercent':50,'extra':1},
    {'intervalMinutes':0,'probabilityPercent':50}, {'intervalMinutes':1441,'probabilityPercent':50},
    {'intervalMinutes':2.5,'probabilityPercent':50}, {'intervalMinutes':True,'probabilityPercent':50},
    {'intervalMinutes':2,'probabilityPercent':-1}, {'intervalMinutes':2,'probabilityPercent':101},
    {'intervalMinutes':2,'probabilityPercent':False}, {'intervalMinutes':2,'probabilityPercent':'50'},
])
def test_invalid_or_ambiguous_settings_are_rejected(value):
    with pytest.raises(ValueError): Settings.from_dict(value)


def test_invalid_save_preserves_previous_file(tmp_path):
    path=tmp_path/'head-idle.json'
    save_settings(Settings(4,60),path)
    with pytest.raises(ValueError):save_settings(Settings(0,50),path)
    assert load_settings(path) == Settings(4,60)


def test_cli_ack_matches_values_read_by_scheduler(tmp_path,monkeypatch,capsys):
    monkeypatch.setattr(preferences,'SETTINGS_PATH',tmp_path/'head-idle.json')
    assert preferences.main(['set','--interval-minutes','3','--probability-percent','0']) == 0
    assert json.loads(capsys.readouterr().out) == Settings(3,0).to_dict()
    assert preferences.main(['get']) == 0
    assert json.loads(capsys.readouterr().out) == Settings(3,0).to_dict()
    with pytest.raises(SystemExit):preferences.main(['set','--interval-minutes','-1','--probability-percent','50'])
    assert capsys.readouterr().out == ''
    assert load_settings() == Settings(3,0)


def test_live_interval_edit_resets_timer_without_motion(idle):
    scheduler,clock,_,moves,_,_=idle
    settings=[Settings()]
    scheduler.settings_loader=lambda:settings[0]
    scheduler.connection_ok()
    clock.advance(110)
    settings[0]=Settings(3,50)
    scheduler.tick()
    assert not moves and scheduler.next_check == 290
    clock.advance(179)
    scheduler.tick()
    assert not moves
    clock.advance(1)
    scheduler.tick()
    assert moves == ['right']


@pytest.mark.parametrize('chance,expected', [(0,[]),(100,['right'])])
def test_zero_disables_and_hundred_always_moves(idle,chance,expected):
    scheduler,clock,rng,moves,_,_=idle
    rng.chance=.99999 if chance==100 else 0.0
    scheduler.settings_loader=lambda:Settings(1,chance)
    scheduler.connection_ok()
    clock.advance(60)
    scheduler.tick()
    assert moves == expected


def test_edit_during_sequence_returns_center_then_uses_new_interval(idle):
    scheduler,clock,rng,moves,_,_=idle
    settings=[Settings()]
    scheduler.settings_loader=lambda:settings[0]
    rng.pattern=1
    scheduler.connection_ok()
    clock.advance(120)
    scheduler.tick()
    assert moves == ['right']
    settings[0]=Settings(5,0)
    scheduler.tick()
    assert moves == ['right','center'] and not scheduler.plan
    assert scheduler.next_check == 420
    clock.advance(300)
    scheduler.tick()
    assert moves == ['right','center']


def test_bad_file_retains_last_good_values_and_recovery_applies(idle,tmp_path):
    scheduler,clock,_,moves,_,_=idle
    path=tmp_path/'head-idle.json'
    save_settings(Settings(4,0),path)
    scheduler.settings_loader=lambda:load_settings(path)
    scheduler.connection_ok()
    path.write_text('broken JSON')
    scheduler.tick()
    assert scheduler.settings == Settings(4,0) and not moves
    save_settings(Settings(6,100),path)
    scheduler.tick()
    assert scheduler.settings == Settings(6,100) and scheduler.next_check == clock.now+360
