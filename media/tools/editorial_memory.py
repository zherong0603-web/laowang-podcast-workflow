"""Read-only evidence for the episode planner. Never ranks stories or grants release rights."""
from collections import defaultdict
from datetime import datetime, timedelta
import json
import math
import re
import sqlite3


def timestamp(raw):
    if not isinstance(raw, str):
        return None
    try:
        instant = datetime.fromisoformat(raw.replace('Z', '+00:00'))
    except ValueError:
        return None
    return instant if instant.tzinfo else None


def number(value):
    return type(value) in (int, float) and 0 <= value < math.inf


def playback_time(event):
    if 'playback_verified' in event:
        return timestamp(event.get('published_at')) if event['playback_verified'] is True else None
    # Older verified events used the public player's clock, not the new boolean.
    samples = event.get('player_observed')
    progressed = (isinstance(samples, list) and len(samples) >= 2 and
                  samples[0] == '00:00' and isinstance(samples[1], str)
                  and re.fullmatch(r'\d\d:[0-5]\d', samples[1]) and samples[1] != '00:00')
    timed = ('player_observed' not in event and event.get('technical_play_only') is True
             and timestamp(event.get('observedAt')) and number(event.get('seconds'))
             and number(event.get('duration')) and 0 < event['seconds'] < event['duration'])
    if progressed or timed:
        return timestamp(event.get('original_time_datetime'))
    return None


def published(db, program, now):
    episodes = {}
    rows = db.execute("""
        SELECT p.edition_id,p.native_episode_id,p.release_package_sha256,p.remote_url,e.evidence
        FROM publications p JOIN events e ON e.story_id=p.story_id
        WHERE p.channel='xiaoyuzhou' AND p.account_ref=? AND p.status='PUBLISHED'
          AND e.event_type IN ('PUBLICATION_PUBLISHED','PUBLICATION_PUBLISHED_VERIFIED')
        ORDER BY e.event_id DESC""", ('xiaoyuzhou:podcast:' + program,))
    for edition, native, package, url, evidence in rows:
        try:
            e = json.loads(evidence)
        except (TypeError, ValueError):
            continue
        if (not isinstance(e, dict) or not native or not package or not edition
                or e.get('program_id', program) != program or e.get('edition_id') != edition
                or e.get('release_package_sha256') != package
                or e.get('remote_episode_id', e.get('remoteId')) != native
                or url != 'https://www.xiaoyuzhoufm.com/episode/' + native
                or e.get('public_url', e.get('publicUrl')) != url):
            continue
        stamp = playback_time(e)
        if not stamp or not now - timedelta(days=21) <= stamp <= now:
            continue
        episodes.setdefault(native, dict(edition_id=edition, title=e.get('page_title') or e.get('title'),
                                         public_url=url, published_at=stamp.astimezone(now.tzinfo).isoformat(),
                                         stats_url=f'https://podcaster.xiaoyuzhoufm.com/podcast/{program}/episode/{native}/stats'))
    return episodes


def legacy_audio(doc):
    """Read only the three explicitly labelled audio counters from old creator snapshots."""
    text = doc.get('source_fields') or doc.get('episode_snapshot')
    if not isinstance(text, str):
        return None
    values = re.findall(r'音频：[ \n-]*(?:generic: )?(\d+(?:\.\d+)?%|\d+分\d+秒|\d+)(?=\n|$)', text)
    if len(values) != 3 or not values[0].endswith('%') or not values[1].isdigit():
        return None
    clock = re.fullmatch(r'(\d{1,4})分([0-5]?\d)秒', values[2])
    if not clock or len(values[1]) > 12:
        return None
    return dict(edition_id=doc.get('edition_id', doc.get('episode')), source=doc.get('source'),
                audio_plays=int(values[1]), average_play_seconds=int(clock[1])*60 + int(clock[2]),
                completion_rate_display=values[0])


def observations(root, episodes, program):
    by_edition = defaultdict(list)
    for native, ep in episodes.items():
        by_edition[ep['edition_id']].append(native)
    for path in sorted((root / 'p0').glob('*/*/evidence/*audience-observation.json')):
        if not path.resolve().is_relative_to(root.resolve()):
            continue
        try:
            doc = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict) or doc.get('program_id', program) != program:
            continue
        rows = doc.get('observations', [])
        items = list(rows) if isinstance(rows, list) else []
        items.extend(doc.get(k) for k in ('post_24h_episode', 'twenty_four_hour_episode', 'seven_day_episode'))
        items.append(legacy_audio(doc) or doc)
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get('edition_id'), str):
                continue
            ids = by_edition[item['edition_id']]
            if len(ids) != 1:
                continue
            native = ids[0]
            ep = episodes[native]
            if item.get('program_id', program) != program:
                continue
            refs = {'remote_id': native, 'public_url': ep['public_url'], 'stats_url': ep['stats_url'],
                    'source': ep['stats_url'], 'creator_stats_source': ep['stats_url'],
                    'native_episode_id': native, 'remote_episode_id': native}
            if not any(k in item for k in refs) or any(item[k] != v for k, v in refs.items() if k in item):
                continue
            at = timestamp(item.get('observed_at', doc.get('observed_at')))
            plays = item.get('audio_plays', item.get('cumulative_audio_plays', item.get('episode_audio_plays')))
            scope = 'audio'
            if plays is None and 'plays' in item:
                plays = item['plays']
                scope = 'all_media'
            average = item.get('average_play_seconds', item.get('audio_average_playback_seconds'))
            rate = item.get('completion_rate_display', item.get('audio_completion_display', item.get('episode_audio_completion_display')))
            if scope == 'all_media':
                average = item.get('displayed_average_seconds')
                rate = item.get('displayed_completion_rate')
            if at is None or type(plays) is not int or plays < 0:
                continue
            if not isinstance(rate, str) or not re.fullmatch(r'(?:100(?:\.0+)?|\d{1,2}(?:\.\d+)?)%', rate):
                rate = None
            yield native, at, (scope, plays, average if number(average) else None, rate), str(path.relative_to(root))


def brief(root, db, program, now):
    """Use the earliest observation in each age band. Never sum cumulative counters."""
    try:
        episodes = published(db, program, now)
    except sqlite3.OperationalError:
        # Optional analytics must never migrate a deployment's older release ledger.
        return {'status': 'HISTORY_UNAVAILABLE', 'episodes': [], 'due': []}
    seen = defaultdict(dict)
    for native, at, metrics, source in observations(root, episodes, program):
        if at <= now:
            seen[native, at, metrics[0]].setdefault(metrics[1:], source)
    conflicts = 0
    for (native, at, scope), readings in sorted(seen.items(), key=lambda pair: pair[0][1]):
        ep = episodes[native]
        age = (at - timestamp(ep['published_at'])).total_seconds() / 3600
        band = None
        for label, start in [('24h', 24), ('7d', 168)]:
            if start <= age < start + 24:
                band = label if scope == 'audio' else label + '_all_media'
                break
        if not band or band in ep:
            continue
        if len(readings) != 1:
            conflicts += 1
            continue
        (plays, average, rate), source = next(iter(readings.items()))
        ep[band] = dict(observed_at=at.astimezone(now.tzinfo).isoformat(), age_hours=round(age, 3),
                        scope=scope, plays=plays, comparable=age < start + 12, average_play_seconds=average, completion_rate_display=rate, evidence=source)
    due = []
    for ep in episodes.values():
        age = (now - timestamp(ep['published_at'])).total_seconds() / 3600
        for band, start in [('24h', 24), ('7d', 168)]:
            if start <= age < start + 24 and band not in ep:
                due.append(dict(edition_id=ep['edition_id'], window=band, stats_url=ep['stats_url'],
                                comparable=age < start + 12))
    pairs = [e['edition_id'] for e in episodes.values()
             if all(e.get(b, {}).get('comparable') for b in ('24h', '7d'))]
    return {'paired_audio_editions': pairs, 'episodes': sorted(episodes.values(), key=lambda e: e['published_at'], reverse=True),
            'due': due, 'conflicts': conflicts,
            'limits': '仅列近21天有公开时间及验播证据的原片。累计播放可能含验播。只对照同口径、同龄首次记录（24至36小时、168至180小时），其他迟读单列，缺失未知。不得推断回听、订阅归因或自动选胜。'}
