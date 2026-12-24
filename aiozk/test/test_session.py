import asyncio
from unittest import mock

import pytest

import aiozk.session
from aiozk import exc, protocol
from aiozk.states import States


@pytest.fixture
def session():
    fake_retry_policy = mock.MagicMock(wraps=aiozk.session.RetryPolicy.forever())
    session = aiozk.session.Session(
        'zookeeper.test',
        timeout=10,
        retry_policy=fake_retry_policy,
        allow_read_only=True,
        read_timeout=30,
    )
    session.state.transition_to(aiozk.session.States.CONNECTED)
    session.conn = mock.MagicMock()
    session.conn.send = mock.AsyncMock()
    session.conn.close = mock.AsyncMock()
    session.ensure_safe_state = mock.AsyncMock()
    session.set_heartbeat = mock.Mock()
    return session


@pytest.fixture
def retry_policy():
    with mock.patch('aiozk.session.RetryPolicy') as rpcls:
        rp = rpcls.exponential_backoff.return_value

        async def sleep_zero():
            await asyncio.sleep(0)

        enforce = mock.AsyncMock(side_effect=sleep_zero)
        rp.enforce = enforce
        yield rp


def prepare_repair_loop_callback_done_future(session):
    """Creates future that Awaits for session.repair_loop_task to be completed and returns value of session.closing"""
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    repair_loop_task = session.repair_loop_task

    def set_result(_):
        future.set_result(session.closing)

    repair_loop_task.add_done_callback(set_result)
    return future


@pytest.mark.asyncio
async def test_start_session_twice(session):
    await session.start()
    session.ensure_safe_state.assert_called_once_with()
    session.ensure_safe_state.reset_mock()
    await session.start()
    session.ensure_safe_state.assert_called_once_with()

    session.repair_loop_task.cancel()


@pytest.mark.asyncio
async def test_close_not_started(session):
    await session.close()
    assert not session.closing


@pytest.mark.asyncio
async def test_close_produces_no_error_log(session):
    session.conn.send.return_value = (mock.MagicMock(), mock.MagicMock())
    await session.start()

    with mock.patch.object(aiozk.session.log, 'error') as err_log_mock:
        assert not session.closing
        await session.close()

        # Give the callback a chance to run if it's going to
        await asyncio.sleep(0.01)

        # The important check is that no error was logged during close
        assert not session.closing
        err_log_mock.assert_not_called()


@pytest.mark.asyncio
async def test_repair_loop_task_cancellation_produces_error_log(session):
    await session.start()

    repair_loop_callback_done = prepare_repair_loop_callback_done_future(session)
    with mock.patch.object(aiozk.session.log, 'error') as err_log_mock:
        session.repair_loop_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await session.repair_loop_task

        session_closing = await repair_loop_callback_done
        assert not session_closing
        err_log_mock.assert_called_once_with('Repair loop task cancelled when session is not in "closing" state')


@pytest.mark.asyncio
async def test_send_no_node(session):
    req = mock.MagicMock()
    session.conn.send.side_effect = exc.NoNode
    with pytest.raises(exc.NoNode):
        await session.send(req)

    session.retry_policy.clear.assert_called_once_with(req)
    session.conn.send.assert_called_once()
    session.set_heartbeat.assert_not_called()


@pytest.mark.asyncio
async def test_send_bad_version(session):
    req = mock.MagicMock()
    session.conn.send.side_effect = exc.BadVersion
    with pytest.raises(exc.BadVersion):
        await session.send(req)
    session.conn.send.assert_called_once()


@pytest.mark.asyncio
async def test_send_canceled(session):
    req = mock.MagicMock()
    session.conn.send.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await session.send(req)

    session.retry_policy.clear.assert_called_once_with(req)
    session.conn.send.assert_called_once()
    session.set_heartbeat.assert_not_called()


@pytest.mark.asyncio
async def test_send_connection_error(session):
    zxid = 1
    session.conn.send.side_effect = [exc.ConnectError('zookeeper.test', '2181'), (zxid, mock.MagicMock())]
    req = mock.MagicMock()
    await session.send(req)

    session.retry_policy.clear.assert_called_once_with(req)
    assert session.conn.send.call_count == 2
    session.set_heartbeat.assert_called_once_with()


@pytest.mark.asyncio
async def test_send_unknown_error(session):
    req = mock.MagicMock()
    session.conn.send.side_effect = RuntimeError
    with pytest.raises(RuntimeError):
        await session.send(req)

    session.retry_policy.clear.assert_called_once_with(req)
    session.conn.send.assert_called_once()
    session.set_heartbeat.assert_not_called()


@pytest.mark.asyncio
async def test_send_good_case(session):
    zxid = 1
    req = mock.MagicMock()
    resp = mock.MagicMock()
    session.conn.send.return_value = (zxid, resp)
    await session.send(req)

    session.retry_policy.clear.assert_called_once_with(req)
    session.conn.send.assert_called_once()
    session.set_heartbeat.assert_called_once_with()


@pytest.mark.asyncio
async def test_cxid_rollover(zk, path):
    zk.session.xid = 0x7FFFFFFF - 10

    try:
        await zk.create(path)
        for _ in range(20):
            await zk.set_data(path, '')
    finally:
        await zk.deleteall(path)

    assert zk.session.xid < 0x7FFFFFFF
    assert zk.session.xid > 0


@pytest.mark.asyncio
async def test_duplicated_heartbeat_task(servers):
    session = aiozk.session.Session(servers, 3, None, False, None)
    await session.start()
    session.set_heartbeat()

    # Simulate that response is delayed
    session.conn.read_loop_task.cancel()
    # Ensure that the first heartbeat task is running and waiting for a
    # response of ping request.
    await asyncio.sleep(session.timeout / aiozk.session.HEARTBEAT_FREQUENCY + 0.1)
    # While the first heartbeat task is waiting for a response,
    # .set_heartbeat() can be called by session.send().
    session.set_heartbeat()
    # Ensure that the second heartbeat task is running and waiting for a
    # response of ping request.
    await asyncio.sleep(session.timeout / aiozk.session.HEARTBEAT_FREQUENCY + 0.1)
    session.conn.start_read_loop()
    # If the second call of .set_heartbeat() created a duplicated heartbeat
    # task and the state of session turns into SUSPENDED. The right behavior is
    # that the second call of .set_heartbeat does not create a duplicated
    # heartbeat task.
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(
                session.state.wait_for(States.SUSPENDED),
                timeout=session.timeout - session.timeout / aiozk.session.HEARTBEAT_FREQUENCY * 2,
            )
    finally:
        await session.state.wait_for(States.CONNECTED)
        await session.close()


@pytest.mark.asyncio
async def test_session_close_heartbeat_cancellation(servers):
    session = aiozk.session.Session(servers, 3, None, False, None)
    await session.start()
    heartbeat_task = mock.AsyncMock()
    done = mock.MagicMock()
    done.return_value = False
    heartbeat_task.done = done

    cancel_called = False

    def cancel():
        nonlocal cancel_called
        cancel_called = True

    heartbeat_task.cancel = cancel
    session.heartbeat_task = heartbeat_task
    await session.close()

    assert cancel_called
    assert session.heartbeat_task is None


@pytest.mark.asyncio
async def test_send_timeout(servers, path):
    session = aiozk.session.Session(servers, 3, None, False, None)
    await session.start()
    await session.state.wait_for(States.CONNECTED)
    # Simulate that response is delayed
    session.conn.read_loop_task.cancel()

    await asyncio.sleep(0.1)

    nonode_path = path
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(session.send(protocol.ExistsRequest(path=nonode_path, watch=False)), timeout=0.1)

    await asyncio.sleep(0.1)
    session.conn.start_read_loop()
    try:
        with pytest.raises(exc.NoNode):
            await asyncio.wait_for(
                session.send(protocol.ExistsRequest(path=nonode_path, watch=False)), timeout=session.timeout + 1
            )
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_request_after_lost_connection_is_sent_once(servers):
    session = aiozk.session.Session(servers, 3, aiozk.session.RetryPolicy.once(), False, None)
    await session.start()
    lost = session.conn
    lost.reader.feed_eof()
    await asyncio.wait_for(lost.read_loop_task, 1)

    try:
        await asyncio.wait_for(session.send(protocol.ExistsRequest(path='/', watch=False)), session.timeout)
        assert session.conn is not lost
    finally:
        await session.close()


def fail_on_set_watches(session, times=None, failure='closed'):
    """Make the session's new connections fail once SetWatches is sent, the first `times` times."""
    attempts = []
    make_connection = session.make_connection

    async def make_connection_failing_on_set_watches(host, port):
        conn = await make_connection(host, port)
        if conn is None:
            return conn
        send = conn.send

        def send_and_fail(request, xid=None):
            future = send(request, xid)
            if isinstance(request, protocol.SetWatchesRequest):
                attempts.append(request)
                if times is None or len(attempts) <= times:
                    if failure == 'reset':
                        conn.reader.set_exception(ConnectionResetError())
                    conn.writer.close()
            return future

        conn.send = send_and_fail
        return conn

    session.make_connection = make_connection_failing_on_set_watches
    return attempts


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['closed', 'reset'])
async def test_repair_loop_goes_on_when_connection_fails_while_restoring_watches(servers, path, failure):
    """Through Session.send, a closed connection ended the repair loop and a reset one deadlocked it."""
    session = aiozk.session.Session(servers, 3, aiozk.session.RetryPolicy.forever(), False, None)
    await session.start()
    session.add_watch_callback(protocol.WatchEvent.CREATED, path, mock.Mock())
    attempts = fail_on_set_watches(session, times=1, failure=failure)
    lost = session.conn
    lost.reader.feed_eof()
    await asyncio.wait_for(lost.read_loop_task, 1)

    try:
        await asyncio.wait_for(session.send(protocol.ExistsRequest(path='/', watch=False)), session.timeout)
        assert len(attempts) == 2
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_repair_loop_backs_off_when_restoring_watches_keeps_failing(servers, path, monkeypatch):
    """Reconnecting at once on every failure would load the servers."""
    monkeypatch.setattr(aiozk.session, 'MAX_FIND_WAIT', 1)
    session = aiozk.session.Session(servers, 3, aiozk.session.RetryPolicy.forever(), False, None)
    await session.start()
    session.add_watch_callback(protocol.WatchEvent.CREATED, path, mock.Mock())
    attempts = fail_on_set_watches(session)
    session.state.transition_to(States.SUSPENDED)

    try:
        await asyncio.sleep(0.5)
        # Retried at once, then after MAX_FIND_WAIT
        assert len(attempts) == 2
        assert session.state == States.SUSPENDED

        del session.make_connection
        await asyncio.wait_for(session.send(protocol.ExistsRequest(path='/', watch=False)), session.timeout)
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_request_cancelled_before_sending_keeps_its_attempt(session):
    """Transaction.commit() sends the same request object when called again."""
    session.retry_policy = aiozk.session.RetryPolicy.once()
    session.ensure_safe_state.side_effect = [asyncio.CancelledError, None]
    session.conn.send.return_value = (1, mock.sentinel.response)
    request = protocol.ExistsRequest(path='/', watch=False)

    with pytest.raises(asyncio.CancelledError):
        await session.send(request)

    assert await session.send(request) is mock.sentinel.response


@pytest.mark.asyncio
async def test_close_times_out_when_server_disconnects_without_reply(session):
    session.started = True
    session.repair_loop_task = mock.MagicMock()
    session.conn.send.side_effect = exc.TimeoutError('zookeeper.test', '2181')

    with pytest.raises(asyncio.TimeoutError):
        await session.close()


@pytest.mark.asyncio
async def test_heartbeat_suspends_when_server_closes_connection_during_ping(session):
    """A ping in flight fails with exc.TimeoutError when the server closes the connection."""
    session.conn.send.side_effect = exc.TimeoutError('zookeeper.test', '2181')

    await session.heartbeat()

    assert session.state == States.SUSPENDED
    session.set_heartbeat.assert_called_once_with()


@pytest.mark.asyncio
async def test_find_server(session, retry_policy):
    session.make_connection = mock.AsyncMock()
    conn = mock.MagicMock()
    conn.close = mock.AsyncMock()
    conn.start_read_only = True
    session.make_connection.return_value = conn

    task = asyncio.create_task(session.find_server(allow_read_only=False))

    async def _wait_for():
        while retry_policy.enforce.await_count < 4:  # noqa: ASYNC110
            await asyncio.sleep(0)

    await asyncio.wait_for(_wait_for(), 1)
    assert not task.done(), 'find_server should not finish '
    task.cancel()

    conn.start_read_only = False
    await session.find_server(allow_read_only=False)
