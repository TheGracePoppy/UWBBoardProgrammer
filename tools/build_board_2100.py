"""Build one identity without accessing a COM port. Requires local licensed SDK inputs."""
import argparse
import json
import os
from pathlib import Path
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SLOTS = {'MA1': ('master', 1), 'SA1': ('slave2', 2), 'SA2': ('slave3', 3),
         'SA3': ('slave4', 4), 'MA2': ('master', 5), 'SA4': ('slave6', 6),
         'T1': ('tag_ble_calibration', 1), 'T2': ('tag_ble_calibration', 2)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('board', choices=SLOTS)
    parser.add_argument('--sdk-workspace', type=Path, required=True)
    args = parser.parse_args()
    os.environ['UBP_LOCAL_SDK_WORKSPACE'] = str(args.sdk_workspace.resolve(strict=True))
    role, slot = SLOTS[args.board]
    options = {}
    if args.board.startswith('T'):
        import build_firmware_battery_recovery_v1 as builder
        options['tag_slot'] = slot
    else:
        import build_firmware_auto_survey_v2 as builder
        options['master_slot'] = slot if role == 'master' else 1
    with tempfile.TemporaryDirectory(prefix='ubp2100-') as scratch:
        image = builder.build(role, scratch=Path(scratch), **options)
    expected = '020000000000' + ('01' if args.board.startswith('T') else '00') + f'{slot:02X}'
    if image['provisioned_mac'] != expected:
        raise ValueError('Provisioned MAC mismatch')
    image['board_id'] = args.board
    release = ROOT / 'firmware/releases/_experimental' / builder.STAMP
    manifest = release / 'bundle-manifest.json'
    with manifest.open('x', encoding='utf-8') as out:
        json.dump(dict(schema=1, created_utc=builder.STAMP, images=[image]), out, indent=2)
    print(manifest)


if __name__ == '__main__':
    main()
