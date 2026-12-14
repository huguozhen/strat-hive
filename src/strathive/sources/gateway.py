"""One account owner: service-owned SDK session, with same-user Unix RPC for CLI jobs.

With no service, the same account lock serializes bounded SDK workers. A locked
account without a reachable gateway is unavailable: never open a competing login.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import socket
import socketserver
import stat
import threading

from strathive.core.rules import LedgerError

OPERATIONS = frozenset({'quotes', 'close', 'calendar', 'fetch', 'check'})
MAX_MESSAGE = 8 * 1024 * 1024


def paths(connection):
    # Neither a password change nor a different broker endpoint permits a
    # competing login to the very same account.
    identity = str(connection.get('username', ''))
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:32]
    # Service and cron/CLI environments may have different TMPDIR values.
    directory = Path('/tmp') / f'strathive-galaxy-{os.getuid()}'
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise LedgerError('source_unavailable', '银河本机会话目录权限不安全。')
    return directory / f'{key}.lock', directory / f'{key}.sock'


def fingerprint(connection):
    return hashlib.sha256(json.dumps(connection, sort_keys=True).encode()).hexdigest()


@contextmanager
def ownership(connection):
    lock_path, _ = paths(connection)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'a+b') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            try:
                yield True
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def forward(connection, action, *, timeout, **arguments):
    _, endpoint = paths(connection)
    payload = dict(action=action, fingerprint=fingerprint(connection), timeout=timeout, arguments=arguments)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout + 1)
            client.connect(str(endpoint))
            client.sendall(json.dumps(payload).encode() + b'\n')
            with client.makefile('rb') as stream:
                line = stream.readline(MAX_MESSAGE + 1)
            if len(line) > MAX_MESSAGE:
                raise ValueError('oversize reply')
            reply = json.loads(line)
    except TimeoutError as exc:
        raise LedgerError('source_timeout', '银河共享会话查询超时。') from exc
    except (OSError, ValueError) as exc:
        raise LedgerError('source_busy', '银河账号正由其他进程使用，共享会话暂不可用；请稍后重试。') from exc
    if 'code' in reply:
        raise LedgerError(reply['code'], reply['error'])
    from strathive.data.models import SourceRows
    return SourceRows(reply['data'], reply['errors']) if reply.get('errors') else reply['data']


class Gateway:
    def __init__(self, connection, session):
        self.connection, self.session = connection, session
        self.server = self.thread = self.lease = None

    def start(self):
        if self.server is not None:
            return
        lease = ownership(self.connection)
        if not lease.__enter__():
            lease.__exit__(None, None, None)
            raise LedgerError('source_busy', '银河账号已被其他进程占用，请结束该操作后启动服务。')
        self.lease = lease
        _, endpoint = paths(self.connection)
        gateway = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.connection.settimeout(120)
                try:
                    line = self.rfile.readline(MAX_MESSAGE + 1)
                    if len(line) > MAX_MESSAGE:
                        raise ValueError('oversize request')
                    task = json.loads(line)
                    if task['fingerprint'] != fingerprint(gateway.connection):
                        raise LedgerError('source_configuration_changed', '银河连接配置已更改，请重启远程服务。')
                    action = task['action']
                    if action not in OPERATIONS:
                        raise ValueError('unknown operation')
                    data = gateway.session.request(action, timeout=min(115, max(1, float(task['timeout']))),
                                                   **task['arguments'])
                    reply = {'data': data}
                    if getattr(data, 'errors', []):
                        reply['errors'] = data.errors
                except LedgerError as exc:
                    reply = {'code': exc.code, 'error': str(exc)}
                except (ValueError, KeyError, TypeError):
                    reply = {'code': 'invalid_input', 'error': '无效的银河会话请求。'}
                except OSError:
                    return
                try:
                    self.wfile.write(json.dumps(reply).encode() + b'\n')
                except OSError:
                    pass

        class Server(socketserver.ThreadingUnixStreamServer):
            # Drain accepted CLI requests before releasing account ownership.
            daemon_threads = False

        try:
            endpoint.unlink(missing_ok=True)  # account ownership proves no live gateway owns this path
            self.server = Server(str(endpoint), Handler)
            endpoint.chmod(0o600)
            self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.1},
                                           daemon=True, name='galaxy-local-gateway')
            self.thread.start()
        except BaseException:
            if self.server is not None and (self.thread is None or not self.thread.is_alive()):
                self.server.server_close()
                self.server = None
            self.close()
            raise

    def quiesce(self):
        """Stop accepting CLI work and drain it while retaining account ownership."""
        if self.server is not None:
            server, self.server = self.server, None
            try:
                server.shutdown()
            finally:
                server.server_close()

    def close(self):
        self.quiesce()
        # Release account ownership only after the SDK child has actually exited.
        self.session.close()
        if self.lease is not None:
            _, endpoint = paths(self.connection)
            endpoint.unlink(missing_ok=True)
            self.lease.__exit__(None, None, None)
            self.lease = None
