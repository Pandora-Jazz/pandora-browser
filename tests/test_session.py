"""Causal regressions for dedicated ownership, sticky pause and service operation."""
import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'runtime'))
import session


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(patch.object(session, 'STATE', self.root))
        self.stack.enter_context(patch.object(session, 'actor', return_value={'pid': 12, 'birth': '34'}))
        self.stack.enter_context(patch.object(session, 'input_observation', return_value={
            'display': '20:30', 'initial_epoch_ms': 1000, 'epoch_ms': 1010, 'idle_ms': 20000}))

    def tearDown(self):
        self.stack.close()
        self.temp.cleanup()

    def test_other_task_cannot_take_live_session(self):
        data = {'lease': None, 'paused': False}
        session.acquire(data, 'first')
        with self.assertRaisesRegex(RuntimeError, 'SESSION_BUSY'):
            session.acquire(data, 'other')
        self.assertEqual(data['lease']['task'], 'first')

    def test_same_task_different_process_cannot_take_session(self):
        data = {'lease': None}
        session.acquire(data, 'first')
        with patch.object(session, 'actor', return_value={'pid': 12, 'birth': '35'}):
            with self.assertRaisesRegex(RuntimeError, 'SESSION_BUSY'):
                session.acquire(data, 'first')

    def test_proxy_hard_death_does_not_allow_live_upstream_overlap(self):
        data = {'lease': None}
        old = {'pid': 111, 'birth': '22'}
        session.acquire(data, 'first', old)
        with patch.object(session.managed, 'alive', return_value=True):
            with self.assertRaisesRegex(RuntimeError, 'upstream controller is still alive'):
                session.acquire(data, 'first', {'pid': 112, 'birth': '23'})
        self.assertEqual(data['lease']['controller'], old)

    def test_reconnect_is_allowed_after_upstream_is_verified_dead(self):
        data = {'lease': None}
        session.acquire(data, 'first', {'pid': 111, 'birth': '22'})
        with patch.object(session.managed, 'alive', return_value=False):
            session.acquire(data, 'first', {'pid': 112, 'birth': '23'})
        self.assertEqual(data['lease']['controller']['pid'], 112)

    def test_paused_state_survives_release_and_acquire(self):
        data = {'lease': None, 'paused': True}
        session.acquire(data, 'first')
        with self.assertRaisesRegex(RuntimeError, 'SESSION_PAUSED'):
            session.require_lease(data, 'first')
        data['lease'] = None
        session.acquire(data, 'second')
        with self.assertRaisesRegex(RuntimeError, 'SESSION_PAUSED'):
            session.require_lease(data, 'second')

    def test_manual_input_persists_pause_even_when_request_fails(self):
        with patch.object(session, 'input_observation', return_value={
                'display': '20:30', 'initial_epoch_ms': 1000, 'epoch_ms': 3000, 'idle_ms': 10}):
            with self.assertRaisesRegex(RuntimeError, 'manual activity'):
                with session.transaction() as data:
                    session.guard(data)
        self.assertTrue(json.loads((self.root / 'control.json').read_text())['paused'])

    def test_cold_display_clock_does_not_create_false_human_pause(self):
        data = {'paused': False}
        with patch.object(session, 'input_observation', return_value={
                'display': '20:30', 'initial_epoch_ms': 1000, 'epoch_ms': 1010, 'idle_ms': 5}):
            session.guard(data)
        self.assertFalse(data['paused'])

    def test_input_remains_detectable_after_long_idle(self):
        data = {'paused': False, 'input_observation': {
            'display': '20:30', 'initial_epoch_ms': 1000, 'epoch_ms': 1010, 'idle_ms': 20000}}
        with patch.object(session, 'input_observation', return_value={
                'display': '20:30', 'initial_epoch_ms': 1000, 'epoch_ms': 5000, 'idle_ms': 60000}):
            with self.assertRaisesRegex(RuntimeError, 'manual activity'):
                session.guard(data)
        self.assertTrue(data['paused'])

    def test_resume_requires_human_confirmation(self):
        with session.transaction() as data:
            session.acquire(data, 'first')
        session.operate('pause', 'first', False)
        with self.assertRaisesRegex(RuntimeError, 'Human confirmation'):
            session.operate('resume', 'first', False)
        self.assertTrue(json.loads((self.root / 'control.json').read_text())['paused'])

    def test_resume_requires_inactivity(self):
        with session.transaction() as data:
            session.acquire(data, 'first')
        session.operate('pause', 'first', False)
        with patch.object(session, 'input_observation', return_value={'idle_ms': 10}):
            with self.assertRaisesRegex(RuntimeError, '15s'):
                session.operate('resume', 'first', True)

    def test_confirmed_handback_unpauses(self):
        with session.transaction() as data:
            session.acquire(data, 'first')
        session.operate('pause', 'first', False)
        with patch.object(session, 'actor', return_value={'pid': 202, 'birth': '47'}):
            session.operate('resume', 'first', True)
        self.assertFalse(json.loads((self.root / 'control.json').read_text())['paused'])

    def test_dead_owner_recovery_preserves_human_pause(self):
        with session.transaction() as data:
            session.acquire(data, 'first')
        session.operate('pause', 'first', False)
        with patch.object(session.managed, 'alive', return_value=False):
            session.operate('recover', None, False)
        data = json.loads((self.root / 'control.json').read_text())
        self.assertIsNone(data['lease'])
        self.assertTrue(data['paused'])
        self.assertEqual(data['pause_task'], 'first')

    def test_live_owner_recovery_refused(self):
        with session.transaction() as data:
            session.acquire(data, 'first')
        with patch.object(session.managed, 'alive', return_value=True):
            with self.assertRaisesRegex(RuntimeError, 'still alive'):
                session.operate('recover', None, False)

    def test_dead_owner_but_active_controller_refuses_recovery(self):
        with session.transaction() as data:
            session.acquire(data, 'first')
        lock = open(self.root / 'controller.lock', 'a')
        session.fcntl.flock(lock, session.fcntl.LOCK_EX)
        try:
            with patch.object(session.managed, 'alive', return_value=False):
                with self.assertRaisesRegex(RuntimeError, 'controller is still alive'):
                    session.operate('recover', None, False)
        finally: lock.close()

    def test_offline_probe_does_not_launch_browser(self):
        with patch.object(session.subprocess, 'Popen') as launch:
            with self.assertRaisesRegex(RuntimeError, 'no replacement'):
                session.ready()
            launch.assert_not_called()

    def test_persistent_launch_retains_existing_low_disk_guard(self):
        with (
            patch.object(session.os, 'geteuid', return_value=1000),
            patch.object(session.shutil, 'disk_usage', return_value=Mock(free=1024**3 - 1)),
            patch.object(session.managed, 'Slot') as slot,
            patch.object(session.subprocess, 'Popen') as launch,
        ):
            with self.assertRaisesRegex(RuntimeError, 'BROWSER_DISK'):
                session.serve()
            slot.assert_not_called()
            launch.assert_not_called()

    def test_stop_refuses_human_pause(self):
        with session.transaction() as data:
            data['paused'] = True
        with patch.object(session, 'manager') as manager:
            with self.assertRaisesRegex(RuntimeError, 'SESSION_PAUSED'):
                session.operate('stop', None, False)
            manager.assert_not_called()


    def test_status_is_read_only_before_first_start(self):
        self.assertEqual(session.status()['browser'], 'offline')
        self.assertEqual(list(self.root.iterdir()), [])

    def test_pre_login_pause_has_owner_after_recovery(self):
        session.operate('pause', 'first', False)
        session.operate('recover', None, False)
        self.assertEqual(session.status()['pause_task'], 'first')
        with self.assertRaisesRegex(RuntimeError, 'SESSION_OWNER'):
            session.operate('resume', 'other', True)
        self.assertTrue(session.status()['paused'])
        session.operate('resume', 'first', True)
        self.assertFalse(session.status()['paused'])

    def test_mcp_catalog_from_offline_session_requires_reconnect(self):
        target = {'endpoint': 'http://127.0.0.1:10000', 'websocket': 'ws://example.invalid'}
        with patch.object(session, 'runtime_info', return_value=target):
            with self.assertRaisesRegex(RuntimeError, 'reconnect'):
                session.ready(expected=None)


    def test_active_browser_pins_the_previous_installation_release(self):
        releases = self.root / 'releases'
        active = releases / ('a' * 64)
        previous = releases / ('b' * 64)
        active.mkdir(parents=True)
        previous.mkdir()
        manifest = previous / 'release.json'
        manifest.write_text(json.dumps({'schema': 'pandora-browser/release-v1', 'release': previous.name}))
        with patch.object(session.managed, 'RELEASE', active):
            self.assertEqual(session.upstream_release({'release': str(previous)}), previous)
            manifest.write_text(json.dumps({'schema': 'pandora-browser/release-v1', 'release': active.name}))
            with self.assertRaisesRegex(RuntimeError, 'could not be verified'):
                session.upstream_release({'release': str(previous)})

    def test_cleanup_keeps_active_marked_and_recent_evidence(self):
        evidence = self.root / 'evidence'
        evidence.mkdir()
        old = 100000
        names = {label: (character * 32) for label, character in (
            ('expired', 'a'), ('active', 'b'), ('marked', 'c'), ('recent', 'd'))}
        for label, key in names.items():
            folder = evidence / key
            folder.mkdir()
            (folder / 'asset').write_text('fixture')
            (self.root / ('mcp-' + key + '.json')).write_text('{}')
            if label == 'active':
                (self.root / ('mcp-' + key + '.owner.json')).write_text(json.dumps({
                    'proxy': {'pid': os.getpid(), 'birth': session.managed.birth(os.getpid())}}))
            if label == 'marked':
                (folder / '.keep').touch()
            if label != 'recent':
                for file in [folder, *folder.iterdir()]:
                    os.utime(file, (old, old))
        session.cleanup()
        self.assertEqual({entry.name for entry in evidence.iterdir()},
                         {names[label] for label in ('active', 'marked', 'recent')})
        self.assertFalse((self.root / ('mcp-' + names['expired'] + '.json')).exists())


    def test_shutdown_attempts_graceful_chromium_close_before_signaling(self):
        child = Mock()
        child.poll.side_effect = [None, 0]
        with patch.object(session, 'request_browser_close') as close:
            session.terminate_children([('Chromium', child)], 'ws://127.0.0.1:1234', {})
        close.assert_called_once_with(child, 'ws://127.0.0.1:1234', {})
        child.terminate.assert_not_called()

    def test_graceful_shutdown_passes_private_endpoint_through_stdin(self):
        child = Mock()
        websocket = 'ws://127.0.0.1:1234/devtools/browser/fixture'
        with patch.object(session.subprocess, 'run', return_value=Mock(returncode=0)) as run:
            session.request_browser_close(child, websocket, {})
        command = run.call_args.args[0]
        self.assertNotIn(websocket, ' '.join(command))
        self.assertIn('Browser.close', command[-1])
        self.assertEqual(run.call_args.kwargs['input'], websocket)
        child.wait.assert_called_once_with(timeout=12)


if __name__ == '__main__':
    unittest.main()
