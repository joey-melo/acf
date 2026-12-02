"""Remember service intent in persistent storage independently of process health."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import tempfile


STATE = Path('/root/.local/share/acf/service-state.json')
SETTINGS = Path('/opt/acf/service-settings.json')
BROWSER_DEPENDENCIES = ('desktop', 'window-manager', 'vnc', 'novnc')
BROWSER_SERVICES = (*BROWSER_DEPENDENCIES, 'browser-primary', 'browser-secondary')
DESKTOP_SERVICES = ('desktop-display', 'desktop-session', 'desktop-vnc', 'desktop-http')
SERVICE_GROUPS = {'browser': BROWSER_SERVICES, 'desktop': DESKTOP_SERVICES}
MEMBERS = {'files': ('files',), 'caido': ('caido',), **SERVICE_GROUPS}
RAW_GROUPS = {member: group for group, members in MEMBERS.items() for member in members}
STATE_ERROR = 'Invalid remembered service settings. Restore or remove /root/.local/share/acf/service-state.json, then retry.'


def _defaults(settings):
    if not isinstance(settings, dict):
        raise ValueError('Service settings must be a JSON object. Sync this environment again.')
    result = {'files': True, 'caido': 'caido' in os.environ.get('ACF_INTEGRATIONS', 'caido').split(','),
              'browser': True, 'desktop': False}
    for name in result:
        if name in settings:
            if type(settings[name]) is not bool:
                raise ValueError(f'Service setting {name} must be true or false. Sync this environment again.')
            result[name] = settings[name]
    return result


def read_settings(path=None):
    path = SETTINGS if path is None else Path(path)
    try:
        settings = json.loads(path.read_text())
    except FileNotFoundError:
        settings = {}
    except (ValueError, UnicodeError):
        raise ValueError('Invalid service settings. Sync this environment again.') from None
    return _defaults(settings)


def _flags(value):
    return (isinstance(value, dict) and all(isinstance(name, str) and name
            and type(enabled) is bool for name, enabled in value.items()))


def load(path=None):
    path = STATE if path is None else Path(path)
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (ValueError, UnicodeError):
        raise ValueError(STATE_ERROR) from None
    if (not isinstance(state, dict) or type(state.get('version')) is not int or state['version'] != 1
            or not _flags(state.get('defaults')) or not _flags(state.get('enabled'))
            or any(name not in MEMBERS for name in state['defaults'])):
        raise ValueError(STATE_ERROR)
    return state


def effective_settings(settings, state=None):
    defaults = _defaults(settings)
    state = load() if state is None else state
    result = dict(defaults)
    for group, members in MEMBERS.items():
        if state.get('defaults', {}).get(group) != defaults[group]:
            continue
        remembered = [state.get('enabled', {})[name] for name in members if name in state.get('enabled', {})]
        if remembered:
            result[group] = any(remembered)
    return result


def restore(managed, settings, state=None):
    """Apply remembered flags without treating an enabled failed service as off."""
    defaults = _defaults(settings)
    state = load() if state is None else state
    effective = effective_settings(defaults, state)
    for name, service in managed.items():
        group = RAW_GROUPS.get(name)
        if group is None:
            continue
        if state.get('defaults', {}).get(group) == defaults[group]:
            service.enabled = state.get('enabled', {}).get(name, effective[group])
        else:
            service.enabled = defaults[group]
    return managed


@contextmanager
def _locked(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(str(path) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _write(path, enabled, settings, changed, previous):
    if not _flags(enabled):
        raise ValueError('Remembered service flags must be boolean enabled values.')
    configured = _defaults(settings)
    # The first save may come from an automatic Files restart during Sync,
    # before migration can seed the state. Its full enabled snapshot still
    # needs baselines for every group so those choices survive the next boot.
    defaults = dict(previous.get('defaults', {})) if previous else dict(configured)
    if changed is None:
        defaults.update(configured)
    else:
        # The public Desktop action names the full GUI, while the raw process
        # named desktop belongs to Browser. Raw flags are mapped by RAW_GROUPS.
        group = changed if changed in MEMBERS else RAW_GROUPS.get(changed)
        if group is None:
            raise ValueError('Unknown service preference.')
        defaults[group] = configured[group]
    payload = {'version': 1, 'defaults': defaults, 'enabled': dict(enabled)}
    descriptor, temporary = tempfile.mkstemp(prefix='.service-state-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
            json.dump(payload, output, sort_keys=True)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return payload


def save(enabled, settings, *, changed=None, path=None):
    """Commit the supervisor's enabled flags before acknowledging an action."""
    path = STATE if path is None else Path(path)
    with _locked(path):
        return _write(path, enabled, settings, changed, load(path))


def seed(status_path=Path('/run/acf/status.json'), *, settings=None, path=None):
    """Migrate an already-running supervisor once, before host defaults change."""
    path = STATE if path is None else Path(path)
    if load(path):
        return False
    try:
        status = json.loads(Path(status_path).read_text())
    except (FileNotFoundError, ValueError, UnicodeError):
        return False
    services = status.get('services') if isinstance(status, dict) else None
    if not isinstance(services, dict):
        return False
    # vnc processes depend on the image's display stack. The optional full
    # Desktop may be absent in older supervisors, but a partial group is unsafe.
    required = {'files', 'caido', 'desktop', 'window-manager', 'novnc', 'browser-primary', 'browser-secondary'}
    if any(name in services for name in DESKTOP_SERVICES):
        required.update({'desktop-display', 'desktop-session', 'desktop-http'})
    if not required.issubset(services):
        return False
    enabled = {}
    for name, details in services.items():
        if name not in RAW_GROUPS:
            continue
        if not isinstance(details, dict) or type(details.get('enabled')) is not bool:
            return False
        enabled[name] = details['enabled']
    settings = read_settings() if settings is None else settings
    with _locked(path):
        if load(path):
            return False
        _write(path, enabled, settings, None, {})
    return True


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Migrate running service choices into persistent storage')
    parser.add_argument('action', choices=('seed',))
    parser.parse_args()
    try:
        seed()
    except (OSError, ValueError) as exc:
        parser.exit(1, f'acf service preferences: {exc}\n')
