"""Opt-in Chromium proxy verification in an isolated, network-less container.

Uses an existing acf:local image. No credentials, model calls, or user containers.
ACF_INTEGRATION=1 PYTHONPATH=src python3 -m unittest discover -s tests \
    -p test_browser_proxy_integration.py -v
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
import uuid


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = r'''
import base64
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import re
import select
import signal
import socket
import ssl
import subprocess
import threading
import time
import sys
from urllib.parse import urlsplit

sys.path.insert(0, '/opt/acf')
import install_browser_policy as policy
import supervisor

origin_requests = []
proxy_requests = []
connect_requests = []
browser_errors = {}
marker = 'acf-browser-proxy-proof-success'
websocket_complete = {'ws': threading.Event(), 'wss': threading.Event()}

class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

class Origin(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        origin_requests.append(self.path)
        if self.headers.get('Upgrade', '').lower() == 'websocket':
            key = self.headers['Sec-WebSocket-Key'] + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
            self.send_response(101)
            self.send_header('Upgrade', 'websocket')
            self.send_header('Connection', 'Upgrade')
            self.send_header('Sec-WebSocket-Accept', base64.b64encode(hashlib.sha1(key.encode()).digest()).decode())
            self.end_headers()
            self.wfile.write(bytes((0x81, len(marker))) + marker.encode())
            self.wfile.flush()
            self.close_connection = True
            return
        if self.path.startswith('/ws-ack/'):
            websocket_complete[self.path.rsplit('/', 1)[1]].set()
        if self.path.startswith('/ws-page/'):
            scheme = self.path.rsplit('/', 1)[1]
            target_port = tls_port if scheme == 'wss' else port
            body = (f'<html><body>waiting<script>const ws = new WebSocket("{scheme}://acf-proxy.invalid:{target_port}/ws-socket/{scheme}");'
                    f'ws.onmessage = e => {{ document.body.textContent = e.data; fetch("/ws-ack/{scheme}"); }};</script>').encode()
            ending = b'</body></html>'
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Content-Length', str(len(body) + len(ending)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            # Keep document load pending until the browser acknowledges receipt.
            # This avoids timing-dependent DOM snapshots of asynchronous sockets.
            websocket_complete[scheme].wait(10)
            self.wfile.write(ending)
            return
        body = ('<html><body>' + marker + '</body></html>').encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

origin = Server(('127.0.0.1', 0), Origin)
port = origin.server_address[1]
certificate = Path('/tmp/acf-proxy-fixture.crt')
private_key = Path('/tmp/acf-proxy-fixture.key')
subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                '-keyout', str(private_key), '-out', str(certificate), '-days', '1',
                '-subj', '/CN=acf-proxy.invalid', '-addext',
                'subjectAltName=DNS:acf-proxy.invalid,DNS:localhost,IP:127.0.0.1'],
               check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
database = Path('/root/.pki/nssdb')
if not database.exists():
    database = Path('/root/.local/share/pki/nssdb')
database.mkdir(parents=True, exist_ok=True)
if not (database / 'cert9.db').exists():
    subprocess.run(['certutil', '-N', '--empty-password', '-d', 'sql:' + str(database)], check=True)
subprocess.run(['certutil', '-A', '-d', 'sql:' + str(database), '-t', 'C,,',
                '-n', 'ACF synthetic proxy fixture', '-i', str(certificate)], check=True)
tls_origin = Server(('127.0.0.1', 0), Origin)
tls_port = tls_origin.server_address[1]
tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
tls.load_cert_chain(certificate, private_key)
tls_origin.socket = tls.wrap_socket(tls_origin.socket, server_side=True)

class Proxy(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/ca.crt':
            body = certificate.read_bytes()
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        target = urlsplit(self.path)
        if target.scheme != 'http' or target.port != port:
            self.send_error(502)
            return
        proxy_requests.append(self.path)
        upstream = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            upstream.request('GET', target.path)
            response = upstream.getresponse()
            self.send_response(response.status)
            self.send_header('Content-Type', 'text/html')
            if response.getheader('Content-Length'):
                self.send_header('Content-Length', response.getheader('Content-Length'))
            self.end_headers()
            while chunk := response.read1(65536):
                self.wfile.write(chunk)
                self.wfile.flush()
        finally:
            upstream.close()

    def do_CONNECT(self):
        target = urlsplit('//' + self.path)
        if target.port not in (port, tls_port):
            self.send_error(502)
            return
        connect_requests.append(self.path)
        with socket.create_connection(('127.0.0.1', target.port), timeout=5) as upstream:
            self.send_response(200, 'Connection Established')
            self.end_headers()
            while True:
                readable, _, _ = select.select([upstream, self.connection], [], [], 10)
                if not readable:
                    return
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    (self.connection if source is upstream else upstream).sendall(data)

    def log_message(self, *args):
        pass

proxy = Server(('127.0.0.1', 8080), Proxy)
for server in (origin, tls_origin, proxy):
    threading.Thread(target=server.serve_forever, daemon=True).start()

def browse(url, name, *, direct=False):
    command = ['/usr/bin/chromium', '--headless=new', '--no-sandbox',
               '--disable-dev-shm-usage', '--no-first-run',
               '--disable-background-networking', '--disable-component-update',
               '--disable-sync', '--no-default-browser-check',
               '--user-data-dir=/tmp/acf-proxy-profiles/' + name,
               # Managed policy must override this deliberate conflicting flag.
               *(['--proxy-server=http://127.0.0.1:8080'] if direct else ['--no-proxy-server']),
               '--dump-dom', url]
    process = subprocess.Popen(command, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True,
                               start_new_session=True)
    try:
        output, errors = process.communicate(timeout=25)
        browser_errors[name] = errors[-3000:]
        if process.returncode:
            raise AssertionError('Chromium exited: ' + str(process.returncode)
                                 + '\n' + errors[-3000:])
        return output
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=5)

CDP_NAVIGATE = r"""
const url = process.argv[1];
const tabs = await (await fetch(`http://127.0.0.1:${process.argv[2]}/json/list`)).json();
const tab = tabs.find(item => item.type === 'page');
if (!tab) throw new Error('No restored browser page');
const ws = new WebSocket(tab.webSocketDebuggerUrl);
await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = reject; });
let next = 0;
const replies = new Map();
let loaded;
ws.onmessage = ({data}) => {
  const message = JSON.parse(data);
  if (message.id) {
    const {resolve, reject} = replies.get(message.id);
    replies.delete(message.id);
    message.error ? reject(new Error(JSON.stringify(message.error))) : resolve(message.result);
  } else if (message.method === 'Page.loadEventFired' && loaded) loaded();
};
function send(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++next;
    replies.set(id, {resolve, reject});
    ws.send(JSON.stringify({id, method, params}));
  });
}
await send('Page.enable');
const finished = new Promise(resolve => loaded = resolve);
await send('Page.navigate', {url});
await finished;
const result = await send('Runtime.evaluate', {expression: 'document.body.textContent', returnByValue: true});
console.log(result.result.value);
ws.close();
"""

def live_pid(debug_port=9333):
    matches = []
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit():
            continue
        try:
            args = (entry / 'cmdline').read_bytes().split(b'\0')
        except (FileNotFoundError, ProcessLookupError):
            continue
        if args and b'chromium' in args[0] and f'--remote-debugging-port={debug_port}'.encode() in args and not any(arg.startswith(b'--type=') for arg in args):
            matches.append(int(entry.name))
    assert len(matches) <= 1, ('Old browser survived transition', matches)
    return matches[0] if matches else None


def live_browse(url, debug_port=9333):
    deadline = time.monotonic() + 20
    errors = ''
    while time.monotonic() < deadline:
        result = subprocess.run(['node', '--input-type=module', '-e', CDP_NAVIGATE, url, str(debug_port)],
                                capture_output=True, text=True, timeout=15)
        if result.returncode == 0:
            assert marker in result.stdout, ('Live browser failed to reach origin', result.stdout)
            return
        errors = result.stderr[-2500:]
        time.sleep(.1)
    raise AssertionError('Live browser did not become ready: ' + errors)


def live_transitions():
    supervisor.LOG.mkdir(parents=True, exist_ok=True)
    managed = {'caido': supervisor.Service('caido', ['/bin/sleep', '300'])}
    supervisor.RUN.mkdir(parents=True, exist_ok=True)
    supervisor.write_snapshot(managed)
    stop_control = threading.Event()
    control_errors = []

    def service_loop():
        try:
            while not stop_control.is_set():
                replies = supervisor.read_requests(managed)
                for service in managed.values():
                    if service.enabled and service.process is None:
                        service.start()
                supervisor.write_snapshot(managed, replies)
                stop_control.wait(.02)
        except BaseException as exc:
            control_errors.append(repr(exc))

    controller = threading.Thread(target=service_loop, daemon=True)
    controller.start()
    process = subprocess.Popen(['/usr/bin/chromium', '--headless=new', '--no-sandbox',
                                '--disable-dev-shm-usage', '--no-first-run',
                                '--disable-background-networking', '--disable-component-update',
                                '--disable-sync', '--no-default-browser-check',
                                '--user-data-dir=/tmp/acf-live-proxy-profile',
                                '--remote-debugging-port=9333', '--no-proxy-server', 'about:blank'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
    agent = subprocess.Popen(['/usr/bin/chromium', '--headless=new', '--no-sandbox',
                              '--disable-dev-shm-usage', '--no-first-run',
                              '--disable-background-networking', '--disable-component-update',
                              '--disable-sync', '--no-default-browser-check',
                              '--user-data-dir=/tmp/acf-live-agent-profile',
                              '--remote-debugging-port=9334', 'about:blank'],
                             user=1000, group=1000, extra_groups=[1000],
                             env={**os.environ, 'HOME': '/home/agent'},
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    pids = {'root': [], 'agent': []}
    try:
        for index, enabled in enumerate((True, False, True)):
            if index:
                result = subprocess.run(['/usr/bin/python3', '/opt/acf/bin/acf-services',
                                         'start' if enabled else 'stop', 'caido'],
                                        capture_output=True, text=True, timeout=40)
                assert result.returncode == 0, ('Live service control failed', result.stderr, control_errors)
                state = json.loads((supervisor.RUN / 'status.json').read_text())
                assert state['caido_enabled'] is enabled, 'Acknowledgement preceded the mode update'
            for user, debug_port in (('root', 9333), ('agent', 9334)):
                previous = len(proxy_requests)
                url = f'http://localhost:{port}/live-mode-{user}-{index}'
                live_browse(url, debug_port)
                pid = live_pid(debug_port)
                assert pid, 'Live browser main process disappeared'
                if pids[user]:
                    assert pid != pids[user][-1], 'Switch retained a browser with old network connections'
                pids[user].append(pid)
                assert (url in proxy_requests[previous:]) is enabled, ('Wrong live route', user, enabled, proxy_requests[previous:])
        return pids
    finally:
        stop_control.set()
        controller.join(timeout=15)
        assert not controller.is_alive(), 'Fixture control loop did not stop'
        assert not control_errors, control_errors
        managed['caido'].stop()
        for debug_port in (9333, 9334):
            pid = live_pid(debug_port)
            if pid:
                os.kill(pid, signal.SIGTERM)
                deadline = time.monotonic() + 10
                while live_pid(debug_port) and time.monotonic() < deadline:
                    time.sleep(.05)
                assert live_pid(debug_port) is None, 'Relaunched test browser did not stop'
        for child in (process, agent):
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=5)


proxy_stopped = False
try:
    # Off must be an explicit direct policy, overriding launch flags and removing
    # wrapper DNS restrictions left by the previous proxied mode.
    policy.install(enabled=False)
    with Path('/etc/hosts').open('a') as hosts:
        hosts.write('\n127.0.0.1 acf-proxy.invalid\n')
    direct_urls = [f'{scheme}://localhost:{destination}/direct-{scheme}'
                   for scheme, destination in (('http', port), ('https', tls_port))]
    for index, url in enumerate(direct_urls):
        assert marker in browse(url, 'direct-' + str(index), direct=True)
    for scheme in ('ws', 'wss'):
        assert marker in browse(f'http://localhost:{port}/ws-page/{scheme}', 'direct-' + scheme, direct=True)
        assert websocket_complete[scheme].is_set(), 'Direct WebSocket did not complete.'
        websocket_complete[scheme].clear()
    assert not proxy_requests and not connect_requests, 'Off browser traffic reached the proxy.'
    policy.install(enabled=True)

    urls = [f'http://{host}:{port}/acf-proxy-proof/{index}'
            for index, host in enumerate(('localhost', '127.0.0.1', 'acf-proxy.invalid'))]
    for index, url in enumerate(urls):
        output = browse(url, 'proxied-' + str(index))
        assert marker in output, ('Origin response did not reach Chromium through the proxy: '
                                  + str(re.findall(r'ERR_[A-Z_]+', output))
                                  + '; received=' + repr(proxy_requests)
                                  + '; DOM=' + output[:600]
                                  + '; errors=' + browser_errors['proxied-' + str(index)])
        assert url in proxy_requests, 'Chromium bypassed Caido for ' + url
    for index in range(len(urls)):
        assert origin_requests.count('/acf-proxy-proof/' + str(index)) == 1

    https_authority = f'acf-proxy.invalid:{tls_port}'
    assert marker in browse(f'https://{https_authority}/https-proof', 'https')
    assert https_authority in connect_requests, 'HTTPS bypassed the configured proxy.'
    for scheme in ('ws', 'wss'):
        previous_connects = len(connect_requests)
        assert marker in browse(f'http://localhost:{port}/ws-page/{scheme}', scheme)
        assert '/ws-socket/' + scheme in origin_requests
        assert websocket_complete[scheme].is_set(), 'Browser did not receive the WebSocket message.'
        authority = f'acf-proxy.invalid:{tls_port if scheme == "wss" else port}'
        assert authority in connect_requests[previous_connects:], scheme + ' bypassed the proxy.'

    live_pids = live_transitions()

    proxy.shutdown()
    proxy.server_close()
    proxy_stopped = True
    # Prove the origin is still reachable before checking proxy failure behavior.
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    connection.request('GET', '/direct-origin-reachability')
    assert connection.getresponse().status == 200
    connection.close()
    before = list(origin_requests)
    for scheme, destination in (('http', port), ('https', tls_port)):
        output = browse(f'{scheme}://127.0.0.1:{destination}/must-not-bypass', 'proxy-down-' + scheme)
        assert marker not in output, 'Chromium fell back to a direct origin connection.'
        assert origin_requests == before, 'Origin received traffic while the proxy was stopped.'
    print(json.dumps({'proxied_urls': urls, 'recorded_proxy_requests': proxy_requests,
                      'https_connect': True, 'websocket_messages_received': ['ws', 'wss'],
                      'conflicting_proxy_flag_overridden': True, 'direct_urls': direct_urls,
                      'off_never_proxied': True, 'live_transition_pids': live_pids,
                      'direct_origin_reachable': True, 'fail_closed': True}))
finally:
    if not proxy_stopped:
        proxy.shutdown()
        proxy.server_close()
    origin.shutdown()
    origin.server_close()
    tls_origin.shutdown()
    tls_origin.server_close()
'''


@unittest.skipUnless(os.environ.get('ACF_INTEGRATION') == '1',
                     'set ACF_INTEGRATION=1 for real Docker browser proxy tests')
class BrowserProxyIntegrationTests(unittest.TestCase):
    def test_manual_chromium_switches_live_between_direct_and_fail_closed_proxy(self):
        if not shutil.which('docker'):
            self.skipTest('Docker is required for this integration test.')
        name = 'acf-browser-proxy-test-' + uuid.uuid4().hex[:12]
        container = None

        def docker(*arguments, input=None, timeout=30):
            result = subprocess.run(['docker', *arguments], input=input, text=True,
                                    capture_output=True, timeout=timeout)
            self.assertEqual(result.returncode, 0,
                             'Docker command failed:\n' + result.stderr[-6000:])
            return result

        try:
            container = docker('run', '--detach', '--pull', 'never', '--network', 'none',
                               '--label', 'acf.test=browser-proxy', '--name', name,
                               '--entrypoint', '/bin/sleep', 'acf:local', '300').stdout.strip()
            self.assertRegex(container, r'^[0-9a-f]{64}$')
            docker('cp', str(ROOT / 'src/acf/runtime') + '/.', container + ':/opt/acf/')
            docker('exec', container, '/usr/bin/python3', '/opt/acf/install_browser_policy.py')
            result = docker('exec', '-i', container, '/usr/bin/python3', '-B', '-',
                            input=FIXTURE, timeout=180)
            evidence = json.loads(result.stdout)
            self.assertTrue(evidence['conflicting_proxy_flag_overridden'])
            self.assertTrue(evidence['direct_origin_reachable'])
            self.assertTrue(evidence['off_never_proxied'])
            self.assertEqual(len(evidence['direct_urls']), 2)
            for user in ('root', 'agent'):
                self.assertEqual(len(set(evidence['live_transition_pids'][user])), 3)
            self.assertTrue(evidence['fail_closed'])
            self.assertTrue(evidence['https_connect'])
            self.assertEqual(evidence['websocket_messages_received'], ['ws', 'wss'])
            self.assertEqual([url for url in evidence['recorded_proxy_requests']
                              if '/acf-proxy-proof/' in url], evidence['proxied_urls'])
        finally:
            if container:
                docker('rm', '--force', container)


if __name__ == '__main__':
    unittest.main()
