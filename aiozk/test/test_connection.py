import asyncio
from unittest import mock

import pytest

import aiozk.connection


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

    async def _connection_to(handler):
        server = await asyncio.start_server(handler, '127.0.0.1', 0)
        servers.append(server)
        host, port = server.sockets[0].getsockname()
        return aiozk.connection.Connection(host, port, watch_handler=mock.MagicMock(), read_timeout=0.5)

    yield _connection_to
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
