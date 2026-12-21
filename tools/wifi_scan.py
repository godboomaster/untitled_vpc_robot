import argparse
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import time
from datetime import datetime, timezone


def run(argv, timeout=15):
    try:
        p = subprocess.run(argv, text=True, capture_output=True, timeout=timeout)
        return {'argv': argv, 'rc': p.returncode, 'out': p.stdout, 'err': p.stderr}
    except (OSError, subprocess.TimeoutExpired) as error:
        return {'argv': argv, 'error': type(error).__name__ + ': ' + str(error)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('ssid', help='Wi-Fi network name')
    ssid = parser.parse_args().ssid
    if not 1 <= len(ssid.encode()) <= 32:
        parser.error('SSID must contain 1 to 32 bytes')
    if os.geteuid() != 0:
        raise SystemExit('Run with sudo: NetworkManager requires administrator rights for a fresh Wi-Fi scan.')
    os.umask(0o077)
    account = pwd.getpwnam(os.environ.get('SUDO_USER', 'pi'))
    root = Path(account.pw_dir) / '.local/state/vpc-robot/wifi-diagnostics'
    root.mkdir(parents=True, exist_ok=True)
    output = root / ('scan-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
    output.mkdir(mode=0o700)
    nm = '/usr/bin/nmcli'
    data = {'timestamp_utc': datetime.now(timezone.utc).isoformat(), 'ssid': ssid,
            'connection_before': run([nm, '-t', '-f', 'NAME,DEVICE', 'connection', 'show', '--active']),
            'link_before': run(['/usr/sbin/iw', 'dev', 'wlan0', 'link'])}
    data['rescan'] = run([nm, 'device', 'wifi', 'rescan', 'ifname', 'wlan0', 'ssid', ssid])
    data['network_found'] = False
    if data['rescan'].get('rc') == 0:
        for _ in range(6):
            time.sleep(2)
            names = run([nm, '-g', 'SSID', 'device', 'wifi', 'list', 'ifname', 'wlan0', '--rescan', 'no'])
            if ssid in names.get('out', '').splitlines():
                data['network_found'] = True
                break
    data['networks'] = run([nm, '-f', 'IN-USE,SSID,BSSID,FREQ,CHAN,SIGNAL,SECURITY', 'device', 'wifi', 'list', 'ifname', 'wlan0', '--rescan', 'no'])
    dump = run(['/usr/sbin/iw', 'dev', 'wlan0', 'scan', 'dump'])
    if dump.get('rc') == 0:
        blocks = re.split(r'(?m)(?=^BSS )', dump['out'])
        dump['out'] = '\n'.join(block for block in blocks if re.search(r'(?m)^\s*SSID: ' + re.escape(ssid) + r'\s*$', block))
    data['beacon'] = dump
    data['power_save'] = run(['/usr/sbin/iw', 'dev', 'wlan0', 'get', 'power_save'])
    data['regdomain'] = run(['/usr/sbin/iw', 'reg', 'get'])
    data['connection_after'] = run([nm, '-t', '-f', 'NAME,DEVICE', 'connection', 'show', '--active'])
    data['kernel_wifi'] = run(['/usr/bin/journalctl', '-b', '-k', '-n', '300', '--no-pager', '-o', 'short-iso'])
    data['kernel_wifi']['out'] = '\n'.join(line for line in data['kernel_wifi'].get('out', '').splitlines()
                                            if any(word in line.lower() for word in ('brcmf', 'wlan', 'cfg80211', 'voltage')))
    data['network_log'] = run(['/usr/bin/journalctl', '-b', '-u', 'NetworkManager', '-u', 'wpa_supplicant', '-n', '120', '--no-pager', '-o', 'short-iso'])
    target = output / 'result.json'
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    os.chown(target, account.pw_uid, account.pw_gid)
    os.chown(output, account.pw_uid, account.pw_gid)
    os.chown(root, account.pw_uid, account.pw_gid)
    print(json.dumps({'network_found': data['network_found'], 'scan_rc': data['rescan'].get('rc'), 'result': str(target)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
