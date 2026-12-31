"""Tests for TCP proxy robustness: reconnects, client limits, framing."""

import asyncio
from unittest.mock import Mock

import pytest

from meshtui.proxy.backends import Backend
from meshtui.proxy.backends.serial import SerialBackend, SerialProtocol
from meshtui.proxy.config import ProxyConfig
from meshtui.proxy.framing import DEVICE_TO_HOST, HOST_TO_DEVICE, encode_frame
from meshtui.proxy.proxy import MeshCoreTCPProxy
from meshtui.proxy.tcp_server import TCPServer


class FakeBackend(Backend):
    """Scriptable in-memory backend for proxy lifecycle tests."""

    def __init__(self, fail_times=0):
        self.fail_times = fail_times
        self.connect_calls = 0
        self.connected = False
        self.sent = []
        self.frame_callback = None
        self.disconnect_callback = None

    async def connect(self):
        self.connect_calls += 1
        if self.fail_times > 0:
            self.fail_times -= 1
            self.connected = False
            return False
        self.connected = True
        return True

    async def disconnect(self):
        self.connected = False

    async def send_frame(self, frame):
        self.sent.append(frame)

    def set_frame_callback(self, callback):
        self.frame_callback = callback

    def is_connected(self):
        return self.connected

    def simulate_disconnect(self):
        self.connected = False
        if self.disconnect_callback is not None:
            self.disconnect_callback()


async def wait_until(predicate, timeout=5.0):
    async def _poll():
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_poll(), timeout=timeout)


def make_proxy(backend, **config_kwargs):
    config_kwargs.setdefault("serial_port", "/dev/null")
    config_kwargs.setdefault("reconnect_delay", 0)
    config_kwargs.setdefault("listen_host", "127.0.0.1")
    config_kwargs.setdefault("listen_port", 0)
    proxy = MeshCoreTCPProxy(ProxyConfig(**config_kwargs))
    proxy.backend = backend
    proxy.running = True
    return proxy


@pytest.mark.asyncio
async def test_connect_with_retry_succeeds_after_failures():
    backend = FakeBackend(fail_times=2)
    proxy = make_proxy(backend)

    assert await proxy._connect_with_retry() is True
    assert backend.connect_calls == 3


@pytest.mark.asyncio
async def test_connect_with_retry_gives_up_at_max_attempts():
    backend = FakeBackend(fail_times=100)
    proxy = make_proxy(backend, max_reconnect_attempts=3)

    assert await proxy._connect_with_retry() is False
    assert backend.connect_calls == 3


@pytest.mark.asyncio
async def test_connect_without_auto_reconnect_makes_single_attempt():
    backend = FakeBackend(fail_times=100)
    proxy = make_proxy(backend, auto_reconnect=False)

    assert await proxy._connect_with_retry() is False
    assert backend.connect_calls == 1


@pytest.mark.asyncio
async def test_mid_run_disconnect_reconnects():
    backend = FakeBackend()
    proxy = make_proxy(backend)
    proxy._create_backend = lambda: backend

    task = asyncio.create_task(proxy.start())
    try:
        await wait_until(lambda: backend.connected)
        assert backend.connect_calls == 1

        # Device drops, first reconnect attempt fails, second succeeds.
        backend.fail_times = 1
        backend.simulate_disconnect()

        await wait_until(lambda: backend.connected and backend.connect_calls >= 3)
        assert proxy.running is True
    finally:
        await proxy.stop()
        await asyncio.wait_for(task, timeout=5)


@pytest.mark.asyncio
async def test_serial_connection_lost_notifies_and_clears_transport():
    backend = SerialBackend("/dev/null")
    callback = Mock()
    backend.set_disconnect_callback(callback)
    backend.transport = Mock()

    protocol = SerialProtocol(backend)
    protocol.connection_lost(OSError("device gone"))

    assert backend.transport is None
    callback.assert_called_once_with()


@pytest.mark.asyncio
async def test_serial_dispatch_preserves_order_with_slow_callback():
    backend = SerialBackend("/dev/null")
    received = []
    delays = iter([0.05, 0.0])

    async def _cb(frame):
        await asyncio.sleep(next(delays))
        received.append(frame)

    backend.set_frame_callback(_cb)
    first, second = b"\x05first", b"\x05second"
    backend.handle_rx(encode_frame(first, DEVICE_TO_HOST))
    backend.handle_rx(encode_frame(second, DEVICE_TO_HOST))

    await wait_until(lambda: len(received) == 2)
    assert received == [first, second]
    await backend.disconnect()


@pytest.mark.asyncio
async def test_tcp_server_enforces_max_clients():
    server = TCPServer("127.0.0.1", 0, max_clients=1)
    await server.start()
    port = server.server.sockets[0].getsockname()[1]
    writers = []
    try:
        _, w1 = await asyncio.open_connection("127.0.0.1", port)
        writers.append(w1)
        await wait_until(lambda: server.get_client_count() == 1)

        r2, w2 = await asyncio.open_connection("127.0.0.1", port)
        writers.append(w2)
        # Second client is rejected and closed by the server.
        assert await asyncio.wait_for(r2.read(1), timeout=2) == b""
        assert server.get_client_count() == 1
    finally:
        for w in writers:
            w.close()
        await server.stop()


@pytest.mark.asyncio
async def test_tcp_server_resyncs_and_handles_split_frames():
    received = []

    async def _cb(frame):
        received.append(frame)

    server = TCPServer("127.0.0.1", 0, frame_callback=_cb)
    await server.start()
    port = server.server.sockets[0].getsockname()[1]
    try:
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        p1, p2 = b"\x01first", b"\x02second"
        raw1 = encode_frame(p1, HOST_TO_DEVICE)
        raw2 = encode_frame(p2, HOST_TO_DEVICE)

        writer.write(b"garbage" + raw1[:5])
        await writer.drain()
        await asyncio.sleep(0.1)
        writer.write(raw1[5:] + raw2)
        await writer.drain()

        await wait_until(lambda: received == [p1, p2])
        writer.close()
    finally:
        await server.stop()


class FakeWriter:
    def __init__(self, drain_delay=0.0):
        self.drain_delay = drain_delay
        self.written = b""
        self.closed = False

    def write(self, data):
        self.written += data

    async def drain(self):
        await asyncio.sleep(self.drain_delay)

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


@pytest.mark.asyncio
async def test_broadcast_drops_slow_client_but_reaches_fast_one():
    server = TCPServer("127.0.0.1", 0, broadcast_timeout=0.05)
    slow = FakeWriter(drain_delay=1.0)
    fast = FakeWriter()
    server.clients = {Mock(): slow, Mock(): fast}

    await server.broadcast_frame(b"hello")

    assert fast.written == encode_frame(b"hello", DEVICE_TO_HOST)
    assert slow.closed is True
    assert slow not in server.clients.values()
    assert fast in server.clients.values()


def test_config_validate_rejects_bad_reconnect_fields():
    with pytest.raises(ValueError, match="max_clients"):
        ProxyConfig(serial_port="/dev/null", max_clients=-1).validate()
    with pytest.raises(ValueError, match="reconnect_delay"):
        ProxyConfig(serial_port="/dev/null", reconnect_delay=-1).validate()
    with pytest.raises(ValueError, match="max_reconnect_attempts"):
        ProxyConfig(serial_port="/dev/null", max_reconnect_attempts=-1).validate()
    with pytest.raises(ValueError, match="serial_baudrate"):
        ProxyConfig(serial_port="/dev/null", serial_baudrate=0).validate()
