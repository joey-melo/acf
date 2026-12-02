"""Host installation works outside the checkout and preserves shell settings."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class HostInstallTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name).resolve()
        self.home = self.directory / 'home'
        self.home.mkdir()
        self.checkout = self.directory / 'checkout with spaces'
        self.checkout.mkdir()
        for name in ('acf', 'install.sh'):
            shutil.copyfile(ROOT / name, self.checkout / name)
        (self.checkout / 'src').symlink_to(ROOT / 'src', target_is_directory=True)
        self.outside = self.directory / 'elsewhere'
        self.outside.mkdir()
        self.environment = {**os.environ, 'HOME': str(self.home), 'SHELL': '/bin/bash',
                            'PYTHONDONTWRITEBYTECODE': '1'}
        self.environment.pop('ZDOTDIR', None)
        self.environment.pop('PYTHONPATH', None)
        self.command = self.home / '.local/bin/acf'

    def install(self, *arguments, check=True):
        return subprocess.run(['/bin/sh', str(self.checkout / 'install.sh'), *arguments],
                              cwd=self.outside, env=self.environment, capture_output=True,
                              text=True, check=check, timeout=10)

    def test_installed_command_runs_from_unrelated_directory_without_initializing_state(self):
        self.install()
        self.assertEqual(self.command.readlink(), self.checkout / 'acf')
        result = subprocess.run(['acf', '--help'], cwd=self.outside,
                                env={**self.environment, 'PATH': str(self.command.parent) + os.pathsep +
                                     self.environment['PATH']}, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('login', result.stdout)
        self.assertFalse((self.home / '.local/share/acf').exists())

    def test_reinstall_preserves_existing_shell_contents_and_does_not_duplicate_blocks(self):
        rc = self.home / '.bashrc'
        original = b'# Existing shell configuration\n# legacy byte: \xff\n'
        rc.write_bytes(original)
        self.install()
        first = {path: path.read_bytes() for path in (rc, self.home / '.profile')}
        self.install()
        for path, contents in first.items():
            self.assertEqual(path.read_bytes(), contents)
            self.assertEqual(contents.count(b'# >>> ACF PATH >>>'), 1)
        self.assertTrue(rc.read_bytes().startswith(original))
        self.assertEqual(self.command.readlink(), self.checkout / 'acf')

    def test_bash_preserves_login_profile_selection(self):
        profile = self.home / '.profile'
        profile.write_text('# existing login setup\n')
        self.install()
        self.assertIn('# >>> ACF PATH >>>', profile.read_text())
        self.assertFalse((self.home / '.bash_profile').exists())
        self.assertFalse((self.home / '.bash_login').exists())
        original = profile.read_bytes()
        login = self.home / '.bash_login'
        login.write_text('# selected bash login setup\n')
        self.install()
        self.assertIn('# >>> ACF PATH >>>', login.read_text())
        self.assertEqual(profile.read_bytes(), original)
        self.assertFalse((self.home / '.bash_profile').exists())

    def test_zsh_uses_zdotdir_without_touching_home_startup_files(self):
        dotdir = self.directory / 'zsh configuration'
        self.environment.update(SHELL='/bin/zsh', ZDOTDIR=str(dotdir))
        self.install()
        for filename in ('.zshrc', '.zprofile'):
            self.assertIn('# >>> ACF PATH >>>', (dotdir / filename).read_text())
            self.assertFalse((self.home / filename).exists())
        self.assertFalse((self.home / '.bashrc').exists())
        if shell := shutil.which('zsh'):
            result = subprocess.run([shell, '-lic', 'command -v acf'], cwd=self.outside,
                                    env=self.environment, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), str(self.command))

    def test_custom_directory_shell_metacharacters_remain_literal_when_startup_is_sourced(self):
        destination = self.directory / "bin ' $(touch injected) `touch backtick` $ACF_LITERAL *"
        self.install('--bin-dir', str(destination))
        result = subprocess.run(['/bin/sh', '-c', '. "$HOME/.profile"; . "$HOME/.profile"; '
                                 'command -v acf; printf "%s\\n" "$PATH"; acf --help'],
                                cwd=self.outside, env=self.environment,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[0], str(destination / 'acf'))
        self.assertEqual(lines[1].split(os.pathsep).count(str(destination)), 1)
        self.assertIn('login', result.stdout)
        self.assertFalse((self.outside / 'injected').exists())
        self.assertFalse((self.outside / 'backtick').exists())

    def test_conflicting_commands_are_preserved_without_shell_edits(self):
        self.command.parent.mkdir(parents=True)
        rc = self.home / '.bashrc'
        rc.write_text('# untouched\n')
        for kind in ('file', 'symlink'):
            with self.subTest(kind=kind):
                if kind == 'file':
                    self.command.write_text('unrelated command')
                else:
                    self.command.symlink_to(self.directory / 'unrelated-missing-command')
                result = self.install(check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Refusing to overwrite', result.stderr)
                if kind == 'file':
                    self.assertEqual(self.command.read_text(), 'unrelated command')
                else:
                    self.assertEqual(self.command.readlink(), self.directory / 'unrelated-missing-command')
                self.assertEqual(rc.read_text(), '# untouched\n')
                self.assertFalse((self.home / '.profile').exists())
                self.command.unlink()

    def test_no_modify_path_installs_without_writing_startup_files(self):
        existing = self.home / '.bashrc'
        existing.write_text('# keep this file exactly\n')
        result = self.install('--no-modify-path')
        self.assertEqual(self.command.readlink(), self.checkout / 'acf')
        self.assertEqual(existing.read_text(), '# keep this file exactly\n')
        self.assertFalse((self.home / '.profile').exists())
        self.assertIn('export PATH=', result.stdout)


if __name__ == '__main__':
    unittest.main()
