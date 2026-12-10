import importlib.util
import hashlib
import re
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools.release import native_notices

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('pi_rc_package', ROOT / 'packaging/pi/build_rc.py')
package = importlib.util.module_from_spec(spec)
spec.loader.exec_module(package)
ELF = """Class: ELF64
  Data: 2's complement, little endian
  Machine: AArch64
  [Requesting program interpreter: /lib/ld-linux-aarch64.so.1]
  (NEEDED) Shared library: [libc.so.6]
  Name: GLIBC_2.34
"""


class PiReleaseTests(unittest.TestCase):
    def test_build_rejects_untracked_or_ignored_assets_and_keeps_build_outputs_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(['git', 'init', '-q'], cwd=root, check=True)
            (root / '.gitignore').write_text('*.csv\n.env.local\nnode_modules/\n')
            subprocess.run(['git', 'add', '.gitignore'], cwd=root, check=True)
            subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                            '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture'], cwd=root, check=True)
            for relative in ['clients/web/node_modules/build/input.js', 'clients/web/dist/assets/generated.js',
                             'tools/release/__pycache__/native_notices.pyc']:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'generated')
            self.assertEqual(len(package.revision(root)), 40)
            for relative in ['clients/web/public/untracked.css', 'clients/web/public/ignored.csv',
                             'clients/web/public/node_modules/app.js', 'clients/web/.env.local',
                             'clients/web/src/ignored.csv', 'radioinspector/web/static/unknown.js',
                             'crates/ori-extra/src/lib.rs', '.cargo/config.toml',
                             'packaging/debian/templates/extra.csv', 'docs/debian-amd64.md']:
                with self.subTest(relative=relative):
                    path = root / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b'untracked')
                    with self.assertRaisesRegex(ValueError, 'Untracked build input'):
                        package.revision(root)
                    path.unlink()

    def test_installer_rejects_another_abi_or_host_development_path(self):
        with patch.object(package, 'capture', return_value=ELF):
            abi = package.inspect_elf(Path('ori-core'))
            self.assertEqual(abi['highest_required_glibc_symbol'], '2.34')
        cases = (
            (ELF.replace('AArch64', 'X86-64'), 'expected Machine AArch64'),
            (ELF.replace('ELF64', 'ELF32'), 'expected ELF64'),
            (ELF.replace('2.34', '2.38'), 'highest GLIBC symbol 2.38 > 2.36'),
            (ELF.replace('libc.so.6', 'libpython.so'), 'missing libc.so.6'),
            (ELF + '(RUNPATH) [/opt/build]\n', 'contains RUNPATH'),
            (ELF.replace('/lib/ld-linux-aarch64', '/opt/out/ld-linux-aarch64'),
             "interpreter ['/opt/out/ld-linux-aarch64.so.1'] != ['/lib/ld-linux-aarch64.so.1']"),
        )
        for output, reason in cases:
            with self.subTest(reason=reason), patch.object(package, 'capture', return_value=output):
                with self.assertRaisesRegex(ValueError, re.escape(reason)):
                    package.inspect_elf(Path('ori-core'))

    def test_amd64_uses_its_own_interpreter_libraries_and_debian_12_symbol_ceiling(self):
        amd64 = ELF.replace('AArch64', 'Advanced Micro Devices X86-64').replace(
            '/lib/ld-linux-aarch64.so.1', '/lib64/ld-linux-x86-64.so.2')
        relr = amd64 + '  Name: GLIBC_ABI_DT_RELR\n'
        with patch.object(package, 'capture', return_value=relr):
            self.assertEqual(package.inspect_elf(Path('core'), package.AMD64)['highest_required_glibc_symbol'], '2.36')
            with self.assertRaisesRegex(ValueError, 'expected Machine AArch64'):
                package.inspect_elf(Path('core'), package.PI)
        cases = (
            (ELF, 'expected Machine Advanced Micro Devices X86-64'),
            (amd64.replace('/lib64/', '/usr/local/lib64/'),
             "interpreter ['/usr/local/lib64/ld-linux-x86-64.so.2'] != ['/lib64/ld-linux-x86-64.so.2']"),
            (amd64.replace('2.34', '2.37'), 'highest GLIBC symbol 2.37 > 2.36'),
            (amd64.replace('little endian', 'big endian'), 'expected little endian'),
            (amd64.replace('ELF64', 'ELF32'), 'expected ELF64'),
            (amd64 + ' (NEEDED) Shared library: [ld-linux-aarch64.so.1]',
             "unexpected libraries ['ld-linux-aarch64.so.1']"),
            (amd64 + ' Name: GLIBC_PRIVATE', "unparsed GLIBC symbols ['PRIVATE']"),
            (amd64 + ' (RPATH) [/opt/lib]', 'contains RPATH'),
        )
        for invalid, reason in cases:
            with self.subTest(reason=reason), patch.object(package, 'capture', return_value=invalid):
                with self.assertRaisesRegex(ValueError, 'amd64 Debian 12.*' + re.escape(reason)):
                    package.inspect_elf(Path('core'), package.AMD64)

    def test_amd64_rejects_crossed_build_identity(self):
        source = 'b' * 40
        core = dict(component='ori-core', target_arch='x86_64', target_os='linux', version='0.1.0',
                    source_revision=source, features={'serial': True, 'audio': False}, sqlite_version='3.54.1')
        for field, wrong in [('target_arch', 'aarch64'), ('target_os', 'windows'), ('source_revision', 'a' * 40),
                             ('component', 'ori-supervisor'), ('features', {'serial': False, 'audio': False})]:
            with self.subTest(field=field), patch.object(package, 'inspect_elf', return_value={}), \
                    patch.object(package, 'capture', return_value=json.dumps(dict(core, **{field: wrong}))):
                with self.assertRaises(ValueError):
                    package.inventory_components(Path('bin'), source, package.AMD64)

    def test_release_refuses_a_different_statically_linked_sqlite_engine(self):
        source = 'a' * 40
        component = dict(component='ori-core', target_arch='aarch64', target_os='linux', version='0.1.0',
                         source_revision=source, features={'serial': True, 'audio': False}, sqlite_version='3.54.0')
        with patch.object(package, 'inspect_elf', return_value={}), patch.object(package, 'capture', return_value=json.dumps(component)):
            with self.assertRaisesRegex(ValueError, 'bundled SQLite 3.54.1'):
                package.inventory_components(Path('bin'), source)

    def test_cargo_notices_follow_the_selected_dependency_kinds(self):
        metadata = {'workspace_members': ['core', 'other'], 'packages': [
            {'id': key, 'name': key} for key in ['core', 'other', 'dep', 'builder', 'dev']],
            'resolve': {'nodes': [{'id': 'core', 'deps': [
                {'pkg': 'dep', 'dep_kinds': [{'kind': None}]},
                {'pkg': 'builder', 'dep_kinds': [{'kind': 'build'}]},
                {'pkg': 'dev', 'dep_kinds': [{'kind': 'dev'}]}]},
                *[{'id': key, 'deps': []} for key in ['other', 'dep', 'builder', 'dev']]]}}
        self.assertEqual([p['id'] for p in native_notices.selected_packages(metadata, {'core'})], ['builder', 'core', 'dep'])
        with self.assertRaises(ValueError):
            native_notices.selected_packages(metadata, {'missing'})

    def test_incomplete_notice_collection_can_be_retried(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'bundle' / 'notices'
            with patch.object(native_notices, 'write_notices', side_effect=ValueError('missing input')), self.assertRaises(ValueError):
                native_notices.collect(output, 'aarch64-unknown-linux-gnu')
            self.assertFalse(output.exists())
            with patch.object(native_notices, 'write_notices') as write:
                native_notices.collect(output, 'aarch64-unknown-linux-gnu')
                write.assert_called_once()
            with self.assertRaises(FileExistsError):
                native_notices.collect(output, 'aarch64-unknown-linux-gnu')

    def test_proc_macro_references_only_the_matching_upstream_workspace_licenses(self):
        registry = 'registry+https://github.com/rust-lang/crates.io-index'
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            filenames = ['LICENSE-APACHE', 'LICENSE-MIT']
            paths = ['cargo/asn1-rs-fixture/' + name for name in filenames]
            expected = {}
            for name, relative in zip(filenames, paths):
                path = output / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(name.encode())
                expected[name] = hashlib.sha256(path.read_bytes()).hexdigest()
            proc_macro = {'notice_files': []}
            crates = {('asn1-rs-impl', '0.2.0', registry): proc_macro,
                      ('asn1-rs', 'fixture', registry): {'notice_files': paths}}
            with patch.object(native_notices, 'ASN1_IMPL_LICENSES', expected):
                native_notices.link_asn1_impl_licenses(crates, output)
                self.assertEqual(proc_macro['notice_files'], paths)
                self.assertEqual(proc_macro['notice_origin'], native_notices.ASN1_IMPL_LICENSE_ORIGIN)
                (output / paths[0]).write_text('a different copyright holder')
                with self.assertRaisesRegex(ValueError, 'exact upstream workspace licenses'):
                    native_notices.link_asn1_impl_licenses(crates, output)

    def test_notices_include_the_vite_polyfill_and_rolldown_helpers_embedded_in_the_webui(self):
        with tempfile.TemporaryDirectory() as directory:
            web = Path(directory) / 'web'
            output = Path(directory) / 'out'
            output.mkdir()
            packages = {'': {}, 'node_modules/vitest': {'version': '1', 'dev': True}}
            for name, licenses in [('react', ['LICENSE']), ('vite', ['LICENSE.md']),
                                   ('rolldown', ['LICENSE', 'THIRD-PARTY-LICENSE'])]:
                relative = f'node_modules/{name}'
                packages[relative] = dict(version='1', dev=name != 'react', integrity='test-integrity')
                installed = web / relative
                installed.mkdir(parents=True)
                (installed / 'package.json').write_text(json.dumps(dict(name=name, version='1', license='MIT')))
                for license_file in licenses:
                    (installed / license_file).write_text(f'{name} {license_file}')
            (web / 'package-lock.json').write_text(json.dumps({'packages': packages}))
            notices = {entry['name']: entry for entry in native_notices.web_notices(web, output)}
            self.assertEqual(notices.keys(), {'react', 'vite', 'rolldown'})
            self.assertEqual(notices['vite']['notice_files'], ['npm/vite/LICENSE.md'])
            self.assertEqual(notices['rolldown']['notice_files'], ['npm/rolldown/LICENSE', 'npm/rolldown/THIRD-PARTY-LICENSE'])
            for name, entry in notices.items():
                self.assertEqual(entry['integrity'], 'test-integrity')
                for file in entry['notice_files']:
                    self.assertEqual((output / file).read_text(), f'{name} {Path(file).name}')
            (web / 'node_modules/react/LICENSE').unlink()
            with self.assertRaisesRegex(ValueError, 'Missing license text for npm package react'):
                native_notices.web_notices(web, output)
            (web / 'node_modules/react/LICENSE').write_text('react LICENSE')
            (web / 'node_modules/rolldown/THIRD-PARTY-LICENSE').unlink()
            with self.assertRaises(FileNotFoundError):
                native_notices.web_notices(web, output)

    def test_release_refuses_unattributed_packages_and_empty_notice_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(ValueError, 'Missing license text for Cargo package fixture'):
                native_notices.complete_cargo_notices({('fixture', '1', 'registry'): {'notice_files': []}}, root)
            (root / 'LICENSE').write_bytes(b'  \n')
            with self.assertRaisesRegex(ValueError, 'Invalid notice'):
                native_notices.copy_notices(root, root / 'out', root)

    def test_cargo_supplements_bind_the_revision_binary_and_notice(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'crate'
            source.mkdir()
            (source / '.cargo_vcs_info.json').write_text(json.dumps({'git': {'sha1': '1' * 40}}))
            binary = source / 'loader.lib'
            binary.write_bytes(b'synthetic loader')
            text = root / 'official.txt'
            text.write_bytes(b'original notice')
            pin = {'file': text.name, 'sha256': hashlib.sha256(text.read_bytes()).hexdigest()}
            artifact = {'name': 'Fixture', 'version': '1', 'url': 'https://example.invalid/archive',
                        'sha256': '1' * 64, 'payload_sha256': {binary.name: hashlib.sha256(binary.read_bytes()).hexdigest()},
                        'notice_members': {'NOTICE': pin}}
            reviewed = {'packages': {'fixture:1': {
                'repository': 'https://example.invalid/source', 'revision': '1' * 40, 'license': 'MIT',
                'notices': {'LICENSE': pin}, 'standard_terms': [], 'source_archive': {}, 'bundled_artifact': artifact,
            }}, 'standard_terms': {}}
            package = {'name': 'fixture', 'version': '1', 'source': 'registry+https://github.com/rust-lang/crates.io-index',
                       'manifest_path': str(source / 'Cargo.toml'), 'license': 'MIT'}
            with patch.object(native_notices, 'ROOT', root):
                def collect():
                    return native_notices.cargo_package_notices(package, root / 'out', root, reviewed)
                paths, metadata = collect()
                self.assertEqual(sorted(paths), ['out/upstream/Fixture-NOTICE', 'out/upstream/LICENSE'])
                self.assertEqual((root / paths[0]).read_bytes(), text.read_bytes())
                self.assertEqual(metadata['bundled_artifact']['name'], 'Fixture')
                binary.write_bytes(b'changed')
                with self.assertRaisesRegex(ValueError, 'Bundled binary differs'):
                    collect()
                binary.write_bytes(b'synthetic loader')
                text.write_bytes(b'changed')
                with self.assertRaisesRegex(ValueError, 'Upstream notice differs'):
                    collect()
                (source / '.cargo_vcs_info.json').write_text(json.dumps({'git': {'sha1': '2' * 40}}))
                with self.assertRaisesRegex(ValueError, 'Cargo provenance differs'):
                    collect()

    def test_notices_include_nested_native_files_and_reject_an_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'crate'
            vendor = source / 'vendor'
            vendor.mkdir(parents=True)
            (vendor / 'COPYRIGHT').write_text('redistribution terms')
            destination = root / 'notices'
            self.assertEqual(native_notices.copy_notices(source, destination / 'crate', destination),
                             ['crate/vendor/COPYRIGHT'])
            (root / 'outside').write_text('private')
            try:
                (source / 'LICENSE').symlink_to(root / 'outside')
            except OSError:
                self.skipTest('symlink creation requires system permission')
            with self.assertRaises(ValueError):
                native_notices.copy_notices(source, destination / 'crate', destination)


if __name__ == '__main__':
    unittest.main()
