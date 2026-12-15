"""Sequential remote CLI administration using the bot's existing radio identity."""

import asyncio
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from itertools import count
from typing import Any

from meshcore import EventType
from meshcore.events import Event
from meshcore.packets import TxtType

from .channel_occupancy import lora_airtime_ms
from .clock_observations import parse_timestamp
from .clock_reply import ClockReplyWatch
from .flood_scope import is_global_marker, normalize_scope_name
from .models import DM_BODY_LIMIT

OPERATION = 'repeater_batch_commands'
MAX_TARGETS = 100
MAX_COMMANDS = 30
FULL_KEY = re.compile(r'[0-9a-f]{64}')
ERROR_REPLY = re.compile(r'^\(?\s*(?:err\b|error\b|unknown (?:cmd|command)\b|invalid\b|usage\b|denied\b)', re.I)
REPLY_TAG = re.compile(r'^[0-9a-f]{2}\|', re.I)
UNKNOWN_CLI = re.compile(r'^(?:(?:err(?:or)?)\s*[-:]\s*)?unknown (?:cmd|command)[.!]?$', re.I)
TAGS = count(secrets.randbelow(256))
SUCCESS = {'accepted', 'verified', 'already_absent'}
STEP_COMPLETE = SUCCESS | {'sent_no_reply'}
RESTART_COMMANDS = {'reboot', 'clkreboot'}
POWER_OFF_COMMANDS = {'poweroff', 'shutdown'}
RESTART_SETTLE = 25
LOGIN_MIN_WAIT = 45
LOGIN_MAX_WAIT = 90
LOGIN_ATTEMPTS = 3
RETRY_DELAY = 2
FLOOD_PATH_SETTLE = 3
CLI_MIN_WAIT = 60
CLI_MAX_WAIT = 120
COMPANION_TIMEOUT = 15


class BatchStopped(Exception):
    """The operator requested an end to further transmissions."""


class BatchStop:
    def __init__(self, requested: Callable[[], bool] | None = None):
        self.requested = requested

    def check(self) -> None:
        if self.requested is not None and self.requested():
            raise BatchStopped

    @asynccontextmanager
    async def hold(self, lock: asyncio.Lock | None):
        self.check()
        if lock is None:
            yield
            return
        if self.requested is None:
            async with lock:
                yield
            return
        while True:
            self.check()
            try:
                await asyncio.wait_for(lock.acquire(), timeout=1)
                break
            except asyncio.TimeoutError:
                continue
        try:
            self.check()
            yield
        finally:
            lock.release()

    async def wait(self, timeout: float, reply: asyncio.Future | None = None) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if reply is not None and reply.done():
                return True
            self.check()
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            interval = min(1.0, remaining) if self.requested is not None else remaining
            if reply is None:
                await asyncio.sleep(interval)
            else:
                await asyncio.wait({reply}, timeout=interval)


def repeater_targets(conn) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT lower(public_key), name, last_heard, COALESCE(is_starred, 0) = 1
           FROM complete_contact_tracking
           WHERE lower(role) = 'repeater' AND length(public_key) = 64
           ORDER BY lower(name), public_key"""
    )
    return [
        {'key': key, 'name': name or key[:12], 'last_heard': parse_timestamp(last_heard, utc=True),
         'favorite': bool(starred)}
        for key, name, last_heard, starred in rows if FULL_KEY.fullmatch(key)
    ]


def _cli_line(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Enter a non-empty CLI command.')
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError('Each command must be a single line without control characters.')
    if len(value.strip().encode('utf-8')) > DM_BODY_LIMIT:
        raise ValueError(f'Each command must fit in {DM_BODY_LIMIT} UTF-8 bytes.')
    return value.strip()


def make_plan(data: Any, options: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate the web input and freeze the targets and command order."""
    if not isinstance(data, dict):
        raise ValueError('Expected a batch plan.')
    cli_attempts = data.get('cli_attempts', 3)
    if type(cli_attempts) is not int or not 1 <= cli_attempts <= 5:
        raise ValueError('Choose between 1 and 5 CLI attempts.')
    skip_on_error = data.get('skip_on_error', True)
    if type(skip_on_error) is not bool:
        raise ValueError('Skip on error must be true or false.')
    selected = data.get('targets')
    pilot = data.get('pilot')
    available = {target['key']: target for target in options}
    if (not isinstance(selected, list) or not 1 <= len(selected) <= MAX_TARGETS
            or any(not isinstance(key, str) or key not in available for key in selected)):
        raise ValueError(f'Select between 1 and {MAX_TARGETS} known repeaters.')
    if len(set(selected)) != len(selected):
        raise ValueError('Select each repeater once.')
    if pilot is not None and pilot != '':
        if not isinstance(pilot, str) or pilot not in selected:
            raise ValueError('Select a pilot from the chosen repeaters.')
        selected = [pilot, *(key for key in selected if key != pilot)]
        phase = 'pilot'
    else:
        phase = 'batch'
    lines = data.get('commands')
    if not isinstance(lines, str) or len(lines) > MAX_COMMANDS * (DM_BODY_LIMIT + 2):
        raise ValueError('Enter the commands, one per line.')
    steps = [{'command': _cli_line(line)} for line in lines.replace('\r\n', '\n').split('\n') if line.strip()]
    if not 1 <= len(steps) <= MAX_COMMANDS:
        raise ValueError(f'Enter between 1 and {MAX_COMMANDS} commands.')
    checks = data.get('checks', [])
    if not isinstance(checks, list) or len(checks) > len(steps):
        raise ValueError('Invalid readback checks.')
    for check in checks:
        if not isinstance(check, dict):
            raise ValueError('Invalid readback check.')
        step = check.get('line')
        expected = check.get('expected')
        if (type(step) is not int or not 1 <= step <= len(steps)
                or not isinstance(expected, str) or not expected.strip()
                or len(expected.encode('utf-8')) > DM_BODY_LIMIT
                or len(expected.splitlines()) != 1):
            raise ValueError('Each readback needs a command number and an exact expected line.')
        if 'readback' in steps[step - 1]:
            raise ValueError('Use one readback per command.')
        steps[step - 1].update(readback=_cli_line(check.get('command')), expected=expected.strip())
    return {
        'targets': [{'key': key, 'name': available[key]['name']} for key in selected], 'steps': steps,
        'phase': phase, 'cli_attempts': cli_attempts, 'skip_on_error': skip_on_error,
    }


def _radio_ready(bot) -> bool:
    return bool(bot.connected and bot.meshcore and not bot.is_radio_offline and not bot.is_radio_zombie)


def _reply_timeout(result, *, minimum: float, maximum: float, response_seconds: float = 0) -> float:
    payload = getattr(result, 'payload', None)
    suggested_ms = payload.get('suggested_timeout', 0) if isinstance(payload, dict) else 0
    if type(suggested_ms) not in (int, float) or suggested_ms <= 0:
        suggested_ms = 0
    # A scheduled send's estimate is in milliseconds. Allow time for the
    # encrypted remote reply to traverse the mesh and reach the host.
    return min(maximum, max(minimum, suggested_ms / 1000 * 2 + 8, response_seconds))


def _response_seconds(bot, contact, route, frame_bytes):
    modulation = getattr(getattr(bot, 'occupancy', None), 'modulation', None)
    if not callable(modulation) or not route:
        return 0
    airtime = lora_airtime_ms(frame_bytes, **modulation()) / 1000
    if route == 'flood':
        return 0.5 + 16 * airtime
    hops = contact.get('out_path_len', -1)
    return 0.5 + (6 * airtime + 0.25) * (hops + 1) if isinstance(hops, int) and 0 <= hops <= 63 else 0


def _companion_rejected(result) -> bool:
    return (getattr(result, 'type', None) == EventType.ERROR
            and (getattr(result, 'payload', None) or {}).get('reason') != 'no_event_received')


def _flood_send_error(result) -> tuple[str, str] | None:
    if not _companion_rejected(result):
        return None
    reason = result.payload.get('reason')
    if reason == 'flood_path_reset_failed':
        return 'not_sent', 'The companion could not prepare a flood transmission.'
    if reason == 'flood_route_unconfirmed':
        return 'send_unconfirmed', 'The companion did not confirm a flood transmission.'
    return None


def _reply_route(result) -> str:
    if getattr(result, 'type', None) == EventType.MSG_SENT:
        return {0: 'direct', 1: 'flood'}.get(result.payload.get('type'), '')
    return ''


async def _send_frame(bot, meshcore, key, send, reply, stop: BatchStop, *, recover_path: bool,
                      force_flood: bool = False):
    """Keep a path reset and its next frame together, never lock during the reply wait."""
    await bot.bot_tx_rate_limiter.wait_for_tx()
    radio_session = getattr(bot, 'radio_session', None)
    async with radio_session() if callable(radio_session) else nullcontext():
        stop.check()
        if (reply is not None and reply.done()) or not _radio_ready(bot) or bot.meshcore is not meshcore:
            return None
        commands = meshcore.commands
        config = getattr(bot, 'config', None)
        scope = config.get('Channels', 'startup_flood_scope', fallback='').strip() if config is not None else ''
        scoped = bool(scope and not is_global_marker(scope))
        if scoped and not hasattr(commands, '_active_flood_scope_frame'):
            return Event(EventType.ERROR, {'reason': 'batch_scope_rejected'})
        previous = getattr(commands, '_active_flood_scope_frame', None)
        temporary_scope = False
        try:
            if scoped:
                temporary_scope = True
                result = await asyncio.wait_for(commands.set_flood_scope(normalize_scope_name(scope)), COMPANION_TIMEOUT)
                if getattr(result, 'type', None) != EventType.OK:
                    return Event(EventType.ERROR, {'reason': 'batch_scope_rejected'})
            reset_path = getattr(commands, 'reset_path', None)
            reset = None
            if (recover_path or force_flood) and callable(reset_path):
                try:
                    reset = await asyncio.wait_for(reset_path(key), timeout=COMPANION_TIMEOUT)
                except (OSError, asyncio.TimeoutError):
                    pass  # A route recovery may still retry on the original route.
            if force_flood and getattr(reset, 'type', None) != EventType.OK:
                return Event(EventType.ERROR, {'reason': 'flood_path_reset_failed'})
            stop.check()
            if reply is not None and reply.done():
                return None
            result = await asyncio.wait_for(send(), timeout=COMPANION_TIMEOUT)
            if (force_flood and getattr(result, 'type', None) == EventType.MSG_SENT
                    and _reply_route(result) != 'flood'):
                return Event(EventType.ERROR, {'reason': 'flood_route_unconfirmed'})
            return result
        except (OSError, asyncio.TimeoutError):
            return None
        finally:
            if temporary_scope:
                try:
                    restore = commands.send(previous, [EventType.OK, EventType.ERROR]) if previous is not None else commands.set_flood_scope(None)
                    result = await asyncio.wait_for(restore, COMPANION_TIMEOUT)
                    if getattr(result, 'type', None) != EventType.OK:
                        bot.logger.warning('Batch Commands could not restore the radio flood scope.')
                except (OSError, asyncio.TimeoutError):
                    bot.logger.warning('Batch Commands could not restore the radio flood scope.')


def _cli_status(command: str, reply: str) -> str:
    parts = command.split()
    if (len(parts) == 3 and parts[:2] == ['region', 'remove']
            and reply.casefold() == 'err - not found'):
        return 'already_absent'
    return 'rejected' if ERROR_REPLY.match(reply) else 'accepted'


async def _send_without_reply(bot, meshcore, contact, command, stop, *, force_flood=False):
    result = await _send_frame(
        bot, meshcore, contact['public_key'], lambda: meshcore.commands.send_cmd(contact, command, dst_type=2),
        None, stop, recover_path=False, force_flood=force_flood,
    )
    if error := _flood_send_error(result):
        return error
    if getattr(result, 'type', None) == EventType.MSG_SENT:
        route = _reply_route(result)
        via = f' ({route})' if route else ''
        return 'sent_no_reply', f'Accepted by the companion{via}. The repeater sends no CLI reply for this command.'
    if _companion_rejected(result):
        if result.payload.get('reason') == 'batch_scope_rejected':
            return 'not_sent', 'The radio rejected the configured flood scope.'
        return 'not_sent', 'The companion rejected the transmission.'
    return 'send_unconfirmed', 'The companion did not confirm transmission. The command may have run.'


async def _send_cli(
    bot, contact, command, seen, attempts: int, progress: Callable[[int, int, float, str], None],
    *, stop: BatchStop | None = None,
    refresh_route: Callable[[asyncio.Future], Awaitable[tuple[str, str]]] | None = None,
    tag_support: set[bool] | None = None,
    force_flood: bool = False,
) -> tuple[str, str]:
    stop = stop if stop is not None else BatchStop()
    # Leave a gap between successive CLI frames for firmware with second-based timestamps.
    await stop.wait(1.1)
    meshcore = bot.meshcore
    if not _radio_ready(bot):
        return 'not_sent', 'Radio unavailable.'
    if REPLY_TAG.sub('', command, count=1) in RESTART_COMMANDS | POWER_OFF_COMMANDS:
        # MeshCore reboots or powers off before it can reply. Repeating such a
        # command on silence would reboot a node that already came back up.
        return await _send_without_reply(
            bot, meshcore, contact, command, stop, force_flood=force_flood,
        )
    can_tag = (tag_support is not None and False not in tag_support and len(command) > 1
               and len(command.encode('utf-8')) + 3 <= DM_BODY_LIMIT and not REPLY_TAG.match(command))
    tag = f'{next(TAGS) & 0xff:02X}|' if can_tag else ''
    sending_started = False

    async def send_cli():
        nonlocal sending_started
        sending_started = True
        return await meshcore.commands.send_cmd(contact, tag + command, dst_type=2)

    def is_new_cli_reply(payload):
        if not sending_started or payload.get('txt_type') != TxtType.CLI_DATA.value:
            return False
        text = payload['text'].strip()
        if tag and tag_support is not None:
            if text[:3].upper() == tag:
                if not text[3:].strip():
                    return False
            elif True in tag_support or not UNKNOWN_CLI.fullmatch(text):
                return False
        elif REPLY_TAG.match(text):
            return False
        stamp = payload.get('sender_timestamp')
        if force_flood and isinstance(stamp, int) and any(isinstance(old, int) and old >= stamp for old, _ in seen):
            return False
        fingerprint = (stamp, payload.get('text'))
        if fingerprint in seen:
            return False
        seen.add(fingerprint)
        return True

    with ClockReplyWatch(bot, contact['public_key'], accept=is_new_cli_reply) as watch:
        if watch.subscription is None:
            return 'not_sent', 'CLI reply capture unavailable.'
        companion_accepted = False
        route = ''
        recovered_path = False
        refreshed = False
        for attempt in range(1, attempts + 1):
            if await stop.wait(RETRY_DELAY * (attempt - 1), watch.reply):
                break
            if not _radio_ready(bot) or bot.meshcore is not meshcore:
                status = 'not_sent' if attempt == 1 else 'no_reply'
                return status, 'Radio unavailable.'
            recover = route == 'direct' and not recovered_path
            retry_refresh = force_flood and attempt > 1 and companion_accepted
            if (recover or retry_refresh) and refresh_route is not None and not refreshed:
                status, reason = await refresh_route(watch.reply)
                if watch.reply.done():
                    break
                if status == 'access_denied':
                    return status, reason
                # The login already reset the path. The next send can use the
                # newly learned route, or flood if rediscovery did not work.
                refreshed = True
                recover = False
            result = await _send_frame(
                bot, meshcore, contact['public_key'], send_cli,
                watch.reply, stop, recover_path=recover,
                force_flood=force_flood,
            )
            recovered_path |= recover
            if error := _flood_send_error(result):
                return error
            if watch.reply.done():
                break
            if _companion_rejected(result):
                if result.payload.get('reason') == 'batch_scope_rejected':
                    return 'not_sent', 'The radio rejected the configured flood scope.'
                if attempt == 1:
                    return 'not_sent', 'The companion rejected the transmission.'
                return 'no_reply', 'No response to an earlier transmission. The companion rejected the retry.'
            companion_accepted |= getattr(result, 'type', None) == EventType.MSG_SENT
            route = _reply_route(result)
            timeout = _reply_timeout(result, minimum=CLI_MIN_WAIT, maximum=CLI_MAX_WAIT,
                                     response_seconds=_response_seconds(bot, contact, route, 200))
            progress(attempt, attempts, timeout, route)
            if await stop.wait(timeout, watch.reply):
                break
        if watch.reply.done():
            reply = watch.reply.result()
            if not tag or tag_support is None:
                return _cli_status(command, reply), reply
            if reply[:3].upper() == tag:
                tag_support.add(True)
                reply = reply[3:].strip()
                return _cli_status(command, reply), reply
            # Legacy firmware rejected the prefixed text without running the command.
            tag_support.add(False)
    if tag and tag_support is not None and False in tag_support:
        return await _send_cli(bot, contact, command, seen, attempts, progress,
                               stop=stop, refresh_route=refresh_route, tag_support=tag_support,
                               force_flood=force_flood)
    message = f'No CLI reply after {attempts} ' + ('attempt.' if attempts == 1 else 'attempts.')
    if not companion_accepted:
        message = 'Transmission unconfirmed. ' + message
    return 'no_reply', message


async def _admin_access(
    bot, contact, progress: Callable[[int, int, float, str], None], *, stop: BatchStop | None = None,
    pending_cli_reply: asyncio.Future | None = None,
    force_flood: bool = False,
) -> tuple[str, str]:
    """Ask the repeater to confirm the bot's existing ACL entry."""
    stop = stop if stop is not None else BatchStop()
    meshcore = bot.meshcore
    if not _radio_ready(bot) or not callable(getattr(meshcore, 'subscribe', None)):
        return 'not_sent', 'Radio unavailable.'
    # The companion has one pending login/request slot. Other SDK exchanges
    # (status, neighbours, telemetry) share this lock with login.
    request_lock = getattr(meshcore.commands, '_mesh_request_lock', None)
    async with stop.hold(request_lock):
        return await _admin_exchange(
            bot, meshcore, contact, progress, stop, pending_cli_reply, force_flood=force_flood,
        )


async def _admin_exchange(bot, meshcore, contact, progress, stop: BatchStop, pending_cli_reply,
                          force_flood: bool = False) -> tuple[str, str]:
    key = contact['public_key'].lower()
    reply = asyncio.get_running_loop().create_future()
    refreshing = pending_cli_reply is not None
    attempts = 1 if refreshing else LOGIN_ATTEMPTS
    sending_started = False

    async def send_login():
        nonlocal sending_started
        if reply.done() or (pending_cli_reply is not None and pending_cli_reply.done()):
            return None
        sending_started = True
        return await meshcore.commands.send_login(key, '')

    def cli_resolved(_):
        if not reply.done():
            reply.cancel()

    def capture(event):
        payload = getattr(event, 'payload', None)
        if not sending_started or reply.done() or not isinstance(payload, dict):
            return
        prefix = str(payload.get('pubkey_prefix', '')).lower()
        if prefix in (key[:12], key):
            reply.set_result(event)

    subscriptions = (
        meshcore.subscribe(EventType.LOGIN_SUCCESS, capture),
        meshcore.subscribe(EventType.LOGIN_FAILED, capture),
    )
    if refreshing:
        if pending_cli_reply.done():
            cli_resolved(pending_cli_reply)
        else:
            pending_cli_reply.add_done_callback(cli_resolved)
    try:
        route = ''
        recovered_path = False
        for attempt in range(1, attempts + 1):
            if await stop.wait(RETRY_DELAY * (attempt - 1), reply):
                break
            if not _radio_ready(bot) or bot.meshcore is not meshcore:
                return 'not_sent', 'Radio unavailable.'
            recover = refreshing or (route == 'direct' and not recovered_path)
            result = await _send_frame(
                bot, meshcore, key, send_login,
                reply, stop, recover_path=recover, force_flood=force_flood,
            )
            recovered_path |= recover
            if error := _flood_send_error(result):
                return error
            route = _reply_route(result)
            if reply.done():
                break
            if _companion_rejected(result):
                if result.payload.get('reason') == 'batch_scope_rejected':
                    return 'not_sent', 'The radio rejected the configured flood scope.'
                return 'not_sent', 'The companion rejected the login request.'
            timeout = _reply_timeout(result, minimum=LOGIN_MIN_WAIT, maximum=LOGIN_MAX_WAIT,
                                     response_seconds=_response_seconds(bot, contact, route, 72))
            progress(attempt, attempts, timeout, route)
            if await stop.wait(timeout, reply):
                break
        if not reply.done() or reply.cancelled():
            return 'access_unconfirmed', 'No route refresh reply.' if refreshing else f'No login reply after {attempts} attempts.'
        event = reply.result()
        if event.type == EventType.LOGIN_FAILED:
            if refreshing and force_flood:
                # The companion also emits this for an unrelated binary response from this peer.
                return 'access_unconfirmed', 'The companion did not recognize the login reply.'
            return 'access_denied', 'The repeater refused the login.'
        is_admin = event.payload.get('is_admin') is True
        legacy_reply = refreshing and force_flood and 'server_timestamp' not in event.payload
        if not is_admin and not legacy_reply:
            return 'access_denied', 'The repeater replied without administrator access.'
        if route == 'flood':
            # The firmware schedules a reciprocal path packet after the login
            # reply. Give it a head start before sending the next CLI frame.
            progress(attempt, attempts, FLOOD_PATH_SETTLE, route)
            await stop.wait(FLOOD_PATH_SETTLE, pending_cli_reply)
        if not is_admin:
            return 'access_unconfirmed', 'The legacy login reply did not include administrator status.'
        return 'access_confirmed', ''
    finally:
        if refreshing:
            pending_cli_reply.remove_done_callback(cli_resolved)
        for subscription in subscriptions:
            subscription.unsubscribe()
        if not reply.done():
            reply.cancel()


def skipped_repeater(row: dict[str, Any]) -> dict[str, Any]:
    """Retain the failing step and its reply for the skipped repeater list."""
    status = row['status']
    if status == 'mismatch':
        reason = f"Expected {row['expected']}. Received {row['check_reply']}."
    elif status.startswith('check_'):
        reason = row.get('check_reply', '')
    else:
        reason = row.get('reply', '')
    return {
        'target': row['target'], 'target_key': row['target_key'], 'line': row['line'],
        'status': status, 'reason': reason,
    }


def active_targets(plan):
    return plan['targets'][:1] if plan['phase'] == 'pilot' else plan['targets']


def resume_position(plan, result) -> tuple[int, int] | None:
    """Find the first repeater and command with no terminal confirmation."""
    latest = {(row['target_key'], row['line']): row for row in result.get('rows', [])}
    skipped = {row['target_key'] for row in result.get('skipped', [])}
    for index, target in enumerate(active_targets(plan)):
        if target['key'] in skipped:
            continue
        for line, step in enumerate(plan['steps'], start=1):
            status = latest.get((target['key'], line), {}).get('status')
            if status not in STEP_COMPLETE or (status == 'sent_no_reply' and 'readback' in step):
                return index, line
    return None


async def run_batch(
    bot, plan, publish: Callable[[dict[str, Any]], None], remote_cli_lock,
    *, clock_reply_deadline: Callable[[str], float], stop: BatchStop,
) -> dict[str, Any]:
    """Persist each result, stopping or skipping on the first error per repeater."""
    phase = plan['phase']
    targets = active_targets(plan)
    result: dict[str, Any] = {
        'phase': phase, 'state': 'running', 'rows': list(plan.get('resume_rows', [])),
        'skipped': list(plan.get('skipped', [])),
    }

    def log(target, line, status, **details):
        result['rows'].append({'target': target['name'], 'target_key': target['key'], 'line': line, 'status': status, **details})
        publish(result)

    def progress(target, line, status, **details):
        def record(attempt, attempts, seconds, route):
            log(target, line, status, attempt=attempt, attempts=attempts, wait_seconds=seconds,
                wait_until=time.time() + seconds, route=route, **details)
        return record

    resolver = bot.command_manager.dm_contacts
    # Plans already queued or awaiting pilot approval keep their chosen behavior.
    attempts = plan.get('cli_attempts', 1)
    skip_on_error = phase == 'batch' and plan.get('skip_on_error', False)

    async def run_target(target, first_line) -> bool:
        stop.check()
        key = target['key']
        log(target, 0, 'preparing_target')
        if not _radio_ready(bot):
            log(target, 0, 'not_sent', reply='Radio unavailable.')
            return False
        async with stop.hold(remote_cli_lock), resolver.use(key) as resolved:
            contact = resolved.contact
            if not contact or contact.get('type') != 2 or str(contact.get('public_key', '')).lower() != key:
                log(target, 0, 'not_sent', reply='Repeater contact unavailable.')
                return False
            if resolver.identify(key[:12])[0] != key:
                log(target, 0, 'not_sent', reply='The repeater’s radio address is ambiguous.')
                return False
            # Clock sync can also elicit a CLI reply. Let its response window
            # expire before sending commands to the same repeater.
            wait = clock_reply_deadline(key) - time.monotonic()
            if wait > 0:
                await stop.wait(wait)
            # The repeater enforces its own CLI permissions. Try the command
            # first and refresh the return path only if a sent command is silent.
            seen: set[tuple[int, str]] = set()
            refreshed = False
            dispatched = {row['line']: row for row in plan.get('resume_rows', [])
                          if row['target_key'] == key and 'silent_sent_at' in row}

            async def refresh_route(pending_reply):
                nonlocal refreshed
                refreshed = True
                log(target, line, 'refreshing_route', **details)
                status, reason = await _admin_access(
                    bot, contact, progress(target, line, 'refreshing_route', **details),
                    stop=stop, pending_cli_reply=pending_reply, force_flood=True,
                )
                details['route_refresh'] = 'cli_reply_received' if pending_reply.done() else status
                return status, reason

            for line, step in enumerate(plan['steps'][first_line - 1:], start=first_line):
                command = step['command']
                stop.check()
                details: dict[str, Any] = {'command': command}
                checkpoint = dispatched.get(line)
                if checkpoint:
                    status, reply = 'sent_no_reply', checkpoint.get('reply', '')
                    details['silent_sent_at'] = checkpoint['silent_sent_at']
                else:
                    log(target, line, 'sending', command=command)
                    status, reply = await _send_cli(
                        bot, contact, command, seen, attempts,
                        progress(target, line, 'waiting_cli', **details), stop=stop,
                        refresh_route=refresh_route if not refreshed else None, force_flood=True,
                    )
                details['reply'] = reply
                if status == 'sent_no_reply':
                    details.setdefault('silent_sent_at', time.time())
                    if 'readback' in step:
                        details.update(readback=step['readback'], expected=step['expected'])
                    verb = REPLY_TAG.sub('', command, count=1)
                    has_more = line < len(plan['steps'])
                    settle = verb in RESTART_COMMANDS and (has_more or 'readback' in step)
                    timing = {'wait_seconds': RESTART_SETTLE, 'wait_until': details['silent_sent_at'] + RESTART_SETTLE} if settle else {}
                    log(target, line, status, **details, **timing)
                    if verb in POWER_OFF_COMMANDS:
                        if 'readback' in step:
                            log(target, line, 'check_not_sent', **details,
                                check_reply='A readback cannot follow a power-off command.')
                            return False
                        if has_more:
                            log(target, line + 1, 'not_sent', command=plan['steps'][line]['command'],
                                reply='The preceding command requested power-off.')
                            return False
                    if settle:
                        await stop.wait(max(0, timing['wait_until'] - time.time()))
                        # A reboot may reset the repeater's clock.
                        seen.clear()
                    if 'readback' not in step:
                        continue

                if 'readback' in step and (status in STEP_COMPLETE or status == 'no_reply'):
                    details.update(readback=step['readback'], expected=step['expected'])
                    log(target, line, 'checking', **details)
                    check_status, check_reply = await _send_cli(
                        bot, contact, step['readback'], seen, attempts,
                        progress(target, line, 'checking', **details), stop=stop,
                        refresh_route=refresh_route if not refreshed else None, force_flood=True,
                    )
                    details.update(check_reply=check_reply)
                    if check_status in SUCCESS:
                        lines = [part.strip() for part in check_reply.splitlines()]
                        status = 'verified' if step['expected'] in lines else 'mismatch'
                    else:
                        status = f'check_{check_status}'
                log(target, line, status, **details)
                if status not in SUCCESS:
                    return False

        return True

    try:
        start_index, first_line = resume_position(plan, result) or (len(targets), 1)
        for index in range(start_index, len(targets)):
            if await run_target(targets[index], first_line if index == start_index else 1):
                continue
            if not skip_on_error:
                result.update(state='paused', next_index=index + 1)
                publish(result)
                return result
            result['skipped'].append(skipped_repeater(result['rows'][-1]))
            publish(result)
    except BatchStopped:
        result['state'] = 'stopped'
        return result

    if phase == 'pilot' and len(plan['targets']) > 1:
        result['state'] = 'pilot_passed'
    else:
        result['state'] = 'finished_with_skips' if result['skipped'] else 'finished'
    return result
