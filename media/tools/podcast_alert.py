"""Preview a podcast failure/recovery alert with --event PATH. Add --live to dispatch.
Use reconcile --event PATH --live to read original provider receipts. No operation publishes an episode.
"""
import argparse
from contextlib import contextmanager
from datetime import date, datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
TZ = ZoneInfo('Asia/Shanghai')
PREFIX = 'PODCAST_ALERT_'
CHANNELS = ('desktop', 'feishu')
# The existing single-program ledger predates program_id on notification events.
LOCAL_PROGRAM_ID = 'local-podcast'
MAX_ATTEMPTS = 3
SCRIPT = '''on run argv
    display notification (item 1 of argv) with title (item 2 of argv) sound name (item 3 of argv)
end run'''


class AlertError(ValueError):
    pass


class QuietHours(Exception):
    """The send window closed before a provider was called."""


def quiet_hours():
    # Leave a minute for the asynchronous notification helper and client timeout.
    current = datetime.now(TZ)
    return not (10, 0) <= (current.hour, current.minute) < (20, 59)


def normalize(event, default_program=LOCAL_PROGRAM_ID):
    if not isinstance(event, dict):
        raise AlertError('EVENT_OBJECT_REQUIRED')
    event = dict(event)
    for name in ('release_date', 'checkpoint', 'issue_code', 'title', 'message'):
        if not isinstance(event.get(name), str) or not event[name].strip():
            raise AlertError('EVENT_FIELD_REQUIRED:' + name)
    event['release_date'] = date.fromisoformat(event['release_date']).isoformat()
    program = event.get('program_id', default_program)
    if not isinstance(program, str) or not program.strip():
        raise AlertError('PROGRAM_ID_REQUIRED')
    event['program_id'] = program.strip()
    checkpoint = event['checkpoint'].strip().lower()
    hour = re.fullmatch(r'(0?[67]|10|15|17|18|21)(?::?00|点)?', checkpoint)
    if hour:
        checkpoint = f'{int(hour[1]):02d}:00'
    elif checkpoint != 'owner_incident':
        raise AlertError('UNKNOWN_CHECKPOINT')
    event['checkpoint'] = checkpoint
    event['issue_code'] = event['issue_code'].strip().upper()
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9_]*', event['issue_code']):
        raise AlertError('INVALID_ISSUE_CODE')
    for field in ('edition_id', 'base_record_id'):
        if event.get(field) is not None and not isinstance(event[field], str):
            raise AlertError('INVALID_OPTIONAL_BINDING:' + field)
    return event


def fingerprint(event, default_program=LOCAL_PROGRAM_ID):
    event = normalize(event, default_program)
    scope = [event[k] for k in ('program_id', 'release_date', 'checkpoint', 'issue_code')]
    return hashlib.sha256(json.dumps(scope, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def channel_config_error(notifications, channel):
    if channel == 'feishu':
        if notifications.get('feishu_identity') != 'bot':
            return 'EXPLICIT_BOT_IDENTITY_REQUIRED'
        for field, prefix in [('owner_open_id', 'ou_'), ('feishu_chat_id', 'oc_'), ('feishu_app_id', 'cli_')]:
            value = notifications.get(field)
            if not isinstance(value, str) or not re.fullmatch(prefix + r'[A-Za-z0-9]+', value):
                return field.upper() + '_REQUIRED'
        mode = notifications.get('feishu_target', 'direct')
        if mode not in ('direct', 'private_group'):
            return 'INVALID_FEISHU_TARGET'
        if 'previous_dm_chat_id' in notifications:
            old = notifications['previous_dm_chat_id']
            if (mode != 'private_group' or not isinstance(old, str) or
                    not re.fullmatch(r'oc_[A-Za-z0-9]+', old) or old == notifications['feishu_chat_id']):
                return 'INVALID_PREVIOUS_DM_BINDING'
    else:
        desktop = notifications.get('desktop') or {}
        if not isinstance(desktop, dict):
            return 'DESKTOP_BACKEND_CONFIG_REQUIRED'
        if desktop.get('backend') == 'native':
            executable = desktop.get('executable')
            if not isinstance(executable, str) or not Path(executable).is_absolute():
                return 'NATIVE_ABSOLUTE_EXECUTABLE_REQUIRED'
        elif desktop.get('backend') != 'osascript' or not isinstance(desktop.get('sound'), str) or not desktop['sound']:
            return 'DESKTOP_BACKEND_CONFIG_REQUIRED'
    return None


def connect(root, writable=False):
    path = (Path(root) / 'publication_ledger.sqlite3').resolve()
    db = sqlite3.connect(path.as_uri() + ('?mode=rw' if writable else '?mode=ro'), uri=True, timeout=20)
    if not writable:
        db.execute('PRAGMA query_only=ON')
    return db


def latest(db, key, channel, default_program=LOCAL_PROGRAM_ID):
    rows = db.execute('SELECT evidence FROM events WHERE event_type IN (?,?,?) ORDER BY event_id DESC',
                      (PREFIX + 'RESERVED', PREFIX + 'RESULT', PREFIX + 'RECONCILED'))
    for (raw,) in rows:
        record = json.loads(raw)
        if not isinstance(record, dict):
            raise AlertError('CORRUPT_NOTIFICATION_LEDGER')
        if record.get('channel') != channel:
            continue
        if record.get('event_key') == key:
            return record
        if record.get('schema_version', 1) == 1 and fingerprint(record['event'], default_program) == key:
            return record
    return None


def append(db, kind, record):
    db.execute('INSERT INTO events(event_type,story_id,evidence,created_at) VALUES(?,?,?,?)',
               (PREFIX + kind, record['event'].get('edition_id') or None, json.dumps(record, ensure_ascii=False),
                datetime.now(TZ).isoformat()))


@contextmanager
def channel_lock(root, channel):
    # Kernel releases the lock when a worker exits, including SIGKILL. Keep the same
    # inode permanently; it carries no queue data and must never be unlinked on exit.
    with (Path(root) / ('.podcast-alert-' + channel + '.lock')).open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def binding_matches(record, notifications, channel):
    if channel == 'desktop':
        return record.get('desktop_binding') == notifications.get('desktop')
    if record.get('feishu_target', 'direct') != notifications.get('feishu_target', 'direct'):
        return False
    fields = ('owner_open_id', 'feishu_identity', 'feishu_chat_id', 'feishu_app_id')
    # v1 fixed owner + bot, before app and chat were stored. Use the validated
    # configuration to strengthen original receipt verification on migration.
    return all(record.get(k) == notifications.get(k) for k in fields
               if k in fields[:2] or k in record or record.get('schema_version', 1) != 1)


def original_outcome(record):
    if record.get('state') == 'RESERVED' and record.get('dispatch_started') is True:
        return {**record, 'state': 'UNKNOWN', 'reason': 'INTERRUPTED_AFTER_START_VERIFY_ORIGINAL'}
    return record


def incident_bindings(db, key, event, channel, default_program=LOCAL_PROGRAM_ID):
    records = {c: latest(db, key, c, default_program) for c in CHANNELS}
    fields = ('edition_id', 'base_record_id')
    known = {field: sorted({r['event'][field] for r in records.values() if r and r['event'].get(field)}) for field in fields}
    incoming = {field: event[field] for field in fields if event.get(field)}
    conflicts = {field: {'recorded': ids, 'incoming': incoming.get(field)} for field, ids in known.items()
                 if len(ids) > 1 or (ids and field in incoming and incoming[field] not in ids)}
    linked = any(field in incoming and incoming[field] in ids for field, ids in known.items())
    disjoint = bool(incoming and any(known.values()) and not linked and not conflicts)
    if all(known.values()) and len(incoming) < len(fields):
        # Old channel histories may each contain just one half of a putative asset pair.
        disjoint = disjoint or not any(r and all(r['event'].get(f) for f in fields) for r in records.values())
    if conflicts or disjoint:
        # Conflict is a response about this input. Keep the original outbox record and receipts intact.
        result = {'state': 'ASSET_BINDING_CONFLICT', 'reason': 'CONFLICTING_IDS' if conflicts else 'NO_SHARED_ASSET_ID',
                  'recorded': {k: v for k, v in known.items() if v}, 'incoming': incoming,
                  'conflicting_fields': sorted(conflicts), 'event_key': key, 'channel': channel, 'deduplicated': True}
        return records[channel], {}, result
    bindings = {field: ids[0] for field, ids in known.items() if ids}
    return records[channel], {**bindings, **incoming}, None


def reserve(root, event, channel, notifications, resume_permission=False, default_program=LOCAL_PROGRAM_ID):
    key = fingerprint(event)
    with connect(root, writable=True) as db:
        db.execute('BEGIN IMMEDIATE')
        previous, bindings, conflict = incident_bindings(db, key, event, channel, default_program)
        if conflict:
            return conflict, False
        if previous:
            if not binding_matches(previous, notifications, channel):
                return {**previous, 'state': 'BINDING_MISMATCH', 'deduplicated': True}, False
            original = {**previous['event'], **bindings}
            if original != previous['event']:
                previous = {**previous, 'event': original}
                append(db, 'RESULT', previous)
            state = previous['state']
            attempt = previous.get('attempt', 1)
            abandoned = state in ('RESERVED', 'QUIET_HOURS', 'GROUP_CHECK_BLOCKED') and previous.get('dispatch_started') is False
            proven = previous.get('proven_unsubmitted') is True
            # Legacy preflight and exec ENOENT are also positive evidence of no submission.
            proven = proven or state == 'FAILED' and (previous.get('dispatch_started') is False or
                                                       previous.get('reason') == 'EXECUTABLE_NOT_FOUND')
            permission = (state == 'BLOCKED_BY_HUMAN' and channel == 'desktop' and resume_permission and
                          (previous.get('dispatch_started') is False or (proven and attempt < MAX_ATTEMPTS)))
            retry = state == 'FAILED' and proven and attempt < MAX_ATTEMPTS
            if not (abandoned or permission or retry):
                return {**original_outcome(previous), 'deduplicated': True}, False
            # A permission preflight did not consume a delivery attempt. A crashed
            # reservation did not launch a provider call; the kernel lock fences takeover.
            record = {**previous, 'state': 'RESERVED', 'dispatch_started': False,
                      'proven_unsubmitted': False, 'attempt': attempt + int(retry or (permission and previous['dispatch_started']))}
            record.pop('reason', None)
        else:
            record = {'schema_version': 2, 'event_key': key, 'channel': channel, 'event': {**event, **bindings},
                      'state': 'RESERVED', 'attempt': 1, 'message_id': None, 'dispatch_started': False,
                      'desktop_binding': notifications.get('desktop') if channel == 'desktop' else None,
                      'idempotency_key': 'podcast-' + key[:40]}
            if channel == 'feishu':
                record.update({k: notifications[k] for k in ('owner_open_id', 'feishu_identity', 'feishu_app_id', 'feishu_chat_id')})
                record['feishu_target'] = notifications.get('feishu_target', 'direct')
        append(db, 'RESERVED', record)
    return record, True


def persist(root, kind, record):
    with connect(root, writable=True) as db:
        db.execute('BEGIN IMMEDIATE')
        append(db, kind, record)


def record_quiet(root, event, channel, reservation):
    # A normal quiet check must never replace a prior receipt or start a retry.
    record = {'event_key': fingerprint(event), 'channel': channel, 'event': event,
              'state': 'QUIET_HOURS', 'dispatch_started': False}
    with connect(root, writable=True) as db:
        db.execute('BEGIN IMMEDIATE')
        if reservation:
            # The window closed after reservation. Keep this attempt reusable.
            append(db, 'RESULT', {**reservation, 'state': 'QUIET_HOURS', 'dispatch_started': False})
        if not db.execute('SELECT 1 FROM events WHERE event_type=? AND evidence=? LIMIT 1',
                          (PREFIX + 'QUIET_HOURS', json.dumps(record, ensure_ascii=False))).fetchone():
            append(db, 'QUIET_HOURS', record)
    return record


def envelope(result):
    for raw in (result.stdout, result.stderr):
        try:
            value = json.loads(raw)
            if isinstance(value, dict):
                return value
        except (ValueError, TypeError):
            pass
    return {}


def invoke(argv, runner):
    env = {**os.environ, 'LARKSUITE_CLI_NO_UPDATE_NOTIFIER': '1', 'LARKSUITE_CLI_NO_SKILLS_NOTIFIER': '1'}
    return runner(argv, capture_output=True, text=True, timeout=40, env=env, shell=False)


def native_delivery(record, desktop, runner, started):
    try:
        settings_result = invoke([desktop['executable'], '--settings'], runner)
        settings = envelope(settings_result)
        if settings.get('authorization') in {'denied', 'notDetermined', 'provisional'} or (
                settings.get('authorization') == 'authorized' and settings.get('alert_setting') != 2):
            return {**record, 'state': 'BLOCKED_BY_HUMAN', 'reason': 'NOTIFICATION_AUTHORIZATION_OR_ALERTS_DISABLED',
                    'proven_unsubmitted': True, 'authorization': settings.get('authorization'), 'alert_setting': settings.get('alert_setting')}
        if settings_result.returncode != 0 or settings.get('authorization') != 'authorized' or settings.get('alert_setting') != 2:
            return {**record, 'state': 'FAILED', 'proven_unsubmitted': True, 'reason': 'NATIVE_SETTINGS_UNVERIFIABLE'}
    except (OSError, subprocess.TimeoutExpired):
        return {**record, 'state': 'FAILED', 'proven_unsubmitted': True, 'reason': 'NATIVE_SETTINGS_UNVERIFIABLE'}
    request_id = record['idempotency_key']
    record['request_id'] = request_id
    started()
    try:
        result = invoke([desktop['executable'], '--send', request_id, record['event']['title'], record['event']['message']], runner)
    except FileNotFoundError:
        return {**record, 'state': 'FAILED', 'proven_unsubmitted': True, 'reason': 'EXECUTABLE_NOT_FOUND'}
    except (OSError, subprocess.TimeoutExpired):
        return {**record, 'state': 'UNKNOWN', 'reason': 'NATIVE_OUTCOME_UNKNOWN_VERIFY_ORIGINAL'}
    receipt = envelope(result)
    if (result.returncode == 0 and receipt.get('authorization') == 'authorized' and receipt.get('alert_setting') == 2
            and receipt.get('submission_accepted') is True and receipt.get('request_id') == request_id):
        return {**record, 'state': 'REQUEST_ACCEPTED_NOT_PROVEN_VISIBLE', 'authorization': 'authorized', 'alert_setting': 2}
    if result.returncode == 2 and receipt.get('status') == 'BLOCKED_BY_HUMAN':
        return {**record, 'state': 'BLOCKED_BY_HUMAN', 'proven_unsubmitted': True, 'reason': 'NATIVE_SEND_PERMISSION_BLOCKED'}
    rejected = receipt.get('submission_accepted') is False and receipt.get('request_id') == request_id
    return {**record, 'state': 'FAILED' if rejected else 'UNKNOWN', 'proven_unsubmitted': rejected,
            'reason': 'NATIVE_SEND_NOT_VERIFIED'}


def private_group_verified(notifications, runner=subprocess.run):
    """Read the current membership before each private group delivery. Never fall back to DM."""
    if (notifications.get('enabled') is not True or notifications.get('feishu_target') != 'private_group'
            or channel_config_error(notifications, 'feishu')):
        return False
    chat = notifications['feishu_chat_id']
    owner, app = notifications['owner_open_id'], notifications['feishu_app_id']

    def read(*args):
        result = invoke(['lark-cli', 'im', *args, '--chat-id', chat, '--as', 'bot'], runner)
        body = envelope(result)
        if (result.returncode or body.get('ok') is not True or body.get('identity') != 'bot'
                or not isinstance(body.get('data'), dict)):
            return {}
        return body['data']

    try:
        identity = invoke(['lark-cli', 'auth', 'status', '--json'], runner)
        if identity.returncode or envelope(identity).get('appId') != app:
            return False
        info = read('chats', 'get', '--user-id-type', 'open_id')
        if (info.get('chat_type') != 'private' or info.get('chat_mode') != 'group'
                or info.get('external') is not False or info.get('chat_status') != 'normal'
                or info.get('owner_id_type') != 'open_id' or info.get('owner_id') != owner
                or str(info.get('agent_count')) != '0' or str(info.get('bot_count')) != '1'
                or str(info.get('user_count')) != '1'):
            return False
        members = read('+chat-members-list', '--member-id-type', 'open_id', '--page-all')
        users, bots = members.get('users'), members.get('bots')
        return (members.get('chat_id') == chat and members.get('has_more') is False
                and not members.get('truncations') and members.get('user_total') == 1
                and members.get('bot_total') == 1 and isinstance(users, list) and len(users) == 1
                and isinstance(bots, list) and len(bots) == 1 and isinstance(users[0], dict)
                and users[0].get('member_id') == owner and isinstance(bots[0], dict)
                and bots[0].get('app_id') == app)
    except (OSError, subprocess.TimeoutExpired):
        return False


def deliver(record, notifications, runner, started):
    event = record['event']
    if record['channel'] == 'desktop' and notifications['desktop']['backend'] == 'native':
        return native_delivery(record, notifications['desktop'], runner, started)
    if record['channel'] == 'desktop':
        argv = ['osascript', '-e', SCRIPT, '--', event['message'], event['title'], notifications['desktop']['sound']]
    else:
        if notifications.get('feishu_target') == 'private_group':
            if not private_group_verified(notifications, runner):
                return {**record, 'state': 'GROUP_CHECK_BLOCKED', 'proven_unsubmitted': True,
                        'reason': 'PRIVATE_GROUP_NOT_VERIFIED'}
            target = ['--chat-id', record['feishu_chat_id']]
        else:
            target = ['--user-id', record['owner_open_id']]
        argv = ['lark-cli', 'im', '+messages-send', '--as', 'bot', *target,
                '--text', event['message'], '--idempotency-key', record['idempotency_key']]
    started()
    try:
        result = invoke(argv, runner)
    except FileNotFoundError:
        return {**record, 'state': 'FAILED', 'proven_unsubmitted': True, 'reason': 'EXECUTABLE_NOT_FOUND'}
    except (subprocess.TimeoutExpired, OSError):
        return {**record, 'state': 'UNKNOWN', 'reason': 'DISPATCH_OUTCOME_UNKNOWN_VERIFY_ORIGINAL'}
    if record['channel'] == 'desktop':
        return {**record, 'state': 'DISPATCHED_NOT_PROVEN_VISIBLE' if result.returncode == 0 else 'UNKNOWN',
                'exit_code': result.returncode}
    body = envelope(result)
    data = body.get('data')
    if result.returncode == 0 and body.get('ok') is True and body.get('identity') == 'bot' and isinstance(data, dict):
        message_id = data.get('message_id')
        if isinstance(message_id, str) and re.fullmatch(r'om_[A-Za-z0-9]+', message_id):
            matched = data.get('chat_id') == notifications['feishu_chat_id']
            return {**record, 'state': 'SENT' if matched else 'SEND_TARGET_UNVERIFIED', 'message_id': message_id}
    error = body.get('error')
    rejected = (result.returncode != 0 and body.get('ok') is False and isinstance(error, dict) and
                error.get('type') == 'authorization' and error.get('code') == 99991672)
    return {**record, 'state': 'FAILED' if rejected else 'UNKNOWN', 'proven_unsubmitted': rejected,
            'reason': 'SCOPE_REJECTED' if rejected else 'NO_VERIFIABLE_SEND_RECEIPT', 'exit_code': result.returncode}


def message_matches(body, message_id, expected, chat_id, app_id):
    if body.get('ok') is not True or body.get('identity') != 'bot':
        return False
    data = body.get('data')
    if not isinstance(data, dict):
        return False
    items = data.get('messages', data.get('items'))
    if not isinstance(items, list):
        return False
    matches = [i for i in items if isinstance(i, dict) and i.get('message_id') == message_id]
    if len(matches) != 1:
        return False
    item = matches[0]
    sender = item.get('sender')
    if (item.get('chat_id') != chat_id or item.get('deleted') is not False or item.get('msg_type') != 'text' or
            not isinstance(sender, dict) or sender.get('sender_type') != 'app' or sender.get('id_type') != 'app_id' or
            sender.get('id') != app_id):
        return False
    body_field = item.get('body')
    content = item.get('content', body_field.get('content') if isinstance(body_field, dict) else None)
    if isinstance(content, str):
        if content == expected:
            return True
        try:
            content = json.loads(content)
        except ValueError:
            return False
    return isinstance(content, dict) and content.get('text') == expected


def summary(channels):
    states = [r['state'] for r in channels.values()]
    good = {'SENT', 'VERIFIED_CONTENT', 'DISPATCHED_NOT_PROVEN_VISIBLE', 'REQUEST_ACCEPTED_NOT_PROVEN_VISIBLE',
            'RECORDED_IN_NOTIFICATION_CENTER_NOT_PROVEN_VISIBLE'}
    if all(s in good for s in states):
        return 'DISPATCH_RECORDED_VISIBILITY_UNPROVEN'
    if all(s == 'QUIET_HOURS' for s in states):
        return 'QUIET_HOURS'
    if all(s in good or s == 'QUIET_HOURS' for s in states):
        return 'PARTIAL_QUIET_HOURS'
    if any(s in good for s in states):
        return 'PARTIAL_FAILURE'
    return 'UNRESOLVED'


def fault_path(root):
    return Path(root) / 'media/runtime/notifications/ledger-faults.jsonl'


def note_fault(root, event, channel, operation, record):
    # Independent health signal only. It cannot authorize a send or replace the ledger.
    fault = {'timestamp': datetime.now(TZ).isoformat(), 'event_key': fingerprint(event), 'channel': channel,
             'release_date': event['release_date'], 'checkpoint': event['checkpoint'], 'issue_code': event['issue_code'],
             'operation': operation, 'state': 'ALERT_LEDGER_UNAVAILABLE', 'verify_original_only': True}
    if record:
        for name in ('idempotency_key', 'message_id', 'request_id'):
            if record.get(name):
                fault[name] = record[name]
    raw = json.dumps(fault, ensure_ascii=False) + '\n'
    print(raw.rstrip(), file=sys.stderr)
    try:
        path = fault_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a', encoding='utf-8') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        fault['health_file'] = str(path)
    except OSError:
        fault['health_file_failed'] = True
    return fault


def fault_message_id(root, event, record):
    if not record.get('dispatch_started') or record.get('message_id'):
        return record.get('message_id')
    try:
        with fault_path(root).open() as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            for line in handle:
                entry = json.loads(line)
                if (entry.get('operation') == 'dispatch' and entry.get('event_key') == fingerprint(event) and
                        entry.get('channel') == 'feishu' and entry.get('idempotency_key') == record['idempotency_key'] and
                        isinstance(entry.get('message_id'), str) and re.fullmatch(r'om_[A-Za-z0-9]+', entry['message_id'])):
                    return entry['message_id']
    except FileNotFoundError:
        pass
    return None


def dispatch(event, config, root=ROOT, runner=subprocess.run, live=False, resume_permission=False):
    default_program = config.get('destination', {}).get('program_id') or LOCAL_PROGRAM_ID
    event = normalize(event, default_program)
    notifications = config.get('notifications', {})
    if notifications.get('enabled') is not True:
        return {'status': 'DISABLED', 'external_send': False}
    if not live:
        return {'status': 'DRY_RUN', 'external_send': False, 'event_key': fingerprint(event), 'event': event,
                'channels': list(CHANNELS), 'config_errors': {c: e for c in CHANNELS if (e := channel_config_error(notifications, c))}}
    # A temporary pre-audit outage belongs to the worker. The 17:00 check is independent.
    now = datetime.now(TZ)
    if (event['issue_code'] == 'NATIVE_BROWSER_UNAVAILABLE'
            and event['checkpoint'] in ('15:00', 'owner_incident')
            and 15 <= now.hour < 17
            and (date.fromisoformat(event['release_date']) - now.date()).days == 1):
        return {'status': 'INTERNAL_RETRY', 'external_send': False, 'event_key': fingerprint(event)}
    channels = {}
    external_send = False
    for channel in CHANNELS:
        record = None
        try:
            if quiet_hours():
                channels[channel] = record_quiet(root, event, channel, None)
                continue
            error = channel_config_error(notifications, channel)
            if error:
                channels[channel] = {'state': 'BLOCKED_CONFIG', 'reason': error}
                continue
            with channel_lock(root, channel) as acquired:
                if not acquired:
                    channels[channel] = {'state': 'CHANNEL_BUSY', 'external_send': False}
                    continue
                record, claimed = reserve(root, event, channel, notifications, resume_permission, default_program)
                if claimed:
                    def started():
                        nonlocal external_send
                        if quiet_hours():
                            raise QuietHours
                        record['dispatch_started'] = True
                        persist(root, 'RESULT', record)
                        if quiet_hours():
                            raise QuietHours
                        external_send = True
                    try:
                        record = deliver(record, notifications, runner, started)
                    except QuietHours:
                        channels[channel] = record_quiet(root, event, channel, record)
                        continue
                    persist(root, 'RESULT', record)
                channels[channel] = record
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
            channels[channel] = note_fault(root, event, channel, 'dispatch', record)
            channels[channel]['error_class'] = type(exc).__name__
    return {'status': summary(channels), 'external_send': external_send, 'channels': channels}


def reconcile_record(record, channel, notifications, root, event, runner):
    record = original_outcome(record)
    # A migration permits reading the original DM receipt only. Never retry across chats.
    if (channel == 'feishu' and notifications.get('feishu_target') == 'private_group'
            and notifications.get('previous_dm_chat_id') and record.get('feishu_target', 'direct') == 'direct'):
        notifications = {**notifications, 'feishu_target': 'direct',
                         'feishu_chat_id': notifications['previous_dm_chat_id']}
    if not binding_matches(record, notifications, channel):
        return {**record, 'state': 'BINDING_MISMATCH', 'deduplicated': True}
    if channel == 'desktop':
        if (record.get('desktop_binding') or {}).get('backend') != 'native' or not record.get('dispatch_started') or record.get('proven_unsubmitted'):
            return record
        request_id = record.get('request_id') or record.get('idempotency_key')
        if not isinstance(request_id, str) or not request_id:
            return record
        try:
            result = invoke([notifications['desktop']['executable'], '--verify-delivered', request_id], runner)
            receipt = envelope(result)
            matched = (result.returncode == 0 and receipt.get('request_id') == request_id and
                       type(receipt.get('recorded_in_notification_center')) is bool)
        except (OSError, subprocess.TimeoutExpired):
            matched = False
        recorded = receipt['recorded_in_notification_center'] if matched else None
        state = 'RECORDED_IN_NOTIFICATION_CENTER_NOT_PROVEN_VISIBLE' if recorded else record['state']
        return {**record, 'state': state, 'request_id': request_id, 'recorded_in_notification_center_now': recorded,
                'visible_banner_verified': False, 'desktop_readback': 'VERIFIED' if matched else 'UNRESOLVED'}
    message_id = fault_message_id(root, event, record)
    if not message_id:
        return record
    try:
        result = invoke(['lark-cli', 'im', '+messages-mget', '--as', 'bot', '--message-ids', message_id, '--no-reactions'], runner)
        if result.returncode != 0:
            state = 'RECONCILIATION_UNRESOLVED'
        elif message_matches(envelope(result), message_id, record['event']['message'], notifications['feishu_chat_id'], notifications['feishu_app_id']):
            state = 'VERIFIED_CONTENT'
        else:
            state = 'CONTENT_MISMATCH'
    except (OSError, subprocess.TimeoutExpired):
        state = 'RECONCILIATION_UNRESOLVED'
    return {**record, 'state': state, 'message_id': message_id, 'feishu_app_id': notifications['feishu_app_id'],
            'feishu_chat_id': notifications['feishu_chat_id'], 'verified_original_target_sender_content': state == 'VERIFIED_CONTENT'}


def reconcile(event, config, root=ROOT, runner=subprocess.run, live=False):
    default_program = config.get('destination', {}).get('program_id') or LOCAL_PROGRAM_ID
    event = normalize(event, default_program)
    notifications = config.get('notifications', {})
    if notifications.get('enabled') is not True:
        return {'status': 'DISABLED', 'external_send': False}
    channels = {}
    for channel in CHANNELS:
        record = None
        if not live:
            with connect(root) as db:
                prior, _, conflict = incident_bindings(db, fingerprint(event), event, channel, default_program)
                channels[channel] = conflict or prior or {'state': 'NOT_ATTEMPTED'}
            continue
        error = channel_config_error(notifications, channel)
        if error:
            channels[channel] = {'state': 'BLOCKED_CONFIG', 'reason': error}
            continue
        try:
            with channel_lock(root, channel) as acquired:
                if not acquired:
                    channels[channel] = {'state': 'CHANNEL_BUSY', 'external_send': False}
                    continue
                with connect(root) as db:
                    record, _, conflict = incident_bindings(db, fingerprint(event), event, channel, default_program)
                if conflict:
                    channels[channel] = conflict
                    continue
                if record is None:
                    channels[channel] = {'state': 'NOT_ATTEMPTED'}
                    continue
                checked = reconcile_record(record, channel, notifications, root, event, runner)
                if checked != record and checked['state'] != 'BINDING_MISMATCH':
                    persist(root, 'RECONCILED', checked)
                channels[channel] = checked
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
            channels[channel] = note_fault(root, event, channel, 'reconcile', record)
            channels[channel]['error_class'] = type(exc).__name__
    return {'status': summary(channels) if live else 'DRY_RUN', 'external_send': False, 'channels': channels}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['dispatch', 'reconcile', 'check-group'], nargs='?', default='dispatch')
    parser.add_argument('--event', type=Path)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--resume-permission', action='store_true', help='Resume an original native permission block only.')
    args = parser.parse_args()
    try:
        if args.command != 'check-group' and not args.event:
            parser.error('--event is required for dispatch and reconcile')
        from podcast_daily import publication_config
        config = publication_config(ROOT)
        if args.command == 'check-group':
            target = config.get('notifications', {})
            verified = args.live and not quiet_hours() and private_group_verified(target) and not quiet_hours()
            print(json.dumps({'verified': verified, 'chat_id': target.get('feishu_chat_id') if verified else None}))
            return 0 if verified else 2
        event = json.loads(args.event.read_text())
        operation = reconcile if args.command == 'reconcile' else dispatch
        kwargs = {'resume_permission': args.resume_permission} if args.command == 'dispatch' else {}
        result = operation(event, config, live=args.live, **kwargs)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result['status'] in {'DRY_RUN', 'DISABLED', 'INTERNAL_RETRY', 'QUIET_HOURS', 'PARTIAL_QUIET_HOURS',
                                         'DISPATCH_RECORDED_VISIBILITY_UNPROVEN'} else 2
    except (AlertError, ValueError, TypeError, KeyError, sqlite3.Error, OSError):
        print(json.dumps({'status': 'ALERT_BLOCKED_INVALID_EVENT_CONFIG_OR_LEDGER',
                          'external_send': 'UNKNOWN' if args.live and args.command == 'dispatch' else False,
                          'verify_original_only': bool(args.live and args.command == 'dispatch')}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
