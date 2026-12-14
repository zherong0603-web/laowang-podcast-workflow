"""Offline contracts for the independently installed desktop checkpoint sentinel."""
import concurrent.futures
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

import podcast_desktop_sentinel as sentinel


class SentinelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'heartbeats').mkdir()
        self.start = datetime(2030, 4, 26, 17, 0, tzinfo=sentinel.TZ)
        self.now = self.start + timedelta(minutes=10)
        self.calls = []
        self.permission = 'authorized'
        self.bundle = sentinel.BUNDLE
        self.recorded = False
        self.timeout = False

    def runner(self, argv, **kwargs):
        self.calls.append(argv[1:])
        response = {'authorization': self.permission, 'alert_setting': 2, 'bundle_id': self.bundle}
        if argv[1] == '--send':
            if self.timeout:
                raise subprocess.TimeoutExpired(argv, 20)
            response.update({'request_id': argv[2], 'submission_accepted': True})
        if argv[1] == '--verify-delivered':
            response.update({'request_id': argv[2], 'recorded_in_notification_center': self.recorded})
        return subprocess.CompletedProcess(argv, 0, json.dumps(response), '')

    def tick(self, now=None, **kwargs):
        return sentinel.tick(self.root, now or self.now, live=True, runner=kwargs.pop('runner', self.runner), **kwargs)

    def pulse(self, **fields):
        path = self.root / 'heartbeats' / '2030-04-26-1700.json'
        path.write_text(json.dumps({'nominal': self.start.isoformat(), 'observed_at': self.now.isoformat(), 'status': 'VERIFIED', **fields}))
        return path

    def test_checkpoint_grace_no_midnight_backfill_or_grace_leak(self):
        for day in (26, 27):
            for hour, minute, expected in [(0, 1, None), (16, 59, None), (17, 9, None), (17, 10, 17),
                    (18, 0, None), (18, 10, 18), (20, 59, 18), (21, 8, None), (21, 10, 21), (23, 59, 21)]:
                slot = sentinel.current_slot(self.start.replace(day=day, hour=hour, minute=minute))
                self.assertEqual(slot and (slot.day, slot.hour), (day, expected) if expected else None)
        self.assertEqual(self.tick(self.start)['status'], 'NO_DUE_CHECKPOINT')
        self.assertEqual(self.calls, [])
        self.assertFalse((self.root / 'sentinel.sqlite3').exists())

    def test_quiet_window_is_daily_in_shanghai(self):
        for day in range(7):
            for hour, minute, second, quiet in [(20, 58, 59, False), (20, 59, 0, True), (21, 0, 0, True),
                    (23, 59, 59, True), (0, 0, 0, True), (9, 59, 59, True), (10, 0, 0, False)]:
                local = (self.start + timedelta(days=day)).replace(hour=hour, minute=minute, second=second)
                self.assertEqual(sentinel.quiet_hours(local.astimezone(timezone.utc)), quiet, local)

    def test_quiet_missing_pulse_persists_without_claim_or_replay(self):
        slot = self.start.replace(hour=21)
        for now in (slot + timedelta(minutes=10), slot.replace(hour=23, minute=59)):
            result = self.tick(now.astimezone(timezone.utc))
            self.assertEqual(result['status'], 'QUIET_HOURS_MISSING_HEARTBEAT')
            self.assertFalse(result['external_send_attempted'])
            self.assertFalse(result['visible_banner_verified'])
        for hour in (0, 9, 10):
            self.assertEqual(self.tick(slot.replace(day=27, hour=hour))['status'], 'NO_DUE_CHECKPOINT')
        with sqlite3.connect(self.root / 'sentinel.sqlite3') as db:
            self.assertEqual(db.execute('SELECT * FROM notices').fetchall(),
                             [(slot.isoformat(), 'QUIET_HOURS_MISSING_HEARTBEAT')])
            self.assertEqual(db.execute('SELECT * FROM submission_counts').fetchall(), [])
        self.assertEqual(self.calls, [])
        (self.root / 'heartbeats' / '2030-04-26-2100.json').write_text(json.dumps({
            'nominal': slot.isoformat(), 'observed_at': now.isoformat(), 'status': 'VERIFIED'}))
        self.assertEqual(self.tick(now)['primary_status'], 'VERIFIED')
        self.assertEqual(self.calls, [])

    def test_quiet_hours_can_verify_existing_request_without_resending(self):
        slot = self.start.replace(hour=21)
        now = slot + timedelta(minutes=10)
        (self.root / 'heartbeats' / '2030-04-26-2100.json').write_text(json.dumps({
            'nominal': slot.isoformat(), 'observed_at': now.isoformat(), 'status': 'NOTIFIED_UNKNOWN',
            'channel': 'desktop', 'request_id': 'podcast-existing'}))
        self.recorded = True
        self.assertEqual(self.tick(now)['status'], 'PRIMARY_SYSTEM_RECORD_CONFIRMED')
        self.assertEqual(self.calls, [['--verify-delivered', 'podcast-existing']])

    def test_crossing_cutoff_during_settings_or_claim_does_not_send(self):
        for day, readbacks in [(26, 1), (27, 2)]:
            before = self.start.replace(day=day, hour=20, minute=58, second=59)
            times = iter([before] * (readbacks - 1) + [before + timedelta(seconds=1)])
            result = self.tick(before, clock=lambda: next(times))
            self.assertEqual(result['status'], 'QUIET_HOURS_MISSING_HEARTBEAT')
            self.assertFalse(result['external_send_attempted'])
        self.assertEqual(self.calls, [['--settings']] * 2)
        with sqlite3.connect(self.root / 'sentinel.sqlite3') as db:
            self.assertEqual(db.execute('SELECT state FROM notices').fetchall(),
                             [('QUIET_HOURS_MISSING_HEARTBEAT',)] * 2)
            self.assertEqual(db.execute('SELECT * FROM submission_counts').fetchall(), [])

    def test_existing_failure_and_attempt_count_survive_quiet_hours(self):
        before = self.start.replace(hour=20, minute=58, second=59)
        after = before + timedelta(seconds=61)
        evening = after + timedelta(minutes=10)
        self.tick(evening)
        db_path = self.root / 'sentinel.sqlite3'
        with sqlite3.connect(db_path) as db:
            for hour in (18, 21):
                nominal = self.start.replace(hour=hour).isoformat()
                db.execute("INSERT OR REPLACE INTO notices VALUES(?, 'SUBMISSION_REJECTED')", (nominal,))
                db.execute('INSERT INTO submission_counts VALUES(?, 1)', (nominal,))
        times = iter([before, after])
        for instant in (before, evening):
            result = self.tick(instant, clock=lambda: next(times))
            self.assertEqual(result['status'], 'QUIET_HOURS_MISSING_HEARTBEAT')
        with sqlite3.connect(db_path) as db:
            self.assertEqual(db.execute('SELECT state FROM notices').fetchall(), [('SUBMISSION_REJECTED',)] * 2)
            self.assertEqual(db.execute('SELECT attempts FROM submission_counts').fetchall(), [(1,)] * 2)
        self.assertEqual(self.calls, [['--settings']])

    def test_old_future_wrong_slot_feishu_only_and_no_receipt_cannot_suppress(self):
        for fields in [{'observed_at': (self.start - timedelta(days=1)).isoformat()},
                {'observed_at': (self.now + timedelta(seconds=1)).isoformat()},
                {'nominal': (self.start - timedelta(hours=1)).isoformat()}, {'status': 'RUNNING'},
                {'status': 'NOTIFIED', 'channel': 'feishu', 'receipt_id': 'om_lark'},
                {'status': 'NOTIFIED', 'channel': 'desktop', 'receipt_id': ''}]:
            self.pulse(**fields)
            self.assertIsNone(sentinel.heartbeat(self.root, self.start, self.now))
        self.assertEqual(self.tick()['status'], 'SUBMISSION_ACCEPTED')
        self.assertIn('缺少回执', self.calls[-1][2])

    def test_primary_success_persists_only_its_own_slot(self):
        path = self.pulse(status='NOTIFIED', channel='desktop', receipt_id='podcast-original')
        self.assertEqual(self.tick()['status'], 'PRIMARY_HEARTBEAT_PRESENT')
        path.unlink()
        self.assertEqual(self.tick()['status'], 'PRIMARY_HEARTBEAT_PRESENT')
        self.assertEqual(self.calls, [])
        for now in [self.now + timedelta(hours=1), self.now + timedelta(days=1)]:
            self.assertEqual(self.tick(now)['status'], 'SUBMISSION_ACCEPTED')
        self.assertEqual(sum(args[0] == '--send' for args in self.calls), 2)

    def test_business_verified_does_not_request_desktop_or_open_documents(self):
        self.pulse()
        self.assertEqual(self.tick()['primary_status'], 'VERIFIED')
        self.assertEqual(self.calls, [])

    def test_original_primary_unknown_never_sends_even_if_pulse_is_removed(self):
        path = self.pulse(status='NOTIFIED_UNKNOWN', channel='desktop', request_id='podcast-original')
        unknown = self.tick()
        self.assertEqual(unknown['status'], 'PRIMARY_UNKNOWN_VERIFY_ORIGINAL')
        path.unlink()
        self.recorded = True
        result = self.tick()
        self.assertEqual(result['status'], 'PRIMARY_SYSTEM_RECORD_CONFIRMED')
        self.assertFalse(result['visible_banner_verified'])
        self.assertEqual(self.calls, [['--verify-delivered', 'podcast-original']] * 2)

    def test_unknown_missing_id_observable_without_resend(self):
        self.pulse(status='NOTIFIED_UNKNOWN', channel='desktop')
        self.assertEqual(self.tick()['status'], 'PRIMARY_UNKNOWN_NO_ID')
        self.assertEqual(self.calls, [])

    def test_same_bundle_and_legal_permission_required_on_each_blocked_tick(self):
        self.bundle = 'other.app'
        self.assertEqual(self.tick()['status'], 'NATIVE_SETTINGS_UNVERIFIED')
        self.bundle = sentinel.BUNDLE
        for permission in ('denied', 'provisional', 'notDetermined'):
            self.permission = permission
            self.assertEqual(self.tick()['status'], 'BLOCKED_BY_HUMAN')
        self.assertTrue(all(args == ['--settings'] for args in self.calls))
        self.permission = 'authorized'
        self.assertEqual(self.tick()['status'], 'SUBMISSION_ACCEPTED')
        self.assertEqual(sum(args[0] == '--send' for args in self.calls), 1)

    def test_concurrent_unknown_sentinel_submission_never_replays(self):
        self.timeout = True
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda _: self.tick(), range(5)))
        self.assertTrue(all(item['status'] == 'SUBMISSION_STARTED' for item in results))
        self.assertEqual(sum(args[0] == '--send' for args in self.calls), 1)
        self.assertEqual({args[1] for args in self.calls if len(args) > 1}, {'podcast-desktop-sentinel-20300426-1700'})
        self.recorded = True
        self.assertEqual(self.tick()['status'], 'SYSTEM_RECORD_CONFIRMED')
        total = len(self.calls)
        self.assertEqual(self.tick()['status'], 'SYSTEM_RECORD_CONFIRMED')
        self.assertEqual(len(self.calls), total)

    def test_preflight_rereads_newly_arrived_pulse_before_sending(self):
        def run(argv, **kwargs):
            if argv[1] == '--settings':
                self.pulse(status='VERIFIED')
            return self.runner(argv, **kwargs)
        self.assertEqual(self.tick(runner=run)['status'], 'PRIMARY_HEARTBEAT_PRESENT')
        self.assertEqual(self.calls, [['--settings']])

    def test_explicit_rejection_can_resume_same_request_and_is_bounded(self):
        def reject(args, **kwargs):
            if args[1] != '--send':
                return self.runner(args, **kwargs)
            self.calls.append(args[1:])
            return subprocess.CompletedProcess(args, 1, json.dumps({
                'bundle_id': sentinel.BUNDLE, 'request_id': args[2], 'submission_accepted': False
            }))
        self.assertEqual(self.tick(runner=reject)['status'], 'SUBMISSION_REJECTED')
        self.assertEqual(self.tick()['status'], 'SUBMISSION_ACCEPTED')
        self.assertEqual([x[1] for x in self.calls if x[0] == '--send'],
                         ['podcast-desktop-sentinel-20300426-1700'] * 2)
        later = self.now + timedelta(hours=1)
        for _ in range(5):
            self.assertEqual(self.tick(later, runner=reject)['status'], 'SUBMISSION_REJECTED')
        self.assertEqual(sum(x[:2] == ['--send', 'podcast-desktop-sentinel-20300426-1800']
                             for x in self.calls), 3)

    def test_dry_makes_no_process_or_state_changes(self):
        before = list(self.root.rglob('*'))
        result = sentinel.tick(self.root, self.now, live=False, runner=self.runner)
        self.assertEqual(result['status'], 'MISSING_HEARTBEAT_DRY_RUN')
        self.assertEqual(list(self.root.rglob('*')), before)
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()
