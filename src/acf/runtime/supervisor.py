"""Container service supervision with per-service logs and visible failures."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time

from browser_mode import routing_lock, snapshot_browsers, stop_browsers, restart_browsers
from browser_trust import ensure_caido_trust
from install_browser_policy import current_mode, install as install_browser_policy
import service_state
from service_state import BROWSER_DEPENDENCIES, BROWSER_SERVICES, DESKTOP_SERVICES, SERVICE_GROUPS

RUN = Path('/run/acf')
LOG = Path('/var/log/acf')
SETTINGS = Path('/opt/acf/service-settings.json')
CONTROL_PROTOCOL = 2
SERVICE_ENDPOINTS = {
    'files': [{'port': 8081, 'protocol': 'http', 'scope': 'network'}],
    'caido': [{'port': 8080, 'protocol': 'http', 'scope': 'network'}],
    'desktop': [{'port': 5901, 'protocol': 'tcp', 'scope': 'local'}],
    'vnc': [{'port': 5901, 'protocol': 'tcp', 'scope': 'local'}],
    'novnc': [{'port': 6080, 'protocol': 'http', 'scope': 'network'}],
    'browser-primary': [{'port': 9222, 'protocol': 'http', 'scope': 'local'}],
    'browser-secondary': [{'port': 9224, 'protocol': 'http', 'scope': 'local'}],
    'desktop-display': [{'port': 5902, 'protocol': 'tcp', 'scope': 'local'}],
    'desktop-vnc': [{'port': 5902, 'protocol': 'tcp', 'scope': 'local'}],
    'desktop-http': [{'port': 6082, 'protocol': 'http', 'scope': 'network', 'path': '/'}],
}


@dataclass
class Service:
    name: str
    command: list
    process: object = None
    enabled: bool = True
    restarts: int = 0
    retry_at: float = 0
    exit_code: object = None
    endpoints: object = None

    def start(self):
        with (LOG / f'{self.name}.log').open('ab', buffering=0) as log:
            try:
                self.process = subprocess.Popen(self.command, stdout=log, stderr=log, start_new_session=True)
            except FileNotFoundError:
                if self.command[0] != 'Xtigervnc':
                    raise
                message = ('Resizable displays require TigerVNC. Build container images, '
                           'then Apply settings to this environment.')
                log.write((message + '\n').encode())
                raise FileNotFoundError(message) from None
        self.restarts += 1
        self.exit_code = None

    def stop(self):
        if self.process and self.process.poll() is None:
            if self.name in ('browser-primary', 'browser-secondary'):
                port = '9222' if self.name == 'browser-primary' else '9224'
                try:
                    subprocess.run(['node', '/opt/acf/close_browser.js', port],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                    self.process.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            if self.process.poll() is not None:
                self.process = None
                return
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
                self.process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait()
            except ProcessLookupError:
                pass
        self.process = None

    def state(self):
        running = self.process is not None and self.process.poll() is None
        return dict(state='running' if running else 'stopped' if not self.enabled else 'failed',
                    pid=self.process.pid if running else None, restarts=max(0, self.restarts - 1),
                    enabled=self.enabled,
                    exit_code=self.exit_code, log=f'/var/log/acf/{self.name}.log',
                    endpoints=self.endpoints if self.endpoints is not None else SERVICE_ENDPOINTS.get(self.name, []))


def service_settings():
    """Read configured defaults separately from remembered service choices."""
    return service_state.read_settings(SETTINGS)


def save_service_state(managed, changed=None):
    service_state.save({name: service.enabled for name, service in managed.items()},
                       service_settings(), changed=changed)


def services(settings=None):
    restore = settings is None
    settings = service_settings() if settings is None else settings
    enabled = os.environ.get('ACF_INTEGRATIONS', 'codex,claude,openrouter,glm,caido,oob').split(',')
    # Start and Sync also copy this supervisor into existing images. Preserve
    # their working display stack until the image with TigerVNC is applied.
    legacy = shutil.which('Xtigervnc') is None and all(shutil.which(command) for command in ('Xvfb', 'x11vnc'))
    def display(name, number, port, enabled=True):
        command = ['Xvfb', number, '-screen', '0', '1440x900x24', '-nolisten', 'tcp', '-ac'] \
                  if legacy else display_command(number, port)
        return Service(name, command, enabled=enabled, endpoints=[] if legacy else None)

    browser_enabled = settings.get('browser', True)
    result = [Service('files', ['python3', '/opt/acf/files.py'], enabled=settings.get('files', True)),
              Service('caido', ['/opt/acf/bin/acf-caido'], enabled=settings.get('caido', 'caido' in enabled)),
              display('desktop', ':1', 5901, enabled=browser_enabled),
              Service('window-manager', ['/opt/acf/bin/acf-display', ':1', 'openbox', '--config-file', '/opt/acf/openbox.xml'], enabled=browser_enabled)]
    if legacy:
        result.append(Service('vnc', legacy_vnc_command(':1', 5901), enabled=browser_enabled))
    result.append(Service('novnc', ['websockify', '--web', '/usr/share/novnc', '0.0.0.0:6080', '127.0.0.1:5901'], enabled=browser_enabled))
    for name in ('primary', 'secondary'):
        result.append(Service(f'browser-{name}', ['/opt/acf/bin/acf-display', ':1', '/opt/acf/bin/acf-browser', name, 'launch'], enabled=browser_enabled))
    desktop_enabled = settings.get('desktop', False)
    result.extend([
        display('desktop-display', ':2', 5902, enabled=desktop_enabled),
        Service('desktop-session', ['/opt/acf/bin/acf-display', ':2', 'python3', '/opt/acf/desktop.py', 'session'], enabled=desktop_enabled),
    ])
    if legacy:
        result.append(Service('desktop-vnc', legacy_vnc_command(':2', 5902), enabled=desktop_enabled))
    result.append(Service('desktop-http', ['websockify', '--web', '/usr/share/acf-desktop', '0.0.0.0:6082', '127.0.0.1:5902'], enabled=desktop_enabled))
    managed = {service.name: service for service in result}
    if restore:
        service_state.restore(managed, settings)
    return managed


def display_command(display, port):
    # One server owns both X and VNC, so noVNC's SetDesktopSize requests resize
    # the actual desktop and maximized windows instead of scaling a fixed image.
    return ['Xtigervnc', display, '-geometry', '1440x900', '-depth', '24',
            '-localhost', '-rfbport', str(port), '-SecurityTypes', 'None',
            '-AlwaysShared', '-AcceptSetDesktopSize', '-nolisten', 'tcp', '-ac', '-noreset']


def legacy_vnc_command(display, port):
    return ['/opt/acf/bin/acf-display', display, 'x11vnc', '-display', display,
            '-localhost', '-rfbport', str(port), '-nopw', '-forever', '-shared', '-noxdamage']


def group_state(managed, names):
    members = [managed[name] for name in names if name in managed]
    if not members:
        return 'stopped'
    states = [service.state()['state'] for service in members]
    if all(state == 'running' for state in states):
        return 'running'
    if not any(service.enabled for service in members):
        return 'stopped'
    return 'failed' if any(service.exit_code is not None for service in members) else 'starting'


def snapshot(managed):
    controls = []
    for name, label in (('caido', 'Caido'), ('files', 'Files'), ('browser', 'Browser'), ('desktop', 'Desktop')):
        names = SERVICE_GROUPS.get(name, (name,))
        controls.append({'name': name, 'label': label, 'state': group_state(managed, names)})
    return {'control_protocol': CONTROL_PROTOCOL, 'service_controls': controls, 'service_persistence': True,
            'caido_proxy_control': True, 'caido_enabled': managed['caido'].enabled if 'caido' in managed else current_mode(),
            'services': {name: service.state() for name, service in managed.items()}}


def control_caido(managed, action):
    """Close old connections before switching every Chromium launch together."""
    enabled = action != 'stop'
    caido = managed['caido']
    with routing_lock(exclusive=True):
        previous_mode, previous_enabled = current_mode(), caido.enabled
        if previous_mode == enabled and caido.enabled == enabled and action != 'restart':
            # A stopped/crashed service remains eligible for the normal retry.
            caido.retry_at = 0
            save_service_state(managed, 'caido')
            return
        browsers = [managed[name] for name in ('browser-primary', 'browser-secondary') if name in managed]
        for browser in browsers:
            browser.stop()
        instances = snapshot_browsers()
        stop_browsers(instances)
        # All old connections are gone. A failed transition restores the old
        # mode and browser intent before acknowledging its failure.
        try:
            install_browser_policy(enabled=enabled)
            caido.enabled = enabled
            caido.retry_at = 0
            caido.exit_code = None
            if not enabled or action == 'restart':
                caido.stop()
            if enabled:
                if caido.process is None or caido.process.poll() is not None:
                    caido.start()
                # First enable may also download Caido into tool storage.
                ensure_caido_trust(timeout=120)
            restart_browsers(instances, enabled)
            # Durable intent is part of success. A failed write follows the
            # same rollback path as a failed routing transition.
            save_service_state(managed, 'caido')
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            # A failed enable is still off; a failed disable is still on.
            # Restore the previous route before letting browser retries run.
            stop_browsers(snapshot_browsers())
            install_browser_policy(enabled=previous_mode)
            caido.enabled = previous_enabled
            if not previous_enabled:
                caido.stop()
            restart_browsers(instances, previous_mode)
            raise
        for browser in browsers:
            browser.retry_at = 0
            browser.exit_code = None


def control_service(managed, name, action):
    if action not in ('start', 'stop', 'restart'):
        raise ValueError('Unknown service action.')
    if name == 'caido' and name in managed:
        control_caido(managed, action)
        return
    # Public Desktop refers to the optional GUI; the legacy browser display
    # retains its internal status name to keep existing inventory compatible.
    names = tuple(member for member in SERVICE_GROUPS[name] if member in managed) if name in SERVICE_GROUPS else (name,)
    if not names or any(member not in managed for member in names):
        raise ValueError('Unknown service.')
    if action != 'stop' and (name == 'desktop' or name in DESKTOP_SERVICES):
        required = ('xfce4-session', 'xfce4-panel', 'xfwm4', 'xfdesktop', 'thunar', 'xfce4-terminal')
        if any(shutil.which(command) is None for command in required):
            raise ValueError('Desktop packages are missing. Build container images, then Apply settings to this environment.')
    previous = {member: (service.enabled, service.retry_at, service.exit_code)
                for member, service in managed.items()}
    try:
        if action in ('stop', 'restart'):
            for member in reversed(names):
                managed[member].stop()
        for member in names:
            managed[member].enabled = action != 'stop'
            managed[member].retry_at = 0
            managed[member].exit_code = None
        # A browser profile started from the HTTP toolbar needs the display again
        # if its entire group was previously stopped from the dashboard.
        if action != 'stop' and name in ('browser-primary', 'browser-secondary'):
            for member in BROWSER_DEPENDENCIES:
                if member in managed:
                    managed[member].enabled = True
                    managed[member].retry_at = 0
        save_service_state(managed, name)
    except (OSError, ValueError, RuntimeError):
        # Processes already stopped can be retried by the supervisor. Never
        # acknowledge a choice that could not be saved for the next boot.
        for member, (enabled, retry_at, exit_code) in previous.items():
            managed[member].enabled = enabled
            managed[member].retry_at = retry_at
            managed[member].exit_code = exit_code
        raise


def read_requests(managed):
    """Apply each request once; acknowledge only after the next status write."""
    replies = []
    queue = RUN / 'control'
    queue.mkdir(mode=0o700, exist_ok=True)
    results = RUN / 'control-results'
    results.mkdir(mode=0o700, exist_ok=True)
    # Accept the previous single-file protocol while an old shell command exits.
    paths = [RUN / 'control.json', *sorted(queue.glob('*.json'))[:32]]
    for path in paths:
        if not path.is_file() or path.is_symlink():
            continue
        request_id = None
        try:
            if path.stat().st_size > 16384:
                raise ValueError('Service request is too large.')
            request = json.loads(path.read_text())
            if not isinstance(request, dict):
                raise ValueError('Invalid service request.')
            request_id = request.get('id')
            if request_id is not None and (not isinstance(request_id, str) or len(request_id) != 32
                                          or any(value not in '0123456789abcdef' for value in request_id)):
                request_id = None
                raise ValueError('Invalid service request identifier.')
            if not isinstance(request.get('name'), str) or not isinstance(request.get('action'), str):
                raise ValueError('Invalid service request.')
            control_service(managed, request['name'], request['action'])
            reply = {'ok': True}
        except (ValueError, KeyError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            reply = {'ok': False, 'error': str(exc)}
            if request_id is None:
                print(f'Invalid service request: {type(exc).__name__}', flush=True)
        finally:
            path.unlink(missing_ok=True)
        if request_id is not None:
            replies.append((results / (request_id + '.json'), reply))
    # Clients normally remove replies; clean up abandoned ones after five minutes.
    for path in results.glob('*.json'):
        try:
            if path.stat().st_mtime < time.time() - 300:
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass  # The client consumed this acknowledgement concurrently.
    return replies


def write_snapshot(managed, replies=()):
    temporary = RUN / 'status.tmp'
    temporary.write_text(json.dumps(snapshot(managed)))
    temporary.replace(RUN / 'status.json')
    for path, reply in replies:
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(reply))
        temporary.replace(path)


def main():
    RUN.mkdir(parents=True, exist_ok=True)
    LOG.mkdir(parents=True, exist_ok=True)
    for name in ('recon', 'reports', 'artifacts', 'scope'):
        directory = Path('/workspace') / name
        directory.mkdir(exist_ok=True)
        os.chown(directory, 1000, 1000)
    # Leave existing project content and ownership untouched.
    os.chmod('/workspace', 0o1777)
    Path('/tmp/.X11-unix').mkdir(mode=0o1777, exist_ok=True)
    os.chmod('/tmp/.X11-unix', 0o1777)
    # Container crashes can leave display locks in its writable layer. No old
    # process survives a fresh container boot, so these owned sockets are stale.
    for display in (1, 2):
        Path(f'/tmp/.X{display}-lock').unlink(missing_ok=True)
        Path(f'/tmp/.X11-unix/X{display}').unlink(missing_ok=True)
    for path in ('/root/.config/acf/chromium-primary', '/root/.config/acf/chromium-secondary',
                 '/root/.config/acf/chromium-desktop'):
        Path(path).mkdir(parents=True, exist_ok=True)
        for filename in ('SingletonLock', 'SingletonSocket', 'SingletonCookie'):
            (Path(path) / filename).unlink(missing_ok=True)
    # The host attaches to this tmux server. Closing an SSH connection leaves it alive.
    subprocess.run(['tmux', 'new-session', '-d', '-s', 'main', '-c', '/workspace'], check=True)
    managed = services()
    save_service_state(managed)
    stopping = False

    def stop_signal(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop_signal)
    signal.signal(signal.SIGINT, stop_signal)
    while not stopping:
        replies = read_requests(managed)
        for service in managed.values():
            if service.process and service.process.poll() is not None:
                service.exit_code = service.process.returncode
                service.process = None
                service.retry_at = time.monotonic() + min(60, 2 ** min(service.restarts, 6))
                print(f'{service.name} exited ({service.exit_code}); see /var/log/acf/{service.name}.log', flush=True)
            if service.enabled and service.process is None and time.monotonic() >= service.retry_at:
                try:
                    service.start()
                except OSError as exc:
                    service.exit_code = str(exc)
                    service.retry_at = time.monotonic() + 30
        write_snapshot(managed, replies)
        time.sleep(0.5)
    # Stop Chromium first so profile databases flush before their displays stop.
    for service in reversed(list(managed.values())):
        service.stop()
    subprocess.run(['tmux', 'kill-server'], check=False)


if __name__ == '__main__':
    main()
