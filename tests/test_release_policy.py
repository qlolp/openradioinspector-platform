"""Check the public source tree and distribution archives against known excluded blobs."""
import hashlib
import importlib.util
import os
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path


class TestPublicArtifactPolicy(unittest.TestCase):
    def run_scan(self, root, blocked, env=None):
        script = Path(__file__).resolve().parents[1] / 'tools/release/check_public_tree.py'
        return subprocess.run([sys.executable, str(script), '--repository', str(root),
                               '--blocked-blobs', str(blocked)], capture_output=True, text=True, env=env)

    def test_renamed_research_blob_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            (root/'renamed.dat').write_text('synthetic proprietary fixture')
            subprocess.run(['git','-C',str(root),'add','.'],check=True)
            subprocess.run(['git','-C',str(root),'-c','user.name=Test','-c','user.email=test@example.invalid',
                            'commit','-qm','fixture'],check=True)
            oid = subprocess.check_output(['git','-C',str(root),'rev-parse','HEAD:renamed.dat'],text=True).strip()
            blocked = root/'blocked.txt'
            blocked.write_text(oid+'\n')
            result=self.run_scan(root,blocked)
            self.assertEqual(result.returncode,1,result.stderr)
            self.assertIn('renamed.dat',result.stdout)

    def test_clean_repository_passes(self):
        with tempfile.TemporaryDirectory() as root:
            root=Path(root)
            subprocess.run(['git','init','-q',str(root)],check=True)
            (root/'own.py').write_text('print(1)\n')
            subprocess.run(['git','-C',str(root),'add','.'],check=True)
            subprocess.run(['git','-C',str(root),'-c','user.name=Test','-c','user.email=test@example.invalid',
                            'commit','-qm','fixture'],check=True)
            blocked=root/'blocked.txt';blocked.write_text('')
            result=self.run_scan(root,blocked)
            self.assertEqual(result.returncode,0,result.stderr)

    def test_closed_gitea_address_is_rejected(self):
        # Use a synthetic host. The live closed address stays out of this file
        # and is recognised only by the digest list in the scanner.
        needle = 'https://seminar.example.ts.net/git'
        digest = hashlib.sha256(needle.encode()).hexdigest()
        with tempfile.TemporaryDirectory() as root:
            root=Path(root)
            subprocess.run(['git','init','-q',str(root)],check=True)
            (root/'notes.md').write_text('origin '+needle+'\n')
            subprocess.run(['git','-C',str(root),'add','.'],check=True)
            subprocess.run(['git','-C',str(root),'-c','user.name=Test','-c','user.email=test@example.invalid',
                            'commit','-qm','fixture'],check=True)
            blocked=root/'blocked.txt';blocked.write_text('')
            result=self.run_scan(root, blocked, env={**os.environ, 'ORI_PUBLIC_TREE_EXTRA_HASHES': digest})
            self.assertEqual(result.returncode,1,result.stderr)
            self.assertIn('notes.md',result.stdout)

    def test_long_hostname_run_is_scanned_in_linear_time(self):
        script = Path(__file__).resolve().parents[1] / 'tools/release/check_public_tree.py'
        spec = importlib.util.spec_from_file_location('check_public_tree', script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        needle = b'https://seminar.example.ts.net/git'
        host = b'seminar.example.ts.net'
        digest = hashlib.sha256(needle).hexdigest()
        host_digest = hashlib.sha256(host).hexdigest()
        previous = os.environ.get('ORI_PUBLIC_TREE_EXTRA_HASHES')
        os.environ['ORI_PUBLIC_TREE_EXTRA_HASHES'] = digest + ',' + host_digest
        try:
            started = time.perf_counter()
            self.assertFalse(module.blob_contains_forbidden_text(b'A' * 40000))
            self.assertTrue(module.blob_contains_forbidden_text(b'-' + host))
            self.assertTrue(module.blob_contains_forbidden_text(b'A' * 40000 + b' ' + needle))
            elapsed = time.perf_counter() - started
        finally:
            if previous is None:
                os.environ.pop('ORI_PUBLIC_TREE_EXTRA_HASHES', None)
            else:
                os.environ['ORI_PUBLIC_TREE_EXTRA_HASHES'] = previous
        self.assertLess(elapsed, 1.0)

    def test_unlisted_tailnet_host_passes(self):
        with tempfile.TemporaryDirectory() as root:
            root=Path(root)
            subprocess.run(['git','init','-q',str(root)],check=True)
            (root/'notes.md').write_text('fixture host pi5.example.ts.net\n')
            subprocess.run(['git','-C',str(root),'add','.'],check=True)
            subprocess.run(['git','-C',str(root),'-c','user.name=Test','-c','user.email=test@example.invalid',
                            'commit','-qm','fixture'],check=True)
            blocked=root/'blocked.txt';blocked.write_text('')
            result=self.run_scan(root,blocked)
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)

    def test_current_public_tree_passes(self):
        repo = Path(__file__).resolve().parents[1]
        script = repo / 'tools/release/check_public_tree.py'
        result = subprocess.run([sys.executable, str(script), '--repository', str(repo)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class TestDistributionArtifacts(unittest.TestCase):
    def test_archive_with_renamed_known_blob_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            root=Path(root)
            data=b'synthetic blocked fixture'
            oid=hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()
            blocked=root/'blocked.txt';blocked.write_text(oid+'\n')
            artifact=root/'example.whl'
            with zipfile.ZipFile(artifact,'w') as out:out.writestr('package/resource.bin',data)
            script=Path(__file__).resolve().parents[1]/'tools/release/check_public_tree.py'
            result=subprocess.run([sys.executable,str(script),'--artifact',str(artifact),
                                   '--blocked-blobs',str(blocked)],capture_output=True,text=True)
            self.assertEqual(result.returncode,1,result.stderr)
            self.assertIn('resource.bin',result.stdout)
