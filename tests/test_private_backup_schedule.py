"""Per-user scheduler definitions, collision handling and UTC catch-up."""
import importlib.util
import json
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('radioinspector.private_backup_schedule'),
                             'Missing per-user backup scheduler')
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # Exercise the macOS manager protocol on every release host, including Windows.
        uid = patch('os.getuid', return_value=1234, create=True)
        uid.start()
        self.addCleanup(uid.stop)
        self.root = Path(temp.name)
        self.state = self.root/'my state $% &'
        self.binary = self.root/'tools with spaces'/'python'
        self.age = self.root/'homebrew bin'/'age'

    def definition(self, platform):
        from radioinspector.private_backup_schedule import definitions
        return definitions(platform, self.state, self.binary, self.age, '02:00', 'EXAMPLE\\operator')

    def test_launchd_and_windows_pass_paths_as_literal_arguments(self):
        mac = plistlib.loads(next(iter(self.definition('macos').values())))
        self.assertEqual(mac['ProgramArguments'][0], str(self.binary))
        self.assertEqual(mac['ProgramArguments'][-6:], ['--state',str(self.state),'--age',str(self.age),
                                                       '--daily-at','02:00'])
        self.assertTrue(mac['RunAtLoad'])
        self.assertEqual([slot['Minute'] for slot in mac['StartCalendarInterval']], [0,15,30,45])
        win = ET.fromstring(next(iter(self.definition('windows').values())))
        self.assertEqual(win.findtext('.//{*}Command'), str(self.binary))
        self.assertEqual(win.findtext('.//{*}Arguments'), subprocess.list2cmdline(mac['ProgramArguments'][1:]))
        self.assertEqual(win.findtext('.//{*}LogonType'), 'InteractiveToken')
        self.assertEqual(win.findtext('.//{*}Interval'), 'PT15M')
        self.assertEqual(win.findtext('.//{*}UserId'), 'EXAMPLE\\operator')

    def test_systemd_escapes_unit_expansions_and_persists_ticks(self):
        units = self.definition('linux')
        service, = (content.decode() for name, content in units.items() if name.endswith('.service'))
        timer, = (content.decode() for name, content in units.items() if name.endswith('.timer'))
        self.assertIn('$$%% &"', service)
        from radioinspector.private_backup_schedule import _unit_argument
        self.assertIn(_unit_argument(str(self.binary)), service)
        self.assertIn('Persistent=true', timer)
        self.assertIn('UTC', timer)

    def test_install_refuses_preexisting_operator_file_before_registration(self):
        from radioinspector.private_backup_schedule import install
        output = self.root/'LaunchAgents'
        output.mkdir()
        files = self.definition('macos')
        path = output/next(iter(files))
        path.write_text('user job')
        with self.assertRaises(FileExistsError):
            install('macos', self.state, files, output, runner=lambda *args: self.fail('touched scheduler'))
        self.assertEqual(path.read_text(), 'user job')

    def test_launchd_receipt_makes_install_repeatable_and_removal_checks_file_digest(self):
        from radioinspector.private_backup_schedule import install, remove
        output = self.root/'LaunchAgents'
        files = self.definition('macos')
        name, = files
        path = output/name
        calls = []
        loaded = False

        def launchctl(args):
            nonlocal loaded
            calls.append(args)
            if args[1] == 'print':
                return subprocess.CompletedProcess(args, 0 if loaded else 113,
                                                   stdout='\tpath = '+str(path)+'\n' if loaded else '', stderr='')
            loaded = args[1] == 'bootstrap'
            return subprocess.CompletedProcess(args, 0, stdout='', stderr='')

        install('macos', self.state, files, output, runner=launchctl)
        install('macos', self.state, files, output, runner=launchctl)
        self.assertEqual(sum(args[1]=='bootstrap' for args in calls), 1)
        self.assertTrue(loaded)
        original = path.read_bytes()
        path.write_bytes(b'operator replaced this')
        with self.assertRaises(ValueError):
            remove('macos', self.state, output, runner=launchctl)
        self.assertTrue(loaded)
        path.write_bytes(original)
        remove('macos', self.state, output, runner=launchctl)
        self.assertFalse(path.exists())
        self.assertFalse(loaded)

    def test_utc_guard_allows_retry_before_capture_and_one_daily_after_threshold(self):
        from radioinspector.private_backup import _state, operate
        calls = []
        with _state(self.state):
            pass

        def capture(state, db, day):
            calls.append(('capture',day))
            with db:
                db.execute('INSERT INTO jobs(key,created,day,bytes,sha256,preparing,uploaded) '
                           'VALUES(?,?,?,1,?,0,?)', (day,day,day,'x',day+'T03:00:00Z'))

        with patch('radioinspector.private_backup._capture', capture), \
             patch('radioinspector.private_backup._flush', lambda *args: calls.append(('retry',None))):
            for stamp in ('2026-12-01T01:45:00Z','2026-12-01T02:00:00Z','2026-12-01T02:15:00Z',
                          '2026-12-03T09:10:00Z'):
                with patch('radioinspector.private_backup.private_bundle.utc', return_value=stamp):
                    operate(self.state, 'tick', daily_at='02:00')
        self.assertEqual(calls, [('retry',None),('capture','2026-12-01'),('retry',None),
                                 ('retry',None),('capture','2026-12-03'),('retry',None)])

    def test_systemd_refuses_shadowed_service_and_enables_only_owned_timer(self):
        from radioinspector.private_backup_schedule import install, remove
        output = self.root/'units'
        units = self.definition('linux')
        calls = []
        shadowed = True

        def systemctl(args):
            calls.append(args)
            if 'show' in args:
                name = args[3]
                if shadowed:
                    body = 'LoadState=loaded\nFragmentPath=/etc/systemd/user/'+name+'\n'
                elif (output/name).exists():
                    body = 'LoadState=loaded\nFragmentPath='+str(output/name)+'\n'
                else:
                    body = 'LoadState=not-found\nFragmentPath=\n'
                return subprocess.CompletedProcess(args, 0, stdout=body)
            return subprocess.CompletedProcess(args, 0, stdout='')

        with self.assertRaisesRegex(ValueError, 'different systemd unit'):
            install('linux', self.state, units, output, runner=systemctl)
        self.assertFalse(output.exists())
        shadowed = False
        install('linux', self.state, units, output, runner=systemctl)
        timer, = (name for name in units if name.endswith('.timer'))
        self.assertIn(['systemctl','--user','enable','--now',timer], calls)
        remove('linux', self.state, output, runner=systemctl)
        self.assertIn(['systemctl','--user','disable','--now',timer], calls)
        self.assertEqual(list(output.iterdir()), [])

    def test_windows_refuses_registration_or_deletion_of_a_replaced_task(self):
        from radioinspector.private_backup_schedule import install, remove
        output = self.root/'tasks'
        files = self.definition('windows')
        name, = files
        calls = []
        live = ''

        def schtasks(args):
            nonlocal live
            calls.append(args)
            if '/Query' in args:
                return subprocess.CompletedProcess(args, 0 if live else 1, stdout=live)
            if '/Create' in args:
                self.assertNotIn('/F', args)
                live = Path(args[-1]).read_bytes().decode('utf-16')
            if '/Delete' in args:
                live = ''
            return subprocess.CompletedProcess(args, 0, stdout='')

        install('windows', self.state, files, output, runner=schtasks)
        install('windows', self.state, files, output, runner=schtasks)
        self.assertEqual(sum('/Create' in args for args in calls), 1)
        original = live
        for changed in (original.replace('InteractiveToken','Password'), original.replace('PT15M','PT5M')):
            live = changed
            with self.assertRaisesRegex(ValueError,'different Windows task'):
                remove('windows', self.state, output, runner=schtasks)
            self.assertTrue((output/name).exists())
        live = original
        remove('windows', self.state, output, runner=schtasks)
        self.assertFalse(live)

    def test_late_utc_time_gets_an_actual_tick_before_the_date_changes(self):
        from radioinspector.private_backup_schedule import definitions
        args = (self.state,self.binary,self.age,'23:59','EXAMPLE\\operator')
        mac = plistlib.loads(next(iter(definitions('macos', *args).values())))
        self.assertEqual([slot['Minute'] for slot in mac['StartCalendarInterval']], [14,29,44,59])
        windows = ET.fromstring(next(iter(definitions('windows', *args).values())))
        self.assertEqual(windows.findtext('.//{*}StartBoundary'), '2000-01-01T00:14:00Z')
        linux = definitions('linux', *args)
        timer, = (value for name, value in linux.items() if name.endswith('.timer'))
        self.assertIn(b'*:14,29,44,59:00 UTC', timer)
