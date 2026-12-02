"""Remembered service intent survives reboot without overriding new defaults."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / 'src/acf/runtime/service_state.py'
spec = importlib.util.spec_from_file_location('acf_service_state_test', SOURCE)
state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(state)


class ServiceStateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.path = self.directory / 'persistent/service-state.json'
        self.settings_path = self.directory / 'service-settings.json'
        self.status_path = self.directory / 'status.json'
        self.defaults = {'browser': True, 'files': True, 'caido': True, 'desktop': False}
        for replacement in (patch.object(state, 'STATE', self.path),
                            patch.object(state, 'SETTINGS', self.settings_path),
                            patch.dict(os.environ, {'ACF_INTEGRATIONS': 'caido'})):
            replacement.start()
            self.addCleanup(replacement.stop)

    def managed(self):
        return {name: SimpleNamespace(enabled=self.defaults[group]) for name, group in state.RAW_GROUPS.items()}

    def flags(self, managed):
        return {name: service.enabled for name, service in managed.items()}

    def write_status(self, flags):
        self.status_path.write_text(json.dumps({'services': {
            name: {'enabled': enabled, 'state': 'failed'} for name, enabled in flags.items()}}))

    def test_settings_defaults_and_legacy_integrations(self):
        self.assertEqual(state.read_settings(), self.defaults)
        with patch.dict(os.environ, {'ACF_INTEGRATIONS': 'codex'}):
            self.assertIs(state.read_settings()['caido'], False)
        self.settings_path.write_text('{"caido":false,"desktop":true,"browser":false,"files":false}')
        self.assertEqual(state.read_settings(), {'caido': False, 'desktop': True, 'browser': False, 'files': False})

    def test_invalid_settings_never_use_truthiness(self):
        for contents in ('{', '[]', '{"caido":1}', '{"desktop":"false"}',
                         '{"browser":null}', '{"files":0}'):
            with self.subTest(contents=contents):
                self.settings_path.write_text(contents)
                with self.assertRaises(ValueError):
                    state.read_settings()

    def test_disabled_services_and_individual_profiles_restore_after_reboot(self):
        managed = self.managed()
        for name in ('files', 'caido', 'browser-secondary'):
            managed[name].enabled = False
        for name in state.DESKTOP_SERVICES:
            managed[name].enabled = True
        state.save(self.flags(managed), self.defaults)
        rebooted = self.managed()
        state.restore(rebooted, self.defaults)
        self.assertEqual(self.flags(rebooted), self.flags(managed))
        self.assertEqual(state.effective_settings(self.defaults),
                         {'files': False, 'caido': False, 'browser': True, 'desktop': True})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_new_display_members_inherit_disabled_group_intent(self):
        managed = self.managed()
        for name in state.BROWSER_SERVICES:
            managed[name].enabled = False
        flags = self.flags(managed)
        flags.pop('vnc')
        state.save(flags, self.defaults)
        rebooted = self.managed()
        state.restore(rebooted, self.defaults)
        self.assertTrue(all(not rebooted[name].enabled for name in state.BROWSER_SERVICES))

    def test_config_change_applies_only_to_its_group(self):
        managed = self.managed()
        for service in managed.values():
            service.enabled = False
        state.save(self.flags(managed), self.defaults)
        changed = {**self.defaults, 'desktop': True}
        rebooted = self.managed()
        state.restore(rebooted, changed)
        for name, service in rebooted.items():
            self.assertEqual(service.enabled, name in state.DESKTOP_SERVICES)

    def test_unrelated_control_does_not_consume_pending_default_change(self):
        managed = self.managed()
        state.save(self.flags(managed), self.defaults)
        changed = {**self.defaults, 'desktop': True}
        managed['files'].enabled = False
        state.save(self.flags(managed), changed, changed='files')
        self.assertIs(state.load()['defaults']['desktop'], False)
        self.assertIs(state.effective_settings(changed)['desktop'], True)
        state.save(self.flags(managed), changed, changed='desktop')
        self.assertIs(state.load()['defaults']['desktop'], True)
        self.assertIs(state.effective_settings(changed)['desktop'], False)

    def test_first_files_restart_saves_other_live_choices_before_migration(self):
        managed = self.managed()
        for name, service in managed.items():
            service.enabled = name == 'files' or name in state.DESKTOP_SERVICES
        flags = self.flags(managed)
        state.save(flags, self.defaults, changed='files')
        self.assertEqual(state.load()['defaults'], self.defaults)
        rebooted = self.managed()
        state.restore(rebooted, self.defaults)
        self.assertEqual(self.flags(rebooted), flags)
        self.assertEqual(state.effective_settings(self.defaults),
                         {'files': True, 'caido': False, 'browser': False, 'desktop': True})

    def test_profile_control_updates_browser_baseline_without_desktop_collision(self):
        managed = self.managed()
        state.save(self.flags(managed), self.defaults)
        changed = {**self.defaults, 'browser': False, 'desktop': True}
        state.save(self.flags(managed), changed, changed='browser-primary')
        self.assertIs(state.load()['defaults']['browser'], False)
        self.assertIs(state.load()['defaults']['desktop'], False)
        state.save(self.flags(managed), changed, changed='desktop')
        self.assertIs(state.load()['defaults']['desktop'], True)

    def test_corrupt_or_invalid_persistent_state_is_never_silently_enabled(self):
        self.path.parent.mkdir(parents=True)
        valid = {'version': 1, 'defaults': self.defaults, 'enabled': {'files': False}}
        cases = ['{', '[]', '{}', json.dumps({**valid, 'version': True}),
                 json.dumps({**valid, 'enabled': {'files': 'false'}}),
                 json.dumps({**valid, 'defaults': {'browser': 0}}),
                 json.dumps({**valid, 'defaults': {'unknown': True}})]
        for contents in cases:
            with self.subTest(contents=contents):
                self.path.write_text(contents)
                with self.assertRaisesRegex(ValueError, 'Restore or remove'):
                    state.effective_settings(self.defaults)
                with self.assertRaises(ValueError):
                    state.save({'files': True}, self.defaults)

    def test_failed_atomic_replace_preserves_previous_state_and_removes_temporary(self):
        state.save({'files': False}, self.defaults)
        original = self.path.read_bytes()
        with patch.object(state.os, 'replace', side_effect=OSError('disk failure')):
            with self.assertRaises(OSError):
                state.save({'files': True}, self.defaults)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.glob('.service-state-*')), [])

    def test_state_file_and_directory_are_flushed_before_success(self):
        with patch.object(state.os, 'fsync', wraps=os.fsync) as fsync:
            state.save({'files': False}, self.defaults)
        self.assertEqual(fsync.call_count, 2)

    def test_seed_captures_enabled_intent_even_when_health_is_failed_once_only(self):
        flags = self.flags(self.managed())
        flags['caido'] = False
        flags['browser-secondary'] = False
        self.write_status(flags)
        self.assertTrue(state.seed(self.status_path, settings=self.defaults))
        self.assertEqual(state.load()['enabled'], flags)
        self.write_status({name: True for name in flags})
        self.assertFalse(state.seed(self.status_path, settings=self.defaults))
        self.assertEqual(state.load()['enabled'], flags)

    def test_seed_skips_missing_or_incomplete_status(self):
        self.assertFalse(state.seed(self.status_path, settings=self.defaults))
        flags = self.flags(self.managed())
        cases = [{'services': {}}, {'services': {'files': {'enabled': False}}},
                 {'services': {name: {'enabled': value} for name, value in flags.items() if name != 'desktop-http'}},
                 {'services': {name: {'enabled': None if name == 'caido' else value} for name, value in flags.items()}}]
        for status in cases:
            with self.subTest(status=status):
                self.status_path.write_text(json.dumps(status))
                self.assertFalse(state.seed(self.status_path, settings=self.defaults))
                self.assertFalse(self.path.exists())

    def test_seed_accepts_older_supervisor_without_optional_desktop_stack(self):
        flags = {name: value for name, value in self.flags(self.managed()).items() if name not in state.DESKTOP_SERVICES}
        self.write_status(flags)
        self.assertTrue(state.seed(self.status_path, settings=self.defaults))
        self.assertIs(state.effective_settings(self.defaults)['desktop'], False)


if __name__ == '__main__':
    unittest.main()
