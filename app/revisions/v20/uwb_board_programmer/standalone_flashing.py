"""One physical EVK at a time: verify identity, back up twice, program, verify.

Only the selected board is required. Original files and earlier backups are kept.
"""
from datetime import datetime,timezone
import hashlib
import json
from pathlib import Path
import re
import struct
import subprocess
import time
from zipfile import BadZipFile, ZipFile
import zlib


def inventory():
    from serial.tools import list_ports
    return [p for p in list_ports.comports() if (p.vid,p.pid)==(0x0403,0x6015) and p.serial_number]


def _pilot_images(value):
    expected={'master':('Type2BP','A1','master'),
              'slave2':('Type2BP','A2','slave'),
              'slave3':('Type2BP','A3','slave'),
              'slave4':('Type2BP','A4','slave'),
              'tag_setup':('Type2DK','Tag','tag_setup'),
              'tag_battery':('Type2DK','Tag','tag_battery')}
    images = value.get('images', [])
    if any(e.get('image_label') == 'tag_ble_calibration' for e in images):
        expected['tag_ble_calibration'] = ('Type2DK', 'Tag', 'tag_ble_calibration')
    if len(images) != len(expected) or {e['image_label'] for e in images} != set(expected):
        raise ValueError('Incomplete provisioned pilot bundle')
    if not all(e.get('config_crc') and
               re.fullmatch(r'\d+\.\d+\.\d+-pilot', e.get('version', '')) and
               (e.get('model'), e.get('anchor_slot'), e.get('role')) == expected[e['image_label']]
               for e in images):
        raise ValueError('Unexpected provisioned pilot metadata')
    return images


def latest_bundle(root):
    """Select a complete six-image pilot; never auto-select diagnostic builds."""
    found=[]
    for path in (Path(root)/'firmware/releases/_experimental').glob('*/bundle-manifest.json'):
        try:
            value=json.loads(path.read_text(encoding='utf8'));images=_pilot_images(value)
            found.append((value.get('created_utc',''),path,images))
        except (ValueError,TypeError,KeyError):
            continue
    if not found:raise ValueError('Build a complete six-image provisioned pilot bundle first')
    _,path,images=max(found,key=lambda row:row[0])
    return path,images


def packaged_pilot_images(root):
    """Inventory metadata from the archived 2.9.0 installer without extracting it."""
    package = Path(root)/'deployment/windows-x64/2.9.0-final/UWB_Board_Programmer_2_9_0_Windows_x64.zip'
    try:
        with ZipFile(package) as archive:
            candidates = []
            for entry in archive.infolist():
                if ('/firmware/releases/_experimental/' not in '/'+entry.filename
                        or not entry.filename.endswith('/bundle-manifest.json') or entry.file_size > 65536):
                    continue
                try:
                    value = json.loads(archive.read(entry))
                    images = _pilot_images(value)
                except (ValueError, TypeError, KeyError):
                    continue
                candidates.append((value.get('created_utc', ''), images))
            return max(candidates, key=lambda entry: entry[0])[1] if candidates else []
    except (OSError, BadZipFile):
        return []


def fleet_firmware_images(root):
    """Read provisioned image manifests by identity instead of a fixed slot list."""
    catalog = {}
    releases = Path(root)/'firmware/releases'
    manifests = list(releases.glob('*/bundle-manifest.json'))
    manifests += list(releases.glob('_experimental/*/bundle-manifest.json'))
    manifests += list(releases.glob('_experimental/*/*/image-manifest.json'))
    manifests += list(releases.glob('_fleet/*/bundle-manifest.json'))
    for path in manifests:
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
            for entry in data.get('images', [data]):
                if (entry.get('model') in ('Type2BP', 'Type2DK') and entry.get('role')
                        in ('master', 'slave', 'tag_battery', 'tag_setup', 'tag_ble_calibration')
                        and all(key in entry for key in ('provisioned_mac', 'config_crc', 'image_label',
                                                        'anchor_slot', 'version', 'file', 'bytes',
                                                        'sha256', 'interval_ms'))):
                    catalog[entry['file']] = entry
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return list(catalog.values())


def matches_slot(entry, role, mac):
    expected = ('Type2DK' if role == 'tag' else 'Type2BP')
    return (entry.get('model') == expected and entry.get('provisioned_mac', '').upper() == mac.upper()
            and (entry.get('role', '').startswith('tag_') if role == 'tag' else entry.get('role') == role))


def validate_image(root,entry):
    root=Path(root).resolve();path=(root/entry['file']).resolve()
    if not path.is_relative_to(root):raise ValueError('Firmware must remain in this workspace')
    raw=path.read_bytes()
    if not 44<=len(raw)<=0x90000 or len(raw)!=entry['bytes']:
        raise ValueError('Image size/allocation mismatch')
    words=struct.unpack('<11I',raw[:44])
    if sum(words[:8])&0xffffffff or zlib.crc32(raw[:40])&0xffffffff!=words[10]:
        raise ValueError('Invalid boot vector/header checksum')
    if hashlib.sha256(raw).hexdigest()!=entry['sha256']:raise ValueError('Firmware SHA-256 mismatch')
    mac=bytes.fromhex(entry['provisioned_mac'])
    role=2 if entry['model']=='Type2DK' else (1 if entry['role']=='master' else 0)
    crc=zlib.crc32(struct.pack('<I8sII',0xE2E11001,mac,entry['interval_ms'],role))&0xffffffff
    if len(mac)!=8 or entry['config_crc']!=f'{crc:08x}':raise ValueError('Provisioning manifest checksum')
    return path


def _identity(port,serial_number):
    matches=[p for p in inventory() if p.device.upper()==port.upper() and p.serial_number==serial_number]
    if len(matches)!=1:raise ValueError('Selected USB identity changed or disconnected')


def flash_selected(root,entry,port,serial_number,log=lambda value:None):
    root=Path(root).resolve();image=validate_image(root,entry);_identity(port,serial_number)
    folder=root/'verification/flash-jobs'/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    folder.mkdir(parents=True,exist_ok=False)
    result=dict(port=port,usb_serial=serial_number,image=str(image),image_label=entry['image_label'],
                mac=entry['provisioned_mac'],program_verify_passed=False,configuration_acknowledged=False,
                protected_tail_written=False,real_rf_measurements_verified=False)
    try:
        log('Reading two backups from '+port+'; keep this board connected')
        from .host_backup import backup_host
        manifest=backup_host(root,port,serial_number)
        result['pre_flash_backup']=str(manifest)
        _identity(port,serial_number)
        log('Backup verified. Programming '+entry['anchor_slot']+' / '+entry['provisioned_mac'])
        command=[str(root/'tools/dk6/DK6Programmer.exe'),'-V','0','-P','1000000','-s',port,'-Y','-p',str(image),'-v']
        program=subprocess.run(command,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=300,
                               creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        with (folder/'programmer.log').open('xb') as output:output.write(program.stdout)
        if program.returncode or b'Memory verified successfully' not in program.stdout:
            raise ValueError('Programming/verify failed; use the saved same-board backup for recovery')
        result['program_verify_passed']=True
        _identity(port,serial_number)
        log('Flash bytes verified. Listening for autonomous configuration acknowledgement')
        import serial
        handle=serial.Serial(port=None,baudrate=3_000_000,timeout=.1)
        handle.port=port;handle.rts=False;handle.dtr=False
        raw=bytearray()
        with handle:
            deadline=time.monotonic()+15
            while time.monotonic()<deadline:raw.extend(handle.read(min(handle.in_waiting or 1,4096)))
        with (folder/'uart.bin').open('xb') as output:output.write(raw)
        text=re.sub(rb'\x1b\[[0-?]*[ -/]*[@-~]',b'',bytes(raw))
        for line in text.splitlines():
            start=line.find(b'{"v":1,')
            if start<0:continue
            try:message=json.JSONDecoder().raw_decode(line[start:].decode('utf8'))[0]
            except (ValueError,UnicodeError):continue
            if message.get('kind')=='hello':
                result['last_hello']=message
                expected_role='tag' if entry['model']=='Type2DK' else entry['role']
                if (message.get('model')==entry['model'] and message.get('role')==expected_role and
                    message.get('version')==entry['version'] and message.get('mac')==entry['provisioned_mac'] and
                    message.get('config_crc')==entry['config_crc'] and message.get('provisioned') is True):
                    result['configuration_acknowledged']=True
        log('Configuration acknowledged' if result['configuration_acknowledged'] else
            'Flash verified; board acknowledgement pending. Check BLE/USB diagnostics before deployment.')
    except Exception as error:
        result['error']=type(error).__name__+': '+str(error);log(result['error'])
    result['report']=str(folder/'report.json')
    with (folder/'report.json').open('x',encoding='utf8') as output:json.dump(result,output,indent=2)
    return result
