#!/usr/bin/env python3
"""Exercise an explicitly selected standalone installation against a loopback fixture."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import statistics
import struct
import subprocess
import sys
import threading
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'examples' / 'fixture'))
from server import create_server


LOGIN_MARKERS = ('Cookie authentication confirmed', 'Local storage confirmed', 'IndexedDB confirmed')


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def json_file(path, data):
    path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')


def element_ref(snapshot, role, name):
    pattern = rf'\b{role} "{re.escape(name)}"[^\n]*\[ref=(e\d+)\]'
    match = re.search(pattern, snapshot)
    check(match, f'No browser reference for {role} {name}')
    return match[1]


def png(path, width, height):
    data = path.read_bytes()
    check(data.startswith(b'\x89PNG\r\n\x1a\n') and len(data) > 24, f'{path.name} is not a PNG')
    size = struct.unpack('!II', data[16:24])
    check(size == (width, height), f'{path.name} dimensions are {size}, expected {(width, height)}')
    return {'file': path.name, 'width': width, 'height': height, 'bytes': len(data),
            'sha256': hashlib.sha256(data).hexdigest()}


def rss_sample(pid):
    """Sum RSS across the test's process subtree at the sample instant."""
    size = 0
    pending = [pid]
    while pending:
        current = pending.pop()
        process = Path('/proc') / str(current)
        try:
            rss = re.search(r'^VmRSS:\s+(\d+) kB', (process / 'status').read_text(), re.MULTILINE)
            if rss:
                size += int(rss[1]) * 1024
            pending.extend(map(int, (process / 'task' / str(current) / 'children').read_text().split()))
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    return size


class MCP:
    def __init__(self, command, evidence, *, env=None, label='proxy'):
        self.command = command
        self.evidence = evidence
        self.env = env
        self.label = label
        self.events = []
        self.sequence = 0
        self.buffer = b''
        self.schemas = {}

    def __enter__(self):
        self.started = time.monotonic()
        with (self.evidence / f'{self.label}.stderr').open('wb') as stderr:
            self.process = subprocess.Popen(self.command, cwd=self.evidence, env=self.env,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr)
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        try:
            self.call('initialize', {'protocolVersion': '2024-11-05', 'capabilities': {},
                                     'clientInfo': {'name': 'pandora-browser-acceptance', 'version': '1'}})
            self.send('notifications/initialized', {})
            self.schemas = {tool['name']: tool['inputSchema'].get('properties', {})
                            for tool in self.call('tools/list')['tools']}
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise
        return self

    def __exit__(self, *_args):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(timeout=20)
        finally:
            self.selector.close()
            self.process.stdout.close()
            json_file(self.evidence / f'{self.label}.events.json', self.events)

    def send(self, method, params, number=None):
        message = {'jsonrpc': '2.0', 'method': method, 'params': params}
        if number is not None:
            message['id'] = number
        self.process.stdin.write(json.dumps(message).encode() + b'\n')
        self.process.stdin.flush()

    def call(self, method, params=None):
        self.sequence += 1
        self.send(method, params or {}, self.sequence)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            while b'\n' in self.buffer:
                line, self.buffer = self.buffer.split(b'\n', 1)
                payload = json.loads(line)
                if payload.get('id') == self.sequence:
                    result = payload.get('result')
                    check(result is not None and 'error' not in payload, f'{method}: {payload.get("error")}')
                    return result
            if self.selector.select(max(0, deadline - time.monotonic())):
                chunk = os.read(self.process.stdout.fileno(), 65536)
                check(chunk, f'{self.label} MCP disconnected while calling {method}. See its stderr file.')
                self.buffer += chunk
                check(len(self.buffer) <= 16 * 1024 * 1024, f'{method} exceeded the response size limit')
        raise TimeoutError(f'{method} did not respond before the deadline')

    def tool(self, name, *, expected_error=None, **arguments):
        check(name in self.schemas, f'Installed server did not offer {name}')
        before = time.monotonic()
        result = self.call('tools/call', {'name': name, 'arguments': arguments})
        elapsed = time.monotonic() - before
        text = '\n'.join(item['text'] for item in result['content'] if item['type'] == 'text')
        is_error = result.get('isError', False)
        self.events.append({'tool': name, 'elapsed_ms': round(elapsed * 1000, 2),
                            'bytes': len(json.dumps(result).encode()), 'is_error': is_error,
                            'rss_sample_bytes': rss_sample(self.process.pid)})
        if expected_error:
            check(is_error and expected_error in text, f'{name} did not refuse with {expected_error}: {text}')
        else:
            check(not is_error, f'{name}: {text}')
        return text

    def snapshot(self):
        return self.tool('browser_snapshot')

    def wait_for(self, *markers):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            snapshot = self.snapshot()
            if all(marker in snapshot for marker in markers):
                return snapshot
            time.sleep(.15)
        raise RuntimeError(f'Fixture did not show {markers!r}')

    def action(self, tool, role, name, **params):
        schema = self.schemas[tool]
        ref = element_ref(self.snapshot(), role, name)
        params['target' if 'target' in schema else 'ref'] = ref
        if 'element' in schema:
            params['element'] = name
        return self.tool(tool, **params)

    def capture(self, label, width, height):
        path = self.evidence / f'{self.label}-{label}.png'
        self.tool('browser_take_screenshot', filename=str(path), type='png')
        return png(path, width, height)

    def login(self, url):
        self.tool('browser_navigate', url=url + '/login')
        self.action('browser_type', 'textbox', 'Account', text='fixture')
        self.action('browser_type', 'textbox', 'Passphrase', text='test-only')
        self.action('browser_click', 'button', 'Sign in')
        self.wait_for(*LOGIN_MARKERS)


def mcp_qa(command, evidence, url, *, label, env=None):
    with MCP(command, evidence, env=env, label=label) as client:
        client.tool('browser_navigate', url=url + '/checkout')
        captures = []
        for layout, width, height in [('Desktop', 1280, 800), ('Mobile', 390, 844)]:
            client.tool('browser_resize', width=width, height=height)
            client.wait_for(f'{layout} layout', 'Delivery estimate unavailable')
            client.action('browser_type', 'textbox', 'Order name', text=layout)
            client.action('browser_click', 'button', 'Place order')
            client.wait_for(f'Order confirmed for {layout}')
            captures.append(client.capture(layout.lower(), width, height))
            if layout == 'Desktop':
                first = round((time.monotonic() - client.started) * 1000, 2)
        console = client.tool('browser_console_messages', level='error')
        network = client.tool('browser_network_requests')
        check('Fixture delivery estimate failed' in console, 'Missing fixture console error')
        check(any('/api/delivery-estimate' in line and '503' in line for line in network.splitlines()),
              'Missing expected delivery estimate 503')
        (evidence / f'{label}.console.txt').write_text(console, encoding='utf-8')
        (evidence / f'{label}.network.txt').write_text(network, encoding='utf-8')
        client.tool('browser_close')
        events = client.events[:]
    return {'captures': captures, 'first_evidence_ms': first, 'max_sampled_subtree_rss_bytes': max(
        event['rss_sample_bytes'] for event in events), 'operation_count': len(events),
        'navigation_median_ms': statistics.median(event['elapsed_ms'] for event in events
                                                 if event['tool'] == 'browser_navigate'),
        'snapshot_median_ms': statistics.median(event['elapsed_ms'] for event in events
                                               if event['tool'] == 'browser_snapshot')}


def cli_qa(evidence, url):
    calls = []

    def run(*command):
        before = time.monotonic()
        value = subprocess.run(['playwright-cli', *command], capture_output=True, text=True, timeout=50)
        calls.append({'command': command[0], 'elapsed_ms': round((time.monotonic() - before) * 1000, 2),
                      'exit_code': value.returncode})
        check(value.returncode == 0, f'playwright-cli {command[0]} failed: {value.stderr or value.stdout}')
        return value.stdout

    with contextlib.ExitStack() as stack:
        stack.callback(lambda: json_file(evidence / 'cli.events.json', calls))
        stack.callback(lambda: run('close'))
        run('open', url + '/checkout')
        run('resize', '1280', '800')
        ref = element_ref(run('snapshot'), 'textbox', 'Order name')
        run('fill', ref, 'CLI')
        ref = element_ref(run('snapshot'), 'button', 'Place order')
        run('click', ref)
        check('Order confirmed for CLI' in run('snapshot'), 'CLI fixture order was not confirmed')
        path = evidence / 'cli-desktop.png'
        run('screenshot', '--filename=' + str(path))
        return png(path, 1280, 800)


def isolated_capacity(command, evidence, url):
    with (MCP(command, evidence, label='capacity-first') as first,
          MCP(command, evidence, label='capacity-second') as second,
          MCP(command, evidence, label='capacity-waiting') as waiting):
        first.login(url)
        second.tool('browser_navigate', url=url + '/account')
        second.wait_for('Sign in required')
        waiting.tool('browser_navigate', url=url + '/checkout', expected_error='BROWSER_CAPACITY')
        first.tool('browser_close')
        waiting.tool('browser_navigate', url=url + '/account')
        waiting.wait_for('Sign in required')
        second.wait_for('Sign in required')
        waiting.tool('browser_close')
        second.tool('browser_close')
    return {'separate_cookies': True, 'capacity_refusal': True, 'released_slot_reused': True}


def invoke(binary, evidence, *arguments):
    return subprocess.run([str(binary), *arguments], capture_output=True, text=True, check=True,
                          cwd=evidence, timeout=100).stdout


def process_alive(identity):
    try:
        stat = Path(f'/proc/{identity["pid"]}/stat').read_text().rsplit(')', 1)[1].split()
        return stat[0] != 'Z' and stat[19] == str(identity['birth'])
    except (FileNotFoundError, ProcessLookupError):
        return False


def crash_controller(binary, evidence, url, status):
    task = 'fixture-crash-' + uuid.uuid4().hex
    with subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '_crash', str(binary),
                           str(evidence), url, task], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as runner:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(runner.stdout, selectors.EVENT_READ)
                check(selector.select(50) and runner.stdout.readline() == b'fixture controller ready\n',
                      'Disposable controller did not finish starting')
            lease = status()['lease']
            check(lease and lease['task'] == task and lease['actor']['pid'] == runner.pid,
                  'Run crash acceptance in an operator shell with its own disposable process owner')
            withheld = subprocess.run([str(binary), 'session', 'recover'], cwd=evidence, text=True,
                                      capture_output=True, timeout=10)
            check(withheld.returncode and 'SESSION_BUSY' in withheld.stderr,
                  'Recovery must refuse the live fixture controller')
            runner.stdin.write(b'X')
            runner.stdin.flush()
            check(runner.wait(timeout=30) == 0, 'Disposable controller crash runner failed')
            deadline = time.monotonic() + 10
            while process_alive(lease['controller']) and time.monotonic() < deadline:
                time.sleep(.1)
            check(not process_alive(lease['actor']) and not process_alive(lease['controller']),
                  'Fixture controller and upstream must both be dead before recovery')
            check(status()['lease'] == lease, 'Fixture crash failed to leave a recovery receipt')
            invoke(binary, evidence, 'session', 'recover')
            check(not status()['lease'], 'Recovery did not release the fixture controller')
        finally:
            runner.stdin.close()
            runner.wait(timeout=30)


def persistent_qa(binary, evidence, url):
    def session(*args):
        result = invoke(binary, evidence, 'session', *args)
        return json.loads(result) if args[0] == 'status' else None

    command = [str(binary), 'session', 'mcp']
    task = 'fixture-' + uuid.uuid4().hex
    controller = [*command, '--task', task]
    status = session('status')
    check(status['browser'] == 'offline' and not status['paused'] and not status['lease'],
          'Persistent acceptance requires an idle, unpaused and offline dedicated fixture service')
    with MCP(controller, evidence, label='offline') as client:
        client.tool('browser_snapshot', expected_error='SESSION_OFFLINE')
    session('start')
    try:
        before = session('status')['browser_process']
        with MCP(controller, evidence, label='persistent-initial') as first:
            first.login(url)
            with MCP([*command, '--task', task + '-contender'], evidence, label='persistent-contender') as second:
                second.tool('browser_snapshot', expected_error='SESSION_BUSY')
            session('pause', '--task', task)
            first.tool('browser_snapshot', expected_error='SESSION_PAUSED')
            first.tool('browser_take_screenshot', expected_error='SESSION_PAUSED')
            time.sleep(15.1)
            session('resume', '--task', task, '--human-finished')
            first.wait_for(*LOGIN_MARKERS)
            first.tool('browser_close')
        with MCP(controller, evidence, label='persistent-reconnect') as client:
            client.tool('browser_navigate', url=url + '/account')
            client.wait_for(*LOGIN_MARKERS)
            client.tool('browser_close')
        check(session('status')['browser_process'] == before, 'Reconnect unexpectedly changed the browser')
        session('stop')
        session('start')
        check(session('status')['browser_process'] != before, 'Persistent browser did not restart')
        with MCP(controller, evidence, label='persistent-restart') as client:
            client.tool('browser_navigate', url=url + '/account')
            client.wait_for(*LOGIN_MARKERS)
            client.tool('browser_close')
        with MCP([str(binary), 'mcp'], evidence, label='persistent-vs-isolated') as client:
            client.tool('browser_navigate', url=url + '/account')
            client.wait_for('Sign in required')
            restarted = session('status')['browser_process']
            crash_controller(binary, evidence, url, lambda: session('status'))
            check(session('status')['browser_process'] == restarted, 'Controller recovery restarted the browser')
            client.wait_for('Sign in required')
            client.tool('browser_close')
    finally:
        status = session('status')
        if status['browser'] != 'offline' and not status['paused'] and not status['lease']:
            session('stop')
    return {'offline_refusal': True, 'controller_exclusivity': True, 'pause_and_capture_refusal': True,
            'scripted_handback': True, 'manual_handback': 'not exercised by this command',
            'cookies_local_storage_indexed_db_reconnect': True,
            'cookies_local_storage_indexed_db_restart': True, 'fresh_isolated_session': True,
            'abrupt_controller_recovered_without_interrupting_other_browser': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    if sys.argv[1:2] == ['_cli']:
        # Entered by the installed wrapper so all commands retain the same task and slot.
        print(json.dumps(cli_qa(Path(sys.argv[2]), sys.argv[3])))
        return
    if sys.argv[1:2] == ['_crash']:
        binary, destination, url, task = sys.argv[2:]
        command = [binary, 'session', 'mcp', '--task', task]
        with MCP(command, Path(destination), label='disposable-controller-crash') as client:
            client.tool('browser_navigate', url=url + '/account')
            client.wait_for(*LOGIN_MARKERS)
            print('fixture controller ready', flush=True)
            if sys.stdin.buffer.read(1) == b'X':
                client.process.kill()
        return
    parser.add_argument('--browser', required=True, type=Path, help='Standalone pandora-browser launcher')
    parser.add_argument('--output', required=True, type=Path, help='New private output directory')
    parser.add_argument('--upstream-mcp', type=Path, help='Optional same-version upstream MCP entry point for comparison')
    parser.add_argument('--disposable-persistent', action='store_true',
                        help='Also exercise restart on this installation’s disposable acceptance profile')
    args = parser.parse_args()
    os.umask(0o077)
    check(os.getuid() != 0, 'Use an ordinary Linux user with Chromium sandbox support')
    binary = args.browser.absolute()
    evidence = args.output.absolute()
    evidence.mkdir(mode=0o700)
    info = json.loads(invoke(binary, evidence, 'doctor'))
    check(info.get('format') == 'pandora-browser/doctor-v1', 'Select the standalone installation, never an existing production browser')
    report = {'format': 'pandora-browser/acceptance-v1', 'scope': 'synthetic-loopback', 'doctor': info}
    command = [str(binary), 'mcp']
    with create_server() as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f'http://127.0.0.1:{server.server_port}'
        try:
            report['mcp'] = mcp_qa(command, evidence, url, label='managed')
            report['cli'] = json.loads(invoke(binary, evidence, 'run', '--task', 'fixture-' + uuid.uuid4().hex,
                                              '--', sys.executable, str(Path(__file__).resolve()), '_cli', str(evidence), url))
            report['isolated'] = isolated_capacity(command, evidence, url)
            if args.upstream_mcp:
                upstream = [info['nodeExecutable'], str(args.upstream_mcp.resolve(strict=True)), '--isolated',
                            '--headless', '--browser=chromium', '--sandbox', '--output-dir=' + str(evidence)]
                env = {**os.environ, 'PLAYWRIGHT_BROWSERS_PATH': str(Path(info['release']) / 'browsers')}
                report['upstream'] = mcp_qa(upstream, evidence, url, label='upstream', env=env)
            if args.disposable_persistent:
                report['persistent'] = persistent_qa(binary, evidence, url)
            report['ok'] = True
        except Exception as error:
            report.update(ok=False, error=str(error))
            raise
        finally:
            report['evidence_bytes_before_summary'] = sum(path.stat().st_size for path in evidence.iterdir() if path.is_file())
            json_file(evidence / 'acceptance.json', report)
            server.shutdown()
            thread.join()
    print(json.dumps({'ok': report['ok'], 'output': str(evidence)}))


if __name__ == '__main__':
    main()
