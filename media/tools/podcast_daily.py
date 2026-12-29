"""Daily owner podcast preparation and release gates. No browser publishing API.

All defaults are read-only. --live authorizes voice synthesis/QC, never publication.
Credentials are consumed from the environment or macOS Keychain, never from manifests.
"""
import argparse
import base64
import ctypes
import difflib
from datetime import date, datetime, time, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from urllib.parse import urlsplit, urlunsplit
import wave
from zoneinfo import ZoneInfo

import qwen_owner_audition as owner

ROOT = owner.ROOT
TZ = ZoneInfo('Asia/Shanghai')
publication_config = owner.publication_config
settings = publication_config(ROOT)
voice_settings = settings.get('voice', {})
review_settings = settings.get('review', {})
destination_settings = settings.get('destination', {})
KEYCHAIN_SERVICE = voice_settings.get('credential_service', '')
KEYCHAIN_ACCOUNT = voice_settings.get('credential_account', '')
VOICE_DISPLAY_NAME = voice_settings.get('display_name', '')
MONTH_CAP = 30.0
TTS_RESERVE = 5.0
ASR_RESERVE = 1.0
PLUS_MODEL = 'qwen-audio-3.1-tts-plus'
PLUS_API = 'https://maas.qianwenaiapi.com/api/v1'
PLUS_CNY_PER_CHAR = 1.4 / 10_000
FILES = ('script', 'tts_input', 'metadata', 'voice_profile', 'facts')
ALLOWED_TAGS = ('curious', 'serious', 'excited')
PROGRAM_ID = destination_settings.get('program_id', '')
PROGRAM_TITLE = destination_settings.get('program_title', '')
ACCOUNT_REF = 'xiaoyuzhou:podcast:' + PROGRAM_ID
FFMPEG = os.environ.get('FFMPEG', 'ffmpeg')
FFPROBE = os.environ.get('FFPROBE', 'ffprobe')
REVIEW_BASE_URL = review_settings.get('base_url', '')
REVIEW_BASE_TOKEN = review_settings.get('base_token', '')
REVIEW_TABLE_ID = review_settings.get('table_id', '')
OWNER_DISPLAY_NAME = review_settings.get('owner_display_name', '')


class GateError(RuntimeError):
    pass


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def norm(text):
    return re.sub(r'[^\w]', '', text).lower()


def transcript_material(job, audio, root):
    """Read original artifacts; positions use the existing normalized Unicode text."""
    script_bytes = job['paths']['script'].read_bytes()
    if sha(script_bytes) != job['hashes']['script']:
        raise GateError('ASR_EQUIVALENCE_SCRIPT_CHANGED')
    audio_path = resolve_owned(root, job['out'], audio['path'])
    if not audio_path.is_file() or sha(audio_path.read_bytes()) != audio['sha256']:
        raise GateError('ASR_EQUIVALENCE_AUDIO_CHANGED')
    receipt_path = job['out'] / 'asr_receipt.json'
    receipt_bytes = receipt_path.read_bytes()
    receipt = json.loads(receipt_bytes)
    if (receipt.get('call_id') != 'owner-daily-asr-' + call_fingerprint(job)[:24] or
            receipt.get('audio_sha256') != audio['sha256'] or not isinstance(receipt.get('text'), str)):
        raise GateError('COMPLETE_AUDIO_TRANSCRIPT_BINDING_FAILED')
    expected, observed = norm(job['plain']), norm(receipt['text'])
    diffs = [{'operation': op, 'script_start': i1, 'script_end': i2,
              'asr_start': j1, 'asr_end': j2, 'before': expected[i1:i2], 'after': observed[j1:j2]}
             for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, expected, observed, autojunk=False).get_opcodes()
             if op != 'equal']
    return {'schema_version': 1, 'edition_id': job['job']['edition_id'],
            'production_bundle_sha256': job['bundle_sha256'], 'script_sha256': job['hashes']['script'],
            'raw_asr_receipt_sha256': sha(receipt_bytes), 'audio_sha256': audio['sha256'],
            'normalization': 'existing_norm_v1', 'diffs': diffs}


def transcript_anchor(root, call_id):
    with read_db(root) as db:
        columns = {row[1] for row in db.execute('PRAGMA table_info(voice_calls)')}
        fields = [name if name in columns else 'NULL' for name in
                  ('asr_receipt_sha256', 'asr_equivalence_review_sha256')]
        row = db.execute('SELECT ' + ','.join(fields) + ' FROM voice_calls WHERE call_id=?', (call_id,)).fetchone()
    return row or (None, None)


def ensure_transcript_anchor_columns(db):
    # Called only in live writes, inside the caller's transaction.
    columns = {row[1] for row in db.execute('PRAGMA table_info(voice_calls)')}
    for name in ('asr_receipt_sha256', 'asr_equivalence_review_sha256'):
        if name not in columns:
            db.execute('ALTER TABLE voice_calls ADD COLUMN ' + name + ' TEXT')


def pin_transcript_review(root, call_id, material, review_sha256):
    with sqlite3.connect(root / 'publication_ledger.sqlite3') as db:
        db.execute('BEGIN IMMEDIATE')
        ensure_transcript_anchor_columns(db)
        row = db.execute('SELECT status,estimated_cny,asset_sha256,asr_receipt_sha256,asr_equivalence_review_sha256 FROM voice_calls WHERE call_id=?', (call_id,)).fetchone()
        if (not row or row[0] != 'ASR_COMPLETED' or row[1] is None or
                not 0 <= row[1] <= ASR_RESERVE or row[2] != material['audio_sha256']):
            raise GateError('ASR_ANCHOR_KNOWN_ORIGINAL_CALL_REQUIRED')
        if ((row[3] is not None and row[3] != material['raw_asr_receipt_sha256']) or
                (row[4] is not None and row[4] != review_sha256)):
            raise GateError('ASR_IMMUTABLE_ANCHOR_MISMATCH')
        db.execute('UPDATE voice_calls SET asr_receipt_sha256=COALESCE(asr_receipt_sha256,?),asr_equivalence_review_sha256=COALESCE(asr_equivalence_review_sha256,?) WHERE call_id=?',
                   (material['raw_asr_receipt_sha256'], review_sha256, call_id))


def check_transcript(job, audio, root, allow_anchor=False):
    material = transcript_material(job, audio, root)
    call_id = 'owner-daily-asr-' + call_fingerprint(job)[:24]
    raw_anchor, review_anchor = transcript_anchor(root, call_id)
    if raw_anchor is not None and raw_anchor != material['raw_asr_receipt_sha256']:
        raise GateError('ASR_IMMUTABLE_RECEIPT_ANCHOR_MISMATCH')
    review_path = job['out'] / 'asr_equivalence_review.json'
    qc = dict(material)
    if not review_path.exists():
        if review_anchor is not None:
            raise GateError('ASR_EQUIVALENCE_REVIEW_ANCHOR_MISSING')
        if raw_anchor is None:
            raise GateError('ASR_UNANCHORED_CACHE_REQUIRES_INDEPENDENT_REVIEW')
        if material['diffs']:
            raise GateError('FULL_TRANSCRIPT_DIFF_REQUIRES_INDEPENDENT_REVIEW')
        return {**qc, 'status': 'EXACT_MATCH'}
    review_bytes = review_path.read_bytes()
    review_sha256 = sha(review_bytes)
    if review_anchor is not None and review_anchor != review_sha256:
        raise GateError('ASR_IMMUTABLE_REVIEW_ANCHOR_MISMATCH')
    review = json.loads(review_bytes)
    # JSON comparison preserves integer/boolean distinctions in exact positions.
    if (not material['diffs'] or review.get('status') != 'PASS' or
            any(json.dumps(review.get(key), ensure_ascii=False, sort_keys=True) !=
                json.dumps(value, ensure_ascii=False, sort_keys=True) for key, value in material.items())):
        raise GateError('ASR_EQUIVALENCE_SCOPE_OR_EXACT_DIFF_MISMATCH')
    reviewer = review.get('reviewer')
    if not isinstance(reviewer, str) or not reviewer.strip() or reviewer.strip() == job['job']['writer'].strip():
        raise GateError('ASR_EQUIVALENCE_INDEPENDENT_REVIEWER_REQUIRED')
    if not isinstance(review.get('evidence_file'), str) or not review['evidence_file']:
        raise GateError('ASR_EQUIVALENCE_EVIDENCE_REQUIRED')
    evidence = resolve_owned(root, job['out'], review['evidence_file'])
    if (evidence == review_path.resolve() or not evidence.is_file() or
            not evidence.read_bytes().strip() or sha(evidence.read_bytes()) != review.get('evidence_sha256')):
        raise GateError('ASR_EQUIVALENCE_EVIDENCE_MISMATCH')
    if raw_anchor is None or review_anchor is None:
        if not allow_anchor:
            raise GateError('ASR_UNANCHORED_REVIEW_REQUIRES_LIVE_RESUME')
        pin_transcript_review(root, call_id, material, review_sha256)
    return {**qc, 'status': 'INDEPENDENT_EQUIVALENCE_PASS', 'reviewer': reviewer,
            'review_file': review_path.name, 'review_sha256': review_sha256,
            'evidence_file': review['evidence_file'], 'evidence_sha256': review['evidence_sha256']}


def now_shanghai():
    return datetime.now(TZ)


def resolve_owned(root, directory, name):
    path = (directory / name).resolve()
    if not path.is_relative_to(root.resolve()):
        raise GateError('FILE_OUTSIDE_PROJECT')
    return path


def prior_evening_enabled(config):
    return (config.get('publication_policy', {}).get('mode') == 'archive_after_quality'
            and config.get('schedule', {}).get('prior_evening_scheduling') is True)


def configured_schedule_hour(config, key):
    hour = config.get('schedule', {}).get(key, 18)
    if type(hour) is not int or not 0 <= hour <= 23:
        raise GateError('INVALID_SCHEDULE_HOUR: ' + key)
    return hour


def special_release(config, identity=None):
    """Return only the operator-configured, exact edition and time."""
    identity = identity or {}
    special = config.get('schedule', {}).get('special_releases', {}).get(identity.get('edition_id'))
    if special is None:
        return None
    day = identity['release_date']
    if (special['release_date'] != day or special['story_id'] != identity['story_id']
            or not re.fullmatch(r'(?:0[89]|1[0-9]|2[0-3]):[0-5][0-9]', special['time'])
            or not re.fullmatch(r'[a-f0-9]{24}', special['regular_episode_id'])):
        raise GateError('INVALID_SPECIAL_RELEASE_SCOPE')
    return special


def scheduling_window(release_date, current, config=None, special=None):
    """Return the exact Shanghai scheduling slots for this release date."""
    config = config or {}
    day = date.fromisoformat(release_date)
    release = datetime.combine(day, time.fromisoformat(special['time']) if special else time(7), TZ)
    archive = config.get('publication_policy', {}).get('mode') == 'archive_after_quality'
    windows = []
    if prior_evening_enabled(config):
        start_hour = configured_schedule_hour(config, 'prior_day_scheduling_start_hour')
        windows.append({'name': 'prior_evening',
                        'starts_at': datetime.combine(day - timedelta(days=1), time(start_hour), TZ).isoformat(),
                        'ends_before': datetime.combine(day, time(), TZ).isoformat()})
    windows.append({'name': 'release_morning',
                    'starts_at': datetime.combine(day, time(6), TZ).isoformat(),
                    'ends_before': datetime.combine(day, time(6, 50) if archive else time(7), TZ).isoformat()})
    current = current.astimezone(TZ)
    active = next((slot for slot in windows if datetime.fromisoformat(slot['starts_at']) <= current
                   < datetime.fromisoformat(slot['ends_before'])), None)
    return {'release_at': release.isoformat(), 'windows': windows, 'active': active,
            'timezone': 'Asia/Shanghai'}


def release_times(release_date, config=None, special=None):
    config = config or {}
    prepare_hour = configured_schedule_hour(config, 'prepare_hour')
    prepare_role = f'{prepare_hour:02d}:00'
    day = date.fromisoformat(release_date)
    release = datetime.combine(day, time.fromisoformat(special['time']) if special else time(7), TZ)
    result = {'release_at': release.isoformat(),
            'prepare_at': datetime.combine(day - timedelta(days=1), time(prepare_hour), TZ).isoformat(),
            'schedule_approved_at': datetime.combine(day, time(6), TZ).isoformat(),
            'verify_publication_at': release.isoformat(),
            'roles': {prepare_role: 'prepare next-day edition for owner review', '06:00': 'schedule only the approved edition natively for07:00', '07:00': 'verify platform receipt and public playback; never catch up unapproved or missed releases'},
            'timezone': 'Asia/Shanghai'}
    if prior_evening_enabled(config):
        windows = scheduling_window(release_date, release, config, special)['windows']
        result.update({'schedule_at': windows[0]['starts_at'],
                       'scheduling_windows': windows,
                       'roles': {
                           prepare_role: 'prepare next-day edition, complete independent quality reviews and Base archive, then schedule native07:00 within configured window',
                           '17:00': 'audit complete audio and real platform native next-day07:00 scheduling receipt',
                           '06:00': 'verify existing native07:00 schedule; use morning fallback only when no submission exists',
                           '07:00': 'verify platform receipt and public playback; never automatically catch up missed releases'}})
        recovery = 'recovery check for unresolved production or native scheduling failures; verify existing submissions before any retry'
        result['roles']['18:00'] = (result['roles'].get('18:00', '') + '; ' + recovery).lstrip('; ')
    return result


def default_manifest(root, release_date):
    return root / 'p0' / release_date / 'daily' / 'production_manifest.json'


def daily_audit(audit_date, root=ROOT,
                ffprobe=FFPROBE):
    """Inspect local business evidence only; never infer live platform success."""
    today = date.fromisoformat(audit_date)
    tomorrow = (today + timedelta(days=1)).isoformat()
    checks = {}

    def check(name, operation):
        try:
            checks[name] = {'status': 'LOCAL_EVIDENCE_PRESENT', **operation()}
        except GateError as error:
            checks[name] = {'status': 'FAILED', 'reason': str(error)}
        except (OSError, ValueError, KeyError, TypeError, EOFError, wave.Error, sqlite3.Error, subprocess.SubprocessError) as error:
            checks[name] = {'status': 'FAILED', 'reason': type(error).__name__}

    def publication(day, expected):
        manifest = default_manifest(root, day)
        if not manifest.is_file():
            raise GateError('DATED_EDITION_MANIFEST_MISSING: ' + day)
        identity = json.loads(manifest.read_text())
        edition = identity.get('edition_id')
        if identity.get('release_date') != day or not isinstance(edition, str) or not edition.strip():
            raise GateError('DATED_EDITION_IDENTITY_MISMATCH')
        with read_db(root) as db:
            rows = db.execute('SELECT status,remote_url FROM publications WHERE edition_id=? AND channel=?',
                              (edition, 'xiaoyuzhou')).fetchall()
        if (len(rows) != 1 or rows[0][0] != expected or
                not isinstance(rows[0][1], str) or not rows[0][1].strip()):
            raise GateError('EXACT_EDITION_' + expected + '_RECEIPT_REQUIRED')
        return {'edition_id': edition, 'publication_status': rows[0][0], 'remote_url': rows[0][1]}

    def production():
        manifest = default_manifest(root, tomorrow)
        if not manifest.is_file():
            raise GateError('NEXT_DAY_PRODUCTION_MANIFEST_MISSING')
        job = load_job(manifest, root)
        if job['job']['release_date'] != tomorrow:
            raise GateError('NEXT_DAY_RELEASE_DATE_MISMATCH')
        prepared = validate_prepared(job, root, ffprobe, allow_anchor=False)
        package, fingerprint = release_package(job, prepared, root)
        return {'edition_id': job['job']['edition_id'], 'audio_sha256': prepared['audio']['sha256'],
                'actual_duration_seconds': prepared['audio']['actual_duration_seconds'],
                'release_package_sha256': fingerprint, 'base_record_id': package['base']['record_id']}

    check('today_publication', lambda: publication(today.isoformat(), 'PUBLISHED'))
    check('next_day_production', production)
    check('next_day_native_schedule', lambda: publication(tomorrow, 'SCHEDULED'))
    failed = any(value['status'] == 'FAILED' for value in checks.values())
    return {'status': 'BUSINESS_AUDIT_FAILED' if failed else 'NEEDS_LIVE_PLATFORM_VERIFICATION',
            'exit_code': 1 if failed else 2, 'audit_date': today.isoformat(), 'next_release_date': tomorrow,
            'checks': checks, 'charged': False, 'publishes': False,
            'notification_decision': 'NOTIFY' if failed else 'CONTINUE_LIVE_VERIFICATION',
            'next_action': 'Repair missing local evidence, then verify today public playback and next-day native07:00 schedule on the actual platform' if failed else
                           'Verify today public playback and next-day native07:00 schedule on the actual platform; local evidence cannot establish business health'}


def load_job(manifest, root=ROOT, require_reviews=True):
    manifest = manifest.resolve()
    if not manifest.is_relative_to(root.resolve()):
        raise GateError('MANIFEST_OUTSIDE_PROJECT')
    job = json.loads(manifest.read_text())
    if job.get('schema_version') != 1 or not job.get('story_id') or not job.get('edition_id'):
        raise GateError('INVALID_JOB_IDENTITY')
    release_times(job['release_date'])
    if job.get('destination', {}).get('program_id', PROGRAM_ID) != PROGRAM_ID or job.get('destination', {}).get('base_url', REVIEW_BASE_URL) != REVIEW_BASE_URL:
        raise GateError('PERSONAL_PROGRAM_AND_ORIGINAL_BASE_REQUIRED')
    paths = {key: resolve_owned(root, manifest.parent, job['files'][key]) for key in FILES}
    hashes = {key: sha(path.read_bytes()) for key, path in paths.items()}
    if hashes != job.get('sha256'):
        raise GateError('REVIEWED_INPUT_HASH_MISMATCH')
    bundle_sha = sha(json.dumps({'story_id': job['story_id'], 'edition_id': job['edition_id'],
                                'release_date': job['release_date'], 'sha256': hashes},
                               ensure_ascii=False, sort_keys=True).encode())
    if require_reviews:
        writer = job.get('writer')
        if not writer:
            raise GateError('WRITER_ID_REQUIRED')
        reviewers = []
        for role in ('facts', 'editor'):
            review = job.get('reviews', {}).get(role, {})
            if review.get('status') != 'PASS' or review.get('bundle_sha256') != bundle_sha:
                raise GateError('INDEPENDENT_' + role.upper() + '_REVIEW_REQUIRED')
            if not review.get('reviewer') or review['reviewer'] == writer:
                raise GateError('EXECUTOR_CANNOT_SELF_REVIEW')
            reviewers.append(review['reviewer'])
            evidence = resolve_owned(root, manifest.parent, review['evidence_file'])
            if not evidence.is_file() or sha(evidence.read_bytes()) != review.get('evidence_sha256'):
                raise GateError('REVIEW_EVIDENCE_MISMATCH')
        if len(set(reviewers)) != 2:
            raise GateError('FACT_AND_EDITOR_REVIEWERS_MUST_DIFFER')
    profile = json.loads(paths['voice_profile'].read_text())
    voice = approved_voice(root, profile)
    if type(profile.get('minimum_actual_duration_seconds')) not in (int, float) or not 180 <= profile['minimum_actual_duration_seconds'] <= 300:
        raise GateError('MINIMUM_THREE_MINUTES_REQUIRED')
    if not isinstance(profile.get('instruction'), str) or not 1 <= len(profile['instruction']) <= 230:
        raise GateError('INVALID_VOICE_DIRECTION')
    plain = paths['script'].read_text().strip()
    tts = paths['tts_input'].read_text().strip()
    stripped = re.sub(r'\[(?:' + '|'.join(ALLOWED_TAGS) + r')\]', '', tts)
    if stripped != plain or not plain:
        raise GateError('TTS_MUST_MATCH_REVIEWED_SCRIPT')
    if len(tts) > 2500:
        raise GateError('TEXT_EXCEEDS_BOUNDED_SINGLE_EPISODE_LIMIT')
    metadata = json.loads(paths['metadata'].read_text())
    if not isinstance(metadata.get('title'), str) or not metadata['title'].strip() or len(metadata['title']) > 200 or not isinstance(metadata.get('description'), str) or not metadata['description'].strip() or len(metadata['description']) > 5000:
        raise GateError('PUBLIC_METADATA_REQUIRED')
    return {'job': job, 'manifest': manifest, 'paths': paths, 'hashes': hashes,
            'bundle_sha256': bundle_sha, 'profile': profile, 'plain': plain,
            'tts': tts, 'metadata': metadata, 'out': manifest.parent, 'voice': voice}


def approved_voice(root, profile):
    config = publication_config(root)
    current = {'model': owner.MODEL, 'id': owner.VOICE, 'display_name': VOICE_DISPLAY_NAME,
               'native_rate': 1.0, **config.get('voice', {})}
    voice = current if profile.get('model') == current.get('model') else config.get('historical_voice', {})
    model, voice_id, name = voice.get('model'), voice.get('id'), voice.get('display_name')
    rate = voice.get('native_rate', 1.0)
    if (not voice_id or not name or profile.get('model') != model or
            profile.get('voice_display_name') != name or profile.get('voice_id', voice_id) != voice_id):
        raise GateError('FIXED_OWNER_VOICE_REQUIRED')
    allowed_rate = 1.1 if model == PLUS_MODEL else 1.0
    if type(profile.get('rate')) not in (int, float) or profile['rate'] != rate or rate != allowed_rate:
        raise GateError('OWNER_NATIVE_RATE_MISMATCH')
    binding_path = resolve_owned(root, root, voice.get('acceptance_path', 'owner_voice_binding.json'))
    if not binding_path.is_file():
        raise GateError('OWNER_VOICE_ACCEPTANCE_REQUIRED')
    binding_bytes = binding_path.read_bytes()
    if model == PLUS_MODEL and (profile.get('voice_id') != voice_id or sha(binding_bytes) != voice.get('acceptance_sha256')):
        raise GateError('OWNER_VOICE_ACCEPTANCE_REQUIRED')
    binding = json.loads(binding_bytes)
    if binding.get('owner_audition_accepted') is not True or binding.get('voice_id') != voice_id or binding.get('model') != model:
        raise GateError('OWNER_VOICE_ACCEPTANCE_REQUIRED')
    return {'model': model, 'id': voice_id, 'display_name': name, 'rate': allowed_rate}


def require_current_voice(job, config):
    selected = config.get('voice', {})
    effective = selected.get('effective_release_date')
    if selected.get('model') == PLUS_MODEL:
        try:
            if date.fromisoformat(effective).isoformat() != effective:
                raise ValueError()
        except (TypeError, ValueError):
            raise GateError('VALID_OWNER_VOICE_CUTOVER_DATE_REQUIRED') from None
    if effective and job['job']['release_date'] >= effective and job['voice']['model'] != selected.get('model'):
        raise GateError('NEW_PRODUCTION_REQUIRES_CURRENT_OWNER_VOICE')


def read_db(root):
    return sqlite3.connect('file:' + str(root / 'publication_ledger.sqlite3') + '?mode=ro', uri=True)


def budget_status(root=ROOT, current=None):
    current = current or now_shanghai()
    month = current.astimezone(TZ).strftime('%Y-%m')
    with read_db(root) as db:
        total, unknown, count = db.execute("SELECT COALESCE(SUM(COALESCE(estimated_cny,reserved_cny)),0),COALESCE(SUM(estimated_cny IS NULL AND status!='ASR_RESERVED'),0),COUNT(*) FROM voice_calls WHERE month=?", (month,)).fetchone()
        pending = db.execute("SELECT COUNT(*) FROM voice_calls WHERE month=? AND status='ASR_RESERVED'", (month,)).fetchone()[0]
        not_started = db.execute("SELECT COUNT(*) FROM voice_calls WHERE month=? AND status IN ('QC_NOT_STARTED','QC_NOT_STARTED_BUDGET_EXCEEDED')", (month,)).fetchone()[0]
        overrun = db.execute("SELECT COUNT(*) FROM voice_calls WHERE month=? AND status='BUDGET_RESERVATION_EXCEEDED'", (month,)).fetchone()[0]
    return {'month': month, 'committed_list_price_cny': total, 'unknown_cost_calls': unknown, 'reservation_overrun_calls': overrun,
            'calls': count - pending - not_started, 'attempted_calls': count - pending - not_started,
            'ledger_rows': count, 'pending_reservations': pending, 'known_not_started_rows': not_started, 'limit_cny': MONTH_CAP}


def reserve_job(root, tts_id, asr_id, current=None):
    current = current or now_shanghai()
    month = current.astimezone(TZ).strftime('%Y-%m')
    db = sqlite3.connect(root / 'publication_ledger.sqlite3')
    try:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM voice_calls WHERE call_id IN (?,?)', (tts_id, asr_id)).fetchone():
            raise GateError('EXISTING_ATTEMPT_NO_AUTOMATIC_RETRY')
        if db.execute("SELECT 1 FROM voice_calls WHERE month=? AND estimated_cny IS NULL AND status!='ASR_RESERVED'", (month,)).fetchone():
            raise GateError('UNKNOWN_MONTHLY_COST_BLOCKS_NEW_CHARGE')
        total = db.execute('SELECT COALESCE(SUM(COALESCE(estimated_cny,reserved_cny)),0) FROM voice_calls WHERE month=?', (month,)).fetchone()[0]
        if db.execute("SELECT 1 FROM voice_calls WHERE month=? AND status='BUDGET_RESERVATION_EXCEEDED'", (month,)).fetchone():
            raise GateError('BUDGET_VARIANCE_REQUIRES_RECONCILIATION')
        if total + TTS_RESERVE + ASR_RESERVE > MONTH_CAP:
            raise GateError('MONTHLY_30_CNY_LIMIT')
        for cid, status, reserved in ((tts_id, 'TTS_ATTEMPTED', TTS_RESERVE), (asr_id, 'ASR_RESERVED', ASR_RESERVE)):
            db.execute('INSERT INTO voice_calls(call_id,month,status,reserved_cny,created_at) VALUES(?,?,?,?,?)',
                       (cid, month, status, reserved, current.isoformat()))
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def claim_asr(root, asr_id):
    month = now_shanghai().strftime('%Y-%m')
    with sqlite3.connect(root / 'publication_ledger.sqlite3') as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT status,estimated_cny,month FROM voice_calls WHERE call_id=?', (asr_id,)).fetchone()
        if not row or row[:2] != ('ASR_RESERVED', None):
            raise GateError('EXISTING_ASR_ATTEMPT_NO_AUTOMATIC_RETRY')
        if db.execute("SELECT 1 FROM voice_calls WHERE month=? AND estimated_cny IS NULL AND status!='ASR_RESERVED'", (month,)).fetchone():
            raise GateError('UNKNOWN_MONTHLY_COST_BLOCKS_NEW_CHARGE')
        if db.execute("SELECT 1 FROM voice_calls WHERE month=? AND status='BUDGET_RESERVATION_EXCEEDED'", (month,)).fetchone():
            raise GateError('BUDGET_VARIANCE_REQUIRES_RECONCILIATION')
        if row[2] != month:
            total = db.execute('SELECT COALESCE(SUM(COALESCE(estimated_cny,reserved_cny)),0) FROM voice_calls WHERE month=?', (month,)).fetchone()[0]
            if total + ASR_RESERVE > MONTH_CAP:
                raise GateError('MONTHLY_30_CNY_LIMIT')
        db.execute('UPDATE voice_calls SET status=?,month=? WHERE call_id=?', ('ASR_ATTEMPTED', month, asr_id))


def record_call(root, call_id, **values):
    allowed = {'status', 'estimated_cny', 'input_tokens', 'output_tokens', 'request_id', 'asset_sha256'}
    if not values or set(values) - allowed:
        raise GateError('INVALID_LEDGER_UPDATE')
    with sqlite3.connect(root / 'publication_ledger.sqlite3') as db:
        db.execute('UPDATE voice_calls SET ' + ','.join(key + '=?' for key in values) + ' WHERE call_id=?',
                   list(values.values()) + [call_id])


def credential():
    key = os.environ.get('DASHSCOPE_API_KEY', '').strip()
    if key:
        return key
    if not KEYCHAIN_SERVICE or not KEYCHAIN_ACCOUNT or sys.platform != 'darwin':
        raise GateError('DASHSCOPE_API_KEY_OR_MACOS_KEYCHAIN_SETTINGS_REQUIRED')
    # Same process/interpreter access as the protected Keychain writer. Never spawn a UI prompt.
    security = ctypes.CDLL('/System/Library/Frameworks/Security.framework/Security')
    security.SecKeychainSetUserInteractionAllowed.argtypes = [ctypes.c_ubyte]
    security.SecKeychainSetUserInteractionAllowed.restype = ctypes.c_int32
    security.SecKeychainFindGenericPassword.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p,
        ctypes.c_uint32, ctypes.c_char_p, ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    security.SecKeychainFindGenericPassword.restype = ctypes.c_int32
    security.SecKeychainItemFreeContent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    if security.SecKeychainSetUserInteractionAllowed(False) != 0:
        raise GateError('KEYCHAIN_NONINTERACTIVE_MODE_REQUIRED')
    service, account = KEYCHAIN_SERVICE.encode(), KEYCHAIN_ACCOUNT.encode()
    length, pointer = ctypes.c_uint32(), ctypes.c_void_p()
    status = security.SecKeychainFindGenericPassword(None, len(service), service, len(account), account,
                                                    ctypes.byref(length), ctypes.byref(pointer), None)
    if status != 0 or not pointer.value:
        raise GateError('BAILIAN_CREDENTIAL_NOT_CONFIGURED_OR_KEYCHAIN_DENIED')
    try:
        key = ctypes.string_at(pointer, length.value).decode().strip()
    finally:
        security.SecKeychainItemFreeContent(None, pointer)
    if not key:
        raise GateError('BAILIAN_CREDENTIAL_NOT_CONFIGURED')
    return key


def call_fingerprint(job):
    voice = job['voice']
    return sha(json.dumps({'model': voice['model'], 'voice': voice['id'], 'bundle': job['bundle_sha256'],
                           'rate': voice['rate'], 'instruction': job['profile']['instruction']},
                          ensure_ascii=False, sort_keys=True).encode())


def download_audio(url):
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or parts.username or parts.password or not (parts.hostname or '').endswith('.aliyuncs.com') or parts.port not in (None, 80, 443):
        raise GateError('UNEXPECTED_AUDIO_HOST')
    safe = urlunsplit(('https', parts.hostname, parts.path, parts.query, ''))
    with urllib.request.build_opener(owner.NoRedirect).open(safe, timeout=55) as response:
        audio = response.read(20_000_001)
    if len(audio) > 20_000_000 or not audio.startswith(b'RIFF'):
        raise GateError('INVALID_WAV_RESPONSE')
    return audio


def tts_once(job, root, key):
    voice = job['voice']
    is_plus = voice['model'] == PLUS_MODEL
    receipt_file = job['out'] / 'audio_api_receipt.json'
    raw = job['out'] / 'podcast_raw.wav'
    call_id = 'owner-daily-tts-' + call_fingerprint(job)[:24]
    if receipt_file.exists():
        receipt = json.loads(receipt_file.read_text())
        if receipt.get('call_id') != call_id or receipt.get('audio_path') != str(raw) or receipt.get('bundle_sha256') != job['bundle_sha256'] or not raw.is_file() or sha(raw.read_bytes()) != receipt.get('audio_sha256'):
            raise GateError('RECORDED_AUDIO_MISSING_OR_CHANGED_NO_RETRY')
        return receipt
    asr_id = 'owner-daily-asr-' + call_fingerprint(job)[:24]
    api_options = {'base': PLUS_API} if is_plus else {}
    details = owner.api(key, '/services/audio/tts/customization', {'model': 'voice-enrollment', 'input': {'action': 'query_voice', 'voice_id': voice['id']}}, **api_options)
    if details.get('output', {}).get('status') != 'OK' or details.get('output', {}).get('target_model') != voice['model']:
        raise GateError('VOICE_NOT_READY_OR_MODEL_MISMATCH')
    reserve_job(root, call_id, asr_id)
    try:
        response = owner.api(key, '/services/audio/tts/SpeechSynthesizer', {'model': voice['model'], 'input': {
            'text': job['tts'], 'voice': voice['id'], 'format': 'wav', 'sample_rate': 24000,
            'rate': voice['rate'], 'volume': 42 if is_plus else 50, 'language_hints': ['zh'],
            'instruction': job['profile']['instruction'], **({'pitch': 1.0} if is_plus else {})}}, **api_options)
        usage = response.get('usage', {})
        incoming, outgoing = usage.get('input_tokens'), usage.get('output_tokens')
        characters = usage.get('characters')
        if is_plus:
            cost = characters * PLUS_CNY_PER_CHAR if type(characters) is int and characters > 0 else None
        else:
            cost = (incoming * 1.5 + outgoing * 12) / 1_000_000 if type(incoming) is int and type(outgoing) is int and min(incoming, outgoing) >= 0 else None
        record_call(root, call_id, status='SYNTHESIZED_DOWNLOAD_PENDING', estimated_cny=cost,
                    input_tokens=incoming, output_tokens=outgoing, request_id=response.get('request_id'))
        receipt = {'call_id': call_id, 'request_id': response.get('request_id'), 'bundle_sha256': job['bundle_sha256'],
                   'model': voice['model'], 'voice_display_name': voice['display_name'], 'rate': voice['rate'],
                   'voice_id': voice['id'],
                   'usage': {k: usage[k] for k in ('input_tokens', 'output_tokens', 'characters') if k in usage},
                   'calculated_list_price_cny': cost, 'pricing_source': 'https://help.aliyun.com/zh/model-studio/model-pricing',
                   'download_status': 'PENDING', 'public_approval': False}
        # Persist usage before download. Signed URL is consumed only in memory.
        dump(receipt_file, receipt)
        if cost is None:
            raise GateError('TTS_COST_UNKNOWN_KEEP_RESERVATION')
        if cost > TTS_RESERVE:
            record_call(root, call_id, status='BUDGET_RESERVATION_EXCEEDED')
            record_call(root, asr_id, status='QC_NOT_STARTED_BUDGET_EXCEEDED', estimated_cny=0.0)
            raise GateError('BUDGET_RESERVATION_EXCEEDED')
        audio = download_audio(response['output']['audio']['url'])
        raw.write_bytes(audio)
        receipt.update(download_status='DOWNLOADED', audio_sha256=sha(audio), audio_path=str(raw), audio_bytes=len(audio))
        dump(receipt_file, receipt)
        record_call(root, call_id, status='DOWNLOADED_PENDING_QUALITY', asset_sha256=receipt['audio_sha256'])
        return receipt
    except Exception:
        # Reservation stays unresolved after an unknown result; never blindly retry.
        raise


def encode_and_check(job, receipt, ffmpeg, ffprobe, reuse=False):
    raw = Path(receipt['audio_path'])
    with wave.open(str(raw), 'rb') as source:
        params = source.getparams()
        if (params.nchannels, params.sampwidth, params.framerate) != (1, 2, 24000):
            raise GateError('UNEXPECTED_PCM_FORMAT')
        pcm = source.readframes(source.getnframes())
    native_duration = len(pcm) / 2 / 24000
    minimum = job['profile']['minimum_actual_duration_seconds']
    if native_duration < minimum:
        raise GateError('NATIVE_AUDIO_BELOW_MINIMUM_DURATION')
    if native_duration > 300:
        raise GateError('AUDIO_OVER_SINGLE_ASR_LIMIT_REQUIRES_REVIEW')
    canonical, mp3 = job['out'] / 'podcast.wav', job['out'] / 'podcast.mp3'
    if not reuse:
        with wave.open(str(canonical), 'wb') as target:
            target.setparams(params._replace(nframes=len(pcm) // 2))
            target.writeframes(pcm)
    with wave.open(str(canonical), 'rb') as target:
        if target.readframes(target.getnframes()) != pcm:
            raise GateError('PCM_CHANGED')
    if not reuse:
        subprocess.run([ffmpeg, '-y', '-hide_banner', '-loglevel', 'error', '-i', str(canonical),
                        '-c:a', 'libmp3lame', '-b:a', '128k', '-metadata', 'title=' + job['metadata']['title'],
                        '-metadata', 'artist=' + job['voice']['display_name'], '-metadata', 'album=' + PROGRAM_TITLE, str(mp3)], check=True, capture_output=True)
    result = json.loads(subprocess.check_output([ffprobe, '-v', 'error', '-show_format', '-show_streams', '-of', 'json', str(mp3)]))
    actual = float(result['format']['duration'])
    if actual < minimum or abs(actual - native_duration) > 0.3:
        raise GateError('FINAL_AUDIO_DURATION_MISMATCH')
    return {'path': str(mp3), 'sha256': sha(mp3.read_bytes()), 'bytes': mp3.stat().st_size,
            'actual_duration_seconds': actual, 'native_duration_seconds': native_duration,
            'canonical_pcm_sha256': sha(pcm), 'post_processing': 'Header normalization and MP3 encoding only; no tempo or silence edits.'}


def asr_once(job, audio, root, key):
    path = job['out'] / 'asr_receipt.json'
    call_id = 'owner-daily-asr-' + call_fingerprint(job)[:24]
    if path.exists():
        receipt = json.loads(path.read_text())
        if receipt.get('call_id') != call_id or receipt.get('audio_sha256') != audio['sha256']:
            raise GateError('ASR_RECEIPT_AUDIO_MISMATCH')
        return receipt
    claim_asr(root, call_id)
    body = {'model': 'qwen3-asr-flash', 'messages': [{'role': 'user', 'content': [{'type': 'input_audio', 'input_audio': {
        'data': 'data:audio/mpeg;base64,' + base64.b64encode(Path(audio['path']).read_bytes()).decode()}}]}],
        'stream': False, 'asr_options': {'enable_itn': False}}
    owner.validate_endpoint()
    url = owner.BASE.replace('/api/v1', '/compatible-mode/v1/chat/completions')
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
    with urllib.request.build_opener(owner.NoRedirect).open(request, timeout=120) as response:
        result = json.load(response)
    usage = result.get('usage', {})
    seconds = usage.get('seconds')
    if type(seconds) not in (float, int) or not math.isfinite(seconds) or abs(seconds - audio['actual_duration_seconds']) > 2:
        raise GateError('ASR_USAGE_UNKNOWN_KEEP_RESERVATION')
    cost = seconds * .00022
    transcript = result['choices'][0]['message']['content']
    receipt = {'call_id': call_id, 'request_id': result.get('id'), 'audio_sha256': audio['sha256'],
               'text': transcript, 'usage': usage, 'calculated_list_price_cny': cost,
               'pricing_cny_per_second': .00022, 'pricing_source': 'https://help.aliyun.com/zh/model-studio/model-pricing'}
    receipt_bytes = (json.dumps(receipt, ensure_ascii=False, indent=2) + '\n').encode()
    path.write_bytes(receipt_bytes)
    # Seal the original response in the same transaction as its known charge.
    with sqlite3.connect(root / 'publication_ledger.sqlite3') as db:
        db.execute('BEGIN IMMEDIATE')
        ensure_transcript_anchor_columns(db)
        row = db.execute('SELECT status,asr_receipt_sha256 FROM voice_calls WHERE call_id=?', (call_id,)).fetchone()
        receipt_sha256 = sha(receipt_bytes)
        if not row or row[0] != 'ASR_ATTEMPTED' or (row[1] is not None and row[1] != receipt_sha256):
            raise GateError('ASR_IMMUTABLE_ANCHOR_RECORDING_FAILED')
        db.execute('UPDATE voice_calls SET status=?,estimated_cny=?,request_id=?,asset_sha256=?,asr_receipt_sha256=COALESCE(asr_receipt_sha256,?) WHERE call_id=?',
                   ('BUDGET_RESERVATION_EXCEEDED' if cost > ASR_RESERVE else 'ASR_COMPLETED', cost,
                    result.get('id'), audio['sha256'], receipt_sha256, call_id))
    if cost > ASR_RESERVE:
        raise GateError('BUDGET_RESERVATION_EXCEEDED')
    return receipt


def scheduled_revision(job, root, remote_id, db, original_manifest=None):
    """Authorize only offline work on a separate cut of this exact scheduled episode."""
    identity = job['job']
    day = identity['release_date']
    daily = default_manifest(root, day)
    directory = job['out']
    if daily.parent.is_symlink() and original_manifest is None:
        raise GateError('DAILY_ALREADY_POINTS_TO_AN_ADOPTED_REVISION')
    if (directory.parent != daily.parent.parent.resolve() or (directory == daily.parent.resolve() and original_manifest is None)
            or directory.name == 'daily' or job['manifest'].name != daily.name):
        raise GateError('SEPARATE_SAME_DAY_REVISION_DIRECTORY_REQUIRED')
    original = load_job(original_manifest or daily, root)
    if (any(original['job'][key] != identity[key] for key in ('release_date', 'story_id', 'edition_id'))
            or identity.get('destination', {}).get('program_id') != PROGRAM_ID
            or original['job'].get('destination', {}).get('program_id') != PROGRAM_ID
            or job['hashes']['metadata'] != original['hashes']['metadata']):
        raise GateError('SAME_ORIGINAL_STORY_EDITION_PROGRAM_AND_METADATA_REQUIRED')
    outputs = ('podcast_raw.wav', 'podcast.wav', 'podcast.mp3', 'audio_api_receipt.json',
               'prepared_manifest.json', 'asr_receipt.json')
    if any(p.is_symlink() for p in directory.rglob('*')) or any(
            (directory / name).is_file() and (directory / name).stat().st_nlink > 1 for name in outputs):
        raise GateError('ISOLATED_REVISION_FILES_REQUIRED')
    if not isinstance(remote_id, str) or not re.fullmatch('[a-f0-9]{24}', remote_id):
        raise GateError('ORIGINAL_SCHEDULED_EPISODE_ID_REQUIRED')
    editions, stories, scope = schedule_scope(root, day, identity)
    state = lookup_schedule(db, day, editions, stories, exact_edition=identity['edition_id'], **scope)
    if (not state or state['publication_status'] != 'SCHEDULED' or not state['receipt_verified']
            or state['edition_id'] != identity['edition_id'] or state['remote_episode_id'] != remote_id):
        raise GateError('VERIFIED_ORIGINAL_SCHEDULED_EPISODE_REQUIRED')
    rows = db.execute("""SELECT story_id,edition_id,account_ref,status,target_release_at,
                          native_episode_id,remote_url,release_package_sha256,asset_sha256,approval_ref
                          FROM publications WHERE channel='xiaoyuzhou' AND
                          (edition_id=? OR native_episode_id=? OR (account_ref=? AND target_release_at=?))""",
                      (identity['edition_id'], remote_id, ACCOUNT_REF, state['release_at'])).fetchall()
    prefix = (identity['story_id'], identity['edition_id'], ACCOUNT_REF, 'SCHEDULED', state['release_at'], remote_id)
    if (len(rows) != 1 or rows[0][:6] != prefix or remote_episode_id(rows[0][6]) != remote_id
            or rows[0][7] != state['release_package_sha256']):
        raise GateError('UNIQUE_EXACT_SCHEDULED_PUBLICATION_ROW_REQUIRED')
    return state, original, rows[0][8], rows[0][9]


def prepare(manifest, root=ROOT, live=False, key_provider=credential,
            ffmpeg=FFMPEG,
            ffprobe=FFPROBE, replace_scheduled=None):
    job = load_job(manifest, root)
    archive_policy = publication_config(root).get('publication_policy', {}).get('mode') == 'archive_after_quality'
    budget = budget_status(root)
    if replace_scheduled is None:
        existing = existing_submission(job, root, include_events=True)
        if existing:
            return {**existing, 'status': 'SKIP_EXISTING_PUBLICATION_STATE'}
    else:
        with read_db(root) as db:
            db.execute('BEGIN')
            scheduled_revision(job, root, replace_scheduled, db)
    prepared_file = job['out'] / 'prepared_manifest.json'
    if prepared_file.exists():
        prepared = validate_prepared(job, root, ffprobe, allow_anchor=live)
        if live:
            receipt = json.loads((job['out'] / 'audio_api_receipt.json').read_text())
            record_call(root, receipt['call_id'], status='READY_FOR_OWNER_REVIEW')
        return {'status': 'READY_FOR_ARCHIVE_AND_DELIVERY_REVIEW' if archive_policy else 'READY_FOR_OWNER_REVIEW', 'resumed_without_charge': True,
                'prepared_manifest': str(prepared_file), 'charged': False, 'publishes': False}
    if budget['reservation_overrun_calls']:
        raise GateError('BUDGET_VARIANCE_REQUIRES_RECONCILIATION')
    if budget['unknown_cost_calls']:
        raise GateError('UNKNOWN_MONTHLY_COST_BLOCKS_NEW_CHARGE')
    existing_tts = (job['out'] / 'audio_api_receipt.json').exists()
    if not existing_tts:
        require_current_voice(job, publication_config(root))
    if not existing_tts and budget['committed_list_price_cny'] + TTS_RESERVE + ASR_RESERVE > MONTH_CAP:
        raise GateError('MONTHLY_30_CNY_LIMIT')
    if not live:
        return {'status': 'DRY_RUN_READY', 'edition_id': job['job']['edition_id'], 'bundle_sha256': job['bundle_sha256'],
                **release_times(job['job']['release_date'], publication_config(root),
                                special_release(publication_config(root), job['job'])), 'voice': job['voice']['display_name'], 'rate': job['voice']['rate'],
                'minimum_actual_duration_seconds': job['profile']['minimum_actual_duration_seconds'],
                'budget': budget, 'charged': False, 'publishes': False}
    cached_asr = (job['out'] / 'asr_receipt.json').exists()
    key = None if existing_tts and cached_asr else key_provider()
    receipt = tts_once(job, root, key)
    if cached_asr:
        cached = json.loads((job['out'] / 'asr_receipt.json').read_text())
        mp3 = job['out'] / 'podcast.mp3'
        if not mp3.is_file() or sha(mp3.read_bytes()) != cached.get('audio_sha256'):
            raise GateError('ASR_EQUIVALENCE_AUDIO_CHANGED_NO_REENCODING')
    try:
        audio = encode_and_check(job, receipt, ffmpeg, ffprobe, reuse=cached_asr)
    except (GateError, EOFError, wave.Error):
        # Only release a reservation for a call that never started. Preserve paid QC.
        with sqlite3.connect(root / 'publication_ledger.sqlite3') as db:
            db.execute("UPDATE voice_calls SET status='QC_NOT_STARTED',estimated_cny=0.0 WHERE call_id=? AND status='ASR_RESERVED' AND estimated_cny IS NULL",
                       ('owner-daily-asr-' + call_fingerprint(job)[:24],))
        raise
    asr = asr_once(job, audio, root, key)
    try:
        transcript_qc = check_transcript(job, audio, root, allow_anchor=True)
    except GateError:
        record_call(root, receipt['call_id'], status='CONTENT_QC_FAILED')
        raise
    result = {'story_id': job['job']['story_id'], 'edition_id': job['job']['edition_id'],
              'release_date': job['job']['release_date'], **release_times(job['job']['release_date'], publication_config(root),
                                special_release(publication_config(root), job['job'])),
              'version_label': job['job'].get('version_label', job['job']['edition_id']),
              'production_bundle_sha256': job['bundle_sha256'], 'approval_opened_at': now_shanghai().isoformat(),
              'target_program_id': PROGRAM_ID, 'target_program_title': PROGRAM_TITLE, 'review_base_url': REVIEW_BASE_URL,
              'voice_display_name': job['voice']['display_name'],
              'model': job['voice']['model'], 'rate': job['voice']['rate'], 'minimum_actual_duration_seconds': job['profile']['minimum_actual_duration_seconds'],
              'title': job['metadata']['title'], 'description': job['metadata']['description'], 'audio': audio,
              'quality_status': 'TECHNICAL_PASS_PENDING_INDEPENDENT_DELIVERY_REVIEW' if archive_policy else 'TECHNICAL_PASS_PENDING_OWNER_REVIEW',
              'full_transcript_matches': transcript_qc['status'] == 'EXACT_MATCH', 'transcript_qc': transcript_qc,
              'resumed_without_charge': existing_tts and cached_asr, 'charged': not (existing_tts and cached_asr),
              'public_approval': False, 'usable_for_publication': False,
              'publication_status': 'PENDING_DELIVERY_REVIEW_AND_ARCHIVE' if archive_policy else 'PENDING_OWNER_REVIEW'}
    dump(job['out'] / 'prepared_manifest.json', result)
    record_call(root, receipt['call_id'], status='READY_FOR_OWNER_REVIEW')
    return result


def validate_prepared(job, root, ffprobe, allow_anchor=False):
    voice = job['voice']
    path = job['out'] / 'prepared_manifest.json'
    prepared = json.loads(path.read_text())
    for key, value in {'story_id': job['job']['story_id'], 'edition_id': job['job']['edition_id'],
                       'release_date': job['job']['release_date'], 'production_bundle_sha256': job['bundle_sha256'],
                       'title': job['metadata']['title'], 'description': job['metadata']['description'],
                       'target_program_id': PROGRAM_ID, 'model': voice['model'],
                       'voice_display_name': voice['display_name']}.items():
        if prepared.get(key) != value:
            raise GateError('PREPARED_REVIEWED_METADATA_MISMATCH')
    if type(prepared.get('rate')) not in (int, float) or prepared['rate'] != voice['rate']:
        raise GateError('PREPARED_NATIVE_RATE_FAILED')
    audio = prepared['audio']
    audio_path = (job['out'] / 'podcast.mp3').resolve()
    if Path(audio['path']).resolve() != audio_path or not audio_path.is_file() or sha(audio_path.read_bytes()) != audio['sha256']:
        raise GateError('APPROVED_AUDIO_CHANGED')
    tts_file, asr_file = job['out'] / 'audio_api_receipt.json', job['out'] / 'asr_receipt.json'
    if not tts_file.is_file() or not asr_file.is_file():
        raise GateError('COMPLETE_TTS_AND_ASR_RECEIPTS_REQUIRED')
    tts, asr = json.loads(tts_file.read_text()), json.loads(asr_file.read_text())
    expected_tts = 'owner-daily-tts-' + call_fingerprint(job)[:24]
    expected_asr = 'owner-daily-asr-' + call_fingerprint(job)[:24]
    raw = job['out'] / 'podcast_raw.wav'
    if (tts.get('call_id') != expected_tts or tts.get('bundle_sha256') != job['bundle_sha256'] or
            tts.get('model') != voice['model'] or tts.get('voice_display_name') != voice['display_name'] or
            tts.get('voice_id', voice['id'] if voice['model'] != PLUS_MODEL else None) != voice['id'] or
            type(tts.get('rate')) not in (int, float) or tts['rate'] != voice['rate'] or not raw.is_file() or
            sha(raw.read_bytes()) != tts.get('audio_sha256')):
        raise GateError('TTS_RECEIPT_BINDING_FAILED')
    if asr.get('call_id') != expected_asr or asr.get('audio_sha256') != audio['sha256']:
        raise GateError('COMPLETE_AUDIO_TRANSCRIPT_BINDING_FAILED')
    with read_db(root) as db:
        rows = db.execute('SELECT call_id,status,estimated_cny,asset_sha256 FROM voice_calls WHERE call_id IN (?,?)', (expected_tts, expected_asr)).fetchall()
    ledger = {x[0]: x[1:] for x in rows}
    if (expected_tts not in ledger or expected_asr not in ledger or
            ledger[expected_tts][0] not in ('READY_FOR_OWNER_REVIEW', 'DOWNLOADED_PENDING_QUALITY') or
            ledger[expected_asr][0] != 'ASR_COMPLETED' or
            ledger[expected_tts][1] is None or ledger[expected_asr][1] is None or
            not 0 <= ledger[expected_tts][1] <= TTS_RESERVE or not 0 <= ledger[expected_asr][1] <= ASR_RESERVE or
            ledger[expected_tts][2] != tts['audio_sha256'] or ledger[expected_asr][2] != audio['sha256']):
        raise GateError('RECORDED_PRODUCTION_AND_KNOWN_COST_REQUIRED')
    with wave.open(str(raw), 'rb') as source:
        params = source.getparams(); pcm = source.readframes(source.getnframes())
    if (params.nchannels, params.sampwidth, params.framerate) != (1, 2, 24000):
        raise GateError('NATIVE_PCM_REQUIREMENTS_FAILED')
    native = len(pcm) / 48000
    if native < job['profile']['minimum_actual_duration_seconds'] or sha(pcm) != audio['canonical_pcm_sha256']:
        raise GateError('NATIVE_AUDIO_DURATION_OR_PCM_FAILED')
    probe = json.loads(subprocess.check_output([ffprobe, '-v', 'error', '-show_format', '-of', 'json', str(audio_path)]))
    actual = float(probe['format']['duration'])
    if actual < job['profile']['minimum_actual_duration_seconds'] or abs(actual - native) > .3 or abs(actual - audio['actual_duration_seconds']) > .3:
        raise GateError('ACTUAL_APPROVED_AUDIO_DURATION_FAILED')
    transcript_qc = check_transcript(job, audio, root, allow_anchor=allow_anchor)
    if (prepared.get('transcript_qc') != transcript_qc or
            prepared.get('full_transcript_matches') is not (transcript_qc['status'] == 'EXACT_MATCH')):
        raise GateError('RECORDED_TRANSCRIPT_QC_CHANGED')
    return prepared


def lark_read(args, root):
    env = os.environ.copy()
    env.update(LARKSUITE_CLI_NO_UPDATE_NOTIFIER='1', LARKSUITE_CLI_NO_SKILLS_NOTIFIER='1')
    result = subprocess.run(['lark-cli'] + args, cwd=root, env=env,
                            capture_output=True, text=True, timeout=90)
    try:
        data = json.loads(result.stdout if result.returncode == 0 else result.stderr)
    except ValueError:
        raise GateError('LIVE_BASE_CHECK_INVALID_RESPONSE')
    if result.returncode or data.get('ok') is not True or data.get('identity') != 'user':
        raise GateError('LIVE_BASE_CHECK_FAILED')
    return data


def bound_file(root, directory, value, label):
    if not isinstance(value, dict) or not isinstance(value.get('path'), str):
        raise GateError(label + '_FILE_REQUIRED')
    path = resolve_owned(root, directory, value['path'])
    if not path.is_file() or not path.read_bytes().strip() or sha(path.read_bytes()) != value.get('sha256'):
        raise GateError(label + '_HASH_MISMATCH')
    return {'path': str(path.relative_to(root.resolve())), 'sha256': value['sha256']}


def release_package(job, prepared, root):
    """Build an exact local publication package; this function grants no authority."""
    path = job['out'] / 'release_package.json'
    if not path.is_file():
        raise GateError('COMPLETE_RELEASE_PACKAGE_REQUIRED')
    spec = json.loads(path.read_text())
    if (type(spec.get('schema_version')) is not int or spec['schema_version'] != 1 or
            spec.get('edition_id') != job['job']['edition_id'] or
            spec.get('production_bundle_sha256') != job['bundle_sha256']):
        raise GateError('RELEASE_PACKAGE_VERSION_MISMATCH')
    cover = bound_file(root, job['out'], spec.get('cover'), 'SELECTED_COVER')
    cover_spec = spec['cover']
    cover_evidence = bound_file(root, job['out'], {
        'path': cover_spec.get('platform_evidence_file'), 'sha256': cover_spec.get('platform_evidence_sha256')}, 'PLATFORM_COVER_EVIDENCE')
    review = spec.get('audio_review', {})
    reviewer = review.get('reviewer')
    if (review.get('status') != 'PASS' or not isinstance(reviewer, str) or not reviewer.strip() or
            reviewer.strip() == job['job']['writer'].strip() or
            review.get('bundle_sha256') != job['bundle_sha256'] or
            review.get('audio_sha256') != prepared['audio']['sha256']):
        raise GateError('INDEPENDENT_AUDIO_DELIVERY_REVIEW_REQUIRED')
    audio_evidence = bound_file(root, job['out'], {
        'path': review.get('evidence_file'), 'sha256': review.get('evidence_sha256')}, 'AUDIO_DELIVERY_REVIEW')
    binding = json.loads((job['out'] / 'feishu_binding.json').read_text())
    if (binding.get('base_url') != REVIEW_BASE_URL or binding.get('table_id') != REVIEW_TABLE_ID or
            binding.get('edition_id') != job['job']['edition_id'] or
            binding.get('production_bundle_sha256') != job['bundle_sha256'] or not binding.get('record_id')):
        raise GateError('RELEASE_PACKAGE_BASE_BINDING_MISMATCH')
    result = {'schema_version': 1, 'story_id': job['job']['story_id'], 'edition_id': job['job']['edition_id'],
              'version_label': job['job'].get('version_label', job['job']['edition_id']),
              'release_date': job['job']['release_date'], 'production_bundle_sha256': job['bundle_sha256'],
              'input_sha256': job['hashes'], 'audio_sha256': prepared['audio']['sha256'],
              'title': job['metadata']['title'], 'description': job['metadata']['description'],
              'target': {'program_id': PROGRAM_ID, 'program_title': PROGRAM_TITLE, 'platform': 'xiaoyuzhou'},
              'cover': cover, 'platform_cover_evidence': cover_evidence,
              'audio_review': {'reviewer': reviewer, **audio_evidence},
              'base': {'base_url': REVIEW_BASE_URL, 'table_id': REVIEW_TABLE_ID, 'record_id': binding['record_id']}}
    special = special_release(publication_config(root), job['job'])
    if special:
        result['release_at'] = release_times(job['job']['release_date'], special=special)['release_at']
    return result, sha(json.dumps(result, ensure_ascii=False, sort_keys=True).encode())


def owner_chat_authorization(path, fingerprint, kind, root, current):
    path = resolve_owned(root, root, str(path))
    if not path.is_file() or sha(path.read_bytes()) != fingerprint:
        raise GateError('OWNER_AUTHORIZATION_HASH_MISMATCH')
    auth = json.loads(path.read_text())
    quote = auth.get('quote')
    policy = publication_config(root).get('publication_policy', {})
    approved_digest = policy.get('quote_sha256_by_type', {}).get(kind)
    if (type(auth.get('schema_version')) is not int or auth['schema_version'] != 1 or
            auth.get('authorization_type') != kind or auth.get('source') != 'owner_chat' or
            auth.get('owner') != OWNER_DISPLAY_NAME or auth.get('program_id') != PROGRAM_ID or
            not isinstance(quote, str) or not quote.strip() or sha(quote.encode()) != approved_digest or
            auth.get('quote_sha256') != sha(quote.encode())):
        raise GateError('OWNER_CHAT_AUTHORIZATION_SCOPE_INVALID')
    try:
        issued = datetime.fromisoformat(auth['authorized_at'])
    except (KeyError, TypeError, ValueError):
        raise GateError('OWNER_AUTHORIZATION_TIME_INVALID')
    if issued.tzinfo is None or issued > current:
        raise GateError('OWNER_AUTHORIZATION_TIME_INVALID')
    evidence = bound_file(root, root, {'path': auth.get('evidence_file'), 'sha256': auth.get('evidence_sha256')}, 'OWNER_CHAT_EVIDENCE')
    if quote not in (root / evidence['path']).read_text():
        raise GateError('OWNER_CHAT_QUOTE_NOT_IN_EVIDENCE')
    return auth


def publication_authority(job, package, package_sha256, root, current, authorization=None, authorization_sha256=None):
    config = publication_config(root)
    policy = config.get('publication_policy', {})
    mode = policy.get('mode', 'legacy_owner_approval')
    if mode not in ('legacy_owner_approval', 'archive_after_quality') or policy.get('enabled') is not True:
        raise GateError('PUBLICATION_POLICY_PAUSED_OR_INVALID')
    if mode == 'legacy_owner_approval' and authorization is None:
        return {'mode': 'legacy_owner_approval'}
    destination = config.get('destination', {})
    fixed_cover = bound_file(root, root, {'path': destination.get('cover_path'), 'sha256': destination.get('cover_sha256')}, 'FIXED_SELECTED_COVER')
    if (fixed_cover != package['cover'] or destination.get('program_id') != PROGRAM_ID or
            destination.get('program_title') != PROGRAM_TITLE or destination.get('platform') != 'xiaoyuzhou'):
        raise GateError('FIXED_PROGRAM_OR_COVER_MISMATCH')
    if authorization is not None:
        auth = owner_chat_authorization(authorization, authorization_sha256, 'one_time_late_publish', root, current)
        expected = {'edition_id': job['job']['edition_id'], 'version_label': job['job'].get('version_label', job['job']['edition_id']),
                    'release_date': job['job']['release_date'], 'release_package_sha256': package_sha256}
        issued = datetime.fromisoformat(auth['authorized_at']).astimezone(TZ)
        release = datetime.fromisoformat(release_times(job['job']['release_date'])['release_at'])
        if (any(auth.get(key) != value for key, value in expected.items()) or
                current.date().isoformat() != job['job']['release_date'] or issued.date() != current.date() or
                current < release or issued < release):
            raise GateError('ONE_TIME_LATE_AUTHORIZATION_SCOPE_OR_DAY_MISMATCH')
        return {'mode': 'one_time_late_publish', 'source': 'owner_one_time_late_chat+live_Base_archive',
                'authorization_sha256': authorization_sha256, 'authorized_at': auth['authorized_at']}
    auth = owner_chat_authorization(policy.get('standing_authorization_file', ''), policy.get('standing_authorization_sha256'),
                                    'standing_archive_publish', root, current)
    if auth.get('timezone') != 'Asia/Shanghai' or auth.get('release_time') != '07:00' or auth.get('allow_automatic_late_publish') is not False:
        raise GateError('STANDING_PUBLICATION_SCHEDULE_SCOPE_INVALID')
    special = special_release(config, job['job'])
    if special:
        evidence = bound_file(root, root, special.get('authorization'), 'SPECIAL_OWNER_AUTHORIZATION')
        approved = json.loads((root / evidence['path']).read_text())
        expected = {k: job['job'][k] for k in ('edition_id', 'release_date', 'story_id')}
        expected['release_at'] = package['release_at']
        if (approved.get('source') != 'owner_chat' or approved.get('program_id') != PROGRAM_ID
                or not isinstance(approved.get('quote'), str) or not approved['quote'].strip()
                or any(approved.get(k) != v for k, v in expected.items())):
            raise GateError('SPECIAL_OWNER_AUTHORIZATION_SCOPE_INVALID')
        return {'mode': 'archive_after_quality', 'source': 'owner_special_chat+live_Base_archive',
                'authorization_sha256': evidence['sha256'], 'authorized_at': auth['authorized_at']}
    return {'mode': 'archive_after_quality', 'source': 'owner_standing_chat+live_Base_archive',
            'authorization_sha256': policy['standing_authorization_sha256'], 'authorized_at': auth['authorized_at']}


def owner_control_stops(value):
    values = value if isinstance(value, list) else [value]
    stop = r'(?:退回|暂停|撤回|取消|停止|拒绝)'
    # Operator notes can describe clean checks and pausing playback. A separate
    # affirmative directive in the same note still blocks this edition.
    negated = (r'(?:未(?:发现|见到|看到|见|收到|发生|有)?|没有(?:发现|收到)?|并无|无|不存在|不需要|无需)'
               r'(?:任何|新的|本人|发布|本期|本版|明确|有效|人工|的|指令|记录|操作|[：: \t])*'
               + stop + r'(?:发布|预约|本期|指令|记录|操作)?'
               + r'(?:(?:[、/／，,或及和与\s]+)' + stop + r'(?:发布|预约|本期|指令|记录|操作)?)*')
    for item in values:
        if not isinstance(item, str):
            continue
        remaining = re.sub(negated, '', item)
        remaining = re.sub(stop + r'(?:(?:[、/／或及和与\s]+)' + stop + r')*'
                           + r'(?:指令|记录|操作)?(?:均|皆|全部)?(?:为|：|:)?(?:无|不存在)(?:[。；，,\s]|$)', '', remaining)
        remaining = re.sub(r'(?:播放(?:器|音频)?|验播)(?:至?\d+(?:秒|分钟))?(?:结束)?(?:后)?(?:已)?暂停|暂停(?:播放|验播)', '', remaining)
        if re.search(stop, remaining):
            return True
    return False


def live_base_approval(job, prepared, root, current, cli_runner, require_approval=True):
    if not all((PROGRAM_ID, REVIEW_BASE_URL, REVIEW_BASE_TOKEN, REVIEW_TABLE_ID, OWNER_DISPLAY_NAME)):
        raise GateError('PRIVATE_PROGRAM_AND_REVIEW_SETTINGS_REQUIRED')
    binding_file = job['out'] / 'feishu_binding.json'
    if not binding_file.is_file():
        raise GateError('LIVE_REVIEW_ROW_BINDING_REQUIRED')
    binding = json.loads(binding_file.read_text())
    if (binding.get('base_url') != REVIEW_BASE_URL or binding.get('table_id') != REVIEW_TABLE_ID or
            binding.get('edition_id') != job['job']['edition_id'] or
            binding.get('production_bundle_sha256') != job['bundle_sha256'] or not binding.get('record_id')):
        raise GateError('REVIEW_ROW_ROUTING_MISMATCH')
    rid = binding['record_id']
    common = ['--base-token', REVIEW_BASE_TOKEN, '--table-id', REVIEW_TABLE_ID, '--as', 'user']
    row_result = cli_runner(['base', '+record-get', '--record-id', rid, '--format', 'json'] + common, root)
    data = row_result['data']
    if row_result.get('ok') is not True or row_result.get('identity') != 'user' or data.get('has_more') or data.get('record_id_list') != [rid] or len(data.get('data', [])) != 1:
        raise GateError('LIVE_REVIEW_ROW_NOT_UNIQUE')
    row = dict(zip(data['fields'], data['data'][0]))
    expected_label = job['job'].get('version_label', job['job']['edition_id'])
    if not require_approval:
        if any(owner_control_stops(row.get(field)) for field in ('审核状态', '发布控制', '发布进展')):
            raise GateError('LIVE_BASE_OWNER_CONTROL_STOPS_PUBLICATION')
        for field in ('审核状态', '发布进展'):
            values = row.get(field, [])
            values = values if isinstance(values, list) else [values]
            if any(isinstance(value, str) and any(word in value for word in ('已发布', '已预约', '已提交', '已定时', '提交结果未知')) for value in values):
                return {'record_id': rid, 'verify_remote_only': True, 'publication_status': values}
        if row.get('审核状态') not in ([x] for x in ('待本人审核', '内容声音通过', '已归档', '已留档', '已归档待发布', '待发布', '批准小宇宙发布')):
            raise GateError('LIVE_BASE_ARCHIVE_STATUS_UNKNOWN')
    if (row.get('版本') != expected_label or (require_approval and row.get('审核状态') != ['批准小宇宙发布']) or
            row.get('选题') != job['metadata']['title'] or row.get('发布简介') != job['metadata']['description'] or
            row.get('口播正文', '').strip() != job['plain'] or
            type(row.get('语速')) not in (int, float) or row['语速'] != prepared['rate'] or
            type(row.get('时长（秒）')) not in (int, float) or
            abs(row['时长（秒）'] - prepared['audio']['actual_duration_seconds']) > .3):
        raise GateError('LIVE_BASE_STATUS_OR_REVIEWED_CONTENT_MISMATCH')
    attachments = row.get('完整音频', [])
    if len(attachments) != 1 or attachments[0].get('size') != prepared['audio']['bytes'] or not attachments[0].get('file_token'):
        raise GateError('LIVE_BASE_AUDIO_ATTACHMENT_MISMATCH')
    history = cli_runner(['base', '+record-history-list', '--record-id', rid, '--page-size', '50'] + common, root)
    if history.get('ok') is not True or history.get('identity') != 'user' or history['data'].get('has_more'):
        raise GateError('COMPLETE_BASE_HISTORY_REQUIRED')
    items = history['data'].get('items', [])
    if not items:
        raise GateError('LIVE_BASE_APPROVAL_HISTORY_REQUIRED')
    state_events, asset_events = [], []
    asset_fields = {'版本', '完整音频', '口播正文', '选题', '发布简介', '语速', '时长（秒）', '来源与事实边界'}
    for item in items:
        for change in item.get('field_changes') or []:
            field = change.get('field_name')
            if not require_approval and field in ('审核状态', '发布控制', '发布进展') and any(
                    owner_control_stops(change.get(side)) for side in ('before', 'after')):
                raise GateError('LIVE_BASE_OWNER_CONTROL_HISTORY_STOPS_PUBLICATION')
            if field == '审核状态':
                state_events.append((int(item['rev']), int(item['create_time']), change.get('after'), item.get('operator')))
            if field in asset_fields:
                asset_events.append((int(item['rev']), int(item['create_time'])))
    if require_approval and not state_events:
        raise GateError('LIVE_BASE_APPROVAL_HISTORY_REQUIRED')
    approved = None
    if require_approval:
        latest = max(state_events, key=lambda x: x[0])
        if latest[2] not in ('批准小宇宙发布', ['批准小宇宙发布']):
            raise GateError('LATEST_BASE_DECISION_IS_NOT_APPROVAL')
        if latest[3] != OWNER_DISPLAY_NAME:
            raise GateError('APPROVAL_ACTOR_NOT_PROJECT_OWNER')
        opened = datetime.fromisoformat(prepared['approval_opened_at'])
        approved = datetime.fromtimestamp(latest[1], TZ)
        if opened.tzinfo is None or approved < opened.astimezone(TZ) or approved > current:
            raise GateError('APPROVAL_MUST_FOLLOW_VERSION_OPENING')
        if any(rev >= latest[0] for rev, _ in asset_events):
            raise GateError('BASE_ASSET_CHANGED_AFTER_APPROVAL')
    download = resolve_owned(root, job['out'], 'evidence/live_approval_audio.mp3')
    download.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=download.parent) as temporary:
        fresh = Path(temporary) / download.name
        downloaded = cli_runner(['base', '+record-download-attachment', '--record-id', rid, '--file-token', attachments[0]['file_token'],
                    '--output', str(fresh.relative_to(root.resolve())), '--overwrite'] + common, root)
        if downloaded.get('ok') is not True or downloaded.get('identity') != 'user' or not fresh.is_file() or sha(fresh.read_bytes()) != prepared['audio']['sha256']:
            raise GateError('LIVE_BASE_DOWNLOADED_AUDIO_HASH_MISMATCH')
        final_result = cli_runner(['base', '+record-get', '--record-id', rid, '--format', 'json'] + common, root)
        final_data = final_result.get('data', {})
        if final_result.get('ok') is not True or final_result.get('identity') != 'user' or final_data.get('rev') != data.get('rev') or final_data.get('record_id_list') != [rid] or final_data.get('data') != data.get('data'):
            raise GateError('BASE_ROW_CHANGED_DURING_APPROVAL_CHECK')
        fresh.replace(download)
    evidence = {'record_read': row_result, 'final_record_read': final_result, 'history_read': history, 'downloaded_audio_sha256': sha(download.read_bytes()),
                'checked_at': current.isoformat(), 'authority_source': 'live_Base_row_and_history+producer_never_approves' if require_approval else 'live_Base_archive_only',
                'identity_limit': 'CLI user identity and displayed operator name do not independently prove a human click; this producer never writes approval state.'}
    dump(job['out'] / ('evidence/live_base_approval_check.json' if require_approval else 'evidence/live_base_archive_check.json'), evidence)
    return {'record_id': rid, 'approved_at': approved.isoformat() if approved else None, 'base_rev': data.get('rev'),
            'authority_source': evidence['authority_source']}


def schedule_identities(root, day, identity=None):
    """Include earlier cuts for this release, even when the daily version changed."""
    identities = [identity] if identity else []
    for path in (root / 'p0' / day).rglob('production_manifest.json'):
        manifest = json.loads(path.read_text())
        if manifest.get('release_date') == day:
            identities.append(manifest)
    editions = {m[k] for m in identities for k in ('edition_id', 'version_label') if m.get(k)}
    stories = {m['story_id'] for m in identities if m.get('story_id')}
    return editions, stories


def schedule_scope(root, day, identity):
    config = publication_config(root)
    special = special_release(config, identity)
    other = config.get('schedule', {}).get('special_releases', {})
    if special:
        editions, stories = {identity['edition_id']}, {identity['story_id']}
    else:
        editions, stories = schedule_identities(root, day, identity)
    excluded_editions = {key for key, value in other.items()
                         if value['release_date'] == day and key != (identity or {}).get('edition_id')}
    excluded_stories = {other[key]['story_id'] for key in excluded_editions} - (stories if special else set())
    return editions - excluded_editions, stories - excluded_stories, {
        'special': special, 'excluded_editions': excluded_editions, 'excluded_stories': excluded_stories}


def remote_episode_id(url):
    if not isinstance(url, str):
        return None
    match = re.fullmatch(r'https://(?:www\.xiaoyuzhoufm\.com/episode/|podcaster\.xiaoyuzhoufm\.com/podcast/'
                         + re.escape(PROGRAM_ID) + r'/episode/)([a-f0-9]{24})(?:/(?:edit|stats))?/?(?:\?[^#]*)?', url)
    return match[1] if match else None


def lookup_schedule(db, day, editions, stories, include_events=True, exact_edition=None,
                    special=None, excluded_editions=(), excluded_stories=()):
    target = release_times(day, special=special)['release_at']
    states = []
    def terminal(value):
        return bool(re.search(r'CANCEL|REVOK|WITHDRAW|REJECT|STOPPED|PAUS|TERMINATED|UNSCHEDULED|UNPUBLISH|REMOVED|SUPERSED|DELET|BLOCKED', value))
    def belongs(edition, story):
        return (edition in editions or story in stories or
                (not special and any(isinstance(x, str) and x.startswith(day + '-') for x in (edition, story))))
    columns = {r[1] for r in db.execute('PRAGMA table_info(publications)')}
    fields = ['edition_id', 'story_id', 'status', 'remote_url', 'account_ref']
    extra = ['target_release_at', 'release_package_sha256', 'native_episode_id']
    excluded_editions, excluded_stories = set(excluded_editions), set(excluded_stories)
    if not special and 'target_release_at' in columns:
        other_slots = db.execute(
            "SELECT edition_id,story_id FROM publications WHERE channel='xiaoyuzhou' AND account_ref=? "
            "AND target_release_at LIKE ? AND target_release_at<>?", (ACCOUNT_REF, day + 'T%', target))
        for edition, story in other_slots:
            excluded_editions.add(edition)
            excluded_stories.add(story)
        editions.difference_update(excluded_editions)
        stories.difference_update(excluded_stories)
    if include_events and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
        for kind, story, raw in db.execute('SELECT event_type,story_id,evidence FROM events ORDER BY event_id'):
            kind = (kind or '').upper()
            if kind.startswith(('DISTRIBUTION_', 'PODCAST_ALERT_')):
                continue
            is_stop = terminal(kind) and any(word in kind for word in ('SCHEDULE', 'PUBLICATION', 'EPISODE', 'SUBMISSION'))
            if not (is_stop or re.search(r'ATTEMPT|SUBMIT|SUBMISSION|PUBLISHED|SCHEDULED|NATIVE_SCHEDULE_VERIFIED|CREATE_ACCEPTED', kind)):
                continue
            try:
                data = json.loads(raw or '')
            except (TypeError, ValueError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            if kind == 'MISSED_SCHEDULING_CUTOFF_NOT_SUBMITTED' and data.get('publication_attempt') == 'NONE':
                continue
            if (data.get('channel') not in (None, 'xiaoyuzhou') or
                    data.get('program_id') not in (None, PROGRAM_ID)):
                continue
            edition = data.get('edition_id') or data.get('version_label') or data.get('version')
            times = [data.get(key) for key in ('release_at', 'target_release_at', 'expected_release_at', 'scheduled_at')]
            if target not in times and (edition in excluded_editions or story in excluded_stories):
                continue
            if not (target in times or (not special and data.get('release_date') == day) or belongs(edition, story)
                    or (not data and any(e in (raw or '') for e in editions))
                    or (not story and not edition and not any(times) and not data.get('release_date'))):
                continue
            if isinstance(story, str) and story:
                stories.add(story)
            if isinstance(edition, str) and edition:
                editions.add(edition)
            url = data.get('creator_url') or data.get('backend_url') or data.get('remote_url')
            eid = data.get('remote_episode_id') or data.get('episode_id') or remote_episode_id(url)
            if not isinstance(eid, str) or not re.fullmatch(r'[a-f0-9]{24}', eid):
                eid = None
            if is_stop:
                state = kind
            elif 'UNKNOWN' in kind or data.get('status') in ('UNKNOWN', 'SUBMISSION_UNKNOWN'):
                state = 'SUBMISSION_UNKNOWN'
            elif 'PUBLISHED' in kind:
                state = 'PUBLISHED'
            elif 'SCHEDULED' in kind or 'NATIVE_SCHEDULE_VERIFIED' in kind:
                state = 'SCHEDULED'
            elif 'SUBMITTED' in kind or kind == 'CREATE_ACCEPTED':
                state = 'SUBMITTED'
            else:
                state = 'ATTEMPTED'
            states.append((state, eid, url, edition, data.get('release_package_sha256'), kind))
    for edition, story, state, url, account, slot, package, native_id in db.execute(
            'SELECT ' + ','.join(fields + [c if c in columns else 'NULL' for c in extra])
            + " FROM publications WHERE channel='xiaoyuzhou'"):
        if account and account.startswith('xiaoyuzhou:podcast:') and account != ACCOUNT_REF:
            continue
        if slot != target and (edition in excluded_editions or story in excluded_stories):
            continue
        if slot != target and not belongs(edition, story):
            continue
        if (state and state.startswith(('BLOCKED_', 'SUPERSEDED_')) and edition != exact_edition
                and slot != target and not any(r[3] == edition for r in states)):
            continue
        states.append((state or 'UNKNOWN', native_id or remote_episode_id(url), url, edition, package, None))
    if not states:
        return None
    ids = {r[1] for r in states if r[1]}
    ranks = {'PUBLISHED': 4, 'SCHEDULED': 3, 'SUBMITTED': 2, 'ATTEMPTED': 1, 'UNKNOWN': 1.5, 'SUBMISSION_UNKNOWN': 1.5}
    state, eid, url, edition, package, event_type = max(states, key=lambda r: (terminal(r[0]), ranks.get(r[0], 0), bool(r[1]), r[5] is None))
    if len(ids) > 1:
        state, eid, url = 'CONFLICTING_REMOTE_IDS', None, None
    else:
        eid = next(iter(ids), None)
        if eid and not url:
            url = 'https://podcaster.xiaoyuzhoufm.com/podcast/' + PROGRAM_ID + '/episode/' + eid + '/stats'
    receipt = {'receipt_verified': False, 'receipt_sha256': None, 'receipt_evidence_sha256': None, 'receipt_observed_at': None}
    if (eid and 'native_receipt_event_id' in columns and
            'native_capture_id' in {r[1] for r in db.execute('PRAGMA table_info(events)')}):
        row = db.execute("""SELECT p.release_package_sha256, p.status, e.evidence, e.native_capture_id FROM publications p
                            JOIN events e ON e.event_id=p.native_receipt_event_id
                            WHERE p.channel='xiaoyuzhou' AND p.account_ref=? AND p.target_release_at=?
                            AND p.native_episode_id=?""", (ACCOUNT_REF, target, eid)).fetchone()
        if row and row[1] == state:
            try:
                saved = json.loads(row[2])
                report, native = saved['receipt_text'], saved['native_readback_text']
                original = json.loads(report)
                capture = json.loads(native)
                if (not isinstance(capture, dict) or not isinstance(report, str) or not isinstance(native, str) or not isinstance(original, dict)
                        or not isinstance(original.get('native_readback'), dict)):
                    raise ValueError('invalid receipt')
                observed = observation_time(capture['captured_at'])
                ref = original['native_readback']
                if (observation_time(original['observed_at']) != observed or capture['capture_id'] != row[3] or
                        ref.get('capture_id') != row[3] or ref.get('source_url') != capture['page_url'] or
                        capture['source_url'] != capture['page_url'] or remote_episode_id(capture['page_url']) != eid):
                    raise ValueError('capture binding changed')
                recorded_at = observed.isoformat()
            except (AttributeError, KeyError, TypeError, ValueError, GateError):
                saved, original, report, native, recorded_at = {}, {}, '', '', None
            if (sha(report.encode()) == saved.get('receipt_sha256') and
                    sha(native.encode()) == saved.get('receipt_evidence_sha256') and
                    original.get('native_readback', {}).get('sha256') == saved.get('receipt_evidence_sha256') and
                    original.get('release_package_sha256') == row[0] and original.get('remote_episode_id') == eid and
                    original.get('status') == state and original.get('release_at') == target):
                package = row[0]
                receipt = {'receipt_verified': True, 'receipt_sha256': saved['receipt_sha256'],
                           'receipt_evidence_sha256': saved['receipt_evidence_sha256'], 'receipt_observed_at': recorded_at}
    return {'status': 'SKIP_ALREADY_PUBLISHED' if state == 'PUBLISHED' else 'VERIFY_EXISTING_PLATFORM_SUBMISSION',
            'publication_status': state, 'remote_episode_id': eid, 'remote_url': url, **receipt,
            'lookup': 'CHECK_ORIGINAL_EPISODE' if eid else 'SEARCH_ORIGINAL_IN_CREATOR_LIST',
            'edition_id': edition, 'release_at': target, 'release_package_sha256': package,
            'existing_event_type': event_type, 'publish_allowed': False, 'verify_remote_only': True, 'charged': False}


def schedule_state(day, root=ROOT, identity=None, include_events=True):
    date.fromisoformat(day)
    editions, stories, scope = schedule_scope(root, day, identity)
    with read_db(root) as db:
        db.execute('BEGIN')
        return lookup_schedule(db, day, editions, stories, include_events, (identity or {}).get('edition_id'), **scope) or {
            'status': 'NO_LOCAL_SUBMISSION_FOUND', 'publish_allowed': False, 'remote_episode_id': None,
            'publication_status': None, 'release_package_sha256': None, 'remote_url': None,
            'receipt_verified': False, 'receipt_sha256': None, 'receipt_evidence_sha256': None, 'receipt_observed_at': None,
            'release_at': release_times(day, special=scope['special'])['release_at'], 'lookup': 'SEARCH_CREATOR_LIST_BEFORE_CREATION', 'charged': False}


def existing_submission(job, root, include_events=False):
    identity = job['job']
    state = schedule_state(identity['release_date'], root, identity, include_events)
    return state if state.get('verify_remote_only') else None


def recheck_scheduling(root, original_config, release_date, current, active_window, one_time_late=False, special=None):
    """Fail closed if controls or the selected slot changed during a live read."""
    config = publication_config(root)
    policy = config.get('publication_policy', {})
    if policy.get('enabled') is not True:
        raise GateError('PUBLICATION_POLICY_PAUSED_OR_INVALID')
    if any(config.get(field) != original_config.get(field) for field in ('review', 'destination', 'voice')):
        raise GateError('PROJECT_BINDINGS_CHANGED_DURING_LIVE_CHECK')
    if policy != original_config.get('publication_policy', {}):
        raise GateError('OWNER_POLICY_CHANGED_DURING_LIVE_CHECK')
    if config.get('schedule', {}) != original_config.get('schedule', {}):
        raise GateError('SCHEDULING_CONFIG_CHANGED_DURING_LIVE_CHECK')
    if not one_time_late and (active_window is None or
            scheduling_window(release_date, current, config, special)['active'] != active_window):
        raise GateError('SCHEDULING_WINDOW_EXPIRED_DURING_LIVE_CHECK')


def publish_check(manifest, root=ROOT, current=None, live_check=False, cli_runner=lark_read,
                  ffprobe=FFPROBE,
                  authorization=None, authorization_sha256=None):
    injected_time = current is not None
    current = (current or now_shanghai()).astimezone(TZ)
    path = resolve_owned(root, root, manifest.resolve())
    identity = json.loads(path.read_text())
    if identity.get('edition_id') and identity.get('story_id'):
        existing = schedule_state(identity['release_date'], root, identity)
        if existing.get('verify_remote_only'):
            return existing
    job = load_job(path, root)
    if not (job['out'] / 'prepared_manifest.json').exists():
        return {'status': 'SKIP_UNAPPROVED', 'publish_allowed': False, 'charged': False, **release_times(job['job']['release_date'])}
    prepared = validate_prepared(job, root, ffprobe)
    config = publication_config(root)
    require_current_voice(job, config)
    policy = config.get('publication_policy', {})
    if policy.get('mode', 'legacy_owner_approval') not in ('legacy_owner_approval', 'archive_after_quality') or policy.get('enabled') is not True:
        raise GateError('PUBLICATION_POLICY_PAUSED_OR_INVALID')
    if (authorization is None) != (authorization_sha256 is None):
        raise GateError('EXPLICIT_AUTHORIZATION_PATH_AND_HASH_REQUIRED_TOGETHER')
    archive_mode = config.get('publication_policy', {}).get('mode', 'legacy_owner_approval') != 'legacy_owner_approval' or authorization is not None
    package, package_sha256, owner_authority = None, None, {'mode': 'legacy_owner_approval'}
    if archive_mode:
        existing = existing_submission(job, root, include_events=True)
        if existing:
            return existing
        package, package_sha256 = release_package(job, prepared, root)
        owner_authority = publication_authority(job, package, package_sha256, root, current, authorization, authorization_sha256)
        if live_check and injected_time and cli_runner is lark_read:
            raise GateError('LIVE_ARCHIVE_AUTHORITY_REQUIRES_REAL_CLOCK')
    special = special_release(config, job['job'])
    window = scheduling_window(job['job']['release_date'], current, config, special)
    release = datetime.fromisoformat(window['release_at'])
    active_window = window['active']
    one_time_late = owner_authority['mode'] == 'one_time_late_publish'
    if not one_time_late and active_window is None:
        return {'status': 'SKIP_MISSED_SCHEDULE_NO_LATE_PUBLICATION' if current >= release else 'SKIP_OUTSIDE_SCHEDULING_WINDOW',
                'publish_allowed': False, 'release_at': release.isoformat(), 'charged': False}
    if not live_check:
        return {'status': 'WAITING_LIVE_ARCHIVE_CHECK' if archive_mode else 'WAITING_LIVE_APPROVAL_CHECK', 'publish_allowed': False, 'charged': False,
                'note': 'Local approval booleans/files never authorize publication. Use --live-check for actual read-only Base row/history/audio verification.'}
    authority = live_base_approval(job, prepared, root, current, cli_runner, require_approval=not archive_mode)
    if authority.get('verify_remote_only'):
        return {'status': 'VERIFY_EXISTING_PLATFORM_SUBMISSION', 'publish_allowed': False, 'verify_remote_only': True,
                'archive_record_id': authority['record_id'], 'publication_status': authority['publication_status'], 'charged': False}
    final_job = load_job(manifest, root)
    if final_job['job'] != job['job']:
        raise GateError('REVIEWED_RELEASE_INPUTS_CHANGED_DURING_LIVE_CHECK')
    final_prepared = validate_prepared(final_job, root, ffprobe)
    existing = existing_submission(final_job, root, include_events=True)
    if existing:
        return existing
    final_time = current if injected_time else now_shanghai()
    require_current_voice(final_job, publication_config(root))
    recheck_scheduling(root, config, job['job']['release_date'], final_time, active_window, one_time_late, special)
    if one_time_late:
        publication_authority(job, package, package_sha256, root, final_time, authorization, authorization_sha256)
    if archive_mode:
        final_authority = publication_authority(job, package, package_sha256, root, final_time, authorization, authorization_sha256)
        if final_authority != owner_authority:
            raise GateError('OWNER_AUTHORITY_CHANGED_DURING_ARCHIVE_CHECK')
        # The exact complete package must remain intact throughout remote reads.
        _, final_package_sha = release_package(final_job, final_prepared, root)
        if final_package_sha != package_sha256:
            raise GateError('RELEASE_PACKAGE_CHANGED_DURING_ARCHIVE_CHECK')
        existing = existing_submission(final_job, root, include_events=True)
        if existing:
            return existing
        latest_time = current if injected_time else now_shanghai()
        if publication_authority(final_job, package, package_sha256, root, latest_time, authorization, authorization_sha256) != owner_authority:
            raise GateError('OWNER_AUTHORITY_CHANGED_DURING_ARCHIVE_CHECK')
        recheck_scheduling(root, config, job['job']['release_date'],
                           current if injected_time else now_shanghai(), active_window, one_time_late, special)
        return {'status': 'AUTHORIZED_ONE_TIME_LATE_PUBLICATION' if one_time_late else 'QUALITY_PASSED_READY_FOR_PLATFORM_SCHEDULING',
                'publish_allowed': True, 'release_at': release.isoformat(), 'set_platform_schedule': not one_time_late,
                'publish_immediately': one_time_late, 'target_program_id': PROGRAM_ID, 'target_program_title': PROGRAM_TITLE,
                'archive_record_id': authority['record_id'], 'authority_source': owner_authority['source'],
                'authorization_sha256': owner_authority['authorization_sha256'], 'owner_episode_approved': False,
                'release_package_sha256': package_sha256, 'audio_sha256': prepared['audio']['sha256'],
                'scheduling_window': None if one_time_late else active_window, 'charged': False}
    return {'status': 'APPROVED_READY_FOR_PLATFORM_SCHEDULING', 'publish_allowed': True, 'release_at': release.isoformat(),
            'set_platform_schedule': True, 'target_program_id': PROGRAM_ID, 'target_program_title': PROGRAM_TITLE,
            'approval_record_id': authority['record_id'], 'authority_source': authority['authority_source'],
            'audio_sha256': prepared['audio']['sha256'], 'charged': False,
            'note': 'Gate only. Agent rechecks remote episodes, records ATTEMPTED, submits native07:00 scheduling once, then verifies schedule and public receipt. Never silently publish late.'}


def schedule_schema(db):
    """Migrate the original ledger only inside a successful write transaction."""
    cols = {row[1] for row in db.execute('PRAGMA table_info(publications)')}
    for column, kind in (('target_release_at', 'TEXT'), ('release_package_sha256', 'TEXT'),
                         ('native_episode_id', 'TEXT'), ('native_receipt_event_id', 'INTEGER')):
        if column not in cols:
            db.execute(f'ALTER TABLE publications ADD COLUMN {column} {kind}')
    db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS publications_native_slot
                  ON publications(channel,account_ref,target_release_at) WHERE target_release_at IS NOT NULL''')
    db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS publications_native_episode
                  ON publications(channel,account_ref,native_episode_id) WHERE native_episode_id IS NOT NULL''')
    # Production already has this table. Old ledgers may predate the event log.
    db.execute('''CREATE TABLE IF NOT EXISTS events(event_id INTEGER PRIMARY KEY,event_type TEXT,
                  story_id TEXT,evidence TEXT,created_at TEXT)''')


    if 'native_capture_id' not in {r[1] for r in db.execute('PRAGMA table_info(events)')}:
        db.execute('ALTER TABLE events ADD COLUMN native_capture_id TEXT')
    db.execute('CREATE UNIQUE INDEX IF NOT EXISTS events_native_capture ON events(native_capture_id) WHERE native_capture_id IS NOT NULL')


def ledger_event(db, kind, story, evidence, stamp, capture_id):
    if db.execute('SELECT 1 FROM events WHERE native_capture_id=?', (capture_id,)).fetchone():
        raise GateError('NATIVE_CAPTURE_ALREADY_RECORDED')
    return db.execute('INSERT INTO events(event_type,story_id,evidence,created_at,native_capture_id) VALUES(?,?,?,?,?)',
                      (kind, story, json.dumps(evidence, ensure_ascii=False), stamp, capture_id)).lastrowid


def evidence_text(directory, path):
    path = (directory / path).resolve()
    if not path.is_relative_to(directory.resolve()) or not path.is_file():
        raise GateError('EDITION_EVIDENCE_FILE_REQUIRED')
    return path.read_bytes().decode('utf-8')


def observation_time(value):
    try:
        if isinstance(value, str) and value.endswith('Z'):
            value = value[:-1] + '+00:00'
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise GateError('TIMESTAMP_WITH_TIMEZONE_REQUIRED') from None
    if parsed.tzinfo is None:
        raise GateError('TIMESTAMP_WITH_TIMEZONE_REQUIRED')
    return parsed.astimezone(TZ)


def schedule_observation(job, report_path, package_sha, target, current):
    directory = job['out'] / 'evidence'
    path = Path(report_path)
    if not path.is_absolute() and path.exists():
        path = path.resolve()
    report_text = evidence_text(directory, path)
    report = json.loads(report_text)
    if (report.get('edition_id') != job['job']['edition_id'] or report.get('program_id') != PROGRAM_ID or
            report.get('release_package_sha256') != package_sha or report.get('release_at') != target):
        raise GateError('NATIVE_OBSERVATION_PACKAGE_OR_SLOT_MISMATCH')
    observed = observation_time(report.get('observed_at'))
    if observed > current:
        raise GateError('NATIVE_OBSERVATION_FROM_FUTURE')
    ref = report.get('native_readback') or {}
    raw = evidence_text(directory, ref['path'])
    if sha(raw.encode()) != ref.get('sha256'):
        raise GateError('NATIVE_READBACK_HASH_MISMATCH')
    native = json.loads(raw)
    capture_id = native.get('capture_id')
    if (not isinstance(capture_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{7,127}', capture_id)
            or capture_id != ref.get('capture_id') or observation_time(native.get('captured_at')) != observed or
            not isinstance(native.get('source_url'), str) or native['source_url'] != ref.get('source_url') or
            native['source_url'] != (native.get('page_url') or native.get('form_url'))):
        raise GateError('NATIVE_CAPTURE_TIME_ID_OR_SOURCE_MISMATCH')
    return report, observed, native, {
        'receipt_text': report_text, 'receipt_sha256': sha(report_text.encode()),
        'native_readback_text': raw, 'receipt_evidence_sha256': sha(raw.encode())}


def check_native_preflight(job, report, captured, target, root=ROOT):
    """Validate the final observed creator list and form before reserving a click."""
    base = 'https://podcaster.xiaoyuzhoufm.com/podcast/' + PROGRAM_ID + '/episode'
    if (captured.get('list_url') not in (base, base + '?keyword=&tab=all', base + '?tab=all&keyword=') or
            captured.get('list_complete') is not True or
            type(captured.get('episodes')) is not list or
            captured.get('form_url') != base + '/create' or captured.get('form_title') != job['metadata']['title'] or
            captured.get('selected_release_at') != target or captured.get('create_clicked') is not False):
        raise GateError('FRESH_CREATOR_LIST_AND_EXACT_NATIVE_FORM_REQUIRED')
    special = special_release(publication_config(root), job['job'])
    if special:
        regular = schedule_state(target[:10], root)
        if (regular.get('remote_episode_id') != special['regular_episode_id'] or
                not (regular.get('publication_status') == 'PUBLISHED' or
                     regular.get('publication_status') == 'SCHEDULED' and regular.get('receipt_verified'))):
            raise GateError('SPECIAL_REGULAR_SLOT_RECEIPT_REQUIRED')
    seen = set()
    for episode in captured['episodes']:
        if (not isinstance(episode, dict) or not remote_episode_id(episode.get('url')) or
                not isinstance(episode.get('title'), str) or not episode['title'].strip()):
            raise GateError('INCOMPLETE_CREATOR_LIST')
        try:
            release_day = date.fromisoformat(episode['release_date'])
        except (TypeError, KeyError, ValueError):
            raise GateError('REMOTE_EPISODE_DATE_REQUIRES_ORIGINAL_LOOKUP') from None
        eid = remote_episode_id(episode['url'])
        if eid in seen:
            raise GateError('DUPLICATE_CREATOR_EPISODE_ID')
        seen.add(eid)
        regular = special and eid == special['regular_episode_id']
        if episode['title'].strip() == job['metadata']['title'] or (release_day.isoformat() == target[:10] and not regular):
            raise GateError('EXISTING_REMOTE_CANDIDATE_VERIFY_ORIGINAL_ONLY')
    if not seen or type(captured.get('list_total')) is not int or len(seen) != captured['list_total']:
        raise GateError('CREATOR_LIST_TOTAL_MISMATCH')
    if captured.get('agreement') == 'NOT_PRESENT':
        if any(captured.get(key) is not None for key in
               ('agreement_checked', 'agreement_url', 'agreement_article_sha256')):
            raise GateError('CONTRADICTORY_AGREEMENT_OBSERVATION')
        return
    if (captured.get('agreement_checked') is not True or
            captured.get('agreement_url') != 'https://post.xiaoyuzhoufm.com/podcaster/' or
            not re.fullmatch(r'[a-f0-9]{64}', str(captured.get('agreement_article_sha256') or ''))):
        raise GateError('AGREEMENT_CHANGED_OR_NOT_CHECKED')
    use_standing = captured.get('agreement') == 'OWNER_STANDING_SAME_TERMS'
    if not use_standing:
        if captured.get('agreement') != 'CONFIRMED_AT_ACTION':
            raise GateError('CURRENT_AGREEMENT_CONFIRMATION_REQUIRED')
        ref = report.get('agreement_confirmation') or {}
        if not isinstance(ref.get('path'), str):
            raise GateError('CURRENT_AGREEMENT_CONFIRMATION_REQUIRED')
        raw = evidence_text(job['out'] / 'evidence', ref['path'])
        proof = json.loads(raw)
        if (sha(raw.encode()) != ref.get('sha256') or proof.get('source') != 'owner_chat' or
                proof.get('decision') != 'CONFIRM_CURRENT_AGREEMENT' or not str(proof.get('quote') or '').strip() or
                any(proof.get(k) != report[k] for k in ('edition_id', 'release_package_sha256', 'release_at', 'program_id')) or
                any(proof.get(k) != captured[k] for k in ('agreement_url', 'agreement_article_sha256'))):
            raise GateError('CURRENT_AGREEMENT_CONFIRMATION_REQUIRED')
        scope = proof.get('scope')
        if scope not in ('this_episode', 'routine_native_scheduled_episodes'):
            raise GateError('CURRENT_AGREEMENT_CONFIRMATION_SCOPE_REQUIRED')
        use_standing = scope == 'routine_native_scheduled_episodes'
    if use_standing:
        policy = publication_config(root).get('publication_policy', {})
        grant_path = resolve_owned(root, root, policy.get('creator_agreement_file', ''))
        try:
            raw_grant = grant_path.read_bytes()
            grant = json.loads(raw_grant)
        except (ValueError, OSError) as error:
            raise GateError('CREATOR_AGREEMENT_AUTHORIZATION_UNAVAILABLE') from error
        if (grant.get('active') is not True or grant.get('source') != 'owner_chat' or
                grant.get('program_id') != PROGRAM_ID or grant.get('scope') != 'routine_native_scheduled_episodes' or
                sha(raw_grant) != policy.get('creator_agreement_file_sha256') or
                not isinstance(grant.get('quote'), str) or not grant['quote'].strip() or
                captured.get('agreement_checked') is not True or
                captured.get('agreement_url') != grant.get('url') or
                captured.get('agreement_url') != 'https://post.xiaoyuzhoufm.com/podcaster/' or
                not re.fullmatch(r'[a-f0-9]{64}', str(grant.get('sha256') or '')) or
                captured.get('agreement_article_sha256') != grant.get('sha256') or
                grant.get('sha256') != policy.get('creator_agreement_article_sha256')):
            raise GateError('AGREEMENT_CHANGED_OR_STANDING_AUTHORIZATION_INACTIVE')


def reserve_schedule(manifest, preflight, root=ROOT, current=None, cli_runner=lark_read, ffprobe=FFPROBE):
    before = publication_config(root)
    gate = publish_check(manifest, root, current=current, live_check=True, cli_runner=cli_runner, ffprobe=ffprobe)
    if not gate.get('publish_allowed'):
        return gate
    if not gate.get('set_platform_schedule') or gate.get('publish_immediately'):
        raise GateError('ONLY_NATIVE_0700_SCHEDULING_ALLOWED')
    with sqlite3.connect((root / 'publication_ledger.sqlite3').resolve().as_uri() + '?mode=rw', uri=True) as db:
        db.execute('BEGIN IMMEDIATE')
        job = load_job(manifest, root)
        identity = job['job']
        day = identity['release_date']
        editions, stories, scope = schedule_scope(root, day, identity)
        found = lookup_schedule(db, day, editions, stories, exact_edition=identity['edition_id'], **scope)
        if found:
            return found
        prepared = validate_prepared(job, root, ffprobe)
        package, fingerprint = release_package(job, prepared, root)
        target = release_times(day, special=scope['special'])['release_at']
        stamp = current or now_shanghai()
        if (gate.get('release_package_sha256') != fingerprint or
                gate.get('audio_sha256') != prepared['audio']['sha256'] or gate['release_at'] != target):
            raise GateError('RELEASE_PACKAGE_CHANGED_OR_UNBOUND_AT_RESERVATION')
        report, observed, captured, copy = schedule_observation(job, preflight, fingerprint, target, stamp)
        authority = publication_authority(job, package, fingerprint, root, stamp)
        if authority.get('authorization_sha256') != gate.get('authorization_sha256'):
            raise GateError('OWNER_AUTHORITY_CHANGED_DURING_ARCHIVE_CHECK')
        stamp = current or now_shanghai()
        window = gate['scheduling_window']
        recheck_scheduling(root, before, day, stamp, window, special=scope['special'])
        if (observed < observation_time(window['starts_at']) or stamp - observed > timedelta(minutes=5)):
            raise GateError('REFRESH_CREATOR_LIST_AND_FORM_BEFORE_RESERVATION')
        check_native_preflight(job, report, captured, target, root)
        schedule_schema(db)
        db.execute("""INSERT INTO publications(story_id,edition_id,channel,account_ref,asset_sha256,status,
                      approval_ref,updated_at,target_release_at,release_package_sha256)
                      VALUES(?,?,'xiaoyuzhou',?,?,'ATTEMPTED',?,?,?,?)""",
                   (identity['story_id'], identity['edition_id'], ACCOUNT_REF, package['audio_sha256'],
                    gate['archive_record_id'], stamp.isoformat(), target, fingerprint))
        ledger_event(db, 'PUBLICATION_ATTEMPTED', identity['story_id'], {
            'edition_id': identity['edition_id'], 'target_release_at': target, 'program_id': PROGRAM_ID,
            'release_package_sha256': fingerprint, 'audio_sha256': package['audio_sha256'],
            'base_record_id': gate['archive_record_id'], 'preflight': copy}, stamp.isoformat(), captured['capture_id'])
    return {'status': 'RESERVED_FOR_ONE_NATIVE_SUBMIT', 'release_at': target,
            'release_package_sha256': fingerprint, 'edition_id': identity['edition_id'], 'publish_allowed': True,
            'set_platform_schedule': True, 'publish_immediately': False, 'publishes': False, 'charged': False}


def record_schedule(manifest, receipt, root=ROOT, current=None, ffprobe=FFPROBE):
    job = load_job(manifest, root)
    identity = job['job']
    day = identity['release_date']
    editions, stories, scope = schedule_scope(root, day, identity)
    target = release_times(day, special=scope['special'])['release_at']
    with sqlite3.connect((root / 'publication_ledger.sqlite3').resolve().as_uri() + '?mode=rw', uri=True) as db:
        db.execute('BEGIN IMMEDIATE')
        previous = lookup_schedule(db, day, editions, stories, exact_edition=identity['edition_id'], **scope)
        if not previous or previous['publication_status'] not in ('ATTEMPTED', 'UNKNOWN', 'SUBMISSION_UNKNOWN', 'SUBMITTED', 'SCHEDULED'):
            raise GateError('EXISTING_UNIQUE_ATTEMPT_REQUIRED')
        prepared = validate_prepared(job, root, ffprobe)
        package, fingerprint = release_package(job, prepared, root)
        stamp = current or now_shanghai()
        report, observed, native, copy = schedule_observation(job, receipt, fingerprint, target, stamp)
        eid = report.get('remote_episode_id')
        url = native.get('page_url')
        status = report.get('status')
        if (status not in ('SUBMITTED', 'SCHEDULED') or not eid or remote_episode_id(url) != eid or
                not url.startswith('https://podcaster.xiaoyuzhoufm.com/') or
                native.get('episode_title') != package['title'] or native.get('readback_kind') != 'REOPENED_EXISTING_EPISODE' or
                native.get('remote_episode_id') != eid or previous.get('remote_episode_id') not in (None, eid)):
            raise GateError('ORIGINAL_REMOTE_EPISODE_IDENTITY_REQUIRED')
        if status == 'SCHEDULED' and (not urlsplit(url).path.endswith('/edit') or native.get('saved_schedule_at') != target or
                native.get('schedule_persisted') is not True or native.get('unsaved_changes') is not False):
            raise GateError('SAVED_NATIVE_EXACT_0700_READBACK_REQUIRED')
        if previous.get('edition_id') not in (None, identity['edition_id']) or previous.get('release_package_sha256') not in (None, fingerprint):
            raise GateError('ORIGINAL_BOUND_EDITION_AND_PACKAGE_REQUIRED')
        for prior_edition, prior_url in db.execute(
                "SELECT edition_id,remote_url FROM publications WHERE channel='xiaoyuzhou' AND remote_url IS NOT NULL"):
            if prior_edition != identity['edition_id'] and remote_episode_id(prior_url) == eid:
                raise GateError('REMOTE_EPISODE_BELONGS_TO_DIFFERENT_EDITION')
        schedule_schema(db)
        rows = db.execute("""SELECT rowid,status,updated_at,target_release_at,release_package_sha256,asset_sha256
                             FROM publications WHERE channel='xiaoyuzhou' AND account_ref=?
                             AND (target_release_at=? OR edition_id=?)""", (ACCOUNT_REF, target, identity['edition_id'])).fetchall()
        if len(rows) > 1:
            raise GateError('AMBIGUOUS_ORIGINAL_PUBLICATION')
        # Legacy attempts may live only in events. Require their original package
        # hash before attaching remote evidence, even if the title is unchanged.
        matches = []
        for event_type, raw, created in db.execute('SELECT event_type,evidence,created_at FROM events WHERE story_id=?', (identity['story_id'],)):
            if (('ATTEMPT' not in event_type.upper() and event_type != 'PUBLICATION_SCHEDULED_AUDIO_REPLACEMENT')
                    or event_type.upper().startswith(('PODCAST_ALERT_', 'DISTRIBUTION_'))):
                continue
            try:
                attempt = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if (isinstance(attempt, dict) and attempt.get('release_package_sha256') == fingerprint and
                    attempt.get('edition_id', identity['edition_id']) == identity['edition_id']):
                matches.append(observation_time(created))
        if len(matches) != 1 or observed < matches[0]:
            raise GateError('ORIGINAL_PACKAGE_BOUND_ATTEMPT_AND_LATER_OBSERVATION_REQUIRED')
        if rows:
            rowid, prior, _, slot, binding, audio = rows[0]
            if prior not in ('ATTEMPTED', 'UNKNOWN', 'SUBMISSION_UNKNOWN', 'SUBMITTED', 'SCHEDULED'):
                raise GateError('ORIGINAL_PUBLICATION_STATE_FORBIDS_RECEIPT_UPDATE')
            if slot not in (None, target) or binding not in (None, fingerprint) or audio != package['audio_sha256']:
                raise GateError('ORIGINAL_BOUND_EDITION_AND_PACKAGE_REQUIRED')
            if prior == 'SCHEDULED' and status == 'SUBMITTED':
                raise GateError('CANNOT_DOWNGRADE_SAVED_SCHEDULE')
            if previous.get('receipt_verified'):
                if previous['receipt_sha256'] == copy['receipt_sha256']:
                    return previous
                if observed <= observation_time(previous['receipt_observed_at']):
                    raise GateError('NEW_REMOTE_READBACK_MUST_FOLLOW_LAST_OBSERVATION')
        else:
            rowid = db.execute("""INSERT INTO publications(story_id,edition_id,channel,account_ref,asset_sha256,status,approval_ref)
                                  VALUES(?,?,'xiaoyuzhou',?,?,'ATTEMPTED',?)""",
                               (identity['story_id'], identity['edition_id'], ACCOUNT_REF, package['audio_sha256'],
                                package['base']['record_id'])).lastrowid
        event = ledger_event(db, 'PUBLICATION_' + status, identity['story_id'], {
            'edition_id': identity['edition_id'], 'target_release_at': target, 'program_id': PROGRAM_ID,
            'release_package_sha256': fingerprint, 'remote_episode_id': eid, 'creator_url': url, **copy}, stamp.isoformat(), native['capture_id'])
        db.execute("""UPDATE publications SET status=?,target_release_at=?,release_package_sha256=?,native_episode_id=?,
                      remote_url=?,native_receipt_event_id=?,updated_at=? WHERE rowid=?""",
                   (status, target, fingerprint, eid, url, event, stamp.isoformat(), rowid))
    return schedule_state(day, root, identity)


def replacement_base_readback(job, prepared, package, receipt_path):
    directory = job['out'] / 'evidence'
    raw = evidence_text(directory, receipt_path)
    evidence = json.loads(raw)
    first = evidence.get('record_read') or {}
    result = evidence.get('final_record_read') or {}
    download = evidence.get('download_result') or {}
    data = result.get('data', {})
    rid = package['base']['record_id']
    if (result.get('ok') is not True or result.get('identity') != 'user'
            or first.get('ok') is not True or first.get('identity') != 'user' or not data.get('rev')
            or any(first.get('data', {}).get(key) != data.get(key) for key in ('record_id_list', 'rev', 'fields', 'data'))
            or data.get('has_more') or data.get('record_id_list') != [rid] or len(data.get('data', [])) != 1):
        raise GateError('REPLACEMENT_BASE_READBACK_REQUIRED')
    row = dict(zip(data['fields'], data['data'][0]))
    attachments = row.get('完整音频')
    duration = row.get('时长（秒）')
    if (row.get('版本') != package['version_label'] or row.get('选题') != package['title']
            or row.get('发布简介') != package['description'] or row.get('口播正文', '').strip() != job['plain']
            or row.get('语速') != 1 or type(duration) not in (int, float) or not math.isfinite(duration)
            or abs(duration - prepared['audio']['actual_duration_seconds']) > .3
            or not isinstance(attachments, list) or len(attachments) != 1 or not attachments[0].get('file_token')
            or attachments[0].get('size') != prepared['audio']['bytes']
            or any(owner_control_stops(row.get(key)) for key in ('审核状态', '发布控制', '发布进展'))):
        raise GateError('REPLACEMENT_BASE_CONTENT_MISMATCH')
    downloaded = directory / 'live_approval_audio.mp3'
    downloaded_items = download.get('data', {}).get('downloaded', [])
    if (download.get('ok') is not True or download.get('identity') != 'user' or len(downloaded_items) != 1
            or downloaded_items[0].get('record_id') != rid
            or downloaded_items[0].get('file_token') != attachments[0]['file_token']
            or downloaded_items[0].get('size_bytes', downloaded_items[0].get('size')) != prepared['audio']['bytes']
            or not isinstance(downloaded_items[0].get('saved_path'), str)
            or Path(downloaded_items[0]['saved_path']).resolve() != downloaded.resolve()
            or attachments[0]['file_token'] != evidence.get('download_file_token')
            or evidence.get('downloaded_audio_sha256') != package['audio_sha256']
            or not downloaded.is_file() or sha(downloaded.read_bytes()) != package['audio_sha256']):
        raise GateError('REPLACEMENT_BASE_AUDIO_HASH_MISMATCH')
    return sha(raw.encode())


def replacement_native(job, prepared, package, native, remote_id, target):
    url = 'https://podcaster.xiaoyuzhoufm.com/podcast/' + PROGRAM_ID + '/episode/' + remote_id + '/edit'
    if (native.get('remote_episode_id') != remote_id or native.get('page_url', '').split('?')[0] != url
            or native.get('episode_title') != package['title'] or native.get('saved_schedule_at') != target
            or native.get('readback_kind') != 'REOPENED_EXISTING_EPISODE'
            or native.get('unsaved_changes') is not False or native.get('schedule_persisted') is not True):
        raise GateError('REOPENED_SAME_EPISODE_AND_SAVED_SLOT_REQUIRED')
    digest = native.get('saved_audio_sha256')
    if digest is not None:
        if digest != package['audio_sha256']:
            raise GateError('REOPENED_REPLACEMENT_AUDIO_HASH_MISMATCH')
        return {'audio_identity_method': 'reopened_remote_hash'}
    filename = 'podcast-' + package['audio_sha256'] + '.mp3'
    seconds = native.get('saved_audio_duration_seconds')
    actual = prepared['audio']['actual_duration_seconds']
    if (type(seconds) not in (int, float) or not math.isfinite(seconds) or abs(seconds - actual) > 1
            or not (job['out'] / filename).is_file() or sha((job['out'] / filename).read_bytes()) != package['audio_sha256']):
        raise GateError('REOPENED_REPLACEMENT_AUDIO_IDENTITY_REQUIRED')
    if native.get('saved_audio_filename') == filename:
        return {'audio_identity_method': 'reopened_unique_filename_and_duration'}
    ref = native.get('upload_readback') or {}
    if not isinstance(ref.get('path'), str):
        raise GateError('SEPARATE_ORIGINAL_EPISODE_UPLOAD_CAPTURE_REQUIRED')
    raw = evidence_text(job['out'] / 'evidence', ref['path'])
    upload = json.loads(raw)
    uploaded_seconds = upload.get('uploaded_audio_duration_seconds')
    captured = observation_time(upload.get('captured_at'))
    if (sha(raw.encode()) != ref.get('sha256') or not isinstance(ref.get('capture_id'), str)
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{7,127}', ref['capture_id'])
            or upload.get('capture_id') != ref['capture_id'] or ref['capture_id'] == native['capture_id']
            or upload.get('remote_episode_id') != remote_id or upload.get('source_url') != upload.get('page_url')
            or upload.get('page_url', '').split('?')[0] != url or upload.get('uploaded_audio_filename') != filename
            or type(uploaded_seconds) not in (int, float) or not math.isfinite(uploaded_seconds)
            or abs(uploaded_seconds - actual) > 1 or captured >= observation_time(native['captured_at'])):
        raise GateError('SAME_EPISODE_HASH_NAMED_UPLOAD_BEFORE_REOPEN_REQUIRED')
    return {'audio_identity_method': 'observed_upload_and_distinct_reopened_duration', 'upload_readback_text': raw,
            'upload_readback_sha256': ref['sha256'], 'upload_observed_at': captured.isoformat()}


def retain_dated_receipts(original, revision, apply=False):
    """Keep prior timed captures and screenshots accessible via their existing daily links."""
    for item in (original / 'evidence').iterdir():
        if not re.fullmatch(r'[0-9]{4}[-_].+', item.name) or not item.is_file() or item.is_symlink():
            continue
        destination = revision / 'evidence' / item.name
        if destination.exists():
            if not destination.is_file() or sha(destination.read_bytes()) != sha(item.read_bytes()):
                raise GateError('HISTORICAL_RECEIPT_FILENAME_CONFLICT')
            continue
        if not apply:
            continue
        # Publishing the copy with link() prevents a partial or overwritten receipt on retry.
        with tempfile.NamedTemporaryFile(dir=destination.parent) as temporary:
            temporary.write(item.read_bytes())
            temporary.flush()
            try:
                os.link(temporary.name, destination)
            except FileExistsError:
                if not destination.is_file() or sha(destination.read_bytes()) != sha(item.read_bytes()):
                    raise GateError('HISTORICAL_RECEIPT_FILENAME_CONFLICT')


def activate_revision(daily, directory, backup):
    """Swap a directory and a sibling link without removing the old directory at any point."""
    if daily.is_symlink() and daily.resolve() == directory:
        if not backup.is_dir() or backup.is_symlink():
            raise GateError('ARCHIVED_ORIGINAL_DAILY_REQUIRED')
        return
    if daily.is_symlink() or not daily.is_dir():
        raise GateError('ORIGINAL_DEFAULT_DIRECTORY_REQUIRED')
    if not os.path.lexists(backup):
        backup.symlink_to(directory.name, target_is_directory=True)
    if not backup.is_symlink() or backup.resolve() != directory:
        raise GateError('ARCHIVE_DESTINATION_IN_USE')
    libc = ctypes.CDLL(None, use_errno=True)
    if hasattr(libc, 'renamex_np'):
        code = libc.renamex_np(os.fsencode(daily), os.fsencode(backup), 2)  # macOS RENAME_SWAP
    elif hasattr(libc, 'renameat2'):
        code = libc.renameat2(-100, os.fsencode(daily), -100, os.fsencode(backup), 2)  # Linux RENAME_EXCHANGE
    else:
        raise GateError('ATOMIC_DIRECTORY_EXCHANGE_UNAVAILABLE')
    if code:
        raise OSError(ctypes.get_errno(), 'atomic daily directory exchange failed')


def adopt_scheduled(manifest, receipt, base_readback, remote_id, root=ROOT, current=None, ffprobe=FFPROBE, apply=False):
    """Record a saved replacement locally, then activate its directory. Repeating finishes an interrupted activation."""
    job = load_job(manifest, root)
    prepared = validate_prepared(job, root, ffprobe)
    package, fingerprint = release_package(job, prepared, root)
    base_hash = replacement_base_readback(job, prepared, package, base_readback)
    day = package['release_date']
    target = release_times(day)['release_at']
    stamp = current or now_shanghai()
    report, observed, native, evidence = schedule_observation(job, receipt, fingerprint, target, stamp)
    prior_hash = report.get('replaces_release_package_sha256')
    if (not isinstance(prior_hash, str) or not re.fullmatch('[a-f0-9]{64}', prior_hash)
            or prior_hash == fingerprint or report.get('remote_episode_id') != remote_id
            or report.get('status') != 'SCHEDULED' or observed >= observation_time(target)):
        raise GateError('SAME_ID_SCHEDULED_REPLACEMENT_RECEIPT_REQUIRED')
    audio_identity = replacement_native(job, prepared, package, native, remote_id, target)
    daily = default_manifest(root, day).parent
    backup = daily.with_name('original-daily-' + prior_hash)
    uri = (root / 'publication_ledger.sqlite3').resolve().as_uri()
    with sqlite3.connect(uri + ('?mode=rw' if apply else '?mode=ro'), uri=True) as db:
        db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        active = daily.is_symlink() and daily.resolve() == job['out']
        original_manifest = backup / manifest.name if active else None
        state, original, audio, record = scheduled_revision(job, root, remote_id, db, original_manifest)
        if record != package['base']['record_id']:
            raise GateError('SAME_ARCHIVE_RECORD_REQUIRED')
        recorded = db.execute('SELECT event_type,evidence FROM events WHERE native_capture_id=?',
                              (native['capture_id'],)).fetchone()
        if recorded:
            old = json.loads(recorded[1])
            if (recorded[0] != 'PUBLICATION_SCHEDULED_AUDIO_REPLACEMENT' or old.get('receipt_sha256') != evidence['receipt_sha256']
                    or old.get('base_readback_sha256') != base_hash or old.get('release_package_sha256') != fingerprint
                    or old.get('original_bundle_sha256') != original['bundle_sha256']
                    or state['release_package_sha256'] != fingerprint or audio != package['audio_sha256']):
                raise GateError('REPLACEMENT_CAPTURE_OR_CURRENT_BINDING_CHANGED')
        else:
            if stamp >= observation_time(target):
                raise GateError('SCHEDULED_REPLACEMENT_REQUIRES_PRE_RELEASE_ACTIVATION')
            if active or daily.is_symlink() or state['release_package_sha256'] != prior_hash or audio == package['audio_sha256']:
                raise GateError('ORIGINAL_BOUND_PACKAGE_AND_CHANGED_AUDIO_REQUIRED')
            old_prepared = validate_prepared(original, root, ffprobe)
            old_package, original_hash = release_package(original, old_prepared, root)
            if (original_hash != prior_hash or old_package['audio_sha256'] != audio
                    or old_package['cover'] != package['cover'] or old_package['base'] != package['base']
                    or observed <= observation_time(state['receipt_observed_at'])):
                raise GateError('MATCHING_ORIGINAL_PACKAGE_AND_LATER_READBACK_REQUIRED')
            if audio_identity.get('upload_observed_at') and (
                    observation_time(audio_identity['upload_observed_at']) <= observation_time(state['receipt_observed_at'])
                    or abs(native['saved_audio_duration_seconds'] - old_prepared['audio']['actual_duration_seconds']) <= 2):
                raise GateError('DISTINCT_NEW_DURATION_AND_LATER_UPLOAD_REQUIRED')
            if os.path.lexists(backup):
                raise GateError('ARCHIVE_DESTINATION_IN_USE')
            retain_dated_receipts(daily, job['out'], apply)
            if apply:
                snapshot = {str(path.relative_to(daily)): sha(path.read_bytes())
                            for path in daily.rglob('*') if path.is_file()}
                old = {'original_directory': str(daily), 'archive_directory': str(backup),
                       'original_release_package': old_package, 'original_file_sha256': snapshot}
                event = ledger_event(db, 'PUBLICATION_SCHEDULED_AUDIO_REPLACEMENT', package['story_id'], {
                    'edition_id': package['edition_id'], 'program_id': PROGRAM_ID, 'target_release_at': target,
                    'remote_episode_id': remote_id, 'creator_url': native['page_url'], 'release_package_sha256': fingerprint,
                    'original_bundle_sha256': original['bundle_sha256'], 'original_release_package_sha256': prior_hash,
                    'original_audio_sha256': audio, 'audio_sha256': package['audio_sha256'],
                    'base_readback_sha256': base_hash, **old, **audio_identity, **evidence}, stamp.isoformat(), native['capture_id'])
                cursor = db.execute("""UPDATE publications SET release_package_sha256=?,asset_sha256=?,remote_url=?,
                                    native_receipt_event_id=?,updated_at=? WHERE channel='xiaoyuzhou' AND account_ref=?
                                    AND native_episode_id=? AND edition_id=? AND status='SCHEDULED' AND release_package_sha256=?""",
                                    (fingerprint, package['audio_sha256'], native['page_url'], event, stamp.isoformat(),
                                     ACCOUNT_REF, remote_id, package['edition_id'], prior_hash))
                if cursor.rowcount != 1:
                    raise GateError('ORIGINAL_SCHEDULE_ROW_CHANGED')
        if apply:
            # Commit evidence before changing the default; the same receipt permits crash recovery.
            db.commit()
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("""SELECT status,release_package_sha256 FROM publications WHERE channel='xiaoyuzhou'
                             AND account_ref=? AND native_episode_id=? AND edition_id=?""",
                             (ACCOUNT_REF, remote_id, package['edition_id'])).fetchall()
            if row != [('SCHEDULED', fingerprint)]:
                raise GateError('SCHEDULE_CHANGED_BEFORE_DEFAULT_ACTIVATION')
            if not daily.is_symlink():
                retain_dated_receipts(daily, job['out'], apply=True)
            activate_revision(daily, job['out'], backup)
            if (old.get('archive_directory') != str(backup) or old.get('original_directory') != str(daily)
                    or sha(json.dumps(old['original_release_package'], ensure_ascii=False, sort_keys=True).encode()) != prior_hash
                    or any(not (backup / name).is_file() or sha((backup / name).read_bytes()) != digest
                           for name, digest in old['original_file_sha256'].items())):
                raise GateError('ORIGINAL_ARCHIVE_VERIFY_FAILED')
    return {'status': 'SCHEDULED_REPLACEMENT_ADOPTED' if apply else 'REPLACEMENT_ADOPTION_VALIDATED',
            'edition_id': package['edition_id'], 'remote_episode_id': remote_id, 'release_package_sha256': fingerprint,
            'audio_sha256': package['audio_sha256'], 'audio_identity_method': audio_identity['audio_identity_method'],
            'default_directory': str(daily), 'original_archive': str(backup),
            'publishes': False, 'charged': False}


def stage(directory, story_id, edition_id, release_date, writer, root=ROOT):
    directory = directory.resolve()
    if not directory.is_relative_to(root.resolve()):
        raise GateError('MANIFEST_OUTSIDE_PROJECT')
    manifest = directory / 'production_manifest.json'
    if manifest.exists():
        raise GateError('EXISTING_EDITION_MANIFEST_USE_NEW_VERSION')
    names = {'script': 'podcast_script.txt', 'tts_input': 'tts_input.txt', 'metadata': 'episode_metadata.json',
             'voice_profile': 'voice_direction.json', 'facts': 'facts.md'}
    hashes = {name: sha((directory / filename).read_bytes()) for name, filename in names.items()}
    value = {'schema_version': 1, 'story_id': story_id, 'edition_id': edition_id, 'release_date': release_date,
             'writer': writer, 'destination': {'program_id': PROGRAM_ID, 'base_url': REVIEW_BASE_URL},
             'files': names, 'sha256': hashes, 'reviews': {}}
    dump(manifest, value)
    try:
        job = load_job(manifest, root, require_reviews=False)
    except Exception:
        manifest.unlink()
        raise
    return {'status': 'STAGED_PENDING_TWO_INDEPENDENT_REVIEWS', 'manifest_path': str(manifest),
            'review_bundle_sha256': job['bundle_sha256'], 'charged': False, 'publishes': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for command in ('plan', 'status', 'daily-audit', 'schedule-state'):
        p = sub.add_parser(command)
        p.add_argument('--date', required=True)
    p = sub.add_parser('stage')
    p.add_argument('--directory', type=Path, required=True)
    p.add_argument('--story-id', required=True)
    p.add_argument('--edition-id', required=True)
    p.add_argument('--date', required=True)
    p.add_argument('--writer', required=True)
    for command in ('prepare', 'publish-check', 'asr-diff', 'release-package', 'reserve-schedule', 'record-schedule', 'adopt-scheduled'):
        p = sub.add_parser(command)
        p.add_argument('--manifest', type=Path, required=True)
        if command == 'prepare':
            p.add_argument('--live', action='store_true')
            p.add_argument('--replace-scheduled', metavar='ORIGINAL_REMOTE_ID')
        elif command == 'publish-check':
            p.add_argument('--live-check', action='store_true')
            p.add_argument('--authorization', type=Path)
            p.add_argument('--authorization-sha256')
        elif command == 'reserve-schedule':
            p.add_argument('--preflight', type=Path, required=True)
        elif command in ('record-schedule', 'adopt-scheduled'):
            p.add_argument('--receipt', type=Path, required=True)
            if command == 'adopt-scheduled':
                p.add_argument('--remote-id', required=True)
                p.add_argument('--base-readback', type=Path, required=True)
                p.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if args.command in ('plan', 'status'):
        manifest = default_manifest(ROOT, args.date)
        result = {'status': 'PLANNED' if manifest.exists() else 'NO_REVIEWED_EDITION_YET', **release_times(args.date, publication_config(ROOT)),
                  'manifest_path': str(manifest), 'manifest_exists': manifest.exists(), 'budget': budget_status(),
                  'charged': False, 'publishes': False}
        if args.command == 'plan':
            from editorial_memory import brief
            with read_db(ROOT) as db:
                result['editorial_memory'] = brief(ROOT, db, PROGRAM_ID, now_shanghai())
    elif args.command == 'schedule-state':
        result = schedule_state(args.date)
    elif args.command == 'reserve-schedule':
        result = reserve_schedule(args.manifest, args.preflight)
    elif args.command == 'record-schedule':
        result = record_schedule(args.manifest, args.receipt)
    elif args.command == 'adopt-scheduled':
        result = adopt_scheduled(args.manifest, args.receipt, args.base_readback, args.remote_id, apply=args.apply)
    elif args.command == 'daily-audit':
        result = daily_audit(args.date)
    elif args.command == 'stage':
        result = stage(args.directory, args.story_id, args.edition_id, args.date, args.writer)
    elif args.command == 'prepare':
        result = prepare(args.manifest, live=args.live, replace_scheduled=args.replace_scheduled)
    elif args.command == 'asr-diff':
        job = load_job(args.manifest)
        path = job['out'] / 'podcast.mp3'
        result = {'status': 'INDEPENDENT_REVIEW_REQUIRED', **transcript_material(job, {'path': str(path), 'sha256': sha(path.read_bytes())}, ROOT)}
    elif args.command == 'release-package':
        job = load_job(args.manifest)
        prepared = validate_prepared(job, ROOT, FFPROBE)
        package, fingerprint = release_package(job, prepared, ROOT)
        result = {'status': 'LOCAL_PACKAGE_VALIDATED_NO_PUBLICATION_AUTHORITY',
                  'release_package_sha256': fingerprint, 'package': package, 'charged': False, 'publishes': False}
    else:
        result = publish_check(args.manifest, live_check=args.live_check, authorization=args.authorization,
                               authorization_sha256=args.authorization_sha256)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command == 'daily-audit':
        raise SystemExit(result['exit_code'])
    if args.command == 'reserve-schedule' and result['status'] != 'RESERVED_FOR_ONE_NATIVE_SUBMIT':
        raise SystemExit(2)


if __name__ == '__main__':
    try:
        main()
    except urllib.error.HTTPError as error:
        print(json.dumps({'status': 'BLOCKED', 'error_type': 'HTTPError', 'http_status': error.code}))
        raise SystemExit(1)
    except GateError as error:
        print(json.dumps({'status': 'BLOCKED', 'reason': str(error)}))
        raise SystemExit(1)
    except Exception as error:
        print(json.dumps({'status': 'BLOCKED', 'error_type': type(error).__name__, 'reason': 'Inspect local inputs or receipts; raw exception suppressed.'}))
        raise SystemExit(1)
