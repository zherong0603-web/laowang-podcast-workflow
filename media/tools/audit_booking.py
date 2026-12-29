"""Read-only evidence check after reopening a saved booking. Never submits or sends."""
import argparse
import json
import sqlite3
from pathlib import Path
import podcast_daily as d


def require(condition, reason):
    if not condition:
        raise d.GateError(reason)


def capture(row, package_hash, edition, target):
    report, raw = row['receipt_text'], row['native_readback_text']
    ref = json.loads(report)
    native = json.loads(raw)
    binding = ref['native_readback']
    require(d.sha(report.encode()) == row['receipt_sha256'] and
            d.sha(raw.encode()) == row['receipt_evidence_sha256'] == binding['sha256'] and
            ref['program_id'] == d.PROGRAM_ID and ref['edition_id'] == edition and
            ref['release_package_sha256'] == package_hash and ref['release_at'] == target and
            binding['capture_id'] == native['capture_id'] and binding['source_url'] == native['source_url'] and
            d.observation_time(ref['observed_at']) == d.observation_time(native['captured_at']),
            'CAPTURE_OR_PACKAGE_MISMATCH')
    return ref, native


def audit(manifest, root=d.ROOT):
    job = d.load_job(manifest, root)
    prepared = d.validate_prepared(job, root, d.FFPROBE)
    pkg, digest = d.release_package(job, prepared, root)
    edition, story = pkg['edition_id'], pkg['story_id']
    target = prepared['release_at']
    state = d.schedule_state(pkg['release_date'], root, job['job'])
    require(state.get('receipt_verified') and state['publication_status'] == 'SCHEDULED'
            and state['release_package_sha256'] == digest and state['release_at'] == target,
            'REOPEN_ORIGINAL_ONLY')
    with d.read_db(root) as db:
        db.execute('BEGIN')
        rows = db.execute("""SELECT p.asset_sha256,p.approval_ref,p.native_episode_id,e.evidence,
                       e.native_capture_id,p.remote_url FROM publications p
                       JOIN events e ON e.event_id=p.native_receipt_event_id
                       WHERE p.channel='xiaoyuzhou' AND p.account_ref=? AND p.target_release_at=?
                       AND p.edition_id=? AND p.status='SCHEDULED' AND p.release_package_sha256=?
                       AND p.story_id=? AND e.story_id=p.story_id AND e.event_type='PUBLICATION_SCHEDULED'""",
                          (d.ACCOUNT_REF,target,edition,digest,story)).fetchall()
        attempts = db.execute("""SELECT evidence,created_at,native_capture_id FROM events
                              WHERE story_id=? AND event_type='PUBLICATION_ATTEMPTED'""",(story,)).fetchall()
    require(len(rows) == 1 and len(attempts) == 1, 'REQUIRE_SINGLE_ATTEMPT_AND_BOOKING')
    audio, record, eid, saved, saved_id, url = rows[0]
    attempt = json.loads(attempts[0][0])
    require(audio == pkg['audio_sha256'] == attempt['audio_sha256'] and
            record == pkg['base']['record_id'] == attempt['base_record_id'] and
            eid == state['remote_episode_id'] == d.remote_episode_id(url) and
            attempt['target_release_at'] == target and attempt['release_package_sha256'] == digest,
            'ATTEMPT_BINDING_CHANGED')
    pre, form = capture(attempt['preflight'],digest,edition,target)
    d.check_native_preflight(job,pre,form,target,root)
    report, page = capture(json.loads(saved),digest,edition,target)
    require(form['capture_id'] == attempts[0][2] and page['capture_id'] == saved_id and
            saved_id != form['capture_id'] and form['source_url'] == form['form_url'] and
            d.observation_time(form['captured_at']) <= d.observation_time(attempts[0][1])
            <= d.observation_time(page['captured_at']), 'CAPTURE_ORDER_MISMATCH')
    require(report['status'] == 'SCHEDULED' and page['readback_kind'] == 'REOPENED_EXISTING_EPISODE'
            and report['remote_episode_id'] == eid == page['remote_episode_id']
            and page['page_url'] == url == page['source_url'] and url.split('?')[0].endswith('/edit')
            and page['episode_title'] == pkg['title'] and page['saved_schedule_at'] == target
            and page['schedule_persisted'] is True and page['unsaved_changes'] is False,
            'SAVED_PAGE_MISMATCH')
    return dict(status='SAVED_EVIDENCE_VERIFIED',edition=edition,checked_episodes=form['list_total'],
                attempts=len(attempts),episode_id=eid,saved_time=target,record=record,
                observed_at=page['captured_at'],publication_verified=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--manifest', type=Path, required=True)
    try:
        print(json.dumps(audit(parser.parse_args().manifest)))
    except (d.GateError, KeyError, TypeError, ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps(dict(status='VERIFY_ORIGINAL_ONLY',reason=str(exc) if isinstance(exc,d.GateError) else type(exc).__name__)))
        raise SystemExit(1)
