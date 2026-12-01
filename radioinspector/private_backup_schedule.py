"""Install a state-specific private backup schedule for the current OS user."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from xml.etree import ElementTree as ET

from .private_backup import _exclusive, operate
from .private_oauth import replace_json
from .recovery_backup import _sync_directory

PLATFORMS = ('linux', 'macos', 'windows')
TASK_NS = 'http://schemas.microsoft.com/windows/2004/02/mit/task'


def _time(value):
    if not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', value):
        raise ValueError('Use a UTC time in HH:MM format')
    return value


def _label(state):
    identity = os.path.normcase(str(state.resolve()))
    return 'org.openradioinspector.private-backup.' + hashlib.sha256(os.fsencode(identity)).hexdigest()[:20]


def _names(platform, label):
    if platform == 'macos':
        return [label+'.plist']
    if platform == 'linux':
        return [label+'.service', label+'.timer']
    if platform == 'windows':
        return [label+'.xml']
    raise ValueError('Unknown schedule platform')


def _unit_argument(value):
    escaped = value.replace('\\','\\\\').replace('"','\\"').replace('%','%%').replace('$','$$')
    return '"'+escaped+'"'


def _task_xml(label, argv, workdir, user, first_minute):
    task = ET.Element('Task', version='1.2', xmlns=TASK_NS)
    info = ET.SubElement(task, 'RegistrationInfo')
    ET.SubElement(info, 'Description').text = label
    triggers = ET.SubElement(task, 'Triggers')
    trigger = ET.SubElement(triggers, 'CalendarTrigger')
    rep = ET.SubElement(trigger, 'Repetition')
    ET.SubElement(rep, 'Interval').text = 'PT15M'
    ET.SubElement(rep, 'Duration').text = 'P1D'
    ET.SubElement(trigger, 'StartBoundary').text = f'2000-01-01T00:{first_minute:02d}:00Z'
    by_day = ET.SubElement(trigger, 'ScheduleByDay')
    ET.SubElement(by_day, 'DaysInterval').text = '1'
    owners = ET.SubElement(task, 'Principals')
    owner = ET.SubElement(owners, 'Principal', id='Owner')
    ET.SubElement(owner, 'UserId').text = user
    ET.SubElement(owner, 'LogonType').text = 'InteractiveToken'
    ET.SubElement(owner, 'RunLevel').text = 'LeastPrivilege'
    settings = ET.SubElement(task, 'Settings')
    for key, value in [('MultipleInstancesPolicy','IgnoreNew'), ('DisallowStartIfOnBatteries','false'),
                       ('StopIfGoingOnBatteries','false'), ('StartWhenAvailable','true'),
                       ('ExecutionTimeLimit','PT0S')]:
        ET.SubElement(settings, key).text = value
    actions = ET.SubElement(task, 'Actions', Context='Owner')
    action = ET.SubElement(actions, 'Exec')
    ET.SubElement(action, 'Command').text = argv[0]
    ET.SubElement(action, 'Arguments').text = subprocess.list2cmdline(argv[1:])
    ET.SubElement(action, 'WorkingDirectory').text = workdir
    return ET.tostring(task, encoding='utf-16', xml_declaration=True)


def definitions(platform, state, python, age, daily_at, windows_user=None):
    state = Path(state).expanduser().resolve()
    label = _label(state)
    names = _names(platform, label)
    workdir = str(Path(__file__).resolve().parents[1])
    argv = [str(python), '-m', 'radioinspector.private_backup_schedule', 'tick',
            '--state', str(state), '--age', str(age), '--daily-at', _time(daily_at)]
    # Align the 15-minute retry cycle with the owner's requested UTC minute.
    # A fixed :00/:15 cycle would never run a 23:59 capture before midnight.
    minutes = range(int(daily_at[-2:]) % 15, 60, 15)
    if not Path(python).is_absolute() or not Path(age).is_absolute():
        raise ValueError('Use absolute interpreter and age paths')
    if any(any(ord(c) < 32 for c in word) for word in (*argv,workdir)):
        raise ValueError('Unsupported control character in job paths')
    if platform == 'macos':
        return {names[0]:plistlib.dumps({'Label':label, 'ProgramArguments':argv, 'WorkingDirectory':workdir,
                                        'RunAtLoad':True, 'Umask':0o077,
                                        'StartCalendarInterval':[{'Minute':m} for m in minutes]})}
    if platform == 'windows':
        if not windows_user:
            raise ValueError('A Windows user SID or name is required to render this task')
        return {names[0]:_task_xml(label, argv, workdir, windows_user, minutes[0])}
    service = ('[Unit]\nDescription=Private OpenRadioInspector backup\n\n'
               '[Service]\nType=oneshot\nUMask=0077\nNice=10\n'
               'WorkingDirectory='+workdir.replace('%','%%')+'\n'
               'ExecStart='+' '.join(_unit_argument(arg) for arg in argv)+'\n')
    minute_list = ','.join(f'{value:02d}' for value in minutes)
    timer = ('[Unit]\nDescription=Check the private OpenRadioInspector backup queue\n\n'
             f'[Timer]\nOnStartupSec=1min\nOnCalendar=*-*-* *:{minute_list}:00 UTC\nAccuracySec=1s\nPersistent=true\n'
             'Unit='+names[0]+'\n\n[Install]\nWantedBy=timers.target\n')
    return {names[0]:service.encode(), names[1]:timer.encode()}


def _write_new(files, directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, content in files.items():
        path = directory/name
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.read_bytes() != content)):
            raise FileExistsError('A different job definition already exists')
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        for name, content in files.items():
            path = directory/name
            if not path.exists():
                staged = Path(tmp)/name
                with staged.open('xb') as out:
                    out.write(content)
                    out.flush()
                    os.fsync(out.fileno())
                staged.chmod(0o600)
                os.link(staged, path)
        _sync_directory(directory)


def _run(args):
    # Scheduler definitions contain only paths and times. Keep OS diagnostic
    # dumps private and return short, actionable exit information to the CLI.
    child = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    if child.stdout.startswith((b'\xff\xfe', b'\xfe\xff')):
        encoding = 'utf-16'
    elif child.stdout[1:2] == b'\0':
        encoding = 'utf-16-le'
    else:
        encoding = 'utf-8'
    out = child.stdout.decode(encoding, errors='replace')
    return subprocess.CompletedProcess(args, child.returncode, out, '')


def _checked(runner, args):
    result = runner(args)
    if result.returncode:
        raise ValueError(f'{args[0]} {args[1]} failed (exit {result.returncode})')
    return result


def _loaded(platform, state, directory, runner, *, owned):
    label = _label(state)
    if platform == 'macos':
        result = runner(['launchctl','print',f'gui/{os.getuid()}/{label}'])
        if result.returncode:
            return False
        matches = re.search(r'^\s*path = (.+)$', result.stdout, re.MULTILINE)
        if not owned or not matches or Path(matches.group(1).strip()) != directory/(label+'.plist'):
            raise ValueError('A different launchd job uses this label')
        return True
    if platform == 'linux':
        for name in _names(platform, label):
            result = runner(['systemctl','--user','show',name,'--property=LoadState,FragmentPath'])
            properties = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
            if properties.get('LoadState') == 'not-found':
                continue
            if result.returncode or properties.get('LoadState') != 'loaded':
                raise ValueError('User systemd manager unavailable or failed to load this unit')
            if not owned or Path(properties.get('FragmentPath','')) != directory/name:
                raise ValueError('A different systemd unit uses this name')
        return False  # enable --now is idempotent for the verified timer
    result = runner(['schtasks','/Query','/TN',label,'/XML'])
    if result.returncode:
        return False
    if not owned:
        raise ValueError('A different Windows task uses this name')
    live = ET.fromstring(result.stdout.lstrip('\ufeff'))
    expected = ET.fromstring((directory/(label+'.xml')).read_bytes())
    # Task Scheduler normalizes XML. Require our marker, action and current
    # owner. Reject extra actions, which must never run under our registration.
    for query in ('./{*}RegistrationInfo/{*}Description', './/{*}UserId', './/{*}Command',
                  './/{*}Arguments', './/{*}WorkingDirectory', './/{*}LogonType',
                  './/{*}CalendarTrigger/{*}Repetition/{*}Interval', './/{*}ScheduleByDay/{*}DaysInterval'):
        if live.findtext(query) != expected.findtext(query):
            raise ValueError('A different Windows task uses this name')
    if live.findtext('.//{*}RunLevel', default='LeastPrivilege') != 'LeastPrivilege':
        raise ValueError('A different Windows task uses this name')
    if len(live.find('./{*}Actions')) != 1 or len(live.find('./{*}Triggers')) != 1:
        raise ValueError('A different Windows task uses this name')
    return True


def install(platform, state, files, directory, *, runner=_run):
    state = Path(state).resolve()
    label = _label(state)
    receipt = state/'schedule.json'
    hashes = {name:hashlib.sha256(content).hexdigest() for name, content in files.items()}
    if set(hashes) != set(_names(platform,label)):
        raise ValueError('Unexpected schedule names')
    with _exclusive(state):
        owned = receipt.exists()
        record = {'platform':platform, 'hashes':hashes}
        if owned and json.loads(receipt.read_text()) != record:
            raise ValueError('Remove the existing managed schedule before changing its definition')
        if not owned and any((directory/name).exists() or (directory/name).is_symlink() for name in files):
            raise FileExistsError('A job definition already exists outside this registration')
        loaded = _loaded(platform, state, directory, runner, owned=owned)
        if not owned:
            replace_json(receipt, record)
        _write_new(files, directory)
        if platform == 'macos' and not loaded:
            _checked(runner, ['launchctl','bootstrap',f'gui/{os.getuid()}',str(directory/(label+'.plist'))])
        elif platform == 'linux':
            _checked(runner, ['systemctl','--user','daemon-reload'])
            _checked(runner, ['systemctl','--user','enable','--now',label+'.timer'])
        elif platform == 'windows' and not loaded:
            _checked(runner, ['schtasks','/Create','/TN',label,'/XML',str(directory/(label+'.xml'))])


def remove(platform, state, directory, *, runner=_run):
    state = Path(state).resolve()
    label = _label(state)
    receipt = state/'schedule.json'
    with _exclusive(state):
        if not receipt.exists():
            return
        record = json.loads(receipt.read_text())
        names = _names(platform,label)
        if record['platform'] != platform or set(record['hashes']) != set(names):
            raise ValueError('Invalid schedule ownership receipt')
        for name in names:
            path = directory/name
            if path.is_symlink() or path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() != record['hashes'][name]:
                raise ValueError('A managed definition was replaced; keeping current jobs')
        loaded = _loaded(platform, state, directory, runner, owned=True)
        if platform == 'macos' and loaded:
            _checked(runner, ['launchctl','bootout',f'gui/{os.getuid()}/{label}'])
        elif platform == 'linux' and (directory/(label+'.timer')).exists():
            _checked(runner, ['systemctl','--user','disable','--now',label+'.timer'])
        elif platform == 'windows' and loaded:
            _checked(runner, ['schtasks','/Delete','/TN',label,'/F'])
        for name in names:
            (directory/name).unlink(missing_ok=True)
        if platform == 'linux':
            _checked(runner, ['systemctl','--user','daemon-reload'])
        receipt.unlink()


def _directory(platform):
    if platform == 'macos':
        return Path.home()/'Library/LaunchAgents'
    if platform == 'linux':
        return Path(os.environ.get('XDG_CONFIG_HOME') or Path.home()/'.config')/'systemd/user'
    return Path(os.environ['LOCALAPPDATA'])/'OpenRadioInspector/BackupJobs'


def _age(value):
    chosen = value or shutil.which('age')
    if not chosen and sys.platform == 'darwin':
        chosen = next((p for p in ('/opt/homebrew/bin/age','/usr/local/bin/age') if Path(p).is_file()), None)
    if not chosen:
        raise ValueError('Supply --age with the absolute path to age')
    path = Path(chosen).expanduser().absolute()
    if path.name.lower() not in ('age','age.exe') or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError('Invalid age executable')
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    host = 'macos' if sys.platform == 'darwin' else 'windows' if os.name == 'nt' else 'linux'
    for action in ('install','render','remove','tick'):
        cmd = commands.add_parser(action)
        cmd.add_argument('--state', required=True, type=Path)
        if action in ('render','install','tick'):
            cmd.add_argument('--age')
            cmd.add_argument('--daily-at', default='02:00', help='First eligible UTC capture time, HH:MM')
        if action in ('render','install'):
            cmd.add_argument('--python', type=Path, default=Path(sys.executable))
        if action == 'render':
            cmd.add_argument('--platform', choices=PLATFORMS, default=host)
            cmd.add_argument('--output-dir', type=Path, required=True)
            cmd.add_argument('--windows-user')
    args = parser.parse_args(argv)
    state = args.state.expanduser().resolve()
    try:
        if args.action == 'tick':
            age = _age(args.age)
            os.environ['ORI_PRIVATE_BACKUP_AGE'] = str(age)
            operate(state, 'tick', daily_at=_time(args.daily_at))
        elif args.action == 'remove':
            remove(host, state, _directory(host))
        else:
            platform = getattr(args,'platform',host)
            user = getattr(args,'windows_user',None)
            if platform == 'windows' and not user and host == 'windows':
                who = _checked(_run, ['whoami','/user','/fo','csv','/nh'])
                user = next(csv.reader(who.stdout.splitlines()))[-1]
            python = args.python.expanduser().absolute()
            if not python.is_file() or not os.access(python, os.X_OK):
                raise ValueError('Invalid Python executable')
            files = definitions(platform,state,python,_age(args.age),args.daily_at,user)
            if args.action == 'render':
                _write_new(files, args.output_dir.expanduser().resolve())
            else:
                install(host,state,files,_directory(host))
        print(json.dumps({'job':_label(state),'action':args.action}))
        return 0
    except Exception as exc:
        # A tick may surface archive/queue errors. Its public projection already
        # contains the safe category. Scheduler setup reports only fixed errors.
        if args.action == 'tick':
            print('Backup tick failed. Read private backup status.', file=sys.stderr)
        elif isinstance(exc, ValueError):
            print(str(exc), file=sys.stderr)
        else:
            print(f'Schedule operation failed ({type(exc).__name__}).', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
