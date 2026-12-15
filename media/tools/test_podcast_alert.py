"""Offline delivery contract tests. No production notifications are sent."""
import concurrent.futures
import contextlib
from datetime import datetime
import io
import hashlib
import os
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

import podcast_alert as alert


class AlertTests(unittest.TestCase):
    def setUp(self):
        clock = mock.patch.object(alert, 'datetime', wraps=datetime)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.clock.now.return_value = datetime(2026, 12, 14, 12, tzinfo=alert.TZ)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.execute('CREATE TABLE events(event_id INTEGER PRIMARY KEY,event_type TEXT,story_id TEXT,evidence TEXT,created_at TEXT)')
        self.config = {'notifications': {'enabled': True, 'owner_open_id': 'ou_test', 'feishu_identity': 'bot',
                                        'feishu_chat_id': 'oc_owner', 'feishu_app_id': 'cli_owner',
                                        'desktop': {'backend': 'osascript', 'sound': 'Glass'}}}
        self.event = {'edition_id': 'podcast-2030-04-27', 'release_date': '2030-04-27', 'checkpoint': '17:00',
                      'issue_code': 'MISSING_NATIVE_SCHEDULE', 'title': '预约失败', 'message': '明日07:00预约缺失。', 'base_record_id': 'rec_test'}
        self.argv = []

    def runner(self, argv, **kwargs):
        self.argv.append(argv)
        body = {'ok': True, 'identity': 'bot', 'data': {'message_id': 'om_sent', 'chat_id': 'oc_owner'}}
        return subprocess.CompletedProcess(argv, 0, json.dumps(body), '')

    def message(self, **fields):
        return {'message_id': 'om_sent', 'msg_type': 'text', 'chat_id': 'oc_owner', 'deleted': False,
                'sender': {'id': 'cli_owner', 'id_type': 'app_id', 'sender_type': 'app'}, **fields}

    def send(self, **kwargs):
        return alert.dispatch(self.event, self.config, root=self.root, runner=self.runner, **kwargs)

    def group_setup(self):
        self.config['notifications'].update(feishu_target='private_group', feishu_chat_id='oc_group',
                                            previous_dm_chat_id='oc_owner')
        self.group = dict(chat_type='private', chat_mode='group', external=False, chat_status='normal',
                          owner_id_type='open_id', owner_id='ou_test', agent_count='0', bot_count='1', user_count='1')
        self.members = dict(chat_id='oc_group', has_more=False, truncations=[], user_total=1, bot_total=1,
                            users=[dict(member_id='ou_test')], bots=[dict(app_id='cli_owner')])

    def group_runner(self, argv, **kwargs):
        if argv[0] != 'lark-cli':
            return AlertTests.runner(self, argv, **kwargs)
        self.argv.append(argv)
        if argv[1] == 'auth':
            return subprocess.CompletedProcess(argv, 0, '{"appId":"cli_owner"}', '')
        self.assertEqual(argv[argv.index('--as') + 1], 'bot')
        if argv[2] == '+messages-mget':
            data = {'messages': [self.message(chat_id='oc_group', content=self.event['message'])]}
        else:
            self.assertNotIn('--user-id', argv)
            self.assertEqual(argv[argv.index('--chat-id') + 1], 'oc_group')
            data = {'chats': self.group, '+chat-members-list': self.members,
                    '+messages-send': dict(message_id='om_sent', chat_id='oc_group')}[argv[2]]
        return subprocess.CompletedProcess(argv, 0, json.dumps(dict(ok=True, identity='bot', data=data)), '')

    def test_private_group_only_once_and_readback(self):
        self.group_setup()
        self.runner = self.group_runner
        self.assertEqual(self.send(live=True)['channels']['feishu']['state'], 'SENT')
        self.assertFalse(self.send(live=True)['external_send'])
        result = alert.reconcile(self.event, self.config, self.root, self.runner, live=True)
        self.assertEqual(result['channels']['feishu']['state'], 'VERIFIED_CONTENT')
        self.assertEqual(sum('+messages-send' in a for a in self.argv), 1)

    def test_group_validation_fails_closed(self):
        for info, members in [({'external': True}, {}), ({'chat_type': 'public'}, {}),
                              ({'owner_id': 'ou_other'}, {}), ({'agent_count': '1'}, {}),
                              ({}, {'users': [{'member_id': 'ou_other'}]}), ({}, {'user_total': 2}),
                              ({}, {'bots': [{'app_id': 'cli_other'}]}), ({}, {'has_more': True}),
                              ({}, {'truncations': ['users']}), ({}, {'chat_id': 'oc_other'})]:
            with self.subTest(info=info, members=members):
                self.group_setup()
                self.group.update(info)
                self.members.update(members)
                self.assertFalse(alert.private_group_verified(self.config['notifications'], self.group_runner))
        self.assertFalse(any('+messages-send' in a for a in self.argv))
        self.argv.clear()
        self.group_setup()
        self.members['users'].append({'member_id': 'ou_other'})
        self.runner = self.group_runner
        blocked = self.send(live=True)['channels']['feishu']
        self.assertEqual(blocked['reason'], 'PRIVATE_GROUP_NOT_VERIFIED')
        self.assertFalse(blocked['dispatch_started'])
        for _ in range(alert.MAX_ATTEMPTS):
            again = self.send(live=True)['channels']['feishu']
            self.assertEqual((again['state'], again['attempt']), ('GROUP_CHECK_BLOCKED', 1))
        self.assertFalse(any('+messages-send' in a for a in self.argv))
        self.assertEqual(self.argv[0][0], 'osascript')
        self.group_setup()
        restored = self.send(live=True)['channels']['feishu']
        self.assertEqual((restored['state'], restored['attempt']), ('SENT', 1))
        self.assertEqual(sum('+messages-send' in a for a in self.argv), 1)

    def test_group_preflight_unavailable_or_quiet_cannot_redirect(self):
        self.group_setup()
        cfg = self.config['notifications']
        def timeout(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, 40)
        self.assertFalse(alert.private_group_verified(cfg, timeout))
        self.assertFalse(alert.private_group_verified(dict(cfg, feishu_app_id='cli_other'), self.group_runner))
        self.argv.clear()
        self.clock.now.return_value = self.clock.now.return_value.replace(hour=21)
        self.runner = self.group_runner
        self.assertEqual(self.send(live=True)['status'], 'QUIET_HOURS')
        self.assertFalse(self.argv)

    def test_old_dm_receipt_can_only_be_read_after_group_switch(self):
        self.send(live=True)
        self.group_setup()
        self.argv.clear()
        self.assertFalse(self.send(live=True)['external_send'])
        self.assertFalse(self.argv)
        def read(argv, **kwargs):
            self.assertIn('+messages-mget', argv)
            body = dict(ok=True, identity='bot', data=dict(messages=[self.message(content=self.event['message'])]))
            return subprocess.CompletedProcess(argv, 0, json.dumps(body), '')
        checked = alert.reconcile(self.event, self.config, self.root, read, live=True)['channels']['feishu']
        self.assertEqual((checked['state'], checked['feishu_chat_id']), ('VERIFIED_CONTENT', 'oc_owner'))
        self.config['notifications'].pop('feishu_target')
        self.assertIsNotNone(alert.channel_config_error(self.config['notifications'], 'feishu'))

    def test_unconfigured_sample_is_disabled(self):
        self.config['destination'] = {'program_id': ''}
        self.config['notifications']['enabled'] = False
        self.assertEqual(self.send(), {'status': 'DISABLED', 'external_send': False})
        self.assertEqual(self.argv, [])

    def test_afternoon_browser_retry_is_internal_but_checkpoint_still_delivers(self):
        self.clock.now.return_value = self.clock.now.return_value.replace(hour=15)
        self.event.update(release_date='2026-12-15', issue_code='NATIVE_BROWSER_UNAVAILABLE')
        for checkpoint in ('owner_incident', '15:00'):
            self.event.update(checkpoint=checkpoint)
            self.assertEqual(self.send(live=True)['status'], 'INTERNAL_RETRY')
        self.assertFalse(self.argv)
        self.clock.now.return_value = self.clock.now.return_value.replace(hour=17)
        self.event.update(checkpoint='17:00', issue_code='EVENING_RELEASE_NOT_CONFIRMED')
        self.assertTrue(self.send(live=True)['external_send'])
        self.assertFalse(self.send(live=True)['external_send'])
        self.assertEqual(len(self.argv), 2)

    def test_dry_run_has_no_process_or_ledger_mutation(self):
        self.assertEqual(self.send()['status'], 'DRY_RUN')
        self.assertEqual(self.argv, [])
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0], 0)

    def test_quiet_hours_are_local_and_never_consume_daytime_delivery(self):
        for day, hour, minute, second in [(11, 20, 59, 0), (11, 21, 0, 0), (12, 0, 0, 0), (12, 9, 59, 59), (14, 7, 0, 0)]:
            self.clock.now.return_value = datetime(2026, 12, day, hour, minute, second, tzinfo=alert.TZ)
            result = self.send(live=True, resume_permission=True)
            self.clock.now.assert_called_with(alert.TZ)
            self.assertEqual(result['status'], 'QUIET_HOURS')
            self.assertFalse(result['external_send'])
            for channel in alert.CHANNELS:
                self.assertEqual(result['channels'][channel]['state'], 'QUIET_HOURS')
                self.assertFalse(result['channels'][channel]['dispatch_started'])
        self.assertEqual(self.argv, [])
        with alert.connect(self.root) as db:
            for channel in alert.CHANNELS:
                self.assertIsNone(alert.latest(db, alert.fingerprint(self.event), channel))
            kinds = {row[0] for row in db.execute('SELECT event_type FROM events')}
            self.assertEqual(kinds, {'PODCAST_ALERT_QUIET_HOURS'})
        self.clock.now.return_value = datetime(2026, 12, 14, 10, tzinfo=alert.TZ)
        self.assertEqual(self.send(live=True)['channels']['feishu']['state'], 'SENT')
        self.clock.now.return_value = datetime(2026, 12, 14, 21, tzinfo=alert.TZ)
        self.assertEqual(self.send(live=True)['status'], 'QUIET_HOURS')
        self.clock.now.return_value = datetime(2026, 12, 15, 10, tzinfo=alert.TZ)
        self.assertTrue(self.send(live=True)['channels']['feishu']['deduplicated'])
        self.assertEqual(len(self.argv), 2)

    def test_boundary_between_channels_keeps_original_desktop_receipt(self):
        self.clock.now.return_value = datetime(2026, 12, 14, 20, 58, 59, tzinfo=alert.TZ)
        def run(argv, **kwargs):
            self.clock.now.return_value = datetime(2026, 12, 14, 21, tzinfo=alert.TZ)
            return self.runner(argv, **kwargs)
        result = alert.dispatch(self.event, self.config, root=self.root, live=True, runner=run)
        self.assertEqual(result['status'], 'PARTIAL_QUIET_HOURS')
        self.assertTrue(result['external_send'])
        self.assertEqual(result['channels']['feishu']['state'], 'QUIET_HOURS')
        self.assertEqual([a[0] for a in self.argv], ['osascript'])
        self.clock.now.return_value = datetime(2026, 12, 15, 10, tzinfo=alert.TZ)
        self.send(live=True)
        self.assertEqual([a[0] for a in self.argv], ['osascript', 'lark-cli'])

    def test_morning_digest_cli_quiet_exit_and_10am_deduplication(self):
        self.event['checkpoint'] = '10:00'
        event_path = self.root / 'event.json'
        event_path.write_text(json.dumps(self.event))
        (self.root / 'podcast_config.json').write_text(json.dumps(self.config))
        original_dispatch = alert.dispatch
        def dispatch(event, config, **kwargs):
            return original_dispatch(event, config, root=self.root, runner=self.runner, **kwargs)
        output = io.StringIO()
        self.clock.now.return_value = datetime(2026, 12, 14, 9, 59, 59, tzinfo=alert.TZ)
        with mock.patch.object(alert, 'ROOT', self.root), mock.patch.object(alert, 'dispatch', side_effect=dispatch), \
             mock.patch('sys.argv', ['podcast_alert.py', '--event', str(event_path), '--live']), contextlib.redirect_stdout(output):
            self.assertEqual(alert.main(), 0)
        self.assertEqual(json.loads(output.getvalue())['status'], 'QUIET_HOURS')
        self.assertEqual(self.argv, [])
        self.clock.now.return_value = datetime(2026, 12, 14, 10, tzinfo=alert.TZ)
        self.assertTrue(self.send(live=True)['external_send'])
        self.assertFalse(self.send(live=True)['external_send'])
        self.assertEqual(len(self.argv), 2)

    def test_boundary_during_native_settings_stops_before_send(self):
        self.config['notifications']['desktop'] = {'backend': 'native', 'executable': '/tmp/fake-notification'}
        def run(argv, **kwargs):
            self.argv.append(argv)
            self.clock.now.return_value = datetime(2026, 12, 14, 21, tzinfo=alert.TZ)
            return subprocess.CompletedProcess(argv, 0, '{"authorization":"authorized","alert_setting":2}', '')
        result = alert.dispatch(self.event, self.config, root=self.root, live=True, runner=run)
        self.assertEqual(result['status'], 'QUIET_HOURS')
        self.assertFalse(result['external_send'])
        self.assertEqual(self.argv, [['/tmp/fake-notification', '--settings']])

    def test_boundary_while_persisting_start_does_not_leave_unknown_submission(self):
        persist = alert.persist
        def delayed(root, kind, record):
            persist(root, kind, record)
            if record.get('dispatch_started'):
                self.clock.now.return_value = datetime(2026, 12, 14, 21, tzinfo=alert.TZ)
        with mock.patch.object(alert, 'persist', side_effect=delayed):
            result = self.send(live=True)
        self.assertEqual(result['status'], 'QUIET_HOURS')
        self.assertFalse(result['external_send'])
        checked = alert.reconcile(self.event, self.config, root=self.root, runner=self.runner, live=True)
        self.assertEqual(checked['channels']['desktop']['state'], 'QUIET_HOURS')
        self.assertEqual(self.argv, [])
        self.clock.now.return_value = datetime(2026, 12, 15, 10, tzinfo=alert.TZ)
        self.assertEqual(self.send(live=True)['channels']['desktop']['attempt'], 1)
        self.assertEqual(len(self.argv), 2)

    def test_dedup_does_not_dispatch_same_issue_or_changed_prose_twice(self):
        first = self.send(live=True)
        self.assertEqual(first['channels']['feishu']['state'], 'SENT')
        self.event['message'] = '同一故障更新文字'
        second = self.send(live=True)
        self.assertEqual(second['channels']['desktop']['state'], 'DISPATCHED_NOT_PROVEN_VISIBLE')
        self.assertEqual(len(self.argv), 2)
        self.assertTrue(second['channels']['feishu']['deduplicated'])

    def test_partial_failure_never_reports_all_channels_successful(self):
        def fail_feishu(argv, **kwargs):
            if argv[0] == 'lark-cli':
                return subprocess.CompletedProcess(argv, 1, '', json.dumps({'ok': False, 'error': {'type': 'authorization', 'code': 99991672}}))
            return self.runner(argv, **kwargs)
        result = alert.dispatch(self.event, self.config, root=self.root, live=True, runner=fail_feishu)
        self.assertEqual(result['status'], 'PARTIAL_FAILURE')
        self.assertEqual(result['channels']['feishu']['state'], 'FAILED')
        self.assertEqual(result['channels']['desktop']['state'], 'DISPATCHED_NOT_PROVEN_VISIBLE')

    def test_timeout_stays_unknown_and_is_not_retried(self):
        def timeout(argv, **kwargs):
            if argv[0] == 'lark-cli':
                raise subprocess.TimeoutExpired(argv, 30)
            return self.runner(argv, **kwargs)
        result = alert.dispatch(self.event, self.config, root=self.root, live=True, runner=timeout)
        self.assertEqual(result['channels']['feishu']['state'], 'UNKNOWN')
        self.assertEqual(self.send(live=True)['channels']['feishu']['state'], 'UNKNOWN')
        self.assertEqual(len(self.argv), 1)

    def test_concurrent_reserve_sends_each_channel_once(self):
        lock = threading.Lock()
        def run(argv, **kwargs):
            with lock:
                return self.runner(argv, **kwargs)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: alert.dispatch(self.event, self.config, root=self.root, live=True, runner=run), range(4)))
        self.assertEqual(len(self.argv), 2)
        self.assertTrue(any(r['channels']['feishu']['state'] == 'SENT' for r in results))

    def test_disable_stops_sending_and_recovery_has_separate_notice_only(self):
        self.config['notifications']['enabled'] = False
        self.assertEqual(self.send(live=True)['status'], 'DISABLED')
        self.assertEqual(self.argv, [])
        self.config['notifications']['enabled'] = True
        self.send(live=True)
        self.event['issue_code'] = 'RECOVERED_NATIVE_SCHEDULE'
        self.event['checkpoint'] = '18:00'
        self.send(live=True)
        self.assertEqual(len(self.argv), 4)
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            types = [r[0] for r in db.execute('SELECT event_type FROM events')]
        self.assertTrue(all(t.startswith('PODCAST_ALERT_') for t in types))

    def test_missing_message_id_is_unknown_not_sent(self):
        def empty(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, '{"ok":true,"identity":"bot","data":{}}', '')
        result = alert.dispatch(self.event, self.config, root=self.root, live=True, runner=empty)
        self.assertEqual(result['channels']['feishu']['state'], 'UNKNOWN')

    def test_desktop_option_like_message_is_after_argv_terminator(self):
        self.event['message'] = '-e "sample notice"'
        self.send(live=True)
        terminator = self.argv[0].index('--')
        self.assertEqual(self.argv[0][terminator + 1], self.event['message'])

    def test_desktop_uses_argv_without_shell_interpolation(self):
        self.event['message'] = '"Schedule" & "review"'
        self.send(live=True)
        self.assertEqual(self.argv[0][-3:], [self.event['message'], self.event['title'], 'Glass'])
        key = self.argv[1][self.argv[1].index('--idempotency-key') + 1]
        self.assertLessEqual(len(key), 50)
        self.assertIn('--as', self.argv[1])

    def test_reconcile_accepts_real_shortcut_plain_text_content(self):
        self.send(live=True)
        def get(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, json.dumps({'ok': True, 'identity': 'bot', 'data': {'messages': [
                self.message(content=self.event['message'])], 'total': 1}}), '')
        result = alert.reconcile(self.event, self.config, root=self.root, live=True, runner=get)
        self.assertEqual(result['channels']['feishu']['state'], 'VERIFIED_CONTENT')

    def test_native_denied_or_undetermined_never_dispatches_card(self):
        self.config['notifications']['desktop'] = {'backend': 'native', 'executable': '/tmp/fake-notification'}
        for authorization in ('notDetermined', 'denied', 'provisional'):
            with self.subTest(authorization=authorization):
                self.event['issue_code'] = authorization
                calls = []
                def run(argv, **kwargs):
                    calls.append(argv)
                    if argv[0] == '/tmp/fake-notification':
                        return subprocess.CompletedProcess(argv, 0, json.dumps({'authorization': authorization, 'alert_setting': 2}), '')
                    return self.runner(argv, **kwargs)
                result = alert.dispatch(self.event, self.config, root=self.root, live=True, runner=run)
                self.assertEqual(result['channels']['desktop']['state'], 'BLOCKED_BY_HUMAN')
                self.assertEqual(len([c for c in calls if '--send' in c]), 0)
                self.assertEqual(result['status'], 'PARTIAL_FAILURE')

    def test_permission_resume_concurrently_dispatches_native_once_and_never_resends_feishu(self):
        self.config['notifications']['desktop'] = {'backend': 'native', 'executable': '/tmp/fake-notification'}
        allowed = threading.Event()
        calls = []
        lock = threading.Lock()
        def run(argv, **kwargs):
            with lock:
                calls.append(argv)
            if argv[0] == '/tmp/fake-notification':
                data = {'authorization': 'authorized' if allowed.is_set() else 'notDetermined', 'alert_setting': 2}
                if '--send' in argv:
                    data.update({'submission_accepted': True, 'request_id': argv[2]})
                return subprocess.CompletedProcess(argv, 0, json.dumps(data), '')
            return self.runner(argv, **kwargs)
        first = alert.dispatch(self.event, self.config, root=self.root, live=True, runner=run)
        self.assertFalse(first['channels']['desktop']['dispatch_started'])
        allowed.set()
        alert.dispatch(self.event, self.config, root=self.root, live=True, runner=run)
        self.assertEqual(len([c for c in calls if '--send' in c]), 0)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: alert.dispatch(self.event, self.config, root=self.root, live=True,
                runner=run, resume_permission=True), range(4)))
        self.assertEqual(len([c for c in calls if '--send' in c]), 1)
        self.assertEqual(len([c for c in calls if c[0] == 'lark-cli']), 1)

    def test_permission_resume_does_not_retry_unknown_send_or_changed_backend(self):
        self.config['notifications']['desktop'] = {'backend': 'native', 'executable': '/tmp/fake-notification'}
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            if '--settings' in argv:
                return subprocess.CompletedProcess(argv, 0, '{"authorization":"authorized","alert_setting":2}', '')
            if '--send' in argv:
                raise subprocess.TimeoutExpired(argv, 40)
            return self.runner(argv, **kwargs)
        first = alert.dispatch(self.event, self.config, root=self.root, live=True, runner=run)
        self.assertEqual(first['channels']['desktop']['state'], 'UNKNOWN')
        self.assertTrue(first['channels']['desktop']['dispatch_started'])
        alert.dispatch(self.event, self.config, root=self.root, live=True, runner=run, resume_permission=True)
        self.assertEqual(len([c for c in calls if '--send' in c]), 1)

    def test_resume_permission_cannot_switch_native_executable(self):
        self.config['notifications']['desktop'] = {'backend': 'native', 'executable': '/tmp/original-notification'}
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            if argv[0] == '/tmp/original-notification':
                return subprocess.CompletedProcess(argv, 0, '{"authorization":"notDetermined","alert_setting":2}', '')
            return self.runner(argv, **kwargs)
        alert.dispatch(self.event, self.config, root=self.root, live=True, runner=run)
        self.config['notifications']['desktop']['executable'] = '/tmp/changed-notification'
        alert.dispatch(self.event, self.config, root=self.root, live=True, runner=run, resume_permission=True)
        self.assertFalse(any(c[0] == '/tmp/changed-notification' for c in calls))

    def test_cli_ledger_failure_after_send_does_not_claim_external_send_false(self):
        event_path = self.root / 'event.json'
        event_path.write_text(json.dumps(self.event))
        (self.root / 'podcast_config.json').write_text(json.dumps(self.config))
        output = io.StringIO()
        original_dispatch, original_persist = alert.dispatch, alert.persist
        writes = []
        def persist(root, kind, record):
            writes.append(record['state'])
            if len(writes) == 2:
                raise sqlite3.OperationalError('disk')
            return original_persist(root, kind, record)
        def dispatch(event, config, **kwargs):
            return original_dispatch(event, config, root=self.root, runner=self.runner, **kwargs)
        with mock.patch.object(alert, 'ROOT', self.root), mock.patch.object(alert, 'dispatch', side_effect=dispatch), \
             mock.patch.object(alert, 'persist', side_effect=persist), \
             mock.patch('sys.argv', ['podcast_alert.py', '--event', str(event_path), '--live']), contextlib.redirect_stdout(output):
            self.assertEqual(alert.main(), 2)
        self.assertEqual(len(self.argv), 2)
        with alert.connect(self.root) as db:
            unresolved = alert.latest(db, alert.fingerprint(self.event), 'desktop')
        self.assertEqual(unresolved['state'], 'RESERVED')
        self.assertTrue(unresolved['dispatch_started'])
        receipt = json.loads(output.getvalue())
        self.assertTrue(receipt['external_send'])
        self.assertTrue(receipt['channels']['desktop']['verify_original_only'])
        self.assertEqual(receipt['channels']['feishu']['state'], 'SENT')

    def test_native_records_acceptance_without_claiming_visibility(self):
        self.config['notifications']['desktop'] = {'backend': 'native', 'executable': '/tmp/fake-notification'}
        def run(argv, **kwargs):
            if argv[0] == '/tmp/fake-notification':
                data = {'authorization': 'authorized', 'alert_setting': 2}
                if '--send' in argv:
                    data.update({'submission_accepted': True, 'request_id': argv[2]})
                return subprocess.CompletedProcess(argv, 0, json.dumps(data), '')
            return self.runner(argv, **kwargs)
        result = alert.dispatch(self.event, self.config, root=self.root, live=True, runner=run)
        self.assertEqual(result['channels']['desktop']['state'], 'REQUEST_ACCEPTED_NOT_PROVEN_VISIBLE')
        self.assertEqual(result['status'], 'DISPATCH_RECORDED_VISIBILITY_UNPROVEN')

    def test_reconcile_accepts_documented_shortcut_messages_contract(self):
        self.send(live=True)
        def get(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, json.dumps({'ok': True, 'identity': 'bot', 'data': {'messages': [
                self.message(content={'text': self.event['message']})], 'total': 1}}), '')
        result = alert.reconcile(self.event, self.config, root=self.root, live=True, runner=get)
        self.assertEqual(result['channels']['feishu']['state'], 'VERIFIED_CONTENT')

    def test_reconcile_requires_exact_message_id_and_body(self):
        self.send(live=True)
        def get(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, json.dumps({'ok': True, 'identity': 'bot', 'data': {'items': [
                self.message(body={'content': json.dumps({'text': self.event['message']})})]}}), '')
        result = alert.reconcile(self.event, self.config, root=self.root, live=True, runner=get)
        self.assertEqual(result['channels']['feishu']['state'], 'VERIFIED_CONTENT')
        self.assertEqual(result['channels']['desktop']['state'], 'DISPATCHED_NOT_PROVEN_VISIBLE')
        self.event['message'] = 'later edited event file'
        result = alert.reconcile(self.event, self.config, root=self.root, live=True, runner=get)
        self.assertEqual(result['channels']['feishu']['state'], 'CONTENT_MISMATCH')

    def test_no_assets_then_bind_edition_and_base_persists_without_resending(self):
        event = {k: v for k, v in self.event.items() if k not in {'edition_id', 'base_record_id'}}
        first = alert.dispatch({**event, 'checkpoint': '17点'}, self.config, root=self.root, runner=self.runner, live=True)
        self.assertEqual(first['channels']['feishu']['state'], 'SENT')
        second = self.send(live=True)
        for channel in alert.CHANNELS:
            self.assertTrue(second['channels'][channel]['deduplicated'])
            with alert.connect(self.root) as db:
                bound = alert.latest(db, alert.fingerprint(event), channel)
                self.assertEqual(bound['event']['edition_id'], self.event['edition_id'])
                self.assertEqual(bound['event']['base_record_id'], self.event['base_record_id'])
        self.assertEqual(len(self.argv), 2)
        # A distinct program or release date must keep its own incident.
        for override in ({'program_id': 'other-show'}, {'release_date': '2030-04-28'}):
            alert.dispatch({**event, **override}, self.config, root=self.root, runner=self.runner, live=True)
        self.assertEqual(len(self.argv), 6)
        with self.assertRaises(alert.AlertError):
            alert.dispatch({**event, 'checkpoint': 'whenever'}, self.config, root=self.root, runner=self.runner, live=True)
        self.assertEqual(len(self.argv), 6)

    def test_conflicting_edition_never_picks_up_different_editions_base_row(self):
        self.event.pop('base_record_id')
        self.send(live=True)
        def snapshot():
            with alert.connect(self.root) as db:
                return db.execute('SELECT * FROM events ORDER BY event_id').fetchall()
        original = snapshot()
        changed = {**self.event, 'edition_id': 'edition_B', 'base_record_id': 'row_B'}
        for operation, live in [(alert.dispatch, True), (alert.reconcile, False), (alert.reconcile, True)]:
            result = operation(changed, self.config, root=self.root, runner=self.runner, live=live)
            for channel in alert.CHANNELS:
                conflict = result['channels'][channel]
                self.assertEqual(conflict['state'], 'ASSET_BINDING_CONFLICT')
                self.assertEqual(conflict['conflicting_fields'], ['edition_id'])
                self.assertEqual(conflict['recorded'], {'edition_id': [self.event['edition_id']]})
                self.assertEqual(conflict['incoming']['base_record_id'], 'row_B')
            self.assertEqual(snapshot(), original)
        self.assertEqual(len(self.argv), 2)
        # Only a row with the original edition can enrich this incident.
        self.event['base_record_id'] = 'row_A'
        recovered = self.send(live=True)
        for channel in alert.CHANNELS:
            self.assertEqual(recovered['channels'][channel]['event']['base_record_id'], 'row_A')
        self.assertEqual(len(self.argv), 2)

    def test_asset_conflict_blocks_even_previously_unattempted_channel(self):
        self.event.pop('edition_id')
        self.config['notifications']['desktop'] = {'backend': 'unavailable'}
        self.send(live=True)
        self.config['notifications']['desktop'] = {'backend': 'osascript', 'sound': 'Glass'}
        incoming = {**self.event, 'base_record_id': 'other_row', 'edition_id': 'other_edition'}
        denied = alert.dispatch(incoming, self.config, root=self.root, runner=self.runner, live=True)
        for channel in alert.CHANNELS:
            self.assertEqual(denied['channels'][channel]['conflicting_fields'], ['base_record_id'])
        self.assertEqual([a[0] for a in self.argv], ['lark-cli'])
        with alert.connect(self.root) as db:
            self.assertIsNone(alert.latest(db, alert.fingerprint(self.event), 'desktop'))

    def test_unlinked_asset_id_cannot_be_joined_without_shared_identifier(self):
        self.event.pop('base_record_id')
        self.send(live=True)
        self.event.pop('edition_id')
        self.event['base_record_id'] = 'unattributed_row'
        result = self.send(live=True)
        for channel in alert.CHANNELS:
            self.assertEqual(result['channels'][channel]['reason'], 'NO_SHARED_ASSET_ID')
        self.assertEqual(len(self.argv), 2)

    def test_existing_v1_keys_and_collected_provider_ids_survive_migration(self):
        self.config['destination'] = {'program_id': 'synthetic-podcast'}
        encoded = json.dumps([self.event[k] for k in ('edition_id', 'release_date', 'checkpoint', 'issue_code')], separators=(',', ':'))
        old_key = hashlib.sha256(encoded.encode()).hexdigest()
        old = {'event': self.event, 'schema_version': 1, 'channel': 'feishu', 'state': 'VERIFIED_CONTENT',
               'event_key': old_key, 'message_id': 'om_historical', 'idempotency_key': 'original-explicit-key',
               'owner_open_id': 'ou_test', 'feishu_identity': 'bot'}
        with alert.connect(self.root, writable=True) as db:
            alert.append(db, 'RECONCILED', old)
        self.event.pop('edition_id')
        self.event.pop('base_record_id')
        self.event['checkpoint'] = '1700'
        result = self.send(live=True)
        self.assertEqual([a[0] for a in self.argv], ['osascript'])
        self.assertEqual(result['channels']['feishu']['idempotency_key'], 'original-explicit-key')
        def read(argv, **kwargs):
            self.assertIn('om_historical', argv)
            return subprocess.CompletedProcess(argv, 0, json.dumps({'ok': True, 'identity': 'bot', 'data': {'messages': [
                self.message(message_id='om_historical', content=self.event['message'])]}}), '')
        checked = alert.reconcile(self.event, self.config, root=self.root, runner=read, live=True)['channels']['feishu']
        self.assertTrue(checked['verified_original_target_sender_content'])
        self.assertEqual(checked['event_key'], old_key)

    def test_killed_process_after_reserve_can_be_taken_over_without_duplicate(self):
        event = json.dumps(self.event)
        config = json.dumps(self.config['notifications'])
        # A separate interpreter exits while holding the channel lock and after committing its reservation.
        child = '''import json, os, sys, podcast_alert as p
from pathlib import Path
root, event, cfg = Path(sys.argv[1]), json.loads(sys.argv[2]), json.loads(sys.argv[3])
with p.channel_lock(root, 'feishu'):
    p.reserve(root, p.normalize(event), 'feishu', cfg)
    os._exit(23)
'''
        result = subprocess.run([os.sys.executable, '-c', child, str(self.root), event, config], cwd=Path(alert.__file__).parent, check=False)
        self.assertEqual(result.returncode, 23)
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda _: self.send(live=True), range(6)))
        self.assertEqual([a[0] for a in self.argv].count('lark-cli'), 1)
        self.assertEqual([a[0] for a in self.argv].count('osascript'), 1)

    def test_crash_after_send_marker_does_not_replay_legacy_or_new_records(self):
        record, _ = alert.reserve(self.root, alert.normalize(self.event), 'feishu', self.config['notifications'])
        alert.persist(self.root, 'RESULT', {**record, 'dispatch_started': True})
        for _ in range(3):
            self.assertEqual(self.send(live=True)['channels']['feishu']['state'], 'UNKNOWN')
        checked = alert.reconcile(self.event, self.config, root=self.root, runner=self.runner, live=True)
        self.assertEqual(checked['channels']['feishu']['state'], 'UNKNOWN')
        self.assertEqual([a[0] for a in self.argv], ['osascript'])

    def test_proven_not_submitted_retries_bound_and_never_switches_identity(self):
        attempts = []
        def missing(argv, **kwargs):
            if argv[0] == 'lark-cli':
                attempts.append(argv)
                raise FileNotFoundError('cli')
            return self.runner(argv, **kwargs)
        def submit():
            return alert.dispatch(self.event, self.config, root=self.root, live=True, runner=missing)
        submit()
        self.config['notifications']['owner_open_id'] = 'ou_changed'
        self.assertEqual(submit()['channels']['feishu']['state'], 'BINDING_MISMATCH')
        self.config['notifications']['owner_open_id'] = 'ou_test'
        for _ in range(5):
            last = submit()['channels']['feishu']
        self.assertEqual(len(attempts), alert.MAX_ATTEMPTS)
        self.assertEqual(last['attempt'], alert.MAX_ATTEMPTS)
        self.assertTrue(last['proven_unsubmitted'])
        self.assertEqual(len({a[-1] for a in attempts}), 1)
        self.assertEqual(len(self.argv), 1)

    def test_ambiguous_cli_failure_stays_unknown_even_for_permission_resume(self):
        calls = []
        def rejected(argv, **kwargs):
            calls.append(argv)
            if argv[0] == 'lark-cli':
                return subprocess.CompletedProcess(argv, 1, '', '{"ok":false,"error":{"type":"transport"}}')
            return self.runner(argv, **kwargs)
        for _ in range(3):
            result = alert.dispatch(self.event, self.config, root=self.root, live=True, runner=rejected, resume_permission=True)
            self.assertEqual(result['channels']['feishu']['state'], 'UNKNOWN')
        self.assertEqual(len(calls), 2)

    def test_readback_requires_target_app_non_deleted_text_and_exact_message(self):
        self.send(live=True)
        for override in [{'chat_id': 'oc_wrong'}, {'deleted': True}, {'deleted': None}, {'msg_type': 'image'},
                         {'sender': {'id': 'cli_wrong', 'id_type': 'app_id', 'sender_type': 'app'}},
                         {'sender': {'id': 'cli_owner', 'id_type': 'app_id', 'sender_type': 'user'}},
                         {'message_id': 'om_other'}]:
            with self.subTest(override=override):
                def read(argv, **kwargs):
                    self.assertIn('+messages-mget', argv)
                    return subprocess.CompletedProcess(argv, 0, json.dumps({'ok': True, 'identity': 'bot', 'data': {'messages': [
                        self.message(content=self.event['message'], **override)]}}), '')
                checked = alert.reconcile(self.event, self.config, root=self.root, runner=read, live=True)
                self.assertEqual(checked['channels']['feishu']['state'], 'CONTENT_MISMATCH')
                self.assertFalse(checked['channels']['feishu']['verified_original_target_sender_content'])
        self.assertEqual(len(self.argv), 2)

    def test_received_id_with_wrong_send_chat_is_only_checked_by_original_id(self):
        def send(argv, **kwargs):
            if argv[0] == 'lark-cli':
                self.argv.append(argv)
                return subprocess.CompletedProcess(argv, 0, '{"ok":true,"identity":"bot","data":{"message_id":"om_wrong","chat_id":"oc_other"}}', '')
            return self.runner(argv, **kwargs)
        for _ in range(2):
            result = alert.dispatch(self.event, self.config, root=self.root, runner=send, live=True)
            self.assertEqual(result['channels']['feishu']['state'], 'SEND_TARGET_UNVERIFIED')
            self.assertEqual(result['channels']['feishu']['message_id'], 'om_wrong')
        self.assertEqual(len(self.argv), 2)

    def test_unknown_native_delivery_reconciles_original_request_without_resend(self):
        self.config['notifications']['desktop'] = {'backend': 'native', 'executable': '/tmp/original'}
        calls = []
        stored = False
        def run(argv, **kwargs):
            calls.append(argv)
            if '--settings' in argv:
                return subprocess.CompletedProcess(argv, 0, '{"authorization":"authorized","alert_setting":2}', '')
            if '--send' in argv:
                raise subprocess.TimeoutExpired(argv, 40)
            if '--verify-delivered' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps({'request_id': argv[2], 'recorded_in_notification_center': stored}), '')
            return self.runner(argv, **kwargs)
        first = alert.dispatch(self.event, self.config, root=self.root, runner=run, live=True)
        original = first['channels']['desktop']['request_id']
        checked = alert.reconcile(self.event, self.config, root=self.root, runner=run, live=True)['channels']['desktop']
        self.assertEqual(checked['state'], 'UNKNOWN')
        self.assertFalse(checked['recorded_in_notification_center_now'])
        stored = True
        checked = alert.reconcile(self.event, self.config, root=self.root, runner=run, live=True)['channels']['desktop']
        self.assertEqual(checked['state'], 'RECORDED_IN_NOTIFICATION_CENTER_NOT_PROVEN_VISIBLE')
        self.assertFalse(checked['visible_banner_verified'])
        self.assertEqual([a[2] for a in calls if '--verify-delivered' in a], [original, original])
        self.assertEqual(len([a for a in calls if '--send' in a]), 1)

    def test_bad_channel_config_does_not_suppress_other_channel(self):
        self.config['notifications']['desktop'] = {'backend': 'native', 'executable': 'relative'}
        result = self.send(live=True)
        self.assertEqual(result['channels']['desktop']['state'], 'BLOCKED_CONFIG')
        self.assertEqual(result['channels']['feishu']['state'], 'SENT')
        self.config['notifications']['desktop'] = {'backend': 'osascript', 'sound': 'Glass'}
        self.config['notifications']['feishu_identity'] = 'user'
        result = self.send(live=True)
        self.assertEqual(result['channels']['desktop']['state'], 'DISPATCHED_NOT_PROVEN_VISIBLE')
        self.assertEqual(result['channels']['feishu']['state'], 'BLOCKED_CONFIG')
        self.assertEqual(len(self.argv), 2)

    def test_live_worker_holding_desktop_lock_does_not_delay_or_duplicate_feishu(self):
        with alert.channel_lock(self.root, 'desktop') as held:
            self.assertTrue(held)
            r = self.send(live=True)
            self.assertEqual(r['channels']['desktop']['state'], 'CHANNEL_BUSY')
            self.assertEqual(r['channels']['feishu']['state'], 'SENT')
        r = self.send(live=True)
        self.assertEqual(r['channels']['desktop']['state'], 'DISPATCHED_NOT_PROVEN_VISIBLE')
        self.assertTrue(r['channels']['feishu']['deduplicated'])
        self.assertEqual([a[0] for a in self.argv], ['lark-cli', 'osascript'])

    def test_missing_database_writes_independent_health_only_and_never_sends(self):
        (self.root / 'publication_ledger.sqlite3').unlink()
        error_output = io.StringIO()
        with contextlib.redirect_stderr(error_output):
            result = self.send(live=True)
        self.assertFalse(result['external_send'])
        self.assertEqual(result['status'], 'UNRESOLVED')
        self.assertEqual(self.argv, [])
        health = [json.loads(line) for line in alert.fault_path(self.root).read_text().splitlines()]
        self.assertEqual([r['channel'] for r in health], list(alert.CHANNELS))
        self.assertEqual(len(error_output.getvalue().splitlines()), 2)
        self.assertFalse((self.root / 'publication_ledger.sqlite3').exists())

    def test_result_write_failure_preserves_exact_feishu_receipt_for_reconciliation(self):
        persist = alert.persist
        def fail(root, kind, record):
            if record.get('message_id') == 'om_sent':
                raise sqlite3.OperationalError('disk')
            persist(root, kind, record)
        with mock.patch.object(alert, 'persist', side_effect=fail), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.send(live=True)['channels']['feishu']['state'], 'ALERT_LEDGER_UNAVAILABLE')
        self.assertEqual(self.send(live=True)['channels']['feishu']['state'], 'UNKNOWN')
        def read(argv, **kwargs):
            self.assertEqual(argv[2], '+messages-mget')
            self.assertIn('om_sent', argv)
            return subprocess.CompletedProcess(argv, 0, json.dumps({'ok': True, 'identity': 'bot', 'data': {'messages': [
                self.message(content=self.event['message'])]}}), '')
        checked = alert.reconcile(self.event, self.config, root=self.root, runner=read, live=True)['channels']['feishu']
        self.assertEqual(checked['state'], 'VERIFIED_CONTENT')
        self.assertEqual(len(self.argv), 2)


if __name__ == '__main__':
    unittest.main()
