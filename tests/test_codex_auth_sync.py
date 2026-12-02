"""Bounded, read-only Codex auth inspection over a disposable Unix WebSocket."""
import base64
from contextlib import contextmanager
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / 'src/acf/runtime/codex_auth_sync.py'
spec = importlib.util.spec_from_file_location('acf_codex_auth_sync', SOURCE)
auth = importlib.util.module_from_spec(spec)
spec.loader.exec_module(auth)
GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
PRIVATE = 'sensitive-account-or-token-must-not-escape'


def read_exact(connection, size):
    result = bytearray()
    while len(result) < size:
        piece = connection.recv(size - len(result))
        if not piece:
            return None
        result.extend(piece)
    return bytes(result)


def read_message(connection, *, pong=False):
    header = read_exact(connection, 2)
    if header is None:
        return None
    first, second = header
    if not second & 0x80:
        raise AssertionError('Client WebSocket frames must be masked')
    size = second & 0x7f
    if size == 126:
        size = struct.unpack('!H', read_exact(connection, 2))[0]
    elif size == 127:
        size = struct.unpack('!Q', read_exact(connection, 8))[0]
    if size > 16384:
        raise AssertionError('Unexpectedly large client request')
    mask = read_exact(connection, 4)
    payload = read_exact(connection, size)
    if payload is None:
        return None
    payload = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
    if pong:
        if first != 0x8a:
            raise AssertionError('Expected a masked final pong frame')
        return payload
    if first & 0x0f == 8:
        return None
    if first != 0x81:
        raise AssertionError('Expected one complete JSON text frame')
    return json.loads(payload)


def send_message(connection, value):
    payload = json.dumps(value).encode()
    header = bytes((0x81, len(payload))) if len(payload) < 126 else b'\x81\x7e' + struct.pack('!H', len(payload))
    connection.sendall(header + payload)


@contextmanager
def server(home, *, account_type='chatgpt', fail=None, mode='normal'):
    path = home / '.codex/app-server-control/app-server-control.sock'
    path.parent.mkdir(parents=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(1)
    listener.settimeout(1)
    stopped = threading.Event()
    messages, errors = [], []

    def serve():
        try:
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(1)
                request = bytearray()
                while not request.endswith(b'\r\n\r\n'):
                    piece = connection.recv(1)
                    if not piece:
                        return
                    request.extend(piece)
                    if len(request) > 16384:
                        raise AssertionError('Unbounded client handshake')
                lines = request.decode('ascii').split('\r\n')
                headers = dict(line.split(':', 1) for line in lines[1:] if ':' in line)
                headers = {key.lower(): value.strip() for key, value in headers.items()}
                if headers.get('upgrade', '').lower() != 'websocket' or headers.get('sec-websocket-version') != '13':
                    raise AssertionError('Invalid client WebSocket upgrade')
                key = headers['sec-websocket-key']
                if len(base64.b64decode(key, validate=True)) != 16:
                    raise AssertionError('Client handshake key must contain 16 random bytes')
                if mode == 'handshake-timeout':
                    stopped.wait(1)
                    return
                if mode == 'oversized-handshake':
                    connection.sendall(b'HTTP/1.1 101 Switching Protocols\r\nX-Filler: ' + b'x' * 65536)
                    return
                accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
                if mode == 'invalid-handshake':
                    accept = 'invalid-' + PRIVATE
                connection.sendall(('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n'
                                    'Connection: Upgrade\r\nSec-WebSocket-Accept: ' + accept + '\r\n\r\n').encode())
                if mode == 'invalid-handshake':
                    return
                while not stopped.is_set():
                    message = read_message(connection)
                    if message is None:
                        return
                    messages.append(message)
                    method = message.get('method')
                    if 'id' not in message:
                        continue
                    if mode == 'response-timeout':
                        stopped.wait(1)
                        return
                    if mode == 'oversized-frame':
                        connection.sendall(b'\x81\x7f' + struct.pack('!Q', 1 << 40))
                        return
                    if mode == 'notification-flood':
                        for _ in range(257):
                            send_message(connection, {'method': 'fixture/notification', 'params': {}})
                        return
                    response = {'id': message['id']}
                    if method == fail:
                        response['error'] = {'code': -32603, 'message': PRIVATE, 'data': {'accessToken': PRIVATE}}
                    elif method == 'initialize':
                        response['result'] = {'userAgent': PRIVATE}
                    elif method == 'account/read':
                        response['result'] = {'account': {'type': account_type, 'email': PRIVATE, 'planType': PRIVATE}
                                              if account_type is not None else None, 'requiresOpenaiAuth': True}
                    elif method == 'account/rateLimits/read':
                        response['result'] = {'rateLimits': {'privateFixture': PRIVATE}}
                    else:
                        raise AssertionError('Unexpected RPC method: ' + str(method))
                    if mode == 'fragmented-ping' and method == 'account/read':
                        payload = json.dumps(response).encode()
                        first, remaining = payload[:40], payload[40:]
                        connection.sendall(b'\x01' + bytes((len(first),)) + first + b'\x89\x03hey')
                        header = b'\x80' + bytes((len(remaining),)) if len(remaining) < 126 else b'\x80\x7e' + struct.pack('!H', len(remaining))
                        connection.sendall(header + remaining)
                        messages.append({'pong': read_message(connection, pong=True).decode()})
                    else:
                        send_message(connection, response)
        except (BrokenPipeError, ConnectionResetError):
            pass  # Rejected oversized frames/handshakes may close immediately.
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    try:
        yield messages
    finally:
        stopped.set()
        listener.close()
        worker.join(2)
        if worker.is_alive():
            raise AssertionError('Fixture server failed to stop')
        if errors:
            raise errors[0]


class CodexAuthSyncTests(unittest.TestCase):
    def setUp(self):
        # Keep Unix socket paths within macOS's sockaddr_un limit.
        temporary = tempfile.TemporaryDirectory(prefix='acf-ws-', dir='/tmp')
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)

    def test_missing_socket_is_a_noop_without_creating_authentication_files(self):
        result = auth.inspect_auth(self.home)
        self.assertEqual(result, {'status': 'not-running', 'authenticated': False,
                                  'account_type': None, 'verified': False})
        self.assertEqual(list(self.home.iterdir()), [])

    def test_codex_final_socket_symlink_uses_only_a_private_owned_target(self):
        target_home = (self.home / 'daemon').resolve()
        target = target_home / auth.SOCKET_SUFFIX
        endpoint = self.home / auth.SOCKET_SUFFIX
        endpoint.parent.mkdir(parents=True)
        with server(target_home):
            target.parent.chmod(0o700)
            endpoint.symlink_to(target)
            result = auth.inspect_auth(self.home)
            self.assertTrue(result['authenticated'])
            self.assertEqual(result['account_type'], 'chatgpt')
            target.parent.chmod(0o755)
            with self.assertRaises(auth.AuthSyncError):
                auth.inspect_auth(self.home)

    def test_read_only_handshake_and_masked_requests_return_only_safe_fields(self):
        with server(self.home) as messages:
            result = auth.inspect_auth(self.home)
        self.assertEqual(result, {'status': 'ready', 'authenticated': True,
                                  'account_type': 'chatgpt', 'verified': False})
        self.assertEqual([message['method'] for message in messages], ['initialize', 'initialized', 'account/read'])
        self.assertEqual(messages[-1].get('params'), {'refreshToken': False})
        self.assertNotIn('id', messages[1])
        self.assertNotIn(PRIVATE, json.dumps(result))

    def test_optional_verification_reads_rate_limits_without_refreshing_tokens(self):
        with server(self.home) as messages:
            result = auth.inspect_auth(self.home, verify=True)
        self.assertIs(result['verified'], True)
        self.assertEqual([message['method'] for message in messages],
                         ['initialize', 'initialized', 'account/read', 'account/rateLimits/read'])
        self.assertEqual(messages[2].get('params'), {'refreshToken': False})
        self.assertNotIn(PRIVATE, json.dumps(result))

    def test_refresh_requires_explicit_request(self):
        with server(self.home) as messages:
            result = auth.inspect_auth(self.home, refresh=True)
        self.assertIs(result['authenticated'], True)
        self.assertEqual(messages[-1].get('params'), {'refreshToken': True})

    def test_unknown_account_type_is_not_exposed_or_considered_authenticated(self):
        with server(self.home, account_type=PRIVATE):
            result = auth.inspect_auth(self.home, verify=True)
        self.assertEqual(result, {'status': 'ready', 'authenticated': False,
                                  'account_type': None, 'verified': False})

    def test_signed_out_account_does_not_request_rate_limits(self):
        with server(self.home, account_type=None) as messages:
            result = auth.inspect_auth(self.home, verify=True)
        self.assertIs(result['authenticated'], False)
        self.assertIs(result['verified'], False)
        self.assertEqual(messages[-1]['method'], 'account/read')

    def test_remote_account_and_verification_errors_are_sanitized(self):
        for method in ('account/read', 'account/rateLimits/read'):
            with self.subTest(method=method), tempfile.TemporaryDirectory(prefix='acf-ws-', dir='/tmp') as directory:
                with server(Path(directory), fail=method):
                    with self.assertRaises(auth.AuthSyncError) as raised:
                        auth.inspect_auth(Path(directory), verify=True)
                self.assertNotIn(PRIVATE, str(raised.exception))
                self.assertNotIn(PRIVATE, repr(raised.exception))

    def test_invalid_handshake_and_oversized_messages_are_rejected_without_sensitive_data(self):
        for mode in ('invalid-handshake', 'oversized-handshake', 'oversized-frame'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix='acf-ws-', dir='/tmp') as directory:
                started = time.monotonic()
                with server(Path(directory), mode=mode):
                    with self.assertRaises(auth.AuthSyncError) as raised:
                        auth.inspect_auth(Path(directory), timeout=.3)
                self.assertNotIn(PRIVATE, str(raised.exception))
                self.assertLess(time.monotonic() - started, 1)

    def test_handshake_and_response_timeouts_are_bounded(self):
        for mode in ('handshake-timeout', 'response-timeout'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix='acf-ws-', dir='/tmp') as directory:
                started = time.monotonic()
                with server(Path(directory), mode=mode):
                    with self.assertRaises(auth.AuthSyncError):
                        auth.inspect_auth(Path(directory), timeout=.05)
                self.assertLess(time.monotonic() - started, .7)

    def test_fragmented_response_with_interleaved_ping_is_reassembled_and_answered(self):
        with server(self.home, mode='fragmented-ping') as messages:
            result = auth.inspect_auth(self.home)
        self.assertIs(result['authenticated'], True)
        self.assertEqual(messages[-1], {'pong': 'hey'})
        self.assertNotIn(PRIVATE, json.dumps(result))

    def test_notification_flood_cannot_keep_inspector_running(self):
        started = time.monotonic()
        with server(self.home, mode='notification-flood'):
            with self.assertRaisesRegex(auth.AuthSyncError, 'message limit'):
                auth.inspect_auth(self.home, timeout=.5)
        self.assertLess(time.monotonic() - started, 1)

    def test_cli_restricts_homes_without_contacting_unknown_socket(self):
        with patch.object(auth, 'inspect_auth') as inspect, patch('sys.stderr', new_callable=io.StringIO), \
                self.assertRaises(SystemExit) as raised:
            auth.main([str(self.home)])
        self.assertEqual(raised.exception.code, 2)
        inspect.assert_not_called()

    def test_cli_refresh_uses_longer_timeout_only_when_explicit(self):
        safe = {'status': 'ready', 'authenticated': True, 'account_type': 'chatgpt', 'verified': False}
        with patch.object(auth, 'inspect_auth', return_value=safe) as inspect, \
                patch('sys.stdout', new_callable=io.StringIO) as output:
            auth.main(['/root', '--refresh'])
        inspect.assert_called_once_with('/root', verify=False, refresh=True, timeout=30)
        self.assertEqual(json.loads(output.getvalue()), safe)
        with patch.object(auth, 'inspect_auth', return_value=safe) as inspect, \
                patch('sys.stdout', new_callable=io.StringIO):
            auth.main([])
        self.assertEqual([call.args for call in inspect.call_args_list], [('/root',), ('/home/agent',)])
        self.assertTrue(all(call.kwargs == {'verify': False, 'refresh': False, 'timeout': 8}
                            for call in inspect.call_args_list))


if __name__ == '__main__':
    unittest.main()
