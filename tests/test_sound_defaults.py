"""Silent sandbox defaults preserve existing terminal configuration."""
import configparser
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch


SOURCE = Path(__file__).resolve().parents[1] / 'src/acf/runtime/install_sound_defaults.py'
spec = importlib.util.spec_from_file_location('acf_sound_defaults', SOURCE)
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class SoundDefaultsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.etc = Path(temporary.name) / 'etc'
        self.etc.mkdir()

    def test_install_preserves_settings_and_is_idempotent(self):
        inputrc, tmux = self.etc / 'inputrc', self.etc / 'tmux.conf'
        inputrc.write_text('# Completion preferences\nset completion-ignore-case on\n')
        tmux.write_text('# Keep my binding\nbind-key C-a last-window\nset -g history-limit 50000')
        terminal = self.etc / 'xdg/xfce4/terminal/terminalrc'
        terminal.parent.mkdir(parents=True)
        terminal.write_text('# Desktop preferences\n[Configuration]\nFontName=Custom 12\n'
                            'MiscBell=TRUE\n# Color choice\nColorForeground=#abcdef\n'
                            '[Other]\nKeep=value\n')
        paths = installer.install(self.etc, live=False)
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
        installer.install(self.etc, live=False)
        for path in paths:
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before[path])
        self.assertIn('set completion-ignore-case on', inputrc.read_text())
        self.assertIn('set bell-style none', inputrc.read_text())
        self.assertIn('bind-key C-a last-window\nset -g history-limit 50000\n', tmux.read_text())
        self.assertEqual(tmux.read_text().count(installer.BEGIN), 1)
        self.assertIn('set -g bell-action none', tmux.read_text())
        self.assertIn('set -g visual-bell off', tmux.read_text())
        self.assertIn('# Color choice\nColorForeground=#abcdef\n', terminal.read_text())
        parsed = configparser.ConfigParser(interpolation=None)
        parsed.read(terminal)
        self.assertFalse(parsed.getboolean('Configuration', 'MiscBell'))
        self.assertFalse(parsed.getboolean('Configuration', 'MiscBellUrgent'))
        self.assertEqual(parsed['Configuration']['FontName'], 'Custom 12')
        self.assertEqual(parsed['Other']['Keep'], 'value')

    def test_existing_managed_block_is_updated_without_touching_surrounding_text(self):
        path = self.etc / 'inputrc'
        path.write_text('before\n' + installer.BEGIN + '\nset bell-style audible\n'
                        + installer.END + '\nafter\n')
        installer.install(self.etc, live=False)
        self.assertEqual(path.read_text(), 'before\n' + installer.BEGIN + '\nset bell-style none\n'
                         + installer.END + '\nafter\n')

    def test_live_update_targets_existing_servers_with_bounded_commands(self):
        with patch.object(installer.subprocess, 'run', return_value=Mock(returncode=1)) as run:
            installer.install(self.etc)
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ['/usr/bin/tmux', 'set-option', '-g', 'bell-action', 'none'],
            ['/usr/bin/tmux', 'set-option', '-g', 'visual-bell', 'off'],
            ['/usr/bin/xset', '-display', ':1', 'b', 'off'],
            ['/usr/bin/xset', '-display', ':2', 'b', 'off'],
        ])
        for call in run.call_args_list:
            self.assertEqual(call.kwargs['timeout'], 2)
            self.assertFalse(call.kwargs['check'])

    def test_missing_or_unresponsive_servers_do_not_block_default_installation(self):
        for error in (FileNotFoundError('absent'), subprocess.TimeoutExpired('tmux', 2)):
            with self.subTest(error=type(error).__name__), \
                    patch.object(installer.subprocess, 'run', side_effect=error) as run:
                installer.install(self.etc)
                self.assertEqual(run.call_count, 4)
        self.assertIn('set bell-style none', (self.etc / 'inputrc').read_text())

    def test_build_install_does_not_try_to_contact_live_servers(self):
        with patch.object(installer.subprocess, 'run') as run:
            installer.install(self.etc, live=False)
        run.assert_not_called()

    def test_new_defaults_are_readable_by_agent_users_with_a_private_umask(self):
        previous = os.umask(0o077)
        try:
            paths = installer.install(self.etc, live=False)
        finally:
            os.umask(previous)
        for path in paths:
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
        for path in (self.etc / 'xdg', self.etc / 'xdg/xfce4', self.etc / 'xdg/xfce4/terminal'):
            self.assertEqual(path.stat().st_mode & 0o777, 0o755)

    def test_malformed_existing_configuration_is_rejected_before_any_writes(self):
        inputrc = self.etc / 'inputrc'
        inputrc.write_text('original\n')
        terminal = self.etc / 'xdg/xfce4/terminal/terminalrc'
        terminal.parent.mkdir(parents=True)
        terminal.write_text('not a valid INI file\n')
        with self.assertRaisesRegex(ValueError, 'Invalid XFCE'):
            installer.install(self.etc, live=False)
        self.assertEqual(inputrc.read_text(), 'original\n')
        self.assertFalse((self.etc / 'tmux.conf').exists())

    def test_failed_replacement_preserves_previous_configuration(self):
        path = self.etc / 'inputrc'
        path.write_text('existing\n')
        with patch.object(installer.os, 'replace', side_effect=OSError('synthetic failure')):
            with self.assertRaises(OSError):
                installer.install(self.etc, live=False)
        self.assertEqual(path.read_text(), 'existing\n')
        self.assertEqual(list(self.etc.iterdir()), [path])


if __name__ == '__main__':
    unittest.main()
