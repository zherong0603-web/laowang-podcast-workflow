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
        self.assertIn('稿音', incident['message'])
        self.assertIn('还没确认小宇宙约好了', incident['message'])
        self.assertNotIn('已保存', incident['message'])

    def test_confirmed_booking_with_failed_feishu_write_reports_booking_saved(self):
        with patch.object(watch.daily, 'schedule_state', return_value={}):
            result = watch.inspect(self.root, self.slot, self.now)
        result['checks']['next_day_production']['status'] = 'LOCAL_EVIDENCE_PRESENT'
        result.update(fresh_native_receipt=True, cloud_error='readback pending')
        incident = watch.event_for(result, self.slot, self.config)
        self.assertIn('已约上，飞书还没核实', incident['title'])
        self.assertIn('已保存明早7点的预约', incident['message'])
        self.assertNotIn('还没确认小宇宙约好了', incident['message'])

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

    def test_cloud_timeout_does_not_suppress_alert(self):
        evening = self.slot.replace(hour=21)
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
        self.assertIn('已保存明早7点的预约', dispatch.call_args.args[0]['message'])

    def test_unknown_desktop_pulse_names_original_request_only(self):
        watch.export_pulse(self.slot, self.now, 'NEEDS_ATTENTION',
                           {'dispatch_started':True, 'idempotency_key':'podcast-original'}, self.root)
        pulse = json.loads((self.root / '2030-04-26-1700.json').read_text())
        self.assertEqual((pulse['status'], pulse['receipt_id']), ('NOTIFIED_UNKNOWN', 'podcast-original'))


if __name__ == '__main__':
    unittest.main()
