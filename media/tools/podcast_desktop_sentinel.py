"""Independent macOS desktop fallback for missing evening podcast checkpoint heartbeats.

Deploy next to the original signed notification helper in user Application Support.
Only --live may send. The clock, heartbeat files and helper cannot be overridden by CLI.
"""
import argparse
from datetime import datetime, time, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from time import monotonic
from zoneinfo import ZoneInfo

TZ = ZoneInfo('Asia/Shanghai')
HOURS = (17, 18, 21)
BUNDLE = 'org.example.podcast.notification-probe'
HELPER = Path('Podcast Alert.app/Contents/MacOS/notification_probe')
SUPPORT = Path.home() / 'Library/Application Support/PodcastWorkflow/evening-watch'


def quiet_hours(now):
    # Leave a minute for the asynchronous notification helper and client timeout.
    current = now.astimezone(TZ)
    return not (10, 0) <= (current.hour, current.minute) < (20, 59)


def current_slot(now):
    now = now.astimezone(TZ)
    for hour in reversed(HOURS):
        slot = datetime.combine(now.date(), time(hour), TZ)
        if now >= slot:
            return slot if now >= slot + timedelta(minutes=10) else None
    return None


def heartbeat(root, slot, now):
    path = root / 'heartbeats' / (slot.strftime('%Y-%m-%d-%H00') + '.json')
    try:
        with path.open(encoding='utf-8') as f:
            raw = f.read(2049)
        if len(raw) > 2048:
            return None
        body = json.loads(raw)
        nominal = datetime.fromisoformat(body['nominal'])
        observed = datetime.fromisoformat(body['observed_at'])
        if (nominal.tzinfo is None or observed.tzinfo is None or nominal != slot or
                not slot <= observed <= now or observed.astimezone(TZ).date() != slot.date()):
            return None
        status = body['status']
        if status == 'VERIFIED':
            return status, ''
        if body.get('channel') != 'desktop' or status not in ('NOTIFIED', 'NOTIFIED_UNKNOWN'):
            return None
        request = body.get('receipt_id') or body.get('request_id')
        if isinstance(request, str) and re.fullmatch(r'podcast-[A-Za-z0-9_-]{1,100}', request):
            return status, request
        if status == 'NOTIFIED_UNKNOWN':
            return status, ''
    except (OSError, UnicodeError, ValueError, KeyError, TypeError):
        pass
    return None


def read_helper(root, args, runner):
    try:
        result = runner([str(root / HELPER), *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        text=True, timeout=20, check=False)
        body = json.loads(result.stdout)
        if not isinstance(body, dict) or body.get('bundle_id') != BUNDLE:
            return None, {}
        return result.returncode, body
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None, {}


def mark(db, nominal, state):
    with db:
        db.execute('INSERT INTO notices(nominal,state) VALUES(?,?) ON CONFLICT(nominal) DO UPDATE SET state=excluded.state '
                   'WHERE notices.state != excluded.state', (nominal, state))


def primary_outcome(db, nominal, pulse, root, runner):
    row = db.execute('SELECT status,request_id FROM primary_pulses WHERE nominal=?', (nominal,)).fetchone()
    if row and row[0] in ('VERIFIED', 'NOTIFIED', 'PRIMARY_SYSTEM_RECORD_CONFIRMED'):
        return {'status': 'PRIMARY_HEARTBEAT_PRESENT', 'primary_status': row[0], 'visible_banner_verified': False}
    if pulse:
        if row and row[1] and pulse[0] == 'NOTIFIED_UNKNOWN' and pulse[1] != row[1]:
            pulse = row  # An uncertain submission can only be reconciled against its original request.
        if pulse != row:
            db.execute('INSERT OR REPLACE INTO primary_pulses VALUES(?,?,?)', (nominal, *pulse))
        row = pulse
    if not row:
        return None
    db.commit()
    status, request = row
    if status != 'NOTIFIED_UNKNOWN':
        return {'status': 'PRIMARY_HEARTBEAT_PRESENT', 'primary_status': status, 'visible_banner_verified': False}
    if not request:
        return {'status': 'PRIMARY_UNKNOWN_NO_ID'}
    rc, reply = read_helper(root, ['--verify-delivered', request], runner)
    matched = rc == 0 and reply.get('request_id') == request and reply.get('recorded_in_notification_center') is True
    if matched:
        with db:
            db.execute("UPDATE primary_pulses SET status='PRIMARY_SYSTEM_RECORD_CONFIRMED' WHERE nominal=? AND status='NOTIFIED_UNKNOWN' AND request_id=?", (nominal, request))
    return {'status': 'PRIMARY_SYSTEM_RECORD_CONFIRMED' if matched else 'PRIMARY_UNKNOWN_VERIFY_ORIGINAL',
            'primary_request_id': request, 'visible_banner_verified': False}


def tick(root, now, live=False, runner=subprocess.run, *, clock=None):
    # The CLI reads wall time again after I/O, including sleep and wake.
    if clock is None:
        start = monotonic()

        def clock():
            return now + timedelta(seconds=monotonic() - start)

    now = now.astimezone(TZ)
    slot = current_slot(now)
    out = {'observed_at': now.isoformat(timespec='seconds'), 'external_send_attempted': False}
    if slot is None:
        return {**out, 'status': 'NO_DUE_CHECKPOINT'}
    nominal = slot.isoformat()
    request_id = 'podcast-desktop-sentinel-' + slot.strftime('%Y%m%d-%H00')
    out.update({'nominal': nominal, 'request_id': request_id})
    pulse = heartbeat(root, slot, now)
    if not live:
        return {**out, 'status': 'PRIMARY_HEARTBEAT_DRY_RUN' if pulse else 'MISSING_HEARTBEAT_DRY_RUN'}
    # An atomic claim is durable before --send. A later worker can only read this request.
    with sqlite3.connect(root / 'sentinel.sqlite3', timeout=4) as db:
        db.execute('CREATE TABLE IF NOT EXISTS notices(nominal TEXT PRIMARY KEY,state TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS primary_pulses(nominal TEXT PRIMARY KEY,status TEXT NOT NULL,request_id TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS submission_counts(nominal TEXT PRIMARY KEY, attempts INTEGER NOT NULL)')
        db.execute('BEGIN IMMEDIATE')
        handled = primary_outcome(db, nominal, pulse, root, runner)
        if handled:
            return {**out, **handled}
        row = db.execute('SELECT state FROM notices WHERE nominal=?', (nominal,)).fetchone()
        state = row[0] if row else ''
        if state in ('SUBMISSION_STARTED', 'SUBMISSION_ACCEPTED'):
            db.commit()
            rc, reply = read_helper(root, ['--verify-delivered', request_id], runner)
            matched = (rc == 0 and reply.get('request_id') == request_id and reply.get('recorded_in_notification_center') is True)
            if matched:
                mark(db, nominal, 'SYSTEM_RECORD_CONFIRMED')
            return {**out, 'status': 'SYSTEM_RECORD_CONFIRMED' if matched else state,
                    'visible_banner_verified': False}
        count = db.execute('SELECT attempts FROM submission_counts WHERE nominal=?', (nominal,)).fetchone()
        attempts = count[0] if count else int(state == 'SUBMISSION_REJECTED')
        if state == 'SYSTEM_RECORD_CONFIRMED' or (state == 'SUBMISSION_REJECTED' and attempts >= 3):
            return {**out, 'status': state, 'visible_banner_verified': False}

        def quiet_result():
            # A missing heartbeat is evidence, never a delivery receipt. Keep prior failures.
            db.execute('INSERT OR IGNORE INTO notices VALUES(?,?)', (nominal, 'QUIET_HOURS_MISSING_HEARTBEAT'))
            return {**out, 'status': 'QUIET_HOURS_MISSING_HEARTBEAT', 'visible_banner_verified': False}

        if quiet_hours(now):
            return quiet_result()
        rc, settings = read_helper(root, ['--settings'], runner)
        if rc != 0 or settings.get('authorization') != 'authorized' or settings.get('alert_setting') != 2:
            blocked = (rc == 0 and settings.get('authorization') in ('authorized', 'provisional', 'denied', 'notDetermined'))
            state = 'BLOCKED_BY_HUMAN' if blocked else 'NATIVE_SETTINGS_UNVERIFIED'
            mark(db, nominal, state)
            return {**out, 'status': state, 'authorization': settings.get('authorization')}
        # Preflight may take several seconds. Recheck the pulse immediately before claiming.
        current = clock()
        if quiet_hours(current):
            return quiet_result()
        if current_slot(current) != slot:
            return {**out, 'status': 'CHECKPOINT_EXPIRED_DURING_PREFLIGHT'}
        handled = primary_outcome(db, nominal, heartbeat(root, slot, current), root, runner)
        if handled:
            return {**out, **handled}
        db.execute('INSERT OR REPLACE INTO submission_counts VALUES(?,?)', (nominal, attempts + 1))
        mark(db, nominal, 'SUBMISSION_STARTED')
        title = '播客晚间检查缺少回执'
        message = slot.strftime('%m月%d日 %H:%M') + ' 的检查尚无核验或通知回执。请查看次晨 07:00 单集的预约状态。'
        current = clock()
        if quiet_hours(current) or current_slot(current) != slot:
            # The durable claim can cross 21:00. Undo only our unsent claim, never a receipt.
            db.execute('BEGIN IMMEDIATE')
            removed = db.execute("DELETE FROM notices WHERE nominal=? AND state='SUBMISSION_STARTED'", (nominal,))
            if removed.rowcount:
                if state:
                    db.execute('INSERT INTO notices VALUES(?,?)', (nominal, state))
                if count:
                    db.execute('UPDATE submission_counts SET attempts=? WHERE nominal=?', (attempts, nominal))
                else:
                    db.execute('DELETE FROM submission_counts WHERE nominal=?', (nominal,))
            if quiet_hours(current):
                return quiet_result()
            return {**out, 'status': 'CHECKPOINT_EXPIRED_DURING_PREFLIGHT'}
        rc, reply = read_helper(root, ['--send', request_id, title, message], runner)
        state = 'SUBMISSION_STARTED'
        if rc == 0 and reply.get('request_id') == request_id and reply.get('submission_accepted') is True:
            state = 'SUBMISSION_ACCEPTED'
        elif rc == 2 and reply.get('status') == 'BLOCKED_BY_HUMAN':
            state = 'BLOCKED_BY_HUMAN'  # Helper explicitly stopped before submitting a request.
        elif reply.get('request_id') == request_id and reply.get('submission_accepted') is False:
            state = 'SUBMISSION_REJECTED'
        with db:
            # A concurrent readback may already have proven delivery.
            db.execute('UPDATE notices SET state=? WHERE nominal=? AND state=?', (state, nominal, 'SUBMISSION_STARTED'))
            state = db.execute('SELECT state FROM notices WHERE nominal=?', (nominal,)).fetchone()[0]
        return {**out, 'status': state, 'external_send_attempted': True, 'visible_banner_verified': False}


def save_last_tick(root, result):
    with tempfile.NamedTemporaryFile('w', dir=root, prefix='.tick-', delete=False) as f:
        temporary = f.name
        try:
            json.dump(result, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
            os.replace(temporary, root / 'last-tick.json')
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    args = parser.parse_args()
    now = datetime.now(TZ)
    try:
        result = tick(SUPPORT, now, args.live, clock=lambda: datetime.now(TZ))
    except (sqlite3.Error, OSError, ValueError) as error:
        result = {'status': 'SENTINEL_ERROR', 'observed_at': now.isoformat(), 'error_class': type(error).__name__}
    if args.live:
        save_last_tick(SUPPORT, result)
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result['status'] == 'SENTINEL_ERROR' else 0


if __name__ == '__main__':
    sys.exit(main())
