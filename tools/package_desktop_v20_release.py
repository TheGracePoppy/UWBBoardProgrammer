"""Build Windowed TDoA 2.9.0; reuse only verified firmware/tools from 2.8.3 ZIP.

No SDK rebuild, flashing, credentials, profiles, or recordings enter the package.
Run with the clean environment installed from requirements-build.txt and
requirements-ble-pilot.v1.txt. Existing outputs are never replaced.
"""
from pathlib import Path
import argparse
import ast
import hashlib
import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
NAME = 'UWB_Board_Programmer_2_9_0'
RELEASE = ROOT / 'releases/desktop-v20-release'
WORK = ROOT / 'runtime/pyinstaller-work-v20-release'
SPEC = ROOT / 'runtime/pyinstaller-spec-v20-release'


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def copy_shared_images(source, target, copied):
    """Carry the three provisioned identities from the bench alongside their pilot references."""
    expected = {'MA2': ('master', '0200000000000005'),
                'SA4': ('slave', '0200000000000006'),
                'T2': ('tag_ble_calibration', '0200000000000102')}
    references = {entry['sha256'] for entry in copied}
    records = []
    for manifest in sorted((source/'firmware/releases/_fleet').glob('*/bundle-manifest.json')):
        for image in json.loads(manifest.read_text(encoding='utf-8'))['images']:
            board = image.get('board_id')
            if board not in expected:
                continue
            if ((image['role'], image['provisioned_mac']) != expected.pop(board)
                    or image['reference_sha256'] not in references):
                raise ValueError('Unexpected role, MAC or reference for ' + board)
            binary = (source / image['file']).resolve()
            if binary.parent != manifest.parent.resolve() or binary.suffix != '.bin':
                raise ValueError('Invalid fleet image path')
            raw = binary.read_bytes()
            if len(raw) != image['bytes'] or digest(raw) != image['sha256']:
                raise ValueError('Fleet image failed verification: ' + board)
            relative = 'firmware/releases/_fleet/shared-6a-2t/' + binary.name
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(raw)
            copied.append(dict(file=relative, bytes=len(raw), sha256=digest(raw)))
            records.append({**{k:v for k,v in image.items() if k != 'size_output'}, 'file': relative})
    if expected:
        raise ValueError('Missing commissioned images: ' + ', '.join(expected))
    relative = 'firmware/releases/_fleet/shared-6a-2t/bundle-manifest.json'
    raw = json.dumps(dict(schema=1, images=records), indent=2).encode()
    (target/relative).write_bytes(raw)
    copied.append(dict(file=relative, bytes=len(raw), sha256=digest(raw)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preview', action='store_true')
    parser.add_argument('--build-root', type=Path)
    parser.add_argument('--fleet-root', type=Path)
    args = parser.parse_args()
    name, version, source_manifest = NAME, '2.9.0', 'distribution.v16.json'
    release, work, spec = RELEASE, WORK, SPEC
    if args.preview:
        preview = ast.parse((ROOT/'app/revisions/v20/launch.py').read_text(encoding='utf-8'))
        version = next(ast.literal_eval(node.value) for node in preview.body if isinstance(node, ast.Assign)
                       and isinstance(node.targets[0], ast.Name) and node.targets[0].id == 'PREVIEW_VERSION')
        name = 'UWB Board Programmer ' + version
        source_manifest = 'distribution.v17.json'
        folder = args.build_root or ROOT/'releases'/version
        release, work, spec = folder/'dist', folder/'work', folder/'spec'
    for path in (release, work, spec):
        if path.exists():
            raise FileExistsError('Preserving earlier output: ' + str(path))
    command = [sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean', '--windowed', '--onedir',
               '--name', name, '--icon', str(ROOT / 'resources/branding/logo-v1.ico'),
               '--distpath', str(release), '--workpath', str(work), '--specpath', str(spec),
               '--paths', str(ROOT / 'app/revisions/v20'),
               '--paths', str(ROOT / 'app/battery_calibration/v2'),
               '--paths', str(ROOT / 'app/ble_prototype/v1'),
               '--hidden-import', 'engineio.async_drivers.threading', '--hidden-import', 'socketio',
               '--hidden-import', 'scipy.spatial.transform._rotation_cy',
               '--collect-all', 'bleak', '--collect-all', 'winrt', '--exclude-module', 'pytest']
    for dist in importlib.metadata.distributions():
        if dist.metadata['Name'].lower().startswith(('winrt', 'bleak')):
            command.extend(['--copy-metadata', dist.metadata['Name']])
    command.append(str(ROOT / 'app/revisions/v20/launch.py'))
    environment = dict(os.environ)
    windows = Path(os.environ.get('WINDIR', 'C:/Windows'))
    # Do not collect unrelated ICU/OpenSSL DLLs from host tools on PATH.
    environment['PATH'] = os.pathsep.join([str(Path(sys.executable).parent), str(Path(sys.base_prefix)),
                                           str(Path(sys.base_prefix) / 'DLLs'), str(windows / 'System32'), str(windows)])
    for key in ('PYTHONHOME', 'PYTHONPATH', 'QT_PLUGIN_PATH', 'QT_QPA_PLATFORM_PLUGIN_PATH', 'QT_QPA_PLATFORM'):
        environment.pop(key, None)
    log_path = (release.parent/'package.log' if args.preview else ROOT/'verification/package-integrated-v20-release.log')
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open('x', encoding='utf-8') as log:
        subprocess.run(command, cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT, check=True)
    allowed = [Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(), windows.resolve()]
    collection = ast.literal_eval((work / name / 'COLLECT-00.toc').read_text(encoding='utf-8'))[0]
    unexpected = [entry[1] for entry in collection if entry[2] == 'BINARY' and
                  not any(Path(entry[1]).resolve().is_relative_to(base) for base in allowed)]
    if unexpected:
        raise ValueError('Native DLLs outside the build/runtime directories: ' + repr(unexpected))
    target = release / name
    shutil.copytree(ROOT / 'resources', target / 'resources')
    shutil.copytree(ROOT / 'docs', target / 'docs', ignore=shutil.ignore_patterns('vendor', 'archive'))
    manifest = json.loads((ROOT / 'deployment/windows-x64' / source_manifest).read_text(encoding='utf-8'))
    archive_path = ROOT / manifest['archive']
    if archive_path.stat().st_size != manifest['bytes'] or digest(archive_path.read_bytes()) != manifest['sha256']:
        raise ValueError('Original distribution ZIP changed')
    originals = {entry['path']: entry for entry in manifest['files']}
    copied = []
    with zipfile.ZipFile(archive_path) as archive:
        for relative, expected in originals.items():
            parts = Path(relative).parts
            if parts[0] not in ('firmware', 'tools', 'licenses'):
                continue
            if parts[0] == 'licenses' and (parts[1] == 'python-packages' or parts[1].startswith('CPython-')):
                continue
            raw = archive.read(manifest['archive_root'] + '/' + relative)
            if len(raw) != expected['bytes'] or digest(raw) != expected['sha256']:
                raise ValueError('Original asset hash mismatch: ' + relative)
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(raw)
            if parts[0] in ('firmware', 'tools'):
                copied.append(dict(file=relative, bytes=len(raw), sha256=digest(raw)))
    if args.preview and args.fleet_root:
        copy_shared_images(args.fleet_root, target, copied)
    versions = {}
    for dist in importlib.metadata.distributions():
        dependency = dist.metadata['Name']
        if dependency.lower() in ('pip', 'pytest', 'pluggy', 'iniconfig', 'pygments', 'setuptools'):
            continue
        versions[dependency] = dist.version
        for entry in dist.files or []:
            if '.dist-info' not in str(entry) or not any(word in entry.name.lower() for word in ('license', 'copying', 'copyright', 'notice')):
                continue
            source = Path(dist.locate_file(entry))
            if source.is_file():
                destination = target / 'licenses/python-packages' / str(entry)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
    shutil.copy2(Path(sys.base_prefix) / 'LICENSE.txt', target / 'licenses/CPython-LICENSE.txt')
    with zipfile.ZipFile(archive_path) as archive:
        old_notice = archive.read(manifest['archive_root'] + '/THIRD_PARTY_NOTICES.md').decode('utf-8')
    notice = old_notice.split('Bundled Python component versions:')[0]
    notice += 'Bundled Python component versions:\n\n' + ''.join('- ' + k + '==' + v + '\n' for k, v in sorted(versions.items()))
    (target / 'THIRD_PARTY_NOTICES.md').write_text(notice, encoding='utf-8')
    (target / 'programmer-workspace.json').write_text(json.dumps(dict(application='UWB Board Programmer', version=version, schema=1), indent=2), encoding='utf-8')
    package = dict(version=version, firmware='1.4.1-pilot', files=copied,
                   credentials_included=False, profiles_included=False, recordings_included=False,
                   external_python_required=False, build_python=sys.version, packages=versions)
    (target / 'package-manifest.v1.json').write_text(json.dumps(package, indent=2), encoding='utf-8')
    print(json.dumps(dict(executable=str(target / (name + '.exe')), log=str(log_path))), flush=True)


if __name__ == '__main__':
    main()
