import base64
from io import BytesIO
import re
import time

from PIL import Image, ImageFilter, ImageStat
from PIL import ImageChops


def preview(jpeg):
    with Image.open(BytesIO(jpeg)) as source:
        source.thumbnail((480, 360))
        return source.convert('RGB')


def sample(image, *, full_frame=False):
    if not full_frame:
        w, h = image.size
        image = image.crop((w // 10, h // 10, w - w // 10, h - h // 10))
    return image.resize((96, 72), Image.Resampling.BOX).filter(ImageFilter.MedianFilter(3))


def changes(before, now):
    # Remove a global exposure/colour shift before measuring local differences.
    channels = []
    for old, new in zip(before.split(), now.split()):
        offset = ImageStat.Stat(new).median[0] - ImageStat.Stat(old).median[0]
        aligned = old.point(lambda x: max(0, min(255, x + offset)))
        channels.append(ImageChops.difference(aligned, new))
    strongest = ImageChops.lighter(ImageChops.lighter(*channels[:2]), channels[2])
    return strongest.point(lambda x: 255 if x >= 32 else 0)


def significant(mask):
    return mask.histogram()[255] >= mask.width * mask.height * .012


def pair_image(before, after):
    pair = Image.new('RGB', (before.width + after.width, max(before.height, after.height)))
    pair.paste(before)
    pair.paste(after, (before.width, 0))
    return encode_jpeg(pair)


def encode_jpeg(image):
    out = BytesIO()
    image.save(out, 'JPEG', quality=75)
    return base64.b64encode(out.getvalue()).decode('ascii')


class TableWatch:
    def __init__(self, capture, held_direction=None):
        self.capture = capture
        self.held_direction = held_direction
        self.clear()

    def clear(self):
        self.token = self.baseline = self.reference = self.candidate = None
        self.direction = None
        self.object_mode = False
        self.deadline = 0

    def active(self):
        if self.token and time.monotonic() >= self.deadline:
            self.clear()
        return self.token is not None

    def command(self, args, *, command_id, object_mode=False):
        token, op = args.get('watch'), args.get('op')
        if not isinstance(token, str) or not re.fullmatch('[0-9a-f]{32}', token):
            raise ValueError('invalid-watch-id')
        active = self.active()
        if op == 'stop':
            if token == self.token:
                self.clear()
            return {'data': {'status': 'stopped'}}
        if op == 'start':
            if active:
                raise ValueError('watch-already-active')
            direction = args.get('direction')
            if direction is not None and (not self.held_direction or self.held_direction() != direction):
                raise ValueError('saved-direction-not-held')
            frame = preview(self.capture())
            self.direction = direction
            self.object_mode = object_mode
            self.reference, self.baseline = sample(frame, full_frame=object_mode), frame
            self.token = token
            self.deadline = time.monotonic() + (120 if object_mode else 30)
            result = {'data': {'status': 'started'}}
            if object_mode:
                result['data']['pixel_gate'] = True
                result['image'] = encode_jpeg(frame)
            return result
        if not active or token != self.token or self.object_mode != object_mode:
            return {'data': {'status': 'stopped'}}
        if self.direction and self.held_direction() != self.direction:
            self.clear()
            return {'data': {'status': 'stopped'}}
        if object_mode:
            if op == 'status':
                return {'data': {'status': 'active'}}
            if op == 'inspect':
                current = preview(self.capture())
                self.deadline = time.monotonic() + 120
                return {'data': {'status': 'frame'}, 'image': pair_image(self.baseline, current)}
        if op not in ('sample', 'confirm') or (op == 'confirm' and self.candidate is None):
            raise ValueError('invalid-watch-operation')
        frame = preview(self.capture())
        current = sample(frame, full_frame=object_mode)
        mask = changes(self.reference, current)
        self.deadline = time.monotonic() + (120 if object_mode else 30)
        if op == 'sample':
            self.candidate = mask if significant(mask) else None
            return {'data': {'status': 'candidate' if self.candidate is not None else 'quiet'}}
        persistent = significant(ImageChops.darker(self.candidate, mask))
        self.candidate = None
        if not persistent:
            return {'data': {'status': 'quiet'}}
        pair = pair_image(self.baseline, frame)
        # Для распознавания объекта сравниваем с первым кадром, для поиска движения — с последним изменением.
        self.reference = current
        if not object_mode:
            self.baseline = frame
        return {'data': {'status': 'changed'}, 'image': pair}
