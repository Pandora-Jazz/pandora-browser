#!/usr/bin/env python3
"""Manage an optional dedicated Chromium session with exclusive MCP control."""
import argparse
import contextlib
import ctypes
import ctypes.util
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import select
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid

import browser as managed

UNIT = 'pandora-browser-persistent.service'
VNC_PORT = 15903
VIEWER_PORT = 16083
VIEWER = f'http://127.0.0.1:{VIEWER_PORT}/vnc.html?autoconnect=true&resize=scale'
STATE = None
ANY_INSTANCE = object()


def state_path(*, create=False):
    state = STATE if STATE is not None else managed.root() / 'persistent'
    if create:
        state.mkdir(mode=0o700, exist_ok=True)
    if state.is_symlink():
        raise RuntimeError('Persistent state must be a real private directory')
    return state


def open_lock(path):
    return os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), 'r+')


def read_control():
    try:
        return json.loads((state_path() / 'control.json').read_text())
    except FileNotFoundError:
        return {'lease': None, 'paused': False}


def write_control(data):
    managed.atomic(state_path() / 'control.json', data)


@contextlib.contextmanager
def transaction():
    with open_lock(state_path(create=True) / 'control.lock') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = read_control()
        previous = json.dumps(data, sort_keys=True)
        try:
            yield data
        finally:
            if json.dumps(data, sort_keys=True) != previous:
                write_control(data)


def identity(pid):
    return {'pid': pid, 'birth': managed.birth(pid)}


def is_alive(process):
    return bool(process and managed.alive(process['pid'], process['birth']))


def actor():
    # Bind capabilities to actual ancestry, not a supplied PID.
    pid = os.getpid()
    while pid > 1:
        try:
            proc = Path('/proc', str(pid))
            command = (proc / 'comm').read_text().strip()
            if command == 'codex':
                return {'pid': pid, 'birth': managed.birth(pid)}
            pid = int((proc / 'stat').read_text().rsplit(')', 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    # A standalone shell remains its own owner; it cannot impersonate an agent.
    pid = os.getppid()
    return {'pid': pid, 'birth': managed.birth(pid)}


def require_lease(data, task, *, paused_ok=False):
    lease = data.get('lease')
    if not lease or lease['actor'] != actor() or lease['task'] != task:
        raise RuntimeError('SESSION_OWNER: acquire this session for the current task first')
    if not paused_ok and data.get('paused'):
        raise RuntimeError('SESSION_PAUSED: human handback is required')
    return lease


def acquire(data, task, controller=None):
    lease = data.get('lease')
    if lease and (lease['actor'] != actor() or lease['task'] != task):
        raise RuntimeError('SESSION_BUSY: another task owns this session; never take it over implicitly')
    upstream = (lease or {}).get('controller')
    if upstream and upstream != controller and managed.alive(upstream['pid'], upstream['birth']):
        raise RuntimeError('SESSION_BUSY: previous upstream controller is still alive')
    if not lease:
        data['lease'] = {'actor': actor(), 'task': task, 'acquired_at': time.time()}
    if controller:
        data['lease']['controller'] = controller
    return data['lease']


def idle_ms(display_name, authority):
    """Only elapsed input time; no keys, clipboard or credential fields."""
    x = ctypes.CDLL(ctypes.util.find_library('X11'))
    ss = ctypes.CDLL(ctypes.util.find_library('Xss'))
    class Info(ctypes.Structure):
        _fields_ = [('window', ctypes.c_ulong), ('state', ctypes.c_int), ('kind', ctypes.c_int),
                    ('til', ctypes.c_ulong), ('idle', ctypes.c_ulong), ('mask', ctypes.c_ulong)]
    x.XFree.argtypes = [ctypes.c_void_p]
    x.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x.XOpenDisplay.restype = ctypes.c_void_p
    x.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x.XDefaultRootWindow.restype = ctypes.c_ulong
    x.XCloseDisplay.argtypes = [ctypes.c_void_p]
    ss.XScreenSaverAllocInfo.restype = ctypes.POINTER(Info)
    ss.XScreenSaverQueryInfo.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(Info)]
    previous = os.environ.get('XAUTHORITY')
    os.environ['XAUTHORITY'] = str(authority)
    try:
        display = x.XOpenDisplay(display_name.encode())
    finally:
        if previous is None:
            os.environ.pop('XAUTHORITY', None)
        else:
            os.environ['XAUTHORITY'] = previous
    if not display:
        raise RuntimeError('SESSION_DISPLAY: cannot verify human inactivity')
    info = ss.XScreenSaverAllocInfo()
    try:
        if not info or not ss.XScreenSaverQueryInfo(display, x.XDefaultRootWindow(display), info):
            raise RuntimeError('SESSION_DISPLAY: input observation unavailable')
        return int(info.contents.idle)
    finally:
        if info:
            x.XFree(info)
        x.XCloseDisplay(display)


def runtime_info():
    try:
        data = json.loads((state_path() / 'runtime.json').read_text())
    except FileNotFoundError:
        return None
    if all(is_alive(data[key]) for key in ('supervisor', 'browser', 'xserver')):
        return data
    return None


def input_observation():
    instance = runtime_info()
    if not instance:
        raise RuntimeError('SESSION_OFFLINE: start the dedicated browser')
    idle = idle_ms(instance['display'], instance['authority'])
    xserver = instance['xserver']
    return {'display': f"{xserver['pid']}:{xserver['birth']}",
            'initial_epoch_ms': instance['initial_epoch_ms'],
            'epoch_ms': int(time.monotonic() * 1000) - idle, 'idle_ms': idle}


def guard(data):
    if data.get('paused'):
        raise RuntimeError('SESSION_PAUSED: human handback is required')
    observation = input_observation()
    previous = data.get('input_observation')
    # Persist the input epoch so an intervention is still detected after 15s idle.
    baseline = (previous['epoch_ms'] if previous and previous['display'] == observation['display']
                else observation['initial_epoch_ms'])
    if observation['epoch_ms'] > baseline + 750:
        data['paused'] = True
        data['pause_task'] = (data.get('lease') or {}).get('task')
        raise RuntimeError('SESSION_PAUSED: manual activity detected; obtain human handback')
    data['input_observation'] = observation


def read_browser(endpoint, websocket):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(endpoint + '/json/version', timeout=2) as response:
        info = json.load(response)
    if info.get('webSocketDebuggerUrl') != websocket or not isinstance(info.get('Browser'), str):
        raise RuntimeError('SESSION_OFFLINE: unexpected browser endpoint identity')
    return info['Browser']


def ready(*, expected=ANY_INSTANCE):
    target = runtime_info()
    if not target or (expected is not ANY_INSTANCE and target != expected):
        raise RuntimeError('SESSION_OFFLINE: start the dedicated browser and reconnect; no replacement was launched')
    try:
        return read_browser(target['endpoint'], target['websocket'])
    except (OSError, ValueError) as exc:
        raise RuntimeError('SESSION_OFFLINE: dedicated browser is unavailable; no replacement was launched') from exc


def poll_for(predicate, children, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for name, child in children:
            if child.poll() is not None:
                raise RuntimeError(f'{name} exited with status {child.returncode}; check the user service journal')
        value = predicate()
        if value:
            return value
        time.sleep(.1)
    raise RuntimeError('Dedicated browser startup timed out; check the user service journal')


def display_start(children, authority, env):
    cookie = secrets.token_hex(16)
    authority.touch(mode=0o600)
    # Xvfb loads the cookie before it reports an available display number.
    subprocess.run(['/usr/bin/xauth', '-f', str(authority), 'add', ':0', '.', cookie],
                   check=True, stdout=subprocess.DEVNULL)
    read_fd, write_fd = os.pipe()
    try:
        xserver = subprocess.Popen(['/usr/bin/Xvfb', '-displayfd', str(write_fd),
                                   '-screen', '0', '1440x1000x24', '-nolisten', 'tcp',
                                   '-noreset', '-auth', str(authority)],
                                  pass_fds=(write_fd,), env=env, stdin=subprocess.DEVNULL)
        children.append(('Xvfb', xserver))
    finally:
        os.close(write_fd)
    try:
        def read_display():
            if not select.select([read_fd], [], [], 0)[0]:
                return None
            value = os.read(read_fd, 32).decode().strip()
            if value.isdecimal():
                return ':' + value
            raise RuntimeError('Xvfb returned an invalid display number')
        display = poll_for(read_display, children)
    finally:
        os.close(read_fd)
    subprocess.run(['/usr/bin/xauth', '-f', str(authority), 'add', display, '.', cookie],
                   check=True, stdout=subprocess.DEVNULL)
    return xserver, display


def reserve_viewer_ports():
    # Check both ports before launching children. Each server still verifies its own bind.
    with contextlib.ExitStack() as stack:
        for port in (VNC_PORT, VIEWER_PORT):
            listener = stack.enter_context(socket.socket())
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                listener.bind(('127.0.0.1', port))
            except OSError as exc:
                raise RuntimeError(f'SESSION_VIEWER: local port {port} is already in use') from exc


def browser_endpoint(marker):
    try:
        port, path = marker.read_text().splitlines()[:2]
        if not port.isdecimal() or not 1 <= int(port) <= 65535:
            return None
        if not re.fullmatch(r'/devtools/browser/[a-zA-Z0-9-]+', path):
            return None
        endpoint = 'http://127.0.0.1:' + port
        websocket = 'ws://127.0.0.1:' + port + path
        if read_browser(endpoint, websocket):
            return endpoint, websocket
    except (OSError, ValueError, RuntimeError):
        return None


def viewer_ready():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with socket.create_connection(('127.0.0.1', VNC_PORT), timeout=1) as connection:
            with connection.makefile('rb') as data:
                if not data.read(12).startswith(b'RFB '):
                    return False
        with opener.open(f'http://127.0.0.1:{VIEWER_PORT}/vnc.html', timeout=1) as response:
            return response.status == 200
    except OSError:
        return False


def notify_ready():
    address = os.environ.get('NOTIFY_SOCKET')
    if address:
        if address.startswith('@'):
            address = '\0' + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(b'READY=1', address)


def request_browser_close(child, websocket, env):
    # A CDP close lets Chromium flush persistent cookies and site data before we signal it.
    source = """
        const endpoint = require('node:fs').readFileSync(0, 'utf8');
        const cdp = new WebSocket(endpoint);
        cdp.addEventListener('open', () => cdp.send(JSON.stringify({id: 1, method: 'Browser.close'})));
        cdp.addEventListener('close', () => process.exit(0));
        cdp.addEventListener('error', () => process.exit(1));
    """
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        response = subprocess.run([managed.NODE, '-e', source], input=websocket, text=True,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, timeout=5)
        if response.returncode == 0:
            child.wait(timeout=12)


def terminate_children(children, websocket, env):
    for name, child in reversed(children):
        if name == 'Chromium' and websocket and child.poll() is None:
            request_browser_close(child, websocket, env)
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=8 if name == 'Chromium' else 3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def report_browser_errors(stream):
    with stream:
        for line in stream:
            if b'DevTools listening on' not in line:
                sys.stderr.buffer.write(line)
                sys.stderr.buffer.flush()


def serve():
    if os.geteuid() == 0:
        raise RuntimeError('Run the dedicated browser as an ordinary user')
    state = state_path(create=True)
    if shutil.disk_usage(state).free < 1024**3:
        raise RuntimeError('BROWSER_DISK: at least 1 GiB is required to protect the persistent profile')
    with open_lock(state / 'service.lock') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('SESSION_BUSY: the dedicated browser service already owns the profile') from exc
        reserve_viewer_ports()
        slot = managed.Slot()
        slot.acquire(timeout=5)
        children = []
        display_dir = None
        browser_errors = None
        websocket = None
        env = None
        try:
            display_dir = tempfile.TemporaryDirectory(prefix='display-', dir=state)
            authority = Path(display_dir.name) / 'Xauthority'
            profile = state / 'profile'
            profile.mkdir(mode=0o700, exist_ok=True)
            if profile.is_symlink() or profile.stat().st_uid != os.getuid() or profile.stat().st_mode & 0o077:
                raise RuntimeError('Dedicated Chromium profile must be a private directory owned by this user')
            marker = profile / 'DevToolsActivePort'
            if browser_endpoint(marker):
                raise RuntimeError('SESSION_BUSY: a live browser still owns the persistent profile')
            marker.unlink(missing_ok=True)
            env = managed.environment()
            env.pop('NOTIFY_SOCKET', None)
            env['XAUTHORITY'] = str(authority)
            xserver, display = display_start(children, authority, env)
            env['DISPLAY'] = display
            epoch_ms = int(time.monotonic() * 1000) - idle_ms(display, authority)
            browser = subprocess.Popen([str(managed.chromium_executable()),
                '--user-data-dir=' + str(profile), '--remote-debugging-address=127.0.0.1',
                '--remote-debugging-port=0', '--no-first-run', '--no-default-browser-check',
                '--disable-background-networking', '--disable-component-update', '--disable-sync',
                '--password-store=basic', '--restore-last-session', '--window-size=1440,1000',
                'about:blank'], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE)
            children.append(('Chromium', browser))
            browser_errors = threading.Thread(target=report_browser_errors, args=(browser.stderr,), daemon=True)
            browser_errors.start()
            endpoint, websocket = poll_for(lambda: browser_endpoint(marker), children, timeout=45)
            vnc = subprocess.Popen(['/usr/bin/x11vnc', '-display', display, '-auth',
                str(authority), '-listen', '127.0.0.1', '-no6', '-rfbport', str(VNC_PORT),
                '-forever', '-shared', '-nopw', '-quiet', '-noxdamage'],
                env=env, stdin=subprocess.DEVNULL)
            children.append(('x11vnc', vnc))
            web = subprocess.Popen(['/usr/bin/websockify', '--web=/usr/share/novnc',
                f'127.0.0.1:{VIEWER_PORT}', f'127.0.0.1:{VNC_PORT}'],
                env=env, stdin=subprocess.DEVNULL)
            children.append(('noVNC', web))
            poll_for(viewer_ready, children)
            managed.atomic(state / 'runtime.json', {'supervisor': identity(os.getpid()),
                'browser': identity(browser.pid), 'xserver': identity(xserver.pid),
                'display': display, 'authority': str(authority), 'endpoint': endpoint,
                'websocket': websocket, 'initial_epoch_ms': epoch_ms, 'release': str(managed.RELEASE)})
            notify_ready()
            while all(child.poll() is None for _, child in children):
                time.sleep(.25)
            raise RuntimeError('A dedicated browser process exited; inspect the user service journal')
        finally:
            (state / 'runtime.json').unlink(missing_ok=True)
            terminate_children(children, websocket, env)
            if browser_errors is not None:
                browser_errors.join(timeout=2)
            if display_dir is not None:
                display_dir.cleanup()
            slot.close()


def error_response(identifier, error):
    return {'jsonrpc': '2.0', 'id': identifier, 'result': {'isError': True,
            'content': [{'type': 'text', 'text': str(error)}]}}


def upstream_release(target):
    if not target:
        return managed.RELEASE
    release = Path(target['release'])
    try:
        if (release.parent != managed.RELEASE.parent or release != release.resolve(strict=True)
                or not re.fullmatch(r'[0-9a-f]{64}', release.name)):
            raise ValueError('release is outside the managed installation')
        manifest = json.loads((release / 'release.json').read_text())
        if manifest.get('schema') != 'pandora-browser/release-v1' or manifest.get('release') != release.name:
            raise ValueError('release manifest identity differs')
    except (OSError, ValueError) as exc:
        raise RuntimeError('SESSION_OFFLINE: installed release for the running browser could not be verified') from exc
    return release


def mcp(task):
    """Proxy upstream MCP; serialize tools and retain Chrome on EOF/disconnect."""
    state = state_path(create=True)
    target = runtime_info()
    release = upstream_release(target)
    node = managed.NODE if release == managed.RELEASE else str(release / 'node/bin/node')
    env = managed.environment()
    env['PLAYWRIGHT_BROWSERS_PATH'] = str(release / 'browsers')
    controller = open_lock(state / 'controller.lock')
    controller_acquired = False
    evidence_id = uuid.uuid4().hex
    cfg = state / ('mcp-' + evidence_id + '.json')
    output = state / 'evidence' / evidence_id
    endpoint = target['endpoint'] if target else 'http://127.0.0.1:0'
    output.mkdir(parents=True, mode=0o700)
    managed.atomic(cfg, {'browser': {'browserName': 'chromium', 'cdpEndpoint': endpoint,
        'cdpTimeout': 30000}, 'outputDir': str(output), 'outputMode': 'file',
        'timeouts': {'action': 10000, 'navigation': 30000}})
    try:
        child = subprocess.Popen([node, str(release / 'node_modules/@playwright/mcp/cli.js'),
            '--config', str(cfg)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env,
            start_new_session=True)
    except OSError:
        controller.close()
        cfg.unlink(missing_ok=True)
        raise
    child_identity = identity(child.pid)
    managed.atomic(state / ('mcp-' + evidence_id + '.owner.json'),
                   {'proxy': identity(os.getpid()), 'upstream': child_identity})
    sel = selectors.DefaultSelector()
    sel.register(sys.stdin.buffer, selectors.EVENT_READ, 'client')
    sel.register(child.stdout, selectors.EVENT_READ, 'server')
    buffers = {'client': b'', 'server': b''}
    active = None
    active_deadline = 0
    active_transaction = None
    closing = False
    last_call = time.monotonic()
    def finish():
        nonlocal active, active_transaction
        if active_transaction:
            active_transaction.__exit__(None, None, None)
        active_transaction = None
        active = None
    def terminate(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    try:
        while child.poll() is None and not closing:
            if active is not None and time.monotonic() > active_deadline:
                break
            if controller_acquired and active is None and time.monotonic() - last_call > managed.IDLE:
                break
            for entry, _ in sel.select(timeout=1):
                side = entry.data
                chunk = os.read(entry.fd, 65536)
                if not chunk:
                    closing = True
                    break
                buffers[side] += chunk
                if len(buffers[side]) > managed.MAX_REQUEST:
                    raise RuntimeError('MCP message too large')
                while b'\n' in buffers[side]:
                    line, buffers[side] = buffers[side].split(b'\n', 1)
                    if not line:
                        continue
                    msg = json.loads(line)
                    if side == 'client' and msg.get('method') == 'tools/call':
                        name = msg.get('params', {}).get('name')
                        was_acquired = controller_acquired
                        if msg.get('id') is None:
                            # Only a request with an ID can hold the transaction.
                            continue
                        try:
                            if active is not None:
                                raise RuntimeError('SESSION_BUSY: parallel tools are disabled')
                            if not controller_acquired:
                                try:
                                    fcntl.flock(controller, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                except BlockingIOError:
                                    raise RuntimeError('SESSION_BUSY: another controller is attached')
                                controller_acquired = True
                            tx = transaction()
                            data = tx.__enter__()
                            try:
                                if data.get('paused'):
                                    raise RuntimeError('SESSION_PAUSED: human handback is required')
                                ready(expected=target)
                                if name == 'browser_install':
                                    raise RuntimeError('Use the pinned installed browser')
                                acquire(data, task, child_identity)
                                require_lease(data, task)
                                guard(data)
                                if name == 'browser_close':
                                    data['lease'] = None
                                    closing = True
                                    response = {'jsonrpc': '2.0', 'id': msg.get('id'), 'result': {
                                        'content': [{'type': 'text', 'text': 'Controller released; durable Chrome remains open.'}]}}
                                    sys.stdout.write(json.dumps(response) + '\n'); sys.stdout.flush()
                                    tx.__exit__(None, None, None)
                                    continue
                            except BaseException:
                                tx.__exit__(*sys.exc_info())
                                raise
                            active_transaction = tx
                            active = msg['id']
                            last_call = time.monotonic()
                            active_deadline = last_call + 60
                            # Survives SIGKILL before upstream answers its first tool.
                            write_control(data)
                        except RuntimeError as error:
                            if not was_acquired and controller_acquired:
                                fcntl.flock(controller, fcntl.LOCK_UN)
                                controller_acquired = False
                            sys.stdout.write(json.dumps(error_response(msg.get('id'), error)) + '\n')
                            sys.stdout.flush()
                            continue
                    if side == 'server' and active is not None and msg.get('id') == active:
                        finish()
                    dest = child.stdin if side == 'client' else sys.stdout.buffer
                    dest.write(line + b'\n'); dest.flush()
    finally:
        sel.close()
        # Attached ownership in upstream Playwright disconnects; it does not own Chrome.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGTERM)
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL); child.wait()
        # Do not acknowledge a concurrent pause until the old controller stopped.
        finish()
        with transaction() as data:
            lease = data.get('lease') or {}
            if (lease.get('task') == task and lease.get('actor') == actor()
                    and lease.get('controller') == child_identity):
                data['lease'] = None
        controller.close()
        cfg.unlink(missing_ok=True)
        (state / ('mcp-' + evidence_id + '.owner.json')).unlink(missing_ok=True)
    return 0


def status():
    state = read_control()
    instance = runtime_info()
    try:
        version = ready(expected=instance)
    except RuntimeError:
        version, instance = 'offline', None
    return {'browser': version, 'viewer': VIEWER, 'lease': state.get('lease'),
            'paused': state.get('paused', False), 'pause_task': state.get('pause_task'),
            'browser_process': instance['browser'] if instance else None,
            'release': instance['release'] if instance else None}


def manager(*args):
    try:
        return subprocess.run(['/usr/bin/systemctl', '--user', *args], check=True,
                              timeout=105, stdout=subprocess.DEVNULL)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError('User service command failed. Check journalctl --user -u ' + UNIT) from exc


@contextlib.contextmanager
def no_controller():
    with open_lock(state_path(create=True) / 'controller.lock') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('SESSION_BUSY: the controller is still alive') from exc
        yield


def operate(operation, task, human_finished):
    if operation == 'status':
        return status()

    with transaction() as data:
        lease = data.get('lease') or {}
        if operation == 'start':
            try:
                version = ready()
            except RuntimeError:
                if lease:
                    raise RuntimeError('SESSION_BUSY: disconnect or recover the recorded owner before starting')
                with no_controller():
                    manager('daemon-reload')
                    manager('start', UNIT)
                    version = ready()
            return {'operation': operation, 'browser': version, 'viewer': VIEWER}
        if operation == 'stop':
            if data.get('paused'):
                raise RuntimeError('SESSION_PAUSED: preserve human control until handback')
            if lease:
                raise RuntimeError('SESSION_BUSY: close or recover the controller before stopping')
            with no_controller():
                manager('stop', UNIT)
                if runtime_info():
                    raise RuntimeError('Dedicated browser stop is incomplete')
            return {'operation': operation, 'browser': 'offline'}
        if operation == 'recover':
            if is_alive(lease.get('actor')):
                raise RuntimeError('SESSION_BUSY: owner is still alive')
            if is_alive(lease.get('controller')):
                raise RuntimeError('SESSION_BUSY: previous upstream controller is still alive')
            with no_controller():
                data['lease'] = None
            return {'recovered': True, 'paused': data.get('paused', False)}
        if operation == 'acquire':
            if data.get('paused'):
                raise RuntimeError('SESSION_PAUSED: human handback is required')
            acquire(data, task)
        if operation == 'release':
            require_lease(data, task, paused_ok=True)
            if is_alive(lease.get('controller')):
                raise RuntimeError('SESSION_BUSY: disconnect the upstream controller before releasing')
            with no_controller():
                data['lease'] = None
        if operation == 'pause':
            # A human operator can act from a separate SSH shell as the same trusted Unix user.
            current_task = data.get('pause_task') or lease.get('task')
            if current_task and task != current_task:
                raise RuntimeError('SESSION_OWNER: name the currently assigned task')
            data.update(paused=True, pause_task=task)
        if operation == 'resume':
            if not data.get('paused') or data.get('pause_task') != task:
                raise RuntimeError('SESSION_OWNER: name the currently paused task')
            if not human_finished:
                raise RuntimeError('Human confirmation and 15s without input are required')
            observation = input_observation()
            if observation['idle_ms'] < 15000:
                raise RuntimeError('Human confirmation and 15s without input are required')
            data.update(paused=False, pause_task=None, input_observation=observation)
        return {'operation': operation, 'task': task, 'paused': data.get('paused', False)}


def cleanup():
    """Reap only expired evidence and configurations from this installation."""
    state = state_path()
    evidence = state / 'evidence'
    if not evidence.is_dir() or evidence.is_symlink():
        return
    cutoff = time.time() - 7 * 86400
    for folder in evidence.iterdir():
        if not re.fullmatch(r'[a-f0-9]{32}', folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        owner = state / ('mcp-' + folder.name + '.owner.json')
        cfg = state / ('mcp-' + folder.name + '.json')
        try:
            record = json.loads(owner.read_text())
        except FileNotFoundError:
            record = {}
        except (ValueError, OSError):
            continue
        if any(is_alive(record.get(key)) for key in ('proxy', 'upstream')):
            continue
        # Active sessions receive a new UUID and write their owner record before use.
        if (folder / '.keep').exists():
            continue
        if any(path.lstat().st_mtime >= cutoff for path in [folder, *folder.rglob('*')]):
            continue
        shutil.rmtree(folder)
        cfg.unlink(missing_ok=True)
        owner.unlink(missing_ok=True)


def main(argv=None):
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('operation', choices=['status', 'start', 'stop', 'acquire', 'release', 'pause',
        'resume', 'recover', 'mcp', '_serve'])
    p.add_argument('--task', default=os.environ.get('PANDORA_BROWSER_TASK') or os.environ.get('CODEX_THREAD_ID'))
    p.add_argument('--human-finished', action='store_true')
    args = p.parse_args(argv)
    if args.operation == '_serve':
        def stop(*_):
            raise SystemExit(0)
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        return serve()
    if args.operation == 'mcp':
        return mcp(args.task or 'mcp-' + uuid.uuid4().hex)
    if args.operation in {'acquire', 'release', 'pause', 'resume'} and not args.task:
        p.error('--task or CODEX_THREAD_ID is required')
    print(json.dumps(operate(args.operation, args.task, args.human_finished)))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main() or 0)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print('pandora-browser session: ' + str(exc), file=sys.stderr)
        sys.exit(1)
