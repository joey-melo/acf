"""Browser routing transitions and process discovery without Docker."""
from contextlib import ExitStack, nullcontext
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

RUNTIME = Path(__file__).resolve().parents[1] / 'src/acf/runtime'
sys.path.insert(0, str(RUNTIME))
import browser_mode
import supervisor


class BrowserDiscoveryTests(unittest.TestCase):
    def test_launch_holds_shared_lock_until_native_chromium_is_discoverable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            child_path = root / 'proc/123'
            child_path.mkdir(parents=True)
            executable = child_path / 'exe'
            executable.symlink_to('/bin/sh')
            launched, transitioned = threading.Event(), threading.Event()
            child = Mock(pid=123, poll=Mock(return_value=None), wait=Mock(return_value=0))

            def spawn(*_, **__):
                launched.set()
                return child

            def transition():
                with browser_mode.routing_lock(exclusive=True):
                    transitioned.set()

            with patch.object(browser_mode, 'LOCK', root / 'mode.lock'), \
                    patch.object(browser_mode, 'PROC', root / 'proc'), \
                    patch.object(browser_mode, 'current_mode', return_value=False), \
                    patch.object(browser_mode.subprocess, 'Popen', side_effect=spawn), \
                    ThreadPoolExecutor(max_workers=2) as pool:
                launch = pool.submit(browser_mode.launch, ['/usr/bin/chromium', '--headless'])
                self.assertTrue(launched.wait(2))
                switch = pool.submit(transition)
                self.assertFalse(transitioned.wait(.05))
                executable.unlink()
                executable.symlink_to('/usr/lib/chromium/chromium')
                self.assertEqual(launch.result(timeout=2), 0)
                switch.result(timeout=2)
                self.assertTrue(transitioned.is_set())

    def make_process(self, root, pid, arguments, uid=None, parent=1):
        path = root / str(pid)
        path.mkdir()
        fields = ['S', str(parent), *(['0'] * 17), '1234', '0']
        (path / 'stat').write_text(f'{pid} (chromium) ' + ' '.join(fields))
        (path / 'cmdline').write_bytes(('\0'.join(arguments) + '\0').encode())
        (path / 'environ').write_bytes(b'DISPLAY=:2\0HOME=/home/agent\0TOKEN=private-value\0')
        uid = os.geteuid() if uid is None else uid
        (path / 'status').write_text(f'Name:\tchromium\nUid:\t{uid} {uid} {uid} {uid}\nGid:\t1000 1000 1000 1000\nGroups:\t1000\n')
        (path / 'exe').symlink_to('/usr/lib/chromium/chromium')
        (path / 'cwd').symlink_to(root)
        return path

    def test_process_titles_exclude_zygotes_but_keep_browser_url_queries(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_process(root, 101, ['/usr/lib/chromium/chromium', 'https://example.test/?--type=value'])
            self.make_process(root, 102, ['/usr/lib/chromium/chromium --type=zygote --no-zygote-sandbox'])
            self.make_process(root, 103, ['/usr/lib/chromium/chromium', '--type=renderer'])
            with patch.object(browser_mode, 'PROC', root):
                instances = browser_mode.snapshot_browsers()
        self.assertEqual([instance['pid'] for instance in instances], [101])
        self.assertEqual(instances[0]['environment']['DISPLAY'], ':2')
        self.assertEqual(instances[0]['groups'], [1000])

    def test_cross_uid_browser_is_inspected_as_its_owner_without_ptrace_capability(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_process(root, 101, ['chromium'], uid=1000)
            response = Mock(returncode=0, stdout=json.dumps({'pid': 101, 'uid': 1000}))
            with patch.object(browser_mode, 'PROC', root), patch.object(browser_mode.os, 'geteuid', return_value=0), \
                    patch.object(browser_mode.subprocess, 'run', return_value=response) as inspect:
                self.assertEqual(browser_mode.snapshot_browsers(), [{'pid': 101, 'uid': 1000}])
            self.assertEqual(inspect.call_args.kwargs['user'], 1000)
            self.assertEqual(inspect.call_args.kwargs['group'], 1000)
            self.assertEqual(inspect.call_args.args[0][-2:], ['inspect', '101'])

    def test_route_arguments_are_removed_without_expanding_literal_urls(self):
        arguments = ['--proxy-server', 'http://old:8080', '--host-resolver-rules=MAP * ~NOTFOUND',
                     '--no-proxy-server', '--proxy-auto-detect', '--disable-quic', '--mute-audio=false',
                     '--user-data-dir=/tmp/profile with spaces', 'https://example.test/?$(literal)']
        self.assertEqual(browser_mode.clean_arguments(arguments), arguments[-2:])

    def test_wrapper_and_route_changes_keep_audio_muted_and_urls_literal(self):
        url = 'https://example.test/?--mute-audio=false&value=$(literal)'
        original = ['/usr/bin/chromium', '--headless', '--mute-audio=false', '--mute-audio', url]
        instance = {'arguments': original, 'environment': {'HOME': '/home/agent'},
                    'uid': 1000, 'gid': 1000, 'groups': [1000], 'cwd': '/tmp'}
        for enabled in (True, False):
            with self.subTest(caido=enabled), \
                    patch.object(browser_mode, 'routing_lock', return_value=nullcontext()), \
                    patch.object(browser_mode, 'current_mode', return_value=enabled), \
                    patch.object(browser_mode.subprocess, 'Popen',
                                 return_value=Mock(poll=Mock(return_value=0), wait=Mock(return_value=0))) as spawn:
                self.assertEqual(browser_mode.launch(original), 0)
                browser_mode.restart_browsers([instance], enabled)
            self.assertEqual(len(spawn.call_args_list), 2)
            for call in spawn.call_args_list:
                command = call.args[0]
                self.assertEqual(command.count('--mute-audio'), 1)
                self.assertNotIn('--mute-audio=false', command)
                self.assertEqual(command[-1], url)
                self.assertTrue(set(browser_mode.routing_arguments(enabled)).issubset(command))

    def test_relaunch_preserves_owner_environment_and_headless_mode(self):
        instance = {'pid': 1, 'arguments': ['/usr/lib/chromium/chromium', '--headless',
                    '--user-data-dir=/tmp/test', '--proxy-server=http://old:8080', '--', 'https://example.test/'],
                    'environment': {'HOME': '/home/agent', 'DISPLAY': ':2'},
                    'uid': 1000, 'gid': 1000, 'groups': [1000], 'cwd': '/tmp'}
        with patch.object(browser_mode.subprocess, 'Popen') as launch:
            browser_mode.restart_browsers([instance], False)
        command = launch.call_args.args[0]
        self.assertEqual(command[1], '--no-proxy-server')
        self.assertIn('--mute-audio', command)
        self.assertIn('--headless', command)
        self.assertNotIn('--restore-last-session', command)
        self.assertNotIn('--proxy-server=http://old:8080', command)
        self.assertEqual(launch.call_args.kwargs['user'], 1000)
        self.assertEqual(launch.call_args.kwargs['env'], instance['environment'])

    def test_shutdown_also_kills_a_surviving_network_child_after_main_exits(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_process(root, 101, ['chromium'])
            self.make_process(root, 102, ['chromium', '--type=utility'], parent=101)
            live = {101, 102}
            killed = []

            def kill(pid, signum):
                killed.append((pid, signum))
                live.discard(pid)

            with patch.object(browser_mode, 'PROC', root), \
                    patch.object(browser_mode, '_alive', side_effect=lambda instance: instance['pid'] in live), \
                    patch.object(browser_mode.time, 'monotonic', side_effect=iter([0, 9, 10, 11])), \
                    patch.object(browser_mode.os, 'kill', side_effect=kill):
                browser_mode.stop_browsers([{'pid': 101, 'identity': '1234'}])
        self.assertEqual(killed, [(101, browser_mode.signal.SIGTERM), (102, browser_mode.signal.SIGKILL)])


class CaidoTransitionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        for replacement in (patch.object(supervisor, 'SETTINGS', directory / 'settings.json'),
                            patch.object(supervisor.service_state, 'STATE', directory / 'service-state.json')):
            replacement.start()
            self.addCleanup(replacement.stop)

    def harness(self, stack, enabled):
        events = []
        mode = [enabled]
        managed = supervisor.services({'caido': enabled})
        managed['caido'].process = Mock(pid=50, poll=Mock(return_value=None)) if enabled else None
        managed['browser-primary'].process = Mock(pid=60, poll=Mock(return_value=None))
        managed['browser-secondary'].enabled = False
        instances = [{'pid': 80}]

        def stop(service):
            events.append('stop ' + service.name)
            service.process = None

        def start(service):
            events.append('start ' + service.name)
            service.process = Mock(poll=Mock(return_value=None))

        def install(*, enabled):
            events.append('policy ' + str(enabled))
            mode[0] = enabled

        stack.enter_context(patch.object(supervisor, 'routing_lock', return_value=nullcontext()))
        stack.enter_context(patch.object(supervisor, 'current_mode', side_effect=lambda: mode[0]))
        stack.enter_context(patch.object(supervisor, 'snapshot_browsers', return_value=instances))
        stack.enter_context(patch.object(supervisor, 'stop_browsers', side_effect=lambda _: events.append('stop standalone')))
        stack.enter_context(patch.object(supervisor, 'restart_browsers', side_effect=lambda _, value: events.append('restart standalone ' + str(value))))
        stack.enter_context(patch.object(supervisor, 'install_browser_policy', side_effect=install))
        stack.enter_context(patch.object(supervisor.Service, 'stop', stop))
        stack.enter_context(patch.object(supervisor.Service, 'start', start))
        trust = stack.enter_context(patch.object(supervisor, 'ensure_caido_trust', side_effect=lambda **_: events.append('trust')))
        supervisor.save_service_state(managed)
        return managed, mode, events, trust

    def test_off_closes_old_connections_before_direct_policy_and_never_requests_ca(self):
        with ExitStack() as stack:
            managed, mode, events, trust = self.harness(stack, True)
            supervisor.control_service(managed, 'caido', 'stop')
        self.assertLess(events.index('stop standalone'), events.index('policy False'))
        self.assertLess(events.index('policy False'), events.index('restart standalone False'))
        trust.assert_not_called()
        self.assertFalse(mode[0])
        self.assertFalse(managed['caido'].enabled)
        self.assertTrue(managed['browser-primary'].enabled)
        self.assertFalse(managed['browser-secondary'].enabled)
        self.assertNotIn('stop desktop-session', events)
        self.assertFalse(supervisor.services()['caido'].enabled)
        self.assertFalse(supervisor.services()['browser-secondary'].enabled)

    def test_on_waits_for_ca_before_relaunch_and_preserves_stopped_profile(self):
        with ExitStack() as stack:
            managed, mode, events, trust = self.harness(stack, False)
            supervisor.control_service(managed, 'caido', 'start')
        self.assertLess(events.index('policy True'), events.index('trust'))
        self.assertLess(events.index('trust'), events.index('restart standalone True'))
        trust.assert_called_once_with(timeout=120)
        self.assertTrue(mode[0])
        self.assertFalse(managed['browser-secondary'].enabled)

    def test_failed_enable_restores_direct_browsers_and_can_be_retried(self):
        with ExitStack() as stack:
            managed, mode, events, trust = self.harness(stack, False)
            saved = supervisor.service_state.STATE.read_bytes()
            trust.side_effect = RuntimeError('CA unavailable')
            with self.assertRaisesRegex(RuntimeError, 'CA unavailable'):
                supervisor.control_service(managed, 'caido', 'start')
            self.assertFalse(mode[0])
            self.assertFalse(managed['caido'].enabled)
            self.assertTrue(managed['browser-primary'].enabled)
            self.assertFalse(managed['browser-secondary'].enabled)
            self.assertEqual(events[-1], 'restart standalone False')
            self.assertEqual(supervisor.service_state.STATE.read_bytes(), saved)
            trust.side_effect = None
            supervisor.control_service(managed, 'caido', 'start')
            self.assertTrue(mode[0])
            self.assertEqual(events[-1], 'restart standalone True')

    def test_failed_persistence_restores_previous_route_and_enabled_intent(self):
        with ExitStack() as stack:
            managed, mode, events, _ = self.harness(stack, False)
            saved = supervisor.service_state.STATE.read_bytes()
            with patch.object(supervisor.service_state, 'save', side_effect=OSError('disk full')):
                with self.assertRaisesRegex(OSError, 'disk full'):
                    supervisor.control_service(managed, 'caido', 'start')
            self.assertFalse(mode[0])
            self.assertFalse(managed['caido'].enabled)
            self.assertEqual(events[-1], 'restart standalone False')
            self.assertEqual(supervisor.service_state.STATE.read_bytes(), saved)

    def test_repeated_mode_request_does_not_interrupt_browsers(self):
        with ExitStack() as stack:
            managed, _, events, trust = self.harness(stack, False)
            supervisor.control_service(managed, 'caido', 'stop')
        self.assertEqual(events, [])
        trust.assert_not_called()


if __name__ == '__main__':
    unittest.main()
