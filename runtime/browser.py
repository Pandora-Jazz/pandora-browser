#!/usr/bin/python3
"""Local Playwright lifecycle manager. Slots coordinate managed browsers, not a security sandbox."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import selectors
import signal
import shutil
import socket
import subprocess
import sys
import time
import uuid

RELEASE = Path(__file__).resolve().parent
LOCATION = RELEASE.parent.parent / 'location.json'
SETTINGS = json.loads(LOCATION.read_text()) if LOCATION.is_file() else {}
BASE = Path(SETTINGS.get('state', Path.home() / '.local/state/pandora-browser'))
NODE = str(RELEASE / 'node/bin/node')
WAIT = 30
IDLE = 900
MAX_REQUEST = 8 * 1024 * 1024


def root():
    if not BASE.is_dir() or BASE.is_symlink() or BASE.stat().st_uid != os.getuid() or BASE.stat().st_mode & 0o077:
        raise RuntimeError('Private installation state is missing or has unexpected permissions. Run ./install.sh.')
    return BASE


def chromium_executable():
    package = json.loads((RELEASE / 'node_modules/playwright-core/browsers.json').read_text())
    revision = next(entry['revision'] for entry in package['browsers'] if entry['name'] == 'chromium')
    directory = RELEASE / 'browsers' / ('chromium-' + revision)
    for executable in (directory / 'chrome-linux64/chrome', directory / 'chrome-linux/chrome'):
        if executable.is_file() and os.access(executable, os.X_OK):
            return executable
    raise RuntimeError(f'Pinned Chromium revision {revision} is missing. Run ./install.sh.')


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex)
    try:
        with open(tmp, 'x', encoding='utf-8') as f:
            os.chmod(tmp, 0o600)
            json.dump(data, f, indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def digest(*parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:24]


def identity(mcp=False):
    task = os.environ.get('PANDORA_BROWSER_TASK') or os.environ.get('CODEX_THREAD_ID')
    if not task:
        if mcp:
            task = 'mcp-' + uuid.uuid4().hex
        else:
            raise RuntimeError('Set PANDORA_BROWSER_TASK to a unique task ID, or use pandora-browser run --task ID -- COMMAND.')
    front = os.environ.get('PANDORA_BROWSER_FRONT', Path.cwd().name)
    attempt = os.environ.get('PANDORA_BROWSER_ATTEMPT', '1')
    key = digest(str(os.getuid()), front, task, attempt,
                 os.environ.get('PANDORA_BROWSER_ACCOUNT'), os.environ.get('PANDORA_BROWSER_PERSISTENT') == '1',
                 'mcp-' + uuid.uuid4().hex if mcp else 'cli')
    return key, front, task, attempt


def alive(pid, start):
    try:
        stat = Path('/proc', str(pid), 'stat').read_text().rsplit(')', 1)[1].split()
        return stat[0] != 'Z' and stat[19] == str(start)
    except (OSError, IndexError):
        return False


def birth(pid):
    return Path('/proc', str(pid), 'stat').read_text().rsplit(')', 1)[1].split()[19]


class Slot:
    def __init__(self):
        self.fd = None

    def acquire(self, timeout=WAIT):
        if self.fd is not None:
            return
        deadline = time.monotonic() + timeout
        while True:
            for i in range(2):
                fd = os.open(BASE / 'slots' / str(i), os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.fd = fd
                    return
                except BlockingIOError:
                    os.close(fd)
            if time.monotonic() >= deadline:
                raise RuntimeError('BROWSER_CAPACITY: both slots for this installation are occupied; retry after an active task finishes.')
            time.sleep(0.1)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


class ProfileLock:
    def __init__(self, front):
        self.front = front
        self.fd = None

    def acquire(self):
        if os.environ.get('PANDORA_BROWSER_PERSISTENT') != '1' or self.fd is not None:
            return
        path = auth_path(self.front, os.environ.get('PANDORA_BROWSER_ACCOUNT', 'default')).parent
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path / 'profile.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise RuntimeError('PROFILE_BUSY: this front/account profile is already in use; retry after it closes.')
        self.fd = fd

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def environment(*, browser_only=True):
    env = dict(os.environ)
    env['PATH'] = str(RELEASE / 'bin') + ':' + env.get('PATH', '/usr/bin:/bin')
    if browser_only:
        for key in tuple(env):
            if key.startswith('PLAYWRIGHT_') or key in {'NODE_OPTIONS', 'NODE_PATH'}:
                del env[key]
        env.update(PLAYWRIGHT_BROWSERS_PATH=str(RELEASE / 'browsers'), NO_UPDATE_NOTIFIER='1', CI='1')
        env['XDG_CACHE_HOME'] = str(root() / 'cache')
    return env


def auth_path(front, account):
    return root() / 'auth' / digest(front, account) / 'storage.json'


def config(key, front):
    if shutil.disk_usage(root()).free < 1024**3:
        raise RuntimeError('BROWSER_DISK: less than 1 GiB free; preserve durable evidence and reclaim task-owned output first.')
    evidence = root() / 'evidence' / key
    evidence.mkdir(parents=True, exist_ok=True, mode=0o700)
    result = {'browser': {'browserName': 'chromium', 'isolated': True,
                         'launchOptions': {'headless': True, 'chromiumSandbox': True}},
              'outputDir': str(evidence), 'outputMode': 'file'}
    account = os.environ.get('PANDORA_BROWSER_ACCOUNT')
    if os.environ.get('PANDORA_BROWSER_PERSISTENT') == '1':
        profile = auth_path(front, account or 'default').parent / 'profile'
        profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        result['browser'].update(isolated=False, userDataDir=str(profile))
    elif account:
        auth = auth_path(front, account)
        if not auth.is_file():
            raise RuntimeError('AUTH_REQUIRED: initialize this front/account with pandora-browser auth-import or a login task.')
        result['browser']['contextOptions'] = {'storageState': str(auth)}
    path = root() / 'sessions' / (key + '.config.json')
    atomic(path, result)
    return path


def native_cli(args, key, cwd, timeout=120):
    return subprocess.run([NODE, str(RELEASE / 'node_modules/@playwright/cli/playwright-cli.js'),
                           '-s=' + key, *args], cwd=cwd, env=environment(),
                          capture_output=True, timeout=timeout)


def profile_checkpoint(front):
    return auth_path(front, os.environ.get('PANDORA_BROWSER_ACCOUNT', 'default')).with_name('profile-state.json')


def checkpoint_profile(key, cwd, front):
    if os.environ.get('PANDORA_BROWSER_PERSISTENT') != '1':
        return
    target = profile_checkpoint(front)
    temp = target.with_name('.profile-state-' + uuid.uuid4().hex + '.json')
    try:
        cp = native_cli(['state-save', str(temp)], key, cwd, timeout=20)
        if cp.returncode == 0 and b'### Error' not in cp.stdout:
            json.loads(temp.read_text())
            os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def open_native(args, key, cwd, front):
    checkpoint = profile_checkpoint(front)
    if os.environ.get('PANDORA_BROWSER_PERSISTENT') != '1' or not checkpoint.exists():
        return native_cli(args, key, cwd)
    # The upstream CLI's persistent shutdown can lose newly set cookies after
    # contention. Restore the private checkpoint before requesting the target URL.
    initial = list(args)
    url = initial[1] if len(initial) > 1 and not initial[1].startswith('-') else 'about:blank'
    if url != 'about:blank':
        initial[1] = 'about:blank'
    cp = native_cli(initial, key, cwd)
    if cp.returncode != 0 or b'### Error' in cp.stdout:
        return cp
    cp = native_cli(['state-load', str(checkpoint)], key, cwd)
    if cp.returncode != 0 or b'### Error' in cp.stdout:
        return cp
    return native_cli(['goto', url], key, cwd)


def stop_native(key, cwd):
    # Explicitly close the context before stopping the upstream daemon, so the
    # persistent profile and recordings are flushed rather than just the process.
    with contextlib.suppress(Exception):
        native_cli(['run-code', 'async page => { await page.context().close(); }'], key, cwd, timeout=15)
    with contextlib.suppress(Exception):
        native_cli(['close'], key, cwd, timeout=15)
    # CLI daemon is detached upstream. Kill only the daemon whose unique session
    # name and release entrypoint match; never use global close-all/kill-all.
    remaining = []
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit():
            continue
        try:
            args = (proc / 'cmdline').read_bytes().split(b'\0')
            if proc.stat().st_uid != os.getuid() or key.encode() not in args:
                continue
            if not any(b'cliDaemon.js' in a and str(RELEASE).encode() in a for a in args):
                continue
            pid = int(proc.name)
            if os.getpgid(pid) == pid:
                remaining.append((pid, birth(pid)))
        except (OSError, ProcessLookupError):
            pass
    # A daemon may acknowledge close while Chromium is still flushing its
    # persistent profile. Do not interrupt that orderly shutdown with SIGTERM.
    deadline = time.monotonic() + 5
    while remaining and time.monotonic() < deadline:
        remaining = [(pid, started) for pid, started in remaining if alive(pid, started)]
        if remaining:
            time.sleep(0.1)
    for pid, started in remaining:
        if alive(pid, started):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGTERM)


def receive(conn):
    data = bytearray()
    while not data.endswith(b'\n'):
        chunk = conn.recv(65536)
        if not chunk:
            raise RuntimeError('Incomplete supervisor message')
        data.extend(chunk)
        if len(data) > MAX_REQUEST:
            raise RuntimeError('Supervisor message too large')
    return json.loads(data)


def request(path, args):
    with socket.socket(socket.AF_UNIX) as c:
        c.settimeout(180)
        c.connect(str(path))
        c.sendall(json.dumps({'args': args}).encode() + b'\n')
        return receive(c)


def validate_cli(args):
    if not args:
        raise RuntimeError('Missing CLI command')
    if args[0] in {'close-all', 'kill-all', 'delete-data', 'install', 'install-browser', 'attach', 'show', 'detach'}:
        raise RuntimeError('Use task-scoped commands; installation and shared browser attachment are not managed session commands.')
    for arg in args:
        if arg == '-s' or arg.startswith(('-s=', '--session', '--config', '--profile', '--persistent', '--browser', '--headed', '--cdp', '--extension')):
            raise RuntimeError('Session, browser and profile configuration is managed by pandora-browser.')


def daemon(key, front, task, attempt, cwd):
    os.umask(0o077)
    path = root() / 'sessions' / (key + '.sock')
    meta = path.with_suffix('.json')
    slot = Slot()
    profile = ProfileLock(front)
    server = socket.socket(socket.AF_UNIX)
    path.unlink(missing_ok=True)
    parent = os.environ.get('PANDORA_BROWSER_PARENT')
    parent_birth = os.environ.get('PANDORA_BROWSER_PARENT_BIRTH')
    opened = False
    native_attempted = False
    cfg = config(key, front)
    server.bind(str(path))
    server.listen(8)
    server.settimeout(1)
    atomic(meta, {'pid': os.getpid(), 'birth': birth(os.getpid()), 'key': key, 'front': front,
                  'task': task, 'attempt': attempt, 'cwd': cwd, 'release': str(RELEASE),
                  'startedAt': time.time()})
    last = time.monotonic()
    def terminate(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    try:
        while time.monotonic() - last < IDLE:
            if parent and not alive(parent, parent_birth):
                break
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            with conn:
                conn.settimeout(5)
                close = False
                state_temporary = None
                try:
                    args = receive(conn)['args']
                    validate_cli(args)
                    if args[0] == 'open':
                        profile.acquire()
                        slot.acquire()
                        cfg = config(key, front)
                        args = [*args, '--config=' + str(cfg)]
                    elif args[0] != 'close' and not opened:
                        raise RuntimeError('Open this task browser first: playwright-cli open URL')
                    if args[0] in {'state-save', 'state-load'}:
                        account = os.environ.get('PANDORA_BROWSER_ACCOUNT', 'default')
                        auth = auth_path(front, account)
                        auth.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                        if len(args) != 1:
                            raise RuntimeError('State paths are private and managed; use PANDORA_BROWSER_ACCOUNT and omit filename.')
                        if args[0] == 'state-save':
                            state_temporary = auth.with_name('.storage-' + uuid.uuid4().hex + '.json')
                        args = [args[0], str(state_temporary or auth)]
                    if args[0] == 'close':
                        if opened:
                            checkpoint_profile(key, cwd, front)
                        stop_native(key, cwd)
                        opened = False
                        cp = subprocess.CompletedProcess(args, 0, b'Browser closed\n', b'')
                    else:
                        native_attempted = True
                        cp = open_native(args, key, cwd, front) if args[0] == 'open' else native_cli(args, key, cwd)
                    result = {'code': cp.returncode, 'out': cp.stdout.decode(errors='replace'),
                              'err': cp.stderr.decode(errors='replace')}
                    # Native CLI sometimes prints a tool error with exit status zero.
                    if '### Error' in result['out']:
                        result['code'] = 1
                    if state_temporary is not None and result['code'] == 0:
                        json.loads(state_temporary.read_text())
                        os.replace(state_temporary, auth)
                    if args[0] == 'open':
                        opened = result['code'] == 0
                        if not opened:
                            close = True
                    close |= args[0] == 'close'
                except Exception as e:
                    result = {'code': 1, 'out': '', 'err': str(e) + '\n'}
                    if not opened:
                        profile.close()
                        slot.close()
                        close = True
                    if isinstance(e, subprocess.TimeoutExpired):
                        close = True
                finally:
                    if state_temporary is not None:
                        state_temporary.unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    conn.sendall(json.dumps(result).encode() + b'\n')
                last = time.monotonic()
                if close:
                    break
    finally:
        if opened:
            with contextlib.suppress(Exception):
                checkpoint_profile(key, cwd, front)
        if native_attempted:
            stop_native(key, cwd)
        slot.close()
        profile.close()
        server.close()
        path.unlink(missing_ok=True)
        meta.unlink(missing_ok=True)
        cfg.unlink(missing_ok=True)


def cli(args):
    if not args or args[0] in {'--help', '-h', '--version', 'help'}:
        return subprocess.call([NODE, str(RELEASE / 'node_modules/@playwright/cli/playwright-cli.js'), *args], env=environment())
    validate_cli(args)
    key, front, task, attempt = identity()
    sessions = root() / 'sessions'
    sessions.mkdir(mode=0o700, exist_ok=True)
    path = sessions / (key + '.sock')
    # One launcher per session, even when two calls start at the same time.
    with open(sessions / (key + '.lock'), 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not path.exists():
            if args[0] == 'close':
                return 0
            if args[0] != 'open':
                raise RuntimeError('Open this task browser first: playwright-cli open URL')
            with open(sessions / (key + '.log'), 'ab') as log:
                p = subprocess.Popen([sys.executable, str(RELEASE / 'browser.py'), '_daemon',
                                      key, front, task, attempt, str(Path.cwd())],
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     start_new_session=True)
            deadline = time.monotonic() + 10
            while not path.exists():
                if p.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError('Browser supervisor failed; inspect private session log: ' + str(log.name))
                time.sleep(0.05)
        try:
            result = request(path, args)
        except (ConnectionRefusedError, FileNotFoundError):
            raise RuntimeError('Stale session; run pandora-browser cleanup, then reopen.')
    sys.stdout.write(result['out'])
    sys.stderr.write(result['err'])
    if args[0] == 'close' or (args[0] == 'open' and result['code'] != 0):
        deadline = time.monotonic() + 20
        while path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
    return result['code']


def mcp():
    key, front, task, _ = identity(mcp=True)
    cfg = config(key, front)
    meta = root() / 'sessions' / (key + '.json')
    slot = Slot()
    profile = ProfileLock(front)
    child = subprocess.Popen([NODE, str(RELEASE / 'node_modules/@playwright/mcp/cli.js'),
                              '--config', str(cfg), '--headless'],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             env=environment(), start_new_session=True)
    atomic(meta, {'kind': 'mcp', 'pid': os.getpid(), 'birth': birth(os.getpid()), 'upstream': child.pid,
                  'upstreamBirth': birth(child.pid), 'key': key, 'task': task, 'release': str(RELEASE)})
    sel = selectors.DefaultSelector()
    sel.register(sys.stdin.buffer, selectors.EVENT_READ, 'client')
    sel.register(child.stdout, selectors.EVENT_READ, 'server')
    buffers = {'client': b'', 'server': b''}
    closing = set()
    last = time.monotonic()
    def terminate(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    try:
        while child.poll() is None:
            if slot.fd is not None and time.monotonic() - last > IDLE:
                break
            for entry, _ in sel.select(timeout=1):
                side = entry.data
                data = os.read(entry.fd, 65536)
                if not data:
                    return 0
                buffers[side] += data
                if len(buffers[side]) > MAX_REQUEST:
                    raise RuntimeError('MCP message too large')
                while b'\n' in buffers[side]:
                    line, buffers[side] = buffers[side].split(b'\n', 1)
                    if not line:
                        continue
                    msg = json.loads(line)
                    if side == 'client' and msg.get('method') == 'tools/call':
                        name = msg.get('params', {}).get('name')
                        try:
                            if name == 'browser_install':
                                raise RuntimeError('Browsers are installed with the pinned release.')
                            profile.acquire()
                            slot.acquire(timeout=5)
                        except RuntimeError as e:
                            if slot.fd is None:
                                profile.close()
                            sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': msg.get('id'),
                                'result': {'isError': True, 'content': [{'type': 'text', 'text': str(e)}]}}) + '\n')
                            sys.stdout.flush()
                            continue
                        last = time.monotonic()
                        if name == 'browser_close':
                            closing.add(msg.get('id'))
                    if side == 'server' and msg.get('id') in closing:
                        closing.discard(msg['id'])
                        if 'error' not in msg and not msg.get('result', {}).get('isError'):
                            slot.close()
                            profile.close()
                    dest = child.stdin if side == 'client' else sys.stdout.buffer
                    dest.write(line + b'\n')
                    dest.flush()
    finally:
        sel.close()
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGTERM)
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
        slot.close()
        profile.close()
        cfg.unlink(missing_ok=True)
        meta.unlink(missing_ok=True)
    return 0


def cleanup():
    active = set()
    for meta in (root() / 'sessions').glob('*.json'):
        if meta.name.endswith('.config.json'):
            continue
        d = json.loads(meta.read_text())
        if alive(d['pid'], d['birth']) or (d.get('kind') == 'mcp' and alive(d['upstream'], d['upstreamBirth'])):
            active.add(d['key'])
            continue
        release = Path(d['release'])
        # Finish cleanup using the original release, even after an update.
        if d.get('kind') != 'mcp':
            if release.parent == RELEASE.parent and (release / 'browser.py').is_file():
                subprocess.run([sys.executable, str(release / 'browser.py'), '_stop', d['key'], d['cwd']], timeout=50, check=True)
            else:
                stop_native(d['key'], d['cwd'])
        meta.with_suffix('.sock').unlink(missing_ok=True)
        meta.with_name(d['key'] + '.config.json').unlink(missing_ok=True)
        meta.unlink(missing_ok=True)
    # Never traverse symlinks, auth, arbitrary tmp files or durable evidence.
    for folder in (root() / 'evidence').glob('*'):
        if folder.is_symlink() or not folder.is_dir() or folder.name in active or (folder / '.keep').exists():
            continue
        if any((root() / 'sessions').glob(folder.name + '.config.json')):
            continue
        latest = max([folder.stat().st_mtime] + [p.lstat().st_mtime for p in folder.rglob('*')])
        if time.time() - latest > 7 * 86400:
            shutil.rmtree(folder)


def main():
    os.umask(0o077)
    name = Path(sys.argv[0]).name
    if len(sys.argv) > 1 and sys.argv[1] == 'session':
        import session
        return session.main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == 'codex':
        from codex_project import main as configure_codex
        return configure_codex(sys.argv[2:])
    if name == 'playwright-cli':
        return cli(sys.argv[1:])
    if name == 'playwright-mcp':
        return mcp()
    if len(sys.argv) > 1 and sys.argv[1] == '_daemon':
        return daemon(*sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == '_stop':
        return stop_native(*sys.argv[2:])
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='command', required=True)
    run = sub.add_parser('run', help='Run an agent or script with a browser task lifecycle')
    run.add_argument('--front', default=Path.cwd().name)
    run.add_argument('--task', required=True)
    run.add_argument('--attempt', default='1')
    run.add_argument('--account')
    run.add_argument('--persistent', action='store_true', help='Use an exclusive, private persistent profile')
    run.add_argument('argv', nargs=argparse.REMAINDER)
    sub.add_parser('doctor')
    sub.add_parser('cleanup')
    sub.add_parser('mcp')
    auth = sub.add_parser('auth-import', help='Import storage state from a private local file')
    auth.add_argument('--front', required=True)
    auth.add_argument('--account', required=True)
    auth.add_argument('file', type=Path)
    args = p.parse_args()
    if args.command == 'mcp':
        return mcp()
    if args.command == 'cleanup':
        cleanup()
        from session import cleanup as cleanup_persistent
        cleanup_persistent()
        return 0
    if args.command == 'auth-import':
        st = args.file.lstat()
        if args.file.is_symlink() or not args.file.is_file() or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise RuntimeError('Auth input must be owned by this user and private (chmod 600).')
        data = json.loads(args.file.read_text())
        if not isinstance(data.get('cookies'), list) or not isinstance(data.get('origins'), list):
            raise RuntimeError('Expected Playwright storageState with cookies and origins.')
        atomic(auth_path(args.front, args.account), data)
        print('Authentication imported for the selected front/account.')
        return 0
    if args.command == 'doctor':
        info = {'format': 'pandora-browser/doctor-v1', 'release': str(RELEASE), 'uid': os.getuid(), 'state': str(root()),
                'versions': json.loads((RELEASE / 'package.json').read_text())['dependencies'],
                'slots': 2, 'sessions': [], 'freeBytes': __import__('shutil').disk_usage(root()).free}
        for meta in (root() / 'sessions').glob('*.json'):
            if not meta.name.endswith('.config.json'):
                d = json.loads(meta.read_text())
                info['sessions'].append({'task': d['task'], 'alive': alive(d['pid'], d['birth']), 'release': d['release']})
        try:
            info['chromiumExecutable'] = str(chromium_executable())
            info['browserInstalled'] = True
        except (OSError, RuntimeError, ValueError) as error:
            info['browserInstalled'] = False
            info['browserError'] = str(error)
        info['nodeExecutable'] = NODE
        info['persistentPrerequisites'] = {name: shutil.which(name) is not None for name in
                                            ('systemctl', 'Xvfb', 'xauth', 'x11vnc', 'websockify')}
        print(json.dumps(info, indent=2))
        return 0 if info['browserInstalled'] else 1
    if args.command == 'run':
        argv = args.argv[1:] if args.argv[:1] == ['--'] else args.argv
        if not argv:
            p.error('run requires a command after --')
        os.environ.update(PANDORA_BROWSER_FRONT=args.front, PANDORA_BROWSER_TASK=args.task,
                          PANDORA_BROWSER_ATTEMPT=args.attempt, PANDORA_BROWSER_PARENT=str(os.getpid()),
                          PANDORA_BROWSER_PARENT_BIRTH=birth(os.getpid()))
        if args.account:
            os.environ['PANDORA_BROWSER_ACCOUNT'] = args.account
        if args.persistent:
            os.environ['PANDORA_BROWSER_PERSISTENT'] = '1'
        key, *_ = identity()
        child = subprocess.Popen(argv, start_new_session=True, env=environment(browser_only=False))
        def terminate(signum, _):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signum)
        signal.signal(signal.SIGTERM, terminate)
        signal.signal(signal.SIGINT, terminate)
        try:
            return child.wait()
        finally:
            with contextlib.suppress(Exception):
                request(root() / 'sessions' / (key + '.sock'), ['close'])


if __name__ == '__main__':
    try:
        sys.exit(main() or 0)
    except (RuntimeError, OSError, ValueError) as e:
        print('pandora-browser: ' + str(e), file=sys.stderr)
        sys.exit(1)
