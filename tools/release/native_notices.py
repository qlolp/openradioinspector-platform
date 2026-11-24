#!/usr/bin/env python3
"""Collect notices for the locked native binaries and the shared production WebUI."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
WEB_NOTICE = "WEBUI-NOTICES.txt"
# These build dependencies also supply code in the distributed JavaScript.
# Vite emits the modulepreload polyfill and Rolldown emits CommonJS helpers.
WEB_RUNTIME_NOTICES = {
    'node_modules/vite': ('LICENSE.md',),
    'node_modules/rolldown': ('LICENSE', 'THIRD-PARTY-LICENSE'),
}
# The crates.io asn1-rs-impl 0.2.0 archive points at the impl/ directory of
# this commit. Its two license files live at the upstream workspace root.
ASN1_IMPL_LICENSE_ORIGIN = 'https://github.com/rusticata/asn1-rs/tree/a20e5f7319c896737ad0f2557037817b91ad854f'
ASN1_IMPL_LICENSES = {
    'LICENSE-APACHE': 'a60eea817514531668d7e00765731449fe14d059d3249e0bc93b36de45f759f2',
    'LICENSE-MIT': 'a5c61b93b6ee1d104af9920cf020ff3c7efe818e31fe562c72261847a728f513',
}


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def cargo_metadata(manifest, target, features=()):
    return json.loads(subprocess.check_output([
        'cargo', 'metadata', '--locked', '--format-version', '1', '--manifest-path', str(manifest),
        '--filter-platform', target, *features,
    ], cwd=ROOT))


def selected_packages(metadata, roots):
    nodes = {node['id']: node for node in metadata['resolve']['nodes']}
    packages = {package['id']: package for package in metadata['packages']}
    pending = [key for key in metadata['workspace_members'] if packages[key]['name'] in roots]
    if {packages[key]['name'] for key in pending} != set(roots):
        raise ValueError('Missing a selected native Cargo package')
    selected = set()
    while pending:
        key = pending.pop()
        if key in selected:
            continue
        selected.add(key)
        for dep in nodes[key]['deps']:
            if any(kind['kind'] != 'dev' for kind in dep['dep_kinds']):
                pending.append(dep['pkg'])
    return [packages[key] for key in sorted(selected)]


def copy_notices(source, destination, output, *declared, max_bytes=16 * 1024 * 1024):
    # Include nested notices for bundled C libraries as well as top-level license files.
    candidates = {path for path in source.rglob('*') if path.is_file()
                  and path.name.upper().startswith(('LICENSE', 'LICENCE', 'COPYING', 'COPYRIGHT', 'NOTICE', 'UNLICENSE'))}
    candidates.update(source / name for name in declared if name)
    names = []
    for path in sorted(candidates):
        if (not path.resolve(strict=True).is_relative_to(source.resolve()) or not path.is_file()
                or path.stat().st_size > max_bytes or not path.read_bytes().strip()):
            raise ValueError(f'Invalid notice in {source.name}: {path.name}')
        target = destination / path.relative_to(source)
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(path, target)
        names.append(target.relative_to(output).as_posix())
    return names


def cargo_notice_sources():
    return json.loads((ROOT / 'third_party/cargo-notices.json').read_text(encoding='utf-8'))


def cargo_package_notices(package, destination, output, reviewed, *, max_bytes=16 * 1024 * 1024):
    source = Path(package['manifest_path']).parent
    files = copy_notices(source, destination, output, package.get('license_file'), max_bytes=max_bytes)
    identity = f"{package['name']}:{package['version']}"
    entry = reviewed['packages'].get(identity)
    if entry is None:
        return files, {}
    revision = json.loads((source / '.cargo_vcs_info.json').read_text(encoding='utf-8'))['git']['sha1']
    if (package['source'] != 'registry+https://github.com/rust-lang/crates.io-index'
            or revision != entry['revision'] or package['license'] != entry['license']):
        raise ValueError(f'Cargo provenance differs for {identity}')
    notices = dict(entry['notices'])
    for name in entry['standard_terms']:
        notices['Standard-' + name + '.txt'] = reviewed['standard_terms'][name]
    origins = dict(notice_origin=entry['repository'] + '/tree/' + revision, source_archive=entry['source_archive'])
    artifact = entry.get('bundled_artifact')
    if artifact:
        for name, digest in artifact['payload_sha256'].items():
            if hashlib.sha256((source / name).read_bytes()).hexdigest() != digest:
                raise ValueError(f'Bundled binary differs from its official archive: {identity}/{name}')
        for name, record in artifact['notice_members'].items():
            notices[artifact['name'] + '-' + name] = record
        origins['bundled_artifact'] = {k: artifact[k] for k in ('name', 'version', 'url', 'sha256')}
    for name, record in sorted(notices.items()):
        data = (ROOT / record['file']).read_bytes()
        if hashlib.sha256(data).hexdigest() != record['sha256']:
            raise ValueError(f'Upstream notice differs for {identity}/{name}')
        target = destination / 'upstream' / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        files.append(target.relative_to(output).as_posix())
    return files, origins


def link_asn1_impl_licenses(crates, output):
    registry = 'registry+https://github.com/rust-lang/crates.io-index'
    proc_macro = crates.get(('asn1-rs-impl', '0.2.0', registry))
    if proc_macro is None:
        return
    matches = {}
    for (name, _, source), crate in crates.items():
        if (name, source) != ('asn1-rs', registry):
            continue
        for relative in crate['notice_files']:
            filename = Path(relative).name
            expected = ASN1_IMPL_LICENSES.get(filename)
            if expected and hashlib.sha256((output / relative).read_bytes()).hexdigest() == expected:
                matches[filename] = relative
    if matches.keys() != ASN1_IMPL_LICENSES.keys():
        raise ValueError('Missing exact upstream workspace licenses for asn1-rs-impl 0.2.0')
    proc_macro['notice_files'] = sorted(matches.values())
    proc_macro['notice_origin'] = ASN1_IMPL_LICENSE_ORIGIN


def complete_cargo_notices(crates, output):
    link_asn1_impl_licenses(crates, output)
    for (name, version, _), item in crates.items():
        if not item['notice_files']:
            raise ValueError(f'Missing license text for Cargo package {name} {version}')


def web_notices(web, output):
    lock = web / 'package-lock.json'
    shutil.copyfile(lock, output / 'package-lock.json')
    packages = json.loads(lock.read_text(encoding='utf-8'))['packages']
    if WEB_RUNTIME_NOTICES.keys() - packages.keys():
        raise ValueError('Expected Vite and Rolldown runtime dependencies in the WebUI lockfile')
    npm = []
    for relative, item in sorted(packages.items()):
        if not relative or (item.get('dev') and relative not in WEB_RUNTIME_NOTICES):
            continue
        directory = web / relative
        description = json.loads((directory / 'package.json').read_text(encoding='utf-8'))
        name = item.get('name', relative.rsplit('node_modules/', 1)[-1])
        if description['name'] != name or description['version'] != item['version']:
            raise ValueError(f'Installed npm package does not match lock: {relative}')
        destination = output / 'npm' / relative.removeprefix('node_modules/')
        files = copy_notices(directory, destination, output, *WEB_RUNTIME_NOTICES.get(relative, ()))
        if not files:
            raise ValueError(f'Missing license text for npm package {name} {item["version"]}')
        npm.append(dict(name=description['name'], version=item['version'], license=description.get('license'),
                        integrity=item.get('integrity'), notice_files=files))
    return npm


def verify_web_notice_inventory(packages, output):
    reviewed = json.loads((ROOT / 'third_party/webui-notices.json').read_text(encoding='utf-8'))
    actual = []
    for package in packages:
        entry = {key: package[key] for key in ('name', 'version', 'license', 'integrity')}
        entry['notice_sha256'] = {name: hashlib.sha256((output / name).read_bytes()).hexdigest()
                                  for name in package['notice_files']}
        actual.append(entry)
    if actual != reviewed['packages']:
        raise ValueError('WebUI notice inventory differs from the reviewed npm components or text')


def render_web_notice(web):
    """Build one portable notice from exactly the license bytes used by the native packets."""
    with tempfile.TemporaryDirectory(prefix='ori-web-notices-') as directory:
        staged = Path(directory)
        packages = web_notices(web, staged)
        verify_web_notice_inventory(packages, staged)
        chunks = [b'OpenRadioInspector WebUI third-party notices\n']
        for item in packages:
            chunks.append(f"\n{item['name']} {item['version']}\n".encode())
            for relative in item['notice_files']:
                chunks.extend((f'\n[{relative}]\n'.encode(), (staged / relative).read_bytes(), b'\n'))
        return b''.join(chunks)


def web_notice_sha256():
    pin = json.loads((ROOT / 'third_party/webui-notices.json').read_text(encoding='utf-8'))
    return pin['bundle_sha256']


def collect(output, target, tauri=False, metadata=None):
    output = Path(output).absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.ori-notices-', dir=output.parent) as temporary:
        staged = Path(temporary) / 'notices'
        staged.mkdir()
        write_notices(staged, target, tauri, metadata)
        staged.rename(output)


def write_notices(output, target, tauri, metadata):
    shutil.copyfile(ROOT / 'LICENSE', output / 'OpenRadioInspector-LICENSE.txt')
    shutil.copyfile(ROOT / 'Cargo.lock', output / 'Cargo.lock')
    metadata = metadata or cargo_metadata(ROOT / 'Cargo.toml', target, ['--no-default-features', '--features', 'ori-core/serial'])
    selected = selected_packages(metadata, {'ori-core', 'ori-runtime'})
    if tauri:
        app = ROOT / 'clients/windows'
        shutil.copyfile(app / 'Cargo.lock', output / 'Tauri-Cargo.lock')
        selected.extend(selected_packages(cargo_metadata(app / 'Cargo.toml', target), {'openradioinspector-windows'}))
    crates = {}
    reviewed = cargo_notice_sources()
    for package in selected:
        name, version = package['name'], package['version']
        source = package['source'] or 'OpenRadioInspector'
        key = name, version, source
        if key in crates:
            continue
        if package['source'] is None:
            files, origins = ['OpenRadioInspector-LICENSE.txt'], {}
        else:
            files, origins = cargo_package_notices(package, output / 'cargo' / f'{name}-{version}', output, reviewed)
        crates[key] = dict(name=name, version=version, source=source,
                           license=package['license'] or ('MIT' if package['source'] is None else None),
                           notice_files=files, **origins)

    complete_cargo_notices(crates, output)
    npm = web_notices(ROOT / 'clients/web', output)
    verify_web_notice_inventory(npm, output)
    sysroot = Path(subprocess.check_output(['rustc', '--print', 'sysroot'], text=True).strip())
    for name in ['COPYRIGHT-library.html', 'COPYRIGHT.html']:
        shutil.copyfile(sysroot / 'share/doc/rust' / name, output / ('Rust-' + name))
    write_json(output / 'licenses.json', {
        'schema_version': 1, 'target': target,
        'scope': 'Cargo normal and build dependencies for the selected target, production npm packages, embedded Vite and Rolldown runtime helpers, and Rust toolchain notices.',
        'cargo': [crates[key] for key in sorted(crates)], 'npm': npm,
    })


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--tauri', action='store_true', help='Include the Windows desktop Cargo workspace')
    args = parser.parse_args()
    collect(args.output, args.target, args.tauri)
