"""Десятиминутная проверка Wi-Fi на Pi. Запуск через sudo с аргументом start."""
import argparse
import ipaddress
import re
from uuid import UUID
import json
import os
from pathlib import Path
import pwd
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone

HOME = os.environ.get('VPC_WIFI_HOME_UUID')
PHONE = os.environ.get('VPC_WIFI_PHONE_UUID')
CORE_HOST = os.environ.get('VPC_WIFI_CORE_HOST')
NM = '/usr/bin/nmcli'
UNIT = 'vpc-wifi-diagnostic'
DURATION = 600
DELAY = 45
ACTIVE_PROBE_SEC = 300


def run(argv, timeout=15):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return {'rc': p.returncode, 'out': p.stdout, 'err': p.stderr}
    except (OSError, subprocess.TimeoutExpired) as e:
        return {'rc': -1, 'error': type(e).__name__ + ': ' + str(e)}


def share(path):
    account = pwd.getpwnam('pi')
    os.chown(path, account.pw_uid, account.pw_gid)


def save(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        share(name)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def active():
    r = run([NM, '-t', '-f', 'UUID,DEVICE', 'connection', 'show', '--active'], 5)
    return next((line.split(':', 1)[0] for line in r.get('out', '').splitlines() if line.endswith(':wlan0')), None)


def cleanup(output):
    original = json.loads((output / 'initial.json').read_text())
    result = {}
    if active() != HOME:
        result['home_activation'] = run([NM, '--wait', '30', 'connection', 'up', 'uuid', HOME, 'ifname', 'wlan0'], 35)
    result['returned_home'] = active() == HOME
    result['logging_restore'] = run([NM, 'general', 'logging', 'level', original['logging_level'], 'domains', original['logging_domains']], 5)
    save(output / 'cleanup.json', result)
    return result


def trial_args(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument('--home-uuid', required=True, type=UUID)
    parser.add_argument('--phone-uuid', required=True, type=UUID)
    parser.add_argument('--core-host', required=True)
    args = parser.parse_args(argv)
    if args.home_uuid == args.phone_uuid:
        parser.error('Choose two different network profiles')
    if not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.local', args.core_host, re.I):
        parser.error('Expected an mDNS hostname such as computer.local')
    return str(args.home_uuid), str(args.phone_uuid), args.core_host


def start():
    if active() != HOME:
        raise SystemExit('Home Wi-Fi must be active before starting the trial.')
    if Path('/sys/class/pwm/pwmchip0/pwm1').exists():
        raise SystemExit('Put the robot body to sleep before the trial; PWM must be released.')
    level = run([NM, '-g', 'LEVEL', 'general', 'logging'])
    domains = run([NM, '-g', 'DOMAINS', 'general', 'logging'])
    if level['rc'] or domains['rc']:
        raise SystemExit('Could not save current logging settings; no trial started.')
    for uuid in (HOME, PHONE):
        check = run([NM, '-g', 'connection.uuid', 'connection', 'show', 'uuid', uuid])
        if check['rc']:
            raise SystemExit('A required saved connection is missing; no trial started.')
    root = Path(pwd.getpwnam('pi').pw_dir) / '.local/state/vpc-robot/wifi-diagnostics'
    root.mkdir(parents=True, exist_ok=True)
    output = root / ('trial-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
    output.mkdir(mode=0o700)
    share(output)
    save(output / 'initial.json', {'logging_level': level['out'].strip(), 'logging_domains': domains['out'].strip(),
                                  'phase': 'scheduled', 'duration_sec': DURATION, 'delay_sec': DELAY,
                                  'traffic_plan': 'active300_then_passive300'})
    script = str(Path(__file__).resolve())
    result = run(['systemd-run', '--quiet', '--collect', '--unit=' + UNIT,
                  '--setenv=VPC_WIFI_HOME_UUID=' + HOME,
                  '--setenv=VPC_WIFI_PHONE_UUID=' + PHONE,
                  '--setenv=VPC_WIFI_CORE_HOST=' + CORE_HOST,
                  '--property=Type=exec', '--property=Restart=no', '--property=RuntimeMaxSec=14min',
                  '--property=TimeoutStopSec=60s', '--property=UMask=0077',
                  '--property=ExecStopPost=/usr/bin/python3 ' + script + ' cleanup ' + str(output),
                  '/usr/bin/python3', script, 'worker', str(output)])
    save(output / 'launch.json', result)
    if result['rc']:
        raise SystemExit('Could not start trial: ' + result.get('err', result.get('error', '')))
    print(json.dumps({'unit': UNIT, 'switch_in_sec': DELAY, 'duration_sec': DURATION, 'output': str(output)}), flush=True)


def http_status(url):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(url, headers={'User-Agent': 'vpc-robot-network-check/1.0'})
        with opener.open(request, timeout=3) as response:
            return response.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        return type(e).__name__


def core_status():
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root / 'pi'), str(root)]
    from core_addr import resolve
    address = resolve(CORE_HOST, 'wlan0')
    return {'address': address, 'http': http_status('http://' + address + ':8000/api/health') if address else 'avahi-unresolved'}


def gateway_ping():
    routes = run(['ip', '-j', '-4', 'route', 'show', 'default', 'dev', 'wlan0'], 3)
    try:
        gateway = next(route['gateway'] for route in json.loads(routes.get('out', '[]')) if route.get('gateway'))
        if not ipaddress.ip_address(gateway).is_private:
            return {'error': 'gateway-not-local'}
        return {'gateway': gateway, 'ping': run(['ping', '-n', '-c', '1', '-W', '1', gateway], 2)}
    except (ValueError, StopIteration):
        return {'error': 'no-default-gateway'}


def worker(output):
    record = {'phase': 'waiting-before-switch', 'samples': [], 'start_epoch': time.time()}
    events = None
    event_file = None
    save(output / 'result.json', record)
    try:
        time.sleep(DELAY)
        record['logging_debug'] = run([NM, 'general', 'logging', 'level', 'DEBUG', 'domains', 'WIFI,SUPPLICANT,DEVICE,DHCP4,PLATFORM,CORE,AUDIT'])
        event_file = (output / 'iw-events.log').open('wb')
        share(output / 'iw-events.log')
        events = subprocess.Popen(['/usr/sbin/iw', 'event', '-t'], stdout=event_file, stderr=subprocess.STDOUT)
        record['phone_attempt_epoch'] = time.time()
        record['phone_activation'] = run([NM, '--wait', '40', 'connection', 'up', 'uuid', PHONE, 'ifname', 'wlan0'], 45)
        if record['phone_activation']['rc'] or active() != PHONE:
            record['phase'] = 'phone-activation-failed'
            return
        record['phase'] = 'testing-phone'
        record['phone_active_epoch'] = time.time()
        started = time.monotonic()
        while True:
            sample = {'elapsed_sec': round(time.monotonic() - started, 2), 'active_uuid': active(),
                      'link': run(['/usr/sbin/iw', 'dev', 'wlan0', 'link']),
                      'power_save': run(['/usr/sbin/iw', 'dev', 'wlan0', 'get', 'power_save']),
                      'throttled': run(['vcgencmd', 'get_throttled'])}
            sample['probe_mode'] = 'active' if sample['elapsed_sec'] < ACTIVE_PROBE_SEC else 'passive'
            if sample['probe_mode'] == 'active':
                sample['gateway'] = gateway_ping()
                if len(record['samples']) % 4 == 0:
                    sample['internet_http'] = http_status('https://www.raspberrypi.com/robots.txt')
                    core = core_status()
                    sample.update(core_http=core['http'], core_ip=core['address'])
            else:
                record.setdefault('passive_started_epoch', time.time())
            record['samples'].append(sample)
            save(output / 'result.json', record)
            if sample['active_uuid'] not in (None, PHONE):
                record['phase'] = 'left-phone-profile'
                break
            if time.monotonic() - started >= DURATION:
                record['phase'] = 'completed-duration'
                break
            time.sleep(5)
    except BaseException as e:
        record['phase'] = 'error-or-interrupted'
        record['error'] = type(e).__name__ + ': ' + str(e)
    finally:
        if events is not None:
            events.terminate()
            try:
                events.wait(timeout=2)
            except subprocess.TimeoutExpired:
                events.kill()
                events.wait(timeout=2)
        if event_file is not None:
            event_file.close()
        record['trial_end_epoch'] = time.time()
        save(output / 'result.json', record)
        # Recover connectivity first, even if journal collection later hangs.
        record['cleanup'] = cleanup(output)
        since = '@' + str(int(record['start_epoch']))
        until = '@' + str(int(record['trial_end_epoch']) + 1)
        record['network_log'] = run(['journalctl', '-u', 'NetworkManager', '-u', 'wpa_supplicant', '--since', since, '--until', until, '--no-pager', '-o', 'short-iso'], 20)
        record['kernel_log'] = run(['journalctl', '-k', '--since', since, '--until', until, '--no-pager', '-o', 'short-iso'], 20)
        record['after_test_scan'] = run([NM, 'device', 'wifi', 'rescan', 'ifname', 'wlan0'])
        time.sleep(4)
        record['after_test_networks'] = run([NM, '-f', 'SSID,BSSID,FREQ,SIGNAL,SECURITY', 'device', 'wifi', 'list', 'ifname', 'wlan0', '--rescan', 'no'])
        record['end_epoch'] = time.time()
        save(output / 'result.json', record)


def interrupted(signum, frame):
    raise SystemExit(128 + signum)


if __name__ == '__main__':
    if os.geteuid() != 0:
        raise SystemExit('Administrator password is needed: run this helper with sudo.')
    os.umask(0o077)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, interrupted)
    mode = sys.argv[1] if len(sys.argv) > 1 else 'invalid'
    if mode == 'start':
        HOME, PHONE, CORE_HOST = trial_args(sys.argv[2:])
        start()
    elif mode in ('worker', 'cleanup') and not (HOME and PHONE and CORE_HOST):
        raise SystemExit('Missing network settings for the trial service.')
    elif mode == 'worker' and len(sys.argv) == 3:
        worker(Path(sys.argv[2]))
    elif mode == 'cleanup' and len(sys.argv) == 3:
        result = cleanup(Path(sys.argv[2]))
        raise SystemExit(0 if result['returned_home'] and result['logging_restore']['rc'] == 0 else 1)
    else:
        raise SystemExit('Use start; worker/cleanup are run only by the transient service.')
