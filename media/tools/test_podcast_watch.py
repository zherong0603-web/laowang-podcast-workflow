"""Evening checks with temporary ledgers and no external calls."""
import json
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import podcast_watch as watch


class EveningTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.slot = datetime(2030, 4, 26, 17, tzinfo=watch.TZ)
        self.now = self.slot + timedelta(minutes=1)
        self.config = {'review': {'base_url': 'https://example.invalid/base', 'base_token': 'test', 'table_id': 'table'},
                       'notifications': {'enabled': True}}
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.execute('CREATE TABLE events(event_id INTEGER PRIMARY KEY,event_type TEXT,story_id TEXT,evidence TEXT,created_at TEXT)')
        self.prod = {'edition_id': 'edition', 'release_package_sha256': 'package',
                     'base_record_id': 'rec', 'status': 'LOCAL_EVIDENCE_PRESENT'}
        self.state = {'publication_status': 'SCHEDULED', 'receipt_verified': True,
                      'release_package_sha256': 'package', 'edition_id': 'edition',
                      'release_at': '2030-04-27T07:00:00+08:00', 'remote_episode_id': 'remote',
                      'receipt_observed_at': self.now.isoformat()}

    def test_morning_checkpoint_waits_until_ten(self):
        morning = self.slot.replace(hour=10)
        early = morning - timedelta(minutes=1)
        self.assertEqual(watch.role(early, early)['wait_seconds'], 60)
        self.assertEqual(watch.role(early, morning)['checkpoint'], '10:00')
        self.assertEqual(watch.role(early, morning + timedelta(minutes=35))['status'], 'MISSED_CHECKPOINT')

    def test_missing_previous_evening_is_logged_without_stale_delivery(self):
        morning = self.slot.replace(hour=10) + timedelta(days=1)
        with patch.object(watch.daily, 'publication_config', return_value=self.config), \
             patch.object(watch.alerts, 'dispatch') as send, patch.object(watch, 'inspect') as inspect:
            for live in (False, True, True):
                report = watch.check(self.root, self.slot, morning, live, watchdog=True)
                self.assertEqual(report['status'], 'MISSED_CHECKPOINT')
                self.assertEqual(bool(watch.previous(self.root, self.slot)), live)
            send.assert_not_called()
            inspect.assert_not_called()

    def test_early_utc_trigger_waits_until_beijing_slot(self):
        trigger = (self.slot - timedelta(minutes=3)).astimezone(timezone.utc)
        self.assertEqual(watch.role(trigger, trigger)['wait_seconds'], 180)
        self.assertEqual(watch.role(trigger, self.now)['status'], 'DUE')
        self.assertEqual(watch.role(trigger, self.slot + timedelta(minutes=35))['status'], 'MISSED_CHECKPOINT')
        early_guard = self.slot.replace(hour=6, minute=52)
        self.assertEqual(watch.role(early_guard, early_guard, guard=True)['checkpoint'], '06:55')
        self.assertEqual(watch.role(early_guard, early_guard)['checkpoint'], '07:00')
        with self.assertRaises(ValueError):
            watch.role(trigger.replace(tzinfo=None), self.now)

    def test_skipped_checkpoints_written_once_with_actual_time(self):
        later = self.slot.replace(hour=21, minute=11)
        due = list(watch.due_slots(later, self.slot.date()))
        self.assertEqual([d.hour for d in due], [17, 18, 21])
        self.assertEqual(len(watch.gaps(self.root, due[:2], later, False)), 2)
        self.assertEqual(watch.previous(self.root, due[0]), {})
        self.assertEqual(len(watch.gaps(self.root, due[:2], later, True)), 2)
        self.assertEqual(watch.gaps(self.root, due[:2], later, True), [])
        self.assertEqual(watch.previous(self.root, due[0])['observed_at'], later.isoformat())
        self.assertEqual(watch.previous(self.root, due[0])['status'], 'MISSED_CHECKPOINT')

    def test_missing_all_materials_builds_addressable_release_day_event(self):
        with patch.object(watch.daily, 'schedule_state', return_value={}):
            result = watch.inspect(self.root, self.slot, self.now)
        self.assertFalse(result['next_ok'])
        incident = watch.event_for(result, self.slot, self.config)
        self.assertEqual(incident['release_date'], '2030-04-27')
        self.assertNotIn('base_record_id', incident)
        self.assertNotIn('edition_id', incident)
        self.assertEqual(incident['message'], '明早7点的播客预约还没确认。稿件和音频还没核齐。')

    def test_unverified_booking_does_not_claim_failure(self):
        result = {'target': '2030-04-27', 'checks': {'next_day_production': self.prod},
                  'fresh_native_receipt': False}
        incident = watch.event_for(result, self.slot, self.config)
        self.assertIn('预约还没确认', incident['title'])
        self.assertEqual(incident['message'], '明早7点的播客预约还没确认。可能无法准时播出。')
        self.assertEqual(incident['issue_code'], 'EVENING_RELEASE_NOT_CONFIRMED')
        self.assertEqual(incident['checkpoint'], '17:00')

    def test_confirmed_booking_with_failed_feishu_write_reports_booking_saved(self):
        with patch.object(watch.daily, 'schedule_state', return_value={}):
            result = watch.inspect(self.root, self.slot, self.now)
        result['checks']['next_day_production']['status'] = 'LOCAL_EVIDENCE_PRESENT'
        result.update(fresh_native_receipt=True, cloud_error='readback pending')
        incident = watch.event_for(result, self.slot, self.config)
        self.assertIn('已约好', incident['title'])
        self.assertEqual(incident['message'], '明早7点的播客已约好。飞书记录还没核实。')

    def test_verified_booking_does_not_become_missing_when_archive_needs_repair(self):
        data = {'target': '2030-04-27', 'fresh_native_receipt': True,
                'checks': {'next_day_production': {'status': 'INCOMPLETE'}}}
        incident = watch.event_for(data, self.slot, self.config)
        self.assertIn('已约好', incident['message'])
        self.assertIn('稿件和音频还没核齐', incident['message'])
        self.assertEqual(incident['issue_code'], 'EVENING_ARCHIVE_PENDING')

    def test_requires_same_release_and_actual_observation_after_checkpoint(self):
        self.assertTrue(watch.schedule_ok(self.state, self.prod, self.slot, self.now))
        for overrides in ({'edition_id': 'other'}, {'release_package_sha256': 'old'}, {'publication_status': 'SUBMITTED'},
                          {'receipt_observed_at': (self.slot - timedelta(seconds=1)).isoformat()},
                          {'receipt_observed_at': (self.now + timedelta(seconds=1)).isoformat()},
                          {'receipt_observed_at': self.now.replace(tzinfo=None).isoformat()},
                          {'release_at': '2030-04-27T19:00:00+08:00'}):
            self.assertFalse(watch.schedule_ok(dict(self.state, **overrides), self.prod, self.slot, self.now))

    def test_cloud_stamp_checks_original_row_before_write_and_after(self):
        def page(edition, stamp):
            return {'data': {'record_id_list':['rec'], 'fields':['版本', watch.STAMP], 'data':[[edition, stamp]]}}
        with patch.object(watch.daily, 'lark_read', side_effect=[page('other', None)]) as call:
            with self.assertRaisesRegex(ValueError, 'EDITION'):
                watch.cloud_stamp(self.root, self.prod, self.now, self.config)
            self.assertEqual(call.call_count, 1)
        with patch.object(watch.daily, 'lark_read', side_effect=[page('edition', None), {}, page('edition', self.now.isoformat())]) as call:
            watch.cloud_stamp(self.root, self.prod, self.now, self.config)
            self.assertEqual([v.args[0][1] for v in call.call_args_list], ['+record-get', '+record-upsert', '+record-get'])
            for invocation in call.call_args_list:
                argv = invocation.args[0]
                self.assertEqual(argv[argv.index('--format') + 1], 'json')

    def test_lagging_base_readback_does_not_repeat_write(self):
        def reply(stamp):
            return {'data': {'record_id_list': ['rec'], 'fields': ['版本', watch.STAMP],
                             'data': [['edition', stamp]]}}
        with patch.object(watch, 'sleep'), patch.object(watch.daily, 'lark_read', side_effect=[
                reply(None), {}, reply(None), reply(None), reply(self.now.isoformat())]) as api:
            watch.cloud_stamp(self.root, self.prod, self.now, self.config)
        self.assertEqual([c.args[0][1] for c in api.call_args_list].count('+record-upsert'), 1)

    def test_unresolved_evening_reuses_first_incident_but_new_loss_alerts(self):
        with patch.object(watch.daily, 'publication_config', return_value=self.config), \
             patch.object(watch.alerts, 'dispatch', return_value={'channels': {}}) as dispatch, \
             patch.object(watch.alerts, 'reconcile', return_value={'channels': {}}), \
             patch.object(watch, 'export_pulse'), patch.object(watch, 'inspect') as inspect:
            for hour in (17, 18, 18):
                point = self.slot.replace(hour=hour)
                inspect.return_value = {'next_ok': False, 'state': {}, 'target': '2030-04-27',
                                        'fresh_native_receipt': False, 'checks': {'next_day_production':
                                        self.prod if hour == 18 else {'status': 'INCOMPLETE'}}}
                watch.check(self.root, point, point, True)
                self.assertEqual(dispatch.call_args.args[0]['checkpoint'], '17:00')
            watch.record(self.root, point, {'status': 'VERIFIED'})
            watch.check(self.root, point, point, True)
            self.assertEqual(dispatch.call_args.args[0]['checkpoint'], '18:00')

    def test_no_recovery_message_for_missed_check_or_archive_lag(self):
        with patch.object(watch.daily, 'publication_config', return_value=self.config), \
             patch.object(watch.alerts, 'dispatch') as dispatch, patch.object(watch, 'export_pulse'), \
             patch.object(watch, 'inspect', return_value={'next_ok': True, 'state': self.state, 'target': '2030-04-27'}):
            for status, fresh in [('MISSED_CHECKPOINT', False), ('NEEDS_ATTENTION', True)]:
                watch.record(self.root, self.slot, {'status': status, 'fresh_native_receipt': fresh,
                             'target': '2030-04-27', 'notification': {'feishu': 'VERIFIED_CONTENT'}})
                watch.check(self.root, self.slot, self.now, True)
            dispatch.assert_not_called()

    def test_cloud_timeout_does_not_suppress_alert(self):
        for hour in (18, 21):
            with self.subTest(hour=hour):
                self.check_cloud_timeout(hour)

    def check_cloud_timeout(self, hour):
        evening = self.slot.replace(hour=hour)
        now = evening + timedelta(minutes=1)
        data = {'next_ok': True, 'checks': {'next_day_production': self.prod},
                'fresh_native_receipt': True, 'state': dict(self.state, receipt_observed_at=now.isoformat()),
                'target': '2030-04-27'}
        with patch.object(watch.daily, 'publication_config', return_value=self.config), \
             patch.object(watch, 'inspect', return_value=data), \
             patch.object(watch, 'cloud_stamp', side_effect=subprocess.TimeoutExpired('lark', 3)), \
             patch.object(watch.alerts, 'dispatch', return_value={'channels':{}}) as dispatch, \
             patch.object(watch.alerts, 'reconcile', return_value={'channels':{}}), \
             patch.object(watch, 'export_pulse'):
            report = watch.check(self.root, evening, now, live=True)
        self.assertEqual(report['status'], 'NEEDS_ATTENTION')
        self.assertEqual(dispatch.call_args.args[0]['message'], '明早7点的播客已约好。飞书记录还没核实。')

    def test_recovery_reports_booking_only(self):
        watch.record(self.root, self.slot, {'status': 'NEEDS_ATTENTION', 'fresh_native_receipt': False,
                                           'target': '2030-04-27', 'notification': {'feishu': 'VERIFIED_CONTENT'}})
        data = {'next_ok': True, 'state': self.state, 'target': '2030-04-27'}
        with patch.object(watch.daily, 'publication_config', return_value=self.config), \
             patch.object(watch, 'inspect', return_value=data), \
             patch.object(watch.alerts, 'dispatch', return_value={'channels': {}}) as dispatch, \
             patch.object(watch.alerts, 'reconcile', return_value={'channels': {}}), \
             patch.object(watch, 'export_pulse'):
            watch.check(self.root, self.slot, self.now, live=True)
        incident = dispatch.call_args.args[0]
        self.assertEqual(incident['message'], '明早7点的播客已约好。')
        self.assertEqual(incident['issue_code'], 'RECOVERED_1700_REMOTE')
        self.assertEqual(incident['checkpoint'], 'owner_incident')

    def test_recovered_episode_can_report_a_second_independent_recovery(self):
        with patch.object(watch.daily, 'publication_config', return_value=self.config), \
             patch.object(watch, 'cloud_stamp'), patch.object(watch, 'export_pulse'), \
             patch.object(watch.alerts, 'dispatch', return_value={'channels': {}}) as dispatch, \
             patch.object(watch.alerts, 'reconcile', return_value={'channels': {}}), \
             patch.object(watch, 'inspect') as inspect:
            for hour in (17, 18):
                point = self.slot.replace(hour=hour)
                watch.record(self.root, point, {'status': 'NEEDS_ATTENTION', 'fresh_native_receipt': False,
                             'target': '2030-04-27', 'notification_checkpoint': point.strftime('%H:%M'),
                             'notification': {'feishu': 'VERIFIED_CONTENT'}})
                inspect.return_value = {'next_ok': True, 'checks': {'next_day_production': self.prod},
                                        'state': dict(self.state, receipt_observed_at=point.isoformat()),
                                        'target': '2030-04-27'}
                watch.check(self.root, point, point, True)
                self.assertEqual(dispatch.call_args.args[0]['issue_code'], f'RECOVERED_{hour}00_REMOTE')

    def test_unknown_desktop_pulse_names_original_request_only(self):
        watch.export_pulse(self.slot, self.now, 'NEEDS_ATTENTION',
                           {'dispatch_started':True, 'idempotency_key':'podcast-original'}, self.root)
        pulse = json.loads((self.root / '2030-04-26-1700.json').read_text())
        self.assertEqual((pulse['status'], pulse['receipt_id']), ('NOTIFIED_UNKNOWN', 'podcast-original'))


if __name__ == '__main__':
    unittest.main()
