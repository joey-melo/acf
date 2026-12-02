"""Coordinate Chromium launches and replace connections when routing changes."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from install_browser_policy import current_mode

LOCK = Path('/run/acf/browser-mode.lock')
PROC = Path('/proc')
SILENT_ARGUMENTS = ('--mute-audio',)
PROXY_ARGUMENTS = (
    '--proxy-server=http://127.0.0.1:8080', '--proxy-bypass-list=<-loopback>',
    '--disable-quic', '--force-webrtc-ip-handling-policy=disable_non_proxied_udp',
    '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
)
ROUTING_FLAGS = {'--proxy-server', '--proxy-bypass-list', '--proxy-pac-url',
                 '--proxy-auto-detect', '--no-proxy-server', '--host-resolver-rules',
                 '--force-webrtc-ip-handling-policy', '--disable-quic'}
VALUE_FLAGS = {'--proxy-server', '--proxy-bypass-list', '--proxy-pac-url',
               '--host-resolver-rules', '--force-webrtc-ip-handling-policy'}


def routing_arguments(enabled=None):
    enabled = current_mode() if enabled is None else enabled
    return PROXY_ARGUMENTS if enabled else ('--no-proxy-server',)


def clean_arguments(arguments):
    result = []
    skip = False
    for argument in arguments:
        if skip:
            skip = False
            continue
        key, separator, _ = argument.partition('=')
        if key in ROUTING_FLAGS or key == '--mute-audio':
            skip = not separator and key in VALUE_FLAGS
            continue
        result.append(argument)
    return result


@contextmanager
def routing_lock(exclusive=False):
    """All wrapper launches wait until the current transition has completed."""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(LOCK, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    try:
        if os.geteuid() == 0:
            os.fchmod(descriptor, 0o644)
        fcntl.flock(descriptor, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(descriptor)


def launch(command):
    # Keep the shared lock through the shell wrapper's second execution, until
    # the child is a native Chromium process that transitions can discover.
    with routing_lock():
        command = [command[0], *routing_arguments(), *SILENT_ARGUMENTS, *clean_arguments(command[1:])]
        environment = {**os.environ, 'ACF_BROWSER_MODE_WRAPPED': '1'}
        child = subprocess.Popen(command, env=environment)
        deadline = time.monotonic() + 15
        while child.poll() is None:
            try:
                if (PROC / str(child.pid) / 'exe').readlink().name in ('chromium', 'chrome'):
                    break
            except FileNotFoundError:
                pass
            if time.monotonic() >= deadline:
                child.terminate()
                child.wait(timeout=5)
                raise RuntimeError('Chromium did not finish its launcher; inspect browser logs.')
            time.sleep(.01)
    return child.wait()


def _identity(path):
    data = (path / 'stat').read_text()
    # The command name may contain spaces or parentheses.
    return data[data.rfind(')') + 2:].split()[19]


def _alive(instance):
    path = PROC / str(instance['pid'])
    try:
        return _identity(path) == instance['identity'] and (path / 'stat').read_text().split(')')[-1].split()[0] != 'Z'
    except (FileNotFoundError, ProcessLookupError):
        return False


def _browser_info(path):
    try:
        identity = _identity(path)
        executable = Path(str((path / 'exe').readlink()).removesuffix(' (deleted)'))
        if executable.name not in ('chromium', 'chrome'):
            return None
        arguments = (path / 'cmdline').read_bytes().decode(errors='surrogateescape').rstrip('\0').split('\0')
        # Zygotes can rewrite argv into one process-title string. A URL with
        # --type= in its query is still an ordinary main-browser argument.
        if not arguments or ' --type=' in arguments[0] or any(
                arg == '--type' or arg.startswith('--type=') for arg in arguments[1:]):
            return None
        arguments[0] = str(executable)
        environment = dict(item.split('=', 1) for item in (path / 'environ').read_bytes().decode(errors='surrogateescape').split('\0')
                           if '=' in item)
        status = dict(line.split(':', 1) for line in (path / 'status').read_text().splitlines() if ':' in line)
        result = {'pid': int(path.name), 'identity': identity,
                  'arguments': arguments, 'environment': environment,
                  'uid': int(status['Uid'].split()[0]), 'gid': int(status['Gid'].split()[0]),
                  'groups': [int(group) for group in status.get('Groups', '').split()],
                  'cwd': str((path / 'cwd').readlink())}
        return result if _identity(path) == identity else None
    except (FileNotFoundError, ProcessLookupError):
        return None


def snapshot_browsers(exclude_pids=()):
    """Capture main Chromium processes, including desktop and agent-user ones."""
    result = []
    for path in PROC.iterdir():
        if not path.name.isdigit() or int(path.name) in exclude_pids:
            continue
        try:
            status = dict(line.split(':', 1) for line in (path / 'status').read_text().splitlines() if ':' in line)
            if status.get('Name', '').strip() not in ('chromium', 'chrome'):
                continue
            uid, gid = int(status['Uid'].split()[0]), int(status['Gid'].split()[0])
            if uid == os.geteuid():
                instance = _browser_info(path)
            else:
                # Docker root deliberately lacks SYS_PTRACE. Inspect an agent
                # browser as its owner instead of adding container privileges.
                inspected = subprocess.run(['/usr/bin/python3', str(Path(__file__).resolve()), 'inspect', path.name],
                                           user=uid, group=gid, extra_groups=[], capture_output=True,
                                           text=True, timeout=5)
                if inspected.returncode:
                    raise RuntimeError('Could not inspect a running browser; Caido mode was not changed.')
                instance = json.loads(inspected.stdout)
            if instance:
                result.append(instance)
        except (FileNotFoundError, ProcessLookupError):
            continue
    return result


def stop_browsers(instances):
    """Wait for every old browser to exit before changing its route."""
    # A killed main process can leave a network-service child with open
    # sockets. Capture the complete descendant tree and wait for it too.
    tree = {}
    for path in PROC.iterdir():
        if not path.name.isdigit():
            continue
        try:
            fields = (path / 'stat').read_text()
            fields = fields[fields.rfind(')') + 2:].split()
            tree[int(path.name)] = {'pid': int(path.name), 'parent': int(fields[1]), 'identity': fields[19]}
        except (FileNotFoundError, ProcessLookupError):
            continue
    tracked = {instance['pid']: instance for instance in instances}
    while True:
        children = {pid: child for pid, child in tree.items() if pid not in tracked and child['parent'] in tracked}
        if not children:
            break
        tracked.update(children)
    all_processes = list(tracked.values())
    for instance in instances:
        if _alive(instance):
            try:
                os.kill(instance['pid'], signal.SIGTERM)
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + 8
    while any(_alive(instance) for instance in all_processes) and time.monotonic() < deadline:
        time.sleep(.05)
    for instance in all_processes:
        if _alive(instance):
            try:
                os.kill(instance['pid'], signal.SIGKILL)
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + 3
    while any(_alive(instance) for instance in all_processes) and time.monotonic() < deadline:
        time.sleep(.05)
    if any(_alive(instance) for instance in all_processes):
        raise RuntimeError('A browser did not stop; the Caido mode was not changed.')


def restart_browsers(instances, enabled):
    for instance in instances:
        arguments = clean_arguments(instance['arguments'][1:])
        if not any(arg == '--headless' or arg.startswith('--headless=') or arg == '--dump-dom' for arg in arguments):
            if '--restore-last-session' not in arguments:
                arguments.append('--restore-last-session')
        # Bypass the wrapper only while the exclusive lock remains held. The
        # selected routing arguments and policy already agree at this point.
        command = [instance['arguments'][0], *routing_arguments(enabled), *SILENT_ARGUMENTS, *arguments]
        environment = dict(instance['environment'])
        environment.pop('ACF_BROWSER_MODE_WRAPPED', None)
        subprocess.Popen(command, env=environment,
                         cwd=instance['cwd'] if Path(instance['cwd']).is_dir() else '/workspace',
                         user=instance['uid'], group=instance['gid'], extra_groups=instance['groups'],
                         start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == '__main__':
    try:
        if len(sys.argv) == 3 and sys.argv[1] == 'inspect' and sys.argv[2].isdigit():
            print(json.dumps(_browser_info(PROC / sys.argv[2])))
            sys.exit(0)
        if len(sys.argv) < 3 or sys.argv[1] != 'launch':
            raise ValueError('Expected launch and a Chromium command.')
        sys.exit(launch(sys.argv[2:]))
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(f'acf-browser: {exc}')
