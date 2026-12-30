"""Tests for the loopback RTSP redirect broker (app.rtsp_broker).

A fake upstream RTSP server speaks just enough RTSP to answer one
request with a canned response; a raw socket plays the role of
ffmpeg/ffprobe on the broker side. No ffmpeg binary or real camera is
needed.
"""
from __future__ import annotations

import socket
import threading
import time
from contextlib import suppress

import pytest

from app.rtsp_broker import (
    RtspBroker,
    RtspBrokerError,
    camera_input_url,
    start_camera_broker,
)

_DESCRIBE = b'DESCRIBE rtsp://127.0.0.1/stream RTSP/1.0\r\nCSeq: 1\r\n\r\n'


class FakeRtspServer:
    """One-shot upstream: reads one request, sends the canned reply (a tuple
    of parts arrives in separate reads)."""

    def __init__(self, reply: bytes | tuple[bytes, ...]) -> None:
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(('127.0.0.1', 0))
        self._listener.listen(5)
        self._listener.settimeout(0.5)
        self.port = int(self._listener.getsockname()[1])
        # Replies may embed b'{port}' for same-authority redirect targets.
        parts = (reply,) if isinstance(reply, bytes) else reply
        self._parts = [part.replace(b'{port}', str(self.port).encode()) for part in parts]
        self._closed = False
        self.requests: list[bytes] = []
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._closed:
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                data = b''
                while b'\r\n\r\n' not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                self.requests.append(data)
                for index, part in enumerate(self._parts):
                    if index:
                        time.sleep(0.1)
                    with suppress(OSError):  # the broker hung up
                        conn.sendall(part)

    def close(self) -> None:
        self._closed = True
        try:
            self._listener.close()
        except OSError:
            pass


def _exchange(broker_url: str, request: bytes = _DESCRIBE) -> bytes:
    """Send one request through the broker and read until it closes."""
    from urllib.parse import urlsplit

    parsed = urlsplit(broker_url)
    with socket.create_connection(('127.0.0.1', parsed.port), timeout=5) as sock:
        sock.settimeout(5)
        sock.sendall(request)
        received = b''
        try:
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                received += chunk
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            # A dropped connection may surface as a reset (e.g. Windows)
            # rather than a clean EOF; either way no (more) data arrived.
            pass
    return received


@pytest.fixture
def upstream_factory():
    servers: list[FakeRtspServer] = []

    def make(reply: bytes | tuple[bytes, ...]) -> FakeRtspServer:
        server = FakeRtspServer(reply)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


def test_broker_forwards_normal_response_and_interleaved_packets(upstream_factory):
    body = b'v=0\r\nm=video 0 RTP/AVP 96\r\n'
    reply = (
        b'RTSP/1.0 200 OK\r\n'
        b'CSeq: 1\r\n'
        b'Content-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body
    )
    interleaved = b'$' + bytes([0]) + (4).to_bytes(2, 'big') + b'abcd'
    upstream = upstream_factory(reply + interleaved)
    with RtspBroker(f'rtsp://127.0.0.1:{upstream.port}/stream') as broker:
        assert broker.url.startswith('rtsp://127.0.0.1:')
        assert broker.url.endswith('/stream')
        assert _exchange(broker.url) == reply + interleaved
    assert upstream.requests, 'broker never connected upstream'


def test_broker_blocks_redirect_to_different_host(upstream_factory):
    upstream = upstream_factory(
        b'RTSP/1.0 302 Found\r\nCSeq: 1\r\n'
        b'Location: rtsp://169.254.9.9:554/evil\r\n'
        b'Content-Length: 0\r\n\r\n'
    )
    with RtspBroker(f'rtsp://127.0.0.1:{upstream.port}/stream') as broker:
        # The redirect response itself must not reach the client: the
        # broker drops the connection so ffmpeg fails instead of
        # following the redirect to an internal host.
        assert _exchange(broker.url) == b''


def test_broker_blocks_redirect_to_different_port(upstream_factory):
    upstream = upstream_factory(
        b'RTSP/1.0 302 Found\r\nCSeq: 1\r\n'
        b'Location: rtsp://127.0.0.1:8554/stream\r\n'
        b'Content-Length: 0\r\n\r\n'
    )
    with RtspBroker(f'rtsp://127.0.0.1:{upstream.port}/stream') as broker:
        assert _exchange(broker.url) == b''


def test_broker_blocks_redirect_to_different_scheme(upstream_factory):
    upstream = upstream_factory(
        b'RTSP/1.0 302 Found\r\nCSeq: 1\r\n'
        b'Location: http://127.0.0.1/stream\r\n'
        b'Content-Length: 0\r\n\r\n'
    )
    with RtspBroker(f'rtsp://127.0.0.1:{upstream.port}/stream') as broker:
        assert _exchange(broker.url) == b''


def test_broker_blocks_redirect_with_unparseable_location(upstream_factory):
    # An invalid port or malformed IPv6 literal makes urlsplit/.port raise
    # ValueError; the broker must drop the connection, not leak an
    # unhandled exception from the handler thread.
    for location in (b'rtsp://127.0.0.1:notaport/stream', b'rtsp://[::1/stream'):
        upstream = upstream_factory(
            b'RTSP/1.0 302 Found\r\nCSeq: 1\r\n'
            b'Location: ' + location + b'\r\n'
            b'Content-Length: 0\r\n\r\n'
        )
        with RtspBroker(f'rtsp://127.0.0.1:{upstream.port}/stream') as broker:
            assert _exchange(broker.url) == b''


def test_broker_rewrites_same_authority_redirect_to_itself(upstream_factory):
    upstream = upstream_factory(
        b'RTSP/1.0 302 Found\r\nCSeq: 1\r\n'
        b'Location: rtsp://127.0.0.1:{port}/live.sdp\r\n'
        b'Content-Length: 0\r\n\r\n'
    )
    with RtspBroker(f'rtsp://127.0.0.1:{upstream.port}/stream') as broker:
        received = _exchange(broker.url)
        from urllib.parse import urlsplit

        broker_port = urlsplit(broker.url).port
        assert b'302' in received
        # The client must reconnect to the broker, not the camera host.
        assert (f'Location: rtsp://127.0.0.1:{broker_port}/live.sdp').encode() in received


def test_broker_forwards_relative_redirect_unchanged(upstream_factory):
    upstream = upstream_factory(
        b'RTSP/1.0 302 Found\r\nCSeq: 1\r\n'
        b'Location: /live.sdp\r\n'
        b'Content-Length: 0\r\n\r\n'
    )
    with RtspBroker(f'rtsp://127.0.0.1:{upstream.port}/stream') as broker:
        received = _exchange(broker.url)
        assert b'Location: /live.sdp' in received


def test_camera_input_url_brokers_rtsp_and_passes_http_through(upstream_factory):
    upstream = upstream_factory(b'RTSP/1.0 200 OK\r\nCSeq: 1\r\nContent-Length: 0\r\n\r\n')
    with camera_input_url(f'rtsp://user:secret@127.0.0.1:{upstream.port}/stream') as url:
        assert url.startswith('rtsp://user:secret@127.0.0.1:')
        assert url.endswith('/stream')
        assert _exchange(url) != b''
    with camera_input_url('http://camera.invalid/mjpeg') as url:
        assert url == 'http://camera.invalid/mjpeg'


def test_broker_fails_closed_when_upstream_unresolvable():
    broker = start_camera_broker('rtsp://nonexistent.invalid:554/stream')
    assert broker is not None
    try:
        with broker:
            assert _exchange(broker.url) == b''
    finally:
        broker.close()


def test_broker_rejects_non_rtsp_url():
    with pytest.raises(RtspBrokerError):
        RtspBroker('file:///etc/passwd')


def test_broker_reresolves_per_connection_and_falls_back_on_dns_failure(monkeypatch):
    """A DHCP address change is picked up on reconnect, but a transient DNS
    failure must not break a reconnect that last-known-good addresses can
    still serve."""
    import socket as socket_module

    broker = RtspBroker('rtsp://camera.invalid:554/stream')
    try:
        calls = []

        def fake_getaddrinfo(host, port, *_args, **_kwargs):
            calls.append(1)
            if len(calls) == 1:
                return [(socket_module.AF_INET, socket_module.SOCK_STREAM, 0, '', ('192.0.2.10', port))]
            if len(calls) == 2:
                return [(socket_module.AF_INET, socket_module.SOCK_STREAM, 0, '', ('192.0.2.20', port))]
            raise OSError('temporary DNS failure')

        monkeypatch.setattr(socket_module, 'getaddrinfo', fake_getaddrinfo)
        first = broker._ensure_resolved()
        second = broker._ensure_resolved()
        fallback = broker._ensure_resolved()
        assert first[0][1][0] == '192.0.2.10'
        assert second[0][1][0] == '192.0.2.20'
        assert fallback == second
    finally:
        broker.close()


def test_client_disconnect_mid_stream_is_not_logged_as_failure(caplog):
    """FFmpeg closing its side while the camera still streams is normal."""
    import logging
    import time

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    port = int(listener.getsockname()[1])
    stop = threading.Event()

    def stream_forever() -> None:
        conn, _ = listener.accept()
        with conn:
            frame = b'$\x00' + (1000).to_bytes(2, 'big') + b'\x00' * 1000
            while not stop.is_set():
                try:
                    conn.sendall(frame)
                except OSError:
                    return

    threading.Thread(target=stream_forever, daemon=True).start()
    broker = RtspBroker(f'rtsp://127.0.0.1:{port}/stream').start()
    try:
        with caplog.at_level(logging.WARNING, logger='daygle.ai.rtsp_broker'):
            from urllib.parse import urlsplit
            client = socket.create_connection(('127.0.0.1', urlsplit(broker.url).port), timeout=5)
            client.recv(4096)
            client.close()
            time.sleep(0.5)
        assert not [r for r in caplog.records if 'failed' in r.getMessage()]
        assert broker.last_error is None
    finally:
        stop.set()
        broker.close()
        listener.close()


def test_upstream_connect_failure_is_recorded():
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(('127.0.0.1', 0))
    port = int(listener.getsockname()[1])
    # Bound but never listening, so connections are refused. Closing it instead
    # would let another test take the port and answer.
    broker = RtspBroker(f'rtsp://127.0.0.1:{port}/stream').start()
    try:
        _exchange(broker.url)
        assert broker.last_error and 'Cannot connect to camera' in broker.last_error
    finally:
        broker.close()
        listener.close()


_EVIL = b'RTSP/1.0 302 Found\r\nCSeq: 2\r\nLocation: rtsp://169.254.9.9/evil\r\n\r\n'


@pytest.mark.parametrize('parts', [
    (_EVIL[:3], _EVIL[3:]),
    (b'RTSP/1.0 200 OK\nCSeq: 1\n\n' + _EVIL.replace(b'\r', b'') + b'\r\n\r\n',),
    (b'X\r\n\r\n' + _EVIL,),
    (b'RTSP/1.0 302 Found\r\n$\0\0\x04\r\n\r\nCSeq: 2\r\nLocation: rtsp://169.254.9.9/evil\r\n\r\n',),
    (b'RTSP/1.0 401 No\r\nContent-Length: %d\r\nContent-Length: 0\r\n\r\n' % len(_EVIL) + _EVIL,),
], ids=['split-status-line', 'behind-lf-only-reply', 'behind-stray-text', 'packet-in-header', 'two-lengths'])
def test_broker_blocks_a_redirect_however_it_is_framed(upstream_factory, parts):
    upstream = upstream_factory(parts)
    with RtspBroker(f'rtsp://127.0.0.1:{upstream.port}/stream') as broker:
        assert b'169.254.9.9' not in _exchange(broker.url)


def test_broker_accepts_a_camera_that_ends_lines_without_carriage_returns(upstream_factory):
    reply = b'RTSP/1.0 200 OK\nCSeq: 1\nContent-Length: 4\n\nv=0\n'
    upstream = upstream_factory(reply)
    with RtspBroker(f'rtsp://127.0.0.1:{upstream.port}/stream') as broker:
        assert _exchange(broker.url) == reply


@pytest.mark.parametrize('reply', [
    b'RTSP/1.0 200 OK\r\n' + b'X-Pad: aaaaaaaaaaaaaaaa\r\n' * 5000,
    b'RTSP/1.0 200 OK\r\nContent-Length: 999999999999\r\n\r\n',
], ids=['endless-header', 'huge-body'])
def test_broker_drops_oversized_replies(upstream_factory, reply):
    upstream = upstream_factory(reply)
    with RtspBroker(f'rtsp://127.0.0.1:{upstream.port}/stream') as broker:
        assert _exchange(broker.url) == b''
        assert 'oversized' in broker.last_error


def test_broker_forwards_stray_bytes_once_the_stream_plays(upstream_factory):
    upstream = upstream_factory(b'\x01\x02\x03')
    with RtspBroker(f'rtsp://127.0.0.1:{upstream.port}/stream') as broker:
        assert _exchange(broker.url, b'PLAY rtsp://127.0.0.1/stream RTSP/1.0\r\nCSeq: 1\r\n\r\n') == b'\x01\x02\x03'
