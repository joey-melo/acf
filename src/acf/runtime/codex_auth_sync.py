"""Inspect or refresh an existing Codex daemon without touching its sessions.

Codex's Unix control socket uses WebSocket frames, including the HTTP Upgrade
handshake. This client sends only initialization and account requests; it never
starts a daemon, subscribes to a thread, reads tokens, or performs a model turn.
"""
import argparse
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import socket
import stat
import struct
import sys
import time


HOMES = ('/root', '/home/agent')
SOCKET_SUFFIX = Path('.codex/app-server-control/app-server-control.sock')
MAX_HEADERS = 16384
MAX_MESSAGE = 131072
MAX_TRAFFIC = 1048576
MAX_FRAMES = 256
ACCOUNT_TYPES = {'apiKey', 'chatgpt', 'amazonBedrock', 'gcp', 'personalAccessToken',
                 'agentIdentity', 'chatgptAuthTokens'}
GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


class AuthSyncError(RuntimeError):
    """A bounded, sanitized failure safe for the host dashboard to display."""

    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.code = code if type(code) is int else None


def _control_socket(home):
    home = Path(home).absolute()
    if '..' in home.parts:
        raise AuthSyncError('Invalid Codex home path.')
    path = home
    owner = None
    for part in (None, *SOCKET_SUFFIX.parts):
        if part is not None:
            path = path / part
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            return None
        if owner is None:
            owner = metadata.st_uid
        if stat.S_ISLNK(metadata.st_mode):
            if path != home / SOCKET_SUFFIX or metadata.st_uid != owner:
                raise AuthSyncError('The Codex control socket directory must not contain symlinks.')
            # Codex keeps a short real socket path under a private /tmp
            # directory to stay within sockaddr_un's path length limit.
            target = path.readlink()
            path = target if target.is_absolute() else path.parent / target
            if '..' in path.parts:
                raise AuthSyncError('The Codex control socket target is invalid.')
            for parent in reversed(path.parents):
                parent_metadata = parent.lstat()
                if not stat.S_ISDIR(parent_metadata.st_mode):
                    raise AuthSyncError('The Codex control socket target directory is invalid.')
            parent_metadata = path.parent.lstat()
            if parent_metadata.st_uid != owner or stat.S_IMODE(parent_metadata.st_mode) & 0o077:
                raise AuthSyncError('The Codex control socket target directory must be private to its owner.')
            metadata = path.lstat()
            break
        if path != home / SOCKET_SUFFIX and not stat.S_ISDIR(metadata.st_mode):
            raise AuthSyncError('The Codex control socket directory is invalid.')
    if not stat.S_ISSOCK(metadata.st_mode) or metadata.st_uid != owner:
        raise AuthSyncError('The Codex control endpoint is not a Unix socket.')
    return path, metadata.st_uid


class _WebSocket:
    def __init__(self, path, owner, timeout):
        self.deadline = time.monotonic() + timeout
        self.buffer = bytearray()
        self.traffic = 0
        self.frames = 0
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self._timeout()
            self.socket.connect(str(path))
            if hasattr(socket, 'SO_PEERCRED'):
                credentials = self.socket.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                _, uid, _ = struct.unpack('3i', credentials)
                if uid != owner:
                    raise AuthSyncError('The Codex control socket owner did not match its process.')
            self._handshake()
        except BaseException:
            self.socket.close()
            raise

    def _timeout(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise AuthSyncError('Timed out contacting the running Codex server.')
        self.socket.settimeout(remaining)

    def _send(self, payload):
        self._timeout()
        self.socket.sendall(payload)

    def _receive(self):
        self._timeout()
        payload = self.socket.recv(4096)
        if not payload:
            raise AuthSyncError('The running Codex server closed its control connection.')
        self.traffic += len(payload)
        if self.traffic > MAX_TRAFFIC:
            raise AuthSyncError('The Codex control response exceeded its size limit.')
        self.buffer.extend(payload)

    def _take(self, count):
        while len(self.buffer) < count:
            self._receive()
        result = bytes(self.buffer[:count])
        del self.buffer[:count]
        return result

    def _handshake(self):
        key = base64.b64encode(os.urandom(16)).decode('ascii')
        request = ('GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n'
                   'Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n'
                   f'Sec-WebSocket-Key: {key}\r\n\r\n')
        self._send(request.encode('ascii'))
        while b'\r\n\r\n' not in self.buffer:
            if len(self.buffer) >= MAX_HEADERS:
                raise AuthSyncError('The Codex control handshake exceeded its size limit.')
            self._receive()
        end = self.buffer.index(b'\r\n\r\n') + 4
        if end > MAX_HEADERS:
            raise AuthSyncError('The Codex control handshake exceeded its size limit.')
        try:
            lines = self._take(end).decode('ascii').split('\r\n')
            status = lines[0].split()
            headers = {}
            for line in lines[1:]:
                if not line:
                    continue
                name, value = line.split(':', 1)
                name = name.strip().lower()
                if name in headers:
                    raise ValueError
                headers[name] = value.strip()
            expected = base64.b64encode(hashlib.sha1((key + GUID).encode('ascii')).digest()).decode('ascii')
            valid = (len(status) >= 2 and status[:2] == ['HTTP/1.1', '101']
                     and headers.get('upgrade', '').lower() == 'websocket'
                     and 'upgrade' in {value.strip().lower() for value in headers.get('connection', '').split(',')}
                     and headers.get('sec-websocket-accept') == expected)
            if not valid:
                raise ValueError
        except (UnicodeError, ValueError):
            raise AuthSyncError('The Codex control endpoint rejected its WebSocket handshake.') from None

    def _frame(self, opcode, payload):
        mask = os.urandom(4)
        length = len(payload)
        if length > MAX_MESSAGE:
            raise AuthSyncError('The Codex control request exceeded its size limit.')
        if length < 126:
            header = bytes((0x80 | opcode, 0x80 | length))
        elif length <= 65535:
            header = bytes((0x80 | opcode, 0x80 | 126)) + struct.pack('!H', length)
        else:
            header = bytes((0x80 | opcode, 0x80 | 127)) + struct.pack('!Q', length)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        self._send(header + mask + masked)

    def send(self, message):
        self._frame(1, json.dumps(message, separators=(',', ':')).encode('utf-8'))

    def receive(self):
        fragments = bytearray()
        fragmented = False
        while True:
            self.frames += 1
            if self.frames > MAX_FRAMES:
                raise AuthSyncError('The Codex control response exceeded its message limit.')
            first, second = self._take(2)
            final, opcode = bool(first & 0x80), first & 0x0f
            if first & 0x70 or second & 0x80:
                raise AuthSyncError('The Codex control endpoint sent an invalid WebSocket frame.')
            length = second & 0x7f
            if length == 126:
                length = struct.unpack('!H', self._take(2))[0]
            elif length == 127:
                length = struct.unpack('!Q', self._take(8))[0]
            if length > MAX_MESSAGE or len(fragments) + length > MAX_MESSAGE:
                raise AuthSyncError('The Codex control response exceeded its size limit.')
            if opcode >= 8 and (not final or length > 125):
                raise AuthSyncError('The Codex control endpoint sent an invalid WebSocket frame.')
            payload = self._take(length)
            if opcode == 8:
                raise AuthSyncError('The running Codex server closed its control connection.')
            if opcode == 9:
                self._frame(10, payload)
                continue
            if opcode == 10:
                continue
            if opcode not in (0, 1) or (opcode == 0 and not fragmented) or (opcode == 1 and fragmented):
                raise AuthSyncError('The Codex control endpoint sent an invalid WebSocket message.')
            fragments.extend(payload)
            fragmented = not final
            if not final:
                continue
            try:
                message = json.loads(fragments.decode('utf-8'))
                if not isinstance(message, dict):
                    raise ValueError
                return message
            except (UnicodeError, ValueError, RecursionError):
                raise AuthSyncError('The running Codex server returned invalid control data.') from None

    def request(self, identifier, method, params):
        self.send({'id': identifier, 'method': method, 'params': params})
        while True:
            message = self.receive()
            # Ignore notifications and unrelated requests. Never subscribe to,
            # answer approvals for, or otherwise act on an existing thread.
            if message.get('id') != identifier or 'method' in message:
                continue
            if 'error' in message:
                error = message['error']
                code = error.get('code') if isinstance(error, dict) else None
                raise AuthSyncError('The running Codex server could not verify or refresh its account.', code=code)
            result = message.get('result')
            if not isinstance(result, dict):
                raise AuthSyncError('The running Codex server returned invalid account data.')
            return result

    def close(self):
        try:
            self._frame(8, struct.pack('!H', 1000))
        except (OSError, AuthSyncError):
            pass
        self.socket.close()


def inspect_auth(home, *, verify=False, refresh=False, timeout=8):
    """Return only non-sensitive status from an already-running local daemon.

    A normal inspection does not force token rotation. Explicit login delivery
    may request refresh=True to update the daemon's managed authentication.
    verify=True also checks rate-limit access, without starting a model turn.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0 or timeout > 120:
        raise AuthSyncError('Codex authentication timeout must be between 0 and 120 seconds.')
    result = {'status': 'not-running', 'authenticated': False, 'account_type': None, 'verified': False}
    connection = None
    try:
        endpoint = _control_socket(home)
        if endpoint is None:
            return result
        connection = _WebSocket(*endpoint, timeout)
        connection.request(1, 'initialize', {'clientInfo': {'name': 'acf_auth_sync',
                           'title': 'ACF authentication sync', 'version': '1'}})
        connection.send({'method': 'initialized', 'params': {}})
        account = connection.request(2, 'account/read', {'refreshToken': bool(refresh)}).get('account')
        if account is not None and not isinstance(account, dict):
            raise AuthSyncError('The running Codex server returned invalid account data.')
        account_type = account.get('type') if isinstance(account, dict) else None
        if not isinstance(account_type, str) or account_type not in ACCOUNT_TYPES:
            account_type = None
        result.update(status='ready', authenticated=account_type is not None, account_type=account_type)
        if verify and result['authenticated']:
            connection.request(3, 'account/rateLimits/read', {})
            result['verified'] = True
        return result
    except AuthSyncError:
        raise
    except TimeoutError:
        raise AuthSyncError('Timed out contacting the running Codex server.') from None
    except (OSError, ValueError, struct.error):
        raise AuthSyncError('Could not contact the existing Codex control socket.') from None
    finally:
        if connection is not None:
            connection.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description='Inspect or refresh existing Codex daemons without restarting sessions.')
    parser.add_argument('home', choices=HOMES, nargs='?')
    parser.add_argument('--verify', action='store_true', help='Also verify account access without a model turn.')
    parser.add_argument('--refresh', action='store_true', help='Refresh managed authentication after an explicit login.')
    parser.add_argument('--timeout', type=float, default=None)
    args = parser.parse_args(argv)
    timeout = args.timeout if args.timeout is not None else 30 if args.refresh else 8
    try:
        results = [inspect_auth(home, verify=args.verify, refresh=args.refresh, timeout=timeout)
                   for home in ((args.home,) if args.home else HOMES)]
        if (args.verify or args.refresh) and any(result['status'] == 'ready' and not result['authenticated']
                                                for result in results):
            raise AuthSyncError('The running Codex server has no authenticated account.')
        print(json.dumps(results[0] if args.home else results))
    except AuthSyncError as exc:
        parser.exit(1, f'acf-auth: {exc}\n')


if __name__ == '__main__':
    main()
