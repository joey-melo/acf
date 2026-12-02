"""Sandbox service status shares dashboard addresses and presentation."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import copy
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from acf.services import service_controls, service_items
from acf.tui import service_lines


RUNTIME = Path(__file__).resolve().parents[1] / 'src/acf/runtime'
loader = importlib.machinery.SourceFileLoader('acf_service_status_cli', str(RUNTIME / 'bin/acf-services'))
spec = importlib.util.spec_from_loader(loader.name, loader)
cli = importlib.util.module_from_spec(spec)
loader.exec_module(cli)
reporter = sys.modules['service_report']


class ServiceCliTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.context_path = self.directory / 'service-context.json'
        self.settings_path = self.directory / 'service-settings.json'
        self.settings_path.write_text('{"caido":true}')
        self.raw = {
            'control_protocol': 2, 'caido_proxy_control': True, 'caido_enabled': False,
            'generation': 17,
            'services': {
                name: {'state': state, 'log': f'/var/log/acf/{name}.log', 'pid': 123}
                for name, state in [('files', 'running'), ('caido', 'stopped'),
                                    ('novnc', 'running'), ('desktop-http', 'running'),
                                    ('desktop', 'running'), ('browser-primary', 'running'),
                                    ('desktop-session', 'running')]
            },
            'service_controls': [
                {'name': name, 'label': name.capitalize(), 'state': state}
                for name, state in [('files', 'running'), ('caido', 'stopped'),
                                    ('browser', 'running'), ('desktop', 'stopped')]
            ],
        }
        self.raw['service_controls'][0]['detail'] = 'preserve future supervisor fields'
        self.sockets = [
            {'host': host, 'port': port, 'inode': str(port)}
            for host, port in [('0.0.0.0', 8081), ('0.0.0.0', 6080),
                               ('0.0.0.0', 6082), ('127.0.0.1', 9222),
                               ('127.0.0.1', 5901), ('0.0.0.0', 3000),
                               ('0.0.0.0', 5432), ('127.0.0.1', 8000)]
        ]
        self.context = {
            'host_ip': 'sandbox.example.com', 'ip': '172.30.0.2',
            'published': {f'{port}/tcp': [{'HostIp': '0.0.0.0', 'HostPort': str(host_port)}]
                          for port, host_port in [(8081, 49001), (8080, 49002),
                                                  (6080, 49003), (6082, 49004),
                                                  (3000, 49005), (8000, 49006)]},
            'published_hosts': {'0.0.0.0': 'sandbox.example.com'},
            'settings': {'network': {'advertise_host': 'sandbox.example.com'},
                         'ports': {'extra': [{'container': 3000, 'host': 0,
                                              'name': 'app', 'protocol': 'https'}]}},
        }
        self.context_path.write_text(json.dumps(self.context))
        self.tmux = Mock(return_value=subprocess.CompletedProcess([], 0, 'main\nagent-codex\n', ''))
        for replacement in (
            patch.object(cli, 'CONTEXT', self.context_path),
            patch.object(cli.service_state, 'STATE', self.directory / 'service-state.json'),
            patch.object(cli.service_state, 'SETTINGS', self.settings_path),
            patch.object(sys.modules['install_browser_policy'], 'SETTINGS', self.settings_path),
            patch.object(cli, 'read_status', side_effect=lambda: copy.deepcopy(self.raw)),
            patch.object(reporter, 'listeners', side_effect=lambda: copy.deepcopy(self.sockets)),
            patch.object(reporter, 'owner_names', return_value={str(port): name for port, name in
                         [(8081, 'python3'), (6080, 'websockify'), (6082, 'websockify'),
                          (9222, 'chromium'), (5901, 'Xtigervnc'), (3000, 'node'),
                          (5432, 'postgres'), (8000, 'localweb')]}),
            patch.object(reporter, 'probe_protocol', side_effect=lambda item: 'tcp'
                         if item['port'] in (5901, 5432) else 'http'),
            patch.object(reporter, 'CACHE', self.directory / 'protocols.json'),
            patch.object(reporter.subprocess, 'run', self.tmux),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)

    def invoke(self, arguments=()):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            cli.main(list(arguments))
        return output.getvalue(), errors.getvalue()

    def test_default_matches_dashboard_with_live_services_and_host_publications(self):
        output, errors = self.invoke()
        self.assertEqual(errors, '')
        self.assertTrue(output.startswith('Sandbox IP: sandbox.example.com\nServices:\n'))
        lines = output.splitlines()[2:]
        report = cli.status_report()
        dashboard = {
            'status': 'running',
            'service_items': service_items(self.raw['services'], report['listeners'],
                                          self.context['published'], self.context['ip'],
                                          self.context['settings']),
            'service_controls': service_controls(self.raw['services'],
                                                  self.raw['service_controls'], 2),
        }
        self.assertEqual(lines, ['  ' + line for line in service_lines(dashboard)])
        self.assertIn('  Files (running) http://sandbox.example.com:49001/', lines)
        self.assertIn('  Browser (running) http://sandbox.example.com:49003/', lines)
        self.assertIn('  App (running) https://sandbox.example.com:49005/', lines)
        self.assertIn('  Postgres (running) 172.30.0.2:5432', lines)
        self.assertIn('  Localweb (running) http://127.0.0.1:8000/', lines)
        self.assertIn('  Caido (stopped)', lines)
        self.assertIn('  Desktop (stopped)', lines)
        for hidden in ('9222', '5901', '49002', '49004', '49006', 'vnc.html',
                       'Browser-primary', 'Desktop-session', '/var/log', 'tmux sessions'):
            self.assertNotIn(hidden, output)
        self.assertTrue(all(call.args[0][0] == 'tmux' for call in self.tmux.call_args_list),
                        'Service status must not walk workspace/home storage.')

    def test_explicit_status_is_the_same_as_bare_command(self):
        self.assertEqual(self.invoke(['status']), self.invoke())

    def test_json_preserves_raw_status_sessions_and_control_capabilities(self):
        output, errors = self.invoke(['--json'])
        result = json.loads(output)
        self.assertEqual(errors, '')
        self.assertEqual(result['services'], self.raw['services'])
        self.assertEqual(result['sessions'], ['main', 'agent-codex'])
        self.assertEqual(result['control_protocol'], 2)
        self.assertIs(result['caido_proxy_control'], True)
        self.assertIs(result['caido_enabled'], False)
        self.assertEqual(result['generation'], 17)
        self.assertEqual(result['host_ip'], 'sandbox.example.com')
        self.assertEqual(result['ip'], '172.30.0.2')
        self.assertEqual(len(result['listeners']), len(self.sockets))
        self.assertTrue(any(item.get('port') == 3000 and item['protocol'] == 'https'
                            for item in result['service_items']))
        self.assertEqual(result['service_controls'], self.raw['service_controls'])

    def test_json_exposes_remembered_caido_choice_for_host_sync(self):
        cli.service_state.save({'caido': False}, {'caido': True})
        output, errors = self.invoke(['--json'])
        self.assertEqual(errors, '')
        self.assertIs(json.loads(output)['caido_desired'], False)

    def test_agent_can_inspect_services_without_reading_root_preferences(self):
        with patch.object(cli, 'desired_mode', side_effect=PermissionError):
            output, errors = self.invoke(['--json'])
        self.assertEqual(errors, '')
        self.assertNotIn('caido_desired', json.loads(output))
        self.assertIn('services', json.loads(output))

    def test_upgraded_cli_saves_legacy_supervisor_intent_after_success(self):
        for name, detail in self.raw['services'].items():
            detail['enabled'] = name != 'files'
        with patch.object(cli, 'read_status', return_value=self.raw), \
                patch.object(cli, '_control') as change:
            cli.control('stop', 'files', self.directory)
        change.assert_called_once()
        saved = cli.service_state.load()
        self.assertIs(saved['enabled']['files'], False)
        original = cli.service_state.STATE.read_bytes()
        with patch.object(cli, 'read_status', return_value=self.raw), \
                patch.object(cli, '_control', side_effect=RuntimeError('failed')):
            with self.assertRaises(RuntimeError):
                cli.control('start', 'files', self.directory)
        self.assertEqual(cli.service_state.STATE.read_bytes(), original)

    def test_updated_supervisor_owns_persistence_without_a_second_cli_write(self):
        with patch.object(cli, 'read_status', return_value={**self.raw, 'service_persistence': True}), \
                patch.object(cli, '_control') as change, \
                patch.object(cli.service_state, 'save') as save:
            cli.control('stop', 'files', self.directory)
        change.assert_called_once_with('stop', 'files', self.directory, 180)
        save.assert_not_called()

    def test_legacy_mailbox_waits_for_updated_flags_before_saving(self):
        path = self.directory / 'status.json'
        status = {'services': {'files': {'state': 'running', 'enabled': True}}}
        path.write_text(json.dumps(status))
        def read(run):
            return json.loads((run / 'status.json').read_text())
        with patch.object(cli, 'read_status', side_effect=read), ThreadPoolExecutor(max_workers=1) as pool:
            request = pool.submit(cli.control, 'stop', 'files', self.directory, 3)
            mailbox = self.directory / 'control.json'
            deadline = time.monotonic() + 2
            while not mailbox.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(mailbox.exists())
            mailbox.unlink()
            time.sleep(.1)
            self.assertFalse(request.done(), 'Mailbox consumption precedes the supervisor status update')
            self.assertFalse(cli.service_state.STATE.exists())
            status['services']['files'].update(state='stopped', enabled=False)
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(status))
            temporary.replace(path)
            request.result(timeout=3)
        self.assertIs(cli.service_state.load()['enabled']['files'], False)

    def test_missing_or_invalid_context_reports_unavailable_host_and_keeps_services(self):
        for contents in (None, '{', '[]'):
            with self.subTest(contents=contents):
                if contents is None:
                    self.context_path.unlink(missing_ok=True)
                else:
                    self.context_path.write_text(contents)
                output, errors = self.invoke()
                self.assertIn('Sandbox IP: —\n', output)
                self.assertIn('  Files (running)\n', output)
                self.assertIn('  Desktop (stopped)\n', output)
                self.assertNotIn('sandbox.example.com', output)
                self.assertNotIn('172.30.0.2', output)
                self.assertIn('Sync this environment in the dashboard', errors)

    def test_missing_tmux_does_not_hide_service_status(self):
        self.tmux.side_effect = FileNotFoundError('tmux')
        output, errors = self.invoke(['--json'])
        self.assertEqual(errors, '')
        self.assertEqual(json.loads(output)['sessions'], [])
        self.assertIn('sandbox.example.com:49001', output)

    def test_controls_skip_service_discovery(self):
        for action in ('start', 'stop', 'restart'):
            with self.subTest(action=action), patch.object(cli, 'control') as control, \
                    patch.object(cli, 'status_report') as status:
                self.assertEqual(self.invoke([action, 'files']), ('', ''))
                control.assert_called_once_with(action, 'files')
                status.assert_not_called()

    def test_unready_supervisor_reports_actionable_error_without_traceback(self):
        with patch.object(cli, 'read_status', side_effect=RuntimeError('Service supervisor is not ready')), \
                contextlib.redirect_stdout(io.StringIO()) as output, \
                contextlib.redirect_stderr(io.StringIO()) as errors, \
                self.assertRaises(SystemExit) as failure:
            cli.main([])
        self.assertEqual(failure.exception.code, 1)
        self.assertEqual(output.getvalue(), '')
        self.assertIn('acf-services: Service supervisor is not ready', errors.getvalue())
        self.assertNotIn('Traceback', errors.getvalue())


class StandaloneServiceCliTests(unittest.TestCase):
    def test_installed_symlink_loads_only_runtime_modules_without_host_package(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = root / 'opt/acf'
            (runtime / 'bin').mkdir(parents=True)
            for name in ('bin/acf-services', 'service_display.py', 'service_endpoints.py', 'service_report.py',
                         'install_browser_policy.py', 'service_state.py'):
                shutil.copyfile(RUNTIME / name, runtime / name)
            command = root / 'acf-services'
            command.symlink_to(runtime / 'bin/acf-services')
            result = subprocess.run([sys.executable, '-I', str(command), '--help'],
                                    cwd=root, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('sandbox IP and services', result.stdout)
            self.assertIn('--json', result.stdout)


if __name__ == '__main__':
    unittest.main()
