import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from editorial_memory import brief


class MemoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript('''CREATE TABLE publications(story_id,edition_id,channel,account_ref,status,
                               native_episode_id,release_package_sha256,remote_url);
                               CREATE TABLE events(event_id INTEGER PRIMARY KEY,event_type,story_id,evidence);''')
        self.start = datetime(2030, 1, 1, 7, tzinfo=timezone(timedelta(hours=8)))
        self.url = 'https://www.xiaoyuzhoufm.com/episode/test'
        self.event = dict(edition_id='a', program_id='program', remote_episode_id='test',
                          page_title='sample', published_at=self.start.isoformat(), public_url=self.url,
                          playback_verified=True, release_package_sha256='same')
        self.db.execute("""INSERT INTO publications(story_id,edition_id,channel,account_ref,status,
                         native_episode_id,release_package_sha256,remote_url) VALUES
                         ('s','a','xiaoyuzhou','xiaoyuzhou:podcast:program','PUBLISHED','test','same',?)""", (self.url,))
        self.db.execute("INSERT INTO events(event_type,story_id,evidence) VALUES ('PUBLICATION_PUBLISHED','s',?)",
                        (json.dumps(self.event),))

    def observe(self, label, hours, **changes):
        path = self.root / 'p0' / '2030-01-02' / label / 'evidence' / '1000-audience-observation.json'
        path.parent.mkdir(parents=True)
        item = dict(edition_id='a', native_episode_id='test', audio_plays=4,
                    average_play_seconds=0, completion_rate_display='0%')
        item.update(changes)
        path.write_text(json.dumps(dict(observed_at=(self.start + timedelta(hours=hours)).isoformat(),
                                        observations=[item])))
        return path

    def report(self, hours=172):
        return brief(self.root, self.db, 'program', self.start + timedelta(hours=hours))

    def test_window_age_and_duplicates(self):
        self.observe('early', 23, audio_plays=0)
        self.observe('copy', 24)
        self.observe('original', 24)
        self.observe('repeat', 25, audio_plays=8)
        self.observe('week', 168, audio_plays=9)
        self.observe('future', 175, audio_plays=11)
        before = self.db.total_changes
        report = self.report()
        ep, = report['episodes']
        self.assertEqual(4, ep['24h']['plays'])
        self.assertEqual(0, ep['24h']['average_play_seconds'])
        self.assertEqual('0%', ep['24h']['completion_rate_display'])
        self.assertEqual(9, ep['7d']['plays'])
        self.assertEqual([], report['due'])
        self.assertEqual(report, self.report())
        self.assertEqual(before, self.db.total_changes)

    def test_wrong_scope(self):
        self.observe('other', 24, public_url='wrong')
        self.observe('other2', 24, program_id='wrong')
        self.observe('other3', 24, edition_id='b')
        self.observe('other4', 24, audio_plays=False)
        self.observe('other5', 24, observed_at='2030-01-02T07:00:00')
        self.observe('other6', 26)
        self.observe('bad', 24).write_text('{')
        self.assertNotIn('24h', self.report(25)['episodes'][0])
        self.assertEqual('24h', self.report(25)['due'][0]['window'])

    def test_conflicting_copies(self):
        self.observe('copy', 24)
        self.observe('disagree', 24, audio_plays=22)
        report = self.report(27)
        self.assertEqual(1, report['conflicts'])
        self.assertNotIn('24h', report['episodes'][0])

    def test_late_read_separate(self):
        self.observe('late', 36)
        self.assertFalse(self.report(40)['episodes'][0]['24h']['comparable'])
        self.assertFalse(self.report(181)['due'][0]['comparable'])
        self.assertFalse(self.report(40)['due'])

    def test_unverified_episodes_excluded(self):
        for invalid in [dict(playback_verified=False), dict(remote_episode_id='other'),
                        dict(release_package_sha256='other'), dict(published_at=None)]:
            self.db.execute('UPDATE events SET evidence=?', (json.dumps({**self.event, **invalid}),))
            self.assertFalse(self.report()['episodes'])
        self.db.execute('UPDATE events SET evidence=?', (json.dumps(self.event),))
        self.db.execute("UPDATE publications SET status='SCHEDULED'")
        self.assertFalse(self.report()['episodes'])

    def test_separate_all_media(self):
        self.observe('other', 24, audio_plays=None, plays=15, displayed_average_seconds=30)
        self.observe('audio', 24)
        row = self.report()['episodes'][0]
        self.assertEqual(4, row['24h']['plays'])
        self.assertEqual(15, row['24h_all_media']['plays'])

    def test_old_visible_audio_fields(self):
        p = self.observe('legacy', 25)
        p.write_text(json.dumps(dict(episode='a', source='https://podcaster.xiaoyuzhoufm.com/podcast/program/episode/test/stats',
                                     observed_at=(self.start+timedelta(hours=25)).isoformat(),
                                     episode_snapshot='音频：\n- generic: 50%\n音频：5\n音频：1分43秒\n')))
        self.assertEqual(103, self.report()['episodes'][0]['24h']['average_play_seconds'])

    def test_old_stalled_player(self):
        from editorial_memory import playback_time
        event = dict(seconds=4, duration=300, observedAt=(self.start+timedelta(seconds=7)).isoformat(),
                     technical_play_only=True, original_time_datetime=self.start.isoformat())
        self.assertEqual(self.start, playback_time(event))
        self.assertIsNone(playback_time(dict(event, player_observed=['00:00', '00:00'])))
        self.assertIsNone(playback_time(dict(event, seconds=300)))

    def test_legacy_ledger_stays_read_only(self):
        self.db.execute('DROP TABLE events')
        self.assertEqual('HISTORY_UNAVAILABLE', self.report()['status'])
        self.assertFalse(self.db.execute("SELECT name FROM sqlite_master WHERE name='events'").fetchone())

    def test_pairs_require_two_audio_windows(self):
        self.observe('other', 25, audio_plays=None, plays=4)
        self.observe('audio', 169)
        self.assertEqual([], self.report()['paired_audio_editions'])
        self.observe('audio_day', 25)
        self.assertEqual(['a'], self.report()['paired_audio_editions'])
