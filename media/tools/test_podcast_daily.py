"""Safety regression tests. Synthetic temp editions; no live network or account calls."""
import io
import json
from pathlib import Path
import sqlite3
import shutil
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta
import wave

import podcast_daily as d


class DailySafety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.out = self.root / 'p0/2030-11-07/daily'
        self.out.mkdir(parents=True)
        d.dump(self.root / 'podcast_config.json', {'publication_policy': {'enabled': True}})
        owner = self.root
        fixture_id = '1' * 24
        for target, values in ((d, {'PROGRAM_ID': fixture_id, 'PROGRAM_TITLE': 'Demo',
                                    'ACCOUNT_REF': 'xiaoyuzhou:podcast:' + fixture_id,
                                    'REVIEW_BASE_URL': 'https://example.invalid/base/demo',
                                    'REVIEW_BASE_TOKEN': 'demo-base', 'REVIEW_TABLE_ID': 'demo-table',
                                    'OWNER_DISPLAY_NAME': 'Demo Owner', 'VOICE_DISPLAY_NAME': 'Demo Voice'}),
                               (d.owner, {'MODEL': 'demo-tts', 'VOICE': 'demo-voice',
                                          'BASE': 'https://synthetic.aliyuncs.com/api/v1'})):
            mocks = patch.multiple(target, **values)
            mocks.start()
            self.addCleanup(mocks.stop)
        network = patch('socket.socket.connect', side_effect=AssertionError('offline test attempted a network connection'))
        network.start()
        self.addCleanup(network.stop)
        d.dump(owner / 'owner_voice_binding.json', {'owner_audition_accepted': True, 'voice_id': d.owner.VOICE, 'model': d.owner.MODEL})
        db = sqlite3.connect(self.root / 'publication_ledger.sqlite3')
        db.executescript('''CREATE TABLE voice_calls(call_id TEXT PRIMARY KEY,month TEXT,status TEXT,reserved_cny REAL,estimated_cny REAL,input_tokens INTEGER,output_tokens INTEGER,request_id TEXT,asset_sha256 TEXT,created_at TEXT);
        CREATE TABLE publications(story_id TEXT,edition_id TEXT,channel TEXT,account_ref TEXT,asset_sha256 TEXT,status TEXT,approval_ref TEXT,remote_url TEXT,updated_at TEXT);''')
        db.close()
        self.plain = '第一，测试买家账单。第二，测试模板。第三，测试处理期限。'
        (self.out / 'podcast_script.txt').write_text(self.plain)
        (self.out / 'tts_input.txt').write_text('[curious]' + self.plain)
        d.dump(self.out / 'episode_metadata.json', {'title': '测试专用，不发布', 'description': '临时测试文件'})
        d.dump(self.out / 'voice_direction.json', {'model': d.owner.MODEL, 'voice_display_name': d.VOICE_DISPLAY_NAME, 'rate': 1.0, 'minimum_actual_duration_seconds': 180, 'instruction': '用本人声线自然表达。'})
        (self.out / 'facts.md').write_text('Synthetic test facts, not production content.')
        self.manifest = self.out / 'production_manifest.json'
        self.stage_and_review()

    def tearDown(self):
        self.tmp.cleanup()

    def stage_and_review(self):
        if self.manifest.exists():
            self.manifest.unlink()
        d.stage(self.out, 'synthetic-story', 'synthetic-edition', '2030-11-07', 'writer', self.root)
        job = d.load_job(self.manifest, self.root, require_reviews=False)
        value = job['job']
        for role in ('facts', 'editor'):
            evidence = self.out / (role + '_review.md')
            evidence.write_text('Synthetic independent test review: ' + role)
            value['reviews'][role] = {'status': 'PASS', 'reviewer': role + '-reviewer', 'bundle_sha256': job['bundle_sha256'],
                                      'evidence_file': evidence.name, 'evidence_sha256': d.sha(evidence.read_bytes())}
        d.dump(self.manifest, value)

    def db_rows(self):
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            return db.execute('SELECT call_id,status,estimated_cny FROM voice_calls ORDER BY call_id').fetchall()

    def test_plus_voice_uses_bound_audition_rate_and_character_billing(self):
        old_job = d.load_job(self.manifest, self.root)
        old_fingerprint = d.call_fingerprint(old_job)
        new_voice = d.PLUS_MODEL + '-example'
        binding = self.root / 'selected_voice.json'
        d.dump(binding, {'owner_audition_accepted': True, 'model': d.PLUS_MODEL, 'voice_id': new_voice})
        config_path = self.root / 'podcast_config.json'
        config = json.loads(config_path.read_text())
        config['historical_voice'] = {'model': d.owner.MODEL, 'id': d.owner.VOICE,
                                      'display_name': d.VOICE_DISPLAY_NAME, 'native_rate': 1}
        config['voice'] = {'model': d.PLUS_MODEL, 'id': new_voice, 'display_name': 'Selected demo voice',
                           'native_rate': 1.1, 'acceptance_path': binding.name,
                           'acceptance_sha256': d.sha(binding.read_bytes()), 'effective_release_date': '2030-11-07'}
        d.dump(config_path, config)
        self.assertEqual(d.call_fingerprint(d.load_job(self.manifest, self.root)), old_fingerprint)
        with self.assertRaisesRegex(d.GateError, 'CURRENT_OWNER_VOICE'):
            d.prepare(self.manifest, self.root)

        profile_path = self.out / 'voice_direction.json'
        profile = json.loads(profile_path.read_text())
        profile.update(model=d.PLUS_MODEL, voice_id=new_voice, voice_display_name=config['voice']['display_name'], rate=1.1)
        d.dump(profile_path, profile)
        self.stage_and_review()
        job = d.load_job(self.manifest, self.root)
        replies = [{'output': {'status': 'OK', 'target_model': d.PLUS_MODEL}},
                   {'request_id': 'synthetic-plus', 'usage': {'characters': 1000},
                    'output': {'audio': {'url': 'https://synthetic.aliyuncs.com/audio.wav'}}}]
        with patch.object(d.owner, 'api', side_effect=replies) as api, patch.object(d, 'download_audio', return_value=b'RIFFsynthetic'):
            receipt = d.tts_once(job, self.root, 'SYNTHETIC_TEST_KEY')
        request = api.call_args.args[2]
        self.assertEqual(request['input']['voice'], new_voice)
        self.assertEqual(request['input']['rate'], 1.1)
        self.assertEqual(api.call_args.kwargs, {'base': d.PLUS_API})
        self.assertAlmostEqual(receipt['calculated_list_price_cny'], .14)
        self.assertEqual(receipt['voice_id'], new_voice)
        self.assertEqual(len(self.db_rows()), 2)

    def raw_wav(self, seconds):
        stream = io.BytesIO()
        with wave.open(stream, 'wb') as out:
            out.setnchannels(1); out.setsampwidth(2); out.setframerate(24000)
            out.writeframes(b'\x00\x00' * (seconds * 24000))
        return stream.getvalue()

    def perform_mocked_prepare(self, seconds=181, output_tokens=2000, asr_seconds=None, asr_text=None, replace_scheduled=None):
        requests = []
        def fake_api(key, path, body):
            self.assertEqual(key, 'SYNTHETIC_TEST_KEY')
            requests.append((path, body))
            if path.endswith('customization'):
                return {'output': {'status': 'OK', 'target_model': d.owner.MODEL}}
            return {'request_id': 'synthetic-request', 'usage': {'input_tokens': 100, 'output_tokens': output_tokens},
                    'output': {'audio': {'url': 'https://synthetic.aliyuncs.com/audio.wav?temporary=DO_NOT_PERSIST'}}}
        transcript = {'id': 'synthetic-asr', 'usage': {'seconds': seconds if asr_seconds is None else asr_seconds}, 'choices': [{'message': {'content': self.plain if asr_text is None else asr_text}}]}
        class Opener:
            def open(self, request, timeout):
                return io.BytesIO(json.dumps(transcript).encode())
        with patch.object(d.owner, 'api', side_effect=fake_api), patch.object(d, 'download_audio', return_value=self.raw_wav(seconds)), patch.object(d.urllib.request, 'build_opener', return_value=Opener()):
            result = d.prepare(self.manifest, self.root, live=True, key_provider=lambda: 'SYNTHETIC_TEST_KEY',
                               replace_scheduled=replace_scheduled)
        return result, requests

    def ready_with_approval(self, current):
        result, _ = self.perform_mocked_prepare()
        # Creation time is intentionally fixed only inside this synthetic fixture.
        result['approval_opened_at'] = (current - timedelta(hours=12)).isoformat()
        d.dump(self.out / 'prepared_manifest.json', result)
        evidence = self.out / 'feishu_readback.json'
        evidence.write_text('Synthetic owner history/current-row receipt; never a production approval.')
        proof = {'edition_id': 'synthetic-edition', 'production_bundle_sha256': result['production_bundle_sha256'],
                 'audio_sha256': result['audio']['sha256'], 'status': '批准小宇宙发布', 'owner_verified': True,
                 'source': 'feishu-current-row-and-owner-history', 'base_url': d.REVIEW_BASE_URL,
                 'latest_owner_decision': 'APPROVE', 'no_subsequent_rejection': True, 'current_row_matches_bundle': True,
                 'record_id': 'synthetic-row', 'evidence_file': evidence.name, 'evidence_sha256': d.sha(evidence.read_bytes()),
                 'checked_at': current.isoformat(), 'approved_at': (current - timedelta(hours=1)).isoformat()}
        d.dump(self.out / 'feishu_approval_verified.json', proof)
        d.dump(self.out / 'feishu_binding.json', {'base_url': d.REVIEW_BASE_URL, 'table_id': d.REVIEW_TABLE_ID,
               'record_id': 'synthetic-row', 'edition_id': 'synthetic-edition',
               'production_bundle_sha256': result['production_bundle_sha256']})
        self.live_row = {'ok': True, 'identity': 'user', 'data': {
            'fields': ['版本', '审核状态', '选题', '发布简介', '口播正文', '语速', '时长（秒）', '完整音频'],
            'data': [['synthetic-edition', ['批准小宇宙发布'], result['title'], result['description'], self.plain, 1.0,
                      result['audio']['actual_duration_seconds'], [{'name': 'podcast.mp3', 'size': result['audio']['bytes'], 'file_token': 'synthetic-resource'}]]],
            'record_id_list': ['synthetic-row'], 'rev': 4, 'has_more': False}}
        self.live_history = {'ok': True, 'identity': 'user', 'data': {'has_more': False, 'items': [
            {'rev': 4, 'create_time': int((current-timedelta(hours=1)).timestamp()), 'operator': d.OWNER_DISPLAY_NAME,
             'field_changes': [{'field_name': '审核状态', 'after': '批准小宇宙发布'}]},
            {'rev': 3, 'create_time': int((current-timedelta(hours=2)).timestamp()), 'operator': d.OWNER_DISPLAY_NAME,
             'field_changes': [{'field_name': '完整音频', 'after': 'synthetic-resource'}]}]}}
        self.live_get_calls = 0
        self.live_download_enabled = True
        self.live_revoke_on_second_get = False
        return result, proof

    def fake_live_cli(self, args, root):
        if '+record-get' in args:
            self.live_get_calls += 1
            value = json.loads(json.dumps(self.live_row))
            if self.live_revoke_on_second_get and self.live_get_calls > 1:
                value['data']['data'][0][1] = ['待本人审核']; value['data']['rev'] += 1
            return value
        if '+record-history-list' in args:
            return json.loads(json.dumps(self.live_history))
        if '+record-download-attachment' in args:
            path = root / args[args.index('--output') + 1]
            if self.live_download_enabled:
                path.write_bytes((self.out / 'podcast.mp3').read_bytes())
            return {'ok': True, 'identity': 'user', 'data': {'downloaded': [{'saved_path': str(path)}]}}
        self.fail('Unexpected live command: ' + args[1])

    def test_dry_run_never_reads_credential_calls_network_or_changes_ledger(self):
        before = (self.root / 'publication_ledger.sqlite3').read_bytes()
        with patch.object(d.owner, 'api', side_effect=AssertionError('network forbidden')):
            result = d.prepare(self.manifest, self.root, key_provider=lambda: self.fail('key read'))
        self.assertEqual(result['status'], 'DRY_RUN_READY')
        self.assertEqual(result['release_at'], '2030-11-07T07:00:00+08:00')
        self.assertEqual(result['schedule_approved_at'], '2030-11-07T06:00:00+08:00')
        self.assertEqual(result['prepare_at'], '2030-11-06T18:00:00+08:00')
        self.assertFalse(result['charged'])
        self.assertEqual(before, (self.root / 'publication_ledger.sqlite3').read_bytes())

    def test_changed_script_fails_before_charge(self):
        (self.out / 'podcast_script.txt').write_text(self.plain + '更改')
        with self.assertRaisesRegex(d.GateError, 'HASH_MISMATCH'):
            d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('key read'))
        self.assertFalse(self.db_rows())

    def test_self_review_cannot_pass(self):
        value = json.loads(self.manifest.read_text()); value['reviews']['facts']['reviewer'] = 'writer'; d.dump(self.manifest, value)
        with self.assertRaisesRegex(d.GateError, 'SELF_REVIEW'):
            d.prepare(self.manifest, self.root)

    def test_native_1_5_rejected_even_when_hashes_are_updated(self):
        profile = json.loads((self.out / 'voice_direction.json').read_text()); profile['rate'] = 1.5; d.dump(self.out / 'voice_direction.json', profile)
        with self.assertRaisesRegex(d.GateError, 'NATIVE_RATE'):
            self.stage_and_review()
        self.assertFalse(self.db_rows())

    def test_monthly_cap_and_unknown_charge_block_before_key(self):
        month = d.now_shanghai().strftime('%Y-%m')
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.execute('INSERT INTO voice_calls(call_id,month,status,reserved_cny,estimated_cny) VALUES(?,?,?,?,?)', ('prior', month, 'DONE', 28, 28))
        with self.assertRaisesRegex(d.GateError, '30_CNY'):
            d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('key read'))
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db: db.execute('UPDATE voice_calls SET estimated_cny=NULL,reserved_cny=2')
        with self.assertRaisesRegex(d.GateError, 'UNKNOWN_MONTHLY'):
            d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('key read'))

    def test_identical_attempt_never_reserves_twice(self):
        d.reserve_job(self.root, 'one-tts-attempt', 'one-asr-reservation')
        d.record_call(self.root, 'one-tts-attempt', estimated_cny=.01)
        with self.assertRaisesRegex(d.GateError, 'EXISTING_ATTEMPT'):
            d.reserve_job(self.root, 'one-tts-attempt', 'one-asr-reservation')
        self.assertEqual(len(self.db_rows()), 2)
        self.assertEqual(d.budget_status(self.root)['pending_reservations'], 1)
        self.assertEqual(d.budget_status(self.root)['attempted_calls'], 1)

    def test_short_native_audio_never_reaches_asr_or_ready_state(self):
        with self.assertRaisesRegex(d.GateError, 'BELOW_MINIMUM'):
            self.perform_mocked_prepare(seconds=90)
        self.assertEqual(len(self.db_rows()), 2)
        self.assertTrue(any(x[1:] == ('QC_NOT_STARTED', 0.0) for x in self.db_rows()))
        self.assertFalse((self.out / 'prepared_manifest.json').exists())

    def test_success_then_resume_has_two_known_charges_and_no_second_key_read(self):
        result, requests = self.perform_mocked_prepare()
        self.assertGreaterEqual(result['audio']['actual_duration_seconds'], 180)
        self.assertEqual(requests[1][1]['input']['rate'], 1.0)
        self.assertEqual(requests[1][1]['input']['voice'], d.owner.VOICE)
        self.assertTrue(result['full_transcript_matches'])
        before = self.db_rows()
        resumed = d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('second key read'))
        self.assertTrue(resumed['resumed_without_charge'])
        self.assertEqual(self.db_rows(), before)
        self.assertEqual(len(before), 2)
        for f in self.out.glob('*.json'):
            self.assertNotIn('SYNTHETIC_TEST_KEY', f.read_text())
            self.assertNotIn('DO_NOT_PERSIST', f.read_text())

    def test_unapproved_is_skipped_without_ledger_mutation(self):
        before = (self.root / 'publication_ledger.sqlite3').read_bytes()
        result = d.publish_check(self.manifest, self.root, datetime(2030, 11, 7, 6, 0, tzinfo=d.TZ))
        self.assertEqual(result['status'], 'SKIP_UNAPPROVED')
        self.assertFalse(result['publish_allowed'])
        self.assertEqual(before, (self.root / 'publication_ledger.sqlite3').read_bytes())

    def test_approved_schedules_only06_to07_and_never_publishes_late(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        result, proof = self.ready_with_approval(current)
        check = d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)
        self.assertTrue(check['publish_allowed']); self.assertTrue(check['set_platform_schedule'])
        self.assertEqual(check['release_at'], '2030-11-07T07:00:00+08:00')
        late = current.replace(hour=7)
        proof.update(checked_at=late.isoformat()); d.dump(self.out / 'feishu_approval_verified.json', proof)
        check = d.publish_check(self.manifest, self.root, late)
        self.assertEqual(check['status'], 'SKIP_MISSED_SCHEDULE_NO_LATE_PUBLICATION')
        self.assertFalse(check['publish_allowed'])

    def test_approval_before_opening_and_later_rejection_cannot_release(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        self.ready_with_approval(current)
        self.live_history['data']['items'][0]['create_time'] = int((current-timedelta(days=1)).timestamp())
        with self.assertRaisesRegex(d.GateError, 'FOLLOW_VERSION_OPENING'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)
        self.live_history['data']['items'][0]['create_time'] = int((current-timedelta(hours=1)).timestamp())
        self.live_history['data']['items'].insert(0, {'rev': 5, 'create_time': int(current.timestamp()), 'operator': d.OWNER_DISPLAY_NAME,
            'field_changes': [{'field_name': '审核状态', 'after': '待本人审核'}]})
        with self.assertRaisesRegex(d.GateError, 'LATEST_BASE_DECISION'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)

    def test_changed_audio_or_duration_claim_fails_before_publication(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        result, proof = self.ready_with_approval(current)
        audio = Path(result['audio']['path']); audio.write_bytes(audio.read_bytes() + b'changed')
        with self.assertRaisesRegex(d.GateError, 'AUDIO_CHANGED'):
            d.publish_check(self.manifest, self.root, current)

    def test_existing_submission_or_published_state_is_verification_only(self):
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.execute('INSERT INTO publications(edition_id,channel,status,remote_url) VALUES(?,?,?,?)', ('synthetic-edition', 'xiaoyuzhou', 'SCHEDULED', 'https://example.invalid/synthetic'))
        result = d.publish_check(self.manifest, self.root)
        self.assertFalse(result['publish_allowed']); self.assertTrue(result['verify_remote_only'])
        self.assertEqual(result['status'], 'VERIFY_EXISTING_PLATFORM_SUBMISSION')

    def test_forged_local_approval_is_never_authority(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        self.ready_with_approval(current)
        result = d.publish_check(self.manifest, self.root, current, cli_runner=lambda *a: self.fail('Offline contacted Base'))
        self.assertFalse(result['publish_allowed']); self.assertEqual(result['status'], 'WAITING_LIVE_APPROVAL_CHECK')

    def test_live_approval_actor_missing_or_other_person_blocks(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        self.ready_with_approval(current)
        for actor in (None, '', 'UNAUTHORIZED_COLLABORATOR'):
            self.live_history['data']['items'][0]['operator'] = actor
            with self.assertRaisesRegex(d.GateError, 'APPROVAL_ACTOR'):
                d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)

    def test_asset_changed_after_approval_even_if_current_values_restored_blocks(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        self.ready_with_approval(current)
        self.live_history['data']['items'].insert(0, {'rev': 6, 'create_time': int(current.timestamp()),
             'operator': d.OWNER_DISPLAY_NAME, 'field_changes': [{'field_name': '口播正文', 'after': self.plain}]})
        with self.assertRaisesRegex(d.GateError, 'ASSET_CHANGED_AFTER_APPROVAL'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)

    def test_approval_check_rechecks_after_download_and_rejects_stale_file(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        self.ready_with_approval(current)
        self.live_revoke_on_second_get = True
        with self.assertRaisesRegex(d.GateError, 'ROW_CHANGED_DURING'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)
        self.live_revoke_on_second_get = False; self.live_download_enabled = False
        with self.assertRaisesRegex(d.GateError, 'DOWNLOADED_AUDIO_HASH'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)

    def test_incomplete_history_is_not_authority(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        self.ready_with_approval(current); self.live_history['data']['has_more'] = True
        with self.assertRaisesRegex(d.GateError, 'COMPLETE_BASE_HISTORY'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)

    def test_prepared_metadata_qc_and_ledger_cannot_be_forged(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        result, _ = self.ready_with_approval(current)
        altered = dict(result, title='unreviewed replacement'); d.dump(self.out / 'prepared_manifest.json', altered)
        with self.assertRaisesRegex(d.GateError, 'METADATA_MISMATCH'):
            d.publish_check(self.manifest, self.root, current)
        d.dump(self.out / 'prepared_manifest.json', result)
        asr = self.out / 'asr_receipt.json'; backup = asr.read_text(); asr.unlink()
        with self.assertRaisesRegex(d.GateError, 'COMPLETE_TTS_AND_ASR'):
            d.publish_check(self.manifest, self.root, current)
        asr.write_text(backup)
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db: db.execute('DELETE FROM voice_calls')
        with self.assertRaisesRegex(d.GateError, 'KNOWN_COST'):
            d.publish_check(self.manifest, self.root, current)

    def test_entire_six_yuan_reservation_blocks_prior27_7_before_charge(self):
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.execute('INSERT INTO voice_calls(call_id,month,status,reserved_cny,estimated_cny) VALUES(?,?,?,?,?)',
                       ('prior', d.now_shanghai().strftime('%Y-%m'), 'DONE', 27.7, 27.7))
        with self.assertRaisesRegex(d.GateError, '30_CNY'):
            d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('key read'))
        self.assertEqual(len(self.db_rows()), 1)

    def test_actual_over_reservation_is_recorded_and_blocks_further_calls(self):
        with self.assertRaisesRegex(d.GateError, 'RESERVATION_EXCEEDED'):
            self.perform_mocked_prepare(output_tokens=500000)
        rows = self.db_rows()
        self.assertTrue(any(x[1] == 'BUDGET_RESERVATION_EXCEEDED' and x[2] > 5 for x in rows))
        self.assertFalse((self.out / 'asr_receipt.json').exists())
        with self.assertRaisesRegex(d.GateError, 'VARIANCE_REQUIRES'):
            d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('second key read'))

    def test_nonfinite_asr_usage_keeps_unknown_reservation_and_cannot_be_ready(self):
        with self.assertRaisesRegex(d.GateError, 'ASR_USAGE_UNKNOWN'):
            self.perform_mocked_prepare(asr_seconds=float('nan'))
        self.assertFalse((self.out / 'prepared_manifest.json').exists())
        self.assertTrue(any(x[1] == 'ASR_ATTEMPTED' and x[2] is None for x in self.db_rows()))

    def test_nonstring_metadata_is_rejected_before_any_charge(self):
        d.dump(self.out / 'episode_metadata.json', {'title': ['invalid'], 'description': 'test'})
        with self.assertRaisesRegex(d.GateError, 'PUBLIC_METADATA'):
            self.stage_and_review()
        self.assertFalse(self.db_rows())

    def pending_equivalence_review(self):
        self.plain = '它，通俗地说，它。'
        (self.out / 'podcast_script.txt').write_text(self.plain)
        (self.out / 'tts_input.txt').write_text('[curious]' + self.plain)
        self.stage_and_review()
        with self.assertRaisesRegex(d.GateError, 'FULL_TRANSCRIPT_DIFF'):
            self.perform_mocked_prepare(asr_text='他，通俗的说，他。')
        job = d.load_job(self.manifest, self.root)
        evidence = self.out / 'asr_manual_review.md'
        evidence.write_text('Independent synthetic listening review: these three exact glyph substitutions preserve the spoken meaning.')
        review = {'schema_version': 1, 'status': 'PASS', 'reviewer': 'independent-listener',
                  'edition_id': 'synthetic-edition', 'production_bundle_sha256': job['bundle_sha256'],
                  'script_sha256': job['hashes']['script'],
                  'raw_asr_receipt_sha256': d.sha((self.out / 'asr_receipt.json').read_bytes()),
                  'audio_sha256': d.sha((self.out / 'podcast.mp3').read_bytes()),
                  'normalization': 'existing_norm_v1', 'diffs': [
                      {'operation': 'replace', 'script_start': 0, 'script_end': 1, 'asr_start': 0, 'asr_end': 1, 'before': '它', 'after': '他'},
                      {'operation': 'replace', 'script_start': 3, 'script_end': 4, 'asr_start': 3, 'asr_end': 4, 'before': '地', 'after': '的'},
                      {'operation': 'replace', 'script_start': 5, 'script_end': 6, 'asr_start': 5, 'asr_end': 6, 'before': '它', 'after': '他'}],
                  'evidence_file': evidence.name, 'evidence_sha256': d.sha(evidence.read_bytes())}
        d.dump(self.out / 'asr_equivalence_review.json', review)
        return review

    def test_exact_independent_asr_review_resumes_known_receipts_without_charge(self):
        self.pending_equivalence_review()
        before = self.db_rows()
        raw_asr = (self.out / 'asr_receipt.json').read_bytes()
        try:
            result = d.prepare(self.manifest, self.root, live=True, key_provider=lambda: 'SYNTHETIC_TEST_KEY')
        except d.GateError as error:
            self.fail('A hash-bound independent review must permit this exact edition: ' + str(error))
        self.assertEqual(result['transcript_qc']['status'], 'INDEPENDENT_EQUIVALENCE_PASS')
        self.assertEqual([(x['script_start'], x['before'], x['after']) for x in result['transcript_qc']['diffs']],
                         [(0, '它', '他'), (3, '地', '的'), (5, '它', '他')])
        self.assertFalse(result['full_transcript_matches'])
        self.assertFalse(result['public_approval'])
        self.assertEqual((self.out / 'asr_receipt.json').read_bytes(), raw_asr)
        self.assertEqual([(x[0], x[2]) for x in self.db_rows()], [(x[0], x[2]) for x in before])

    def test_asr_equivalence_resume_never_reads_key_or_network(self):
        self.pending_equivalence_review()
        with patch.object(d.owner, 'api', side_effect=AssertionError('network forbidden')), patch.object(d.urllib.request, 'build_opener', side_effect=AssertionError('network forbidden')):
            result = d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('known receipts must not read a key'))
        self.assertEqual(result['transcript_qc']['status'], 'INDEPENDENT_EQUIVALENCE_PASS')

    def test_asr_equivalence_rejects_changed_review_scope_and_self_review(self):
        original = self.pending_equivalence_review()
        for field, value in [('reviewer', 'writer'), ('status', 'PENDING'), ('edition_id', 'another-edition'),
                             ('production_bundle_sha256', '0' * 64), ('script_sha256', '0' * 64),
                             ('raw_asr_receipt_sha256', '0' * 64), ('audio_sha256', '0' * 64),
                             ('normalization', 'global-homophones'), ('evidence_sha256', '0' * 64)]:
            with self.subTest(field=field):
                review = dict(original); review[field] = value
                d.dump(self.out / 'asr_equivalence_review.json', review)
                with self.assertRaisesRegex(d.GateError, 'ASR_EQUIVALENCE'):
                    d.prepare(self.manifest, self.root, live=True, key_provider=lambda: 'SYNTHETIC_TEST_KEY')

    def test_asr_equivalence_rejects_changed_diff_or_missing_evidence(self):
        original = self.pending_equivalence_review()
        for change in ('position', 'glyph', 'omitted', 'boolean_position', 'missing_evidence', 'empty_evidence'):
            with self.subTest(change=change):
                review = json.loads(json.dumps(original))
                if change == 'position': review['diffs'][0]['script_start'] = 1
                if change == 'glyph': review['diffs'][0]['after'] = '她'
                if change == 'omitted': review['diffs'].pop()
                if change == 'boolean_position': review['diffs'][0]['script_start'] = False
                if change == 'missing_evidence': review['evidence_file'] = 'absent.md'
                if change == 'empty_evidence':
                    (self.out / 'empty.md').write_text(' ')
                    review.update(evidence_file='empty.md', evidence_sha256=d.sha(b' '))
                d.dump(self.out / 'asr_equivalence_review.json', review)
                with self.assertRaisesRegex(d.GateError, 'ASR_EQUIVALENCE'):
                    d.prepare(self.manifest, self.root, live=True, key_provider=lambda: 'SYNTHETIC_TEST_KEY')

    def test_asr_equivalence_rejects_tampered_receipt_even_if_edited_to_match_script(self):
        self.pending_equivalence_review()
        path = self.out / 'asr_receipt.json'
        original = path.read_bytes()
        for text in ('她，通俗的说，他。', self.plain):
            receipt = json.loads(original); receipt['text'] = text; d.dump(path, receipt)
            with self.assertRaisesRegex(d.GateError, 'ASR_IMMUTABLE_RECEIPT_ANCHOR'):
                d.prepare(self.manifest, self.root, live=True, key_provider=lambda: 'SYNTHETIC_TEST_KEY')

    def test_asr_equivalence_is_rechecked_before_prepared_resume_and_publication(self):
        self.pending_equivalence_review()
        d.prepare(self.manifest, self.root, live=True, key_provider=lambda: 'SYNTHETIC_TEST_KEY')
        (self.out / 'asr_manual_review.md').write_text('Changed after preparation')
        for action in ('prepare', 'publish'):
            with self.subTest(action=action), self.assertRaisesRegex(d.GateError, 'ASR_EQUIVALENCE'):
                if action == 'prepare': d.prepare(self.manifest, self.root)
                else: d.publish_check(self.manifest, self.root, datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ))

    def test_cached_audio_failure_cannot_erase_a_known_asr_charge(self):
        self.pending_equivalence_review()
        path = self.out / 'podcast.wav'
        with wave.open(str(path), 'rb') as src:
            params, pcm = src.getparams(), src.readframes(src.getnframes())
        with wave.open(str(path), 'wb') as target:
            target.setparams(params); target.writeframes(b'\x01\x00' + pcm[2:])
        before = self.db_rows()
        with self.assertRaises(d.GateError):
            d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('no key read'))
        self.assertEqual(self.db_rows(), before)

    def test_asr_review_cannot_repair_or_authorize_changed_audio_or_script(self):
        self.pending_equivalence_review()
        path = self.out / 'podcast.mp3'
        original = path.read_bytes(); changed = original + b'changed'; path.write_bytes(changed)
        with self.assertRaisesRegex(d.GateError, 'AUDIO_CHANGED'):
            d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('no key read'))
        self.assertEqual(path.read_bytes(), changed)
        path.write_bytes(original)
        (self.out / 'podcast_script.txt').write_text(self.plain + '改')
        with self.assertRaisesRegex(d.GateError, 'HASH_MISMATCH'):
            d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('no key read'))

    def test_deleted_review_and_asr_rewritten_exact_cannot_upgrade_failed_qc(self):
        self.pending_equivalence_review()
        (self.out / 'asr_equivalence_review.json').unlink()
        path = self.out / 'asr_receipt.json'; receipt = json.loads(path.read_text())
        receipt['text'] = self.plain; d.dump(path, receipt)
        before = self.db_rows()
        with self.assertRaisesRegex(d.GateError, 'ASR_.*ANCHOR'):
            d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('no key read'))
        self.assertFalse((self.out / 'prepared_manifest.json').exists())
        self.assertEqual(self.db_rows(), before)

    def test_deleted_prepared_and_review_cannot_rewrite_ready_asr_as_exact(self):
        self.pending_equivalence_review()
        d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('no key read'))
        (self.out / 'prepared_manifest.json').unlink()
        (self.out / 'asr_equivalence_review.json').unlink()
        path = self.out / 'asr_receipt.json'; receipt = json.loads(path.read_text())
        receipt['text'] = self.plain; d.dump(path, receipt)
        before = self.db_rows()
        with self.assertRaisesRegex(d.GateError, 'ASR_.*ANCHOR'):
            d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('no key read'))
        self.assertFalse((self.out / 'prepared_manifest.json').exists())
        self.assertEqual([(x[0], x[2]) for x in self.db_rows()], [(x[0], x[2]) for x in before])

    def test_pinned_equivalence_review_cannot_be_replaced_with_new_derived_claims(self):
        review = self.pending_equivalence_review()
        d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('no key read'))
        review['reviewer'] = 'another-listener'
        d.dump(self.out / 'asr_equivalence_review.json', review)
        job = d.load_job(self.manifest, self.root)
        prepared = json.loads((self.out / 'prepared_manifest.json').read_text())
        with self.assertRaisesRegex(d.GateError, 'ASR_.*ANCHOR'):
            d.check_transcript(job, prepared['audio'], self.root)

    def clear_test_transcript_anchors(self):
        # Simulate a pre-upgrade database; application code has no unpin operation.
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            columns = {row[1] for row in db.execute('PRAGMA table_info(voice_calls)')}
            names = [x for x in ('asr_receipt_sha256', 'asr_equivalence_review_sha256') if x in columns]
            if names: db.execute('UPDATE voice_calls SET ' + ','.join(x + '=NULL' for x in names))

    def test_legacy_exact_cache_without_independent_review_cannot_self_anchor(self):
        self.perform_mocked_prepare()
        (self.out / 'prepared_manifest.json').unlink()
        self.clear_test_transcript_anchors()
        with self.assertRaisesRegex(d.GateError, 'ASR_.*ANCHOR'):
            d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('no key read'))

    def test_legacy_mismatch_cache_can_anchor_only_via_exact_independent_review(self):
        review = self.pending_equivalence_review()
        self.clear_test_transcript_anchors()
        result = d.prepare(self.manifest, self.root, live=True, key_provider=lambda: self.fail('no key read'))
        self.assertEqual(result['transcript_qc']['status'], 'INDEPENDENT_EQUIVALENCE_PASS')
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            row = db.execute('SELECT asr_receipt_sha256,asr_equivalence_review_sha256 FROM voice_calls WHERE call_id LIKE ?', ('owner-daily-asr-%',)).fetchone()
        self.assertEqual(row, (review['raw_asr_receipt_sha256'], d.sha((self.out / 'asr_equivalence_review.json').read_bytes())))

    def test_readonly_legacy_review_check_cannot_migrate_or_seal_the_ledger(self):
        self.pending_equivalence_review()
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.execute('CREATE TABLE legacy_voice_calls AS SELECT call_id,month,status,reserved_cny,estimated_cny,input_tokens,output_tokens,request_id,asset_sha256,created_at FROM voice_calls')
            db.execute('DROP TABLE voice_calls')
            db.execute('ALTER TABLE legacy_voice_calls RENAME TO voice_calls')
        before = (self.root / 'publication_ledger.sqlite3').read_bytes()
        job = d.load_job(self.manifest, self.root)
        audio = {'path': str(self.out / 'podcast.mp3'), 'sha256': d.sha((self.out / 'podcast.mp3').read_bytes())}
        with self.assertRaisesRegex(d.GateError, 'ASR_UNANCHORED'):
            d.check_transcript(job, audio, self.root)
        self.assertEqual((self.root / 'publication_ledger.sqlite3').read_bytes(), before)

    def test_claimed_duration_cannot_hide_a_short_actual_mp3(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        result, _ = self.ready_with_approval(current)
        short_wav = self.out / 'synthetic_short.wav'; short_wav.write_bytes(self.raw_wav(90))
        mp3 = Path(result['audio']['path'])
        d.subprocess.run([d.FFMPEG,'-y','-hide_banner','-loglevel','error','-i',str(short_wav),'-c:a','libmp3lame','-b:a','128k',str(mp3)],check=True,capture_output=True)
        changed_sha = d.sha(mp3.read_bytes()); result['audio']['sha256'] = changed_sha; result['audio']['bytes'] = mp3.stat().st_size
        d.dump(self.out / 'prepared_manifest.json', result)
        asr = json.loads((self.out / 'asr_receipt.json').read_text()); asr['audio_sha256'] = changed_sha; d.dump(self.out / 'asr_receipt.json', asr)
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.execute("UPDATE voice_calls SET asset_sha256=? WHERE status='ASR_COMPLETED'", (changed_sha,))
        with self.assertRaisesRegex(d.GateError, 'ACTUAL_APPROVED_AUDIO_DURATION'):
            d.publish_check(self.manifest, self.root, current)

    def test_bounded_text_request_is_enforced_before_charge(self):
        self.plain = '字' * 2501
        (self.out / 'podcast_script.txt').write_text(self.plain)
        (self.out / 'tts_input.txt').write_text(self.plain)
        with self.assertRaisesRegex(d.GateError, 'BOUNDED_SINGLE_EPISODE'):
            self.stage_and_review()
        self.assertFalse(self.db_rows())

    def ready_archive_policy(self, current):
        result, _ = self.ready_with_approval(current)
        self.live_row['data']['data'][0][1] = ['待本人审核']
        self.live_history['data']['items'][0]['field_changes'][0]['after'] = '待本人审核'
        cover = self.out / 'selected_cover.png'; cover.write_bytes(b'\x89PNG\r\n\x1a\nSYNTHETIC_SELECTED_COVER')
        cover_evidence = self.out / 'platform_cover.json'
        d.dump(cover_evidence, {'program_id': d.PROGRAM_ID, 'selected_cover_sha256': d.sha(cover.read_bytes()), 'visual_match': True})
        evidence = self.out / 'delivery_review.md'; evidence.write_text('Independent synthetic complete audio delivery review.')
        spec = {'schema_version': 1, 'edition_id': 'synthetic-edition', 'production_bundle_sha256': result['production_bundle_sha256'],
                'cover': {'path': cover.name, 'sha256': d.sha(cover.read_bytes()), 'platform_evidence_file': cover_evidence.name,
                          'platform_evidence_sha256': d.sha(cover_evidence.read_bytes())},
                'audio_review': {'status': 'PASS', 'reviewer': 'audio-reviewer', 'evidence_file': evidence.name,
                                 'evidence_sha256': d.sha(evidence.read_bytes()), 'bundle_sha256': result['production_bundle_sha256'],
                                 'audio_sha256': result['audio']['sha256']}}
        d.dump(self.out / 'release_package.json', spec)
        quote = 'Synthetic authorization for an offline fixture.'
        issued = (current - timedelta(minutes=5)).isoformat()
        owner_evidence = self.root / 'owner_instruction.txt'; owner_evidence.write_text(issued + '\n' + quote)
        auth = {'schema_version': 1, 'authorization_type': 'standing_archive_publish', 'source': 'owner_chat', 'owner': d.OWNER_DISPLAY_NAME,
                'quote': quote, 'quote_sha256': d.sha(quote.encode()), 'authorized_at': issued, 'program_id': d.PROGRAM_ID,
                'evidence_file': owner_evidence.name, 'evidence_sha256': d.sha(owner_evidence.read_bytes()),
                'timezone': 'Asia/Shanghai', 'release_time': '07:00', 'allow_automatic_late_publish': False}
        path = self.root / 'fixture-standing.json'; d.dump(path, auth)
        config = {'destination': {'program_id': d.PROGRAM_ID, 'program_title': d.PROGRAM_TITLE, 'platform': 'xiaoyuzhou',
                                  'cover_path': str(cover.relative_to(self.root)), 'cover_sha256': spec['cover']['sha256']},
                  'publication_policy': {'mode': 'archive_after_quality', 'enabled': True, 'standing_authorization_file': path.name,
                                         'standing_authorization_sha256': d.sha(path.read_bytes()),
                                         'quote_sha256_by_type': {'standing_archive_publish': d.sha(quote.encode()),
                                                                  'one_time_late_publish': d.sha(quote.encode())}}}
        d.dump(self.root / 'podcast_config.json', config)
        return result, auth, config

    def late_authorization(self, current):
        result, standing, config = self.ready_archive_policy(current)
        job = d.load_job(self.manifest, self.root)
        _, fingerprint = d.release_package(job, result, self.root)
        auth = {**standing, 'authorization_type': 'one_time_late_publish', 'edition_id': 'synthetic-edition',
                'version_label': 'synthetic-edition', 'release_date': '2030-11-07', 'release_package_sha256': fingerprint}
        path = self.out / 'fixture-late.json'; d.dump(path, auth)
        return path, d.sha(path.read_bytes())

    def test_standing_authority_schedules_archived_pending_row_without_fake_owner_approval(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        self.ready_archive_policy(current)
        try:
            check = d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)
        except d.GateError as error:
            self.fail('Standing owner instruction must allow this archived quality-passed edition: ' + str(error))
        self.assertTrue(check['publish_allowed'])
        self.assertTrue(check['set_platform_schedule'])
        self.assertEqual(check['authority_source'], 'owner_standing_chat+live_Base_archive')
        self.assertEqual(self.live_row['data']['data'][0][1], ['待本人审核'])
        self.assertFalse(check['owner_episode_approved'])

    def test_standing_authority_still_cannot_automatically_publish_late(self):
        current = datetime(2030, 11, 7, 10, 0, tzinfo=d.TZ)
        self.ready_archive_policy(current)
        check = d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)
        self.assertFalse(check['publish_allowed'])
        self.assertEqual(check['status'], 'SKIP_MISSED_SCHEDULE_NO_LATE_PUBLICATION')

    def test_exact_chat_authorization_can_release_only_the_bound_late_edition_today(self):
        current = datetime(2030, 11, 7, 10, 0, tzinfo=d.TZ)
        path, fingerprint = self.late_authorization(current)
        check = d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli,
                                authorization=path, authorization_sha256=fingerprint)
        self.assertTrue(check['publish_allowed'])
        self.assertFalse(check['set_platform_schedule'])
        self.assertTrue(check['publish_immediately'])
        self.assertEqual(check['authority_source'], 'owner_one_time_late_chat+live_Base_archive')
        self.assertFalse(check['owner_episode_approved'])
        tomorrow = current + timedelta(days=1)
        with self.assertRaisesRegex(d.GateError, 'ONE_TIME'):
            d.publish_check(self.manifest, self.root, tomorrow, live_check=True, cli_runner=self.fake_live_cli,
                            authorization=path, authorization_sha256=fingerprint)

    def test_archive_authority_never_overrides_real_return_pause_or_withdrawal(self):
        current = datetime(2030, 11, 7, 10, 0, tzinfo=d.TZ)
        path, fingerprint = self.late_authorization(current)
        for state in ('退回修改', '暂停发布', '撤回发布'):
            with self.subTest(state=state):
                self.live_history['data']['items'][0]['field_changes'][0]['after'] = state
                with self.assertRaisesRegex(d.GateError, 'OWNER_CONTROL'):
                    d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli,
                                    authorization=path, authorization_sha256=fingerprint)

    def test_one_time_authority_rejects_scope_package_and_file_tampering(self):
        current = datetime(2030, 11, 7, 10, 0, tzinfo=d.TZ)
        path, fingerprint = self.late_authorization(current)
        original = json.loads(path.read_text())
        for field, value in [('edition_id', 'another'), ('release_date', '2030-11-06'), ('version_label', 'another'),
                             ('program_id', 'another'), ('release_package_sha256', '0' * 64), ('source', 'local_boolean')]:
            with self.subTest(field=field):
                auth = dict(original); auth[field] = value; d.dump(path, auth)
                with self.assertRaises(d.GateError):
                    d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli,
                                    authorization=path, authorization_sha256=d.sha(path.read_bytes()))
        d.dump(path, original)
        with self.assertRaisesRegex(d.GateError, 'AUTHORIZATION_HASH'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli,
                            authorization=path, authorization_sha256='0' * 64)

    def test_new_archive_path_requires_audio_quality_selected_cover_and_complete_notes(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        self.ready_archive_policy(current)
        spec_path = self.out / 'release_package.json'; original = json.loads(spec_path.read_text())
        spec = json.loads(json.dumps(original)); spec['audio_review']['reviewer'] = 'writer'; d.dump(spec_path, spec)
        with self.assertRaisesRegex(d.GateError, 'AUDIO_DELIVERY'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)
        d.dump(spec_path, original); (self.out / 'selected_cover.png').write_bytes(b'changed cover')
        with self.assertRaisesRegex(d.GateError, 'COVER'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)

    def test_standing_policy_requires_fresh_exact_authorization_file_and_real_clock(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        _, auth, _ = self.ready_archive_policy(current)
        with self.assertRaisesRegex(d.GateError, 'REAL_CLOCK'):
            d.publish_check(self.manifest, self.root, current, live_check=True)
        path = self.root / 'fixture-standing.json'; auth['owner'] = 'another person'; d.dump(path, auth)
        with self.assertRaisesRegex(d.GateError, 'AUTHORIZATION_HASH'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)

    def test_archive_offline_cutoff_and_incomplete_notes_cannot_authorize_publication(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        self.ready_archive_policy(current)
        result = d.publish_check(self.manifest, self.root, current)
        self.assertFalse(result['publish_allowed'])
        self.assertEqual(result['status'], 'WAITING_LIVE_ARCHIVE_CHECK')
        result = d.publish_check(self.manifest, self.root, current.replace(minute=50), live_check=True, cli_runner=self.fake_live_cli)
        self.assertFalse(result['publish_allowed'])
        self.live_row['data']['data'][0][3] = 'truncated public show notes'
        with self.assertRaisesRegex(d.GateError, 'CONTENT_MISMATCH'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)

    def test_explicit_late_authority_cannot_replay_an_attempt_or_bypass_paused_policy(self):
        current = datetime(2030, 11, 7, 10, 0, tzinfo=d.TZ)
        path, fingerprint = self.late_authorization(current)
        config_path = self.root / 'podcast_config.json'; config = json.loads(config_path.read_text())
        config['publication_policy']['enabled'] = False; d.dump(config_path, config)
        with self.assertRaisesRegex(d.GateError, 'PAUSED'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli,
                            authorization=path, authorization_sha256=fingerprint)
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.execute('INSERT INTO publications(edition_id,channel,status) VALUES(?,?,?)', ('synthetic-edition', 'xiaoyuzhou', 'ATTEMPTED'))
        result = d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli,
                                 authorization=path, authorization_sha256=fingerprint)
        self.assertFalse(result['publish_allowed'])
        self.assertTrue(result['verify_remote_only'])

    def test_archive_pause_during_remote_checks_stops_the_same_submission(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        self.ready_archive_policy(current)
        def transport(args, root):
            value = self.fake_live_cli(args, root)
            if '+record-download-attachment' in args:
                path = self.root / 'podcast_config.json'; config = json.loads(path.read_text())
                config['publication_policy']['enabled'] = False; d.dump(path, config)
            return value
        with self.assertRaisesRegex(d.GateError, 'PAUSED'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=transport)

    def test_confirmed_no_submit_cutoff_is_not_a_platform_attempt(self):
        current = datetime(2030, 11, 7, 10, 0, tzinfo=d.TZ)
        path, fingerprint = self.late_authorization(current)
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.execute('CREATE TABLE events(event_id INTEGER PRIMARY KEY,event_type TEXT,story_id TEXT,evidence TEXT,created_at TEXT)')
            db.execute('INSERT INTO events(event_type,story_id,evidence) VALUES(?,?,?)',
                       ('MISSED_SCHEDULING_CUTOFF_NOT_SUBMITTED', 'synthetic-story', '{"publication_attempt":"NONE"}'))
        result = d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli,
                                 authorization=path, authorization_sha256=fingerprint)
        self.assertTrue(result['publish_immediately'])
        automatic = d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)
        self.assertFalse(automatic['publish_allowed'])

    def test_unresolved_attempt_event_is_verification_only_without_publication_row(self):
        current = datetime(2030, 11, 7, 10, 0, tzinfo=d.TZ)
        path, fingerprint = self.late_authorization(current)
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.execute('CREATE TABLE events(event_id INTEGER PRIMARY KEY,event_type TEXT,story_id TEXT,evidence TEXT,created_at TEXT)')
            db.execute('INSERT INTO events(event_type,story_id,evidence) VALUES(?,?,?)', ('XIAOYUZHOU_CREATE_ATTEMPT', 'synthetic-story', 'submission result unknown'))
        result = d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli,
                                 authorization=path, authorization_sha256=fingerprint)
        self.assertFalse(result['publish_allowed'])
        self.assertTrue(result['verify_remote_only'])

    def test_archive_reloads_all_five_inputs_after_remote_download(self):
        current = datetime(2030, 11, 7, 10, 0, tzinfo=d.TZ)
        auth_path, fingerprint = self.late_authorization(current)
        for name in ('facts.md', 'episode_metadata.json', 'tts_input.txt', 'voice_direction.json'):
            with self.subTest(name=name):
                path = self.out / name; original = path.read_bytes()
                def transport(args, root):
                    value = self.fake_live_cli(args, root)
                    if '+record-download-attachment' in args: path.write_bytes(original + b'\nchanged during remote check')
                    return value
                try:
                    with self.assertRaisesRegex(d.GateError, 'HASH_MISMATCH'):
                        d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=transport,
                                        authorization=auth_path, authorization_sha256=fingerprint)
                finally: path.write_bytes(original)

    def test_archive_rechecks_attempt_rows_and_events_before_returning_authority(self):
        current = datetime(2030, 11, 7, 10, 0, tzinfo=d.TZ)
        auth_path, fingerprint = self.late_authorization(current)
        for kind in ('row', 'event'):
            with self.subTest(kind=kind):
                def transport(args, root):
                    value = self.fake_live_cli(args, root)
                    if '+record-download-attachment' in args:
                        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
                            if kind == 'row': db.execute('INSERT INTO publications(edition_id,channel,status) VALUES(?,?,?)', ('synthetic-edition', 'xiaoyuzhou', 'ATTEMPTED'))
                            else:
                                db.execute('CREATE TABLE IF NOT EXISTS events(event_id INTEGER PRIMARY KEY,event_type TEXT,story_id TEXT,evidence TEXT,created_at TEXT)')
                                db.execute('INSERT INTO events(event_type,story_id,evidence) VALUES(?,?,?)', ('XIAOYUZHOU_CREATE_ATTEMPT', 'synthetic-story', 'unknown'))
                    return value
                result = d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=transport,
                                         authorization=auth_path, authorization_sha256=fingerprint)
                self.assertFalse(result['publish_allowed']); self.assertTrue(result['verify_remote_only'])
                with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
                    db.execute('DELETE FROM publications')
                    if kind == 'event': db.execute('DELETE FROM events')

    def test_base_existing_submission_is_verification_only_without_local_ledger_row(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        self.ready_archive_policy(current)
        self.live_row['data']['fields'].append('发布进展'); self.live_row['data']['data'][0].append(['已发布'])
        for state in ('已发布', '已预约', '已提交', '提交结果未知'):
            with self.subTest(state=state):
                self.live_row['data']['data'][0][-1] = [state]
                result = d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)
                self.assertFalse(result['publish_allowed']); self.assertTrue(result['verify_remote_only'])

    def test_legacy_policy_pause_during_live_read_also_stops_submission(self):
        current = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        self.ready_with_approval(current)
        path = self.root / 'podcast_config.json'
        d.dump(path, {'publication_policy': {'mode': 'legacy_owner_approval', 'enabled': True}})
        def transport(args, root):
            value = self.fake_live_cli(args, root)
            if '+record-download-attachment' in args:
                d.dump(path, {'publication_policy': {'mode': 'legacy_owner_approval', 'enabled': False}})
            return value
        with self.assertRaisesRegex(d.GateError, 'PAUSED'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=transport)

    def enable_prior_evening(self, current):
        self.ready_archive_policy(current)
        path = self.root / 'podcast_config.json'; config = json.loads(path.read_text())
        config['schedule'] = {'prior_evening_scheduling': True}; d.dump(path, config)
        return config

    def test_prior_evening_can_only_schedule_next_day07_without_immediate_publication(self):
        current = datetime(2030, 11, 6, 18, 0, tzinfo=d.TZ)
        self.enable_prior_evening(current)
        try:
            result = d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)
        except d.GateError as error:
            self.fail('Valid prior-evening archive scheduling must be available: ' + str(error))
        self.assertTrue(result['publish_allowed'])
        self.assertTrue(result['set_platform_schedule'])
        self.assertFalse(result['publish_immediately'])
        self.assertEqual(result['release_at'], '2030-11-07T07:00:00+08:00')
        self.assertEqual(result['scheduling_window']['ends_before'], '2030-11-07T00:00:00+08:00')

    def test_prior_evening_and_morning_bounds_are_exact_shanghai_dates(self):
        config = {'publication_policy': {'mode': 'archive_after_quality'}, 'schedule': {'prior_evening_scheduling': True}}
        cases = [(datetime(2030, 11, 5, 18, tzinfo=d.TZ), None),
                 (datetime(2030, 11, 6, 17, 59, 59, tzinfo=d.TZ), None),
                 (datetime(2030, 11, 6, 18, tzinfo=d.TZ), 'prior_evening'),
                 (datetime(2030, 11, 6, 23, 59, 59, tzinfo=d.TZ), 'prior_evening'),
                 (datetime(2030, 11, 7, 0, tzinfo=d.TZ), None),
                 (datetime(2030, 11, 7, 5, 59, 59, tzinfo=d.TZ), None),
                 (datetime(2030, 11, 7, 6, tzinfo=d.TZ), 'release_morning'),
                 (datetime(2030, 11, 7, 6, 49, 59, tzinfo=d.TZ), 'release_morning'),
                 (datetime(2030, 11, 7, 6, 50, tzinfo=d.TZ), None),
                 (datetime(2030, 11, 7, 7, tzinfo=d.TZ), None),
                 (datetime(2030, 11, 8, 6, tzinfo=d.TZ), None)]
        for current, expected in cases:
            with self.subTest(current=current):
                result = d.scheduling_window('2030-11-07', current, config)
                self.assertEqual(result['active']['name'] if result['active'] else None, expected)
                self.assertEqual(result['release_at'], '2030-11-07T07:00:00+08:00')
        evening = d.scheduling_window('2030-11-07', cases[2][0].astimezone(d.ZoneInfo('UTC')), config)
        self.assertEqual(evening['active'], {'name': 'prior_evening', 'starts_at': '2030-11-06T18:00:00+08:00', 'ends_before': '2030-11-07T00:00:00+08:00'})

    def test_prior_evening_requires_archive_and_strict_true_flag(self):
        current = datetime(2030, 11, 6, 18, tzinfo=d.TZ)
        for mode, flag in [('archive_after_quality', False), ('archive_after_quality', 1),
                           ('archive_after_quality', 'true'), ('legacy_owner_approval', True)]:
            with self.subTest(mode=mode, flag=flag):
                config = {'publication_policy': {'mode': mode}, 'schedule': {'prior_evening_scheduling': flag}}
                self.assertIsNone(d.scheduling_window('2030-11-07', current, config)['active'])
        legacy = d.scheduling_window('2030-11-07', datetime(2030, 11, 7, 6, 55, tzinfo=d.TZ), {})
        self.assertEqual(legacy['active']['ends_before'], '2030-11-07T07:00:00+08:00')

    def test_configured_prior_day_start_preserves_midnight_and_morning_cutoffs(self):
        config = {'publication_policy': {'mode': 'archive_after_quality'},
                  'schedule': {'prior_evening_scheduling': True, 'prior_day_scheduling_start_hour': 15}}
        for current, expected in (
                ('2030-11-05T15:00:00+08:00', None),
                ('2030-11-06T14:59:59+08:00', None),
                ('2030-11-06T15:00:00+08:00', 'prior_evening'),
                ('2030-11-06T17:00:00+08:00', 'prior_evening'),
                ('2030-11-06T23:59:59+08:00', 'prior_evening'),
                ('2030-11-07T00:00:00+08:00', None),
                ('2030-11-07T05:59:59+08:00', None),
                ('2030-11-07T06:00:00+08:00', 'release_morning'),
                ('2030-11-07T06:49:59+08:00', 'release_morning'),
                ('2030-11-07T06:50:00+08:00', None)):
            with self.subTest(current=current):
                active = d.scheduling_window('2030-11-07', datetime.fromisoformat(current), config)['active']
                self.assertEqual(active['name'] if active else None, expected)

    def test_configured_prior_day_start_reaches_full_publish_gate(self):
        current = datetime(2030, 11, 6, 15, tzinfo=d.TZ)
        config = self.enable_prior_evening(current)
        config['schedule']['prior_day_scheduling_start_hour'] = 15
        d.dump(self.root / 'podcast_config.json', config)
        result = d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)
        self.assertTrue(result['publish_allowed'])
        self.assertFalse(result['publish_immediately'])
        self.assertEqual(result['scheduling_window']['starts_at'], '2030-11-06T15:00:00+08:00')

    def test_configured_prepare_and_scheduling_start_are_independent(self):
        config = {'publication_policy': {'mode': 'archive_after_quality'},
                  'schedule': {'prior_evening_scheduling': True, 'prepare_hour': 15,
                               'prior_day_scheduling_start_hour': 16}}
        result = d.release_times('2030-11-07', config)
        self.assertEqual(result['prepare_at'], '2030-11-06T15:00:00+08:00')
        self.assertEqual(result['schedule_at'], '2030-11-06T16:00:00+08:00')
        self.assertIn('prepare', result['roles']['15:00'])
        self.assertIn('audit', result['roles']['17:00'])
        self.assertIn('recovery', result['roles']['18:00'])
        self.assertIn('verify', result['roles']['06:00'])

    def test_invalid_configured_hours_do_not_open_scheduling_windows(self):
        for key in ('prepare_hour', 'prior_day_scheduling_start_hour'):
            for value in (True, '15', -1, 24, 15.5, None):
                with self.subTest(key=key, value=value):
                    config = {'publication_policy': {'mode': 'archive_after_quality'},
                              'schedule': {'prior_evening_scheduling': True, key: value}}
                    with self.assertRaises(d.GateError):
                        d.release_times('2030-11-07', config)

    def test_evening_flag_removal_during_live_check_stops_submission(self):
        current = datetime(2030, 11, 6, 18, tzinfo=d.TZ)
        self.enable_prior_evening(current)
        def transport(args, root):
            value = self.fake_live_cli(args, root)
            if '+record-download-attachment' in args:
                path = self.root / 'podcast_config.json'; config = json.loads(path.read_text())
                config['schedule'].pop('prior_evening_scheduling'); d.dump(path, config)
            return value
        with self.assertRaisesRegex(d.GateError, 'SCHEDULING.*CHANGED'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=transport)

    def test_evening_flag_false_or_schedule_change_during_download_stops_submission(self):
        current = datetime(2030, 11, 6, 18, tzinfo=d.TZ)
        original = self.enable_prior_evening(current)
        for change in ({'prior_evening_scheduling': False},
                       {'prior_evening_scheduling': True, 'release_hour': 8}):
            with self.subTest(change=change):
                path = self.root / 'podcast_config.json'; d.dump(path, original)
                def transport(args, root):
                    value = self.fake_live_cli(args, root)
                    if '+record-download-attachment' in args:
                        config = json.loads(path.read_text()); config['schedule'] = change
                        d.dump(path, config)
                    return value
                with self.assertRaisesRegex(d.GateError, 'SCHEDULING.*CHANGED'):
                    d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=transport)

    def test_flagged_archive_preserves_morning_fallback_and_never_catches_up(self):
        current = datetime(2030, 11, 7, 6, tzinfo=d.TZ)
        self.enable_prior_evening(current)
        result = d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)
        self.assertTrue(result['publish_allowed']); self.assertFalse(result['publish_immediately'])
        self.assertEqual(result['scheduling_window']['name'], 'release_morning')
        for hour, minute in ((6, 50), (7, 0), (8, 0)):
            with self.subTest(hour=hour, minute=minute):
                result = d.publish_check(self.manifest, self.root,
                                         datetime(2030, 11, 7, hour, minute, tzinfo=d.TZ),
                                         live_check=True, cli_runner=self.fake_live_cli)
                self.assertFalse(result['publish_allowed'])

    def test_evening_new_attempt_during_download_is_verification_only(self):
        current = datetime(2030, 11, 6, 18, tzinfo=d.TZ)
        self.enable_prior_evening(current)
        def transport(args, root):
            value = self.fake_live_cli(args, root)
            if '+record-download-attachment' in args:
                with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
                    db.execute('INSERT INTO publications(edition_id,channel,status) VALUES(?,?,?)',
                               ('synthetic-edition', 'xiaoyuzhou', 'ATTEMPTED'))
            return value
        result = d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=transport)
        self.assertFalse(result['publish_allowed']); self.assertTrue(result['verify_remote_only'])

    def test_evening_check_crossing_midnight_cannot_reuse_the_old_window(self):
        current = datetime(2030, 11, 6, 23, 59, 59, tzinfo=d.TZ)
        self.enable_prior_evening(current)
        after = datetime(2030, 11, 7, 0, 0, tzinfo=d.TZ)
        with patch.object(d, 'now_shanghai', side_effect=[current, after, after]), self.assertRaisesRegex(d.GateError, 'WINDOW_EXPIRED'):
            d.publish_check(self.manifest, self.root, live_check=True, cli_runner=self.fake_live_cli)

    def test_evening_still_honors_owner_stops_and_existing_attempts(self):
        current = datetime(2030, 11, 6, 18, tzinfo=d.TZ)
        self.enable_prior_evening(current)
        self.live_history['data']['items'][0]['field_changes'][0]['after'] = '暂停发布'
        with self.assertRaisesRegex(d.GateError, 'OWNER_CONTROL'):
            d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.execute('INSERT INTO publications(edition_id,channel,status) VALUES(?,?,?)', ('synthetic-edition', 'xiaoyuzhou', 'ATTEMPTED'))
        result = d.publish_check(self.manifest, self.root, current, live_check=True, cli_runner=self.fake_live_cli)
        self.assertFalse(result['publish_allowed']); self.assertTrue(result['verify_remote_only'])

    def test_flagged_plan_roles_describe_evening_scheduling_and_morning_verification(self):
        config = {'publication_policy': {'mode': 'archive_after_quality'}, 'schedule': {'prior_evening_scheduling': True}}
        result = d.release_times('2030-11-07', config)
        self.assertEqual(result['schedule_at'], '2030-11-06T18:00:00+08:00')
        self.assertIn('schedule', result['roles']['18:00'])
        self.assertIn('verify', result['roles']['06:00'])
        self.assertNotIn('approved', ' '.join(result['roles'].values()))
        self.assertNotIn('schedule_at', d.release_times('2030-11-07'))

    def test_daily_audit_missing_manifest_with_no_pending_calls_is_unhealthy(self):
        result = d.daily_audit('2030-11-07', self.root)
        self.assertEqual(result['status'], 'BUSINESS_AUDIT_FAILED')
        self.assertNotEqual(result['exit_code'], 0)
        self.assertEqual(result['checks']['next_day_production']['status'], 'FAILED')
        self.assertFalse(self.db_rows())

    def audit_ready_local_evidence(self):
        self.ready_archive_policy(datetime(2030, 11, 6, 17, tzinfo=d.TZ))
        today = self.root / 'p0/2030-11-06/daily'
        today.mkdir(parents=True)
        d.dump(today / 'production_manifest.json', {'release_date': '2030-11-06', 'edition_id': 'today-edition'})
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.executemany('INSERT INTO publications(edition_id,channel,status,remote_url) VALUES(?,?,?,?)',
                           [('today-edition', 'xiaoyuzhou', 'PUBLISHED', 'https://example.test/today'),
                            ('synthetic-edition', 'xiaoyuzhou', 'SCHEDULED', 'https://example.test/tomorrow')])

    def test_daily_audit_complete_local_evidence_still_requires_live_verification_and_is_readonly(self):
        self.audit_ready_local_evidence()
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        result = d.daily_audit('2030-11-06', self.root)
        self.assertEqual(result['status'], 'NEEDS_LIVE_PLATFORM_VERIFICATION')
        self.assertEqual(result['exit_code'], 2)
        self.assertEqual(result['checks']['next_day_production']['status'], 'LOCAL_EVIDENCE_PRESENT')
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}, before)

    def test_daily_audit_rejects_wrong_ledger_state_or_empty_remote_url(self):
        self.audit_ready_local_evidence()
        for edition, field, value in [('today-edition', 'status', 'SCHEDULED'),
                                       ('synthetic-edition', 'status', 'ATTEMPTED'),
                                       ('synthetic-edition', 'remote_url', '  ')]:
            with self.subTest(edition=edition, field=field):
                with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
                    db.execute('UPDATE publications SET ' + field + '=? WHERE edition_id=?', (value, edition))
                result = d.daily_audit('2030-11-06', self.root)
                self.assertEqual(result['status'], 'BUSINESS_AUDIT_FAILED')
                with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
                    db.execute('UPDATE publications SET status=?,remote_url=? WHERE edition_id=?',
                               ('PUBLISHED' if edition == 'today-edition' else 'SCHEDULED', 'https://example.test/receipt', edition))

    def test_daily_audit_rejects_tampered_audio_or_missing_package(self):
        self.audit_ready_local_evidence()
        package = self.out / 'release_package.json'
        original = package.read_bytes()
        package.unlink()
        result = d.daily_audit('2030-11-06', self.root)
        self.assertEqual(result['checks']['next_day_production']['status'], 'FAILED')
        package.write_bytes(original)
        (self.out / 'podcast.mp3').write_bytes(b'tampered')
        result = d.daily_audit('2030-11-06', self.root)
        self.assertEqual(result['status'], 'BUSINESS_AUDIT_FAILED')
        self.assertEqual(result['checks']['next_day_production']['reason'], 'APPROVED_AUDIO_CHANGED')


    def schedule_fixture(self):
        self.check_at = datetime(2030, 11, 7, 6, 5, tzinfo=d.TZ)
        prepared, _, _ = self.ready_archive_policy(self.check_at)
        self.job = d.load_job(self.manifest, self.root)
        self.pkg, self.fingerprint = d.release_package(self.job, prepared, self.root)
        self.release_at = d.release_times('2030-11-07')['release_at']
        self.creator = 'https://podcaster.xiaoyuzhoufm.com/podcast/' + d.PROGRAM_ID + '/episode'
        self.eid = '1' * 24
        self.list_form = {'list_url': self.creator, 'list_complete': True, 'list_total': 1,
                          'episodes': [{'url': self.creator + '/' + 'a'*24 + '/stats',
                                        'title': 'Prior', 'release_date': '2026-11-06'}],
                          'form_url': self.creator + '/create', 'form_title': self.pkg['title'],
                          'selected_release_at': self.release_at, 'create_clicked': False, 'agreement': 'NOT_PRESENT'}
        self.readback = {'page_url': self.creator + '/' + self.eid + '/edit',
                         'remote_episode_id': self.eid, 'episode_title': self.pkg['title'],
                         'readback_kind': 'REOPENED_EXISTING_EPISODE', 'schedule_persisted': True,
                         'unsaved_changes': False, 'saved_schedule_at': self.release_at}

    def observation(self, native, now=None, **fields):
        evidence = self.out / 'evidence'
        evidence.mkdir(exist_ok=True)
        snapshot = evidence / 'native_readback.json'
        captured_at = (now or self.check_at).isoformat()
        source_url = native.get('page_url') or native.get('form_url')
        capture_id = d.sha(json.dumps([captured_at, native], sort_keys=True).encode())[:32]
        native = {'captured_at': captured_at, 'capture_id': capture_id, 'source_url': source_url, **native}
        d.dump(snapshot, native)
        report = {'program_id': d.PROGRAM_ID, 'edition_id': self.pkg['edition_id'], 'release_at': self.release_at,
                  'release_package_sha256': self.fingerprint, 'observed_at': (now or self.check_at).isoformat(),
                  'native_readback': {'path': snapshot.name, 'sha256': d.sha(snapshot.read_bytes()),
                                      'capture_id': native['capture_id'], 'source_url': native['source_url']}, **fields}
        file = evidence / 'observation.json'
        d.dump(file, report)
        return file

    def reserve_native(self):
        path = self.observation(self.list_form)
        return d.reserve_schedule(self.manifest, path, self.root, self.check_at, self.fake_live_cli)

    def record_native(self, status, now=None, native=None, **fields):
        path = self.observation(self.readback if native is None else native, now=now, status=status,
                                remote_episode_id=self.eid, **fields)
        return d.record_schedule(self.manifest, path, self.root, now or self.check_at)

    def test_replace_scheduled_retains_original_and_recovers_after_interrupted_activation(self):
        self.schedule_fixture()
        original = self.out
        # A shared program cover has a stable path across editions.
        spec = json.loads((original / 'release_package.json').read_text())
        for key in ('path', 'platform_evidence_file'):
            source = original / spec['cover'][key]
            target = self.root / source.name
            shutil.copyfile(source, target)
            spec['cover'][key] = str(target)
        d.dump(original / 'release_package.json', spec)
        config = d.publication_config(self.root)
        config['destination']['cover_path'] = spec['cover']['path']
        d.dump(self.root / 'podcast_config.json', config)
        self.pkg, self.fingerprint = d.release_package(self.job, d.validate_prepared(self.job, self.root, d.FFPROBE), self.root)
        old_fingerprint = self.fingerprint
        self.reserve_native()
        self.record_native('SCHEDULED')
        with self.assertRaisesRegex(d.GateError, 'SEPARATE_SAME_DAY'):
            d.prepare(self.manifest, self.root, replace_scheduled=self.eid)
        old_mp3 = (original / 'podcast.mp3').read_bytes()
        (original / 'evidence/1500-receipt.json').write_text('original capture')
        (original / 'evidence/offline_obsolete_audit.json').write_text('old generic status')
        self.out = original.with_name('approved-audio')
        self.out.mkdir()
        for key in d.FILES:
            name = self.job['job']['files'][key]
            shutil.copyfile(original / name, self.out / name)
        self.plain += '修订后的录音。'
        (self.out / 'podcast_script.txt').write_text(self.plain)
        (self.out / 'tts_input.txt').write_text(self.plain)
        self.manifest = self.out / 'production_manifest.json'
        self.stage_and_review()
        self.assertEqual(d.prepare(self.manifest, self.root)['status'], 'SKIP_EXISTING_PUBLICATION_STATE')
        with self.assertRaisesRegex(d.GateError, 'VERIFIED_ORIGINAL_SCHEDULED'):
            d.prepare(self.manifest, self.root, replace_scheduled='0' * 24)
        self.assertEqual(d.prepare(self.manifest, self.root, replace_scheduled=self.eid)['status'], 'DRY_RUN_READY')
        result, _ = self.perform_mocked_prepare(seconds=193, replace_scheduled=self.eid)
        job = d.load_job(self.manifest, self.root)
        binding = json.loads((original / 'feishu_binding.json').read_text())
        binding['production_bundle_sha256'] = job['bundle_sha256']
        d.dump(self.out / 'feishu_binding.json', binding)
        spec['production_bundle_sha256'] = job['bundle_sha256']
        spec['audio_review'].update(bundle_sha256=job['bundle_sha256'], audio_sha256=result['audio']['sha256'])
        shutil.copyfile(original / spec['audio_review']['evidence_file'], self.out / spec['audio_review']['evidence_file'])
        d.dump(self.out / 'release_package.json', spec)
        self.pkg, self.fingerprint = d.release_package(job, result, self.root)
        later = self.check_at + timedelta(minutes=2)
        self.out.joinpath('evidence').mkdir()
        row = self.live_row['data']['data'][0]
        row[4:8] = [self.plain, 1, result['audio']['actual_duration_seconds'],
                    [{'file_token': 'new-file', 'size': result['audio']['bytes']}]]
        d.dump(self.out / 'evidence/base.json', {'record_read': self.live_row, 'final_record_read': self.live_row,
               'download_file_token': 'new-file', 'download_result': {'ok': True, 'identity': 'user', 'data': {'downloaded': [
                   {'record_id': 'synthetic-row', 'file_token': 'new-file', 'size_bytes': result['audio']['bytes'],
                    'saved_path': str(self.out / 'evidence/live_approval_audio.mp3')}]}},
               'downloaded_audio_sha256': result['audio']['sha256']})
        shutil.copyfile(self.out / 'podcast.mp3', self.out / 'evidence/live_approval_audio.mp3')
        filename = 'podcast-' + result['audio']['sha256'] + '.mp3'
        shutil.copyfile(self.out / 'podcast.mp3', self.out / filename)
        upload = self.out / 'evidence/upload.json'
        d.dump(upload, {'capture_id': 'unique-upload-01', 'captured_at': (later - timedelta(seconds=15)).isoformat(),
               'remote_episode_id': self.eid, 'page_url': self.readback['page_url'], 'source_url': self.readback['page_url'],
               'uploaded_audio_filename': filename, 'uploaded_audio_duration_seconds': 193})
        readback = dict(self.readback, saved_audio_duration_seconds=193, upload_readback={
            'capture_id': 'unique-upload-01', 'path': upload.name, 'sha256': d.sha(upload.read_bytes())})
        fields = {'status': 'SCHEDULED', 'remote_episode_id': self.eid, 'replaces_release_package_sha256': old_fingerprint}
        receipt = self.observation(self.readback, later, **fields)
        def adopt(apply=False, now=None):
            return d.adopt_scheduled(self.manifest, receipt, 'base.json', self.eid, self.root, now or later, apply=apply)
        with self.assertRaisesRegex(d.GateError, 'REOPENED_REPLACEMENT_AUDIO_IDENTITY'):
            adopt(True)
        self.observation(readback, later, **fields)
        self.assertEqual(adopt()['status'], 'REPLACEMENT_ADOPTION_VALIDATED')
        after_slot = later + timedelta(hours=1)
        with self.assertRaisesRegex(d.GateError, 'REQUIRES_PRE_RELEASE_ACTIVATION'):
            adopt(True, after_slot)
        self.assertEqual(d.schedule_state('2030-11-07', self.root)['release_package_sha256'], old_fingerprint)
        with patch.object(d, 'activate_revision', side_effect=OSError('simulated interruption')):
            with self.assertRaises(OSError):
                adopt(True)
        self.assertFalse(original.is_symlink())
        result = adopt(True, after_slot)
        self.assertEqual(adopt(True, after_slot), result)
        self.assertEqual(original.resolve(), self.out.resolve())
        self.assertEqual((Path(result['original_archive']) / 'podcast.mp3').read_bytes(), old_mp3)
        self.assertEqual((original / 'evidence/1500-receipt.json').read_text(), 'original capture')
        self.assertFalse((original / 'evidence/offline_obsolete_audit.json').exists())
        state = d.schedule_state('2030-11-07', self.root)
        self.assertEqual((state['release_package_sha256'], state['remote_episode_id'], state['receipt_verified']),
                         (self.fingerprint, self.eid, True))
        audit = d.daily_audit('2030-11-06', self.root)
        self.assertEqual(audit['checks']['next_day_production']['release_package_sha256'], self.fingerprint)
        self.assertEqual(audit['checks']['next_day_native_schedule']['publication_status'], 'SCHEDULED')
        with d.read_db(self.root) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT event_type FROM events ORDER BY event_id')],
                             ['PUBLICATION_ATTEMPTED', 'PUBLICATION_SCHEDULED', 'PUBLICATION_SCHEDULED_AUDIO_REPLACEMENT'])
        with self.assertRaisesRegex(d.GateError, 'DAILY_ALREADY_POINTS'):
            d.prepare(self.manifest, self.root, replace_scheduled=self.eid)
        # A subsequent, genuine schedule recheck can still refresh the same cut.
        self.assertTrue(self.record_native('SCHEDULED', later + timedelta(seconds=1))['receipt_verified'])

    def test_creator_default_all_query_and_utc_z_capture(self):
        self.schedule_fixture()
        for ending in ('?keyword=&tab=all', '?tab=all&keyword='):
            d.check_native_preflight(self.job, {}, dict(self.list_form, list_url=self.creator + ending), self.release_at, self.root)
        for ending in ('?keyword=other&tab=all', '?keyword=&tab=draft'):
            with self.assertRaisesRegex(d.GateError, 'FRESH_CREATOR_LIST'):
                d.check_native_preflight(self.job, {}, dict(self.list_form, list_url=self.creator + ending), self.release_at, self.root)
        self.assertEqual(d.observation_time('2030-11-26T07:00:00Z'), d.observation_time('2030-11-26T15:00:00+08:00'))

    def test_standing_creator_terms_require_same_content_scope_and_checked_form(self):
        self.schedule_fixture()
        uri = 'https://post.xiaoyuzhoufm.com/podcaster/'
        digest = d.sha(b'synthetic terms')
        capture = dict(self.list_form, agreement='OWNER_STANDING_SAME_TERMS', agreement_checked=True,
                       agreement_url=uri, agreement_article_sha256=digest)
        auth = self.root / 'authorizations/creator-agreement.json'
        auth.parent.mkdir(exist_ok=True)
        with self.assertRaisesRegex(d.GateError, 'AUTHORIZATION_UNAVAILABLE'):
            d.check_native_preflight(self.job, {}, capture, self.release_at, self.root)
        grant = {'active': True, 'source': 'owner_chat', 'program_id': d.PROGRAM_ID, 'url': uri,
                 'sha256': digest, 'scope':'routine_native_scheduled_episodes', 'quote':'Synthetic standing terms approval'}
        d.dump(auth, grant)
        config = d.publication_config(self.root)
        config['publication_policy'].update(creator_agreement_file=str(auth.relative_to(self.root)),
                                             creator_agreement_file_sha256=d.sha(auth.read_bytes()),
                                             creator_agreement_article_sha256=digest)
        d.dump(self.root / 'podcast_config.json', config)
        d.check_native_preflight(self.job, {}, capture, self.release_at, self.root)
        for changes in ({'agreement_article_sha256': '0'*64}, {'agreement_url':uri+'other'},
                        {'agreement_checked':False}):
            with self.assertRaisesRegex(d.GateError, 'AGREEMENT_CHANGED'):
                d.check_native_preflight(self.job, {}, dict(capture, **changes), self.release_at, self.root)
        for changes in ({'active':False}, {'program_id':'other'}, {'scope':'other'}, {'sha256':'0'*64}):
            d.dump(auth, dict(grant, **changes))
            with self.assertRaisesRegex(d.GateError, 'AGREEMENT_CHANGED'):
                d.check_native_preflight(self.job, {}, capture, self.release_at, self.root)

    def test_legacy_one_time_evidence_cannot_reuse_revoked_standing_terms(self):
        self.schedule_fixture()
        grant = {'source':'owner_chat', 'scope':'routine_native_scheduled_episodes', 'decision':'CONFIRM_CURRENT_AGREEMENT', 'quote':'Synthetic standing terms approval',
                 'program_id':d.PROGRAM_ID, 'edition_id':self.job['job']['edition_id'], 'release_at':self.release_at,
                 'release_package_sha256':self.fingerprint, 'agreement_url':'https://post.xiaoyuzhoufm.com/podcaster/',
                 'agreement_article_sha256':'a' * 64}
        report = dict(grant)
        filename = self.out / 'evidence' / 'terms.json'
        filename.parent.mkdir(exist_ok=True)
        d.dump(filename, grant)
        report['agreement_confirmation'] = {'path':filename.name,'sha256': d.sha(filename.read_bytes())}
        capture = dict(self.list_form, agreement='CONFIRMED_AT_ACTION', agreement_checked=True,
                       agreement_url=grant['agreement_url'], agreement_article_sha256='a' * 64)
        with self.assertRaisesRegex(d.GateError, 'AUTHORIZATION_UNAVAILABLE'):
            d.check_native_preflight(self.job, report, capture, self.release_at, self.root)
        for fields in ({'agreement_article_sha256':'b'*64}, {'agreement_checked':False}, {'agreement':'NOT_PRESENT'}):
            with self.assertRaises(d.GateError):
                d.check_native_preflight(self.job, report, dict(capture, **fields), self.release_at, self.root)
        grant['quote'] = 'Synthetic current episode approval'
        grant['scope'] = 'this_episode'
        d.dump(filename, grant)
        report['agreement_confirmation']['sha256'] = d.sha(filename.read_bytes())
        d.check_native_preflight(self.job, report, capture, self.release_at, self.root)

    def test_voice_preflight_failure_or_read_timeout_never_reserves_paid_calls(self):
        for side in (TimeoutError('preflight'), lambda *args: {'output': {'status': 'FAILED'}}):
            with patch.object(d.owner, 'api', side_effect=side) as api:
                with self.assertRaises((d.GateError, TimeoutError)):
                    d.prepare(self.manifest, self.root, live=True, key_provider=lambda: 'test')
                self.assertEqual(len(api.call_args_list), 1)
                self.assertFalse(self.db_rows())
        with patch.object(d.owner, 'api', side_effect=[
                {'output': {'status': 'OK', 'target_model': d.owner.MODEL}}, TimeoutError('synthesis')]):
            with self.assertRaises(TimeoutError):
                d.prepare(self.manifest, self.root, live=True, key_provider=lambda: 'test')
        self.assertEqual(d.budget_status(self.root)['unknown_cost_calls'], 1)

    def test_damaged_wav_returns_all_audit_checks_and_releases_only_unstarted_asr(self):
        self.audit_ready_local_evidence()
        raw = self.out / 'podcast_raw.wav'
        raw.write_bytes(b'RIFF')
        digest = d.sha(raw.read_bytes())
        path = self.out / 'audio_api_receipt.json'
        receipt = json.loads(path.read_text())
        receipt['audio_sha256'] = digest
        d.dump(path, receipt)
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.execute('UPDATE voice_calls SET asset_sha256=? WHERE call_id=?', (digest, receipt['call_id']))
        result = d.daily_audit('2030-11-06', self.root)
        self.assertEqual(result['checks']['next_day_production']['status'], 'FAILED')
        self.assertEqual(len(result['checks']), 3)
        self.assertEqual(result['notification_decision'], 'NOTIFY')

    def test_negated_checks_and_playback_pauses_preserve_actual_directives(self):
        self.schedule_fixture()
        self.live_row['data']['fields'].append('发布进展')
        self.live_row['data']['data'][0].append('无退回、暂停或撤回。播放后已暂停。')
        for text in ('无退回、暂停或撤回', '未发现本人暂停发布', '停止指令：无', '暂停播放'):
            self.assertFalse(d.owner_control_stops(text))
        result = self.reserve_native()
        self.assertEqual(result['status'], 'RESERVED_FOR_ONE_NATIVE_SUBMIT')
        for text in ('未见退回，但本人稍后要求暂停发布', '原预约已取消', '没有暂停，现已撤回', '对本期作退回处理'):
            self.assertTrue(d.owner_control_stops(text))
        self.live_history['data']['items'][0]['field_changes'][0]['before'] = '已撤回'
        with self.assertRaisesRegex(d.GateError, 'OWNER_CONTROL_HISTORY'):
            d.live_base_approval(self.job, json.loads((self.out / 'prepared_manifest.json').read_text()), self.root,
                                 self.check_at, self.fake_live_cli, require_approval=False)

    def test_parallel_reservation_and_changed_edition_yield_only_one_attempt(self):
        from concurrent.futures import ThreadPoolExecutor
        self.schedule_fixture()
        path = self.observation(self.list_form)
        def reserve(_):
            return d.reserve_schedule(self.manifest, path, self.root, self.check_at, self.fake_live_cli)
        with ThreadPoolExecutor(2) as workers:
            pair = list(workers.map(reserve, (1, 2)))
        self.assertEqual(sorted(r['publish_allowed'] for r in pair), [False, True])
        state = d.schedule_state('2030-11-07', self.root)
        self.assertEqual((state['publication_status'], state['lookup']), ('ATTEMPTED', 'SEARCH_ORIGINAL_IN_CREATOR_LIST'))
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            self.assertEqual(db.execute('SELECT count(*) FROM publications').fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE event_type='PUBLICATION_ATTEMPTED'").fetchone()[0], 1)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("""INSERT INTO publications(edition_id,story_id,asset_sha256,channel,account_ref,target_release_at)
                              VALUES('alternate','other','changed','xiaoyuzhou',?,?)""", (d.ACCOUNT_REF, self.release_at))
        self.manifest.unlink()
        state = d.schedule_state('2030-11-07', self.root)
        self.assertEqual(state['release_package_sha256'], self.fingerprint)
        self.assertFalse(state['publish_allowed'])

    def test_special_release_preserves_regular_slot_and_blocks_other_same_day_items(self):
        day = '2026-11-07'
        identity = {'release_date': day, 'edition_id': 'extra', 'story_id': 'extra-story'}
        regular_id, extra_id = '1' * 24, '2' * 24
        special = {**identity, 'regular_episode_id': regular_id, 'time': '12:00'}
        d.dump(self.root / 'podcast_config.json', {'schedule': {'special_releases': {'extra': special}}})
        regular_target, extra_target = day + 'T07:00:00+08:00', day + 'T12:00:00+08:00'
        base = 'https://podcaster.xiaoyuzhoufm.com/podcast/' + d.PROGRAM_ID + '/episode'
        form = {'list_url': base, 'form_url': base + '/create', 'list_complete': True, 'list_total': 1, 'form_title': 'Extra',
                'selected_release_at': extra_target, 'create_clicked': False, 'agreement': 'NOT_PRESENT',
                'episodes': [{'release_date': day, 'title': 'Regular', 'url': f'{base}/{regular_id}/stats'}]}
        job = {'job': identity, 'metadata': {'title': 'Extra'}}
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            d.schedule_schema(db)
            db.execute("INSERT INTO publications(edition_id,story_id,channel,account_ref,status,native_episode_id,target_release_at) VALUES(?,?,'xiaoyuzhou',?,'PUBLISHED',?,?)",
                       ('regular', day + '-regular', d.ACCOUNT_REF, regular_id, regular_target))
        d.check_native_preflight(job, {}, form, extra_target, self.root)
        form['episodes'].append({'release_date': day, 'title': 'Unknown', 'url': f'{base}/{extra_id}/stats'})
        with self.assertRaisesRegex(d.GateError, 'EXISTING_REMOTE_CANDIDATE'):
            d.check_native_preflight(job, {}, form, extra_target, self.root)
        self.assertEqual(d.schedule_state(day, self.root)['remote_episode_id'], regular_id)
        self.assertEqual(d.schedule_state(day, self.root, identity)['status'], 'NO_LOCAL_SUBMISSION_FOUND')
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.execute("INSERT INTO publications(edition_id,story_id,channel,account_ref,status,native_episode_id,target_release_at) VALUES(?,?,'xiaoyuzhou',?,'SCHEDULED',?,?)",
                       ('extra', 'extra-story', d.ACCOUNT_REF, extra_id, extra_target))
        self.assertEqual(d.schedule_state(day, self.root)['remote_episode_id'], regular_id)
        self.assertEqual(d.schedule_state(day, self.root, identity)['remote_episode_id'], extra_id)
        (self.root / 'podcast_config.json').unlink()
        self.assertEqual(d.schedule_state(day, self.root)['remote_episode_id'], regular_id)

    def test_full_list_required(self):
        self.schedule_fixture()
        one = self.list_form['episodes']
        for count, rows in [(0,[]), (2,one), (True,one), (None,one), (2,one*2)]:
            with self.subTest(total=count), self.assertRaises(d.GateError):
                d.check_native_preflight(self.job, {}, dict(self.list_form, episodes=rows,
                                         list_total=count), self.release_at, self.root)
        d.check_native_preflight(self.job, {}, self.list_form, self.release_at, self.root)

    def test_preflight_denies_duplicate_foreign_date_pending_agreement_or_stale_read(self):
        self.schedule_fixture()
        same_slot = [{'url': self.creator + '/' + self.eid + '/edit', 'release_date': '2030-11-07', 'title': 'another cut'}]
        for changes in ({'episodes': same_slot}, {'list_complete': False}, {'agreement': 'UNCHECKED'},
                        {'selected_release_at': self.release_at.replace('07:', '10:')}, {'agreement': 'CONFIRMED_AT_ACTION'}):
            with self.subTest(changes=changes):
                path = self.observation({**self.list_form, **changes})
                with self.assertRaises(d.GateError):
                    d.reserve_schedule(self.manifest, path, self.root, self.check_at, self.fake_live_cli)
        path = self.observation(self.list_form, now=self.check_at-timedelta(minutes=6))
        with self.assertRaisesRegex(d.GateError, 'REFRESH'):
            d.reserve_schedule(self.manifest, path, self.root, self.check_at, self.fake_live_cli)
        self.assertEqual(d.schedule_state('2030-11-07', self.root)['status'], 'NO_LOCAL_SUBMISSION_FOUND')

    def test_independent_booking_audit(self):
        import audit_booking
        self.schedule_fixture()
        self.reserve_native()
        with self.assertRaises(d.GateError):
            audit_booking.audit(self.manifest,self.root)
        self.record_native('SCHEDULED',self.check_at+timedelta(minutes=1))
        self.assertEqual(audit_booking.audit(self.manifest,self.root)['attempts'],1)
        with sqlite3.connect(self.root/'publication_ledger.sqlite3') as db:
            db.execute("UPDATE publications SET approval_ref='different'")
        with self.assertRaises(d.GateError):
            audit_booking.audit(self.manifest,self.root)

    def test_disconnect_reconcile_saved_readback_only_and_later_observations(self):
        self.schedule_fixture()
        with self.assertRaisesRegex(d.GateError, 'EXISTING_UNIQUE_ATTEMPT'):
            self.record_native('SCHEDULED')
        self.reserve_native()
        submitted = self.record_native('SUBMITTED')
        self.assertEqual((submitted['publication_status'], submitted['remote_episode_id']), ('SUBMITTED', self.eid))
        self.assertEqual(submitted['lookup'], 'CHECK_ORIGINAL_EPISODE')
        later = self.check_at + timedelta(minutes=1)
        other = '2' * 24
        wrong_id = {**self.readback, 'remote_episode_id': other, 'page_url': self.creator + '/' + other + '/edit'}
        for changes in ({'saved_schedule_at': self.release_at.replace('07:', '08:')}, {'unsaved_changes': True},
                        {'page_url': self.creator + '/create'}, {'readback_kind': 'TEMPORARY_FORM'}, wrong_id):
            with self.assertRaises(d.GateError):
                self.record_native('SCHEDULED', later, {**self.readback, **changes})
        with self.assertRaisesRegex(d.GateError, 'MISMATCH'):
            self.record_native('SCHEDULED', later, release_package_sha256='a' * 64)
        saved = self.record_native('SCHEDULED', later)
        self.assertTrue(saved['receipt_verified'])
        self.assertEqual(saved['receipt_observed_at'], later.isoformat())
        self.assertEqual(saved['release_package_sha256'], self.fingerprint)
        repeated = self.record_native('SCHEDULED', later)
        self.assertEqual(repeated['receipt_sha256'], saved['receipt_sha256'])
        later += timedelta(minutes=1)
        renewed = self.record_native('SCHEDULED', later)
        self.assertNotEqual(renewed['receipt_sha256'], saved['receipt_sha256'])
        self.assertEqual(renewed['receipt_observed_at'], later.isoformat())
        (self.out / 'evidence/native_readback.json').unlink()
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE event_type='PUBLICATION_SCHEDULED'").fetchone()[0], 2)
        self.assertTrue(d.schedule_state('2030-11-07', self.root)['receipt_verified'])
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.execute("INSERT INTO events(event_type,story_id,evidence,created_at) VALUES('PUBLICATION_CANCELED',?,?,?)",
                       (self.pkg['story_id'], json.dumps({'edition_id': self.pkg['edition_id']}), later.isoformat()))
        canceled = d.schedule_state('2030-11-07', self.root)
        self.assertFalse(canceled['receipt_verified'])
        self.assertIn('CANCEL', canceled['publication_status'])
        with self.assertRaises(d.GateError):
            self.record_native('SCHEDULED', later)

    def test_original_capture_cannot_refresh_through_wrapper_or_reused_capture_id(self):
        self.schedule_fixture()
        self.reserve_native()
        self.record_native('SCHEDULED')
        evidence = self.out / 'evidence'
        report_path = evidence / 'observation.json'
        capture_path = evidence / 'native_readback.json'
        report = json.loads(report_path.read_text())
        capture = json.loads(capture_path.read_text())
        later = self.check_at + timedelta(hours=1)
        report['observed_at'] = later.isoformat()
        d.dump(report_path, report)
        with self.assertRaisesRegex(d.GateError, 'NATIVE_CAPTURE'):
            d.record_schedule(self.manifest, report_path, self.root, later)
        capture['captured_at'] = later.isoformat()
        d.dump(capture_path, capture)
        report['native_readback']['sha256'] = d.sha(capture_path.read_bytes())
        d.dump(report_path, report)
        with self.assertRaisesRegex(d.GateError, 'CAPTURE_ALREADY_RECORDED'):
            d.record_schedule(self.manifest, report_path, self.root, later)
        report['native_readback']['source_url'] = self.creator + '/create'
        d.dump(report_path, report)
        with self.assertRaisesRegex(d.GateError, 'NATIVE_CAPTURE'):
            d.record_schedule(self.manifest, report_path, self.root, later)
        state = d.schedule_state('2030-11-07', self.root)
        self.assertEqual(state['receipt_observed_at'], self.check_at.isoformat())
        new = self.record_native('SCHEDULED', later)
        self.assertTrue(new['receipt_verified'])
        self.assertEqual(new['receipt_observed_at'], later.isoformat())

    def test_old_receipt_schema_verifies_only_until_fresh_readback_migrates(self):
        self.schedule_fixture()
        self.reserve_native()
        self.record_native('SCHEDULED')
        db_path = self.root / 'publication_ledger.sqlite3'
        with sqlite3.connect(db_path) as db:
            db.execute('DROP INDEX events_native_capture')
            db.execute('ALTER TABLE events DROP COLUMN native_capture_id')
        before = db_path.read_bytes()
        legacy = d.schedule_state('2030-11-07', self.root)
        self.assertFalse(legacy['receipt_verified'])
        self.assertTrue(legacy['verify_remote_only'])
        self.assertEqual(legacy['remote_episode_id'], self.eid)
        self.assertEqual(before, db_path.read_bytes())
        fresh = self.record_native('SCHEDULED', self.check_at + timedelta(minutes=1))
        self.assertTrue(fresh['receipt_verified'])
        with sqlite3.connect(db_path) as db:
            self.assertIn('native_capture_id', {r[1] for r in db.execute('PRAGMA table_info(events)')})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE event_type='PUBLICATION_ATTEMPTED'").fetchone()[0], 1)

    def test_terminal_publication_row_controls_older_scheduled_events(self):
        self.schedule_fixture()
        self.reserve_native()
        self.record_native('SCHEDULED')
        later = self.check_at + timedelta(minutes=1)
        for terminal in ('SUPERSEDED_OWNER_RETAKE', 'PAUSED', 'DELETED', 'UNPUBLISHED'):
            with self.subTest(terminal=terminal):
                with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
                    db.execute('UPDATE publications SET status=?', (terminal,))
                state = d.schedule_state('2030-11-07', self.root)
                self.assertEqual(state['publication_status'], terminal)
                self.assertFalse(state['receipt_verified'])
                with self.assertRaises(d.GateError):
                    self.record_native('SCHEDULED', later)

    def test_legacy_events_with_changed_story_and_edition_block_same_time_and_recover_original_id(self):
        self.schedule_fixture()
        evidence = {'target_release_at': self.release_at, 'edition_id': 'old', 'release_package_sha256': 'b' * 64}
        with sqlite3.connect(self.root / 'publication_ledger.sqlite3') as db:
            db.execute('CREATE TABLE events(event_id INTEGER PRIMARY KEY,event_type TEXT,story_id TEXT,evidence TEXT,created_at TEXT)')
            db.execute('INSERT INTO events(event_type,story_id,evidence) VALUES(?,?,?)',
                       ('PUBLICATION_ATTEMPTED', 'other-story', json.dumps(evidence)))
            db.execute('INSERT INTO events(event_type,story_id,evidence) VALUES(?,?,?)',
                       ('PUBLICATION_SUBMITTED', 'other-story', json.dumps({**evidence,'remote_episode_id':self.eid})))
        state = self.reserve_native()
        self.assertFalse(state['publish_allowed'])
        self.assertEqual(state['remote_episode_id'], self.eid)
        self.assertEqual(state['publication_status'], 'SUBMITTED')
        self.assertEqual(state['release_package_sha256'], 'b' * 64)


if __name__ == '__main__':
    unittest.main()
