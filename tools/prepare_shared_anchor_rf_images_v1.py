"""Build identity-specific BLINK and SYNC images for the six-anchor bench.

No hardware access. Reproduce the reference executable before releasing a
variant. The PC's overlapping-cluster positioning and RF coexistence tests
are separate from this provisioning step.
"""
import argparse
import json
import os
import re
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'app/revisions/v20'))
from uwb_board_programmer.standalone_flashing import fleet_firmware_images, validate_image


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk-workspace', type=Path, required=True)
    parser.add_argument('--group', choices=('tags', 'anchors'), required=True)
    args = parser.parse_args()
    os.environ['UBP_LOCAL_SDK_WORKSPACE'] = str(args.sdk_workspace.resolve(strict=True))
    package = ROOT/'deployment/windows-x64/2.10.0-preview.2'
    originals = {item['image_label']: item for item in fleet_firmware_images(package)}
    if args.group == 'tags':
        import build_firmware_battery_recovery_v1 as builder
        plan = [('T1', 'tag_ble_calibration', 'tag_ble_calibration', 1),
                ('T2', 'tag_ble_calibration', 'tag_ble_calibration', 2)]
    else:
        import build_firmware_auto_survey_v2 as builder
        plan = [('MA1', 'master', 'master', 1), ('MA2', 'master', 'master', 5),
                ('SA3', 'slave4', 'slave4', 4), ('SA4', 'slave6', 'slave4', 6)]
    images, references = [], {}
    for board, role, baseline, slot in plan:
        reference = originals[baseline]
        reference_path = validate_image(package, reference)
        # The original SDK emits __FILE__ into diagnostics in the executable.
        # Use the same logical path to make reference SHA-256 comparison exact.
        prefixes = {line.split(b'\\uwbiot-top\\')[0] + b'\\uwbiot-top'
                    for line in re.findall(rb'[ -~]{10,}', reference_path.read_bytes())
                    if b'\\firmware\\work\\' in line and b'\\uwbiot-top\\' in line}
        if len(prefixes) != 1:
            raise ValueError('Expected a single SDK source path in the reference image')
        prefix = prefixes.pop().decode('ascii')
        # Directory iteration order differs between NTFS and OneDrive.
        # Reuse the linker input order from the exact distributed build.
        releases = args.sdk_workspace/'firmware/releases/_experimental'
        for candidate in sorted(releases.glob('*/'+baseline+'/*.map'), reverse=True):
            if any(b.read_bytes() == reference_path.read_bytes() for b in candidate.parent.glob('*.bin')):
                link_map = candidate.read_text(errors='replace')
                link_order = re.findall(r'^LOAD .*/([0-9a-f]{12}\.o)$', link_map, re.M)
                break
        else:
            raise ValueError('Missing original linker map for '+baseline)
        with tempfile.TemporaryDirectory(prefix='ubp-sdk-') as scratch:
            print('Building', board, flush=True)
            kwargs = {'scratch': Path(scratch), 'source_prefix': prefix, 'link_order': link_order}
            if args.group == 'tags':
                kwargs['tag_slot'] = slot
            elif role == 'master':
                kwargs['master_slot'] = slot
            builder.STAMP = builder.datetime.now(builder.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
            entry = builder.build(role, **kwargs)
            binary = validate_image(ROOT, entry)
        if entry['provisioned_mac'] == reference['provisioned_mac']:
            if entry['sha256'] != reference['sha256']:
                raise ValueError(f'{board}: rebuilt image differs from distributed reference')
            references[baseline] = entry['sha256']
            print('REFERENCE MATCH', board, entry['sha256'], flush=True)
            continue
        if baseline not in references or entry['role'] != reference['role'] or entry['model'] != reference['model']:
            raise ValueError('Unverified reference or inconsistent hardware role')
        entry.update(board_id=board, reference_sha256=references[baseline], hardware_validated=False)
        images.append(entry)
        print('PREPARED', board, entry['provisioned_mac'], entry['config_crc'], flush=True)
    folder = ROOT/'firmware/releases/_fleet'/('rf-'+args.group+'-'+builder.STAMP)
    folder.mkdir(parents=True, exist_ok=False)
    for entry in images:
        binary = validate_image(ROOT, entry)
        destination = folder/(entry['board_id']+'-'+binary.name)
        shutil.copy2(binary, destination)
        entry['file'] = destination.relative_to(ROOT).as_posix()
        validate_image(ROOT, entry)
    with (folder/'bundle-manifest.json').open('x', encoding='utf-8') as out:
        json.dump(dict(schema=1, created_utc=builder.STAMP, images=images,
                       scope='Unique board identities; dual-master RF reception pending validation'), out, indent=2)
    print(folder, flush=True)


if __name__ == '__main__':
    main()
