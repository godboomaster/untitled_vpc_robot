import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import tempfile

SETTINGS_PATH = Path.home() / '.config/vpc-robot/head-idle.json'


@dataclass(frozen=True)
class Settings:
    interval_minutes: int = 2
    probability_percent: int = 50

    def validate(self):
        if type(self.interval_minutes) is not int or not 1 <= self.interval_minutes <= 1440:
            raise ValueError('intervalMinutes must be an integer from 1 to 1440')
        if type(self.probability_percent) is not int or not 0 <= self.probability_percent <= 100:
            raise ValueError('probabilityPercent must be an integer from 0 to 100')
        return self

    def to_dict(self):
        return {'intervalMinutes': self.interval_minutes, 'probabilityPercent': self.probability_percent}

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, dict) or set(value) != {'intervalMinutes', 'probabilityPercent'}:
            raise ValueError('invalid head-idle settings')
        return cls(value['intervalMinutes'], value['probabilityPercent']).validate()


def load_settings(path=None):
    path = SETTINGS_PATH if path is None else Path(path)
    try:
        with path.open() as source:
            data = source.read(4097)
    except FileNotFoundError:
        return Settings()
    if len(data) > 4096:
        raise ValueError('head-idle settings file too large')
    return Settings.from_dict(json.loads(data))


def save_settings(settings, path=None):
    settings.validate()
    path = SETTINGS_PATH if path is None else Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.head-idle-', delete=False) as output:
            name = output.name
            json.dump(settings.to_dict(), output)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, path)
    finally:
        if name is not None:
            Path(name).unlink(missing_ok=True)
    return load_settings(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Read or save idle-head preferences without moving the head')
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('get')
    update = commands.add_parser('set')
    update.add_argument('--interval-minutes', required=True, type=int)
    update.add_argument('--probability-percent', required=True, type=int)
    args = parser.parse_args(argv)
    try:
        settings = (load_settings() if args.action == 'get' else
                    save_settings(Settings(args.interval_minutes, args.probability_percent)))
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(settings.to_dict()))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
