import asyncio
import socket
import struct
from unittest import mock

import pytest

import aiozk.connection
from aiozk import exc, protocol


@pytest.fixture
def connection():
    connection = aiozk.connection.Connection(
        host='zookeeper.test',
        port=2181,
        watch_handler=mock.MagicMock(),
        read_timeout=30,
    )

    connection.writer = mock.MagicMock()
    return connection


@pytest.fixture
async def connection_to():
    servers = []
    connections = []

    async def _connection_to(handler):
        server = await asyncio.start_server(handler, '127.0.0.1', 0)
        servers.append(server)
        host, port = server.sockets[0].getsockname()
        connection = aiozk.connection.Connection(host, port, watch_handler=mock.MagicMock(), read_timeout=0.5)
        connections.append(connection)
        return connection

    yield _connection_to
    for connection in connections:
        if connection.writer:
            connection.writer.close()
    for server in servers:
        server.close()


@pytest.mark.asyncio
async def test_connect_timeout_when_server_does_not_answer(connection_to):
    received = asyncio.get_running_loop().create_future()

    async def silent(reader, writer):
        # Returns only when the client closes the connection
        received.set_result(await reader.read())
        writer.close()

    connection = await connection_to(silent)

    with pytest.raises(TimeoutError, match='Handshake with'):
        await asyncio.wait_for(connection.connect(), 5)

    assert await asyncio.wait_for(received, 5) == b'srvr'


@pytest.mark.asyncio
async def test_connect_timeout_when_second_connection_hangs(connection_to, monkeypatch):
    async def answer_srvr(reader, writer):
        await reader.readexactly(4)
        writer.write(b'Zookeeper version: 3.9.3-c26634f34490bb0ea7a09cc51e05ede3b4e320ee, built on 2024-10-17\n')
        writer.close()

    connection = await connection_to(answer_srvr)
    open_connection = asyncio.open_connection
    attempts = 0

    async def hang_on_second_attempt(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            await asyncio.Event().wait()
        return await open_connection(*args, **kwargs)

    monkeypatch.setattr(asyncio, 'open_connection', hang_on_second_attempt)

    with pytest.raises(TimeoutError, match='Connection to'):
        await asyncio.wait_for(connection.connect(), 5)

    assert attempts == 2
    assert connection.version_info == (3, 9, 3)


async def start_reading(connection):
    connection.reader, connection.writer = await asyncio.open_connection(connection.host, connection.port)
    connection.start_read_loop()


@pytest.mark.asyncio
async def test_requests_in_flight_time_out_when_server_closes_connection(connection_to):
    """
    ConnectError would let Session resend them. ZooKeeper closes the connection on an oversized request, so with the
    default retry policy that one would be resent again and again.
    """
    requests = [protocol.PingRequest(), protocol.ExistsRequest(path='/', watch=False)]

    async def close_on_requests(reader, writer):
        for _ in requests:
            await reader.readexactly(struct.unpack('!i', await reader.readexactly(4))[0])
        writer.close()

    connection = await connection_to(close_on_requests)
    await start_reading(connection)
    futures = [connection.send(request, xid=1) for request in requests]

    await asyncio.wait(futures, timeout=5)

    assert [type(future.exception()) for future in futures if future.done()] == [exc.TimeoutError] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize('reset', [False, True])
async def test_request_fails_after_server_closed_connection(connection_to, reset):
    async def close_at_once(reader, writer):
        if reset:
            linger = struct.pack('ii', 1, 0)
            writer.get_extra_info('socket').setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
        writer.close()

    connection = await connection_to(close_at_once)
    await start_reading(connection)
    await asyncio.wait_for(connection.read_loop_task, 5)

    with pytest.raises(exc.ConnectError):
        await asyncio.wait_for(connection.send(protocol.PingRequest()), 5)


@pytest.mark.asyncio
async def test_request_after_close_reply_times_out(connection_to):
    """ConnectError would let the closing Session retry it and wait for a reconnect that never comes."""

    async def reply_and_close(reader, writer):
        await reader.read(1)
        writer.write(struct.pack('!iiqi', 16, 1, 0, 0))
        writer.close()

    connection = await connection_to(reply_and_close)
    await start_reading(connection)
    await asyncio.wait_for(connection.send(protocol.CloseRequest(), xid=1), 5)
    await asyncio.wait_for(connection.read_loop_task, 5)

    request = connection.send(protocol.ExistsRequest(path='/', watch=False), xid=2)
    await connection.close(5)

    with pytest.raises(exc.TimeoutError):
        await asyncio.wait_for(request, 5)


@pytest.mark.asyncio
async def test_close_connection_in_state_closing_do_not_performs_abort(connection):
    connection.abort = mock.AsyncMock()
    connection.closing = True

    await connection.close(0.1)

    connection.abort.assert_not_awaited()


@pytest.mark.asyncio
async def test_close_cancels_read_loop_task(connection):
    loop = asyncio.get_running_loop()
    connection.read_loop_task = loop.create_future()
    connection.read_loop_task.done = mock.MagicMock(return_value=False)
    connection.read_loop_task.cancel = mock.MagicMock(wraps=connection.read_loop_task.cancel)
    await connection.close(0.1)
    connection.read_loop_task.cancel.assert_called_once()


@pytest.mark.asyncio
async def test_connection_abort(connection):
    connection.pending_count = mock.MagicMock(return_value=1)
    connection.abort = mock.MagicMock()
    await connection.close(0.1)
    connection.abort.assert_called_once()
