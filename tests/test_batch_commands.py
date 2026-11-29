"""Exercise admin batch phases against real SQLite and simulated radio events."""

import asyncio
from configparser import ConfigParser
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from meshcore.events import Event, EventDispatcher, EventType

from modules import batch_commands
from modules.radio_link import RadioLinkMixin, _serialize_command_frames
from tests import test_web_viewer
from tests.test_scheduler_operation_claims import _make_scheduler

auth_viewer = test_web_viewer.auth_viewer
client = test_web_viewer.client
viewer = test_web_viewer.viewer

API = '/api/admin/batch-commands'
PAGE = '/admin/batch-commands'
KEYS = [f'{n:02x}' * 32 for n in range(1, 4)]


def test_batch_requires_admin_even_in_open_mode(client):
    assert client.get(PAGE).status_code == 403
    assert client.get(API).status_code == 401
    assert client.post(API, json={}).status_code == 401
    assert b'Batch Commands' not in client.get('/').data


@pytest.mark.asyncio
async def test_batch_pilot_readback_and_pause(auth_viewer):
    auth_client = auth_viewer.app.test_client()
    with auth_viewer.db_manager.connection() as conn:
        conn.executemany(
            'INSERT INTO complete_contact_tracking (public_key, name, role, last_heard) VALUES (?, ?, ?, ?)',
            [(key, f'Repeater {index}', 'repeater', '2026-11-26 20:00:00') for index, key in enumerate(KEYS, 1)],
        )
        conn.commit()
    assert auth_client.get(PAGE).status_code == 302
    assert auth_client.post(API, json={}).status_code == 401
    auth_client.post('/login', data={'password': 'secret123'})
    page = auth_client.get(PAGE)
    assert page.status_code == 200 and b'Repeater 1' in page.data and b'id="batch-cli-attempts"' in page.data
    assert page.headers['Cache-Control'] == 'no-store'
    assert b'<option value="3" selected>3</option>' in page.data
    assert b'id="batch-skip-on-error" class="form-check-input" checked' in page.data
    assert b'Skipped repeaters' in page.data
    assert b'id="batch-stop"' in page.data
    assert b'Last 24 hours' in page.data and b'Last 72 hours' in page.data
    assert b'data-last-heard="1795723200.0"' in page.data

    contacts = {key: {'public_key': key, 'type': 2} for key in KEYS}
    dispatcher = EventDispatcher()

    @asynccontextmanager
    async def use(key):
        yield SimpleNamespace(contact=contacts[key])

    resolver = SimpleNamespace(use=use, identify=lambda prefix: (next(key for key in KEYS if key.startswith(prefix)), None, ''))
    stamps = 0
    auto_run = False
    stop_wait = None
    stop_on = None

    async def send(contact, command, *, dst_type):
        nonlocal stamps
        key = contact['public_key']
        assert dst_type == 2
        assert batch_commands.REPLY_TAG.match(command)
        tag, command = command[:3], command[3:]
        if stop_wait is not None and (key, command) == stop_on:
            stop_wait.set()
            return Event(EventType.MSG_SENT, {'type': 0, 'suggested_timeout': 1000})
        text = 'flood.max = 12' if command == 'get flood.max' else 'OK'
        if key == KEYS[1] and not stop_on:
            text = 'ERR: refused'
        stamps += 1
        for kind, prefix, reply in [
            (0, key, 'Unrelated DM'), (1, KEYS[-1] if key != KEYS[-1] else KEYS[0], 'Wrong repeater'),
            (1, key, tag + text),
        ]:
            await dispatcher.dispatch(Event(EventType.CONTACT_MSG_RECV, {
                'pubkey_prefix': prefix[:12], 'txt_type': kind,
                'sender_timestamp': stamps, 'text': reply,
            }))
        await dispatcher.queue.join()
        return Event(EventType.MSG_SENT, {'suggested_timeout': 1000})

    async def login(key, password):
        assert password == ''
        other = KEYS[-1] if key != KEYS[-1] else KEYS[0]
        await dispatcher.dispatch(Event(EventType.LOGIN_SUCCESS, {'is_admin': False, 'pubkey_prefix': other[:12]}))
        is_admin = not auto_run or key != KEYS[2]
        await dispatcher.dispatch(Event(EventType.LOGIN_SUCCESS, {'is_admin': is_admin, 'pubkey_prefix': key[:12]}))
        await dispatcher.queue.join()
        return Event(EventType.MSG_SENT, {'suggested_timeout': 1000})

    radio = SimpleNamespace(contacts=contacts, pending_contacts={}, subscribe=dispatcher.subscribe,
                            commands=SimpleNamespace(send_cmd=AsyncMock(side_effect=send),
                                                     send_login=AsyncMock(side_effect=login)))
    scheduler = _make_scheduler(
        auth_viewer.db_manager, meshcore=radio, command_manager=SimpleNamespace(dm_contacts=resolver),
        connected=True, is_radio_offline=False, is_radio_zombie=False,
        bot_tx_rate_limiter=SimpleNamespace(wait_for_tx=AsyncMock()), logger=Mock(),
    )
    data = {'targets': KEYS, 'pilot': KEYS[0], 'skip_on_error': False,
            'commands': 'set flood.max 12\nregion save',
            'checks': [{'line': 1, 'command': 'get flood.max', 'expected': 'flood.max = 12'}]}
    assert auth_client.post(API, json={**data, 'commands': 'invalid\x00command'}).status_code == 400
    queued = auth_client.post(API, json=data)
    assert queued.status_code == 202
    pilot = queued.json['id']
    assert auth_client.get('/api/channel-operations/' + str(pilot)).status_code == 404
    assert auth_client.post(f'{API}/{pilot}/continue', json={'action': 'run'}).status_code == 409

    await dispatcher.start()
    try:
        await scheduler._process_radio_operations()
        result = auth_client.get(f'{API}/{pilot}').json
        assert result['result']['state'] == 'pilot_passed'
        assert isinstance(result['server_time'], float)
        assert [row['status'] for row in result['result']['rows']][-3:] == ['verified', 'sending', 'accepted']
        assert {call.args[0]['public_key'] for call in radio.commands.send_cmd.await_args_list} == {KEYS[0]}
        assert result['continuation'] == 'run'

        started = auth_client.post(f'{API}/{pilot}/continue', json={'action': 'run'})
        batch = started.json['id']
        assert auth_client.post(f'{API}/{pilot}/continue', json={'action': 'run'}).json['id'] == batch
        await scheduler._process_radio_operations()
        paused = auth_client.get(f'{API}/{batch}').json
        assert paused['result']['state'] == 'paused'
        assert paused['result']['rows'][-1]['status'] == 'rejected'
        assert paused['continuation'] == 'skip'
        assert {call.args[0]['public_key'] for call in radio.commands.send_cmd.await_args_list} == set(KEYS[:2])

        started = auth_client.post(f'{API}/{batch}/continue', json={'action': 'skip'})
        await scheduler._process_radio_operations()
        completed = auth_client.get(f'{API}/{started.json["id"]}').json
        assert completed['result']['state'] == 'finished_with_skips'
        assert [(entry['target_key'], entry['reason']) for entry in completed['result']['skipped']] == [
            (KEYS[1], 'ERR: refused'),
        ]
        assert {call.args[0]['public_key'] for call in radio.commands.send_cmd.await_args_list} == set(KEYS)

        auto_run = True
        radio.commands.send_cmd.reset_mock()
        started = auth_client.post(API, json={'targets': [KEYS[1], KEYS[2], KEYS[0]], 'commands': 'get flood.max'})
        assert started.status_code == 202
        await scheduler._process_radio_operations()
        auto_result = auth_client.get(f'{API}/{started.json["id"]}').json
        assert auto_result['result']['state'] == 'finished_with_skips'
        assert auto_result['continuation'] == 'retry'
        assert auto_result['step_count'] == 1
        assert [item['key'] for item in auto_result['repeaters']] == [KEYS[1], KEYS[2], KEYS[0]]
        assert [(entry['target_key'], entry['line'], entry['reason'])
                for entry in auto_result['result']['skipped']] == [
            (KEYS[1], 1, 'ERR: refused'),
            (KEYS[2], 0, 'The repeater replied without administrator access.'),
        ]
        assert [call.args[0]['public_key'] for call in radio.commands.send_cmd.await_args_list] == [KEYS[1], KEYS[0]]

        radio.commands.send_cmd.reset_mock()
        radio.commands.send_login.reset_mock()
        auto_id = started.json['id']
        retry = auth_client.post(f'{API}/{auto_id}/continue', json={'action': 'retry'})
        assert retry.status_code == 202
        retry_id = retry.json['id']
        assert auth_client.post(f'{API}/{auto_id}/continue', json={'action': 'retry'}).json['id'] == retry_id
        queued_retry = auth_client.get(f'{API}/{retry_id}').json
        assert queued_retry['targets'] == ['Repeater 2', 'Repeater 3']
        assert not queued_retry['result']['skipped']
        await scheduler._process_radio_operations()
        assert [call.args[0] for call in radio.commands.send_login.await_args_list] == KEYS[1:]
        assert [call.args[1][3:] for call in radio.commands.send_cmd.await_args_list] == ['get flood.max']

        queued = auth_client.post(API, json={'targets': [KEYS[0]], 'commands': 'get flood.max'}).json['id']
        assert auth_viewer.app.test_client().post(f'{API}/{queued}/stop', json={}).status_code == 401
        assert auth_client.post(f'{API}/{queued}/stop', json={}).status_code == 200
        stopped_queue = auth_client.get(f'{API}/{queued}').json
        assert stopped_queue['result']['state'] == 'stopped'
        assert stopped_queue['resume'] == {'target': 'Repeater 1', 'line': 1}
        radio.commands.send_cmd.reset_mock()
        await scheduler._process_radio_operations()
        radio.commands.send_cmd.assert_not_awaited()

        stop_wait = asyncio.Event()
        stop_on = (KEYS[1], 'ver')
        auto_run = False
        queued = auth_client.post(API, json={'targets': KEYS, 'commands': 'get flood.max\nver'}).json['id']
        task = asyncio.create_task(scheduler._process_radio_operations())
        try:
            await asyncio.wait_for(stop_wait.wait(), 8)
            assert auth_client.post(f'{API}/{queued}/stop', json={}).status_code == 202
            assert auth_client.get(f'{API}/{queued}').json['stop_requested'] is True
            await asyncio.wait_for(task, 3)
        finally:
            if not task.done():
                task.cancel()
        halted = auth_client.get(f'{API}/{queued}').json
        assert halted['result']['state'] == 'stopped'
        assert halted['result']['rows'] and not halted['result']['skipped']
        assert halted['continuation'] == 'resume'
        assert halted['resume'] == {'target': 'Repeater 2', 'line': 2}
        assert [call.args[1][3:] for call in radio.commands.send_cmd.await_args_list] == ['get flood.max', 'ver'] * 2

        resume = auth_client.post(f'{API}/{queued}/continue', json={'action': 'resume'})
        assert resume.status_code == 202
        child = resume.json['id']
        assert auth_client.post(f'{API}/{queued}/continue', json={'action': 'resume'}).json['id'] == child
        assert auth_client.post(f'{API}/{child}/stop', json={}).status_code == 200
        assert auth_client.get(f'{API}/{child}').json['resume'] == halted['resume']
        resume = auth_client.post(f'{API}/{child}/continue', json={'action': 'resume'})
        assert resume.status_code == 202
        stop_wait = None
        radio.commands.send_cmd.reset_mock()
        await scheduler._process_radio_operations()
        assert [(call.args[0]['public_key'], call.args[1][3:]) for call in radio.commands.send_cmd.await_args_list] == [
            (KEYS[1], 'ver'), (KEYS[2], 'get flood.max'), (KEYS[2], 'ver'),
        ]
        resumed = auth_client.get(f'{API}/{resume.json["id"]}').json
        assert resumed['result']['state'] == 'finished'
        assert [(row['target_key'], row['line']) for row in resumed['result']['rows']
                if row['status'] == 'accepted'] == [(key, line) for key in KEYS for line in (1, 2)]

    finally:
        await dispatcher.stop()


def test_batch_plan_accepts_missing_or_empty_pilot():
    targets = [{'key': key, 'name': str(index)} for index, key in enumerate(KEYS)]
    data = {'targets': KEYS, 'commands': 'region save'}
    for selection in ({}, {'pilot': None}, {'pilot': ''}):
        plan = batch_commands.make_plan({**data, **selection}, targets)
        assert plan['phase'] == 'batch'
        assert plan['targets'] == targets
        assert plan['cli_attempts'] == 3
        assert plan['skip_on_error'] is True

    with pytest.raises(ValueError, match='Select a pilot'):
        batch_commands.make_plan({**data, 'pilot': 'ff' * 32}, targets)
    for attempts in range(1, 6):
        plan = batch_commands.make_plan({**data, 'cli_attempts': attempts, 'skip_on_error': False}, targets)
        assert plan['cli_attempts'] == attempts
        assert plan['skip_on_error'] is False
    for attempts in (0, 6):
        with pytest.raises(ValueError, match='between 1 and 5 CLI attempts'):
            batch_commands.make_plan({**data, 'cli_attempts': attempts}, targets)
    with pytest.raises(ValueError, match='Skip on error must be true or false'):
        batch_commands.make_plan({**data, 'skip_on_error': 'false'}, targets)


@pytest.mark.asyncio
@pytest.mark.parametrize(('responses', 'status'), [
    ([None, EventType.LOGIN_SUCCESS], 'access_confirmed'),
    ([EventType.LOGIN_FAILED], 'access_denied'),
    ([None, None, None], 'access_unconfirmed'),
])
async def test_admin_only_retries_after_silence(monkeypatch, responses, status):
    monkeypatch.setattr(batch_commands, 'LOGIN_MIN_WAIT', 0.01)
    monkeypatch.setattr(batch_commands, 'LOGIN_MAX_WAIT', 0.01)
    monkeypatch.setattr(batch_commands, 'RETRY_DELAY', 0.001)
    dispatcher = EventDispatcher()
    queued = iter(responses)
    lock = asyncio.Lock()

    async def login(key, password):
        assert lock.locked()
        response = next(queued)
        if response:
            await dispatcher.dispatch(Event(response, {'is_admin': True, 'pubkey_prefix': key[:12]}))
            await dispatcher.queue.join()
        return Event(EventType.MSG_SENT, {'type': 0, 'suggested_timeout': 1000})

    radio = SimpleNamespace(subscribe=dispatcher.subscribe, commands=SimpleNamespace(
        send_login=AsyncMock(side_effect=login), reset_path=AsyncMock(), _mesh_request_lock=lock,
    ))
    bot = SimpleNamespace(meshcore=radio, connected=True, is_radio_offline=False, is_radio_zombie=False,
                          bot_tx_rate_limiter=SimpleNamespace(wait_for_tx=AsyncMock()))
    progress = Mock()
    await dispatcher.start()
    try:
        actual, _ = await batch_commands._admin_access(bot, {'public_key': KEYS[0]}, progress)
        assert actual == status
        assert radio.commands.send_login.await_count == len(responses)
        assert radio.commands.reset_path.await_count == min(1, len(responses) - 1)
        assert not lock.locked()
        assert dispatcher.subscriptions == []
    finally:
        await dispatcher.stop()


@pytest.mark.parametrize(('estimate', 'seconds'), [(500, 60), (40000, 88), (100000, 120)])
def test_cli_timeout_uses_estimate_within_bounds(estimate, seconds):
    event = Event(EventType.MSG_SENT, {'suggested_timeout': estimate})
    assert batch_commands._reply_timeout(event, minimum=60, maximum=120) == seconds


@pytest.mark.asyncio
@pytest.mark.parametrize(('attempts', 'responses', 'status'), [
    (2, [None, 'OK'], 'accepted'),
    (2, ['ERR: refused'], 'rejected'),
    (1, [None], 'no_reply'),
])
async def test_cli_attempts_retry_only_after_silence(monkeypatch, attempts, responses, status):
    monkeypatch.setattr(batch_commands, 'CLI_MIN_WAIT', 0.01)
    monkeypatch.setattr(batch_commands, 'CLI_MAX_WAIT', 0.01)
    monkeypatch.setattr(batch_commands, 'RETRY_DELAY', 0.001)
    key = KEYS[0]
    contact = {'public_key': key, 'type': 2}
    dispatcher = EventDispatcher()
    queued = iter(responses)

    async def send_cli(contact, command, *, dst_type):
        response = next(queued)
        if response:
            await dispatcher.dispatch(Event(EventType.CONTACT_MSG_RECV, {
                'pubkey_prefix': key[:12], 'sender_timestamp': 1, 'txt_type': 1, 'text': response,
            }))
            await dispatcher.queue.join()
        return Event(EventType.MSG_SENT, {'type': 0, 'suggested_timeout': 1})

    radio = SimpleNamespace(subscribe=dispatcher.subscribe, contacts={key: contact}, pending_contacts={},
                            commands=SimpleNamespace(send_cmd=AsyncMock(side_effect=send_cli), reset_path=AsyncMock()))
    bot = SimpleNamespace(meshcore=radio, connected=True, is_radio_offline=False, is_radio_zombie=False,
                          bot_tx_rate_limiter=SimpleNamespace(wait_for_tx=AsyncMock()))
    progress = Mock()
    await dispatcher.start()
    try:
        actual, _ = await batch_commands._send_cli(bot, contact, 'get flood.max', set(), attempts, progress)
        assert actual == status
        assert radio.commands.send_cmd.await_count == len(responses)
        assert progress.call_count == responses.count(None)
        if None in responses:
            progress.assert_any_call(1, attempts, 0.01, 'direct')
        assert radio.commands.reset_path.await_count == len(responses) - 1
        assert dispatcher.subscriptions == []
    finally:
        await dispatcher.stop()


@pytest.mark.parametrize(('command', 'reply', 'expected'), [
    ('region remove fr-test', 'Err - not found', 'already_absent'),
    ('region remove fr-test', 'Err - not empty', 'rejected'),
    ('region get fr-test', 'Err - not found', 'rejected'),
    ('clock sync', '(ERR: clock cannot go backwards)', 'rejected'),
])
def test_only_the_expected_absence_satisfies_region_removal(command, reply, expected):
    assert batch_commands._cli_status(command, reply) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(('command', 'event_type', 'status'), [
    ('reboot', EventType.MSG_SENT, 'sent_no_reply'),
    ('clkreboot', EventType.MSG_SENT, 'sent_no_reply'),
    ('poweroff', EventType.ERROR, 'not_sent'),
    ('shutdown', None, 'send_unconfirmed'),
])
async def test_cli_commands_without_reply_are_never_retransmitted(command, event_type, status):
    contact = {'public_key': KEYS[0], 'type': 2}
    answer = Event(event_type, {'type': 0}) if event_type is not None else None
    radio = SimpleNamespace(subscribe=Mock(), commands=SimpleNamespace(send_cmd=AsyncMock(return_value=answer)))
    bot = SimpleNamespace(meshcore=radio, connected=True, is_radio_offline=False, is_radio_zombie=False,
                          bot_tx_rate_limiter=SimpleNamespace(wait_for_tx=AsyncMock()))
    stop = batch_commands.BatchStop()
    stop.wait = AsyncMock(return_value=False)
    refresh = AsyncMock()
    actual, _ = await batch_commands._send_cli(
        bot, contact, command, set(), 5, Mock(), stop=stop, refresh_route=refresh, tag_support=set(),
    )
    assert actual == status
    radio.commands.send_cmd.assert_awaited_once_with(contact, command, dst_type=2)
    radio.subscribe.assert_not_called()
    refresh.assert_not_called()
    stop.wait.assert_awaited_once_with(1.1)


@pytest.mark.asyncio
async def test_resume_after_reboot_runs_pending_readback_without_repeating_reboot(monkeypatch, auth_viewer):
    import json

    target = {'key': KEYS[0], 'name': 'Repeater 1'}
    contact = {'public_key': target['key'], 'type': 2}
    plan = batch_commands.make_plan({
        'targets': [target['key']], 'commands': 'reboot',
        'checks': [{'line': 1, 'command': 'get flood.max', 'expected': '> 12'}],
    }, [target])
    sent_commands = []

    @asynccontextmanager
    async def use(key):
        yield SimpleNamespace(contact=contact)

    async def send_cli(bot, contact, command, *_args, **_kwargs):
        sent_commands.append(command)
        return ('sent_no_reply', 'No CLI reply expected.') if command == 'reboot' else ('accepted', '> 12')

    monkeypatch.setattr(batch_commands, '_send_cli', send_cli)
    monkeypatch.setattr(batch_commands, '_admin_access', AsyncMock(return_value=('access_confirmed', '')))
    monkeypatch.setattr(batch_commands, 'RESTART_SETTLE', 0)
    resolver = SimpleNamespace(use=use, identify=lambda _: (target['key'], None, ''))
    bot = SimpleNamespace(meshcore=object(), connected=True, is_radio_offline=False, is_radio_zombie=False,
                          command_manager=SimpleNamespace(dm_contacts=resolver))
    stop_requested = False

    def publish(result):
        nonlocal stop_requested
        if result['rows'][-1]['status'] == 'sent_no_reply':
            stop_requested = True

    stopped = await batch_commands.run_batch(
        bot, plan, publish, asyncio.Lock(), clock_reply_deadline=lambda _: 0,
        stop=batch_commands.BatchStop(lambda: stop_requested),
    )
    assert stopped['state'] == 'stopped' and sent_commands == ['reboot']
    with auth_viewer.db_manager.connection() as conn:
        cursor = conn.execute(
            "INSERT INTO channel_operations (operation_type, status, payload_data, result_data) VALUES (?, 'completed', ?, ?)",
            (batch_commands.OPERATION, json.dumps(plan), json.dumps(stopped)),
        )
        job_id = cursor.lastrowid
        conn.commit()
    client = auth_viewer.app.test_client()
    client.post('/login', data={'password': 'secret123'})
    resumed = client.post(f'{API}/{job_id}/continue', json={'action': 'resume'})
    assert resumed.status_code == 202
    with auth_viewer.db_manager.connection() as conn:
        payload, = conn.execute('SELECT payload_data FROM channel_operations WHERE id = ?', (resumed.json['id'],)).fetchone()
    done = await batch_commands.run_batch(
        bot, json.loads(payload), lambda _: None, asyncio.Lock(), clock_reply_deadline=lambda _: 0,
        stop=batch_commands.BatchStop(),
    )
    assert sent_commands == ['reboot', 'get flood.max']
    assert done['state'] == 'finished' and done['rows'][-1]['status'] == 'verified'


@pytest.mark.asyncio
@pytest.mark.parametrize(('reply_on', 'expected'), [
    ('login', ['cli', 'reset', 'login']),
    (2, ['cli', 'reset', 'login', 'cli']),
    (3, ['cli', 'reset', 'login', 'cli', 'reset', 'cli']),
])
async def test_cli_silence_refreshes_return_path_before_retry(monkeypatch, reply_on, expected):
    monkeypatch.setattr(batch_commands, 'CLI_MIN_WAIT', 0.01)
    monkeypatch.setattr(batch_commands, 'CLI_MAX_WAIT', 0.01)
    monkeypatch.setattr(batch_commands, 'RETRY_DELAY', 0)
    monkeypatch.setattr(batch_commands, 'FLOOD_PATH_SETTLE', 0)
    key = KEYS[0]
    contact = {'public_key': key, 'type': 2}
    dispatcher = EventDispatcher()
    operations = []

    async def cli_reply():
        await dispatcher.dispatch(Event(EventType.CONTACT_MSG_RECV, {
            'pubkey_prefix': key[:12], 'sender_timestamp': 1, 'txt_type': 1, 'text': 'OK',
        }))
        await dispatcher.queue.join()

    async def send(contact, command, *, dst_type):
        operations.append('cli')
        if operations.count('cli') == reply_on:
            await cli_reply()
        return Event(EventType.MSG_SENT, {'type': 0, 'suggested_timeout': 1})

    async def reset(target_key):
        assert target_key == key
        operations.append('reset')

    async def login(target_key, password):
        assert target_key == key and password == ''
        operations.append('login')
        if reply_on == 'login':
            await cli_reply()
        else:
            await dispatcher.dispatch(Event(EventType.LOGIN_SUCCESS, {'pubkey_prefix': key[:12], 'is_admin': True}))
            await dispatcher.queue.join()
        return Event(EventType.MSG_SENT, {'type': 1, 'suggested_timeout': 1})

    radio = SimpleNamespace(subscribe=dispatcher.subscribe, contacts={key: contact}, pending_contacts={},
                            commands=SimpleNamespace(send_cmd=send, reset_path=reset, send_login=login))
    bot = SimpleNamespace(meshcore=radio, connected=True, is_radio_offline=False, is_radio_zombie=False,
                          bot_tx_rate_limiter=SimpleNamespace(wait_for_tx=AsyncMock()))

    async def refresh(pending_reply):
        return await batch_commands._admin_access(bot, contact, Mock(), pending_cli_reply=pending_reply)

    await dispatcher.start()
    try:
        result = await batch_commands._send_cli(bot, contact, 'ver', set(), 3, Mock(), refresh_route=refresh)
        assert result == ('accepted', 'OK')
        assert operations == expected
        assert dispatcher.subscriptions == []
    finally:
        await dispatcher.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy', [False, True])
async def test_batch_matches_cli_tags_and_falls_back_on_explicit_legacy_rejection(legacy):
    key = KEYS[0]
    contact = {'public_key': key, 'type': 2}
    dispatcher = EventDispatcher()
    commands = []

    async def send(contact, command, *, dst_type):
        commands.append(command)
        stale = 'FF|' if not command.startswith('FF|') else '00|'
        if legacy:
            replies = ['Unknown command'] if len(commands) == 1 else ['OK']
        else:
            replies = [stale + 'Old reply', 'Another reply', command[:3] + 'OK']
        for index, reply in enumerate(replies):
            await dispatcher.dispatch(Event(EventType.CONTACT_MSG_RECV, {
                'pubkey_prefix': key[:12], 'sender_timestamp': index + 1, 'txt_type': 1, 'text': reply,
            }))
        await dispatcher.queue.join()
        return Event(EventType.MSG_SENT, {'type': 0})

    radio = SimpleNamespace(subscribe=dispatcher.subscribe, contacts={key: contact}, pending_contacts={},
                            commands=SimpleNamespace(send_cmd=send))
    bot = SimpleNamespace(meshcore=radio, connected=True, is_radio_offline=False, is_radio_zombie=False,
                          bot_tx_rate_limiter=SimpleNamespace(wait_for_tx=AsyncMock()))
    tag_support = set()
    await dispatcher.start()
    try:
        result = await batch_commands._send_cli(bot, contact, 'ver', set(), 1, Mock(), tag_support=tag_support)
        assert result == ('accepted', 'OK')
        assert tag_support == {not legacy}
        assert commands[0][3:] == 'ver'
        assert commands[1:] == (['ver'] if legacy else [])
    finally:
        await dispatcher.stop()


@pytest.mark.asyncio
async def test_batch_uses_region_and_restores_prior_scope_on_error():
    from meshcore.commands.messaging import MessagingCommands
    from meshcore.packets import CommandType

    class Radio(RadioLinkMixin):
        connected = True
        is_radio_offline = False
        is_radio_zombie = False
        _radio_cmd_lock = None
        _radio_cmd_min_interval = 0

    async def send(frame, *_):
        frames.append(bytes(frame))
        return Event(EventType.OK, {})

    radio = Radio()
    frames = []
    commands = SimpleNamespace(send=send)
    commands.set_flood_scope = lambda value: MessagingCommands.set_flood_scope(commands, value)
    radio.config = ConfigParser()
    radio.config.read_dict({'Channels': {'startup_flood_scope': 'fr-bre'}})
    radio.logger = Mock()
    radio.bot_tx_rate_limiter = SimpleNamespace(wait_for_tx=AsyncMock())
    radio.meshcore = SimpleNamespace(commands=commands)
    assert _serialize_command_frames(radio, commands)
    await commands.set_flood_scope('*')
    previous = commands._active_flood_scope_frame

    async def interrupted():
        assert commands._active_flood_scope_frame != previous
        raise OSError('serial error')

    assert await batch_commands._send_frame(
        radio, radio.meshcore, KEYS[0], interrupted, asyncio.get_running_loop().create_future(),
        batch_commands.BatchStop(), recover_path=False,
    ) is None
    assert len(frames) == 3
    assert frames[0] == frames[2] == bytes([CommandType.SET_FLOOD_SCOPE.value, 1])
    assert frames[1][0] == CommandType.SET_FLOOD_SCOPE.value and len(frames[1]) == 18
    assert commands._active_flood_scope_frame == previous
