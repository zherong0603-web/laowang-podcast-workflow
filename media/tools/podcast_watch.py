"""Supervise evening podcast audits. This entry point cannot create episodes or audio."""
import argparse
import json
import os
import tempfile
from time import sleep
import sqlite3
import subprocess
from datetime import datetime, time, timedelta, date
from pathlib import Path

import podcast_alert as alerts
import podcast_daily as daily

ROOT, TZ = daily.ROOT, daily.TZ
EVENING = (17, 18, 21)
MAIN = ((6, 0), (7, 0), (10, 0), (15, 0), (17, 0), (18, 0), (21, 0))
AUDIT = 'PODCAST_EVENING_CHECK'
STAMP = '次晨预约实核日'


def role(triggered, current, guard=False):
    if triggered.tzinfo is None or current.tzinfo is None:
        raise ValueError('TIMEZONE_REQUIRED')
    trigger = triggered.astimezone(TZ)
    now = current.astimezone(TZ)
    times = [datetime.combine(trigger.date(), time(h, m), TZ)
             for h, m in (((6, 55),) if guard else MAIN)]
    due = min(times, key=lambda t: abs(t - trigger))
    if not due - timedelta(minutes=8) <= trigger < due + timedelta(minutes=35):
        return {'status': 'OUTSIDE_TRIGGER_SLOT'}
    if now >= due + timedelta(minutes=35):
        return {'status': 'MISSED_CHECKPOINT', 'nominal': due.isoformat()}
    return {'status': 'WAIT_UNTIL_NOMINAL' if now < due else 'DUE',
            'nominal': due.isoformat(), 'checkpoint': due.strftime('%H:%M'),
            'wait_seconds': max(0, (due - now).total_seconds())}


def due_slots(now, first_day):
    day = first_day
    while day <= now.date():
        for hour in EVENING:
            slot = datetime.combine(day, time(hour), TZ)
            if now >= slot + timedelta(minutes=8):
                yield slot
        day += timedelta(days=1)


def gaps(root, slots, now, live):
    """Log missed past checkpoints once, with the actual discovery time."""
    if not slots:
        return []
    with alerts.connect(root, writable=live) as db:
        if live:
            db.execute('BEGIN IMMEDIATE')
        known = {r[0] for r in db.execute('SELECT DISTINCT story_id FROM events WHERE event_type=?', (AUDIT,))}
        missing = [s.isoformat() for s in slots if s.isoformat() not in known]
        if live:
            for item in missing:
                evidence = json.dumps({'status': 'MISSED_CHECKPOINT', 'nominal': item,
                                       'observed_at': now.isoformat()})
                db.execute('INSERT INTO events(event_type,story_id,evidence,created_at) VALUES(?,?,?,?)',
                           (AUDIT, item, evidence, now.isoformat()))
        return missing


def previous(root, slot):
    with daily.read_db(root) as db:
        row = db.execute('SELECT evidence FROM events WHERE event_type=? AND story_id=? '
                         'ORDER BY event_id DESC LIMIT 1', (AUDIT, slot.isoformat())).fetchone()
    return json.loads(row[0]) if row else {}


def record(root, slot, result):
    with alerts.connect(root, writable=True) as db:
        db.execute('INSERT INTO events(event_type,story_id,evidence,created_at) VALUES(?,?,?,?)',
                   (AUDIT, slot.isoformat(), json.dumps(result, ensure_ascii=False),
                    datetime.now(TZ).isoformat()))


def schedule_ok(state, prod, slot, now):
    if not prod.get('release_package_sha256') or not state.get('receipt_verified'):
        return False
    if (state.get('publication_status') != 'SCHEDULED' or
            state.get('release_package_sha256') != prod['release_package_sha256'] or
            state.get('edition_id') != prod.get('edition_id') or
            state.get('release_at') != datetime.combine(slot.date() + timedelta(days=1), time(7), TZ).isoformat()):
        return False
    try:
        observed = datetime.fromisoformat(state['receipt_observed_at'])
        return observed.tzinfo is not None and slot <= observed <= now
    except (KeyError, TypeError, ValueError):
        return False


def cloud_stamp(root, prod, now, config):
    review = config['review']
    args = ['--as', 'user', '--base-token', review['base_token'], '--table-id', review['table_id'],
            '--record-id', prod['base_record_id'], '--format', 'json']
    def read():
        page = daily.lark_read(['base', '+record-get'] + args, root)['data']
        if page['record_id_list'] != [prod['base_record_id']] or len(page['data']) != 1:
            raise ValueError('ORIGINAL_BASE_ROW_REQUIRED')
        fields = dict(zip(page['fields'], page['data'][0]))
        if fields.get('版本') != prod['edition_id'] or STAMP not in fields:
            raise ValueError('ORIGINAL_EDITION_OR_STAMP_FIELD_MISSING')
        return fields[STAMP]
    def same_date(value):
        if not value:
            return False
        return datetime.fromisoformat(value).astimezone(TZ).date() == now.date()
    if not same_date(read()):
        daily.lark_read(['base', '+record-upsert'] + args +
                        ['--json', json.dumps({STAMP: now.isoformat(timespec='minutes')}, ensure_ascii=False)], root)
        # Base can briefly return the previous revision. Retry only the read.
        for delay in (0, 2, 4):
            if delay:
                sleep(delay)
            if same_date(read()):
                return
        raise ValueError('CLOUD_CHECKPOINT_READBACK_PENDING')


def inspect(root, slot, now):
    report = daily.daily_audit(slot.date().isoformat(), root)
    prod = report['checks']['next_day_production']
    target = report['next_release_date']
    try:
        state = daily.schedule_state(target, root)
    except (sqlite3.Error, ValueError, OSError, daily.GateError):
        state = {}
    ok = schedule_ok(state, prod, slot, now)
    return {'target': target, 'checks': report['checks'], 'fresh_native_receipt': ok,
            'state': {key: state.get(key) for key in ('publication_status', 'remote_episode_id',
                      'receipt_sha256', 'receipt_observed_at', 'release_at')},
            'next_ok': prod['status'] == 'LOCAL_EVIDENCE_PRESENT' and ok}


def event_for(result, slot, config):
    prod = result['checks']['next_day_production']
    program = config.get('destination', {}).get('program_title') or '播客'
    # Feishu delivers only the body, so it must carry the booking result.
    if result['fresh_native_receipt']:
        title = f'《{program}》明早7点已约好'
        text = '明早7点的播客已约好。'
        text += '飞书记录还没核实。' if result.get('cloud_error') else '稿件和音频还没核齐。'
    else:
        title = f'《{program}》明早7点预约还没确认'
        text = '明早7点的播客预约还没确认。'
        text += '稿件和音频还没核齐。' if prod['status'] != 'LOCAL_EVIDENCE_PRESENT' else '可能无法准时播出。'
    return {'checkpoint': slot.strftime('%H:%M'), 'release_date': result['target'],
            'issue_code': 'EVENING_ARCHIVE_PENDING' if result['fresh_native_receipt'] else 'EVENING_RELEASE_NOT_CONFIRMED',
            'title': title, 'message': text,
            **{k: prod[k] for k in ('edition_id', 'base_record_id') if prod.get(k)}}


def export_pulse(slot, now, result, desktop=None, directory=None):
    """Export only checkpoint health; the separate desktop process cannot access the project."""
    if slot.date() != now.date():
        return
    fields = {'nominal': slot.isoformat(), 'observed_at': now.isoformat()}
    if result in ('VERIFIED', 'RECOVERED_LATE'):
        fields['status'] = 'VERIFIED'
    elif desktop and desktop.get('request_id') and desktop.get('state') in {
            'REQUEST_ACCEPTED_NOT_PROVEN_VISIBLE', 'RECORDED_IN_NOTIFICATION_CENTER_NOT_PROVEN_VISIBLE'}:
        fields.update(status='NOTIFIED', channel='desktop', receipt_id=desktop['request_id'])
    elif desktop and desktop.get('dispatch_started') and not desktop.get('proven_unsubmitted'):
        request_id = desktop.get('request_id') or desktop.get('idempotency_key')
        if not request_id:
            return
        fields.update(status='NOTIFIED_UNKNOWN', channel='desktop', receipt_id=request_id)
    else:
        return
    directory = directory or Path.home() / 'Library/Application Support/PodcastWorkflow/evening-watch/heartbeats'
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = directory / (slot.strftime('%Y-%m-%d-%H%M') + '.json')
    with tempfile.NamedTemporaryFile(mode='w', dir=directory, delete=False) as tmp:
        json.dump(fields, tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        os.replace(tmp.name, dest)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def check(root, slot, now, live, watchdog=False):
    config = daily.publication_config(root)
    if now < slot or slot.hour not in EVENING or slot.minute or slot.second or slot.microsecond:
        return {'status': 'NOT_DUE'}
    old = previous(root, slot)
    if watchdog and slot.date() < now.date():
        # A missed evening is historical. Recheck today's release separately at 10.
        if old:
            return old
        gaps(root, [slot], now, live)
        return previous(root, slot) or {'status': 'MISSED_CHECKPOINT', 'nominal': slot.isoformat()}
    if watchdog and old.get('status') in ('VERIFIED', 'RECOVERED_LATE') and not old.get('recovery_pending'):
        return old
    result = inspect(root, slot, now)
    if result['next_ok'] and slot.hour in (18, 21) and live and slot.date() == now.date():
        try:
            cloud_stamp(root, result['checks']['next_day_production'], now, config)
        except (KeyError, ValueError, daily.GateError, OSError, subprocess.SubprocessError) as error:
            result['cloud_error'] = type(error).__name__
    result['status'] = 'VERIFIED' if result['next_ok'] and not result.get('cloud_error') else 'NEEDS_ATTENTION'
    result['observed_at'] = now.isoformat()
    if result['status'] == 'VERIFIED':
        captured = datetime.fromisoformat(result['state']['receipt_observed_at'])
        if captured >= slot + timedelta(minutes=35):
            result['status'] = 'RECOVERED_LATE'
    if not live:
        return result
    prior = old
    if not prior or prior.get('status') == 'MISSED_CHECKPOINT':
        if slot.hour == 18:
            prior = previous(root, slot.replace(hour=17))
    event = None
    if result['status'] == 'NEEDS_ATTENTION':
        event = event_for(result, slot, config)
        # Reuse the original outbox for an ongoing outage, including its per-channel receipts.
        if (slot.hour == 18 and prior.get('status') == 'NEEDS_ATTENTION'
                and prior.get('fresh_native_receipt') is False and not result['fresh_native_receipt']
                and prior.get('target') == result['target']
                and prior.get('checks', {}).get('next_day_production', {}).get('edition_id') in (None, event.get('edition_id'))
                and prior.get('notification_checkpoint') == '17:00'):
            event['checkpoint'] = '17:00'
        result['notification_checkpoint'] = event['checkpoint']
    elif (prior.get('recovery_pending') or
          (prior.get('status') == 'NEEDS_ATTENTION' and prior.get('fresh_native_receipt') is False
           and prior.get('target') == result['target']
           and any(state in {'VERIFIED_CONTENT', 'SENT', 'REQUEST_ACCEPTED_NOT_PROVEN_VISIBLE',
                             'RECORDED_IN_NOTIFICATION_CENTER_NOT_PROVEN_VISIBLE', 'DISPATCHED_NOT_PROVEN_VISIBLE'}
                   for state in prior.get('notification', {}).values()))):
        origin = prior.get('notification_checkpoint', slot.strftime('%H:%M'))
        result['notification_checkpoint'] = origin
        event = {'checkpoint': 'owner_incident', 'release_date': result['target'],
                 'issue_code': 'RECOVERED_' + origin.replace(':', '') + '_' + result['state']['remote_episode_id'].upper(),
                 'title': '播客预约已确认', 'message': '明早7点的播客已约好。'}
    desktop = None
    if event is not None:
        if config['notifications'].get('enabled'):
            wants_resume = True
            if old.get('notification', {}).get('desktop') == 'BLOCKED_BY_HUMAN':
                settings = config['notifications'].get('desktop', {})
                try:
                    probe = subprocess.run([settings['executable'], '--settings'], capture_output=True,
                                           text=True, timeout=20, check=True)
                    wants_resume = json.loads(probe.stdout).get('authorization') == 'authorized'
                except (KeyError, OSError, ValueError, subprocess.SubprocessError):
                    wants_resume = False
            sent = alerts.dispatch(event, config, root=root, live=True, resume_permission=wants_resume)
            checked = alerts.reconcile(event, config, root=root, live=True)
            desktop = checked.get('channels', {}).get('desktop') or sent.get('channels', {}).get('desktop')
            result['notification'] = {c: r.get('state') for c, r in checked.get('channels', {}).items()}
            for channel, item in sent.get('channels', {}).items():
                if result['notification'].get(channel) in (None, 'NOT_ATTEMPTED'):
                    result['notification'][channel] = item['state']
        else:
            result['notification'] = {'desktop': 'DISABLED', 'feishu': 'DISABLED'}
        if result['next_ok'] and result['status'] != 'NEEDS_ATTENTION':
            result['recovery_pending'] = (result['notification'].get('feishu') != 'VERIFIED_CONTENT' or
                                          result['notification'].get('desktop') not in {
                                              'RECORDED_IN_NOTIFICATION_CENTER_NOT_PROVEN_VISIBLE', 'DISABLED'})
    export_pulse(slot, now, result['status'], desktop)
    if any(result.get(k) != old.get(k) for k in ('status', 'checks', 'state', 'notification', 'notification_checkpoint', 'cloud_error', 'recovery_pending')):
        record(root, slot, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    clock = commands.add_parser('role')
    clock.add_argument('--triggered-at', required=True)
    clock.add_argument('--guard', action='store_true')
    for name in ('tick', 'check'):
        sub = commands.add_parser(name)
        sub.add_argument('--live', action='store_true')
        if name == 'check':
            sub.add_argument('--nominal', required=True)
    args = parser.parse_args()
    now = datetime.now(TZ)
    if args.command == 'role':
        result = role(datetime.fromisoformat(args.triggered_at.replace('Z', '+00:00')), now, args.guard)
    else:
        config = daily.publication_config(ROOT)
        if args.command == 'tick':
            slots = list(due_slots(now, date.fromisoformat(config['notifications']['watch_start_date'])))
            missing = gaps(ROOT, slots[:-1], now, args.live)
            slot = slots[-1] if slots else None
        else:
            slot = datetime.fromisoformat(args.nominal)
            if slot.tzinfo is None:
                raise ValueError('TIMEZONE_REQUIRED')
            slot = slot.astimezone(TZ)
            if slot.date() != now.date():
                raise ValueError('USE_TICK_FOR_MISSED_DATES')
        result = check(ROOT, slot, now, args.live, args.command == 'tick') if slot else {'status': 'NO_DUE_CHECKPOINT'}
        if args.command == 'tick' and missing:
            result['missed_checkpoints_discovered'] = missing
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['status'] != 'NEEDS_ATTENTION' else 2


if __name__ == '__main__':
    raise SystemExit(main())
