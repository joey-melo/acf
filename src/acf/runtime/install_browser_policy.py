"""Install the selected direct or Caido browser policy."""
import json
import os
from pathlib import Path
import tempfile

import service_state


POLICY_NAME = 'acf-caido.json'
POLICY_DIRECTORY = Path('/etc/chromium/policies/managed')
WRAPPER_CONFIG = Path('/etc/chromium.d/acf-proxy')
SETTINGS = Path('/opt/acf/service-settings.json')
WRAPPER_CONTENT = '''# ACF: serialize launches with routing changes and apply the current mode.
# Debian's chromium wrapper sources this file and forwards "$@" literally.
if [ "${ACF_BROWSER_MODE_WRAPPED:-}" != 1 ]; then
    exec /usr/bin/python3 /opt/acf/browser_mode.py launch /usr/bin/chromium "$@"
fi
unset ACF_BROWSER_MODE_WRAPPED
'''
POLICIES = {
    # Mandatory policy takes precedence over Chromium's proxy command-line flags.
    # A single proxy, without a DIRECT alternative, fails closed if Caido is down.
    'ProxySettings': {
        'ProxyMode': 'fixed_servers',
        'ProxyServer': 'http://127.0.0.1:8080',
        'ProxyBypassList': '<-loopback>',
    },
    'QuicAllowed': False,
    'WebRtcIPHandling': 'disable_non_proxied_udp',
    'NetworkPredictionOptions': 2,
    'DnsOverHttpsMode': 'off',
}
DIRECT_POLICIES = {'ProxySettings': {'ProxyMode': 'direct'}}


def desired_mode(path=None):
    """Restore the remembered route unless its configured default changed."""
    settings = service_state.read_settings(SETTINGS if path is None else path)
    return service_state.effective_settings(settings)['caido']


def current_mode():
    """The installed policy, not a pending settings copy, determines launches."""
    try:
        policy = json.loads((POLICY_DIRECTORY / POLICY_NAME).read_text())
    except FileNotFoundError:
        return desired_mode()
    except (ValueError, UnicodeError):
        raise ValueError('Invalid browser routing policy. Sync this environment again.') from None
    mode = policy.get('ProxySettings', {}).get('ProxyMode') if isinstance(policy, dict) else None
    if mode not in ('fixed_servers', 'direct'):
        raise ValueError('Invalid browser routing policy. Sync this environment again.')
    return mode == 'fixed_servers'


def _directory(path):
    """Create policy directories without following a replaced parent symlink."""
    for directory in [*reversed(path.parents), path]:
        if directory.is_symlink():
            raise ValueError(f'Browser policy directory must not be a symlink: {directory}')
        if directory.exists():
            if not directory.is_dir():
                raise ValueError(f'Browser policy directory conflicts with an existing file: {directory}')
        else:
            directory.mkdir(mode=0o755)
            directory.chmod(0o755)
    path.chmod(0o755)


def _write(target, payload):
    target = Path(target).absolute()
    _directory(target.parent)
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError(f'Browser policy file conflicts with an existing path: {target}')
    descriptor, temporary = tempfile.mkstemp(prefix='.acf-caido-', dir=target.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
            output.write(payload)
            output.flush()
            os.fchmod(output.fileno(), 0o644)
            os.fsync(output.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target


def install(destination=None, config_path=None, *, enabled=None):
    """Install ACF's policy and Debian wrapper config, preserving other files."""
    destination = Path(POLICY_DIRECTORY if destination is None else destination).absolute()
    config_path = WRAPPER_CONFIG if config_path is None else config_path
    enabled = desired_mode() if enabled is None else enabled
    if type(enabled) is not bool:
        raise ValueError('Caido mode must be true or false.')
    # Prepare the invariant launcher before changing the effective mode.
    _write(config_path, WRAPPER_CONTENT)
    target = _write(destination / POLICY_NAME,
                    json.dumps(POLICIES if enabled else DIRECT_POLICIES, indent=2, sort_keys=True) + '\n')
    return target


if __name__ == '__main__':
    install()
    # Boot creates the readable lock before an unprivileged manual launch.
    from browser_mode import routing_lock
    with routing_lock(exclusive=True):
        pass
