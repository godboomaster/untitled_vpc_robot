from io import BytesIO
from pathlib import Path
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'pi'))
from PIL import Image, ImageDraw
from table_watch import TableWatch
from body import BodyController, BodyError
from device import RuntimeActions, execute

TOKEN = 'a' * 32


def frame(x=None, light=120):
    image = Image.new('RGB', (640, 480), (light, light, light))
    if x is not None:
        ImageDraw.Draw(image).rectangle((x, 150, x+75, 235), fill=(25, 60, 135))
    out = BytesIO()
    image.save(out, format='JPEG')
    return out.getvalue()


def test_fixed_view_comparison_and_deduplication():
    empty, cup, hand = frame(), frame(115), frame(340)
    images = iter([empty, empty, frame(light=185), hand, empty, hand, cup, cup, cup,
                   cup, empty, empty])
    watch = TableWatch(lambda: next(images))
    def result(op):
        return watch.command({'op': op, 'watch': TOKEN}, command_id='c')
    assert result('start')['data']['status'] == 'started'
    for op, expected in [('sample','quiet'), ('sample','quiet'), ('sample','candidate'),
                         ('confirm','quiet'), ('sample','candidate'), ('confirm','quiet'),
                         ('sample','candidate'), ('confirm','changed'), ('sample','quiet'),
                         ('sample','candidate'), ('confirm','changed')]:
        value = result(op)
        assert value['data']['status'] == expected
        if expected == 'changed':
            import base64
            pair = Image.open(BytesIO(base64.b64decode(value['image'])))
            assert pair.size == (960, 360)


@pytest.mark.parametrize('interrupt', ['head.turn', 'head.look', 'body.sleep', 'robot.poweroff', 'disconnect'])
def test_interrupt_and_no_idle_while_watching(interrupt):
    capture = MagicMock(return_value=frame())
    watch = TableWatch(capture)
    watch.command({'op':'start', 'watch':TOKEN}, command_id='start')
    runtime = RuntimeActions({interrupt: MagicMock(return_value={})}, None, watch=watch)
    runtime.idle = MagicMock()
    runtime.idle_tick()
    runtime.idle.tick.assert_not_called()
    if interrupt == 'disconnect':
        runtime.connection_lost()
    else:
        core = MagicMock()
        core.post.return_value = {'ok': True}
        execute(core, 'pi', {'id':'i', 'action':interrupt}, runtime)
    assert watch.command({'op':'sample','watch':TOKEN}, command_id='s')['data']['status'] == 'stopped'
    assert capture.call_count == 1


def test_stale_and_sleeping_requests_cannot_capture():
    watch = TableWatch(MagicMock(return_value=frame()))
    body = BodyController()
    wrapped = body.wrap({'camera.watch':watch.command})
    with pytest.raises(BodyError):
        wrapped['camera.watch']({'op':'start','watch':TOKEN}, command_id='id')
    watch.capture.assert_not_called()
    watch.command({'op':'start','watch':TOKEN}, command_id='start')
    watch.command({'op':'stop','watch':'b'*32}, command_id='old')
    assert watch.active()
    watch.deadline = 0
    assert not watch.active() and watch.baseline is None


def test_object_frames_keep_initial_reference_and_stop_with_session():
    import base64
    images = iter([frame(110),frame(250),frame()])
    watch = TableWatch(lambda: next(images))
    def call(op):
        return watch.command({'op':op, 'watch':TOKEN}, command_id='id', object_mode=True)
    def read(op):
        return Image.open(BytesIO(base64.b64decode(call(op)['image'])))
    initial = read('start')
    assert initial.size == (480,360)
    assert call('status')['data']['status'] == 'active'
    first = read('inspect')
    second = read('inspect')
    assert first.size == (960,360)
    box = (0,0,480,360)
    assert first.crop(box).tobytes() == second.crop(box).tobytes()
    assert first.tobytes() != second.tobytes()
    watch.clear()  # Same cleanup on motion, loss of connection and sleep.
    assert call('status')['data']['status'] == call('inspect')['data']['status'] == 'stopped'


def test_named_view_requires_held_direction_before_capture_and_on_later_frames():
    capture = MagicMock(return_value=frame())
    direction = MagicMock(return_value='right')
    watch = TableWatch(capture, direction)
    args = {'op':'start', 'watch':TOKEN, 'direction':'left'}
    with pytest.raises(ValueError, match='not-held'):
        watch.command(args, command_id='start', object_mode=True)
    capture.assert_not_called()
    args['direction'] = 'right'
    assert watch.command(args, command_id='start', object_mode=True)['data']['status'] == 'started'
    direction.return_value = None
    assert watch.command({'op':'inspect','watch':TOKEN}, command_id='next', object_mode=True)['data']['status'] == 'stopped'
    assert capture.call_count == 1

def test_targeted_pixel_filter_keeps_initial_image_after_unrelated_edge_change():
    import base64
    empty, edge, cup = frame(), frame(0), frame(300)
    images = iter([empty, empty, frame(light=175), edge, empty, edge, edge, edge, cup, cup])
    watch = TableWatch(lambda: next(images))
    def call(op):
        return watch.command({'op': op, 'watch': TOKEN}, command_id='c', object_mode=True)
    assert call('start')['data']['pixel_gate']
    pairs = []
    for op, status in [('sample', 'quiet'), ('sample', 'quiet'), ('sample', 'candidate'),
                       ('confirm', 'quiet'), ('sample', 'candidate'), ('confirm', 'changed'),
                       ('sample', 'quiet'), ('sample', 'candidate'), ('confirm', 'changed')]:
        reply = call(op)
        assert reply['data']['status'] == status
        if status == 'changed':
            pairs.append(Image.open(BytesIO(base64.b64decode(reply['image']))))
        else:
            assert 'image' not in reply
    assert len(pairs) == 2
    # Chroma interpolation can bleed one pixel across the JPEG seam.
    reference_area = (0, 0, 478, 360)
    assert pairs[0].crop(reference_area).tobytes() == pairs[1].crop(reference_area).tobytes()
    assert pairs[0].tobytes() != pairs[1].tobytes()
