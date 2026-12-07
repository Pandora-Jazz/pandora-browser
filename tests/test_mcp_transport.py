"""Offline subprocess checks of the real MCP proxy, including abrupt parent death."""
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent


class Client:
    def __init__(self, argv):
        self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, bufsize=1)
        self.sequence = 0

    def send(self, method, params=None):
        self.sequence += 1
        self.process.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': self.sequence,
                                            'method': method, 'params': params or {}}) + '\n')
        self.process.stdin.flush()
        return self.sequence

    def receive(self, identifier, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if select.select([self.process.stdout], [], [], .1)[0]:
                line = self.process.stdout.readline()
                if not line:
                    raise RuntimeError('MCP ended: ' + self.process.stderr.read()[:1000])
                result = json.loads(line)
                if result.get('id') == identifier:
                    return result
        raise TimeoutError('MCP response deadline')

    def call(self, method, params=None):
        return self.receive(self.send(method, params))

    def tool(self, name='browser_snapshot'):
        return self.call('tools/call', {'name': name, 'arguments': {}})

    def close(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            self.process.wait(timeout=15)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if not stream.closed: stream.close()


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        cli = self.root / 'node_modules/@playwright/mcp/cli.js'
        cli.parent.mkdir(parents=True)
        cli.write_text('''import json,sys,time,signal,os
from pathlib import Path
def stop(*args):
    time.sleep(.8)
    sys.exit(0)
signal.signal(signal.SIGTERM,stop)
for line in sys.stdin:
    message=json.loads(line)
    if message.get('params',{}).get('name')=='slow':
        Path(__file__).parents[3].joinpath('started').write_text(str(os.getpid()))
        time.sleep(20)
    print(json.dumps({'jsonrpc':'2.0','id':message.get('id'),'result':{'content':[{'type':'text','text':'fake-page'}]}}),flush=True)
''')
        wrapper = self.root / 'proxy.py'
        wrapper.write_text(f'''import sys,os
from pathlib import Path
sys.path.insert(0,{str(HERE.parent / 'runtime')!r})
import session
session.STATE=Path({str(self.root)!r})
session.actor=lambda:{{'pid':{os.getpid()},'birth':'test-actor'}}
session.managed.RELEASE=Path({str(self.root)!r})
session.managed.NODE=sys.executable
session.managed.environment=lambda:dict(os.environ)
session.guard=lambda data:None
session.ready=lambda **kwargs:'fake-browser'
session.mcp(sys.argv[1])
''')
        self.argv = [sys.executable, '-u', str(wrapper)]
        self.clients = []

    def client(self, task):
        client = Client([*self.argv, task]); self.clients.append(client)
        client.call('initialize', {'clientInfo': {'name': 'offline-test', 'version': '1'}})
        return client

    def started(self):
        path = self.root / 'started'
        deadline = time.monotonic() + 5
        while not path.exists() and time.monotonic() < deadline: time.sleep(.02)
        self.assertTrue(path.exists())
        return int(path.read_text())

    def tearDown(self):
        for client in self.clients: client.close()
        self.temp.cleanup()

    def test_idle_clients_do_not_reserve_and_tools_are_exclusive(self):
        first = self.client('one'); second = self.client('two')
        self.assertNotIn('isError', first.tool()['result'])
        self.assertIn('SESSION_BUSY', json.dumps(second.tool()))
        first.close()
        self.assertNotIn('isError', second.tool()['result'])

    def test_close_only_disconnects_and_releases(self):
        first = self.client('one'); first.tool()
        result = first.tool('browser_close')
        self.assertIn('durable Chrome remains open', json.dumps(result))
        first.close()
        self.assertIsNone(json.loads((self.root / 'control.json').read_text())['lease'])

    def test_hard_death_persists_live_upstream_before_first_tool_completes(self):
        first = self.client('one')
        first.send('tools/call', {'name': 'slow', 'arguments': {}})
        pid = self.started()
        state = json.loads((self.root / 'control.json').read_text())
        self.assertEqual(state['lease']['controller']['pid'], pid)
        first.process.kill(); first.process.wait(timeout=2)
        try:
            second = self.client('one')
            self.assertIn('previous upstream controller is still alive', json.dumps(second.tool()))
            second.close()
            state = json.loads((self.root / 'control.json').read_text())
            self.assertEqual(state['lease']['controller']['pid'], pid)
        finally:
            os.kill(pid, signal.SIGTERM)

    def test_pause_waits_until_inflight_upstream_is_terminal(self):
        first = self.client('one')
        first.send('tools/call', {'name': 'slow', 'arguments': {}})
        pid = self.started()
        first.process.terminate()
        code = f'''import sys,json
from pathlib import Path
sys.path.insert(0,{str(HERE.parent / 'runtime')!r})
import session
session.STATE=Path({str(self.root)!r})
with session.transaction() as state:
 state['paused']=True
 print('paused',flush=True)
'''
        pause = subprocess.Popen([sys.executable, '-u', '-c', code], stdout=subprocess.PIPE)
        try:
            time.sleep(.15)
            self.assertIsNone(pause.poll())
            output = pause.communicate(timeout=4)[0]
            self.assertEqual(output.strip(), b'paused')
            with self.assertRaises(ProcessLookupError): os.kill(pid, 0)
        finally:
            if pause.poll() is None: pause.kill(); pause.wait()


if __name__ == '__main__': unittest.main()
