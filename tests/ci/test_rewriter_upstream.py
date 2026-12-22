"""The postgrest-rewriter keeps its connections to PostgREST alive and still follows a recreated PostgREST.

The template checks run everywhere. The container tests run the rewriter image's base with the files
Dockerfile.rewriter copies, in front of a stub PostgREST (an nginx answering every request with its
hostname, logging each request's connection number); they skip, naming why, without a Docker daemon
or a local copy of the base image.
"""

import http.client
import json
import random
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = (ROOT / 'docker' / 'hivemind_nginx.conf.template').read_text()
_CONF = '/usr/local/openresty/nginx/conf'
_POSTGREST = 'hivemind-postgrest-server'
# More requests than the 28,232 ports of the default ip_local_port_range (32768-60999), all to
# one PostgREST address: one connection each would run out of ports within TIME_WAIT's 60 s.
_BURST = 30_000
_STUB_CONF = r"""
events {}
http {
    log_format connection '$connection $request_method';
    access_log /dev/stdout connection;
    server {
        listen 8080;
        location / { return 200 "$hostname $request_method\n"; }
    }
}
"""


def _block(text: str, header: str) -> str:
    """The body of the first `header { ... }` block of `text`."""
    start = text.index(header)
    depth = 0
    for index in range(text.index('{', start), len(text)):
        depth += {'{': 1, '}': -1}.get(text[index], 0)
        if depth == 0:
            return text[start : index + 1]
    raise ValueError(f'unbalanced block {header}')


def test_the_public_listener_has_an_explicit_backlog() -> None:
    listen = re.search(r'listen\s+0\.0\.0\.0:80\b([^;]*);', TEMPLATE)

    assert listen is not None
    backlog = re.search(r'backlog=(\d+)', listen.group(1))
    assert backlog is not None
    assert int(backlog.group(1)) >= 4096


def test_requests_go_to_a_keepalive_upstream_whose_peer_is_resolved_per_request() -> None:
    upstream = _block(TEMPLATE, 'upstream postgrest')
    location = _block(TEMPLATE, 'location /')

    assert re.search(r'proxy_pass\s+http://postgrest;', location)
    assert re.search(r'proxy_http_version\s+1\.1;', location)
    assert re.search(r'proxy_set_header\s+Connection\s+"";', location)
    # The keepalive module wraps only a balancer defined before it.
    assert upstream.index('balancer_by_lua_block') < upstream.index('keepalive ')
    keepalive = re.search(r'\bkeepalive\s+(\d+);', upstream)
    assert keepalive is not None
    assert int(keepalive.group(1)) > 0
    assert _POSTGREST not in upstream
    resolution = _block(location, 'access_by_lua_block')
    assert f'"{_POSTGREST}"' in resolution
    assert 'resty.dns.resolver' in resolution
    assert '${RESOLVER}' in resolution


def _docker(*args: str, check: bool = True) -> str:
    result = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=120)
    if check and result.returncode != 0:
        raise RuntimeError(f'docker {" ".join(args)}: {result.stderr.strip()}')
    return result.stdout.strip()


def _started_at(container: str) -> str:
    started: str = json.loads(_docker('inspect', container))[0]['State']['StartedAt']
    return started


def _base_image() -> str:
    dockerfile = (ROOT / 'Dockerfile.rewriter').read_text()
    base = re.search(r'^FROM\s+(\S+)', dockerfile, re.MULTILINE)
    if base is None:
        raise ValueError('Dockerfile.rewriter has no FROM line')
    return base.group(1)


@pytest.fixture(scope='module')
def image() -> str:
    if shutil.which('docker') is None:
        pytest.skip('no docker CLI')
    if subprocess.run(['docker', 'info'], capture_output=True, timeout=60).returncode != 0:
        pytest.skip('no reachable Docker daemon')
    base = _base_image()
    if subprocess.run(['docker', 'image', 'inspect', base], capture_output=True, timeout=60).returncode != 0:
        pytest.skip(f'the rewriter base image {base} is not present locally')
    return base


class _Stack:
    def __init__(self, image: str, tmp: Path) -> None:
        self.image = image
        self.tmp = tmp
        self.suffix = uuid.uuid4().hex[:8]
        self.network = f'rewriter-test-{self.suffix}'
        self.containers: list[str] = []
        self.prefix = self._create_network()
        self.rewriter = self._start_rewriter()
        self.port = int(_docker('port', self.rewriter, '80/tcp').splitlines()[0].rsplit(':', 1)[1])

    def _create_network(self) -> str:
        # Fixed addresses need a subnet of our own; another network may already hold the one drawn.
        for _ in range(20):
            prefix = f'10.{random.randint(128, 254)}.{random.randint(0, 254)}'
            created = subprocess.run(
                ['docker', 'network', 'create', '--subnet', f'{prefix}.0/24', self.network],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if created.returncode == 0:
                return prefix
        raise RuntimeError(f'no free subnet for {self.network}: {created.stderr.strip()}')

    def _create(self, name: str, *args: str) -> str:
        self.containers.append(name)
        _docker('create', '--name', name, '--network', self.network, *args)
        return name

    def _start_rewriter(self) -> str:
        name = self._create(f'rewriter-{self.suffix}', '-p', '127.0.0.1::80', self.image, '/entrypoint.sh')
        _docker('cp', str(ROOT / 'docker' / 'hivemind_nginx.conf.template'), f'{name}:{_CONF}/nginx.conf.template')
        _docker('cp', str(ROOT / 'rewrite_rules.conf'), f'{name}:{_CONF}/rewrite_rules.conf')
        _docker('cp', str(ROOT / 'docker' / 'rewriter_entrypoint.sh'), f'{name}:/entrypoint.sh')
        _docker('start', name)
        return name

    def start_postgrest(self, host: int) -> str:
        """A stub PostgREST at address .`host` of the network, under the name the rewriter resolves."""
        conf = self.tmp / 'stub.conf'
        conf.write_text(_STUB_CONF)
        name = self._create(
            f'postgrest-{host}-{self.suffix}',
            '--network-alias',
            _POSTGREST,
            '--ip',
            f'{self.prefix}.{host}',
            '--hostname',
            f'postgrest-{host}',
            self.image,
        )
        _docker('cp', str(conf), f'{name}:{_CONF}/nginx.conf')
        _docker('start', name)
        return name

    def remove(self, name: str) -> None:
        _docker('rm', '-f', name)
        self.containers.remove(name)

    def close(self) -> None:
        for name in self.containers:
            _docker('rm', '-f', name, check=False)
        _docker('network', 'rm', self.network, check=False)


@pytest.fixture
def stack(image: str, tmp_path: Path) -> Iterator[_Stack]:
    stack = _Stack(image, tmp_path)
    try:
        yield stack
    finally:
        stack.close()


def _get(connection: http.client.HTTPConnection, path: str) -> tuple[int, str]:
    connection.request('GET', path)
    response = connection.getresponse()
    return response.status, response.read().decode()


def _wait_for(port: int, expected: str, timeout: float) -> str:
    """The first answer from the rewriter on `port` that contains `expected`, within `timeout` seconds."""
    deadline = time.monotonic() + timeout
    body = ''
    while time.monotonic() < deadline:
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            status, body = _get(connection, '/rpc/home')
            if status == 200 and expected in body:
                return body
        except OSError, http.client.HTTPException:
            # Until the cached address expires, a request goes to the removed PostgREST.
            pass
        finally:
            connection.close()
        time.sleep(0.5)
    raise AssertionError(f'no answer containing {expected!r} within {timeout} s; last: {body!r}')


def test_a_burst_beyond_the_port_range_reuses_a_bounded_set_of_upstream_connections(stack: _Stack) -> None:
    postgrest = stack.start_postgrest(10)
    _wait_for(stack.port, 'postgrest-10', 30)

    statuses: dict[int, int] = {}
    connection = http.client.HTTPConnection('127.0.0.1', stack.port, timeout=30)
    try:
        for number in range(_BURST):
            try:
                status, _ = _get(connection, f'/rpc/home?n={number}')
            except ConnectionError, http.client.HTTPException:
                # nginx closes a client connection after keepalive_requests; open the next one.
                connection.close()
                status, _ = _get(connection, f'/rpc/home?n={number}')
            statuses[status] = statuses.get(status, 0) + 1
    finally:
        connection.close()

    assert statuses == {200: _BURST}
    lines = [line.split() for line in _docker('logs', postgrest).splitlines() if re.fullmatch(r'\d+ \w+', line)]
    # The rewriter's GET of a function reaches PostgREST as a POST.
    assert {method for _, method in lines} == {'POST'}
    assert len(lines) >= _BURST
    # One connection per request would be 30,000; a worker's pooled connection carries up to
    # keepalive_requests (1,000) requests.
    assert len({connection_number for connection_number, _ in lines}) <= 100
    assert 'Address not available' not in _docker('logs', stack.rewriter)


def test_a_postgrest_recreated_with_a_new_address_is_reached_without_restarting_the_rewriter(stack: _Stack) -> None:
    first = stack.start_postgrest(10)
    _wait_for(stack.port, 'postgrest-10', 30)
    started = _started_at(stack.rewriter)

    stack.remove(first)
    stack.start_postgrest(11)

    # The resolved address is kept 10 s; the idle connections to the old one are not reused.
    assert 'POST' in _wait_for(stack.port, 'postgrest-11', 40)
    assert _started_at(stack.rewriter) == started
