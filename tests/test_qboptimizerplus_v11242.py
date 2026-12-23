"""v1.12.42 Codex 6.3 终审全部 1 P0 + 7 P1 + 3 P2 对抗回归测试。"""

import json
import math
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_qboptimizerplus_v1121 import Obj, ROOT
from test_qboptimizerplus_v1123 import SchedulingCase
from test_qboptimizerplus_v11236 import GuardCase


class _TvMockMixin:
    def _mock_tv_modules(self, title='Find Me in Your Memory', year='2020', tmdb=99477):
        import re
        from app.schemas.types import MediaType as RealMediaType

        class FakeMeta:
            def __init__(self, text, desc=''):
                self.title = title
                self.cn_name = title
                self.en_name = title
                self.year = year
                s_nums = [int(x) for x in re.findall(r'(?i)(?<![a-z0-9])S0*(\d{1,2})(?![0-9])', text)]
                e_nums = [int(x) for x in re.findall(r'(?i)(?:(?<![a-z0-9])|(?<=S\d\d)|(?<=S\d))EP?0*(\d{1,3})(?![0-9])', text)]
                self.season_list = sorted(set(s_nums))
                self.episode_list = sorted(set(e_nums))

        fake_media = Obj(type=RealMediaType.TV, tmdb_id=tmdb, title=title, en_title=title,
                         year=year, names=[title], original_title=title)

        class FakeMediaChain:
            def recognize_by_meta(self, metainfo=None):
                return fake_media

            def recognize_media(self, *args, **kwargs):
                return fake_media

        return RealMediaType, FakeMeta, FakeMediaChain, fake_media


class V11242ManifestTests(GuardCase):
    def test_manifest_v11242(self):
        manifest = json.loads((ROOT / 'package.v2.json').read_text())
        plugin = manifest['QbOptimizerPlus']
        self.assertTrue(tuple(map(int, self.p.plugin_version.split('.'))) >= (1, 12, 42))
        self.assertEqual(plugin['version'], self.p.plugin_version)
        self.assertIn('v1.12.42', plugin['history'])


class P0AndP17SeasonConsistencyTests(_TvMockMixin, GuardCase):
    def test_p0_1_replacement_rejects_glued_ranged_spaced_and_chinese_seasons(self):
        FakeMediaType, FakeMeta, FakeMediaChain, fake_media = self._mock_tv_modules()
        old = Obj(hash='old_h', name='Show.S01.2020.1080p', state='stoppedDL',
                  added_on=1700000000, progress=0.5, save_path='/downloads')
        new = Obj(hash='new_h', name='Show.2020.Complete.1080p', state='stoppedDL',
                  added_on=1700000100, progress=0.0, save_path='/downloads')
        self.p._paths_known = True
        self.p._evidence_cache['old_h'] = {'blocked': False, 'moved': set(), 'media': {0}}
        entry = {
            'old_media_type': FakeMediaType.TV,
            'old_title': 'Find Me in Your Memory',
            'old_year': '2020',
            'old_tmdb_id': 99477,
            'candidate_tmdbid': 99477,
            'old_save_path': '/downloads',
            'old_tops': ['old'],
            'seasons': [1],
            'episode_pairs': [[1, 1]],
            'submitted_at': 1700000050,
        }
        bad_paths = (
            'ShowS02/Show.E01.1080p.mkv',
            'SHOWS02/Show.E01.1080p.mkv',
            'Season 1-2/Show.E01.1080p.mkv',
            'Show S 02/Show.E01.1080p.mkv',
            'Season 2/Show.E01.1080p.mkv',
            '第二季/Show.E01.1080p.mkv',
            '第1-2季/Show.E01.1080p.mkv',
            'S01S02/Show.E01.1080p.mkv',
        )
        with patch.dict(self.p._replacement_ready_detail.__globals__, {
            'MediaChain': FakeMediaChain,
            'MetaInfo': FakeMeta,
        }), patch.object(self.p, '_original_identity', return_value=fake_media), \
                patch.object(self.p, '_same_media', return_value=True), \
                patch.object(self.p, '_remaining_episodes', return_value=(False, {(1, 1)})):
            for bad in bad_paths:
                with self.subTest(bad_path=bad):
                    files = [self.file(bad, index=0, priority=1, size=1000)]
                    ok, reason = self.p._replacement_ready_detail(self.downloader, old, new, files, entry)
                    self.assertFalse(ok, f'expected reject for {bad}')
                    self.assertEqual(reason, 'season_mismatch')

            # Legitimate single-season missing Sxx with DTS5.1 / Atmos 7.1 / 60fps MUST pass
            good_files = [self.file('Show.2020.Complete.DTS5.1.Atmos.7.1.60fps/Show.2020.Ep01.1080p.mkv',
                                    index=0, priority=1, size=1000)]
            ok_g, reason_g = self.p._replacement_ready_detail(self.downloader, old, new, good_files, entry)
            self.assertTrue(ok_g, f'expected ok, got {reason_g}')

    def test_p1_7_ep_parser_rejects_contradictory_dir_seasons_across_all_branches(self):
        ver = ('tv', 99477, '1080p', 'SDR', '', 1)
        contradictory = (
            '第二季/Show.S01EP01.mkv',
            'ShowS02/Show.EP01.mkv',
            'S01S02/Show.EP01.mkv',
            'Season 1-2/Show.S01EP01.mkv',
            'Show S 02/Show.EP01.mkv',
            '第1-2季/Show.S01E01.mkv',
            'Show.S01.1080p/Show.第二季.S01EP01.mkv',
        )
        for path in contradictory:
            with self.subTest(contradictory=path):
                self.assertIsNone(self.p._parse_season_pack_media_file(path, ver))

        valid = (
            'Show.S01.2020.DTS5.1/Show.S01EP01.1080p.mkv',
            'Show.S01-2020.1080p/Show.S01EP02.1080p.mkv',
            'Show.2020.Complete.Atmos.7.1/Show.2020.Ep03.1080p.mkv',
        )
        for path in valid:
            with self.subTest(valid=path):
                self.assertIsNotNone(self.p._parse_season_pack_media_file(path, ver))


class P12P13P14UploadGuardTests(GuardCase):
    def _make_envious(self, key='bcbb5af1', *, state='stoppedDL', progress=0.418,
                      username=None, total_eps=10, skipped_eps=(0, 1, 2)):
        now = self.clock.now
        uname = self.p.plugin_name if username is None else username
        task = self.auto(
            key, name='Envious.S03.2025.Complete.1080p.Netflix.WEB-DL',
            kind='tv', tmdb=261615, state=state, progress=progress, username=uname,
        )
        self.records[key].seasons = 'S03'
        self.records[key].episodes = ''
        task.added_on = int(now - 3600)
        self.files[key] = [
            self.file(f'Envious.S03/Envious.S03E{ep:02d}.1080p.mkv', index=ep - 1,
                      priority=1, progress=1.0 if (ep - 1) in skipped_eps else 0.0, size=2000)
            for ep in range(1, total_eps + 1)
        ]
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        return task

    def _write_receipts(self, paths_and_sizes, *, status='CONFIRMED', age=10):
        rfile = self.root / 'receipts.json'
        ts = self.clock.now - age
        if status == 'CONFIRMED':
            recs = [
                {'target_path': str(p), 'account_id': '1', 'size': sz, 'bytes_uploaded': sz,
                 'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                 'uploaded_at': ts, 'updated_at': ts}
                for p, sz in paths_and_sizes
            ]
        else:
            recs = [
                {'target_path': str(p), 'account_id': '1', 'size': sz, 'bytes_uploaded': 0,
                 'status': status, 'task_status': status, 'phase': status,
                 'uploaded_at': ts, 'updated_at': ts}
                for p, sz in paths_and_sizes
            ]
        rfile.write_text(json.dumps({
            'sampled_at': ts, 'complete': True, 'receipts': recs,
        }))
        self.p._enable_spool_guard = True
        self.p._spool_receipts_file = str(rfile)
        self.p._spool_account_id = '1'
        self.p._receipts_cache = None

    def test_p1_2_envious_stays_unblocked_at_100_percent_and_rechecks_stoppedup(self):
        task = self._make_envious('bcbb5af1', state='stoppedDL', progress=0.418)
        now = self.clock.now
        self.p._enable_download_threshold = True
        self.p.data.setdefault('threshold_paused', []).append('bcbb5af1')
        self.p.data.setdefault('threshold_paused_owners', {}).setdefault('qb', {})['bcbb5af1'] = task.added_on
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})['bcbb5af1'] = {
            'added_on': task.added_on,
            'unresolved': [0, 1, 2],
            'unresolved_reasons': {'0': 'progress', '1': 'progress', '2': 'progress'},
            'unresolved_since': {'0': now - 3600, '1': now - 3600, '2': now - 3600},
            'states': {str(i): 'UNKNOWN' for i in range(10)},
            'skipped': [],
        }
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        lib_paths = []
        for ep in (1, 2, 3):
            r = self.library_file(f'Envious.S03E{ep:02d}.1080p.mkv', type='tv', tmdbid=261615,
                                  seasons='S03', episodes=f'E{ep:02d}', download_hash='other_hash', date=cur_date)
            (self.library / f'Envious.S03E{ep:02d}.1080p.mkv').write_bytes(b'x' * 2000)
            lib_paths.append((r.dest, 2000))
        self._write_receipts(lib_paths, status='CONFIRMED')

        # Round 1: _recheck_upload_guard_paused confirms [0,1,2], skips them, persists library_skipped!
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [task])
        self.assertEqual([f.priority for f in self.files['bcbb5af1'][:4]], [0, 0, 0, 1])
        ent = self.p.data['file_upload_guard']['qb']['bcbb5af1']
        self.assertEqual(sorted(ent.get('library_skipped', {}).keys()), ['0', '1', '2'])

        # Round 2 (100s later, new round state): task finishes remaining 7 eps -> 100% uploading!
        self.clock.now += 100
        self.p._reset_run_state()
        self._write_receipts(lib_paths, status='CONFIRMED')
        task.state = 'uploading'
        task.progress = 1.0
        for f in self.files['bcbb5af1'][3:]:
            f.progress = 1.0
        local_3_to_9 = set(range(3, 10))
        with patch.object(self.p, '_local_files', return_value=(local_3_to_9, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            blocked = self.p._upload_blocked(self.downloader, task, refresh=True)
        self.assertFalse(blocked)
        self.assertEqual(self.p.data['file_upload_guard']['qb']['bcbb5af1']['unresolved'], [])

        # Tampered file identity MUST fail closed at 100% AND at 98% downloading
        self.files['bcbb5af1'][0].size = 9999
        self.p._files_cache.pop('bcbb5af1', None)
        with patch.object(self.p, '_local_files', return_value=(local_3_to_9, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.assertTrue(self.p._upload_blocked(self.downloader, task, refresh=True))
        self.p._reset_run_state()
        task.state = 'downloading'
        task.progress = 0.98
        self.files['bcbb5af1'][9].progress = 0.8
        with patch.object(self.p, '_local_files', return_value=(local_3_to_9, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.assertTrue(self.p._upload_blocked(self.downloader, task, refresh=True))
        # Restoring original size in next round unlocks stoppedUP via _recheck_upload_guard_paused
        self.files['bcbb5af1'][0].size = 2000
        self.files['bcbb5af1'][9].progress = 1.0
        self.p._reset_run_state()
        self._write_receipts(lib_paths, status='CONFIRMED')
        task.state = 'stoppedUP'
        task.progress = 1.0
        self.p.data['file_upload_guard']['qb']['bcbb5af1'].update(
            guard_paused=True, guard_pause_added_on=task.added_on, guard_paused_at=self.clock.now - 60,
        )
        self.p._schedule_tables.clear()
        with patch.object(self.p, '_local_files', return_value=(local_3_to_9, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [task])
        self.assertNotIn('guard_paused', self.p.data['file_upload_guard']['qb']['bcbb5af1'])

    def test_p1_3_active_task_dedicated_db_budget_and_bounded_retry(self):
        task = self._make_envious('bcbb_act', state='downloading', progress=0.98)
        for i in (0, 1, 2):
            self.files['bcbb_act'][i].priority = 0
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        lib_paths = []
        for ep in (1, 2, 3):
            r = self.library_file(f'Envious.S03E{ep:02d}.act.1080p.mkv', type='tv', tmdbid=261615,
                                  seasons='S03', episodes=f'E{ep:02d}', download_hash='other_hash', date=cur_date)
            (self.library / f'Envious.S03E{ep:02d}.act.1080p.mkv').write_bytes(b'x' * 2000)
            lib_paths.append((r.dest, 2000))
        self._write_receipts(lib_paths, status='CONFIRMED')
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})['bcbb_act'] = {
            'added_on': task.added_on,
            'skipped': [0, 1, 2],
            'library_skipped': {str(i): {'name': self.files['bcbb_act'][i].name, 'size': 2000} for i in (0, 1, 2)},
            'unresolved': [],
            'states': {str(i): 'CONFIRMED' for i in (0, 1, 2)},
        }

        real_targets = self.p._content_transfer_targets
        real_exists = self.p._content_dest_exists

        # Case A: DB query takes 2.1s, each FUSE check takes 0.6s -> ALL 3 episodes MUST confirm!
        def slow_db(ids, dl):
            self.clock.now += 2.1
            return real_targets(ids, dl)

        def slow_exists(dest, dl, *, fresh=False):
            self.clock.now += 0.6
            return real_exists(dest, dl, fresh=fresh)

        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=(set(range(3, 10)), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]), \
                patch.object(self.p, '_content_transfer_targets', side_effect=slow_db), \
                patch.object(self.p, '_content_dest_exists', side_effect=slow_exists):
            self.assertFalse(self.p._upload_blocked(self.downloader, task, refresh=True))

        # Case B: Attempt 1 times out (>3.0s -> None), bounded retry attempt 2 succeeds -> MUST confirm!
        self.p._reset_run_state()
        self.p._round_deadline = self.clock.now + 30.0
        self._write_receipts(lib_paths, status='CONFIRMED')
        attempts = {'n': 0}

        def flaky_db(ids, dl):
            attempts['n'] += 1
            if attempts['n'] == 1:
                self.clock.now += 3.1
                return None
            self.clock.now += 0.5
            return real_targets(ids, dl)

        with patch.object(self.p, '_local_files', return_value=(set(range(3, 10)), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]), \
                patch.object(self.p, '_content_transfer_targets', side_effect=flaky_db):
            self.assertFalse(self.p._upload_blocked(self.downloader, task, refresh=True))
        self.assertEqual(attempts['n'], 2)

    def test_p1_4_explicit_failed_receipt_never_stale_skipped_after_24h(self):
        task = self._make_envious('fail_rec', state='stoppedDL', progress=0.4, username='manual_user')
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        lib_paths = []
        for ep in (1, 2, 3):
            r = self.library_file(f'Envious.S03E{ep:02d}.fail.1080p.mkv', type='tv', tmdbid=261615,
                                  seasons='S03', episodes=f'E{ep:02d}', download_hash='fail_rec', date=cur_date,
                                  src=f'/different_prefix/Envious.S03E{ep:02d}.1080p.mkv')
            (self.library / f'Envious.S03E{ep:02d}.fail.1080p.mkv').write_bytes(b'x' * 2000)
            lib_paths.append((r.dest, 2000))
        self._write_receipts(lib_paths, status='FAILED')
        # Set unresolved_since 90,000s ago (> 24h!)
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})['fail_rec'] = {
            'added_on': task.added_on,
            'guard_paused': True,
            'guard_pause_added_on': task.added_on,
            'guard_paused_at': now - 90000,
            'unresolved': [0, 1, 2],
            'unresolved_reasons': {'0': 'progress', '1': 'progress', '2': 'progress'},
            'unresolved_since': {'0': now - 90000, '1': now - 90000, '2': now - 90000},
            'states': {str(i): 'UNKNOWN' for i in range(10)},
            'skipped': [],
        }
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [task])
        # Explicit FAILED receipt MUST populate receipt_errors and BLOCK 24h stale skip!
        self.assertEqual([f.priority for f in self.files['fail_rec'][:3]], [1, 1, 1])
        ent = self.p.data['file_upload_guard']['qb']['fail_rec']
        self.assertEqual(ent['receipt_errors'], [0, 1, 2])
        self.assertTrue(ent.get('guard_paused'))

    def test_p1_8c_library_guard_never_triggers_preclean_delete_or_moved_shell_bypass(self):
        # Downloading 0.5% plugin replacement movie; auto_delete=False; another hash has same 4K SDR in library
        self.p._enable_library_dup_auto_delete = False
        self.p._dedupe_movie_by_resolution = True
        task = self.auto('rep_mov', name='Dune.2021.2160p.WEB-DL', kind='movie', tmdb=777,
                         state='downloading', progress=0.005, username=self.p.plugin_name)
        self.files['rep_mov'] = [self.file('Dune.2021.2160p.WEB-DL.mkv', index=0, priority=1, progress=0.005, size=2000)]
        self.library_file('Dune.2021.2160p.WEB-DL.mkv', type='movie', tmdbid=777, download_hash='other_hash')
        (self.library / 'Dune.2021.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)

        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]), \
                patch.object(self.p, '_automatic_media', return_value=True), \
                patch.object(self.p, '_delete_torrent', return_value=True) as del_mock:
            removed = self.p._clean_already_in_library_new_torrents(self.downloader, [task])
        self.assertEqual(removed, 0)
        self.assertFalse(del_mock.called)

        # Also if guard_paused with only D1 library match (not real move), MUST NOT queue moved_shell!
        task.state = 'stoppedDL'
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})['rep_mov'] = {
            'added_on': task.added_on, 'guard_paused': True, 'guard_pause_added_on': task.added_on,
            'guard_paused_at': self.clock.now - 3600, 'unresolved': [0],
            'unresolved_reasons': {'0': 'progress'}, 'states': {'0': 'UNKNOWN'}, 'skipped': [],
        }
        self.p._schedule_tables.clear()
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]), \
                patch.object(self.p, '_queue_moved_shell') as qms_mock:
            self.p._recheck_upload_guard_paused(self.downloader, [task])
        self.assertFalse(qms_mock.called)


class P15ReplacementBlockedRecheckTests(_TvMockMixin, GuardCase):
    def test_p1_5_no_self_certification_independent_pending_coverage_and_deadline(self):
        FakeMediaType, FakeMeta, FakeMediaChain, fake_media = self._mock_tv_modules()
        # Case A: old gone, old DH has S01, candidate missing Sxx has own DH S02 + file S02E09 -> MUST STAY FROZEN!
        cand_a = Obj(hash='cand_a', name='Find.Me.in.Your.Memory.2020.Complete.1080p',
                     state='stoppedDL', added_on=1797687654, progress=0.1)
        self.files['cand_a'] = [self.file('cand_a/Find.Me.in.Your.Memory.S02E09.2020.1080p.mkv',
                                          index=0, priority=1, size=1000)]

        # Case B: old gone, but replacement_pending['old_b'] active on current downloader -> MUST STAY FROZEN!
        cand_b = Obj(hash='cand_b', name='Find.Me.in.Your.Memory.2020.Complete.1080p',
                     state='stoppedDL', added_on=1797687654, progress=0.1)
        self.files['cand_b'] = [self.file('cand_b/Find.Me.in.Your.Memory.2020.Ep01.1080p.mkv',
                                          index=0, priority=1, size=1000)]

        # Case C: old exists needing S01E01, candidate only has Ep09 -> MUST STAY FROZEN!
        old_c = Obj(hash='old_c', name='Find.Me.in.Your.Memory.S01.2020.1080p',
                    state='stoppedDL', added_on=1700000000, progress=0.1)
        cand_c = Obj(hash='cand_c', name='Find.Me.in.Your.Memory.2020.Complete.1080p',
                     state='stoppedDL', added_on=1797687654, progress=0.1)
        self.files['cand_c'] = [self.file('cand_c/Find.Me.in.Your.Memory.2020.Ep09.1080p.mkv',
                                          index=0, priority=1, size=1000)]
        self.p._evidence_cache['old_c'] = {'blocked': False, 'moved': set(), 'media': {0}}

        class FakeDhOper:
            def get_by_hashes(self, hashes):
                all_dh = {
                    'old_a': Obj(download_hash='old_a', seasons='S01', tmdbid=99477),
                    'cand_a': Obj(download_hash='cand_a', seasons='S02', tmdbid=99477),
                    'old_b': Obj(download_hash='old_b', seasons='S01', tmdbid=99477),
                }
                return {h: all_dh[h] for h in hashes if h in all_dh}

        self.p.data['replacement_pending'] = {'old_b': {'downloader': 'qb', 'new_hash': 'other_cand'}}
        self.p.data['replacement_blocked'] = {
            'qb': {
                'cand_a': {'reason': 'season_mismatch', 'added_on': 1797687654, 'old_hash': 'old_a'},
                'cand_b': {'reason': 'season_mismatch', 'added_on': 1797687654, 'old_hash': 'old_b',
                           'seasons': [1], 'old_tmdb_id': '99477', 'episode_pairs': [[1, 1]]},
                'cand_c': {'reason': 'season_mismatch', 'added_on': 1797687654, 'old_hash': 'old_c',
                           'seasons': [1], 'old_tmdb_id': '99477', 'episode_pairs': [[1, 1]]},
            }
        }
        self.p._schedule_tables.clear()
        with patch.dict('sys.modules', {
            'app.chain.media': SimpleNamespace(MediaChain=FakeMediaChain),
            'app.core.metainfo': SimpleNamespace(MetaInfo=FakeMeta),
            'app.schemas.types': SimpleNamespace(MediaType=FakeMediaType),
            'app.db.downloadhistory_oper': SimpleNamespace(DownloadHistoryOper=FakeDhOper),
        }), patch.object(self.p, '_original_identity', return_value=fake_media), \
                patch.object(self.p, '_same_media', return_value=True), \
                patch.object(self.p, '_remaining_episodes', return_value=(False, {(1, 1)})):
            self.p._recheck_replacement_blocked(self.downloader, [cand_a, cand_b, old_c, cand_c])
            rb = self.p.data['replacement_blocked']['qb']
            self.assertIn('cand_a', rb)
            self.assertIn('cand_b', rb)
            self.assertIn('cand_c', rb)

        # Case D: Last MetaInfo overshoots deadline -> MUST NOT unlock past deadline!
        cand_d = Obj(hash='cand_d', name='Find.Me.in.Your.Memory.2020.Complete.1080p',
                     state='stoppedDL', added_on=1797687654, progress=0.1)
        self.files['cand_d'] = [self.file('cand_d/Find.Me.in.Your.Memory.2020.Ep01.1080p.mkv',
                                          index=0, priority=1, size=1000)]
        self.p.data['replacement_blocked'] = {
            'qb': {'cand_d': {'reason': 'season_mismatch', 'added_on': 1797687654, 'old_hash': 'gone_d',
                              'seasons': [1], 'old_tmdb_id': '99477', 'episode_pairs': [[1, 1]]}}
        }
        self.p._schedule_tables.clear()
        clock = self.clock

        class SlowLastMeta(FakeMeta):
            def __init__(self, text):
                super().__init__(text)
                if 'Ep01' in text:
                    clock.now += 15.0

        with patch.dict('sys.modules', {
            'app.chain.media': SimpleNamespace(MediaChain=FakeMediaChain),
            'app.core.metainfo': SimpleNamespace(MetaInfo=SlowLastMeta),
            'app.schemas.types': SimpleNamespace(MediaType=FakeMediaType),
        }):
            self.p._recheck_replacement_blocked(self.downloader, [cand_d], deadline=clock.now + 8.0)
        self.assertIn('cand_d', self.p.data['replacement_blocked']['qb'])


class P16SeasonAliasOffsetAndConflictTests(GuardCase):
    def test_p1_6_episode_offset_refuses_whole_season_extrapolation_and_vanished_evidence_blocks_delete(self):
        task = self.auto('off_pack', name='Show.S02.2160p.HDR', kind='tv', tmdb=244600,
                         state='stoppedDL', progress=0.2)
        self.records['off_pack'].seasons = 'S02'
        self.records['off_pack'].episodes = ''
        task.added_on = int(self.clock.now - 3600)
        self.files['off_pack'] = [
            self.file(f'Show.S02/Show.S02E{ep:02d}.2160p.HDR.mkv', index=ep - 1, priority=1, progress=0.0, size=2000)
            for ep in range(1, 4)
        ]
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        cur_date = datetime.fromtimestamp(self.clock.now - 600).strftime('%Y-%m-%d %H:%M:%S')
        # S02E01 mapped to S01E11 (offset +10!); library has S01E02 (another hash), missing S01E12
        self.library_file('Show.S01E11.2160p.HDR.mkv', type='tv', tmdbid=244600,
                          seasons='S01', episodes='E11', download_hash='off_pack', date=cur_date,
                          src='/media/downloads/Show.S02/Show.S02E01.2160p.HDR.mkv')
        self.library_file('Show.S01E02.2160p.HDR.mkv', type='tv', tmdbid=244600,
                          seasons='S01', episodes='E02', download_hash='other_hash', date=cur_date,
                          src='/media/downloads/Show.S01/Show.S01E02.2160p.HDR.mkv')
        self.prepare()
        self.p._trim_season_pack_dup_files(self.downloader, task, self.clock.now + 5)
        # S02E02 MUST NOT be skipped just because S01E02 exists!
        self.assertEqual([f.priority for f in self.files['off_pack']], [1, 1, 1])

        # Vanished alias evidence dest MUST fail fresh _content_library_hit (preventing auto-delete)!
        task2 = self.auto('van_alias', name='ShowB.S02.2160p.HDR', kind='tv', tmdb=244601,
                          state='stoppedDL', progress=0.0)
        self.records['van_alias'].seasons = 'S02'
        self.records['van_alias'].episodes = ''
        task2.added_on = int(self.clock.now - 3600)
        ev_row = self.library_file('ShowB.S01E01.2160p.HDR.mkv', type='tv', tmdbid=244601,
                                   seasons='S01', episodes='E01', download_hash='van_alias', date=cur_date,
                                   src='/media/downloads/ShowB.S02/ShowB.S02E01.2160p.HDR.mkv')
        self.library_file('ShowB.S01E02.2160p.HDR.mkv', type='tv', tmdbid=244601,
                          seasons='S01', episodes='E02', download_hash='other_b', date=cur_date)
        self.prepare()
        # Now delete the alias evidence file on disk!
        (self.library / 'ShowB.S01E01.2160p.HDR.mkv').unlink()
        self.assertFalse(self.p._content_library_hit(
            task2, self.p._content_targets, self.clock.now + 5, fresh=True,
            keys={('tv', 244601, '2160p', 'HDR', '', 2, 2)},
        ))
        self.assertTrue(ev_row.dest)

    def test_p1_6_incremental_cross_tmdb_conflict_purges_stale_alias(self):
        cur_date = datetime.fromtimestamp(self.clock.now - 600).strftime('%Y-%m-%d %H:%M:%S')
        shared_dest = str(self.library / 'Shared.S01E01.2160p.HDR.mkv')
        (self.library / 'Shared.S01E01.2160p.HDR.mkv').touch()
        self.rows.append(self.row('Shared.S01E01.2160p.HDR.mkv', dest=shared_dest, type='tv',
                                  tmdbid=42, seasons='S01', episodes='E01', download_hash='h42', date=cur_date,
                                  src='/downloads/Show.S02/Show.S02E01.2160p.HDR.mkv'))
        res1 = self.p._content_transfer_targets({42}, self.clock.now + 5)
        self.p._merge_content_targets({42}, res1, incremental=False)
        self.assertIn(('h42', 42), self.p._content_imported_seasons)

        # Incremental refresh for TMDB 99 claims the same dest (removing TMDB 42's target via affected dest)
        self.rows.append(self.row('Shared.S01E01.2160p.HDR.mkv', dest=shared_dest, type='tv',
                                  tmdbid=99, seasons='S01', episodes='E01', download_hash='h99', date=cur_date))
        res2 = self.p._content_transfer_targets({99}, self.clock.now + 5)
        self.p._merge_content_targets({99}, res2, incremental=True)
        self.assertNotIn(('h42', 42), self.p._content_imported_seasons)


class P18AndP2MovieDedupeAndWarmCacheTests(GuardCase):
    def _movie(self, key, name, *, tmdb=777, state='stoppedDL', progress=0.0, num_complete=0):
        task = self.auto(key, name=name, kind='movie', tmdb=tmdb, state=state, progress=progress)
        task.num_complete = num_complete
        return task

    def test_p1_8a_library_sdr_never_blocks_dv_or_hdr_while_dv_blocks_lower(self):
        self.p._dedupe_movie_by_resolution = True
        # Library has 4K SDR -> 4K DV & 4K HDR upgrades MUST be allowed, 4K SDR blocked!
        self.library_file('Alpha.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=701, download_hash='lib_sdr')
        dv = self._movie('m_dv', 'Alpha.2024.2160p.DV.WEB-DL', tmdb=701, num_complete=5)
        hdr = self._movie('m_hdr', 'Alpha.2024.2160p.HDR.WEB-DL', tmdb=701, num_complete=5)
        sdr = self._movie('m_sdr', 'Alpha.2024.2160p.WEB-DL', tmdb=701, num_complete=5)
        self.prepare()
        self.assertNotIn('m_dv', self.p._library_dup_confirmed)
        self.assertNotIn('m_hdr', self.p._library_dup_confirmed)
        self.assertIn('m_sdr', self.p._library_dup_confirmed)
        self.assertTrue(self.p._content_start_allowed(self.downloader, dv, self.clock.now + 5))

        # Library has 4K HDR -> 4K DV upgrade allowed, 4K HDR & 4K SDR blocked!
        self.library_file('Beta.2024.2160p.HDR.WEB-DL.mkv', type='movie', tmdbid=702, download_hash='lib_hdr')
        dv2 = self._movie('m_dv2', 'Beta.2024.2160p.DV.WEB-DL', tmdb=702, num_complete=5)
        hdr2 = self._movie('m_hdr2', 'Beta.2024.2160p.HDR.WEB-DL', tmdb=702, num_complete=5)
        sdr2 = self._movie('m_sdr2', 'Beta.2024.2160p.WEB-DL', tmdb=702, num_complete=5)
        self.prepare()
        self.assertNotIn('m_dv2', self.p._library_dup_confirmed)
        self.assertIn('m_hdr2', self.p._library_dup_confirmed)
        self.assertIn('m_sdr2', self.p._library_dup_confirmed)
        self.assertTrue(self.p._content_start_allowed(self.downloader, dv2, self.clock.now + 5))

    def test_p1_8b_verify_completed_releases_requires_exact_version_and_dest(self):
        self.p._dedupe_movie_by_resolution = True
        dv_task = self.finish(self._movie('done_dv', 'Gamma.2024.2160p.DV.WEB-DL', tmdb=703))
        dv_ver = ('movie', 703, '2160p', 'DV', '')
        dv_dest = str(self.library / 'Gamma.2024.2160p.DV.mkv')
        # DV row exists in DB, but DV file vanished on disk; another hash's SDR file exists on disk!
        dv_row = self.row('Gamma.2024.2160p.DV.mkv', dest=dv_dest, type='movie', tmdbid=703,
                          download_hash='done_dv', status=True)
        sdr_row = self.library_file('Gamma.2024.2160p.mkv', type='movie', tmdbid=703, download_hash='other_sdr')
        targets = {
            dv_ver: [(dv_dest, 'done_dv')],
            ('movie', 703, '2160p', 'SDR', ''): [(sdr_row.dest, 'other_sdr')],
        }
        holds = {'done_dv': ({dv_ver}, set())}
        proposed = {'done_dv': {dv_ver: [dv_row]}}
        verified = self.p._verify_completed_releases({'done_dv': dv_task}, holds, proposed, targets, self.clock.now + 5)
        self.assertEqual(verified, {})

    def test_p2_1_quick_warm_cache_enforces_hard_ttl_4800s(self):
        d = self.library / 'hard_ttl_check.mkv'
        d.write_bytes(b'x')
        dest = str(d)
        self.assertTrue(self.p._content_dest_exists(dest, self.clock.now + 5))
        # Advance to 4799s, soft grace still valid, save quick warm cache
        self.clock.now += 4799.0
        self.p._dest_exists_soft_grace = {dest}
        self.p._dest_exists_cache.clear()
        self.assertTrue(self.p._content_dest_exists(dest, self.clock.now + 5))
        self.p._content_targets_ids = {42}
        self.p._save_quick_content_warm_cache('qb')

        # Advance 2s -> 4801s (>= 4800s HARD_TTL), hydrate warm cache -> MUST evict and re-stat!
        self.clock.now += 2.0
        self.p._content_targets_ids.clear()
        self.p._dest_exists_cache.clear()
        self.p._hydrate_quick_content_warm_cache('qb')
        self.assertNotIn(dest, self.p._dest_exists_cache)

    def test_p2_2_mid_round_dv_disqualification_immediately_unblocks_hdr(self):
        self.p._dedupe_movie_by_resolution = True
        dv = self._movie('m_dv_dyn', 'Delta.2024.2160p.DV.WEB-DL', tmdb=704, num_complete=5)
        hdr = self._movie('m_hdr_dyn', 'Delta.2024.2160p.HDR.WEB-DL', tmdb=704, num_complete=5)
        self.prepare()
        self.assertFalse(self.p._content_start_allowed(self.downloader, hdr, self.clock.now + 5))

        # Mid-round DV turns error -> HDR unblocks immediately without rebuilding _movie_best_queued!
        dv.state = 'error'
        self.assertTrue(self.p._content_start_allowed(self.downloader, hdr, self.clock.now + 5))
        dv.state = 'stoppedDL'
        self.assertFalse(self.p._content_start_allowed(self.downloader, hdr, self.clock.now + 5))

        # Mid-round DV enters moved_shells_pending -> HDR unblocks immediately!
        self.p._schedule_entries('moved_shells_pending')['m_dv_dyn'] = {'added_on': dv.added_on}
        self.assertTrue(self.p._content_start_allowed(self.downloader, hdr, self.clock.now + 5))

    def test_p2_3_search_filter_accepts_single_season_missing_sxx_pack_and_rejects_glued_wrong_season(self):
        from test_qboptimizerplus_v11242 import _TvMockMixin
        FakeMediaType, FakeMeta, FakeMediaChain, fake_media = _TvMockMixin()._mock_tv_modules()
        orig_info = {
            'name': 'Find.Me.in.Your.Memory.S01.2020.1080p',
            'hash': 'old_h',
            'size': 20 * 1024 ** 3,
            'available_bytes': 100 * 1024 ** 3,
            'original_media': fake_media,
            'episodes': [1, 2, 3],
            'source': 'zero_seed',
            'budget_diag': {'site_search_ms': 0, 'filter_ms': 0, 'recognition_ms': 0, 'scanned': 0,
                            'total_candidates': 0, 'timeout_stage': None},
        }
        cand_good = Obj(
            meta_info=FakeMeta('Find.Me.in.Your.Memory.2020.Complete.1080p.WEB-DL'),
            torrent_info=Obj(title='Find.Me.in.Your.Memory.2020.Complete.1080p.WEB-DL',
                             description='', size=20 * 1024 ** 3, seeders=88, site_name='s',
                             enclosure='magnet:?xt=urn:btih:' + 'a' * 40),
            media_info=fake_media,
        )
        cand_bad = Obj(
            meta_info=FakeMeta('ShowS02.2020.Complete.1080p.WEB-DL'),
            torrent_info=Obj(title='ShowS02.2020.Complete.1080p.WEB-DL',
                             description='', size=20 * 1024 ** 3, seeders=99, site_name='s',
                             enclosure='magnet:?xt=urn:btih:' + 'b' * 40),
            media_info=fake_media,
        )
        with patch.dict(self.p._select_best_torrent.__globals__, {
            'MediaChain': FakeMediaChain,
            'MetaInfo': FakeMeta,
        }), patch.object(self.p, '_same_media', return_value=True):
            picked, reason = self.p._select_best_torrent(
                [cand_bad, cand_good], orig_info, FakeMeta(orig_info['name']))
        self.assertIs(picked, cand_good, f'expected cand_good, got {picked} ({reason})')

        # P2-3: Even when MetaInfo parses S01, titles with S01-02 or S01.第二季 MUST be rejected!
        cand_range = Obj(
            meta_info=FakeMeta('Find.Me.in.Your.Memory.2020.S01-02.Complete.2160p'),
            torrent_info=Obj(title='Find.Me.in.Your.Memory.2020.S01-02.Complete.2160p',
                             description='', size=20 * 1024 ** 3, seeders=120, site_name='s',
                             enclosure='magnet:?xt=urn:btih:' + 'c' * 40),
            media_info=fake_media,
        )
        cand_cn = Obj(
            meta_info=FakeMeta('Find.Me.in.Your.Memory.2020.S01.第二季.Complete.2160p'),
            torrent_info=Obj(title='Find.Me.in.Your.Memory.2020.S01.第二季.Complete.2160p',
                             description='', size=20 * 1024 ** 3, seeders=120, site_name='s',
                             enclosure='magnet:?xt=urn:btih:' + 'd' * 40),
            media_info=fake_media,
        )
        with patch.dict(self.p._select_best_torrent.__globals__, {
            'MediaChain': FakeMediaChain,
            'MetaInfo': FakeMeta,
        }), patch.object(self.p, '_same_media', return_value=True):
            picked2, _ = self.p._select_best_torrent(
                [cand_range, cand_cn], orig_info, FakeMeta(orig_info['name']))
        self.assertIsNone(picked2)


class V11242CodexAdversarialClosureTests(GuardCase):
    """覆盖 Codex 6.3 终审发现的全部 P0-1A/1B、P1-2/3/4/5/6A/6B/7/8、P2-1/3 对抗反例。"""

    def test_p0_1a_and_p1_7_all_eight_dir_counterexamples_and_avs2_1920x1080(self):
        bad_dirs = (
            'Season I', 'Season I-II', 'Season XI', 'shows 02',
            'ShowSeason02', 'S01-02-2020', '第一、二季', '2 x 01',
        )
        ver = ('tv', 501, '2160p', 'SDR', '', 1)
        for bad in bad_dirs:
            self.assertFalse(
                self.p._text_seasons_consistent(f'{bad}/Knot.E01.2160p.mkv', {1}),
                f'{bad} must fail _text_seasons_consistent',
            )
            for fname in ('Knot.S01EP01.2160p.mkv', 'Knot.E01.2160p.mkv', 'Knot.EP01.2160p.mkv'):
                self.assertIsNone(
                    self.p._parse_season_pack_media_file(f'{bad}/{fname}', ver),
                    f'{bad}/{fname} must fail EP parser',
                )
        # Legitimate AVS2 and 1920x1080 must NOT be rejected
        ver1080 = ('tv', 501, '1080p', 'SDR', '', 1)
        self.assertEqual(
            self.p._parse_season_pack_media_file('Show.E01.1080p.AVS2.mkv', ver1080),
            {('tv', 501, '1080p', 'SDR', '', 1, 1)},
        )
        self.assertEqual(
            self.p._parse_season_pack_media_file('Show.E01.1080p.1920x1080.mkv', ver1080),
            {('tv', 501, '1080p', 'SDR', '', 1, 1)},
        )

    def test_p0_1b_missing_or_multi_season_old_rejects_contradictory_dir_and_file_season(self):
        from test_qboptimizerplus_v11242 import _TvMockMixin
        FakeMediaType, FakeMeta, FakeMediaChain, fake_media = _TvMockMixin()._mock_tv_modules(
            title='Knot', year='2021', tmdb=502,
        )
        for old_name, entry_seasons in (
            ('Knot.2021.1080p', []),
            ('Knot.S01.S02.2021.1080p', [1, 2]),
        ):
            old = Obj(hash='old_1b', name=old_name, state='stoppedDL',
                      added_on=1700000000, progress=0.5, save_path='/downloads')
            new = Obj(hash='new_1b', name='Knot.2021.Complete.2160p', state='stoppedDL',
                      added_on=1700000100, progress=0.0, save_path='/downloads')
            new_files = [self.file('Season 2/Knot.S01E01.2160p.mkv', index=0, priority=1, size=2000)]
            entry = {
                'old_media_type': FakeMediaType.TV, 'old_title': 'Knot', 'old_year': '2021',
                'old_tmdb_id': 502, 'candidate_tmdbid': 502, 'old_save_path': '/downloads',
                'old_tops': ['old'], 'seasons': entry_seasons, 'episode_pairs': [[1, 1]],
                'submitted_at': 1700000050,
            }
            self.p._evidence_cache['old_1b'] = {'blocked': False, 'moved': set(), 'media': {0}}
            with patch.dict(self.p._replacement_ready_detail.__globals__, {
                'MediaChain': FakeMediaChain, 'MetaInfo': FakeMeta,
            }), patch.object(self.p, '_original_identity', return_value=fake_media), \
                    patch.object(self.p, '_same_media', return_value=True), \
                    patch.object(self.p, '_remaining_episodes', return_value=(False, {(1, 1)})):
                ok, reason = self.p._replacement_ready_detail(self.downloader, old, new, new_files, entry)
            self.assertFalse(ok, f'{old_name} must reject Season 2/Knot.S01E01')
            self.assertEqual(reason, 'season_mismatch')

    def test_p1_2_nfo_rename_tampered_stale_and_partial_legacy_migration(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        task = self.auto('env_p12', name='Envious.S03.2025.Complete.1080p.WEB-DL', kind='tv', tmdb=261615,
                         state='uploading', progress=1.0, username=self.p.plugin_name)
        self.records['env_p12'].seasons = 'S03'
        self.records['env_p12'].episodes = ''
        task.added_on = int(now - 3600)
        self.files['env_p12'] = [
            self.file(f'Envious.S03/Envious.S03E{i + 1:02d}.1080p.mkv', index=i,
                      priority=(0 if i < 3 else 1), progress=1.0, size=2000)
            for i in range(5)
        ]
        lib_paths = []
        for ep in (1, 2):
            r = self.library_file(f'Envious.S03E{ep:02d}.p12.1080p.mkv', type='tv', tmdbid=261615,
                                  seasons='S03', episodes=f'E{ep:02d}', download_hash='other_p12', date=cur_date)
            (self.library / f'Envious.S03E{ep:02d}.p12.1080p.mkv').write_bytes(b'x' * 2000)
            lib_paths.append((r.dest, 2000))
        receipts_file = self.root / 'receipts_p12.json'
        self.p._enable_spool_guard = True
        self.p._spool_account_id = 'acct1'
        self.p._spool_receipts_file = str(receipts_file)
        def write_rec(paths):
            receipts_file.write_text(json.dumps({
                'complete': True, 'sampled_at': self.clock.now, 'account_id': 'acct1',
                'receipts': [
                    {'account_id': 'acct1', 'target_path': p, 'status': 'DONE', 'task_status': 'SUCCEEDED',
                     'phase': 'COMPLETED', 'size': sz, 'bytes_uploaded': sz,
                     'uploaded_at': self.clock.now - 10, 'updated_at': self.clock.now - 10}
                    for p, sz in paths
                ],
            }))
            self.p._receipts_cache = None
        write_rec(lib_paths)
        # Legacy entry: skipped=[0,1,2], NO library_skipped field yet
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})['env_p12'] = {
            'added_on': task.added_on, 'skipped': [0, 1, 2], 'unresolved': [], 'states': {},
        }
        local_34 = {3, 4}
        with patch.object(self.p, '_local_files', return_value=(local_34, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.assertTrue(self.p._upload_blocked(self.downloader, task, refresh=True))
        ent = self.p.data['file_upload_guard']['qb']['env_p12']
        self.assertEqual(sorted(ent.get('library_skipped', {}).keys()), ['0', '1'])
        self.assertEqual(ent.get('legacy_skipped_unmigrated'), [2])

        # Ep3 recovers 22,000s later -> index 2 STILL migrates and unlocks!
        self.clock.now += 22000
        self.p._reset_run_state()
        r3 = self.library_file('Envious.S03E03.p12.1080p.mkv', type='tv', tmdbid=261615,
                               seasons='S03', episodes='E03', download_hash='other_p12', date=cur_date)
        (self.library / 'Envious.S03E03.p12.1080p.mkv').write_bytes(b'x' * 2000)
        lib_paths.append((r3.dest, 2000))
        write_rec(lib_paths)
        with patch.object(self.p, '_local_files', return_value=(local_34, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.assertFalse(self.p._upload_blocked(self.downloader, task, refresh=True))
        ent = self.p.data['file_upload_guard']['qb']['env_p12']
        self.assertEqual(sorted(ent.get('library_skipped', {}).keys()), ['0', '1', '2'])
        self.assertNotIn('legacy_skipped_unmigrated', ent)

        # Case A: Rename library_skipped[0] MKV to index.nfo -> MUST block at 100% AND 98%
        self.p._reset_run_state()
        self.files['env_p12'][0].name = 'Envious.S03/index.nfo'
        with patch.object(self.p, '_local_files', return_value=(local_34, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.assertTrue(self.p._upload_blocked(self.downloader, task, refresh=True))
        self.p._reset_run_state()
        task.state = 'downloading'
        task.progress = 0.98
        self.files['env_p12'][4].progress = 0.5
        with patch.object(self.p, '_local_files', return_value=(local_34, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.assertTrue(self.p._upload_blocked(self.downloader, task, refresh=True))

        # Case B: Tamper size to 9999 + 90,000s elapsed -> MUST NOT enter stale_skipped!
        self.files['env_p12'][0].name = 'Envious.S03/Envious.S03E01.1080p.mkv'
        self.files['env_p12'][0].size = 9999
        self.clock.now += 90000
        self.p._reset_run_state()
        write_rec(lib_paths)
        task.state = 'stoppedDL'
        self.p.data['file_upload_guard']['qb']['env_p12'].update(
            guard_paused=True, guard_pause_added_on=task.added_on,
            unresolved=[0], unresolved_reasons={'0': 'progress'},
            unresolved_since={'0': self.clock.now - 90000},
        )
        self.p._schedule_tables.clear()
        with patch.object(self.p, '_local_files', return_value=(local_34, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [task])
        self.assertNotIn(0, self.p.data['file_upload_guard']['qb']['env_p12'].get('stale_skipped', []))
        self.assertTrue(self.p.data['file_upload_guard']['qb']['env_p12'].get('guard_paused'))

    def test_p1_3_slow_receipt_read_past_round_deadline_blocks(self):
        from pathlib import Path
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        task = self.auto('slow_rcpt', name='Envious.S03.2025.Complete.1080p.WEB-DL', kind='tv', tmdb=261616,
                         state='downloading', progress=0.5, username=self.p.plugin_name)
        self.records['slow_rcpt'].seasons = 'S03'
        self.records['slow_rcpt'].episodes = ''
        task.added_on = int(now - 3600)
        self.files['slow_rcpt'] = [
            self.file('Envious.S03/Envious.S03E01.1080p.mkv', index=0, priority=1, progress=1.0, size=2000),
            self.file('Envious.S03/Envious.S03E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        r = self.library_file('Envious.S03E01.rcpt.1080p.mkv', type='tv', tmdbid=261616,
                              seasons='S03', episodes='E01', download_hash='other_rcpt', date=cur_date)
        (self.library / 'Envious.S03E01.rcpt.1080p.mkv').write_bytes(b'x' * 2000)
        receipts_file = self.root / 'slow_receipts.json'
        receipts_file.write_text(json.dumps({
            'complete': True, 'sampled_at': now, 'account_id': 'acct1',
            'receipts': [
                {'account_id': 'acct1', 'target_path': r.dest, 'status': 'DONE', 'task_status': 'SUCCEEDED',
                 'phase': 'COMPLETED', 'size': 2000, 'bytes_uploaded': 2000,
                 'uploaded_at': now - 10, 'updated_at': now - 10}
            ],
        }))
        self.p._enable_spool_guard = True
        self.p._spool_account_id = 'acct1'
        self.p._spool_receipts_file = str(receipts_file)
        self.p._receipts_cache = None
        self.p._round_deadline = self.clock.now + 1.0
        orig_read_text = Path.read_text

        def slow_read(path_self, *a, **kw):
            if str(path_self) == str(receipts_file):
                self.clock.now += 1.5
            return orig_read_text(path_self, *a, **kw)

        with patch.object(Path, 'read_text', slow_read), \
                patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            blocked = self.p._upload_blocked(self.downloader, task, refresh=True)
        self.assertTrue(blocked)
        self.assertEqual(self.p._evidence_cache['slow_rcpt']['library_guard'], set())

    def test_p1_4_missing_dest_and_getsize_timeout_and_cross_hash_never_mask_failed_receipt(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'p14_receipts.json'
        self.p._enable_spool_guard = True
        self.p._spool_account_id = 'acct1'
        self.p._spool_receipts_file = str(receipts_file)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority

        for idx_m, mode in enumerate(('missing_dest', 'getsize_timeout', 'cross_hash_present')):
            self.p._reset_run_state()
            h = f'p14_{mode}'
            tmdb = 261620 + idx_m
            task = self.auto(h, name='Envious.S03.2025.Complete.1080p.WEB-DL', kind='tv', tmdb=tmdb,
                             state='stoppedDL', progress=0.5, username=self.p.plugin_name)
            self.records[h].seasons = 'S03'
            self.records[h].episodes = ''
            task.added_on = int(now - 95000)
            self.files[h] = [
                self.file('Envious.S03/Envious.S03E01.1080p.mkv', index=0, priority=1, progress=1.0, size=2000),
                self.file('Envious.S03/Envious.S03E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
            ]
            own_r = self.library_file(f'Envious.S03E01.{mode}.1080p.mkv', type='tv', tmdbid=tmdb,
                                      seasons='S03', episodes='E01', download_hash=h, date=cur_date)
            own_dest = own_r.dest
            if mode == 'missing_dest':
                (self.library / f'Envious.S03E01.{mode}.1080p.mkv').unlink(missing_ok=True)
            else:
                (self.library / f'Envious.S03E01.{mode}.1080p.mkv').write_bytes(b'x' * 2000)
            recs = [
                {'account_id': 'acct1', 'target_path': own_dest, 'status': 'FAILED', 'task_status': 'FAILED',
                 'phase': 'FAILED', 'size': 2000, 'bytes_uploaded': 0, 'updated_at': now - 10}
            ]
            if mode == 'cross_hash_present':
                other_r = self.library_file(f'Envious.S03E01.{mode}.other.1080p.mkv', type='tv', tmdbid=tmdb,
                                            seasons='S03', episodes='E01', download_hash='other_ok', date=cur_date)
                (self.library / f'Envious.S03E01.{mode}.other.1080p.mkv').write_bytes(b'x' * 2000)
                recs.append(
                    {'account_id': 'acct1', 'target_path': other_r.dest, 'status': 'DONE', 'task_status': 'SUCCEEDED',
                     'phase': 'COMPLETED', 'size': 2000, 'bytes_uploaded': 2000,
                     'uploaded_at': now - 10, 'updated_at': now - 10}
                )
            receipts_file.write_text(json.dumps({
                'complete': True, 'sampled_at': now, 'account_id': 'acct1', 'receipts': recs,
            }))
            self.p._receipts_cache = None
            self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[h] = {
                'added_on': task.added_on, 'guard_paused': True, 'guard_pause_added_on': task.added_on,
                'guard_paused_at': now - 90000, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
                'unresolved_since': {'0': now - 90000}, 'states': {'0': 'UNKNOWN', '1': 'UNKNOWN'}, 'skipped': [],
            }
            self.p._schedule_tables.clear()
            if mode == 'getsize_timeout':
                with patch('os.path.getsize', side_effect=TimeoutError('slow')), \
                        patch.object(self.p, '_local_files', return_value=(set(), set())), \
                        patch.object(self.p, '_get_transfer_records', return_value=[]):
                    self.p._recheck_upload_guard_paused(self.downloader, [task])
            else:
                with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                        patch.object(self.p, '_get_transfer_records', return_value=[]):
                    self.p._recheck_upload_guard_paused(self.downloader, [task])
            self.assertEqual(self.files[h][0].priority, 1, f'{mode} must NOT skip priority to 0')
            self.assertNotIn(0, self.p.data['file_upload_guard']['qb'][h].get('stale_skipped', []))

    def test_p1_5_empty_pairs_same_hash_and_readded_old_stay_blocked(self):
        from test_qboptimizerplus_v11242 import _TvMockMixin
        FakeMediaType, FakeMeta, FakeMediaChain, fake_media = _TvMockMixin()._mock_tv_modules(
            title='Knot', year='2021', tmdb=505,
        )
        # Case 1: old gone, legacy row without episode_pairs, old DH has S01E01, candidate only has E09 -> MUST stay blocked
        cand1 = Obj(hash='c1', name='Knot.2021.Complete.1080p', state='stoppedDL', added_on=1700000500, progress=0.0)
        self.files['c1'] = [self.file('Knot.2021/Knot.2021.Ep09.1080p.mkv', index=0, priority=1, size=1000)]
        # Case 2: old_hash='C2' (case-insensitive == cand2.hash) -> MUST stay blocked & never query DH
        cand2 = Obj(hash='c2', name='Knot.2021.Complete.1080p', state='stoppedDL', added_on=1700000500, progress=0.0)
        self.files['c2'] = [self.file('Knot.2021/Knot.2021.Ep01.1080p.mkv', index=0, priority=1, size=1000)]
        # Case 3: old re-added with different added_on -> MUST NOT use re-added old session
        old3 = Obj(hash='old3', name='Knot.S01.2021.1080p', state='stoppedDL', added_on=1700009999, progress=0.0)
        cand3 = Obj(hash='c3', name='Knot.2021.Complete.1080p', state='stoppedDL', added_on=1700000500, progress=0.0)
        self.files['c3'] = [self.file('Knot.2021/Knot.2021.Ep01.1080p.mkv', index=0, priority=1, size=1000)]
        queried = []

        class FakeDh:
            def get_by_hashes(self, hashes):
                queried.extend(hashes)
                return {
                    'old1': Obj(download_hash='old1', seasons='S01', episodes='E01', tmdbid=505),
                    'c2': Obj(download_hash='c2', seasons='S01', episodes='E01', tmdbid=505),
                }

        self.p.data['replacement_blocked'] = {'qb': {
            'c1': {'reason': 'season_mismatch', 'added_on': 1700000500, 'old_hash': 'old1'},
            'c2': {'reason': 'season_mismatch', 'added_on': 1700000500, 'old_hash': 'C2', 'episode_pairs': [[1, 1]]},
            'c3': {'reason': 'season_mismatch', 'added_on': 1700000500, 'old_hash': 'old3', 'old_added_on': 1700000100},
        }}
        with patch.dict('sys.modules', {
            'app.chain.media': SimpleNamespace(MediaChain=FakeMediaChain),
            'app.core.metainfo': SimpleNamespace(MetaInfo=FakeMeta),
            'app.schemas.types': SimpleNamespace(MediaType=FakeMediaType),
            'app.db.downloadhistory_oper': SimpleNamespace(DownloadHistoryOper=FakeDh),
        }), patch.object(self.p, '_original_identity', return_value=fake_media), \
                patch.object(self.p, '_same_media', return_value=True):
            self.p._recheck_replacement_blocked(self.downloader, [cand1, cand2, old3, cand3])
        for k in ('c1', 'c2', 'c3'):
            self.assertIn(k, self.p.data['replacement_blocked']['qb'], f'{k} must stay blocked')
        self.assertNotIn('c2', [x.lower() for x in queried])

    def test_p1_6a_ambiguous_src_names_rejected_and_p1_6b_single_evicts_conflicting_tmdb_targets(self):
        for bad_src in (
            '/downloads/Show.S02E01.E02.mkv',
            '/downloads/Show.S02E01+E02.mkv',
            '/downloads/Show.S02E01.S03.mkv',
        ):
            self.assertEqual(self.p._parse_transfer_src_se(bad_src), (None, None), bad_src)
        self.assertEqual(self.p._parse_transfer_src_se('/downloads/Show.S02/Show.S02E01.1080p.mkv'), (2, 1))

        # P1-6B: single=True refresh of TMDB 99 sharing dest with TMDB 42 MUST evict TMDB 42 target + _guard_extra_targets
        r42 = self.library_file('Shared.Conflict.2024.1080p.mkv', type='movie', tmdbid=42, download_hash='h42')
        m42 = self.auto('cand42', name='Film42.2024.1080p.WEB-DL', kind='movie', tmdb=42, state='stoppedDL', progress=0.0)
        self.prepare()
        key42 = ('movie', 42, '1080p', 'SDR', '')
        self.assertIn(key42, self.p._content_targets)
        self.p._guard_extra_targets[42] = (dict(self.p._content_targets), dict(self.p._content_target_ts), {})

        # Now TMDB 99 claims the same dest -> single refresh for TMDB 99 MUST evict TMDB 42 from _content_targets!
        self.library_file('Shared.Conflict.2024.1080p.mkv', type='movie', tmdbid=99, download_hash='h99')
        m99 = self.auto('cand99', name='Film99.2024.1080p.WEB-DL', kind='movie', tmdb=99, state='stoppedDL', progress=0.0)
        self.p._refresh_single_content_dup(self.downloader, m99, self.clock.now + 5)
        self.assertNotIn(key42, self.p._content_targets)
        self.assertNotIn(42, self.p._guard_extra_targets)

    def test_p1_8_completed_moved_clean_and_preclean_toctou_block_d1_when_auto_delete_disabled(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        self.p._enable_library_dup_auto_delete = False
        self.p._enable_moved_clean = True
        self.p._moved_clean_delay_minutes = 5

        # Path 1: stoppedUP 100%, Ep0 confirmed ONLY via D1 (library_guard), Ep1 via real move -> MUST NOT delete!
        t_comp = self.auto('env_comp', name='Envious.S03.2025.Complete.1080p.WEB-DL', kind='tv', tmdb=261630,
                           state='stoppedUP', progress=1.0, username=self.p.plugin_name)
        self.records['env_comp'].seasons = 'S03'
        self.records['env_comp'].episodes = ''
        t_comp.added_on = int(now - 3600)
        t_comp.completion_on = int(now - 2400)
        self.files['env_comp'] = [
            self.file('Envious.S03/Envious.S03E01.1080p.mkv', index=0, priority=0, progress=1.0, size=2000),
            self.file('Envious.S03/Envious.S03E02.1080p.mkv', index=1, priority=1, progress=1.0, size=2000),
        ]
        self.library_file('Envious.S03E01.c.1080p.mkv', type='tv', tmdbid=261630,
                          seasons='S03', episodes='E01', download_hash='other_c', date=cur_date)
        (self.library / 'Envious.S03E01.c.1080p.mkv').write_bytes(b'x' * 2000)
        self.library_file('Envious.S03E02.c.1080p.mkv', type='tv', tmdbid=261630,
                          seasons='S03', episodes='E02', download_hash='env_comp', date=cur_date,
                          src=f'{t_comp.save_path}/Envious.S03/Envious.S03E02.1080p.mkv', mode='move')
        (self.library / 'Envious.S03E02.c.1080p.mkv').write_bytes(b'x' * 2000)
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})['env_comp'] = {
            'added_on': t_comp.added_on, 'skipped': [0],
            'library_skipped': {'0': {'name': 'Envious.S03/Envious.S03E01.1080p.mkv', 'size': 2000}},
            'unresolved': [], 'states': {},
        }
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_only_sidecars', return_value=True):
            removed = self.p._clean_moved_torrents(self.downloader, [t_comp], 'qb')
        self.assertEqual(removed, 0)
        self.qbc.torrents_delete.assert_not_called()

        # Path 2: Pre-clean TOCTOU race where exact move vanishes before final _delete_torrent check, leaving only D1
        self.p._reset_run_state()
        t_race = self.auto('mov_race', name='RaceFilm.2024.1080p.WEB-DL', kind='movie', tmdb=8881,
                           state='downloading', progress=0.005)
        t_race.added_on = int(now - 600)
        self.files['mov_race'] = [
            self.file('RaceFilm.2024.1080p.WEB-DL.mkv', index=0, priority=1, progress=0.005, size=2000)
        ]
        other_m = self.library_file('RaceFilm.2024.1080p.other.mkv', type='movie', tmdbid=8881,
                                    download_hash='other_m', date=cur_date)
        (self.library / 'RaceFilm.2024.1080p.other.mkv').write_bytes(b'x' * 2000)
        own_m = Obj(src=f'{t_race.save_path}/RaceFilm.2024.1080p.WEB-DL.mkv',
                    dest=other_m.dest, status=True, mode='move', size=2000,
                    download_hash='mov_race', date=cur_date)
        call_n = {'n': 0}

        def fading_records(*a, **kw):
            call_n['n'] += 1
            return [own_m] if call_n['n'] == 1 else []

        orig_del = self.p._delete_torrent
        del_calls = []

        def spy_del(*a, **kw):
            del_calls.append(kw.get('require_library_evidence'))
            return orig_del(*a, **kw)

        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', side_effect=fading_records), \
                patch.object(self.p, '_automatic_media', return_value=True), \
                patch.object(self.p, '_delete_torrent', side_effect=spy_del):
            removed_pre = self.p._clean_already_in_library_new_torrents(self.downloader, [t_race])
        self.assertEqual(del_calls, [True])
        self.assertEqual(removed_pre, 0)
        self.qbc.torrents_delete.assert_not_called()

        # Positive control: when BOTH reads have real exact move, record_only delete succeeds
        self.p._reset_run_state()
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[own_m]), \
                patch.object(self.p, '_automatic_media', return_value=True):
            removed_ok = self.p._clean_already_in_library_new_torrents(self.downloader, [t_race])
        self.assertEqual(removed_ok, 1)
        self.qbc.torrents_delete.assert_called_once()
        self.assertFalse(self.qbc.torrents_delete.call_args.kwargs.get('delete_files', True))

    def test_p2_1_warm_cache_hard_ttl_invalidates_dup_checked_and_confirmed(self):
        r = self.library_file('WarmEvict.2024.1080p.mkv', type='movie', tmdbid=9091, download_hash='other_w')
        d = self.library / 'WarmEvict.2024.1080p.mkv'
        self.auto('warm_cand', name='WarmEvict.2024.1080p.WEB-DL', kind='movie', tmdb=9091, state='stoppedDL', progress=0.0)
        self.prepare()
        self.assertIn('warm_cand', self.p._library_dup_confirmed)
        self.assertIn('warm_cand', self.p._content_dup_checked)

        # Advance to 4799s (within HARD_TTL), save warm cache, then remove file on disk
        self.clock.now += 4799.0
        self.p._dest_exists_soft_grace = {str(d)}
        self.p._save_quick_content_warm_cache('qb')
        d.unlink()

        # Advance to 4801s (>= HARD_TTL 4800s), hydrate warm cache -> MUST invalidate dup_checked & confirmed!
        self.clock.now += 2.0
        self.p._reset_run_state()
        self.p._hydrate_quick_content_warm_cache('qb')
        self.assertNotIn(str(d), self.p._dest_exists_cache)
        self.assertNotIn('warm_cand', self.p._content_dup_checked)
        self.assertNotIn('warm_cand', self.p._library_dup_confirmed)


class V11242CodexRound2ClosureTests(GuardCase):
    """覆盖 Codex 6.3 二轮终审发现的全部 1 P0 + 8 P1 对抗反例。"""

    def test_p0_1a_round2_seven_dir_counterexamples_blocked_in_poll_replacement_and_ep_parser(self):
        from test_qboptimizerplus_v11242 import _TvMockMixin
        FakeMediaType, FakeMeta, FakeMediaChain, fake_media = _TvMockMixin()._mock_tv_modules(
            title='Knot', year='2021', tmdb=601,
        )
        bad_dirs = (
            'SeasonII', 'Season XL', 'Season 1、2', 'S01-02Pack',
            '2x1', 'Show.S   02', '第Ⅱ季', 'Season Two', '2nd Season',
        )
        ver = ('tv', 601, '2160p', 'SDR', '', 1)
        for bad in bad_dirs:
            for fn in ('Knot.E01.2160p.mkv', 'Knot.EP01.2160p.mkv', 'Knot.S01EP01.2160p.mkv'):
                self.assertIsNone(
                    self.p._parse_season_pack_media_file(f'{bad}/{fn}', ver),
                    f'{bad}/{fn} must be rejected by EP parser',
                )
        # Drive real _poll_replacement -> _original_identity -> _remaining_episodes -> _upload_blocked -> _delete_torrent
        from pathlib import Path
        now = self.clock.now
        for idx, (cand_dir, should_delete) in enumerate([(b, False) for b in bad_dirs] + [('Season 1', True)]):
            self.p._reset_run_state()
            self.p._paths_known = True
            self.p._enable_library_dup_guard = False
            self.torrents.clear()
            self.qbc.torrents_delete.reset_mock()
            old_h, new_h = f'old_r2_{idx}', f'new_r2_{idx}'
            old = self.auto(old_h, name='Knot.S01.2021.1080p', kind='tv', tmdb=601, state='stoppedDL', progress=0.5)
            old.added_on = int(now - 3600)
            self.records[old_h].seasons = 'S01'
            self.records[old_h].episodes = ''
            self.records[old_h].title = 'Knot'
            self.records[old_h].year = '2021'
            self.records[old_h].type = '电视剧'
            old_payload = Path(old.save_path) / 'Knot.S01' / 'Knot.S01E01.1080p.mkv'
            old_payload.parent.mkdir(parents=True, exist_ok=True)
            old_payload.write_bytes(b'x' * 1000)
            new = self.torrent(new_h, name='Knot.2021.Complete.2160p', state='stoppedDL', progress=0.0)
            new.added_on = int(now - 100)
            self.files[old_h] = [self.file('Knot.S01/Knot.S01E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000)]
            self.files[new_h] = [self.file(f'{cand_dir}/Knot.E01.2160p.mkv', index=0, priority=1, progress=0.0, size=2000)]
            pending = {
                old_h: {
                    'downloader': 'qb', 'old_added_on': old.added_on, 'new_hash': new_h,
                    'new_added_on': new.added_on, 'old_save_path': old.save_path, 'old_tops': ['Knot.S01'],
                    'candidate_hashes': [new_h], 'candidate_tmdbid': 601, 'old_tmdb_id': 601,
                    'seasons': [1], 'episode_pairs': [[1, 1]], 'submitted_at': now - 120,
                    'require_fresh_session': False,
                }
            }
            self.p.data['replacement_pending'] = pending
            self.p.data['replacement_blocked'] = {}
            res_map = {'status': 'pending', 'reason': ''}
            with patch('app.chain.media.MediaChain', FakeMediaChain), \
                    patch('app.core.metainfo.MetaInfo', FakeMeta), \
                    patch.dict(self.p._original_identity.__globals__, {
                        'MediaChain': FakeMediaChain, 'MetaInfo': FakeMeta,
                    }), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._poll_replacement(
                    self.downloader, old, pending[old_h], pending, res_map,
                    [old, new], deadline=self.clock.now + 10,
                )
            if should_delete:
                self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes=old_h)
                self.assertEqual(res_map['status'], 'replaced')
            else:
                self.qbc.torrents_delete.assert_not_called()
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}),
                              f'{cand_dir} must freeze candidate in replacement_blocked')

    def test_p1_2_persisted_library_skipped_never_downgrades_to_stale_after_90000s(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        task = self.auto('lib_no_stale', name='Envious.S03.2025.Complete.1080p.WEB-DL', kind='tv', tmdb=261640,
                         state='stoppedDL', progress=0.5, username=self.p.plugin_name)
        self.records['lib_no_stale'].seasons = 'S03'
        self.records['lib_no_stale'].episodes = ''
        task.added_on = int(now - 95000)
        self.files['lib_no_stale'] = [
            self.file('Envious.S03/Envious.S03E01.1080p.mkv', index=0, priority=0, progress=1.0, size=2000),
            self.file('Envious.S03/Envious.S03E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})['lib_no_stale'] = {
            'added_on': task.added_on, 'skipped': [0],
            'library_skipped': {'0': {'name': 'Envious.S03/Envious.S03E01.1080p.mkv', 'size': 2000}},
            'guard_paused': True, 'guard_pause_added_on': task.added_on, 'guard_paused_at': now - 90000,
            'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
            'unresolved_since': {'0': now - 90000}, 'states': {'0': 'UNKNOWN', '1': 'UNKNOWN'},
        }
        self.p._schedule_tables.clear()
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [task])
        ent = self.p.data['file_upload_guard']['qb']['lib_no_stale']
        self.assertNotIn(0, ent.get('stale_skipped', []))
        self.assertTrue(ent.get('guard_paused'))

    def test_p1_3_real_move_and_confirmed_cache_respect_receipt_deadline(self):
        from pathlib import Path
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'p13_slow.json'
        dest_f = self.library / 'MoveSlow.2024.1080p.mkv'
        dest_f.write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'complete': True, 'sampled_at': now, 'account_id': 'acct1',
            'receipts': [
                {'account_id': 'acct1', 'target_path': str(dest_f), 'status': 'DONE', 'task_status': 'SUCCEEDED',
                 'phase': 'COMPLETED', 'size': 2000, 'bytes_uploaded': 2000,
                 'uploaded_at': now - 10, 'updated_at': now - 10}
            ],
        }))
        self.p._enable_spool_guard = True
        self.p._spool_account_id = 'acct1'
        self.p._spool_receipts_file = str(receipts_file)
        orig_read_text = Path.read_text

        def slow_read(path_self, *a, **kw):
            if str(path_self) == str(receipts_file):
                self.clock.now += 1.5
            return orig_read_text(path_self, *a, **kw)

        # Path 1: Real move match with 1.0s remaining round budget and 1.5s slow receipt read -> MUST block!
        t1 = self.torrent('mv_slow', name='MoveSlow.2024.1080p.mkv', state='stoppedDL', progress=1.0)
        t1.added_on = int(now - 3600)
        self.files['mv_slow'] = [self.file('MoveSlow.2024.1080p.mkv', index=0, priority=1, progress=1.0, size=2000)]
        mv_row = Obj(src=f'{t1.save_path}/MoveSlow.2024.1080p.mkv', dest=str(dest_f), status=True, mode='move',
                     size=2000, download_hash='mv_slow', date=cur_date)
        self.p._receipts_cache = None
        self.p._round_deadline = self.clock.now + 1.0
        with patch.object(Path, 'read_text', slow_read), \
                patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[mv_row]):
            self.assertTrue(self.p._upload_blocked(self.downloader, t1, refresh=True))
        self.assertEqual(self.p.data['file_upload_guard']['qb']['mv_slow']['states']['0'], 'UNKNOWN')

        # Path 2: confirmed_files cache recheck with 1.0s remaining budget and 1.5s slow receipt read -> MUST block!
        self.p._reset_run_state()
        t2 = self.torrent('cf_slow', name='MoveSlow.2024.1080p.mkv', state='stoppedDL', progress=1.0)
        t2.added_on = int(now - 3600)
        self.files['cf_slow'] = [self.file('MoveSlow.2024.1080p.mkv', index=0, priority=1, progress=1.0, size=2000)]
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})['cf_slow'] = {
            'added_on': t2.added_on, 'skipped': [], 'unresolved': [], 'states': {},
            'confirmed_files': {
                '0': {'src': f'{t2.save_path}/MoveSlow.2024.1080p.mkv', 'dest': str(dest_f),
                      'target_path': str(dest_f), 'size': 2000, 'uploaded_at': now - 10, 'account_id': 'acct1'}
            },
        }
        self.p._schedule_tables.clear()
        self.p._receipts_cache = None
        self.p._round_deadline = self.clock.now + 1.0
        with patch.object(Path, 'read_text', slow_read), \
                patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.assertTrue(self.p._upload_blocked(self.downloader, t2, refresh=True))
        self.assertEqual(self.p.data['file_upload_guard']['qb']['cf_slow']['states']['0'], 'UNKNOWN')

    def test_p1_4a_vanished_alias_target_preserves_own_failed_receipt(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'p14a_receipts.json'
        self.p._enable_spool_guard = True
        self.p._spool_account_id = 'acct1'
        self.p._spool_receipts_file = str(receipts_file)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority

        for idx_s, (with_other, status) in enumerate((
            (False, 'FAILED'), (False, 'UPLOADING'), (True, 'FAILED'), (True, 'UPLOADING')
        )):
            self.p._reset_run_state()
            h = f'p14a_{idx_s}'
            tmdb = 261650 + idx_s
            task = self.auto(h, name='AliasFail.S02.2025.Complete.1080p.WEB-DL', kind='tv', tmdb=tmdb,
                             state='stoppedDL', progress=0.5, username=self.p.plugin_name)
            self.records[h].seasons = 'S02'
            self.records[h].episodes = ''
            task.added_on = int(now - 95000)
            self.files[h] = [
                self.file('AliasFail.S02/AliasFail.S02E01.1080p.mkv', index=0, priority=1, progress=1.0, size=2000),
                self.file('AliasFail.S02/AliasFail.S02E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
            ]
            # Own session transferred S02E01 -> S01E01, and dest vanished from disk!
            alias_r = self.library_file(f'AliasFail.S01E01.{idx_s}.1080p.mkv', type='tv', tmdbid=tmdb,
                                        seasons='S01', episodes='E01', download_hash=h, date=cur_date,
                                        src='/other_prefix/AliasFail.S02/AliasFail.S02E01.1080p.mkv')
            (self.library / f'AliasFail.S01E01.{idx_s}.1080p.mkv').unlink(missing_ok=True)
            recs = [
                {'account_id': 'acct1', 'target_path': alias_r.dest, 'status': status, 'task_status': status,
                 'phase': status, 'size': 2000, 'bytes_uploaded': 0, 'updated_at': now - 10}
            ]
            if with_other:
                other_r = self.library_file(f'AliasFail.S02E01.other.{idx_s}.1080p.mkv', type='tv', tmdbid=tmdb,
                                            seasons='S02', episodes='E01', download_hash='other_hash', date=cur_date)
                (self.library / f'AliasFail.S02E01.other.{idx_s}.1080p.mkv').write_bytes(b'x' * 2000)
                recs.append(
                    {'account_id': 'acct1', 'target_path': other_r.dest, 'status': 'DONE', 'task_status': 'SUCCEEDED',
                     'phase': 'COMPLETED', 'size': 2000, 'bytes_uploaded': 2000,
                     'uploaded_at': now - 10, 'updated_at': now - 10}
                )
            receipts_file.write_text(json.dumps({
                'complete': True, 'sampled_at': now, 'account_id': 'acct1', 'receipts': recs,
            }))
            self.p._receipts_cache = None
            self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[h] = {
                'added_on': task.added_on, 'guard_paused': True, 'guard_pause_added_on': task.added_on,
                'guard_paused_at': now - 90000, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
                'unresolved_since': {'0': now - 90000}, 'states': {'0': 'UNKNOWN', '1': 'UNKNOWN'}, 'skipped': [],
            }
            self.p._schedule_tables.clear()
            with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [task])
            self.assertEqual(self.files[h][0].priority, 1, f'case {idx_s} must NOT skip priority=0')
            self.assertNotIn(0, self.p.data['file_upload_guard']['qb'][h].get('stale_skipped', []))
            self.assertNotEqual(self.p.data['file_upload_guard']['qb'][h]['states']['0'], 'CONFIRMED')

    def test_p1_4b_existing_stale_revoked_and_multi_row_same_src_or_dest_never_mask_failure(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        newer_date = datetime.fromtimestamp(now - 100).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'p14b_receipts.json'
        self.p._enable_spool_guard = True
        self.p._spool_account_id = 'acct1'
        self.p._spool_receipts_file = str(receipts_file)

        # Case 1: Existing stale_skipped=[0] MUST be revoked when same-session FAILED receipt appears!
        t1 = self.auto('stale_rev', name='StaleRev.S03.2025.Complete.1080p.WEB-DL', kind='tv', tmdb=261660,
                       state='stoppedDL', progress=0.5, username=self.p.plugin_name)
        self.records['stale_rev'].seasons = 'S03'
        self.records['stale_rev'].episodes = ''
        t1.added_on = int(now - 95000)
        self.files['stale_rev'] = [
            self.file('StaleRev.S03/StaleRev.S03E01.1080p.mkv', index=0, priority=0, progress=0.0, size=2000),
            self.file('StaleRev.S03/StaleRev.S03E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        r_fail = self.library_file('StaleRev.S03E01.1080p.mkv', type='tv', tmdbid=261660,
                                   seasons='S03', episodes='E01', download_hash='stale_rev', date=cur_date)
        (self.library / 'StaleRev.S03E01.1080p.mkv').write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'complete': True, 'sampled_at': now, 'account_id': 'acct1',
            'receipts': [{'account_id': 'acct1', 'target_path': r_fail.dest, 'status': 'FAILED',
                          'task_status': 'FAILED', 'phase': 'FAILED', 'size': 2000, 'bytes_uploaded': 0,
                          'updated_at': now - 10}],
        }))
        self.p._receipts_cache = None
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})['stale_rev'] = {
            'added_on': t1.added_on, 'stale_skipped': [0], 'skipped': [], 'unresolved': [], 'states': {},
            'guard_paused': True, 'guard_pause_added_on': t1.added_on,
        }
        self.p._schedule_tables.clear()
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            blocked1 = self.p._upload_blocked(self.downloader, t1, refresh=True)
        self.assertTrue(blocked1)
        self.assertNotIn(0, self.p.data['file_upload_guard']['qb']['stale_rev'].get('stale_skipped', []))

        # Case 2: Same src has own-session FAILED target + newer other-hash CONFIRMED target -> MUST NOT confirm!
        self.p._reset_run_state()
        t2 = self.torrent('same_src', name='SameSrc.2024.1080p.mkv', state='stoppedDL', progress=1.0)
        t2.added_on = int(now - 3600)
        self.files['same_src'] = [self.file('SameSrc.2024.1080p.mkv', index=0, priority=1, progress=1.0, size=2000)]
        d_own = self.library / 'SameSrc.own.mkv'
        d_other = self.library / 'SameSrc.other.mkv'
        d_own.write_bytes(b'x' * 2000)
        d_other.write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'complete': True, 'sampled_at': now, 'account_id': 'acct1',
            'receipts': [
                {'account_id': 'acct1', 'target_path': str(d_own), 'status': 'FAILED', 'task_status': 'FAILED',
                 'phase': 'FAILED', 'size': 2000, 'bytes_uploaded': 0, 'updated_at': now - 20},
                {'account_id': 'acct1', 'target_path': str(d_other), 'status': 'DONE', 'task_status': 'SUCCEEDED',
                 'phase': 'COMPLETED', 'size': 2000, 'bytes_uploaded': 2000,
                 'uploaded_at': now - 10, 'updated_at': now - 10},
            ],
        }))
        self.p._receipts_cache = None
        src_p = f'{t2.save_path}/SameSrc.2024.1080p.mkv'
        rows_same_src = [
            Obj(id=1, src=src_p, dest=str(d_own), status=True, mode='move', size=2000,
                download_hash='same_src', date=cur_date),
            Obj(id=2, src=src_p, dest=str(d_other), status=True, mode='move', size=2000,
                download_hash='other_hash', date=newer_date),
        ]
        det = {}
        state2 = self.p._classify_transfer_evidence(t2, self.files['same_src'][0], rows_same_src, False, det)
        self.assertNotEqual(state2, 'CONFIRMED')
        self.assertTrue(det.get('receipt_error'))

        # Case 3: Same dest has older own-session FAILED row + newer other-hash row overwriting latest_success!
        self.p._reset_run_state()
        t3 = self.auto('same_dest', name='SameDest.S03.2025.Complete.1080p.WEB-DL', kind='tv', tmdb=261661,
                       state='stoppedDL', progress=0.5, username=self.p.plugin_name)
        self.records['same_dest'].seasons = 'S03'
        self.records['same_dest'].episodes = ''
        t3.added_on = int(now - 95000)
        self.files['same_dest'] = [
            self.file('SameDest.S03/SameDest.S03E01.1080p.mkv', index=0, priority=1, progress=1.0, size=2000),
            self.file('SameDest.S03/SameDest.S03E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        shared_d = self.library_file('SameDest.S03E01.1080p.mkv', type='tv', tmdbid=261661,
                                     seasons='S03', episodes='E01', download_hash='same_dest', date=cur_date)
        self.library_file('SameDest.S03E01.1080p.mkv', type='tv', tmdbid=261661,
                          seasons='S03', episodes='E01', download_hash='other_newer', date=newer_date)
        (self.library / 'SameDest.S03E01.1080p.mkv').write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'complete': True, 'sampled_at': now, 'account_id': 'acct1',
            'receipts': [{'account_id': 'acct1', 'target_path': shared_d.dest, 'status': 'FAILED',
                          'task_status': 'FAILED', 'phase': 'FAILED', 'size': 2000, 'bytes_uploaded': 0,
                          'updated_at': now - 10}],
        }))
        self.p._receipts_cache = None
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})['same_dest'] = {
            'added_on': t3.added_on, 'guard_paused': True, 'guard_pause_added_on': t3.added_on,
            'guard_paused_at': now - 90000, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
            'unresolved_since': {'0': now - 90000}, 'states': {'0': 'UNKNOWN', '1': 'UNKNOWN'}, 'skipped': [],
        }
        self.p._schedule_tables.clear()
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t3])
        self.assertEqual(self.files['same_dest'][0].priority, 1)
        self.assertNotIn(0, self.p.data['file_upload_guard']['qb']['same_dest'].get('stale_skipped', []))

    def test_p1_5_readded_old_with_full_snapshot_stays_frozen(self):
        from test_qboptimizerplus_v11242 import _TvMockMixin
        FakeMediaType, FakeMeta, FakeMediaChain, fake_media = _TvMockMixin()._mock_tv_modules(
            title='Knot', year='2021', tmdb=502,
        )
        now = self.clock.now
        old_readded = Obj(hash='old_r', name='Knot.S01.2021.1080p', state='downloading',
                          added_on=int(now - 50), progress=0.1)
        cand = Obj(hash='cand_r', name='Knot.2021.Complete.2160p', state='stoppedDL',
                   added_on=int(now - 22000), progress=0.0)
        self.files['cand_r'] = [self.file('Season 1/Knot.E01.2160p.mkv', index=0, priority=1, size=2000)]
        self.p._protected_hashes.add('cand_r')
        self.p.data['replacement_blocked'] = {'qb': {
            'cand_r': {
                'added_on': cand.added_on, 'old_hash': 'old_r', 'old_added_on': int(now - 25000),
                'old_tmdb_id': '502', 'seasons': [1], 'episode_pairs': [[1, 1]], 'reason': 'season_mismatch',
            }
        }}
        with patch.dict('sys.modules', {
            'app.chain.media': SimpleNamespace(MediaChain=FakeMediaChain),
            'app.core.metainfo': SimpleNamespace(MetaInfo=FakeMeta),
            'app.schemas.types': SimpleNamespace(MediaType=FakeMediaType),
        }), patch.object(self.p, '_original_identity', return_value=fake_media), \
                patch.object(self.p, '_same_media', return_value=True):
            self.p._recheck_replacement_blocked(self.downloader, [old_readded, cand])
        self.assertIn('cand_r', self.p.data['replacement_blocked']['qb'])
        self.assertIn('cand_r', self.p._protected_hashes)

    def test_p1_6a_dir_residual_episodes_and_p1_6b_extra_only_eviction_and_p1_7_pixel_res_mismatch(self):
        # P1-6A: Chinese episode and NxM in directory components rejected
        self.assertEqual(self.p._parse_transfer_src_se('S02/第2集/Show.S02E01.mkv'), (None, None))
        self.assertEqual(self.p._parse_transfer_src_se('S02/2x02/Show.S02E01.mkv'), (None, None))
        self.assertEqual(self.p._parse_transfer_src_se('S02/Show.S02E01.1080p.mkv'), (2, 1))

        # P1-7: 3840x2160 inside 1080p pack MUST be rejected, while 1920x1080 passes
        ver1080 = ('tv', 42, '1080p', 'SDR', '', 1)
        self.assertIsNone(self.p._parse_season_pack_media_file('Show.E02.3840x2160.mkv', ver1080))
        self.assertEqual(
            self.p._parse_season_pack_media_file('Show.E02.1920x1080.mkv', ver1080),
            {('tv', 42, '1080p', 'SDR', '', 1, 2)},
        )

        # P1-6B: TMDB 42 ONLY exists in _guard_extra_targets (main _content_targets empty) ->
        # single refresh for TMDB 99 sharing same dest MUST evict _guard_extra_targets[42]!
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        self.p._reset_run_state()
        self.p._enable_spool_guard = False
        r42 = self.library_file('ExtraOnly.2024.1080p.mkv', type='movie', tmdbid=42, download_hash='h42', date=cur_date)
        (self.library / 'ExtraOnly.2024.1080p.mkv').write_bytes(b'x' * 2000)
        t42 = self.auto('t42_extra', name='ExtraOnly.2024.1080p.WEB-DL', kind='movie', tmdb=42,
                        state='downloading', progress=0.5)
        self.files['t42_extra'] = [self.file('ExtraOnly.2024.1080p.WEB-DL.mkv', index=0, priority=1, progress=0.5, size=2000)]
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.assertFalse(self.p._upload_blocked(self.downloader, t42, refresh=True))
        self.assertIn(42, self.p._guard_extra_targets)
        self.assertEqual(self.p._content_targets, {})

        # Add TMDB 99 conflict on the exact same dest and run _refresh_single_content_dup(99)
        self.library_file('ExtraOnly.2024.1080p.mkv', type='movie', tmdbid=99, download_hash='h99', date=cur_date)
        m99 = self.auto('m99_extra', name='Other99.2024.1080p.WEB-DL', kind='movie', tmdb=99, state='stoppedDL', progress=0.0)
        self.p._refresh_single_content_dup(self.downloader, m99, self.clock.now + 5)
        self.assertNotIn(42, self.p._guard_extra_targets)
        # P1-6B: default _upload_blocked (refresh=False, NO manual _evidence_cache.pop) AND refresh=True both re-evaluate!
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.assertTrue(self.p._upload_blocked(self.downloader, t42))
            self.assertEqual(self.p._evidence_cache['t42_extra']['library_guard'], set())
            self.assertTrue(self.p._upload_blocked(self.downloader, t42, refresh=True))
        self.assertEqual(self.p._evidence_cache['t42_extra']['library_guard'], set())


class V11242CodexRound3ClosureTests(_TvMockMixin, GuardCase):
    """Codex 6.3 三轮终审全部 1 P0 + 8 P1 对抗回归测试。"""

    def test_p0_1a_r3_bracket_word_ordinal_and_dir_ep_blocked_with_real_delete_positive_control(self):
        from pathlib import Path
        _, FakeMeta, FakeMediaChain, fake_media = self._mock_tv_modules(title='Knot', year='2021', tmdb=601)
        ver = ('tv', 601, '2160p', 'SDR', '', 1)
        bad_cases = [
            ('Season [02]', 'Knot.E01.2160p.mkv'),
            ('Season (2)', 'Knot.E01.2160p.mkv'),
            ('Season #2', 'Knot.E01.2160p.mkv'),
            ('Season Eleven', 'Knot.E01.2160p.mkv'),
            ('2ndSeason', 'Knot.E01.2160p.mkv'),
            ('Season [01-02]', 'Knot.E01.2160p.mkv'),
            ('S01E02', 'Knot.E01.2160p.mkv'),
            ('S01/第2集', 'Knot.E01.2160p.mkv'),
            ('Season Zero', 'Knot.E01.2160p.mkv'),
            ('2季', 'Knot.E01.2160p.mkv'),
            ('二季', 'Knot.E01.2160p.mkv'),
            ('全2季', 'Knot.E01.2160p.mkv'),
            ('1-2季', 'Knot.E01.2160p.mkv'),
            ('S[02]', 'Knot.E01.2160p.mkv'),
        ]
        for bad_dir, _ in bad_cases:
            for fn in ('Knot.E01.2160p.mkv', 'Knot.EP01.2160p.mkv', 'Knot.S01EP01.2160p.mkv'):
                self.assertIsNone(
                    self.p._parse_season_pack_media_file(f'{bad_dir}/{fn}', ver),
                    f'{bad_dir}/{fn} must be rejected by EP parser',
                )
        good_cases = [
            ('Season 1', 'Knot.E01.2160p.mkv'),
            ('Knot.S01E01.2160p', 'Knot.S01E01.2160p.mkv'),
        ]
        now = self.clock.now
        for idx, (cand_dir, cand_fn, should_delete) in enumerate(
            [(d, fn, False) for d, fn in bad_cases] + [(d, fn, True) for d, fn in good_cases]
        ):
            self.p._reset_run_state()
            self.p._paths_known = True
            self.p._enable_library_dup_guard = False
            self.torrents.clear()
            self.qbc.torrents_delete.reset_mock()
            old_h, new_h = f'old_r3_{idx}', f'new_r3_{idx}'
            old = self.auto(old_h, name='Knot.S01.2021.1080p', kind='tv', tmdb=601, state='stoppedDL', progress=0.5)
            old.added_on = int(now - 3600)
            self.records[old_h].seasons = 'S01'
            self.records[old_h].episodes = ''
            self.records[old_h].title = 'Knot'
            self.records[old_h].year = '2021'
            self.records[old_h].type = '电视剧'
            old_payload = Path(old.save_path) / 'Knot.S01' / 'Knot.S01E01.1080p.mkv'
            old_payload.parent.mkdir(parents=True, exist_ok=True)
            old_payload.write_bytes(b'x' * 1000)
            new = self.torrent(new_h, name='Knot.2021.Complete.2160p', state='stoppedDL', progress=0.0)
            new.added_on = int(now - 100)
            self.files[old_h] = [self.file('Knot.S01/Knot.S01E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000)]
            self.files[new_h] = [self.file(f'{cand_dir}/{cand_fn}', index=0, priority=1, progress=0.0, size=2000)]
            pending = {
                old_h: {
                    'downloader': 'qb', 'old_added_on': old.added_on, 'new_hash': new_h,
                    'new_added_on': new.added_on, 'old_save_path': old.save_path, 'old_tops': ['Knot.S01'],
                    'candidate_hashes': [new_h], 'candidate_tmdbid': 601, 'old_tmdb_id': 601,
                    'seasons': [1], 'episode_pairs': [[1, 1]], 'submitted_at': now - 120,
                    'require_fresh_session': False,
                }
            }
            self.p.data['replacement_pending'] = pending
            self.p.data['replacement_blocked'] = {}
            res_map = {'status': 'pending', 'reason': ''}
            with patch('app.chain.media.MediaChain', FakeMediaChain), \
                    patch('app.core.metainfo.MetaInfo', FakeMeta), \
                    patch.dict(self.p._original_identity.__globals__, {
                        'MediaChain': FakeMediaChain, 'MetaInfo': FakeMeta,
                    }), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._poll_replacement(
                    self.downloader, old, pending[old_h], pending, res_map,
                    [old, new], deadline=self.clock.now + 10,
                )
            if should_delete:
                self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes=old_h)
                self.assertEqual(res_map['status'], 'replaced')
            else:
                self.qbc.torrents_delete.assert_not_called()
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}),
                              f'{cand_dir}/{cand_fn} must freeze candidate in replacement_blocked')

    def test_p1_1_r3_s01_complete_chs_collection_no_typeerror_paired_with_roman_reject(self):
        good_titles = [
            'Show.S01-Complete.1080p.WEB-DL',
            'Show.S01-CHS.1080p.WEB-DL',
            'Show.Season 1 - Complete.1080p',
            'Show.S01-Collection.1080p',
            'Show.S01-C.1080p',
        ]
        ver = ('tv', 42, '1080p', 'SDR', '', 1)
        for title in good_titles:
            self.assertTrue(self.p._text_seasons_consistent(title, {1}), title)
            self.assertEqual(self.p._parse_transfer_src_se(f'{title}/Show.S01E01.1080p.mkv'), (1, 1), title)
            self.assertEqual(
                self.p._parse_season_pack_media_file(f'{title}/Show.S01E01.1080p.mkv', ver),
                {('tv', 42, '1080p', 'SDR', '', 1, 1)},
                title,
            )
        # Paired Roman rejections must still reject without raising
        for bad in ('Show.S01-II.1080p', 'Show.S01-IV.1080p', 'Show.Season XL.1080p', 'Show.Season [II].1080p'):
            self.assertFalse(self.p._text_seasons_consistent(bad, {1}), bad)

    def test_p1_4a_r3_own_session_negative_overrides_all_positive_evidence_and_cross_resolution(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        old_date = datetime.fromtimestamp(now - 7200).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r3_p14a_receipts.json'

        def write_receipts(entries):
            receipts_file.write_text(json.dumps({
                'sampled_at': now, 'complete': True, 'account_id': '1', 'receipts': entries,
            }), encoding='utf-8')
            self.p._receipts_cache = None

        def make_rcpt(target, state, sz=2000):
            if state == 'FAILED':
                return {'account_id': '1', 'target_path': target, 'status': 'FAILED', 'task_status': 'FAILED',
                        'phase': 'FAILED', 'size': sz, 'bytes_uploaded': 0, 'updated_at': now - 10}
            if state == 'ERROR':
                return {'account_id': '1', 'target_path': target, 'status': 'ERROR', 'task_status': 'ERROR',
                        'phase': 'ERROR', 'size': sz, 'bytes_uploaded': 0, 'updated_at': now - 10}
            if state == 'UPLOADING':
                return {'account_id': '1', 'target_path': target, 'status': 'UPLOADING', 'task_status': 'RUNNING',
                        'phase': 'UPLOADING', 'size': sz, 'bytes_uploaded': 500, 'updated_at': now - 10}
            return {'account_id': '1', 'target_path': target, 'status': 'DONE', 'task_status': 'SUCCEEDED',
                    'phase': 'COMPLETED', 'size': sz, 'bytes_uploaded': sz, 'uploaded_at': now - 300, 'updated_at': now - 300}

        for bad_state in ('FAILED', 'ERROR', 'UPLOADING'):
            # (1) Other hash exact move matching src -> overridden by own-session alias negative receipt
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._spool_receipts_file = str(receipts_file)
            self.p._spool_account_id = '1'
            self.p._round_deadline = now + 30
            t = self.auto(f'neg_m_{bad_state}', name='Show.S02.2025.1080p.WEB-DL', kind='tv', tmdb=401,
                          state='downloading', progress=0.5)
            self.records[t.hash].seasons = 'S02'
            self.records[t.hash].episodes = ''
            t.added_on = int(now - 3600)
            self.files[t.hash] = [self.file('Show.S02/Show.S02E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000)]
            src_p = f'{t.save_path}/Show.S02/Show.S02E01.1080p.mkv'
            alias_dest = str(self.library / f'Show.S01E01.alias.{bad_state}.1080p.mkv')
            other_dest = str(self.library / f'Show.S02E01.other.{bad_state}.1080p.mkv')
            (self.library / f'Show.S02E01.other.{bad_state}.1080p.mkv').write_bytes(b'x' * 2000)
            self.library_file(f'Show.S01E01.alias.{bad_state}.1080p.mkv', type='tv', tmdbid=401,
                              download_hash=t.hash, src=src_p, date=cur_date, seasons='S01', episodes='E01')
            (self.library / f'Show.S01E01.alias.{bad_state}.1080p.mkv').unlink(missing_ok=True)
            other_row = Obj(src=src_p, dest=other_dest, target_path=other_dest, status=True, mode='move',
                            tmdbid=401, download_hash='other_hash', date=cur_date, size=2000, account_id='1')
            write_receipts([make_rcpt(alias_dest, bad_state), make_rcpt(other_dest, 'DONE')])
            with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[other_row]):
                self.assertTrue(self.p._upload_blocked(self.downloader, t, refresh=True), f'other exact move {bad_state}')
            self.assertNotEqual(self.p.data['file_upload_guard']['qb'][t.hash]['states'].get('0'), 'CONFIRMED')

            # (2) Pre-add other hash prior library move -> overridden
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._spool_receipts_file = str(receipts_file)
            self.p._spool_account_id = '1'
            self.p._round_deadline = now + 30
            t2 = self.auto(f'neg_p_{bad_state}', name='Show.S02.2025.1080p.WEB-DL', kind='tv', tmdb=402,
                           state='downloading', progress=0.5)
            self.records[t2.hash].seasons = 'S02'
            self.records[t2.hash].episodes = ''
            t2.added_on = int(now - 3600)
            self.files[t2.hash] = [self.file('Show.S02/Show.S02E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000)]
            src_p2 = f'{t2.save_path}/Show.S02/Show.S02E01.1080p.mkv'
            alias_dest2 = str(self.library / f'Show.S01E01.prior.{bad_state}.1080p.mkv')
            prior_dest = str(self.library / f'Show.S02E01.priorok.{bad_state}.1080p.mkv')
            (self.library / f'Show.S02E01.priorok.{bad_state}.1080p.mkv').write_bytes(b'x' * 2000)
            self.library_file(f'Show.S01E01.prior.{bad_state}.1080p.mkv', type='tv', tmdbid=402,
                              download_hash=t2.hash, src=src_p2, date=cur_date, seasons='S01', episodes='E01')
            (self.library / f'Show.S01E01.prior.{bad_state}.1080p.mkv').unlink(missing_ok=True)
            prior_row = Obj(src=src_p2, dest=prior_dest, target_path=prior_dest, status=True, mode='move',
                            tmdbid=402, download_hash='prior_gone', date=old_date, size=2000, account_id='1')
            write_receipts([make_rcpt(alias_dest2, bad_state), make_rcpt(prior_dest, 'DONE')])
            with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[prior_row]), \
                    patch.object(self.p, '_automatic_media', return_value=True):
                self.assertTrue(self.p._upload_blocked(self.downloader, t2, refresh=True), f'prior move {bad_state}')
            self.assertNotEqual(self.p.data['file_upload_guard']['qb'][t2.hash]['states'].get('0'), 'CONFIRMED')

            # (3) Existing confirmed_files cache -> overridden
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._spool_receipts_file = str(receipts_file)
            self.p._spool_account_id = '1'
            self.p._round_deadline = now + 30
            t3 = self.auto(f'neg_c_{bad_state}', name='Show.S02.2025.1080p.WEB-DL', kind='tv', tmdb=403,
                           state='downloading', progress=0.5)
            self.records[t3.hash].seasons = 'S02'
            self.records[t3.hash].episodes = ''
            t3.added_on = int(now - 3600)
            self.files[t3.hash] = [self.file('Show.S02/Show.S02E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000)]
            src_p3 = f'{t3.save_path}/Show.S02/Show.S02E01.1080p.mkv'
            alias_dest3 = str(self.library / f'Show.S01E01.conf.{bad_state}.1080p.mkv')
            cached_dest = str(self.library / f'Show.S02E01.cached.{bad_state}.1080p.mkv')
            (self.library / f'Show.S02E01.cached.{bad_state}.1080p.mkv').write_bytes(b'x' * 2000)
            self.library_file(f'Show.S01E01.conf.{bad_state}.1080p.mkv', type='tv', tmdbid=403,
                              download_hash=t3.hash, src=src_p3, date=cur_date, seasons='S01', episodes='E01')
            (self.library / f'Show.S01E01.conf.{bad_state}.1080p.mkv').unlink(missing_ok=True)
            self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[t3.hash] = {
                'added_on': t3.added_on,
                'confirmed_files': {'0': {'src': src_p3, 'dest': cached_dest, 'target_path': cached_dest,
                                          'size': 2000, 'uploaded_at': now - 300, 'account_id': '1'}},
            }
            write_receipts([make_rcpt(alias_dest3, bad_state), make_rcpt(cached_dest, 'DONE')])
            with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.assertTrue(self.p._upload_blocked(self.downloader, t3, refresh=True), f'confirmed cache {bad_state}')
            self.assertNotEqual(self.p.data['file_upload_guard']['qb'][t3.hash]['states'].get('0'), 'CONFIRMED')

            # (4) Cross-resolution own-session alias (2160p dest vs 1080p src) + another 1080p success target -> blocked
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._spool_receipts_file = str(receipts_file)
            self.p._spool_account_id = '1'
            self.p._round_deadline = now + 30
            t4 = self.auto(f'neg_xr_{bad_state}', name='Show.S02.2025.1080p.WEB-DL', kind='tv', tmdb=404,
                           state='downloading', progress=0.5)
            self.records[t4.hash].seasons = 'S02'
            self.records[t4.hash].episodes = ''
            t4.added_on = int(now - 3600)
            self.files[t4.hash] = [
                self.file('Show.S02/Show.S02E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
                self.file('Show.S02/Show.S02E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
            ]
            src_p4 = f'{t4.save_path}/Show.S02/Show.S02E01.1080p.mkv'
            alias_2160 = str(self.library / f'Show.S01E01.2160p.{bad_state}.mkv')
            other_1080 = str(self.library / f'Show.S02E01.1080p.ok.{bad_state}.mkv')
            (self.library / f'Show.S02E01.1080p.ok.{bad_state}.mkv').write_bytes(b'x' * 2000)
            self.library_file(f'Show.S01E01.2160p.{bad_state}.mkv', type='tv', tmdbid=404,
                              download_hash=t4.hash, src=src_p4, date=cur_date, seasons='S01', episodes='E01')
            (self.library / f'Show.S01E01.2160p.{bad_state}.mkv').unlink(missing_ok=True)
            self.library_file(f'Show.S02E01.1080p.ok.{bad_state}.mkv', type='tv', tmdbid=404,
                              download_hash='other_1080', src='/downloads/other/Show.S02E01.1080p.mkv',
                              date=cur_date, seasons='S02', episodes='E01')
            write_receipts([make_rcpt(alias_2160, bad_state), make_rcpt(other_1080, 'DONE')])
            with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.assertTrue(self.p._upload_blocked(self.downloader, t4, refresh=True), f'cross-res {bad_state}')
            self.assertNotEqual(self.p.data['file_upload_guard']['qb'][t4.hash]['states'].get('0'), 'CONFIRMED')

            # (5) Cross-resolution own-session alias ONLY (vanished 90,000s) -> NEVER enters stale_skipped!
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._spool_receipts_file = str(receipts_file)
            self.p._spool_account_id = '1'
            self.p._round_deadline = now + 30
            t5 = self.auto(f'neg_xs_{bad_state}', name='Show.S02.2025.1080p.WEB-DL', kind='tv', tmdb=405,
                           state='stoppedDL', progress=0.5)
            self.records[t5.hash].seasons = 'S02'
            self.records[t5.hash].episodes = ''
            t5.added_on = int(now - 95000)
            self.files[t5.hash] = [
                self.file('Show.S02/Show.S02E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
                self.file('Show.S02/Show.S02E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
            ]
            src_p5 = f'{t5.save_path}/Show.S02/Show.S02E01.1080p.mkv'
            alias_only = str(self.library / f'Show.S01E01.2160p.only.{bad_state}.mkv')
            self.library_file(f'Show.S01E01.2160p.only.{bad_state}.mkv', type='tv', tmdbid=405,
                              download_hash=t5.hash, src=src_p5, date=cur_date, seasons='S01', episodes='E01')
            (self.library / f'Show.S01E01.2160p.only.{bad_state}.mkv').unlink(missing_ok=True)
            self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[t5.hash] = {
                'added_on': t5.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
                'unresolved_since': {'0': now - 90000}, 'states': {'0': 'UNKNOWN'},
                'guard_paused': True, 'guard_pause_added_on': t5.added_on, 'guard_paused_at': now - 90000,
            }
            write_receipts([make_rcpt(alias_only, bad_state)])
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t5])
            self.assertEqual(self.files[t5.hash][0].priority, 1, f'cross-res only must keep priority 1 ({bad_state})')
            self.assertNotIn(0, self.p.data['file_upload_guard']['qb'][t5.hash].get('stale_skipped', []))

    def test_p1_4b_r3_db_timeout_blocks_new_and_reused_stale_skipped(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r3_p14b_receipts.json'
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = now + 30
        alias_dest = str(self.library / 'Show.S01E01.dbto.1080p.mkv')
        receipts_file.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': alias_dest, 'status': 'FAILED', 'task_status': 'FAILED',
                          'phase': 'FAILED', 'size': 2000, 'bytes_uploaded': 0, 'updated_at': now - 10}],
        }), encoding='utf-8')
        self.p._receipts_cache = None

        # (a) Priority 1 + DB timeout -> MUST NOT create stale_skipped=[0]
        t1 = self.auto('dbto_new', name='Show.S02.2025.1080p.WEB-DL', kind='tv', tmdb=411,
                       state='stoppedDL', progress=0.5)
        self.records[t1.hash].seasons = 'S02'
        self.records[t1.hash].episodes = ''
        t1.added_on = int(now - 95000)
        src_p = f'{t1.save_path}/Show.S02/Show.S02E01.1080p.mkv'
        self.files[t1.hash] = [
            self.file('Show.S02/Show.S02E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('Show.S02/Show.S02E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        self.library_file('Show.S01E01.dbto.1080p.mkv', type='tv', tmdbid=411,
                          download_hash=t1.hash, src=src_p, date=cur_date, seasons='S01', episodes='E01')
        (self.library / 'Show.S01E01.dbto.1080p.mkv').unlink(missing_ok=True)
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[t1.hash] = {
            'added_on': t1.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
            'unresolved_since': {'0': now - 90000}, 'states': {'0': 'UNKNOWN'},
            'guard_paused': True, 'guard_pause_added_on': t1.added_on, 'guard_paused_at': now - 90000,
        }
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]), \
                patch.object(self.p, '_content_transfer_targets', return_value=None):
            self.p._recheck_upload_guard_paused(self.downloader, [t1])
        self.assertEqual(self.files[t1.hash][0].priority, 1)
        self.assertNotIn(0, self.p.data['file_upload_guard']['qb'][t1.hash].get('stale_skipped', []))

        # (b) Existing stale_skipped=[0] + priority 0 + progress 0 + DB timeout -> MUST block (return True)
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = now + 30
        self.files[t1.hash][0].priority = 0
        self.files[t1.hash][0].progress = 0.0
        self.p.data['file_upload_guard']['qb'][t1.hash] = {
            'added_on': t1.added_on, 'stale_skipped': [0], 'initial_selected': [0, 1],
        }
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]), \
                patch.object(self.p, '_content_transfer_targets', return_value=None):
            self.assertTrue(self.p._upload_blocked(self.downloader, t1, refresh=True))

        # (c) Positive control (next round with working DB): catches FAILED and revokes stale_skipped
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = now + 30
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.assertTrue(self.p._upload_blocked(self.downloader, t1, refresh=True))
        self.assertNotIn(0, self.p.data['file_upload_guard']['qb'][t1.hash].get('stale_skipped', []))

    def test_p1_3_r3_same_size_target_shared_move_and_diskless_respect_deadline(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r3_p13_receipts.json'
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = False
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        dest_p = self.library / 'DeadlineTest.2024.1080p.mkv'
        dest_p.write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(dest_p), 'status': 'DONE',
                          'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                          'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
        }), encoding='utf-8')
        self.p._receipts_cache = None

        # (a) _same_size_target slow getsize (1.5s > 1.0s budget) must roll back CONFIRMED -> UNKNOWN
        t = self.torrent('dl_size', name='DeadlineTest.2024.1080p', state='stoppedDL', progress=0.5)
        t.added_on = int(now - 3600)
        f0 = self.file('DeadlineTest.2024.1080p.mkv', index=0, priority=1, progress=0.5, size=2000)
        self.files[t.hash] = [f0]
        src_p = f'{t.save_path}/DeadlineTest.2024.1080p.mkv'
        row = Obj(src=src_p, dest=str(dest_p), target_path=str(dest_p), status=True, mode='move',
                  tmdbid=420, download_hash=t.hash, date=cur_date, size=2000, account_id='1')
        self.p._round_deadline = self.clock.now + 1.0
        orig_getsize = __import__('os').path.getsize

        def slow_getsize(path):
            if str(path) == str(dest_p):
                self.clock.sleep(1.5)
            return orig_getsize(path)

        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[row]), \
                patch('os.path.getsize', side_effect=slow_getsize):
            self.assertTrue(self.p._upload_blocked(self.downloader, t, refresh=True))
        self.assertEqual(self.p._evidence_cache[t.hash]['moved'], set())
        self.assertNotEqual(self.p.data['file_upload_guard']['qb'][t.hash]['states'].get('0'), 'CONFIRMED')

        # (b) _shared_move slow receipt read (1.5s > 1.0s _round_deadline) must return False
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._receipts_cache = None
        dup = self.torrent('dl_dup', name='DeadlineTest.2024.1080p', state='stoppedDL', progress=0.0)
        dup.added_on = int(now - 100)
        keeper = self.torrent('dl_keep', name='DeadlineTest.2024.1080p', state='stoppedDL', progress=1.0)
        keeper.added_on = int(now - 3600)
        row_keep = Obj(src=src_p, dest=str(dest_p), target_path=str(dest_p), status=True, mode='move',
                       tmdbid=420, download_hash=keeper.hash, date=cur_date, size=2000, account_id='1')
        self.p._round_deadline = self.clock.now + 1.0
        orig_receipt = self.p._receipt_state

        def slow_receipt(*args, **kwargs):
            self.clock.sleep(1.5)
            return orig_receipt(*args, **kwargs)

        with patch.object(self.p, '_receipt_state', side_effect=slow_receipt):
            self.assertFalse(self.p._shared_move(dup, keeper, f0, row_keep, None, False, False))

        # (c) _diskless_file_status slow receipt read (1.5s > 1.0s deadline) must return 'deadline'
        self.p._receipts_cache = None
        hist = Obj(download_hash=t.hash, tmdbid=420, type='电影', year='2024')
        audit = {'conflicts': set(), 'meta': {}, 'stats': {'parse_calls': 0}}
        dl = self.clock.now + 1.0
        with patch.object(self.p, '_receipt_state', side_effect=slow_receipt):
            st = self.p._diskless_file_status(t, f0, hist, {src_p: row}, dl, audit)
        self.assertEqual(st, 'deadline')

    def test_p1_5_r3_old_dh_parse_failure_or_missing_tmdb_stays_frozen(self):
        _, FakeMeta, FakeMediaChain, fake_media = self._mock_tv_modules(title='Knot', year='2021', tmdb=502)
        now = self.clock.now
        cases = [
            ('wrong_tmdb', Obj(download_hash='old_gone_r3', tmdbid=503, seasons='S01', episodes='E01'), False),
            ('wrong_season', Obj(download_hash='old_gone_r3', tmdbid=502, seasons='S02', episodes='E01'), False),
            ('unparsed_season_word', Obj(download_hash='old_gone_r3', tmdbid=502, seasons='Season 2', episodes='E01'), False),
            ('unparsed_multi_slash', Obj(download_hash='old_gone_r3', tmdbid=502, seasons='S01/S02', episodes='E01'), False),
            ('missing_tmdb', Obj(download_hash='old_gone_r3', tmdbid=None, seasons='S01', episodes='E01'), False),
            ('positive_exact_match', Obj(download_hash='old_gone_r3', tmdbid=502, seasons='S01', episodes='E01'), True),
        ]
        for label, dh_row, should_unfreeze in cases:
            self.p._reset_run_state()
            cand_h = f'cand_r3_{label}'
            cand = self.torrent(cand_h, name='Knot.2021.Complete.2160p', state='stoppedDL', progress=0.0)
            cand.added_on = int(now - 25000)
            self.files[cand_h] = [self.file('Season 1/Knot.E01.2160p.mkv', index=0, priority=1, progress=0.0, size=2000)]
            self.p.data['replacement_blocked'] = {
                'qb': {
                    cand_h: {
                        'added_on': cand.added_on, 'old_hash': 'old_gone_r3', 'old_added_on': int(now - 30000),
                        'old_tmdb_id': 502, 'seasons': [1], 'episode_pairs': [],
                        'reason': 'season_mismatch', 'blocked_at': now - 25000, 'rechecked_at': now - 25000,
                    }
                }
            }
            self.p._content_histories = {'old_gone_r3': dh_row}
            with patch('app.chain.media.MediaChain', FakeMediaChain), \
                    patch('app.core.metainfo.MetaInfo', FakeMeta):
                self.p._recheck_replacement_blocked(self.downloader, [cand])
            still_frozen = cand_h in self.p.data.get('replacement_blocked', {}).get('qb', {})
            self.assertEqual(not still_frozen, should_unfreeze, f'P1-5 case {label}: still_frozen={still_frozen}')

    def test_p1_6a_r3_dir_residual_version_roman_glued_ep_and_bracket_season(self):
        bad_paths = [
            'S02/2x02v2/Show.S02E01.1080p.mkv',
            'S02/第Ⅱ集/Show.S02E01.1080p.mkv',
            'S02/ShowEP02/Show.S02E01.1080p.mkv',
            'S02/Season [03]/Show.S02E01.1080p.mkv',
        ]
        for bp in bad_paths:
            self.assertEqual(self.p._parse_transfer_src_se(bp), (None, None), bp)
        self.assertEqual(self.p._parse_transfer_src_se('S02/Show.S02E01.1080p.mkv'), (2, 1))

    def test_p1_7_r3_spaced_and_extra_pixel_dims_rejected_in_pack(self):
        ver1080 = ('tv', 42, '1080p', 'SDR', '', 1)
        for bad_path in (
            '3840 x 2160/Show.E02.mkv',
            'Show.3840 x 2160.E02.mkv',
            '720x480/Show.E02.mkv',
            '720 x 480/Show.E02.mkv',
            '640x360/Show.E02.mkv',
        ):
            self.assertIsNone(self.p._parse_season_pack_media_file(bad_path, ver1080), bad_path)
        self.assertEqual(
            self.p._parse_season_pack_media_file('Show.E02.1920 x 1080.mkv', ver1080),
            {('tv', 42, '1080p', 'SDR', '', 1, 2)},
        )


class V11242CodexRound4ClosureTests(_TvMockMixin, GuardCase):
    """Codex 6.3 四轮终审全部 2 P0 + 6 P1 对抗回归测试。"""

    def test_p0_1_r4_glued_season_and_separated_episode_dirs_never_delete_old(self):
        from pathlib import Path
        _, FakeMeta, FakeMediaChain, fake_media = self._mock_tv_modules(title='Knot', year='2021', tmdb=601)
        bad_paths = [
            'KnotS[02]/Knot.E01.2160p.mkv',
            'Knot2ndSeason/Knot.E01.2160p.mkv',
            'KnotSecondSeason/Knot.E01.2160p.mkv',
            'S01E 02/Knot.E01.2160p.mkv',
            'S01E[02]/Knot.E01.2160p.mkv',
            'S01EP.02/Knot.E01.2160p.mkv',
            'S01/Show2x02/Knot.E01.2160p.mkv',
            'KnotS[02]/Knot.S01E01.2160p.mkv',
            'S01E[02]/Knot.S01E01.2160p.mkv',
        ]
        now = self.clock.now
        for idx, (cand_rel, should_delete) in enumerate(
            [(p, False) for p in bad_paths] + [('Season 1/Knot.S01E01.2160p.mkv', True)]
        ):
            self.p._reset_run_state()
            self.p._paths_known = True
            self.p._enable_library_dup_guard = True
            self.torrents.clear()
            self.qbc.torrents_delete.reset_mock()
            old_h, new_h = f'old_r4_{idx}', f'new_r4_{idx}'
            old = self.auto(old_h, name='Knot.S01.2021.1080p', kind='tv', tmdb=601, state='stoppedDL', progress=0.5)
            old.added_on = int(now - 3600)
            self.records[old_h].seasons = 'S01'
            self.records[old_h].episodes = ''
            self.records[old_h].title = 'Knot'
            self.records[old_h].year = '2021'
            self.records[old_h].type = '电视剧'
            old_payload = Path(old.save_path) / 'Knot.S01' / 'Knot.S01E01.1080p.mkv'
            old_payload.parent.mkdir(parents=True, exist_ok=True)
            old_payload.write_bytes(b'x' * 1000)
            new = self.torrent(new_h, name='Knot.2021.Complete.2160p', state='stoppedDL', progress=0.0)
            new.added_on = int(now - 100)
            self.files[old_h] = [self.file('Knot.S01/Knot.S01E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000)]
            self.files[new_h] = [self.file(cand_rel, index=0, priority=1, progress=0.0, size=2000)]
            pending = {
                old_h: {
                    'downloader': 'qb', 'old_added_on': old.added_on, 'new_hash': new_h,
                    'new_added_on': new.added_on, 'old_save_path': old.save_path, 'old_tops': ['Knot.S01'],
                    'candidate_hashes': [new_h], 'candidate_tmdbid': 601, 'old_tmdb_id': 601,
                    'seasons': [1], 'episode_pairs': [], 'submitted_at': now - 120,
                    'require_fresh_session': False,
                }
            }
            self.p.data['replacement_pending'] = pending
            self.p.data['replacement_blocked'] = {}
            res_map = {'status': 'pending', 'reason': ''}
            with patch('app.chain.media.MediaChain', FakeMediaChain), \
                    patch('app.core.metainfo.MetaInfo', FakeMeta), \
                    patch.dict(self.p._original_identity.__globals__, {
                        'MediaChain': FakeMediaChain, 'MetaInfo': FakeMeta,
                    }):
                self.p._poll_replacement(
                    self.downloader, old, pending[old_h], pending, res_map,
                    [old, new], deadline=self.clock.now + 10,
                )
            if should_delete:
                self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes=old_h)
                self.assertEqual(res_map['status'], 'replaced')
            else:
                self.qbc.torrents_delete.assert_not_called()
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}),
                              f'{cand_rel} must freeze candidate and never delete old')

    def test_p0_2_r4_old_torrent_dir_season_or_episode_conflict_blocks_replacement(self):
        from pathlib import Path
        _, FakeMeta, FakeMediaChain, fake_media = self._mock_tv_modules(title='Knot', year='2021', tmdb=601)
        bad_old_files = [
            'Season 2/Knot.E01.1080p.mkv',
            'Season 2/Knot.S01E01.1080p.mkv',
            'S01E02/Knot.E01.1080p.mkv',
        ]
        now = self.clock.now
        for idx, old_rel in enumerate(bad_old_files):
            for ep_pairs in ([[1, 1]], []):
                self.p._reset_run_state()
                self.p._paths_known = True
                self.p._enable_library_dup_guard = False
                self.torrents.clear()
                self.qbc.torrents_delete.reset_mock()
                old_h, new_h = f'old_dir_{idx}_{len(ep_pairs)}', f'new_dir_{idx}_{len(ep_pairs)}'
                old = self.auto(old_h, name='Knot.S01.2021.1080p', kind='tv', tmdb=601, state='stoppedDL', progress=0.5)
                old.added_on = int(now - 3600)
                self.records[old_h].seasons = 'S01'
                self.records[old_h].episodes = ''
                self.records[old_h].title = 'Knot'
                self.records[old_h].year = '2021'
                self.records[old_h].type = '电视剧'
                old_top = old_rel.split('/')[0]
                old_payload = Path(old.save_path) / old_rel
                old_payload.parent.mkdir(parents=True, exist_ok=True)
                old_payload.write_bytes(b'x' * 1000)
                new = self.torrent(new_h, name='Knot.2021.Complete.2160p', state='stoppedDL', progress=0.0)
                new.added_on = int(now - 100)
                self.files[old_h] = [self.file(old_rel, index=0, priority=1, progress=0.5, size=2000)]
                self.files[new_h] = [self.file('Season 1/Knot.S01E01.2160p.mkv', index=0, priority=1, progress=0.0, size=2000)]
                pending = {
                    old_h: {
                        'downloader': 'qb', 'old_added_on': old.added_on, 'new_hash': new_h,
                        'new_added_on': new.added_on, 'old_save_path': old.save_path, 'old_tops': [old_top],
                        'candidate_hashes': [new_h], 'candidate_tmdbid': 601, 'old_tmdb_id': 601,
                        'seasons': [1], 'episode_pairs': ep_pairs, 'submitted_at': now - 120,
                        'require_fresh_session': False,
                    }
                }
                self.p.data['replacement_pending'] = pending
                self.p.data['replacement_blocked'] = {}
                res_map = {'status': 'pending', 'reason': ''}
                with patch('app.chain.media.MediaChain', FakeMediaChain), \
                        patch('app.core.metainfo.MetaInfo', FakeMeta), \
                        patch.dict(self.p._original_identity.__globals__, {
                            'MediaChain': FakeMediaChain, 'MetaInfo': FakeMeta,
                        }):
                    self.p._poll_replacement(
                        self.downloader, old, pending[old_h], pending, res_map,
                        [old, new], deadline=self.clock.now + 10,
                    )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'old conflict {old_rel} must block replacement')

    def test_p1_1_r4_db_timeout_blocks_other_hash_exact_move_override(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r4_p11_receipts.json'
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = now + 30
        t = self.auto('r4_to_other', name='Show.S02.2025.1080p.WEB-DL', kind='tv', tmdb=431,
                      state='downloading', progress=0.5)
        self.records[t.hash].seasons = 'S02'
        self.records[t.hash].episodes = ''
        t.added_on = int(now - 3600)
        self.files[t.hash] = [self.file('Show.S02/Show.S02E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000)]
        cur_src = f'{t.save_path}/Show.S02/Show.S02E01.1080p.mkv'
        alias_dest = str(self.library / 'Show.S01E01.r4to.1080p.mkv')
        other_dest = str(self.library / 'Show.S02E01.r4other.1080p.mkv')
        (self.library / 'Show.S02E01.r4other.1080p.mkv').write_bytes(b'x' * 2000)
        self.library_file('Show.S01E01.r4to.1080p.mkv', type='tv', tmdbid=431,
                          download_hash=t.hash, src='/other/Show.S02/Show.S02E01.1080p.mkv',
                          date=cur_date, seasons='S01', episodes='E01')
        (self.library / 'Show.S01E01.r4to.1080p.mkv').unlink(missing_ok=True)
        other_row = Obj(src=cur_src, dest=other_dest, target_path=other_dest, status=True, mode='move',
                        tmdbid=431, download_hash='other_hash_r4', date=cur_date, size=2000, account_id='1')
        receipts_file.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [
                {'account_id': '1', 'target_path': alias_dest, 'status': 'FAILED', 'task_status': 'FAILED',
                 'phase': 'FAILED', 'size': 2000, 'bytes_uploaded': 0, 'updated_at': now - 10},
                {'account_id': '1', 'target_path': other_dest, 'status': 'DONE', 'task_status': 'SUCCEEDED',
                 'phase': 'COMPLETED', 'size': 2000, 'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300},
            ],
        }), encoding='utf-8')
        self.p._receipts_cache = None

        orig_query = self.p._query_content_transfers

        def slow_query(*args, **kwargs):
            self.clock.sleep(3.1)
            return orig_query(*args, **kwargs)

        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[other_row]), \
                patch.object(self.p, '_query_content_transfers', side_effect=slow_query):
            self.assertTrue(self.p._upload_blocked(self.downloader, t, refresh=True))
        self.assertEqual(self.p._evidence_cache[t.hash]['moved'], set())
        self.assertNotEqual(self.p.data['file_upload_guard']['qb'][t.hash]['states'].get('0'), 'CONFIRMED')

    def test_p1_2_r4_dest_fileitem_path_and_refresh_over_stale_empty_cache(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r4_p12_receipts.json'

        # (a) dest='' with real path in dest_fileitem.path -> caught, never stale-skipped
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = now + 30
        t1 = self.auto('r4_fi_only', name='Show.S02.2025.1080p.WEB-DL', kind='tv', tmdb=432,
                       state='stoppedDL', progress=0.5)
        self.records[t1.hash].seasons = 'S02'
        self.records[t1.hash].episodes = ''
        t1.added_on = int(now - 95000)
        src_p = f'{t1.save_path}/Show.S02/Show.S02E01.1080p.mkv'
        self.files[t1.hash] = [
            self.file('Show.S02/Show.S02E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('Show.S02/Show.S02E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        fi_dest = str(self.library / 'Show.S01E01.fionly.1080p.mkv')
        self.rows.append(Obj(
            id=9001, tmdbid=432, type='电视剧', title='Show', year='2025',
            seasons='S01', episodes='E01', status=True, mode='move',
            download_hash=t1.hash, src=src_p, dest='',
            dest_fileitem={'path': fi_dest, 'size': 2000}, date=cur_date,
        ))
        receipts_file.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': fi_dest, 'status': 'FAILED', 'task_status': 'FAILED',
                          'phase': 'FAILED', 'size': 2000, 'bytes_uploaded': 0, 'updated_at': now - 10}],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[t1.hash] = {
            'added_on': t1.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
            'unresolved_since': {'0': now - 90000}, 'states': {'0': 'UNKNOWN'},
            'guard_paused': True, 'guard_pause_added_on': t1.added_on, 'guard_paused_at': now - 90000,
        }
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t1])
        self.assertEqual(self.files[t1.hash][0].priority, 1)
        self.assertNotIn(0, self.p.data['file_upload_guard']['qb'][t1.hash].get('stale_skipped', []))
        self.assertIn(0, self.p.data['file_upload_guard']['qb'][t1.hash].get('receipt_errors', []))

        # (b) Cached empty TMDB snapshot -> new failed own-session row arrives -> refresh=True MUST catch it
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = now + 30
        t2 = self.auto('r4_stale_cache', name='Show.S02.2025.1080p.WEB-DL', kind='tv', tmdb=433,
                       state='stoppedDL', progress=0.5)
        self.records[t2.hash].seasons = 'S02'
        self.records[t2.hash].episodes = ''
        t2.added_on = int(now - 95000)
        src_p2 = f'{t2.save_path}/Show.S02/Show.S02E01.1080p.mkv'
        self.files[t2.hash] = [
            self.file('Show.S02/Show.S02E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('Show.S02/Show.S02E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        # Prime empty cache for TMDB 433
        self.p._guard_extra_targets[433] = ({}, {}, {}, {}, {})
        late_dest = str(self.library / 'Show.S01E01.latefail.1080p.mkv')
        self.library_file('Show.S01E01.latefail.1080p.mkv', type='tv', tmdbid=433,
                          download_hash=t2.hash, src=src_p2, date=cur_date, seasons='S01', episodes='E01')
        (self.library / 'Show.S01E01.latefail.1080p.mkv').unlink(missing_ok=True)
        receipts_file.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': late_dest, 'status': 'FAILED', 'task_status': 'FAILED',
                          'phase': 'FAILED', 'size': 2000, 'bytes_uploaded': 0, 'updated_at': now - 10}],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[t2.hash] = {
            'added_on': t2.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
            'unresolved_since': {'0': now - 90000}, 'states': {'0': 'UNKNOWN'},
            'guard_paused': True, 'guard_pause_added_on': t2.added_on, 'guard_paused_at': now - 90000,
        }
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t2])
        self.assertEqual(self.files[t2.hash][0].priority, 1)
        self.assertNotIn(0, self.p.data['file_upload_guard']['qb'][t2.hash].get('stale_skipped', []))
        self.assertIn(0, self.p.data['file_upload_guard']['qb'][t2.hash].get('receipt_errors', []))

    def test_p1_3_r4_failed_then_retried_succeeded_same_target_unfreezes(self):
        now = self.clock.now
        fail_date = datetime.fromtimestamp(now - 900).strftime('%Y-%m-%d %H:%M:%S')
        ok_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r4_p13_receipts.json'
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = now + 30
        t = self.auto('r4_retry_ok', name='RetryMovie.2024.1080p.WEB-DL', kind='movie', tmdb=420,
                      state='stoppedDL', progress=1.0)
        t.added_on = int(now - 3600)
        self.files[t.hash] = [self.file('RetryMovie.2024.1080p.WEB-DL.mkv', index=0, priority=1, progress=1.0, size=2000)]
        src_p = f'{t.save_path}/RetryMovie.2024.1080p.WEB-DL.mkv'
        dest_p = self.library / 'RetryMovie.2024.1080p.mkv'
        dest_p.write_bytes(b'x' * 2000)
        r_fail = Obj(id=1, tmdbid=420, type='电影', title='RetryMovie', year='2024',
                     status=False, mode='move', download_hash=t.hash, src=src_p,
                     dest=str(dest_p), target_path=str(dest_p), size=2000, date=fail_date, account_id='1')
        r_ok = Obj(id=2, tmdbid=420, type='电影', title='RetryMovie', year='2024',
                   status=True, mode='move', download_hash=t.hash, src=src_p,
                   dest=str(dest_p), target_path=str(dest_p), size=2000, date=ok_date, account_id='1')
        self.rows.extend([r_fail, r_ok])
        receipts_file.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(dest_p), 'status': 'DONE',
                          'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                          'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[r_fail, r_ok]):
            self.assertFalse(self.p._upload_blocked(self.downloader, t, refresh=True))
        self.assertEqual(self.p._evidence_cache[t.hash]['moved'], {0})
        self.assertEqual(self.p.data['file_upload_guard']['qb'][t.hash]['states'].get('0'), 'CONFIRMED')

    def test_p1_4_r4_skip_stale_guard_aborts_before_priority_write_on_slow_pre_refresh(self):
        now = self.clock.now
        t = self.torrent('r4_stale_dl', name='StaleSlow.S01.1080p', state='stoppedDL', progress=0.5)
        t.added_on = int(now - 95000)
        self.files[t.hash] = [
            self.file('StaleSlow.S01/StaleSlow.S01E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('StaleSlow.S01/StaleSlow.S01E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[t.hash] = {
            'added_on': t.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
            'unresolved_since': {'0': now - 90000}, 'states': {'0': 'UNKNOWN'},
        }
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        self.qbc.torrents_file_priority.reset_mock()
        orig_get_files = self.p._get_torrent_files
        refresh_calls = {'n': 0}

        def slow_last_refresh(dl, h, force_refresh=False, **kw):
            if force_refresh:
                refresh_calls['n'] += 1
                if refresh_calls['n'] == 2:
                    self.clock.sleep(1.5)
            return orig_get_files(dl, h, force_refresh=force_refresh, **kw)

        with patch.object(self.p, '_get_torrent_files', side_effect=slow_last_refresh):
            ok = self.p._skip_stale_guard_files_verified(
                self.downloader, t, {0}, deadline=self.clock.now + 1.0,
            )
        self.assertFalse(ok)
        self.qbc.torrents_file_priority.assert_not_called()
        self.assertEqual(self.files[t.hash][0].priority, 1)
        self.assertNotIn(0, self.p.data['file_upload_guard']['qb'][t.hash].get('stale_skipped', []))

    def test_p1_5_r4_bad_dir_and_zero_byte_failed_alias_never_extrapolate_season(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        # (a) Bad dirs must not parse as (2, 1)
        for bad_src in (
            'S02/2x02v2/Show.S02E01.1080p.mkv',
            'S02/S02E[02]/Show.S02E01.1080p.mkv',
            'S02/ShowS[03]/Show.S02E01.1080p.mkv',
            'S02/Show2x02/Show.S02E01.1080p.mkv',
        ):
            self.assertEqual(self.p._parse_transfer_src_se(bad_src), (None, None), bad_src)

        # (b) Canonical src, but alias target is 0 bytes + FAILED receipt -> _content_start_allowed must NOT skip E02/E03
        receipts_file = self.root / 'r4_p15_receipts.json'
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        task = self.auto('r4_alias_zero', name='Beyond.Time.S02.2160p.WEB-DL.H265.HDR',
                         kind='tv', tmdb=244599, state='stoppedDL', progress=0.0)
        self.records[task.hash].seasons = 'S02'
        self.records[task.hash].episodes = ''
        task.added_on = int(now - 3600)
        self.files[task.hash] = [
            self.file(f'Beyond.Time.S02/Beyond.Time.S02E{ep:02d}.2160p.HDR.mkv',
                      index=ep - 1, priority=1, progress=0.0, size=2000)
            for ep in range(1, 5)
        ]
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        alias_path = self.library / 'Beyond.Time.S01E01.zero.2160p.HDR.mkv'
        self.library_file('Beyond.Time.S01E01.zero.2160p.HDR.mkv', type='tv', tmdbid=244599,
                          seasons='S01', episodes='E01', download_hash=task.hash, date=cur_date,
                          src='/media/downloads/Beyond.Time.S02/Beyond.Time.S02E01.2160p.HDR.mkv')
        alias_path.write_bytes(b'')  # 0 bytes corrupted target!
        for ep in (2, 3):
            fn = f'Beyond.Time.S01E0{ep}.zero.2160p.HDR.mkv'
            self.library_file(fn, type='tv', tmdbid=244599, seasons='S01', episodes=f'E0{ep}',
                              download_hash=f'other_r4_{ep}', date=cur_date)
            (self.library / fn).write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(alias_path), 'status': 'FAILED',
                          'task_status': 'FAILED', 'phase': 'FAILED', 'size': 2000, 'bytes_uploaded': 0,
                          'updated_at': now - 10}],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.prepare()
        self.p._content_start_allowed(self.downloader, task, self.clock.now + 5)
        self.assertEqual([f.priority for f in self.files[task.hash]], [1, 1, 1, 1])

    def test_p1_6_r4_general_pixel_dimensions_and_suffix_rejected_in_pack(self):
        ver1080 = ('tv', 42, '1080p', 'SDR', '', 1)
        for bad_tag in ('3840 x 2160', '720x480', '4096x2160', '2560x1440', '3840x1600', '3840x2160p', '3840x2160i', '1920x1080i'):
            self.assertIsNone(
                self.p._parse_season_pack_media_file(f'Show.E02.{bad_tag}.mkv', ver1080),
                f'{bad_tag} must be rejected in 1080p pack',
            )
        for good_tag in ('1920 x 1080', '1920x1080p'):
            self.assertEqual(
                self.p._parse_season_pack_media_file(f'Show.E02.{good_tag}.mkv', ver1080),
                {('tv', 42, '1080p', 'SDR', '', 1, 2)},
                f'{good_tag} must be allowed in 1080p pack',
            )


class V11242CodexRound5ClosureTests(_TvMockMixin, GuardCase):
    """Codex 6.3 五轮终审全部 2 P0 + 5 P1 对抗回归测试。"""

    def _run_knot_replacement(self, old_rel, cand_rel, ep_pairs, idx):
        from pathlib import Path
        _, FakeMeta, FakeMediaChain, fake_media = self._mock_tv_modules(title='Knot', year='2021', tmdb=601)
        now = self.clock.now
        self.p._reset_run_state()
        self.p._paths_known = True
        self.p._enable_library_dup_guard = True
        self.torrents.clear()
        self.qbc.torrents_delete.reset_mock()
        old_h, new_h = f'old_r5_{idx}', f'new_r5_{idx}'
        old = self.auto(old_h, name='Knot.S01.2021.1080p', kind='tv', tmdb=601, state='stoppedDL', progress=0.5)
        old.added_on = int(now - 3600)
        self.records[old_h].seasons = 'S01'
        self.records[old_h].episodes = ''
        self.records[old_h].title = 'Knot'
        self.records[old_h].year = '2021'
        self.records[old_h].type = '电视剧'
        old_top = old_rel.split('/')[0]
        old_payload = Path(old.save_path) / old_rel
        old_payload.parent.mkdir(parents=True, exist_ok=True)
        old_payload.write_bytes(b'x' * 1000)
        new = self.torrent(new_h, name='Knot.2021.Complete.2160p', state='stoppedDL', progress=0.0)
        new.added_on = int(now - 100)
        self.files[old_h] = [self.file(old_rel, index=0, priority=1, progress=0.5, size=2000)]
        self.files[new_h] = [self.file(cand_rel, index=0, priority=1, progress=0.0, size=2000)]
        pending = {
            old_h: {
                'downloader': 'qb', 'old_added_on': old.added_on, 'new_hash': new_h,
                'new_added_on': new.added_on, 'old_save_path': old.save_path, 'old_tops': [old_top],
                'candidate_hashes': [new_h], 'candidate_tmdbid': 601, 'old_tmdb_id': 601,
                'seasons': [1], 'episode_pairs': ep_pairs, 'submitted_at': now - 120,
                'require_fresh_session': False,
            }
        }
        self.p.data['replacement_pending'] = pending
        self.p.data['replacement_blocked'] = {}
        res_map = {'status': 'pending', 'reason': ''}
        with patch('app.chain.media.MediaChain', FakeMediaChain), \
                patch('app.core.metainfo.MetaInfo', FakeMeta), \
                patch.dict(self.p._original_identity.__globals__, {
                    'MediaChain': FakeMediaChain, 'MetaInfo': FakeMeta,
                }):
            self.p._poll_replacement(
                self.downloader, old, pending[old_h], pending, res_map,
                [old, new], deadline=self.clock.now + 10,
            )
        return old_h, new_h, res_map

    def test_p0_1_r5_sep_season_ep_roman_zh_and_glued_e_never_delete_old(self):
        bad_dirs = [
            'S.01E02', 'S 01E 02', 'S-01E02', 'S_01E02', 'Season 01E02',
            'SⅡ', '剧名2季', 'KnotE[02]',
            '剧名二季', 'KnotSⅡ', 'KnotSII', 'S01E01+02', 'S01E01 - 02',
        ]
        idx = 0
        for ep_pairs in ([], [[1, 1]]):
            for d in bad_dirs:
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement(
                    'Knot.S01/Knot.S01E01.1080p.mkv', f'{d}/Knot.S01E01.2160p.mkv', ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'{d} ep_pairs={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'{d} must freeze')

        # Old torrent dir with separated S.01E02 must also block replacement and return remaining=None
        for ep_pairs in ([], [[1, 1]]):
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement(
                'S.01E02/Knot.E01.1080p.mkv', 'Season 1/Knot.S01E01.2160p.mkv', ep_pairs, idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced')

        # Positive control: clean Season 1/Knot.S01E01.2160p.mkv succeeds and deletes old
        idx += 1
        old_h, new_h, res_map = self._run_knot_replacement(
            'Knot.S01/Knot.S01E01.1080p.mkv', 'Season 1/Knot.S01E01.2160p.mkv', [[1, 1]], idx,
        )
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes=old_h)
        self.assertEqual(res_map['status'], 'replaced')

    def test_p0_2_r5_second_conflicting_episode_in_filename_stem_blocked_both_sides(self):
        bad_cand_files = [
            'Season 1/Knot.S01E01.1x02.2160p.mkv',
            'Season 1/Knot.S01E01.EP.02.2160p.mkv',
            'Season 1/Knot.S01E01.第02集.2160p.mkv',
            'Season 1/Knot.S01E01+02.2160p.mkv',
            'Season 1/Knot.S01E01 - 02.2160p.mkv',
            'Season 1/Knot.S01E01.02.2160p.mkv',
            'Season 1/Knot.S01E01.to.02.2160p.mkv',
        ]
        idx = 100
        for cf in bad_cand_files:
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement(
                'Knot.S01/Knot.S01E01.1080p.mkv', cf, [[1, 1]], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', cf)
            self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), cf)

        bad_old_files = [
            'Old/Knot.S01E01.1x02.1080p.mkv',
            'Old/Knot.S01E01.第02集.1080p.mkv',
            'Old/Knot.S01E01+02.1080p.mkv',
        ]
        for of in bad_old_files:
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement(
                of, 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', of)

        # Positive control
        idx += 1
        old_h, new_h, res_map = self._run_knot_replacement(
            'Old/Knot.S01E01.1080p.mkv', 'Season 1/Knot.S01E01.2160p.mkv', [[1, 1]], idx,
        )
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes=old_h)
        self.assertEqual(res_map['status'], 'replaced')

    def test_p1_1_r5_same_hash_independent_target_failure_blocked_even_on_db_timeout(self):
        now = self.clock.now
        fail_date = datetime.fromtimestamp(now - 900).strftime('%Y-%m-%d %H:%M:%S')
        ok_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r5_p11_receipts.json'
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = now + 30
        t = self.auto('r5_two_targets', name='Show.S02.2025.1080p.WEB-DL', kind='tv', tmdb=451,
                      state='stoppedDL', progress=0.5)
        self.records[t.hash].seasons = 'S02'
        self.records[t.hash].episodes = ''
        t.added_on = int(now - 95000)
        self.files[t.hash] = [
            self.file('Show.S02/Show.S02E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('Show.S02/Show.S02E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        src_p = f'{t.save_path}/Show.S02/Show.S02E01.1080p.mkv'
        dest_a = str(self.library / 'Show.S02E01.targetA.1080p.mkv')
        dest_b = self.library / 'Show.S02E01.targetB.1080p.mkv'
        dest_b.write_bytes(b'x' * 2000)
        r_fail_a = Obj(id=1, tmdbid=451, type='电视剧', title='Show', year='2025',
                       seasons='S02', episodes='E01', status=False, mode='move',
                       download_hash=t.hash, src=src_p, dest=dest_a, target_path=dest_a,
                       size=2000, date=fail_date, account_id='1')
        r_ok_b = Obj(id=2, tmdbid=451, type='电视剧', title='Show', year='2025',
                     seasons='S02', episodes='E01', status=True, mode='move',
                     download_hash=t.hash, src=src_p, dest=str(dest_b), target_path=str(dest_b),
                     size=2000, date=ok_date, account_id='1')
        self.rows.extend([r_fail_a, r_ok_b])
        receipts_file.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(dest_b), 'status': 'DONE',
                          'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                          'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[t.hash] = {
            'added_on': t.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
            'unresolved_since': {'0': now - 90000}, 'states': {'0': 'UNKNOWN'},
            'guard_paused': True, 'guard_pause_added_on': t.added_on, 'guard_paused_at': now - 90000,
        }
        self.qbc.torrents_file_priority.side_effect = self.apply_priority

        # (a) Normal DB: both rows in _get_transfer_records -> independent target A failure MUST block as TRANSFER_FAILED
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[r_fail_a, r_ok_b]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1])
        self.assertEqual(self.p.data['file_upload_guard']['qb'][t.hash]['states'].get('0'), 'TRANSFER_FAILED')

        # (b) Only target B returned in _get_transfer_records AND _query_content_transfers times out (3.1s x 2):
        # own exact match MUST NOT bypass d1_incomplete_files!
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30
        self.p._receipts_cache = None
        orig_query = self.p._query_content_transfers

        def slow_query(*args, **kwargs):
            self.clock.sleep(3.1)
            return orig_query(*args, **kwargs)

        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[r_ok_b]), \
                patch.object(self.p, '_query_content_transfers', side_effect=slow_query):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1])
        self.assertNotEqual(self.p.data['file_upload_guard']['qb'][t.hash]['states'].get('0'), 'CONFIRMED')
        self.assertEqual(self.p._evidence_cache[t.hash]['moved'], set())

    def test_p1_2_r5_refresh_empty_db_clears_stale_positive_cache(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r5_p12_receipts.json'
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = now + 30
        t = self.auto('r5_empty_ref', name='Envious.S03.2025.1080p.WEB-DL', kind='tv', tmdb=261615,
                      state='stoppedDL', progress=0.5)
        self.records[t.hash].seasons = 'S03'
        self.records[t.hash].episodes = ''
        t.added_on = int(now - 3600)
        self.files[t.hash] = [
            self.file('Envious.S03/Envious.S03E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('Envious.S03/Envious.S03E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        dest_p = self.library / 'Envious.S03E01.1080p.mkv'
        self.library_file('Envious.S03E01.1080p.mkv', type='tv', tmdbid=261615,
                          seasons='S03', episodes='E01', download_hash='other_h', date=cur_date)
        dest_p.write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(dest_p), 'status': 'DONE',
                          'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                          'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        # Prime positive cache for TMDB 261615
        self.prepare()
        self.assertTrue(any(k[1] == 261615 for k in self.p._content_targets))

        # Now delete all TransferHistory rows while keeping file and receipt on disk
        self.rows.clear()
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[t.hash] = {
            'added_on': t.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
            'unresolved_since': {'0': now - 1000}, 'states': {'0': 'UNKNOWN'},
            'guard_paused': True, 'guard_pause_added_on': t.added_on, 'guard_paused_at': now - 1000,
        }
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        self.assertFalse(any(k[1] == 261615 for k in self.p._content_targets))
        self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1])
        self.assertEqual(self.p.data['file_upload_guard']['qb'][t.hash]['states'].get('0'), 'UNKNOWN')
        self.assertFalse(self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped'))

    def test_p1_3_r5_wal_save_timeout_and_incomplete_or_none_priority_readback(self):
        now = self.clock.now
        # (a) _save_guard_ownership exceeds deadline -> MUST NOT call torrents_file_priority & MUST roll back stale_skipped
        t1 = self.torrent('r5_wal_to', name='WalTimeout.S01.1080p', state='stoppedDL', progress=0.5)
        t1.added_on = int(now - 95000)
        self.files[t1.hash] = [
            self.file('WalTimeout.S01/WalTimeout.S01E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('WalTimeout.S01/WalTimeout.S01E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[t1.hash] = {
            'added_on': t1.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
            'unresolved_since': {'0': now - 90000}, 'states': {'0': 'UNKNOWN'},
        }
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        self.qbc.torrents_file_priority.reset_mock()
        orig_save = self.p._save_guard_ownership
        save_calls = {'n': 0}

        def slow_first_save(k):
            save_calls['n'] += 1
            if save_calls['n'] == 1:
                self.clock.sleep(1.5)
            return orig_save(k)

        with patch.object(self.p, '_save_guard_ownership', side_effect=slow_first_save):
            ok = self.p._skip_stale_guard_files_verified(self.downloader, t1, {0}, deadline=self.clock.now + 1.0)
        self.assertFalse(ok)
        self.qbc.torrents_file_priority.assert_not_called()
        self.assertNotIn(0, self.p.data['file_upload_guard']['qb'][t1.hash].get('stale_skipped', []))

        # (b) qB actually applies priority=0 then fails/raises, readback returns incomplete list [file 1] OR priority=None
        # -> stale_skipped=[0] MUST BE PRESERVED!
        for mode in ('incomplete_list_exc', 'none_priority_false'):
            self.p._reset_run_state()
            th = f'r5_rb_{mode}'
            t2 = self.torrent(th, name='ReadbackBad.S01.1080p', state='stoppedDL', progress=0.5)
            t2.added_on = int(now - 95000)
            f0 = self.file('ReadbackBad.S01/ReadbackBad.S01E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000)
            f1 = self.file('ReadbackBad.S01/ReadbackBad.S01E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000)
            self.files[th] = [f0, f1]
            self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[th] = {
                'added_on': t2.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
                'unresolved_since': {'0': now - 90000}, 'states': {'0': 'UNKNOWN'},
            }
            called_rpc = {'done': False}

            def flaky_prio(torrent_hash=None, file_ids=None, priority=None):
                called_rpc['done'] = True
                f0.priority = 0
                if mode == 'incomplete_list_exc':
                    raise RuntimeError('rpc timeout after apply')
                return False

            orig_get = self.p._get_torrent_files

            def degraded_readback(dl, h, force_refresh=False, **kw):
                if called_rpc['done'] and force_refresh:
                    if mode == 'incomplete_list_exc':
                        return [f1]
                    bad_f0 = self.file('ReadbackBad.S01/ReadbackBad.S01E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000)
                    bad_f0.priority = None
                    return [bad_f0, f1]
                return orig_get(dl, h, force_refresh=force_refresh, **kw)

            self.qbc.torrents_file_priority.side_effect = flaky_prio
            with patch.object(self.p, '_get_torrent_files', side_effect=degraded_readback):
                ok2 = self.p._skip_stale_guard_files_verified(self.downloader, t2, {0}, deadline=self.clock.now + 10.0)
            self.assertFalse(ok2, mode)
            self.assertIn(0, self.p.data['file_upload_guard']['qb'][th].get('stale_skipped', []), mode)

        # (c) Positive control: qB rejects cleanly without mutating, complete readback confirms priority=1 -> rollback OK
        self.p._reset_run_state()
        t3 = self.torrent('r5_rb_clean', name='ReadbackClean.S01.1080p', state='stoppedDL', progress=0.5)
        t3.added_on = int(now - 95000)
        self.files[t3.hash] = [
            self.file('ReadbackClean.S01/ReadbackClean.S01E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('ReadbackClean.S01/ReadbackClean.S01E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[t3.hash] = {
            'added_on': t3.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
            'unresolved_since': {'0': now - 90000}, 'states': {'0': 'UNKNOWN'},
        }
        self.qbc.torrents_file_priority.side_effect = lambda **kw: False
        ok3 = self.p._skip_stale_guard_files_verified(self.downloader, t3, {0}, deadline=self.clock.now + 10.0)
        self.assertFalse(ok3)
        self.assertNotIn(0, self.p.data['file_upload_guard']['qb'][t3.hash].get('stale_skipped', []))

    def test_p1_4_r5_stale_91s_receipt_and_sep_residual_dirs_block_alias_extrapolation(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        # (a) Separated residual episode dirs must return (None, None)
        for bad_src in (
            'S02/S.02E02/Show.S02E01.1080p.mkv',
            'S02/S 02E 02/Show.S02E01.1080p.mkv',
            'S02/ShowE[02]/Show.S02E01.1080p.mkv',
        ):
            self.assertEqual(self.p._parse_transfer_src_se(bad_src), (None, None), bad_src)

        # (b) 2000-byte alias file on disk + stale (91s) receipt snapshot -> MUST NOT extrapolate S02 -> S01
        receipts_file = self.root / 'r5_p14_receipts.json'
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        task = self.auto('r5_alias_stale', name='Beyond.Time.S02.2160p.WEB-DL.H265.HDR',
                         kind='tv', tmdb=244699, state='stoppedDL', progress=0.0)
        self.records[task.hash].seasons = 'S02'
        self.records[task.hash].episodes = ''
        task.added_on = int(now - 3600)
        self.files[task.hash] = [
            self.file(f'Beyond.Time.S02/Beyond.Time.S02E{ep:02d}.2160p.HDR.mkv',
                      index=ep - 1, priority=1, progress=0.0, size=2000)
            for ep in range(1, 5)
        ]
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        alias_path = self.library / 'Beyond.Time.S01E01.stale91.2160p.HDR.mkv'
        self.library_file('Beyond.Time.S01E01.stale91.2160p.HDR.mkv', type='tv', tmdbid=244699,
                          seasons='S01', episodes='E01', download_hash=task.hash, date=cur_date,
                          src='/media/downloads/Beyond.Time.S02/Beyond.Time.S02E01.2160p.HDR.mkv')
        alias_path.write_bytes(b'x' * 2000)
        for ep in (2, 3):
            fn = f'Beyond.Time.S01E0{ep}.stale91.2160p.HDR.mkv'
            self.library_file(fn, type='tv', tmdbid=244699, seasons='S01', episodes=f'E0{ep}',
                              download_hash=f'other_r5_{ep}', date=cur_date)
            (self.library / fn).write_bytes(b'x' * 2000)
        # Snapshot is 91s old -> _receipt_state returns UNKNOWN (not receipt_missing!)
        receipts_file.write_text(json.dumps({
            'sampled_at': now - 91, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(alias_path), 'status': 'DONE',
                          'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                          'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.prepare()
        self.p._content_start_allowed(self.downloader, task, self.clock.now + 5)
        self.assertEqual([f.priority for f in self.files[task.hash]], [1, 1, 1, 1])

    def test_p1_5_r5_pixel_dim_framerate_suffix_and_uhd_prefix_rejected_in_pack(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        ver1080 = ('tv', 42, '1080p', 'SDR', '', 1)
        bad_tags = (
            '3840x2160p60', '1920x1080i50', 'UHD3840x2160', '4K3840x2160',
            '2160p60', '1080i50', 'UHD2160p', '3840x2160HDR', '2160p10bit', '2160pAtmos',
        )
        for tag in bad_tags:
            self.assertIsNone(
                self.p._parse_season_pack_media_file(f'Show.E02.{tag}.mkv', ver1080),
                f'{tag} must be rejected in 1080p pack',
            )
        for good_tag in ('1920x1080p', '1920x1080p60', '1080p60'):
            self.assertEqual(
                self.p._parse_season_pack_media_file(f'Show.E02.{good_tag}.mkv', ver1080),
                {('tv', 42, '1080p', 'SDR', '', 1, 2)},
                f'{good_tag} must be allowed in 1080p pack',
            )

        # End-to-end _content_start_allowed check inside 1080p pack:
        # E02 with 3840x2160p60 must NOT be skipped even though 1080p E02 is in library;
        # E02 with 1920x1080p60 IS skipped.
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.1080p.mkv', type='tv', tmdbid=455,
                          seasons='S01', episodes='E02', download_hash='other_px', date=cur_date)
        (self.library / 'PxShow.S01E02.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority

        t_bad = self.auto('r5_px_bad', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=455,
                          state='stoppedDL', progress=0.0)
        self.records[t_bad.hash].seasons = 'S01'
        self.records[t_bad.hash].episodes = ''
        self.files[t_bad.hash] = [
            self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
            self.file('PxShow.S01/PxShow.S01E02.3840x2160p60.mkv', index=1, priority=1, progress=0.0, size=2000),
            self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
        ]
        self.prepare()
        self.p._content_start_allowed(self.downloader, t_bad, self.clock.now + 5)
        self.assertEqual([f.priority for f in self.files[t_bad.hash]], [1, 1, 1])

        t_good = self.auto('r5_px_good', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=455,
                           state='stoppedDL', progress=0.0)
        self.records[t_good.hash].seasons = 'S01'
        self.records[t_good.hash].episodes = ''
        self.files[t_good.hash] = [
            self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
            self.file('PxShow.S01/PxShow.S01E02.1920x1080p60.mkv', index=1, priority=1, progress=0.0, size=2000),
            self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
        ]
        self.prepare()
        self.p._content_start_allowed(self.downloader, t_good, self.clock.now + 5)
        self.assertEqual([f.priority for f in self.files[t_good.hash]], [1, 0, 1])


class V11242CodexRound6ClosureTests(_TvMockMixin, GuardCase):
    """Codex 6.3 六轮终审全部 2 P0 + 4 P1 对抗回归测试。"""

    def _run_knot_replacement_r6(self, old_rel, cand_rel, ep_pairs, idx):
        from pathlib import Path
        _, FakeMeta, FakeMediaChain, _ = self._mock_tv_modules(title='Knot', year='2021', tmdb=601)
        now = self.clock.now
        self.p._reset_run_state()
        self.p._paths_known = True
        self.p._enable_library_dup_guard = True
        self.torrents.clear()
        self.qbc.torrents_delete.reset_mock()
        old_h, new_h = f'old_r6_{idx}', f'new_r6_{idx}'
        old = self.auto(old_h, name='Knot.S01.2021.1080p', kind='tv', tmdb=601, state='stoppedDL', progress=0.5)
        old.added_on = int(now - 3600)
        self.records[old_h].seasons = 'S01'
        self.records[old_h].episodes = ''
        self.records[old_h].title = 'Knot'
        self.records[old_h].year = '2021'
        self.records[old_h].type = '电视剧'
        old_top = old_rel.split('/')[0]
        old_payload = Path(old.save_path) / old_rel
        old_payload.parent.mkdir(parents=True, exist_ok=True)
        old_payload.write_bytes(b'x' * 1000)
        new = self.torrent(new_h, name='Knot.2021.Complete.2160p', state='stoppedDL', progress=0.0)
        new.added_on = int(now - 100)
        self.files[old_h] = [self.file(old_rel, index=0, priority=1, progress=0.5, size=2000)]
        self.files[new_h] = [self.file(cand_rel, index=0, priority=1, progress=0.0, size=2000)]
        pending = {
            old_h: {
                'downloader': 'qb', 'old_added_on': old.added_on, 'new_hash': new_h,
                'new_added_on': new.added_on, 'old_save_path': old.save_path, 'old_tops': [old_top],
                'candidate_hashes': [new_h], 'candidate_tmdbid': 601, 'old_tmdb_id': 601,
                'seasons': [1], 'episode_pairs': ep_pairs, 'submitted_at': now - 120,
                'require_fresh_session': False,
            }
        }
        self.p.data['replacement_pending'] = pending
        self.p.data['replacement_blocked'] = {}
        res_map = {'status': 'pending', 'reason': ''}
        with patch('app.chain.media.MediaChain', FakeMediaChain), \
                patch('app.core.metainfo.MetaInfo', FakeMeta), \
                patch.dict(self.p._original_identity.__globals__, {
                    'MediaChain': FakeMediaChain, 'MetaInfo': FakeMeta,
                }):
            self.p._poll_replacement(
                self.downloader, old, pending[old_h], pending, res_map,
                [old, new], deadline=self.clock.now + 10,
            )
        return old_h, new_h, res_map

    def test_p0_1_r6_colon_glued_roman_en_zh_and_dot_range_never_delete_old(self):
        bad_cands = [
            'KnotS.II/Knot.E01.2160p.mkv',
            'S:02/Knot.E01.2160p.mkv',
            'Knot二季/Knot.E01.2160p.mkv',
            'Knot.S01.to.02/Knot.E01.2160p.mkv',
            'KnotS.No.02/Knot.E01.2160p.mkv',
            'Knot.S01_to_02/Knot.E01.2160p.mkv',
            'Knot.S01.and.II/Knot.E01.2160p.mkv',
        ]
        idx = 0
        for ep_pairs in ([], [[1, 1]]):
            for cf in bad_cands:
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r6(
                    'Old/Knot.S01E01.1080p.mkv', cf, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'{cf} ep_pairs={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), cf)

        idx += 1
        old_h, new_h, res_map = self._run_knot_replacement_r6(
            'Old/Knot.S01E01.1080p.mkv', 'Season 1/Knot.S01E01.2160p.mkv', [[1, 1]], idx,
        )
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes=old_h)
        self.assertEqual(res_map['status'], 'replaced')

    def test_p0_2_r6_ep_no_dot_plus_bracket_ver_and_4digit_blocked_both_sides_and_dir(self):
        bad_stems = [
            'Knot.S01E01.EP.No.02.2160p.mkv',
            'Knot.S01E01.+02.2160p.mkv',
            'Knot.S01E01.[02v2].2160p.mkv',
            'Knot.S01E01.0002.2160p.mkv',
            'Knot.S01E01.v2.02.2160p.mkv',
        ]
        idx = 100
        for stem_fn in bad_stems:
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r6(
                'Old/Knot.S01E01.1080p.mkv', f'Season 1/{stem_fn}', [[1, 1]], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'cand {stem_fn}')
            self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {stem_fn}')

            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r6(
                f'Old/{stem_fn}', 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {stem_fn}')

        # Directory with Episode No. 02 must also block
        idx += 1
        old_h, new_h, res_map = self._run_knot_replacement_r6(
            'Old/Knot.S01E01.1080p.mkv', 'Knot.S01.Episode No. 02/Knot.S01E01.2160p.mkv', [[1, 1]], idx,
        )
        self.qbc.torrents_delete.assert_not_called()
        self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}))

        # Positive control: single episode with v2 suffix deletes cleanly
        idx += 1
        old_h, new_h, res_map = self._run_knot_replacement_r6(
            'Old/Knot.S01E01.1080p.mkv', 'Season 1/Knot.S01E01.v2.2160p.mkv', [[1, 1]], idx,
        )
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes=old_h)
        self.assertEqual(res_map['status'], 'replaced')

    def test_p1_1_and_p1_2_r6_ambiguous_src_and_pre_nfkc_unicode_roman_block_alias_and_pack(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r6_p11_receipts.json'

        bad_srcs = (
            'Beyond.Time.S02/Beyond.Time.S02E01.to.02.2160p.HDR.mkv',
            'Beyond.Time.S02/Beyond.Time.S02E01.02.2160p.HDR.mkv',
            'Beyond.Time.S02/Beyond.Time.E01.02.2160p.HDR.mkv',
            'Ⅲ季/Beyond.Time.S02E01.2160p.HDR.mkv',
        )
        for i, bad_src in enumerate(bad_srcs):
            self.assertEqual(self.p._parse_transfer_src_se(bad_src), (None, None), bad_src)
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._spool_receipts_file = str(receipts_file)
            self.p._spool_account_id = '1'
            tmdb = 244700 + i
            task = self.auto(f'r6_al_{i}', name='Beyond.Time.S02.2160p.WEB-DL.H265.HDR',
                             kind='tv', tmdb=tmdb, state='stoppedDL', progress=0.0)
            self.records[task.hash].seasons = 'S02'
            self.records[task.hash].episodes = ''
            task.added_on = int(now - 3600)
            self.files[task.hash] = [
                self.file(f'Beyond.Time.S02/Beyond.Time.S02E{ep:02d}.2160p.HDR.mkv',
                          index=ep - 1, priority=1, progress=0.0, size=2000)
                for ep in range(1, 5)
            ]
            self.qbc.torrents_file_priority.side_effect = self.apply_priority
            alias_fn = f'Beyond.Time.S01E01.r6_{i}.2160p.HDR.mkv'
            alias_path = self.library / alias_fn
            self.library_file(alias_fn, type='tv', tmdbid=tmdb, seasons='S01', episodes='E01',
                              download_hash=task.hash, date=cur_date, src=f'/media/downloads/{bad_src}')
            alias_path.write_bytes(b'x' * 2000)
            for ep in (2, 3):
                fn = f'Beyond.Time.S01E0{ep}.r6_{i}.2160p.HDR.mkv'
                self.library_file(fn, type='tv', tmdbid=tmdb, seasons='S01', episodes=f'E0{ep}',
                                  download_hash=f'other_r6_{i}_{ep}', date=cur_date)
                (self.library / fn).write_bytes(b'x' * 2000)
            receipts_file.write_text(json.dumps({
                'sampled_at': now - 10, 'complete': True, 'account_id': '1',
                'receipts': [{'account_id': '1', 'target_path': str(alias_path), 'status': 'DONE',
                              'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                              'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.prepare()
            self.p._content_start_allowed(self.downloader, task, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[task.hash]], [1, 1, 1, 1], bad_src)

        # P1-2 pack: Ⅱ季/PxShow.S01E02.mkv must NOT be parsed as S01E02 or skipped
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.r6u.1080p.mkv', type='tv', tmdbid=461,
                          seasons='S01', episodes='E02', download_hash='other_r6u', date=cur_date)
        (self.library / 'PxShow.S01E02.r6u.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        tu = self.auto('r6_u_roman', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=461,
                       state='stoppedDL', progress=0.0)
        self.records[tu.hash].seasons = 'S01'
        self.records[tu.hash].episodes = ''
        self.files[tu.hash] = [
            self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
            self.file('Ⅱ季/PxShow.S01E02.mkv', index=1, priority=1, progress=0.0, size=2000),
            self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
        ]
        self.prepare()
        self.p._content_start_allowed(self.downloader, tu, self.clock.now + 5)
        self.assertEqual([f.priority for f in self.files[tu.hash]], [1, 1, 1])

    def test_p1_3_r6_4k2160p_and_8bit_before_episode_or_dir_never_skipped_by_1080p(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.r6res.1080p.mkv', type='tv', tmdbid=462,
                          seasons='S01', episodes='E02', download_hash='other_r6res', date=cur_date)
        (self.library / 'PxShow.S01E02.r6res.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority

        bad_e02_paths = (
            'PxShow.S01/PxShow.4K2160p.S01E02.mkv',
            'PxShow.S01/PxShow.2160p8bit.S01E02.mkv',
            'PxShow.S01/4K2160p/PxShow.S01E02.mkv',
            'PxShow.S01/PxShow.3840x2160p8bit.S01E02.mkv',
            'PxShow.S01/PxShow.4K.1080p.S01E02.mkv',
        )
        for i, e02_path in enumerate(bad_e02_paths):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'r6_res_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=462,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

        # Positive control: matching 1080p8bit before episode IS skipped
        self.p._reset_run_state()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        tg = self.auto('r6_res_ok', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=462,
                       state='stoppedDL', progress=0.0)
        self.records[tg.hash].seasons = 'S01'
        self.records[tg.hash].episodes = ''
        self.files[tg.hash] = [
            self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
            self.file('PxShow.S01/PxShow.1080p8bit.S01E02.mkv', index=1, priority=1, progress=0.0, size=2000),
            self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
        ]
        self.prepare()
        self.p._content_start_allowed(self.downloader, tg, self.clock.now + 5)
        self.assertEqual([f.priority for f in self.files[tg.hash]], [1, 0, 1])

    def test_p1_4_r6_stale_skip_aborts_when_refreshed_pre_raw_readback_has_none_priority(self):
        now = self.clock.now
        # (a) Direct _skip_stale_guard_files_verified with raw qbc.torrents_files returning priority=None on 3rd call (refreshed_pre)
        t = self.torrent('r6_pre_none', name='PreNone.S01.1080p', state='stoppedDL', progress=0.5)
        t.added_on = int(now - 95000)
        self.files[t.hash] = [
            self.file('PreNone.S01/PreNone.S01E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('PreNone.S01/PreNone.S01E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[t.hash] = {
            'added_on': t.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
            'unresolved_since': {'0': now - 90000}, 'states': {'0': 'UNKNOWN'},
            'guard_paused': True, 'guard_pause_added_on': t.added_on, 'guard_paused_at': now - 90000,
        }
        calls = {'n': 0}

        def raw_torrents_files(torrent_hash=None):
            calls['n'] += 1
            if calls['n'] == 3:
                return [
                    {'index': 0, 'name': 'PreNone.S01/PreNone.S01E01.1080p.mkv', 'size': 2000, 'priority': None, 'progress': 0.5},
                    {'index': 1, 'name': 'PreNone.S01/PreNone.S01E02.1080p.mkv', 'size': 2000, 'priority': 1, 'progress': 0.0},
                ]
            return [
                {'index': 0, 'name': 'PreNone.S01/PreNone.S01E01.1080p.mkv', 'size': 2000, 'priority': 1, 'progress': 0.5},
                {'index': 1, 'name': 'PreNone.S01/PreNone.S01E02.1080p.mkv', 'size': 2000, 'priority': 1, 'progress': 0.0},
            ]

        self.qbc.torrents_files.side_effect = raw_torrents_files
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        self.qbc.torrents_file_priority.reset_mock()
        ok = self.p._skip_stale_guard_files_verified(self.downloader, t, {0}, deadline=self.clock.now + 10.0)
        self.assertFalse(ok)
        self.qbc.torrents_file_priority.assert_not_called()
        self.assertNotIn(0, self.p.data['file_upload_guard']['qb'][t.hash].get('stale_skipped', []))
        self.assertIn(t.hash, self.p._protected_hashes)

        # (b) End-to-end through _recheck_upload_guard_paused
        self.p._reset_run_state()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = False
        self.p._round_deadline = now + 30
        self.p.data['file_upload_guard']['qb'][t.hash] = {
            'added_on': t.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
            'unresolved_since': {'0': now - 90000}, 'states': {'0': 'UNKNOWN'},
            'guard_paused': True, 'guard_pause_added_on': t.added_on, 'guard_paused_at': now - 90000,
        }
        calls['n'] = 0
        self.qbc.torrents_file_priority.reset_mock()
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        self.qbc.torrents_file_priority.assert_not_called()
        self.assertNotIn(0, self.p.data['file_upload_guard']['qb'][t.hash].get('stale_skipped', []))
        self.assertIn(t.hash, self.p._protected_hashes)


class V11242CodexRound7ClosureTests(_TvMockMixin, GuardCase):
    """Codex 6.3 七轮终审全部 2 P0 + 5 P1 对抗回归测试（#1~#4, #6~#7）。"""

    def _run_knot_replacement_r7(self, old_rel, cand_rel, ep_pairs, idx):
        from pathlib import Path
        _, FakeMeta, FakeMediaChain, _ = self._mock_tv_modules(title='Knot', year='2021', tmdb=601)
        now = self.clock.now
        self.p._reset_run_state()
        self.p._paths_known = True
        self.p._enable_library_dup_guard = True
        self.torrents.clear()
        self.qbc.torrents_delete.reset_mock()
        old_h, new_h = f'old_r7_{idx}', f'new_r7_{idx}'
        old = self.auto(old_h, name='Knot.S01.2021.1080p', kind='tv', tmdb=601, state='stoppedDL', progress=0.5)
        old.added_on = int(now - 3600)
        self.records[old_h].seasons = 'S01'
        self.records[old_h].episodes = ''
        self.records[old_h].title = 'Knot'
        self.records[old_h].year = '2021'
        self.records[old_h].type = '电视剧'
        old_top = old_rel.split('/')[0]
        old_payload = Path(old.save_path) / old_rel
        old_payload.parent.mkdir(parents=True, exist_ok=True)
        old_payload.write_bytes(b'x' * 1000)
        new = self.torrent(new_h, name='Knot.2021.Complete.2160p', state='stoppedDL', progress=0.0)
        new.added_on = int(now - 100)
        self.files[old_h] = [self.file(old_rel, index=0, priority=1, progress=0.5, size=2000)]
        self.files[new_h] = [self.file(cand_rel, index=0, priority=1, progress=0.0, size=2000)]
        pending = {
            old_h: {
                'downloader': 'qb', 'old_added_on': old.added_on, 'new_hash': new_h,
                'new_added_on': new.added_on, 'old_save_path': old.save_path, 'old_tops': [old_top],
                'candidate_hashes': [new_h], 'candidate_tmdbid': 601, 'old_tmdb_id': 601,
                'seasons': [1], 'episode_pairs': ep_pairs, 'submitted_at': now - 120,
                'require_fresh_session': False,
            }
        }
        self.p.data['replacement_pending'] = pending
        self.p.data['replacement_blocked'] = {}
        res_map = {'status': 'pending', 'reason': ''}
        with patch('app.chain.media.MediaChain', FakeMediaChain), \
                patch('app.core.metainfo.MetaInfo', FakeMeta), \
                patch.dict(self.p._original_identity.__globals__, {
                    'MediaChain': FakeMediaChain, 'MetaInfo': FakeMeta,
                }):
            self.p._poll_replacement(
                self.downloader, old, pending[old_h], pending, res_map,
                [old, new], deadline=self.clock.now + 10,
            )
        return old_h, new_h, res_map

    def test_p0_1_r7_dash_colon_range_allcaps_roman_and_zh_desc_never_delete_old(self):
        bad_cands = [
            'Knot.S01-to-02/Knot.E01.2160p.mkv',
            'Knot.S01:to:02/Knot.E01.2160p.mkv',
            'KNOTS.II/Knot.E01.2160p.mkv',
            'Knot二季简体中字/Knot.E01.2160p.mkv',
            'Knot.S01-and-02/Knot.E01.2160p.mkv',
            'KNOTS:II/Knot.E01.2160p.mkv',
        ]
        idx = 0
        for ep_pairs in ([], [[1, 1]]):
            for cf in bad_cands:
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r7(
                    'Old/Knot.S01E01.1080p.mkv', cf, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'{cf} ep_pairs={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), cf)

        idx += 1
        old_h, new_h, res_map = self._run_knot_replacement_r7(
            'Old/Knot.S01E01.1080p.mkv', 'Season 1/Knot.S01E01.2160p.mkv', [[1, 1]], idx,
        )
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes=old_h)
        self.assertEqual(res_map['status'], 'replaced')

    def test_p0_2_r7_episodeno_bracket_v2_roman_zh_and_bracket_dir_blocked_both_sides(self):
        bad_stems = [
            'Knot.S01E01.EpisodeNo.02.2160p.mkv',
            'Knot.S01E01.[v2].02.2160p.mkv',
            'Knot.S01E01.KnotⅡ集.2160p.mkv',
        ]
        idx = 100
        for stem_fn in bad_stems:
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r7(
                'Old/Knot.S01E01.1080p.mkv', f'Season 1/{stem_fn}', [[1, 1]], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'cand {stem_fn}')
            self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {stem_fn}')

            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r7(
                f'Old/{stem_fn}', 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {stem_fn}')

        # Candidate dir Knot.S01.[02v2]/ must also block
        idx += 1
        old_h, new_h, res_map = self._run_knot_replacement_r7(
            'Old/Knot.S01E01.1080p.mkv', 'Knot.S01.[02v2]/Knot.E01.2160p.mkv', [[1, 1]], idx,
        )
        self.qbc.torrents_delete.assert_not_called()
        self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}))

        # Positive control: bracketed [v2] without second episode deletes cleanly
        idx += 1
        old_h, new_h, res_map = self._run_knot_replacement_r7(
            'Old/Knot.S01E01.1080p.mkv', 'Season 1/Knot.S01E01.[v2].2160p.mkv', [[1, 1]], idx,
        )
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes=old_h)
        self.assertEqual(res_map['status'], 'replaced')

    def test_p1_1_and_p1_3_r7_episodeno_src_alias_and_4kuhd_4k60p_pack_blocked(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r7_p11_receipts.json'

        # P1-1: both S02E01 and E01 branches with EpisodeNo.02 must return (None, None) and never extrapolate
        for i, bad_src in enumerate((
            'Beyond.Time.S02/Beyond.Time.S02E01.EpisodeNo.02.2160p.HDR.mkv',
            'Beyond.Time.S02/Beyond.Time.E01.EpisodeNo.02.2160p.HDR.mkv',
        )):
            self.assertEqual(self.p._parse_transfer_src_se(bad_src), (None, None), bad_src)
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._spool_receipts_file = str(receipts_file)
            self.p._spool_account_id = '1'
            tmdb = 244800 + i
            task = self.auto(f'r7_al_{i}', name='Beyond.Time.S02.2160p.WEB-DL.H265.HDR',
                             kind='tv', tmdb=tmdb, state='stoppedDL', progress=0.0)
            self.records[task.hash].seasons = 'S02'
            self.records[task.hash].episodes = ''
            task.added_on = int(now - 3600)
            self.files[task.hash] = [
                self.file(f'Beyond.Time.S02/Beyond.Time.S02E{ep:02d}.2160p.HDR.mkv',
                          index=ep - 1, priority=1, progress=0.0, size=2000)
                for ep in range(1, 5)
            ]
            self.qbc.torrents_file_priority.side_effect = self.apply_priority
            alias_fn = f'Beyond.Time.S01E01.r7_{i}.2160p.HDR.mkv'
            alias_path = self.library / alias_fn
            self.library_file(alias_fn, type='tv', tmdbid=tmdb, seasons='S01', episodes='E01',
                              download_hash=task.hash, date=cur_date, src=f'/media/downloads/{bad_src}')
            alias_path.write_bytes(b'x' * 2000)
            for ep in (2, 3):
                fn = f'Beyond.Time.S01E0{ep}.r7_{i}.2160p.HDR.mkv'
                self.library_file(fn, type='tv', tmdbid=tmdb, seasons='S01', episodes=f'E0{ep}',
                                  download_hash=f'other_r7_{i}_{ep}', date=cur_date)
                (self.library / fn).write_bytes(b'x' * 2000)
            receipts_file.write_text(json.dumps({
                'sampled_at': now - 10, 'complete': True, 'account_id': '1',
                'receipts': [{'account_id': '1', 'target_path': str(alias_path), 'status': 'DONE',
                              'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                              'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.prepare()
            self.p._content_start_allowed(self.downloader, task, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[task.hash]], [1, 1, 1, 1], bad_src)

        # P1-3: 4KUHD / 4K60P in 1080p pack must NOT be skipped; in 2160p pack allowed
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.r7.1080p.mkv', type='tv', tmdbid=471,
                          seasons='S01', episodes='E02', download_hash='other_r7', date=cur_date)
        (self.library / 'PxShow.S01E02.r7.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShow.S01/PxShow.4KUHD.S01E02.mkv',
            'PxShow.S01/4K60P/PxShow.S01E02.mkv',
            'PxShow.S01/PxShow.S01E02.4KUHD.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'r7_4k_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=471,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

    def test_p1_6_r7_main_round_skip_moved_aborts_when_round_deadline_exhausted(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r7_p16_receipts.json'
        dest_p = self.library / 'Envious.S03E01.r7dl.1080p.mkv'
        dest_p.write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(dest_p), 'status': 'DONE',
                          'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                          'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
        }), encoding='utf-8')

        for guard_paused_flag in (True, False):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(receipts_file)
            self.p._spool_account_id = '1'
            self.p._receipts_cache = None
            h = f'r7_dl_{int(guard_paused_flag)}'
            t = self.auto(h, name='Envious.S03.2025.1080p.WEB-DL', kind='tv', tmdb=261615,
                          state='stoppedDL', progress=0.5)
            self.records[h].seasons = 'S03'
            self.records[h].episodes = ''
            t.added_on = int(now - 3600)
            self.files[h] = [
                self.file('Envious.S03/Envious.S03E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
                self.file('Envious.S03/Envious.S03E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
            ]
            self.library_file('Envious.S03E01.r7dl.1080p.mkv', type='tv', tmdbid=261615,
                              seasons='S03', episodes='E01', download_hash='other_r7dl', date=cur_date)
            self.p.data['file_upload_guard'] = {
                'qb': {
                    h: {
                        'added_on': t.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
                        'unresolved_since': {'0': now - 600}, 'states': {'0': 'UNKNOWN'},
                        **({'guard_paused': True, 'guard_pause_added_on': t.added_on, 'guard_paused_at': now - 600}
                           if guard_paused_flag else {}),
                    }
                }
            }
            if not guard_paused_flag:
                self.p.data['threshold_paused'] = {'qb': [h]}
                self.p.data['threshold_paused_owners'] = {'qb': {h: t.added_on}}
            self.prepare()
            self.p._round_deadline = self.clock.now + 1.0
            self.qbc.torrents_file_priority.side_effect = self.apply_priority
            self.qbc.torrents_file_priority.reset_mock()

            orig_get = self.p._get_torrent_files
            tf_calls = {'n': 0}

            def slow_third_files(dl, th, force_refresh=False, **kw):
                if force_refresh:
                    tf_calls['n'] += 1
                    if tf_calls['n'] == 3:
                        self.clock.sleep(1.5)
                return orig_get(dl, th, force_refresh=force_refresh, **kw)

            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]), \
                    patch.object(self.p, '_get_torrent_files', side_effect=slow_third_files):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.qbc.torrents_file_priority.assert_not_called()
            self.assertEqual(self.files[h][0].priority, 1, f'guard_paused={guard_paused_flag}')

    def test_p1_7_r7_library_skip_wal_survives_bad_4th_readback_and_blocks_24h_stale_skip(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r7_p17_receipts.json'
        dest_p = self.library / 'Envious.S03E01.r7wal.1080p.mkv'
        dest_p.write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(dest_p), 'status': 'DONE',
                          'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                          'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
        }), encoding='utf-8')
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._receipts_cache = None

        t = self.auto('r7_wal_lib', name='Envious.S03.2025.1080p.WEB-DL', kind='tv', tmdb=261615,
                      state='stoppedDL', progress=0.5)
        self.records[t.hash].seasons = 'S03'
        self.records[t.hash].episodes = ''
        t.added_on = int(now - 3600)
        self.files[t.hash] = [
            self.file('Envious.S03/Envious.S03E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('Envious.S03/Envious.S03E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        self.library_file('Envious.S03E01.r7wal.1080p.mkv', type='tv', tmdbid=261615,
                          seasons='S03', episodes='E01', download_hash='other_r7wal', date=cur_date)
        self.p.data['file_upload_guard'] = {
            'qb': {
                t.hash: {
                    'added_on': t.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
                    'unresolved_since': {'0': now - 600}, 'states': {'0': 'UNKNOWN'},
                    'guard_paused': True, 'guard_pause_added_on': t.added_on, 'guard_paused_at': now - 600,
                }
            }
        }
        self.prepare()
        self.p._round_deadline = self.clock.now + 30.0
        prio_written = {'done': False}
        raw_calls = {'n': 0}

        def apply_and_mark(torrent_hash=None, file_ids=None, priority=None):
            prio_written['done'] = True
            return self.apply_priority(torrent_hash=torrent_hash, file_ids=file_ids, priority=priority)

        def raw_files_4th_none(torrent_hash=None):
            raw_calls['n'] += 1
            if prio_written['done'] and raw_calls['n'] == 4:
                return [
                    {'index': 0, 'name': 'Envious.S03/Envious.S03E01.1080p.mkv', 'size': 2000, 'priority': None, 'progress': 0.5},
                    {'index': 1, 'name': 'Envious.S03/Envious.S03E02.1080p.mkv', 'size': 2000, 'priority': 1, 'progress': 0.0},
                ]
            return [
                {'index': f.index, 'name': f.name, 'size': f.size, 'priority': f.priority, 'progress': f.progress}
                for f in self.files[t.hash]
            ]

        self.qbc.torrents_file_priority.side_effect = apply_and_mark
        self.qbc.torrents_files.side_effect = raw_files_4th_none
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])

        # Write happened on qB, 4th readback had priority=None -> library_skipped_pending MUST survive & guard_paused stay True!
        self.assertTrue(prio_written['done'])
        self.assertEqual(self.files[t.hash][0].priority, 0)
        entry_after = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertTrue(entry_after.get('guard_paused'))
        self.assertIn('0', entry_after.get('library_skipped_pending') or {})
        self.assertIn(t.hash, self.p._protected_hashes)

        # 60s later: delete library row and receipt, restore normal raw qB readback
        self.clock.sleep(60)
        self.rows.clear()
        receipts_file.write_text(json.dumps({
            'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': [],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.qbc.torrents_files.side_effect = lambda torrent_hash=None: [
            {'index': f.index, 'name': f.name, 'size': f.size, 'priority': f.priority, 'progress': f.progress}
            for f in self.files[t.hash]
        ]

        # 90,000s later (>24h): recheck MUST NOT downgrade index 0 to stale_skipped and MUST keep guard_paused!
        self.clock.sleep(90000)
        receipts_file.write_text(json.dumps({
            'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': [],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        entry_late = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertNotIn(0, entry_late.get('stale_skipped') or [])
        self.assertTrue(entry_late.get('guard_paused'))
        self.assertIn('0', entry_late.get('library_skipped_pending') or {})


class V11242CodexRound7QuickRefillTests(SchedulingCase):
    """Codex 6.3 七轮终审 #5：快轮等待 300s 超过旧主轮截止时间后仍使用自身 8s 预算正常恢复上传保护。"""

    def test_p1_5_r7_quick_refill_after_300s_ignores_expired_main_round_deadline(self):
        self.pending_pack()
        expired_main_dl = self.plugin._round_deadline
        self.plugin._enabled = True
        self.plugin.data['backlog_drain_state'] = {'qb': True}
        self.write_receipts()
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.assertTrue(self.guard()['guard_paused'])
        self.clock.sleep(300)
        self.assertGreater(self.clock.monotonic(), expired_main_dl)
        self.sample(100)
        self.write_receipts(self.receipt(self.rows[0]))
        self.assertEqual(self.plugin.quick_refill(), 1)
        self.assertEqual(self.files['pack'][0].priority, 0)
        self.assertNotIn('guard_paused', self.guard())
        self.assertEqual(self.plugin._round_deadline, expired_main_dl)


class V11242CodexRound8ClosureTests(_TvMockMixin, GuardCase):
    """Codex 6.3 八轮终审全部 2 P0 + 5 P1 对抗回归测试（#1~#5, #7）。"""

    def _run_knot_replacement_r8(self, old_rel, cand_rel, ep_pairs, idx):
        from pathlib import Path
        _, FakeMeta, FakeMediaChain, _ = self._mock_tv_modules(title='Knot', year='2021', tmdb=601)
        now = self.clock.now
        self.p._reset_run_state()
        self.p._paths_known = True
        self.p._enable_library_dup_guard = True
        self.torrents.clear()
        self.qbc.torrents_delete.reset_mock()
        old_h, new_h = f'old_r8_{idx}', f'new_r8_{idx}'
        old = self.auto(old_h, name='Knot.S01.2021.1080p', kind='tv', tmdb=601, state='stoppedDL', progress=0.5)
        old.added_on = int(now - 3600)
        self.records[old_h].seasons = 'S01'
        self.records[old_h].episodes = ''
        self.records[old_h].title = 'Knot'
        self.records[old_h].year = '2021'
        self.records[old_h].type = '电视剧'
        old_top = old_rel.split('/')[0]
        old_payload = Path(old.save_path) / old_rel
        old_payload.parent.mkdir(parents=True, exist_ok=True)
        old_payload.write_bytes(b'x' * 1000)
        new = self.torrent(new_h, name='Knot.2021.Complete.2160p', state='stoppedDL', progress=0.0)
        new.added_on = int(now - 100)
        self.files[old_h] = [self.file(old_rel, index=0, priority=1, progress=0.5, size=2000)]
        self.files[new_h] = [self.file(cand_rel, index=0, priority=1, progress=0.0, size=2000)]
        pending = {
            old_h: {
                'downloader': 'qb', 'old_added_on': old.added_on, 'new_hash': new_h,
                'new_added_on': new.added_on, 'old_save_path': old.save_path, 'old_tops': [old_top],
                'candidate_hashes': [new_h], 'candidate_tmdbid': 601, 'old_tmdb_id': 601,
                'seasons': [1], 'episode_pairs': ep_pairs, 'submitted_at': now - 120,
                'require_fresh_session': False,
            }
        }
        self.p.data['replacement_pending'] = pending
        self.p.data['replacement_blocked'] = {}
        res_map = {'status': 'pending', 'reason': ''}
        with patch('app.chain.media.MediaChain', FakeMediaChain), \
                patch('app.core.metainfo.MetaInfo', FakeMeta), \
                patch.dict(self.p._original_identity.__globals__, {
                    'MediaChain': FakeMediaChain, 'MetaInfo': FakeMeta,
                }):
            self.p._poll_replacement(
                self.downloader, old, pending[old_h], pending, res_map,
                [old, new], deadline=self.clock.now + 10,
            )
        return old_h, new_h, res_map

    def test_p0_1_r8_seasonno_and_allcaps_glued_roman_never_delete_old(self):
        bad_cands = [
            'Knot.SeasonNo.02/Knot.E01.2160p.mkv',
            'Knot.S01-SeasonNo.02/Knot.E01.2160p.mkv',
            'KNOTSII/Knot.E01.2160p.mkv',
        ]
        idx = 0
        for ep_pairs in ([], [[1, 1]]):
            for cf in bad_cands:
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r8(
                    'Old/Knot.S01E01.1080p.mkv', cf, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'{cf} ep_pairs={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), cf)

        idx += 1
        old_h, new_h, res_map = self._run_knot_replacement_r8(
            'Old/Knot.S01E01.1080p.mkv', 'Season 1/Knot.S01E01.2160p.mkv', [[1, 1]], idx,
        )
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes=old_h)
        self.assertEqual(res_map['status'], 'replaced')

    def test_p0_2_r8_e_roman_bracket_v2_glued_nnofnn_and_glued_season_bracket_ep_blocked(self):
        bad_stems = [
            'Knot.S01E01.EⅡ.2160p.mkv',
            'Knot.S01E01.[v2]02.2160p.mkv',
            'Knot.S01E01.02of12.2160p.mkv',
        ]
        idx = 100
        for stem_fn in bad_stems:
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r8(
                'Old/Knot.S01E01.1080p.mkv', f'Season 1/{stem_fn}', [[1, 1]], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'cand {stem_fn}')
            self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {stem_fn}')

            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r8(
                f'Old/{stem_fn}', 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {stem_fn}')

        # Candidate dir KnotS01.[02]/ must also block
        idx += 1
        old_h, new_h, res_map = self._run_knot_replacement_r8(
            'Old/Knot.S01E01.1080p.mkv', 'KnotS01.[02]/Knot.E01.2160p.mkv', [[1, 1]], idx,
        )
        self.qbc.torrents_delete.assert_not_called()
        self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}))

    def test_p1_1_p1_2_p1_3_r8_ambiguous_alias_pack_stem_and_chained_4k_tech_blocked(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r8_p11_receipts.json'

        # P1-1: EⅡ / [v2]02 / 02of12 on both S02E01 and E01 branches
        bad_srcs = (
            'Beyond.Time.S02/Beyond.Time.S02E01.EⅡ.2160p.HDR.mkv',
            'Beyond.Time.S02/Beyond.Time.E01.EⅡ.2160p.HDR.mkv',
            'Beyond.Time.S02/Beyond.Time.S02E01.[v2]02.2160p.HDR.mkv',
            'Beyond.Time.S02/Beyond.Time.E01.02of12.2160p.HDR.mkv',
        )
        for i, bad_src in enumerate(bad_srcs):
            self.assertEqual(self.p._parse_transfer_src_se(bad_src), (None, None), bad_src)
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._spool_receipts_file = str(receipts_file)
            self.p._spool_account_id = '1'
            tmdb = 244900 + i
            task = self.auto(f'r8_al_{i}', name='Beyond.Time.S02.2160p.WEB-DL.H265.HDR',
                             kind='tv', tmdb=tmdb, state='stoppedDL', progress=0.0)
            self.records[task.hash].seasons = 'S02'
            self.records[task.hash].episodes = ''
            task.added_on = int(now - 3600)
            self.files[task.hash] = [
                self.file(f'Beyond.Time.S02/Beyond.Time.S02E{ep:02d}.2160p.HDR.mkv',
                          index=ep - 1, priority=1, progress=0.0, size=2000)
                for ep in range(1, 5)
            ]
            self.qbc.torrents_file_priority.side_effect = self.apply_priority
            alias_fn = f'Beyond.Time.S01E01.r8_{i}.2160p.HDR.mkv'
            alias_path = self.library / alias_fn
            self.library_file(alias_fn, type='tv', tmdbid=tmdb, seasons='S01', episodes='E01',
                              download_hash=task.hash, date=cur_date, src=f'/media/downloads/{bad_src}')
            alias_path.write_bytes(b'x' * 2000)
            for ep in (2, 3):
                fn = f'Beyond.Time.S01E0{ep}.r8_{i}.2160p.HDR.mkv'
                self.library_file(fn, type='tv', tmdbid=tmdb, seasons='S01', episodes=f'E0{ep}',
                                  download_hash=f'other_r8_{i}_{ep}', date=cur_date)
                (self.library / fn).write_bytes(b'x' * 2000)
            receipts_file.write_text(json.dumps({
                'sampled_at': now - 10, 'complete': True, 'account_id': '1',
                'receipts': [{'account_id': '1', 'target_path': str(alias_path), 'status': 'DONE',
                              'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                              'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.prepare()
            self.p._content_start_allowed(self.downloader, task, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[task.hash]], [1, 1, 1, 1], bad_src)

        # P1-2 & P1-3: pack raw stem consistency & chained 4K tech tags
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.r8.1080p.mkv', type='tv', tmdbid=481,
                          seasons='S01', episodes='E02', download_hash='other_r8', date=cur_date)
        (self.library / 'PxShow.S01E02.r8.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShow.S01/PxShow.S01E02.PxShowⅢ集.mkv',
            'PxShow.S01/PxShow.[03v2].S01E02.mkv',
            'PxShow.S01/PxShow.4K60PHEVC.S01E02.mkv',
            'PxShow.S01/4K60PHDR/PxShow.S01E02.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'r8_pk_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=481,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

    def test_p1_5_r8_timeout_rpc_delayed_priority_write_preserves_wal_and_blocks_24h_stale_skip(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r8_p15_receipts.json'
        dest_p = self.library / 'Envious.S03E01.r8to.1080p.mkv'
        dest_p.write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(dest_p), 'status': 'DONE',
                          'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                          'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
        }), encoding='utf-8')
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._receipts_cache = None

        t = self.auto('r8_to_wal', name='Envious.S03.2025.1080p.WEB-DL', kind='tv', tmdb=261615,
                      state='stoppedDL', progress=0.5)
        self.records[t.hash].seasons = 'S03'
        self.records[t.hash].episodes = ''
        t.added_on = int(now - 3600)
        self.files[t.hash] = [
            self.file('Envious.S03/Envious.S03E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('Envious.S03/Envious.S03E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        self.library_file('Envious.S03E01.r8to.1080p.mkv', type='tv', tmdbid=261615,
                          seasons='S03', episodes='E01', download_hash='other_r8to', date=cur_date)
        self.p.data['file_upload_guard'] = {
            'qb': {
                t.hash: {
                    'added_on': t.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
                    'unresolved_since': {'0': now - 600}, 'states': {'0': 'UNKNOWN'},
                    'guard_paused': True, 'guard_pause_added_on': t.added_on, 'guard_paused_at': now - 600,
                }
            }
        }
        self.prepare()
        self.p._round_deadline = self.clock.now + 30.0
        self.qbc.torrents_file_priority.side_effect = TimeoutError('rpc timed out')
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])

        # RPC timed out while immediate readback still shows priority=1 -> library_skipped_pending MUST NOT be rolled back!
        entry1 = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertIn('0', entry1.get('library_skipped_pending') or {})
        self.assertTrue(entry1.get('guard_paused'))

        # Delayed write lands asynchronously on qB, and library row + receipt are removed
        self.files[t.hash][0].priority = 0
        self.rows.clear()
        self.clock.sleep(60)
        receipts_file.write_text(json.dumps({
            'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': [],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        self.assertTrue(self.p.data['file_upload_guard']['qb'][t.hash].get('guard_paused'))

        # 90,000s later: MUST NOT produce stale_skipped=[0] and MUST keep guard_paused
        self.clock.sleep(90000)
        receipts_file.write_text(json.dumps({
            'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': [],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertNotIn(0, entry_final.get('stale_skipped') or [])
        self.assertTrue(entry_final.get('guard_paused'))
        self.assertIn('0', entry_final.get('library_skipped_pending') or {})


class V11242CodexRound8MainDeadlineTests(SchedulingCase):
    """Codex 6.3 八轮终审 #6：主轮 spool_paused 与 metadata_wait 入口必须受 _round_deadline 约束。"""

    def test_p1_4_r8_spool_paused_and_metadata_wait_respect_round_deadline(self):
        for entry_mode in ('spool_paused', 'metadata_wait'):
            self.torrents.clear()
            self.files.clear()
            self.rows.clear()
            self.plugin.data.clear()
            self.plugin._enable_download_threshold = False
            self.plugin._enable_spool_guard = True
            self.sample(100)
            dest = self.root / f'lib_{entry_mode}.mkv'
            dest.write_bytes(b'x' * 1000)
            t = self.new(f'pack_{entry_mode}', state='pausedDL', progress=0.5, files=[
                self.file(f'pack_{entry_mode}/E1.mkv', size=1000, progress=1),
                self.file(f'pack_{entry_mode}/E2.mkv', size=1000, progress=0),
            ])
            row = self.row(f'pack_{entry_mode}/E1.mkv', size=1000, dest=str(dest))
            self.rows.append(row)
            self.write_receipts(self.receipt(row))
            if entry_mode == 'spool_paused':
                self.plugin.data['spool_paused'] = {'qb': [t.hash]}
            else:
                self.plugin.data['metadata_wait'] = {'qb': {t.hash: {'added_on': t.added_on, 'until': 0}}}
            self.qbc.torrents_file_priority.reset_mock()
            orig_get = self.plugin._get_torrent_files
            force_calls = {'n': 0}

            def slow_3rd_force(dl, th, force_refresh=False, **kw):
                if force_refresh and th == t.hash:
                    force_calls['n'] += 1
                    if force_calls['n'] == 3:
                        # Exceed ROUND_TIME_BUDGET_SECONDS so _round_deadline expires before priority write
                        self.clock.sleep(self.plugin.ROUND_TIME_BUDGET_SECONDS + 1.0)
                return orig_get(dl, th, force_refresh=force_refresh, **kw)

            with patch.object(self.plugin, '_get_torrent_files', side_effect=slow_3rd_force):
                self.run_round()
            self.qbc.torrents_file_priority.assert_not_called()
            self.assertEqual(self.files[t.hash][0].priority, 1, entry_mode)


class V11242CodexRound9ClosureTests(_TvMockMixin, GuardCase):
    """Codex 6.3 九轮终审全部 2 P0 + 5 P1 对抗回归测试。"""

    def _run_knot_replacement_r9(self, old_rel, cand_rel, ep_pairs, idx):
        from pathlib import Path
        _, FakeMeta, FakeMediaChain, _ = self._mock_tv_modules(title='Knot', year='2021', tmdb=601)
        now = self.clock.now
        self.p._reset_run_state()
        self.p._paths_known = True
        self.p._enable_library_dup_guard = True
        self.torrents.clear()
        self.qbc.torrents_delete.reset_mock()
        old_h, new_h = f'old_r9_{idx}', f'new_r9_{idx}'
        old = self.auto(old_h, name='Knot.S01.2021.1080p', kind='tv', tmdb=601, state='stoppedDL', progress=0.5)
        old.added_on = int(now - 3600)
        self.records[old_h].seasons = 'S01'
        self.records[old_h].episodes = ''
        self.records[old_h].title = 'Knot'
        self.records[old_h].year = '2021'
        self.records[old_h].type = '电视剧'
        old_top = old_rel.split('/')[0]
        old_payload = Path(old.save_path) / old_rel
        old_payload.parent.mkdir(parents=True, exist_ok=True)
        old_payload.write_bytes(b'x' * 1000)
        new = self.torrent(new_h, name='Knot.2021.Complete.2160p', state='stoppedDL', progress=0.0)
        new.added_on = int(now - 100)
        self.files[old_h] = [self.file(old_rel, index=0, priority=1, progress=0.5, size=2000)]
        self.files[new_h] = [self.file(cand_rel, index=0, priority=1, progress=0.0, size=2000)]
        pending = {
            old_h: {
                'downloader': 'qb', 'old_added_on': old.added_on, 'new_hash': new_h,
                'new_added_on': new.added_on, 'old_save_path': old.save_path, 'old_tops': [old_top],
                'candidate_hashes': [new_h], 'candidate_tmdbid': 601, 'old_tmdb_id': 601,
                'seasons': [1], 'episode_pairs': ep_pairs, 'submitted_at': now - 120,
                'require_fresh_session': False,
            }
        }
        self.p.data['replacement_pending'] = pending
        self.p.data['replacement_blocked'] = {}
        res_map = {'status': 'pending', 'reason': ''}
        with patch('app.chain.media.MediaChain', FakeMediaChain), \
                patch('app.core.metainfo.MetaInfo', FakeMeta), \
                patch.dict(self.p._original_identity.__globals__, {
                    'MediaChain': FakeMediaChain, 'MetaInfo': FakeMeta,
                }):
            self.p._poll_replacement(
                self.downloader, old, pending[old_h], pending, res_map,
                [old, new], deadline=self.clock.now + 10,
            )
        return old_h, new_h, res_map

    def test_p0_1_r9_allcaps_single_digit_3digit_bracket_and_s_dot_v_never_delete_old(self):
        bad_cands = [
            'KNOTS2/Knot.E01.2160p.mkv',
            'Knot.S[002]/Knot.E01.2160p.mkv',
            'Knot.S.V/Knot.E01.2160p.mkv',
        ]
        idx = 0
        for ep_pairs in ([], [[1, 1]]):
            for cf in bad_cands:
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r9(
                    'Old/Knot.S01E01.1080p.mkv', cf, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'{cf} ep_pairs={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), cf)

        idx += 1
        old_h, new_h, res_map = self._run_knot_replacement_r9(
            'Old/Knot.S01E01.1080p.mkv', 'Season 1/Knot.S01E01.2160p.mkv', [[1, 1]], idx,
        )
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes=old_h)
        self.assertEqual(res_map['status'], 'replaced')

    def test_p0_2_r9_glued_season_e_roman_and_prefix_bracket_v2_blocked_both_sides(self):
        bad_paths = [
            'Knot.S01EⅡ/Knot.E01.2160p.mkv',
            'Knot.S01.[v2]02/Knot.E01.2160p.mkv',
            'Season 1/Knot.[v2]02.S01E01.2160p.mkv',
            'Season 1/Knot.S01E01.KnotEⅡ.2160p.mkv',
        ]
        idx = 100
        for bp in bad_paths:
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r9(
                'Old/Knot.S01E01.1080p.mkv', bp, [[1, 1]], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'cand {bp}')
            self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {bp}')

            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r9(
                bp, 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {bp}')

    def test_p1_3_p1_4_p1_5_r9_alias_pack_and_chained_tech_hdr_dv_movie_protected(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r9_p13_receipts.json'

        # #3 Alias srcs
        bad_srcs = (
            'Beyond.Time.S02EⅡ/Beyond.Time.S02E01.2160p.HDR.mkv',
            'Beyond.Time.S02EⅡ/Beyond.Time.E01.2160p.HDR.mkv',
            'Beyond.Time.S02/Beyond.Time.[v2]02.S02E01.2160p.HDR.mkv',
        )
        for i, bad_src in enumerate(bad_srcs):
            self.assertEqual(self.p._parse_transfer_src_se(bad_src), (None, None), bad_src)
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._spool_receipts_file = str(receipts_file)
            self.p._spool_account_id = '1'
            tmdb = 245000 + i
            task = self.auto(f'r9_al_{i}', name='Beyond.Time.S02.2160p.WEB-DL.H265.HDR',
                             kind='tv', tmdb=tmdb, state='stoppedDL', progress=0.0)
            self.records[task.hash].seasons = 'S02'
            self.records[task.hash].episodes = ''
            task.added_on = int(now - 3600)
            self.files[task.hash] = [
                self.file(f'Beyond.Time.S02/Beyond.Time.S02E{ep:02d}.2160p.HDR.mkv',
                          index=ep - 1, priority=1, progress=0.0, size=2000)
                for ep in range(1, 5)
            ]
            self.qbc.torrents_file_priority.side_effect = self.apply_priority
            alias_fn = f'Beyond.Time.S01E01.r9_{i}.2160p.HDR.mkv'
            alias_path = self.library / alias_fn
            self.library_file(alias_fn, type='tv', tmdbid=tmdb, seasons='S01', episodes='E01',
                              download_hash=task.hash, date=cur_date, src=f'/media/downloads/{bad_src}')
            alias_path.write_bytes(b'x' * 2000)
            for ep in (2, 3):
                fn = f'Beyond.Time.S01E0{ep}.r9_{i}.2160p.HDR.mkv'
                self.library_file(fn, type='tv', tmdbid=tmdb, seasons='S01', episodes=f'E0{ep}',
                                  download_hash=f'other_r9_{i}_{ep}', date=cur_date)
                (self.library / fn).write_bytes(b'x' * 2000)
            receipts_file.write_text(json.dumps({
                'sampled_at': now - 10, 'complete': True, 'account_id': '1',
                'receipts': [{'account_id': '1', 'target_path': str(alias_path), 'status': 'DONE',
                              'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                              'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.prepare()
            self.p._content_start_allowed(self.downloader, task, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[task.hash]], [1, 1, 1, 1], bad_src)

        # #4 & #5 Pack tests (1080p SDR in library)
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.r9.1080p.mkv', type='tv', tmdbid=491,
                          seasons='S01', episodes='E02', download_hash='other_r9', date=cur_date)
        (self.library / 'PxShow.S01E02.r9.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShow.S01/PxShow.[v2]03.S01E02.mkv',
            'PxShow.S01EⅢ/PxShow.S01E02.mkv',
            'PxShow.S01/PxShow.S01E02.PxShowEⅢ.mkv',
            'PxShow.S01/PxShow.S01E02.1080pHEVCHDR.mkv',
            'PxShow.S01/PxShow.S01E02.1080pHEVCDV.mkv',
            'PxShow.S01/PxShow.S01E02.4K60PHEVCHDR.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'r9_pk_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=491,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

        # #5 Movie upgrade: 2160p SDR in library + movie Alpha.2024.2160p.4K60PHDR.WEB-DL -> HDR, NEVER auto-deleted
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.p._dedupe_movie_by_resolution = True
        self.p._library_dup_delete_record_only = True
        self.library_file('Alpha.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=499,
                          download_hash='alpha_sdr_old', date=cur_date)
        (self.library / 'Alpha.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
        tm = self.auto('alpha_hdr_upg', name='Alpha.2024.2160p.4K60PHDR.WEB-DL', kind='movie', tmdb=499,
                       state='stoppedDL', progress=0.0)
        tm.added_on = int(now - 3600)
        self.files[tm.hash] = [self.file('Alpha.2024.2160p.4K60PHDR.WEB-DL.mkv', index=0, priority=1, progress=0.0, size=2000)]
        self.qbc.torrents_delete.reset_mock()
        self.prepare()
        self.assertEqual(self.p._content_keys.get(tm.hash), {('movie', 499, '2160p', 'HDR', '')})
        self.assertTrue(self.p._content_start_allowed(self.downloader, tm, self.clock.now + 5))
        self.clock.sleep(90000)
        self.prepare()
        self.p._stop_library_duplicates(self.downloader, [tm], self.clock.now + 5)
        self.qbc.torrents_delete.assert_not_called()

    def test_p1_6_r9_slow_30s_rpc_timeout_restamps_wal_grace_and_requires_two_reads(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r9_p16_receipts.json'
        dest_p = self.library / 'Envious.S03E01.r9slow.1080p.mkv'
        dest_p.write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(dest_p), 'status': 'DONE',
                          'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                          'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
        }), encoding='utf-8')
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._receipts_cache = None
        t = self.auto('r9_slow_rpc', name='Envious.S03.2025.1080p.WEB-DL', kind='tv', tmdb=261615,
                      state='stoppedDL', progress=0.5)
        self.records[t.hash].seasons = 'S03'
        self.records[t.hash].episodes = ''
        t.added_on = int(now - 3600)
        self.files[t.hash] = [
            self.file('Envious.S03/Envious.S03E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('Envious.S03/Envious.S03E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        self.library_file('Envious.S03E01.r9slow.1080p.mkv', type='tv', tmdbid=261615,
                          seasons='S03', episodes='E01', download_hash='other_r9slow', date=cur_date)
        self.p.data['file_upload_guard'] = {
            'qb': {
                t.hash: {
                    'added_on': t.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
                    'unresolved_since': {'0': now - 600}, 'states': {'0': 'UNKNOWN'},
                    'guard_paused': True, 'guard_pause_added_on': t.added_on, 'guard_paused_at': now - 600,
                }
            }
        }
        self.prepare()
        self.p._round_deadline = self.clock.now + 60.0

        def slow_30s_timeout(**kw):
            self.clock.sleep(30)
            raise TimeoutError('slow rpc timeout')

        self.qbc.torrents_file_priority.side_effect = slow_30s_timeout
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        self.assertEqual(self.qbc.torrents_file_priority.call_count, 1)

        # 1s after slow RPC timed out: priority is STILL 1, DB still gone or present -> WAL MUST NOT clear!
        self.clock.sleep(1)
        self.rows.clear()
        receipts_file.write_text(json.dumps({
            'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': [],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        self.assertIn('0', self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {})

        # 2s later: delayed write lands as priority=0; advance 90,000s -> MUST NOT become stale_skipped!
        self.clock.sleep(2)
        self.files[t.hash][0].priority = 0
        self.clock.sleep(90000)
        receipts_file.write_text(json.dumps({
            'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': [],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertNotIn(0, entry_final.get('stale_skipped') or [])
        self.assertTrue(entry_final.get('guard_paused'))
        self.assertIn('0', entry_final.get('library_skipped_pending') or {})
        self.assertEqual(self.qbc.torrents_file_priority.call_count, 1)

    def test_p1_7_r9_local_partial_qb_file_never_clears_wal_or_lifts_guard_pause(self):
        from pathlib import Path
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r9_p17_receipts.json'
        dest_p = self.library / 'Envious.S03E01.r9qb.1080p.mkv'
        dest_p.write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(dest_p), 'status': 'DONE',
                          'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                          'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
        }), encoding='utf-8')
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._receipts_cache = None
        t = self.auto('r9_qb_part', name='Envious.S03.2025.1080p.WEB-DL', kind='tv', tmdb=261615,
                      state='stoppedDL', progress=0.5)
        self.records[t.hash].seasons = 'S03'
        self.records[t.hash].episodes = ''
        t.added_on = int(now - 3600)
        self.files[t.hash] = [
            self.file('Envious.S03/Envious.S03E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('Envious.S03/Envious.S03E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        self.library_file('Envious.S03E01.r9qb.1080p.mkv', type='tv', tmdbid=261615,
                          seasons='S03', episodes='E01', download_hash='other_r9qb', date=cur_date)
        self.p.data['file_upload_guard'] = {
            'qb': {
                t.hash: {
                    'added_on': t.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
                    'unresolved_since': {'0': now - 600}, 'states': {'0': 'UNKNOWN'},
                    'guard_paused': True, 'guard_pause_added_on': t.added_on, 'guard_paused_at': now - 600,
                }
            }
        }
        self.prepare()
        self.p._round_deadline = self.clock.now + 30.0
        self.qbc.torrents_file_priority.side_effect = TimeoutError('timeout')
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])

        # Delayed write lands as priority=0, DB & receipt cleared, real 1000B .!qB partial file exists on disk!
        self.files[t.hash][0].priority = 0
        self.rows.clear()
        part_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv.!qB'
        e02_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E02.1080p.mkv'
        part_file.parent.mkdir(parents=True, exist_ok=True)
        part_file.write_bytes(b'x' * 1000)
        e02_file.write_bytes(b'y' * 2000)

        self.clock.sleep(5)
        receipts_file.write_text(json.dumps({
            'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': [],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._paths_known = True
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
            blocked_now = self.p._upload_blocked(self.downloader, t, refresh=True)
        self.assertTrue(blocked_now)
        entry_after = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertTrue(entry_after.get('guard_paused'))
        self.assertIn('0', entry_after.get('library_skipped_pending') or {})
        self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or ())


class V11242CodexRound10ClosureTests(_TvMockMixin, GuardCase):
    """Codex 6.3 第 10 轮终审全部 6 项（2 P0 + 4 P1）闭环回归测试。"""

    def _run_knot_replacement_r10(self, old_rel: str, cand_rel: str, ep_pairs, idx: int = 0):
        from pathlib import Path
        _, FakeMeta, FakeMediaChain, _ = self._mock_tv_modules(title='Knot', year='2021', tmdb=602)
        now = self.clock.now
        self.p._reset_run_state()
        self.p._paths_known = True
        self.p._enable_library_dup_guard = True
        self.torrents.clear()
        self.qbc.torrents_delete.reset_mock()
        old_h, new_h = f'old_r10_{idx}', f'new_r10_{idx}'
        old = self.auto(old_h, name='Knot.S01.2021.1080p', kind='tv', tmdb=602, state='stoppedDL', progress=0.5)
        old.added_on = int(now - 3600)
        self.records[old_h].seasons = 'S01'
        self.records[old_h].episodes = ''
        self.records[old_h].title = 'Knot'
        self.records[old_h].year = '2021'
        self.records[old_h].type = '电视剧'
        old_top = old_rel.split('/')[0]
        old_payload = Path(old.save_path) / old_rel
        old_payload.parent.mkdir(parents=True, exist_ok=True)
        old_payload.write_bytes(b'x' * 1000)
        new = self.torrent(new_h, name='Knot.2021.Complete.2160p', state='stoppedDL', progress=0.0)
        new.added_on = int(now - 100)
        self.files[old_h] = [self.file(old_rel, index=0, priority=1, progress=0.5, size=2000)]
        self.files[new_h] = [self.file(cand_rel, index=0, priority=1, progress=0.0, size=2000)]
        pending = {
            old_h: {
                'downloader': 'qb', 'old_added_on': old.added_on, 'new_hash': new_h,
                'new_added_on': new.added_on, 'old_save_path': old.save_path, 'old_tops': [old_top],
                'candidate_hashes': [new_h], 'candidate_tmdbid': 602, 'old_tmdb_id': 602,
                'seasons': [1], 'episode_pairs': ep_pairs, 'submitted_at': now - 120,
                'require_fresh_session': False,
            }
        }
        self.p.data['replacement_pending'] = pending
        self.p.data['replacement_blocked'] = {}
        res_map = {'status': 'pending', 'reason': ''}
        with patch('app.chain.media.MediaChain', FakeMediaChain), \
                patch('app.core.metainfo.MetaInfo', FakeMeta), \
                patch.dict(self.p._original_identity.__globals__, {
                    'MediaChain': FakeMediaChain, 'MetaInfo': FakeMeta,
                }):
            self.p._poll_replacement(
                self.downloader, old, pending[old_h], pending, res_map,
                [old, new], deadline=self.clock.now + 10,
            )
        return old_h, new_h, res_map

    def test_p0_1_p0_2_r10_glued_season_suffix_and_glued_residual_episode_never_delete_old(self):
        # Positive control: same-season glued suffix still valid
        self.assertTrue(self.p._text_seasons_consistent('KnotS01v2', {1}))
        self.assertTrue(self.p._text_seasons_consistent('KnotS01complete', {1}))
        self.assertTrue(self.p._text_seasons_consistent('DTS2/AVS2/PS4/iOS16/macOS14', {1}))
        self.assertFalse(self.p._dir_has_residual_episode('MOVIE2/Season 1'))
        self.assertFalse(self.p._dir_has_residual_episode('KEEP.THE.2024/Season 1'))

        # P0 #1: glued season + version / complete suffix
        bad_season_cands = (
            'KnotS02v2/Knot.E01.2160p.mkv',
            'KnotS02complete/Knot.E01.2160p.mkv',
            'KNOTS2v2/Knot.E01.2160p.mkv',
            'KNOTS02complete/Knot.E01.2160p.mkv',
            'Knots02v2/Knot.E01.2160p.mkv',
            'KnotSIIv2/Knot.E01.2160p.mkv',
            'KnotSIIcomplete/Knot.E01.2160p.mkv',
        )
        idx = 0
        for cand in bad_season_cands:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', cand, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'{cand} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'{cand} ep={ep_pairs}')

        # P0 #2: glued residual episode in candidate AND old torrent
        bad_ep_paths = (
            'KnotE002/Knot.E01.2160p.mkv',
            'KnotE2/Knot.E01.2160p.mkv',
            'KnotE[II]/Knot.E01.2160p.mkv',
            'Knot02of12/Knot.E01.2160p.mkv',
            'KNOTE2/Knot.E01.2160p.mkv',
            'KNOTE002/Knot.E01.2160p.mkv',
            'KnotE.II/Knot.E01.2160p.mkv',
            'KnotEP[II]/Knot.E01.2160p.mkv',
        )
        for bp in bad_ep_paths:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'cand {bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {bp}')

            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r10(
                bp, 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {bp}')

    def test_p1_3_p1_4_r10_alias_pack_and_dv_plus_hdr10_auto_delete_protected(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r10_p13_receipts.json'

        # P1 #3a: Alias transfer src with glued residual episode Beyond.TimeE002/
        bad_src = 'Beyond.TimeE002/Beyond.Time.S02E01.2160p.HDR.mkv'
        self.assertEqual(self.p._parse_transfer_src_se(bad_src), (None, None))
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        task = self.auto('r10_al_0', name='Beyond.Time.S02.2160p.WEB-DL.H265.HDR',
                         kind='tv', tmdb=246001, state='stoppedDL', progress=0.0)
        self.records[task.hash].seasons = 'S02'
        self.records[task.hash].episodes = ''
        task.added_on = int(now - 3600)
        self.files[task.hash] = [
            self.file(f'Beyond.Time.S02/Beyond.Time.S02E{ep:02d}.2160p.HDR.mkv',
                      index=ep - 1, priority=1, progress=0.0, size=2000)
            for ep in range(1, 5)
        ]
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        alias_fn = 'Beyond.Time.S01E01.r10.2160p.HDR.mkv'
        alias_path = self.library / alias_fn
        self.library_file(alias_fn, type='tv', tmdbid=246001, seasons='S01', episodes='E01',
                          download_hash=task.hash, date=cur_date, src=f'/media/downloads/{bad_src}')
        alias_path.write_bytes(b'x' * 2000)
        for ep in (2, 3):
            fn = f'Beyond.Time.S01E0{ep}.r10.2160p.HDR.mkv'
            self.library_file(fn, type='tv', tmdbid=246001, seasons='S01', episodes=f'E0{ep}',
                              download_hash=f'other_r10_{ep}', date=cur_date)
            (self.library / fn).write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'sampled_at': now - 10, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(alias_path), 'status': 'DONE',
                          'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                          'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.prepare()
        self.p._content_start_allowed(self.downloader, task, self.clock.now + 5)
        self.assertEqual([f.priority for f in self.files[task.hash]], [1, 1, 1, 1])

        # P1 #3b & #4 (pack): PxShowE003/ and DV+HDR10 in 1080p SDR pack must NEVER skip E02
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.r10.1080p.mkv', type='tv', tmdbid=492,
                          seasons='S01', episodes='E02', download_hash='other_r10_pk', date=cur_date)
        (self.library / 'PxShow.S01E02.r10.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShowE003/PxShow.S01E02.1080p.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.DV+HDR10.WEB-DL.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.HDR10+DV.WEB-DL.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.DV+HDR10+.WEB-DL.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'r10_pk_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=492,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

        # Positive control: DV+HDR10 / HDR10+DV / DV+HDR10+ valid inside DV pack
        for fname in (
            'PxShow.S01/PxShow.S01E01.2160p.DV+HDR10.WEB-DL.mkv',
            'PxShow.S01/PxShow.S01E01.2160p.HDR10+DV.WEB-DL.mkv',
            'PxShow.S01/PxShow.S01E01.2160p.DV+HDR10+.WEB-DL.mkv',
        ):
            self.assertEqual(
                self.p._parse_season_pack_media_file(fname, ('tv', 492, '2160p', 'DV', '', 1)),
                {('tv', 492, '2160p', 'DV', '', 1, 1)},
                fname,
            )

        # P1 #4 (movie auto-delete): 2160p SDR in library + DV+HDR10 movie upgrade with _enable_library_dup_auto_delete=True
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.p._enable_library_dup_auto_delete = True
        self.p._dedupe_movie_by_resolution = True
        self.library_file('Alpha.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=498,
                          download_hash='alpha_r10_sdr', date=cur_date)
        (self.library / 'Alpha.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
        tm = self.auto('alpha_r10_dv', name='Alpha.2024.2160p.DV+HDR10.WEB-DL', kind='movie', tmdb=498,
                       state='stoppedDL', progress=0.0)
        tm.added_on = int(now - 3600)
        self.files[tm.hash] = [self.file('Alpha.2024.2160p.DV+HDR10.WEB-DL.mkv', index=0, priority=1, progress=0.0, size=2000)]
        self.qbc.torrents_delete.reset_mock()
        self.prepare()
        self.assertEqual(self.p._content_keys.get(tm.hash), {('movie', 498, '2160p', 'DV', '')})
        self.assertTrue(self.p._content_start_allowed(self.downloader, tm, self.clock.now + 5))
        self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
        self.prepare()
        self.qbc.torrents_delete.assert_not_called()

    def _setup_r10_wal_timeout_task(self, tag: str):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / f'r10_{tag}_receipts.json'
        dest_p = self.library / f'Envious.S03E01.{tag}.1080p.mkv'
        dest_p.write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(dest_p), 'status': 'DONE',
                          'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                          'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
        }), encoding='utf-8')
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._receipts_cache = None
        t = self.auto(f'r10_{tag}', name='Envious.S03.2025.1080p.WEB-DL', kind='tv', tmdb=261615,
                      state='stoppedDL', progress=0.5)
        self.records[t.hash].seasons = 'S03'
        self.records[t.hash].episodes = ''
        t.added_on = int(now - 3600)
        self.files[t.hash] = [
            self.file('Envious.S03/Envious.S03E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('Envious.S03/Envious.S03E02.1080p.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        self.library_file(f'Envious.S03E01.{tag}.1080p.mkv', type='tv', tmdbid=261615,
                          seasons='S03', episodes='E01', download_hash=f'other_{tag}', date=cur_date)
        self.p.data['file_upload_guard'] = {
            'qb': {
                t.hash: {
                    'added_on': t.added_on, 'unresolved': [0], 'unresolved_reasons': {'0': 'progress'},
                    'unresolved_since': {'0': now - 600}, 'states': {'0': 'UNKNOWN'},
                    'guard_paused': True, 'guard_pause_added_on': t.added_on, 'guard_paused_at': now - 600,
                }
            }
        }
        self.prepare()
        self.p._round_deadline = self.clock.now + 120.0
        self.qbc.torrents_file_priority.side_effect = TimeoutError('rpc timeout')
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        self.assertIn('0', self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {})
        return t, receipts_file

    def test_p1_5_r10_same_round_slow_retry_and_1_none_1_and_readonly_never_clear_wal(self):
        # 5a: Same-round slow _local_files (31s) triggers L11019 + L11051 in one _recheck_upload_guard_paused -> MUST count only ONCE!
        t, receipts_file = self._setup_r10_wal_timeout_task('slow_same_round')
        self.rows.clear()
        self.clock.sleep(31)
        receipts_file.write_text(json.dumps({
            'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': [],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 120.0
        calls = {'n': 0}

        def slow_first_local(_t, _f, strict=False):
            calls['n'] += 1
            if calls['n'] == 1:
                self.clock.sleep(31)
            return ({0, 1}, {0})

        with patch.object(self.p, '_local_files', side_effect=slow_first_local), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        self.assertGreaterEqual(calls['n'], 2)
        entry_after = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertIn('0', entry_after.get('library_skipped_pending') or {})
        self.assertEqual((entry_after.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 1)
        self.assertTrue(entry_after.get('guard_paused'))
        self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or ())

        # 5c: read_only=True MUST NEVER clear WAL even after another 31s
        self.clock.sleep(31)
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({0, 1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            ro_blocked = self.p._upload_blocked(self.downloader, t, refresh=True, read_only=True)
        self.assertTrue(ro_blocked)
        self.assertIn('0', self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {})

        # 5b: 1 -> None -> 1 across 3 independent rounds resets clear_reads on None and NEVER clears WAL on 3rd round
        self.rows.clear()
        self.torrents.clear()
        t2, rf2 = self._setup_r10_wal_timeout_task('one_none_one')
        self.rows.clear()
        for r_idx, prio in enumerate((1, None, 1), 1):
            self.clock.sleep(31)
            self.files[t2.hash][0].priority = prio
            rf2.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': [],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf2)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t2])
        entry2 = self.p.data['file_upload_guard']['qb'][t2.hash]
        self.assertIn('0', entry2.get('library_skipped_pending') or {})
        self.assertEqual((entry2.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 1)
        self.assertTrue(entry2.get('guard_paused'))

    def test_p1_6_r10_regular_mkv_incomplete_payload_never_clears_wal_within_grace(self):
        from pathlib import Path
        t, receipts_file = self._setup_r10_wal_timeout_task('reg_mkv_part')
        self.rows.clear()
        # Keep priority=1, progress=0.5, save 1000B residual payload as regular .mkv (declared size 2000B)
        reg_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv'
        e02_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E02.1080p.mkv'
        reg_file.parent.mkdir(parents=True, exist_ok=True)
        reg_file.write_bytes(b'x' * 1000)
        e02_file.write_bytes(b'y' * 2000)

        self.clock.sleep(5)
        receipts_file.write_text(json.dumps({
            'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': [],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._paths_known = True
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
            blocked_now = self.p._upload_blocked(self.downloader, t, refresh=True)
        self.assertTrue(blocked_now)
        entry_after = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertTrue(entry_after.get('guard_paused'))
        self.assertIn('0', entry_after.get('library_skipped_pending') or {})
        self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or ())


class V11242CodexRound11ClosureTests(_TvMockMixin, GuardCase):
    """Codex 6.3 第 11 轮终审全部 6 项（2 P0 + 4 P1）闭环回归测试。"""

    _run_knot_replacement_r10 = V11242CodexRound10ClosureTests._run_knot_replacement_r10
    _setup_r10_wal_timeout_task = V11242CodexRound10ClosureTests._setup_r10_wal_timeout_task

    def test_p0_1_p0_2_r11_roman_release_suffix_tech_suffix_mixed_ep_and_consecutive_ep(self):
        # Positive controls
        self.assertTrue(self.p._text_seasons_consistent('KnotS01web-dl/KnotS01h265/DTS2/AVS2', {1}))
        self.assertTrue(self.p._text_seasons_consistent('/tmp/tmpks04xyz/tmp1s02hdq/Show.S01E01.mkv', {1}))
        self.assertFalse(self.p._dir_has_residual_episode('MOVIE2/KEEP.THE.2024/Season 1'))

        # P0-1: glued Roman/numeric season with REPACK / Full / web-dl / h265 (both candidate and old, both ep_pairs)
        bad_season_paths = (
            'KnotSIIREPACK/Knot.E01.2160p.mkv',
            'KnotSIIFull/Knot.E01.2160p.mkv',
            'KnotS02web-dl/Knot.E01.2160p.mkv',
            'KnotS02h265/Knot.E01.2160p.mkv',
            'KnotS02h.265/Knot.E01.2160p.mkv',
            'KnotS02blu-ray/Knot.E01.2160p.mkv',
            'KNOTSIIREPACK/Knot.E01.2160p.mkv',
            'KnotS021080p/Knot.E01.2160p.mkv',
        )
        idx = 200
        for bp in bad_season_paths:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'cand {bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {bp}')
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r10(
                bp, 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {bp}')

        # P0-2: mixed-case Ep, Ep[II], consecutive E02E03, E02REPACK (both candidate and old)
        bad_ep_paths = (
            'KnotEp2/Knot.E01.2160p.mkv',
            'KnotEp[II]/Knot.E01.2160p.mkv',
            'KnotE02E03/Knot.E01.2160p.mkv',
            'KnotE02REPACK/Knot.E01.2160p.mkv',
            'KnotEIIREPACK/Knot.E01.2160p.mkv',
            'KnotEIIFull/Knot.E01.2160p.mkv',
            'KNOTEp2/Knot.E01.2160p.mkv',
        )
        for bp in bad_ep_paths:
            self.assertTrue(self.p._dir_has_residual_episode(bp.split('/')[0]), bp)
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'cand {bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {bp}')
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r10(
                bp, 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {bp}')

    def test_p1_3_p1_4_r11_mixed_ep_alias_pack_and_dv_hdr10_imax_repack_protected(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r11_p13_receipts.json'

        # P1-3a: Beyond.TimeEp2/ alias transfer src
        bad_src = 'Beyond.TimeEp2/Beyond.Time.S02E01.2160p.HDR.mkv'
        self.assertEqual(self.p._parse_transfer_src_se(bad_src), (None, None))
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        task = self.auto('r11_al_0', name='Beyond.Time.S02.2160p.WEB-DL.H265.HDR',
                         kind='tv', tmdb=247001, state='stoppedDL', progress=0.0)
        self.records[task.hash].seasons = 'S02'
        self.records[task.hash].episodes = ''
        task.added_on = int(now - 3600)
        self.files[task.hash] = [
            self.file(f'Beyond.Time.S02/Beyond.Time.S02E{ep:02d}.2160p.HDR.mkv',
                      index=ep - 1, priority=1, progress=0.0, size=2000)
            for ep in range(1, 5)
        ]
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        alias_fn = 'Beyond.Time.S01E01.r11.2160p.HDR.mkv'
        alias_path = self.library / alias_fn
        self.library_file(alias_fn, type='tv', tmdbid=247001, seasons='S01', episodes='E01',
                          download_hash=task.hash, date=cur_date, src=f'/media/downloads/{bad_src}')
        alias_path.write_bytes(b'x' * 2000)
        for ep in (2, 3):
            fn = f'Beyond.Time.S01E0{ep}.r11.2160p.HDR.mkv'
            self.library_file(fn, type='tv', tmdbid=247001, seasons='S01', episodes=f'E0{ep}',
                              download_hash=f'other_r11_{ep}', date=cur_date)
            (self.library / fn).write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'sampled_at': now - 10, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(alias_path), 'status': 'DONE',
                          'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                          'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.prepare()
        self.p._content_start_allowed(self.downloader, task, self.clock.now + 5)
        self.assertEqual([f.priority for f in self.files[task.hash]], [1, 1, 1, 1])

        # P1-3b & P1-4 (pack): PxShowEp3/ and DV+HDR10+IMAX / DV+HDR10+REPACK in 1080p SDR pack
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.r11.1080p.mkv', type='tv', tmdbid=493,
                          seasons='S01', episodes='E02', download_hash='other_r11_pk', date=cur_date)
        (self.library / 'PxShow.S01E02.r11.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShowEp3/PxShow.S01E02.1080p.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.DV+HDR10+IMAX.WEB-DL.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.DV+HDR10+REPACK.WEB-DL.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.HDR10+IMAX.WEB-DL.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'r11_pk_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=493,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

        # Positive control: DV+HDR10+IMAX / DV+HDR10+REPACK valid inside DV pack
        for fname in (
            'PxShow.S01/PxShow.S01E01.2160p.DV+HDR10+IMAX.WEB-DL.mkv',
            'PxShow.S01/PxShow.S01E01.2160p.DV+HDR10+REPACK.WEB-DL.mkv',
        ):
            self.assertEqual(
                self.p._parse_season_pack_media_file(fname, ('tv', 493, '2160p', 'DV', '', 1)),
                {('tv', 493, '2160p', 'DV', '', 1, 1)},
                fname,
            )

        # P1-4 (movie auto-delete): DV+HDR10+IMAX & DV+HDR10+REPACK NEVER downgraded to SDR or auto-deleted
        for j, mname in enumerate((
            'Alpha.2024.2160p.DV+HDR10+IMAX.WEB-DL',
            'Alpha.2024.2160p.DV+HDR10+REPACK.WEB-DL',
        )):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = True
            self.p._dedupe_movie_by_resolution = True
            tmdb_m = 496 + j
            self.library_file(f'Alpha.{j}.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=tmdb_m,
                              download_hash=f'alpha_r11_sdr_{j}', date=cur_date)
            (self.library / f'Alpha.{j}.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tm = self.auto(f'alpha_r11_dv_{j}', name=mname, kind='movie', tmdb=tmdb_m,
                           state='stoppedDL', progress=0.0)
            tm.added_on = int(now - 3600)
            self.files[tm.hash] = [self.file(f'{mname}.mkv', index=0, priority=1, progress=0.0, size=2000)]
            self.qbc.torrents_delete.reset_mock()
            self.prepare()
            self.assertEqual(self.p._content_keys.get(tm.hash), {('movie', tmdb_m, '2160p', 'DV', '')}, mname)
            self.assertTrue(self.p._content_start_allowed(self.downloader, tm, self.clock.now + 5), mname)
            self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
            self.prepare()
            self.qbc.torrents_delete.assert_not_called()

    def test_p1_5_r11_files_rpc_timeout_or_empty_list_resets_wal_clear_reads(self):
        from pathlib import Path
        for mode in ('timeout', 'empty'):
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(f'r11_p15_{mode}')
            self.rows.clear()
            # Put regular 1000B incomplete .mkv on disk too (same as Codex scenario)
            reg_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv'
            e02_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E02.1080p.mkv'
            reg_file.parent.mkdir(parents=True, exist_ok=True)
            reg_file.write_bytes(b'x' * 1000)
            e02_file.write_bytes(b'y' * 2000)

            # Round 1 (t+31s): valid priority=1 -> clear_reads=1
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._paths_known = True
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, mode,
            )

            # Round 2 (t+62s): torrents_files raises TimeoutError OR returns empty list -> MUST reset clear_reads=0!
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._paths_known = True
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            orig_files_side = self.qbc.torrents_files.side_effect
            if mode == 'timeout':
                self.qbc.torrents_files.side_effect = TimeoutError('qb timeout')
            else:
                self.qbc.torrents_files.side_effect = lambda torrent_hash=None: []
            try:
                with patch.object(self.p, '_get_transfer_records', return_value=[]):
                    self.p._recheck_upload_guard_paused(self.downloader, [t])
            finally:
                self.qbc.torrents_files.side_effect = orig_files_side
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                0, mode,
            )

            # Round 3 (t+93s): valid priority=1 again -> clear_reads=1 ONLY, WAL & guard_paused preserved, NOT threshold_paused!
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._paths_known = True
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_after = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_after.get('library_skipped_pending') or {}, mode)
            self.assertEqual((entry_after.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 1, mode)
            self.assertTrue(entry_after.get('guard_paused'), mode)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), mode)

    def test_p1_6_r11_incomplete_file_list_resets_wal_and_blocks_24h_stale_skip(self):
        t, rf = self._setup_r10_wal_timeout_task('r11_p16_partial_list')
        self.rows.clear()
        full_files = list(self.files[t.hash])

        # Round 1 (t+31s): full file list [0, 1], priority=1 -> clear_reads=1
        self.clock.sleep(31)
        rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        self.assertEqual(
            (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
            1,
        )

        # Round 2 (t+62s): incomplete list returning ONLY index 0 (missing selected index 1) -> MUST reset clear_reads=0 and KEEP WAL!
        self.clock.sleep(31)
        self.files[t.hash] = [full_files[0]]
        rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertIn('0', entry_mid.get('library_skipped_pending') or {})
        self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0)

        # Delayed write lands as priority=0, advance 90,000s, restore full file list -> MUST NOT stale_skipped or threshold_paused!
        full_files[0].priority = 0
        self.files[t.hash] = full_files
        self.clock.sleep(90000)
        rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertIn('0', entry_final.get('library_skipped_pending') or {})
        self.assertNotIn(0, entry_final.get('stale_skipped') or [])
        self.assertTrue(entry_final.get('guard_paused'))
        self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or ())
class V11242CodexRound12ClosureTests(_TvMockMixin, GuardCase):
    """Codex 6.3 第 12 轮终审全部 6 项（2 P0 + 4 P1）闭环回归测试。"""

    _run_knot_replacement_r10 = V11242CodexRound10ClosureTests._run_knot_replacement_r10
    _setup_r10_wal_timeout_task = V11242CodexRound10ClosureTests._setup_r10_wal_timeout_task

    def test_p0_1_p0_2_r12_glued_tech_season_and_standalone_roman_ep_never_delete_old(self):
        # Positive controls
        self.assertTrue(self.p._text_seasons_consistent('/tmp/tmpks04xyz/tmp1s02hdq/Show.S01E01.mkv', {1}))
        self.assertTrue(self.p._text_seasons_consistent('Knot.S01WEB/Knot.S012160pHEVC/Knot.S01DDP5.1', {1}))

        # P0-1: Knot.S02WEB, Knot.S022160pHEVC, Knot.S02DDP5.1 (+ glued variants)
        bad_cands = (
            'Knot.S02WEB/Knot.E01.2160p.mkv',
            'Knot.S022160pHEVC/Knot.E01.2160p.mkv',
            'Knot.S02DDP5.1/Knot.E01.2160p.mkv',
            'KnotS02WEB/Knot.E01.2160p.mkv',
            'KnotS022160pHEVC/Knot.E01.2160p.mkv',
            'KnotS02DDP5.1/Knot.E01.2160p.mkv',
            # P0-2: standalone & season-prefixed Roman episodes with REPACK/Full suffix
            'Knot.S01EIIREPACK/Knot.E01.2160p.mkv',
            'Knot.EpIIREPACK/Knot.E01.2160p.mkv',
            'Knot.EIIREPACK/Knot.E01.2160p.mkv',
        )
        idx = 300
        for bp in bad_cands:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'{bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'{bp}')

    def test_p0_2_p1_3_r12_alias_pack_and_dvwebdl_dvh265_protected(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        receipts_file = self.root / 'r12_p12_receipts.json'

        # P0-2 alias: Beyond.Time.S02EIIREPACK/
        bad_src = 'Beyond.Time.S02EIIREPACK/Beyond.Time.S02E01.2160p.HDR.mkv'
        self.assertEqual(self.p._parse_transfer_src_se(bad_src), (None, None))
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.p._spool_account_id = '1'
        task = self.auto('r12_al_0', name='Beyond.Time.S02.2160p.WEB-DL.H265.HDR',
                         kind='tv', tmdb=248001, state='stoppedDL', progress=0.0)
        self.records[task.hash].seasons = 'S02'
        self.records[task.hash].episodes = ''
        task.added_on = int(now - 3600)
        self.files[task.hash] = [
            self.file(f'Beyond.Time.S02/Beyond.Time.S02E{ep:02d}.2160p.HDR.mkv',
                      index=ep - 1, priority=1, progress=0.0, size=2000)
            for ep in range(1, 5)
        ]
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        alias_fn = 'Beyond.Time.S01E01.r12.2160p.HDR.mkv'
        alias_path = self.library / alias_fn
        self.library_file(alias_fn, type='tv', tmdbid=248001, seasons='S01', episodes='E01',
                          download_hash=task.hash, date=cur_date, src=f'/media/downloads/{bad_src}')
        alias_path.write_bytes(b'x' * 2000)
        for ep in (2, 3):
            fn = f'Beyond.Time.S01E0{ep}.r12.2160p.HDR.mkv'
            self.library_file(fn, type='tv', tmdbid=248001, seasons='S01', episodes=f'E0{ep}',
                              download_hash=f'other_r12_{ep}', date=cur_date)
            (self.library / fn).write_bytes(b'x' * 2000)
        receipts_file.write_text(json.dumps({
            'sampled_at': now - 10, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(alias_path), 'status': 'DONE',
                          'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                          'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300}],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.prepare()
        self.p._content_start_allowed(self.downloader, task, self.clock.now + 5)
        self.assertEqual([f.priority for f in self.files[task.hash]], [1, 1, 1, 1])

        # P0-2 & P1-3 (pack): PxShow.S01EIIIREPACK/ & DVWEB-DL / DVH.265 in 1080p SDR pack
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.r12.1080p.mkv', type='tv', tmdbid=494,
                          seasons='S01', episodes='E02', download_hash='other_r12_pk', date=cur_date)
        (self.library / 'PxShow.S01E02.r12.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShow.S01EIIIREPACK/PxShow.S01E02.1080p.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.DVWEB-DL.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.DVH.265.WEB-DL.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.DVBlu-Ray.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'r12_pk_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=494,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

        # Positive control: DVWEB-DL & DVH.265 valid inside DV pack
        for fname in (
            'PxShow.S01/PxShow.S01E01.2160p.DVWEB-DL.mkv',
            'PxShow.S01/PxShow.S01E01.2160p.DVH.265.WEB-DL.mkv',
        ):
            self.assertEqual(
                self.p._parse_season_pack_media_file(fname, ('tv', 494, '2160p', 'DV', '', 1)),
                {('tv', 494, '2160p', 'DV', '', 1, 1)},
                fname,
            )

        # P1-3 (movie auto-delete): DVWEB-DL & DVH.265.WEB-DL NEVER downgraded to SDR or auto-deleted
        for j, mname in enumerate((
            'Alpha.2024.2160p.DVWEB-DL',
            'Alpha.2024.2160p.DVH.265.WEB-DL',
        )):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = True
            self.p._dedupe_movie_by_resolution = True
            tmdb_m = 485 + j
            self.library_file(f'Alpha12.{j}.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=tmdb_m,
                              download_hash=f'alpha_r12_sdr_{j}', date=cur_date)
            (self.library / f'Alpha12.{j}.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tm = self.auto(f'alpha_r12_dv_{j}', name=mname, kind='movie', tmdb=tmdb_m,
                           state='stoppedDL', progress=0.0)
            tm.added_on = int(now - 3600)
            self.files[tm.hash] = [self.file(f'{mname}.mkv', index=0, priority=1, progress=0.0, size=2000)]
            self.qbc.torrents_delete.reset_mock()
            self.prepare()
            self.assertEqual(self.p._content_keys.get(tm.hash), {('movie', tmdb_m, '2160p', 'DV', '')}, mname)
            self.assertTrue(self.p._content_start_allowed(self.downloader, tm, self.clock.now + 5), mname)
            self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
            self.prepare()
            self.qbc.torrents_delete.assert_not_called()

    def test_p1_4_r12_round2_transfer_history_timeout_restores_last_wal(self):
        t, rf = self._setup_r10_wal_timeout_task('r12_hist_to')
        self.rows.clear()

        # Round 1 (t+31s): clear_reads=1
        self.clock.sleep(31)
        rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        self.assertEqual(
            (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
            1,
        )

        # Round 2 (t+62s): _get_transfer_records raises TimeoutError -> MUST restore WAL & reset clear_reads=0!
        self.clock.sleep(31)
        rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', side_effect=TimeoutError('db timeout')):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertIn('0', entry_mid.get('library_skipped_pending') or {})
        self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0)

        # Delayed write lands as priority=0, advance 90,000s -> MUST NOT stale_skipped or threshold_paused!
        self.files[t.hash][0].priority = 0
        self.clock.sleep(90000)
        rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertIn('0', entry_final.get('library_skipped_pending') or {})
        self.assertNotIn(0, entry_final.get('stale_skipped') or [])
        self.assertTrue(entry_final.get('guard_paused'))
        self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or ())
    def test_p1_5_r12_batch_guards_force_persists_wal_reset_immediately(self):
        for mode in ('checkingDL', 'partial_list'):
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(f'r12_batch_{mode}')
            self.rows.clear()
            full_files = list(self.files[t.hash])

            # Round 1 (t+31s): clear_reads=1 persisted
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._batch_guards = True
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            # Immediately persisted even under _batch_guards=True (before any _flush_guards!)
            persisted_r1 = (self.p.get_data('file_upload_guard') or {}).get('qb', {}).get(t.hash, {})
            self.assertEqual((persisted_r1.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 1, mode)

            # Round 2 (t+62s) under _batch_guards=True: checkingDL OR partial list [0] -> MUST immediately persist clear_reads=0!
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._batch_guards = True
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            if mode == 'checkingDL':
                t.state = 'checkingDL'
            else:
                self.files[t.hash] = [full_files[0]]
            with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            # Verify persisted storage directly WITHOUT calling _flush_guards (simulating crash/restart before batch end)!
            persisted_r2 = (self.p.get_data('file_upload_guard') or {}).get('qb', {}).get(t.hash, {})
            self.assertEqual((persisted_r2.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, mode)
            self.assertNotIn('last_clear_ts', (persisted_r2.get('library_skipped_pending') or {}).get('0', {}), mode)
            t.state = 'stoppedDL'
            self.files[t.hash] = full_files

    def test_p1_6_r12_multi_file_wal_single_identity_conflict_resets_all_indexes(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        rf = self.root / 'r12_p16_multi_receipts.json'
        t = self.auto('r12_multi_wal', name='Envious.S03.2025.1080p.WEB-DL', kind='tv', tmdb=261615,
                      state='stoppedDL', progress=0.5)
        self.records[t.hash].seasons = 'S03'
        self.records[t.hash].episodes = ''
        t.added_on = int(now - 3600)
        self.files[t.hash] = [
            self.file('Envious.S03/Envious.S03E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('Envious.S03/Envious.S03E02.1080p.mkv', index=1, priority=1, progress=0.5, size=2000),
            self.file('Envious.S03/Envious.S03E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
        ]
        # Seed two pending WAL entries (0 and 1) from a timed-out multi-file write
        self.p.data['file_upload_guard'] = {
            'qb': {
                t.hash: {
                    'added_on': t.added_on, 'initial_selected': [0, 1, 2],
                    'unresolved': [0, 1], 'unresolved_reasons': {'0': 'progress', '1': 'progress'},
                    'unresolved_since': {'0': now - 600, '1': now - 600},
                    'states': {'0': 'UNKNOWN', '1': 'UNKNOWN'},
                    'guard_paused': True, 'guard_pause_added_on': t.added_on, 'guard_paused_at': now - 600,
                    'library_skipped_pending': {
                        '0': {'name': 'Envious.S03/Envious.S03E01.1080p.mkv', 'size': 2000, 'ts': now, 'clear_reads': 0},
                        '1': {'name': 'Envious.S03/Envious.S03E02.1080p.mkv', 'size': 2000, 'ts': now, 'clear_reads': 0},
                    },
                }
            }
        }
        rf.write_text(json.dumps({'sampled_at': now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'

        # Round 1 (t+31s): both 0 and 1 valid priority=1 -> clear_reads=1 for both
        self.clock.sleep(31)
        rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({2}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        pend1 = self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}
        self.assertEqual(pend1.get('0', {}).get('clear_reads'), 1)
        self.assertEqual(pend1.get('1', {}).get('clear_reads'), 1)

        # Round 2 (t+62s): rename ONLY index 1 -> MUST halt & reset BOTH index 0 and index 1!
        self.clock.sleep(31)
        orig_name_1 = self.files[t.hash][1].name
        self.files[t.hash][1].name = 'Envious.S03/Envious.S03E02.RENAMED.1080p.mkv'
        rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({2}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        pend2 = self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}
        self.assertIn('0', pend2)
        self.assertIn('1', pend2)
        self.assertEqual(pend2.get('0', {}).get('clear_reads'), 0)
        self.assertEqual(pend2.get('1', {}).get('clear_reads'), 0)

        # Restore name, delayed write lands index 0 as priority=0, advance 90,000s -> MUST NOT stale_skipped or threshold_paused!
        self.files[t.hash][1].name = orig_name_1
        self.files[t.hash][0].priority = 0
        self.clock.sleep(90000)
        rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({2}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertIn('0', entry_final.get('library_skipped_pending') or {})
        self.assertNotIn(0, entry_final.get('stale_skipped') or [])
        self.assertTrue(entry_final.get('guard_paused'))
        self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or ())
class V11242CodexRound13ClosureTests(_TvMockMixin, GuardCase):
    """Codex 6.3 第 13 轮终审全部 6 项（3 P0 + 3 P1）闭环回归测试。"""

    _run_knot_replacement_r10 = V11242CodexRound10ClosureTests._run_knot_replacement_r10
    _setup_r10_wal_timeout_task = V11242CodexRound10ClosureTests._setup_r10_wal_timeout_task

    def test_p0_1_p0_2_p0_3_r13_fps_season_range_roman21plus_and_nxm_nnofnn_glued_suffix(self):
        # Positive controls
        self.assertTrue(self.p._text_seasons_consistent('Knot.S01-2160p/Knot.S01-4K60P/KnotS014K60PHDR/KnotS012160p60fps', {1}))
        self.assertTrue(self.p._text_seasons_consistent('/tmp/tmpks04xyz/tmp1s02hdq/Six.2024/Book.of.Eli/Show.S01E01.mkv', {1}))
        self.assertFalse(self.p._dir_has_residual_episode('Book.of.Eli/Season 1'))

        bad_cands = (
            # P0-1: glued fps, explicit Season022160p, range S01-022160p
            'KnotS024K60PHDR/Knot.E01.2160p.mkv',
            'KnotS022160p60fps/Knot.E01.2160p.mkv',
            'Knot.Season022160p/Knot.E01.2160p.mkv',
            'Knot.S01-022160p/Knot.E01.2160p.mkv',
            # P0-2: Roman >= 21 & EP.No.II
            'Knot.S01EXXI/Knot.E01.2160p.mkv',
            'Knot.S01EPXXIV/Knot.E01.2160p.mkv',
            'Knot.S01EP.No.II/Knot.E01.2160p.mkv',
            'Knot.E.XXI/Knot.E01.2160p.mkv',
            # P0-3: NxM & NNofNN glued release/tech suffixes
            'Knot.2x02WEB-DL/Knot.E01.2160p.mkv',
            'Knot.1x02REPACK/Knot.E01.2160p.mkv',
            'Knot.02of12REPACK/Knot.E01.2160p.mkv',
        )
        idx = 400
        for bp in bad_cands:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'{bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'{bp}')

        # P0-2 alias & pack check for XXI / XXIV / EP.No.II / E.XXI
        for bad_dir in ('Knot.S01EXXI', 'Knot.S01EPXXIV', 'Knot.S01EP.No.II', 'Knot.E.XXI'):
            self.assertEqual(self.p._parse_transfer_src_se(f'{bad_dir}/Knot.S01E01.2160p.mkv'), (None, None), bad_dir)
            self.assertIsNone(
                self.p._parse_season_pack_media_file(f'{bad_dir}/Knot.S01E01.2160p.mkv', ('tv', 494, '2160p', 'SDR', '', 1)),
                bad_dir,
            )

    def test_p1_4_r13_hdr10_bit_dvhdr10_bit_dvh26510bit_and_webdldv_protected(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')

        # Movie upgrade auto-delete protection
        cases = (
            ('Alpha.2024.2160p.HDR10-bit', 'HDR'),
            ('Alpha.2024.2160p.DVHDR10-bit', 'DV'),
            ('Alpha.2024.2160p.DVH.26510bit', 'DV'),
            ('Alpha.2024.2160p.WEB-DLDV', 'DV'),
            ('Alpha.2024.2160p.DVH.26510-bit', 'DV'),
        )
        for j, (mname, expected_eff) in enumerate(cases):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = True
            self.p._dedupe_movie_by_resolution = True
            tmdb_m = 470 + j
            self.library_file(f'Alpha13.{j}.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=tmdb_m,
                              download_hash=f'alpha_r13_sdr_{j}', date=cur_date)
            (self.library / f'Alpha13.{j}.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tm = self.auto(f'alpha_r13_{j}', name=mname, kind='movie', tmdb=tmdb_m,
                           state='stoppedDL', progress=0.0)
            tm.added_on = int(now - 3600)
            self.files[tm.hash] = [self.file(f'{mname}.mkv', index=0, priority=1, progress=0.0, size=2000)]
            self.qbc.torrents_delete.reset_mock()
            self.prepare()
            self.assertEqual(self.p._content_keys.get(tm.hash), {('movie', tmdb_m, '2160p', expected_eff, '')}, mname)
            self.assertTrue(self.p._content_start_allowed(self.downloader, tm, self.clock.now + 5), mname)
            self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
            self.prepare()
            self.qbc.torrents_delete.assert_not_called()

        # Season pack E02 protection in 1080p SDR pack
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.r13.1080p.mkv', type='tv', tmdbid=495,
                          seasons='S01', episodes='E02', download_hash='other_r13_pk', date=cur_date)
        (self.library / 'PxShow.S01E02.r13.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShow.S01/PxShow.S01E02.1080p.HDR10-bit.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.WEB-DLDV.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.DVHDR10-bit.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.DVH.26510bit.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'r13_pk_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=495,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

        # Positive control: matching HDR/DV pack still parses cleanly with zero leftover digits
        self.assertEqual(
            self.p._parse_season_pack_media_file('PxShow.S01/PxShow.S01E01.2160p.HDR10-bit.mkv', ('tv', 495, '2160p', 'HDR', '', 1)),
            {('tv', 495, '2160p', 'HDR', '', 1, 1)},
        )
        for fname in (
            'PxShow.S01/PxShow.S01E01.2160p.DVHDR10-bit.mkv',
            'PxShow.S01/PxShow.S01E01.2160p.DVH.26510bit.mkv',
            'PxShow.S01/PxShow.S01E01.2160p.WEB-DLDV.mkv',
        ):
            self.assertEqual(
                self.p._parse_season_pack_media_file(fname, ('tv', 495, '2160p', 'DV', '', 1)),
                {('tv', 495, '2160p', 'DV', '', 1, 1)},
                fname,
            )

    def test_p1_5_r13_round2_d1_query_timeout_or_round_deadline_restores_last_wal(self):
        for mode in ('d1_timeout', 'slow_records_deadline'):
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(f'r13_p15_{mode}')
            self.rows.clear()

            # Round 1 (t+31s): valid -> clear_reads=1
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, mode,
            )

            # Round 2 (t+62s): _query_content_transfers timeout OR slow _get_transfer_records exceeding round_deadline
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            if mode == 'd1_timeout':
                with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                        patch.object(self.p, '_get_transfer_records', return_value=[]), \
                        patch.object(self.p, '_query_content_transfers', side_effect=TimeoutError('d1 timeout')):
                    self.p._recheck_upload_guard_paused(self.downloader, [t])
            else:
                def slow_records(*a, **kw):
                    self.clock.sleep(31)
                    return []
                with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                        patch.object(self.p, '_get_transfer_records', side_effect=slow_records):
                    self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, mode)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, mode)

            # Delayed write lands priority=0, advance 90,000s -> MUST NOT stale_skipped or threshold_paused!
            self.files[t.hash][0].priority = 0
            self.clock.sleep(90000)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_final.get('library_skipped_pending') or {}, mode)
            self.assertNotIn(0, entry_final.get('stale_skipped') or [], mode)
            self.assertTrue(entry_final.get('guard_paused'), mode)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), mode)

    def test_p1_6_r13_multi_file_conflict_blocks_confirmed_move_wal_consumption(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
        rf = self.root / 'r13_p16_multi_receipts.json'
        t = self.auto('r13_multi_conf', name='Envious.S03.2025.1080p.WEB-DL', kind='tv', tmdb=261615,
                      state='stoppedDL', progress=0.5)
        self.records[t.hash].seasons = 'S03'
        self.records[t.hash].episodes = ''
        t.added_on = int(now - 3600)
        self.files[t.hash] = [
            self.file('Envious.S03/Envious.S03E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
            self.file('Envious.S03/Envious.S03E02.1080p.mkv', index=1, priority=1, progress=0.5, size=2000),
            self.file('Envious.S03/Envious.S03E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
        ]
        self.p.data['file_upload_guard'] = {
            'qb': {
                t.hash: {
                    'added_on': t.added_on, 'initial_selected': [0, 1, 2],
                    'unresolved': [0, 1], 'unresolved_reasons': {'0': 'progress', '1': 'progress'},
                    'unresolved_since': {'0': now - 600, '1': now - 600},
                    'states': {'0': 'UNKNOWN', '1': 'UNKNOWN'},
                    'guard_paused': True, 'guard_pause_added_on': t.added_on, 'guard_paused_at': now - 600,
                    'library_skipped_pending': {
                        '0': {'name': 'Envious.S03/Envious.S03E01.1080p.mkv', 'size': 2000, 'ts': now, 'clear_reads': 0},
                        '1': {'name': 'Envious.S03/Envious.S03E02.1080p.mkv', 'size': 2000, 'ts': now, 'clear_reads': 0},
                    },
                }
            }
        }
        rf.write_text(json.dumps({'sampled_at': now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'

        # Round 1 (t+31s): both valid priority=1 -> clear_reads=1
        self.clock.sleep(31)
        rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({2}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])

        # Round 2 (t+62s): rename index 1, set index 0 priority=0 + valid CONFIRMED move receipt -> MUST preserve index 0 WAL!
        self.clock.sleep(31)
        orig_name_1 = self.files[t.hash][1].name
        self.files[t.hash][1].name = 'Envious.S03/Envious.S03E02.RENAMED.1080p.mkv'
        self.files[t.hash][0].priority = 0
        dest0 = self.library / 'Envious.S03E01.r13move.1080p.mkv'
        dest0.write_bytes(b'x' * 2000)
        src0 = f'{t.save_path}/Envious.S03/Envious.S03E01.1080p.mkv'
        move_rec = Obj(
            id=9901, src=src0, dest=str(dest0), status=True, mode='move',
            download_hash=t.hash, tmdbid=261615, type='电视剧', seasons='S03', episodes='E01',
            date=datetime.fromtimestamp(self.clock.now - 10).strftime('%Y-%m-%d %H:%M:%S'),
            src_fileitem={'path': src0, 'size': 2000},
            dest_fileitem={'path': str(dest0), 'size': 2000, 'account_id': '1'},
        )
        rf.write_text(json.dumps({
            'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
            'receipts': [{'account_id': '1', 'target_path': str(dest0), 'status': 'DONE',
                          'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                          'bytes_uploaded': 2000, 'uploaded_at': self.clock.now - 10, 'updated_at': self.clock.now - 10}],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({2}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[move_rec]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        entry_r2 = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertIn('0', entry_r2.get('library_skipped_pending') or {})
        self.assertIn('1', entry_r2.get('library_skipped_pending') or {})
        self.assertNotIn(0, entry_r2.get('skipped') or [])
        self.assertEqual((entry_r2.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0)

        # Restore index 1, rename index 0, remove receipt, advance 90,000s -> MUST NOT stale_skipped or threshold_paused!
        self.files[t.hash][1].name = orig_name_1
        self.files[t.hash][0].name = 'Envious.S03/Envious.S03E01.RENAMED.1080p.mkv'
        dest0.unlink(missing_ok=True)
        for _ in range(2):
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({2}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
        self.clock.sleep(90000)
        rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({2}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertIn('0', entry_final.get('library_skipped_pending') or {})
        self.assertNotIn(0, entry_final.get('stale_skipped') or [])
        self.assertTrue(entry_final.get('guard_paused'))
        self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or ())


class V11242CodexRound14ClosureTests(_TvMockMixin, GuardCase):
    """Codex 6.3 第 14 轮终审全部 5 项（3 P0 + 2 P1）闭环回归测试。"""

    _run_knot_replacement_r10 = V11242CodexRound10ClosureTests._run_knot_replacement_r10
    _setup_r10_wal_timeout_task = V11242CodexRound10ClosureTests._setup_r10_wal_timeout_task

    def test_p0_1_p0_2_p0_3_r14_decimal_fps_02_10bit_roman_no_vl_lii_and_platform_suffix(self):
        # Positive controls
        self.assertTrue(self.p._text_seasons_consistent('Knot.S01-4K60P/Knot.S01-2160p/Knot.S01-10bit/Six.2024/Book.of.Eli', {1}))
        self.assertFalse(self.p._dir_has_residual_episode('Book.of.Eli/Season 1'))

        bad_cands = (
            # P0 #1
            'Knot.S01-02.10bit/Knot.E01.2160p.mkv',
            'KnotS022160p23.976fps/Knot.E01.2160p.mkv',
            'Knot.Season022160p23.976fps/Knot.E01.2160p.mkv',
            'Knot.S01-024K60PHDR/Knot.E01.2160p.mkv',
            # P0 #2
            'Knot.E.No.V/Knot.E01.2160p.mkv',
            'Knot.E.No.L/Knot.E01.2160p.mkv',
            'Knot.ELII/Knot.E01.2160p.mkv',
            'KnotXXI季/Knot.E01.2160p.mkv',
            'KnotXXI集/Knot.E01.2160p.mkv',
            # P0 #3
            'Knot.2x02NF.WEB-DL/Knot.E01.2160p.mkv',
            'Knot.1x02AMZN.WEB-DL/Knot.E01.2160p.mkv',
            'Knot.02of12NF.WEB-DL/Knot.E01.2160p.mkv',
        )
        idx = 500
        for bp in bad_cands:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'{bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'{bp}')

    def test_p1_4_r14_dvhdr10_bit_hevc_hdr10bitdv_webdldvh265_and_unparsed_dv_protected(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')

        for j, (mname, expected_eff) in enumerate((
            ('Alpha.2024.2160p.DVHDR10-bitHEVC', 'DV'),
            ('Alpha.2024.2160p.HDR10bitDV', 'DV'),
            ('Alpha.2024.2160p.WEB-DLDVH.265', 'DV'),
        )):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = True
            self.p._dedupe_movie_by_resolution = True
            tmdb_m = 460 + j
            self.library_file(f'Alpha14.{j}.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=tmdb_m,
                              download_hash=f'alpha_r14_sdr_{j}', date=cur_date)
            (self.library / f'Alpha14.{j}.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tm = self.auto(f'alpha_r14_{j}', name=mname, kind='movie', tmdb=tmdb_m,
                           state='stoppedDL', progress=0.0)
            tm.added_on = int(now - 3600)
            self.files[tm.hash] = [self.file(f'{mname}.mkv', index=0, priority=1, progress=0.0, size=2000)]
            self.qbc.torrents_delete.reset_mock()
            self.prepare()
            self.assertEqual(self.p._content_keys.get(tm.hash), {('movie', tmdb_m, '2160p', expected_eff, '')}, mname)
            self.assertTrue(self.p._content_start_allowed(self.downloader, tm, self.clock.now + 5), mname)
            self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
            self.prepare()
            self.qbc.torrents_delete.assert_not_called()

        # Unparsed HDR/DV cue safety net (e.g. DVCustomTag): NEVER downgraded to SDR, NEVER auto-deleted
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.p._enable_library_dup_auto_delete = True
        self.p._dedupe_movie_by_resolution = True
        self.library_file('Alpha14.amb.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=469,
                          download_hash='alpha_r14_amb_sdr', date=cur_date)
        (self.library / 'Alpha14.amb.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
        tm_amb = self.auto('alpha_r14_amb', name='Alpha.2024.2160p.DVCustomTag.WEB-DL', kind='movie', tmdb=469,
                           state='stoppedDL', progress=0.0)
        tm_amb.added_on = int(now - 3600)
        self.files[tm_amb.hash] = [self.file('Alpha.2024.2160p.DVCustomTag.WEB-DL.mkv', index=0, priority=1, progress=0.0, size=2000)]
        self.qbc.torrents_delete.reset_mock()
        self.prepare()
        self.assertFalse(self.p._content_keys.get(tm_amb.hash))
        self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
        self.prepare()
        self.qbc.torrents_delete.assert_not_called()

        # Season pack E02 protection in 1080p SDR pack
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.r14.1080p.mkv', type='tv', tmdbid=496,
                          seasons='S01', episodes='E02', download_hash='other_r14_pk', date=cur_date)
        (self.library / 'PxShow.S01E02.r14.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShow.S01/PxShow.S01E02.1080p.DVHDR10-bitHEVC.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.HDR10bitDV.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.WEB-DLDVH.265.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.DVCustomTag.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'r14_pk_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=496,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

        # Positive control: matching DV pack parses all three cleanly
        for fname in (
            'PxShow.S01/PxShow.S01E01.2160p.DVHDR10-bitHEVC.mkv',
            'PxShow.S01/PxShow.S01E01.2160p.HDR10bitDV.mkv',
            'PxShow.S01/PxShow.S01E01.2160p.WEB-DLDVH.265.mkv',
        ):
            self.assertEqual(
                self.p._parse_season_pack_media_file(fname, ('tv', 496, '2160p', 'DV', '', 1)),
                {('tv', 496, '2160p', 'DV', '', 1, 1)},
                fname,
            )

    def test_p1_5_r14_cross_hash_d1_probe_timeout_restores_wal_and_blocks_24h_stale_skip(self):
        import os
        for probe_kind in ('isfile', 'getsize'):
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(f'r14_p15_{probe_kind}')
            saved_rows = list(self.rows)
            dest_p = self.library / f'Envious.S03E01.r14_p15_{probe_kind}.1080p.mkv'

            # Round 1 (t+31s): empty rows, valid priority=1 -> clear_reads=1
            self.rows.clear()
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, probe_kind,
            )

            # Round 2 (t+62s): restore cross-hash library row, fresh empty receipts, slow isfile/getsize throwing TimeoutError!
            self.rows.extend(saved_rows)
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            orig_isfile = os.path.isfile
            orig_getsize = os.path.getsize

            def slow_isfile(path):
                if str(path) == str(dest_p):
                    self.clock.sleep(1.01)
                    raise TimeoutError('fuse isfile timeout')
                return orig_isfile(path)

            def slow_getsize(path):
                if str(path) == str(dest_p):
                    self.clock.sleep(1.01)
                    raise TimeoutError('fuse getsize timeout')
                return orig_getsize(path)

            patch_target = 'os.path.isfile' if probe_kind == 'isfile' else 'os.path.getsize'
            patch_fn = slow_isfile if probe_kind == 'isfile' else slow_getsize
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]), \
                    patch(patch_target, side_effect=patch_fn):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, probe_kind)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, probe_kind)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), probe_kind)

            # Delayed write lands as priority=0, clear rows, advance 90,000s -> MUST NOT stale_skipped or threshold_paused!
            self.files[t.hash][0].priority = 0
            self.rows.clear()
            self.clock.sleep(90000)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_final.get('library_skipped_pending') or {}, probe_kind)
            self.assertNotIn(0, entry_final.get('stale_skipped') or [], probe_kind)
            self.assertTrue(entry_final.get('guard_paused'), probe_kind)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), probe_kind)


class V11242CodexRound15ClosureTests(_TvMockMixin, GuardCase):
    """第 15 轮独立对抗终审全部 6 项（1 P0 + 5 P1）闭环回归测试。"""

    _run_knot_replacement_r10 = V11242CodexRound10ClosureTests._run_knot_replacement_r10
    _setup_r10_wal_timeout_task = V11242CodexRound10ClosureTests._setup_r10_wal_timeout_task

    def test_p0_1_r15_glued_pixel_dims_roman_no_v_l_and_lang_suffixes_never_delete_old(self):
        # Positive controls
        self.assertTrue(self.p._text_seasons_consistent(
            'Knot.S01-3840x2160/Knot.S013840x2160/Knot.S01-1280x720/Knot.S01-1440p', {1},
        ))
        self.assertTrue(self.p._text_seasons_consistent('/tmp/tmpks04xyz/tmp1s02hdq/Show.S01E01.mkv', {1}))
        self.assertFalse(self.p._dir_has_residual_episode('MOVIE.E.L.F/THE.V.I.P/Season 1'))

        bad_paths = (
            'KnotS023840x2160/Knot.E01.2160p.mkv',
            'Knot.Season023840x2160/Knot.E01.2160p.mkv',
            'Knot.S01-023840x2160/Knot.E01.2160p.mkv',
            'KnotS021280x720/Knot.E01.2160p.mkv',
            'KnotS021440p/Knot.E01.2160p.mkv',
            'KnotS.No.V/Knot.E01.2160p.mkv',
            'KnotS.No.L/Knot.E01.2160p.mkv',
            'KNOTS.No.V/Knot.E01.2160p.mkv',
            'KnotE.No.L/Knot.E01.2160p.mkv',
            'KnotE.L/Knot.E01.2160p.mkv',
            'Knot.2x02CHS/Knot.E01.2160p.mkv',
            'Knot.1x02CHS/Knot.E01.2160p.mkv',
            'Knot.02of12CHS/Knot.E01.2160p.mkv',
            'Knot.02of12SC/Knot.E01.2160p.mkv',
        )
        idx = 700
        for bp in bad_paths:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'cand {bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {bp}')
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r10(
                bp, 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {bp}')

    def test_p1_1_p1_2_r15_unparsed_hdr_hlg_edr_av1_10bit_dv_and_360p_540p_protected(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')

        # Positive controls: real words & HDRIP/DVDRip remain SDR cleanly
        for title in (
            'Adventure.2024.2160p.WEB-DL',
            'ADVENTURE.2024.2160p.WEB-DL',
            'Edric.2024.2160p.WEB-DL',
            'Show.2024.2160p.HDRIP.WEB-DL',
            'Show.2024.2160p.DVDRip.WEB-DL',
        ):
            keys = self.p._content_version_keys({'tmdbid': 450, 'type': '电影'}, title, allow_metainfo=False)
            self.assertEqual(keys, {('movie', 450, '2160p', 'SDR', '')}, title)

        # AV110-bitDV parses cleanly as DV and is allowed against SDR library without auto-delete
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.p._enable_library_dup_auto_delete = True
        self.p._dedupe_movie_by_resolution = True
        self.library_file('Alpha15.av1.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=451,
                          download_hash='alpha_r15_sdr', date=cur_date)
        (self.library / 'Alpha15.av1.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
        tm_av1 = self.auto('alpha_r15_av1', name='Alpha.2024.2160p.AV110-bitDV.WEB-DL', kind='movie', tmdb=451,
                           state='stoppedDL', progress=0.0)
        tm_av1.added_on = int(now - 3600)
        self.files[tm_av1.hash] = [self.file('Alpha.2024.2160p.AV110-bitDV.WEB-DL.mkv', index=0, priority=1, progress=0.0, size=2000)]
        self.qbc.torrents_delete.reset_mock()
        self.prepare()
        self.assertEqual(self.p._content_keys.get(tm_av1.hash), {('movie', 451, '2160p', 'DV', '')})
        self.assertTrue(self.p._content_start_allowed(self.downloader, tm_av1, self.clock.now + 5))
        self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
        self.prepare()
        self.qbc.torrents_delete.assert_not_called()

        # Ambiguous HLG/EDR/suffix-glued DV/HDR NEVER downgrade to SDR or auto-delete
        for j, mname in enumerate((
            'Alpha.2024.2160p.HLG10.H.265',
            'Alpha.2024.2160p.HLGP.H.265',
            'Alpha.2024.2160p.EDR10.H.265',
            'Alpha.2024.2160p.IMAXDV.WEB-DL',
            'Alpha.2024.2160p.HybridHDR.WEB-DL',
            'Alpha.2024.2160p.NFDV.WEB-DL',
        )):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = True
            self.p._dedupe_movie_by_resolution = True
            tmdb_m = 452 + j
            self.library_file(f'Alpha15.{j}.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=tmdb_m,
                              download_hash=f'alpha_r15_amb_sdr_{j}', date=cur_date)
            (self.library / f'Alpha15.{j}.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tm = self.auto(f'alpha_r15_amb_{j}', name=mname, kind='movie', tmdb=tmdb_m,
                           state='stoppedDL', progress=0.0)
            tm.added_on = int(now - 3600)
            self.files[tm.hash] = [self.file(f'{mname}.mkv', index=0, priority=1, progress=0.0, size=2000)]
            self.qbc.torrents_delete.reset_mock()
            self.prepare()
            self.assertFalse(self.p._content_keys.get(tm.hash), mname)
            self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
            self.prepare()
            self.qbc.torrents_delete.assert_not_called()

        # P1-2 + P1-1 season pack E02 protection in 1080p SDR pack (360p/540p/240p/1440p/2P/HLG10/IMAXDV/AV110-bitDV)
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.r15.1080p.mkv', type='tv', tmdbid=497,
                          seasons='S01', episodes='E02', download_hash='other_r15_pk', date=cur_date)
        (self.library / 'PxShow.S01E02.r15.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShow.S01/PxShow.S01E02.360p.mkv',
            'PxShow.S01/PxShow.S01E02.540p.mkv',
            'PxShow.S01/PxShow.S01E02.240p.mkv',
            'PxShow.S01/PxShow.S01E02.1440p.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.2P.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.HLG10.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.EDR10.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.AV110-bitDV.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.IMAXDV.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.HybridHDR.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.NFDV.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'r15_pk_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=497,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

        # Positive control: standard 60p framerate + AV110-bitDV inside 2160p DV pack parses cleanly
        self.assertEqual(
            self.p._parse_season_pack_media_file(
                'PxShow.S01/PxShow.S01E01.2160p.60p.AV110-bitDV.WEB-DL.mkv',
                ('tv', 497, '2160p', 'DV', '', 1),
            ),
            {('tv', 497, '2160p', 'DV', '', 1, 1)},
        )

    def test_p1_3_r15_stale_corrupt_failed_or_running_receipts_keep_wal_and_block_24h_stale_skip(self):
        for mode in ('stale', 'corrupt', 'cross_failed', 'cross_running', 'own_stale'):
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(f'r15_p13_{mode}')
            saved_rows = list(self.rows)
            dest_p = self.library / f'Envious.S03E01.r15_p13_{mode}.1080p.mkv'

            # Round 1 (t+31s): empty rows, valid priority=1 -> clear_reads=1
            self.rows.clear()
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, mode,
            )

            # Round 2 (t+62s): restore rows & write stale / corrupt / FAILED / RUNNING receipts
            self.clock.sleep(31)
            cur_date = datetime.fromtimestamp(self.clock.now - 120).strftime('%Y-%m-%d %H:%M:%S')
            if mode == 'own_stale':
                own_dest = self.library / f'Envious.S03E01.r15_own_{mode}.1080p.mkv'
                own_dest.write_bytes(b'x' * 2000)
                self.library_file(
                    own_dest.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                    download_hash=t.hash, date=cur_date,
                    src=f'/media/downloads/Envious.S03/Envious.S03E01.1080p.mkv',
                )
                rf.write_text(json.dumps({
                    'sampled_at': self.clock.now - 95, 'complete': True, 'account_id': '1', 'receipts': [],
                }), encoding='utf-8')
            else:
                self.rows.extend(saved_rows)
                if mode == 'stale':
                    rf.write_text(json.dumps({
                        'sampled_at': self.clock.now - 95, 'complete': True, 'account_id': '1', 'receipts': [],
                    }), encoding='utf-8')
                elif mode == 'corrupt':
                    rf.write_text('{corrupt json', encoding='utf-8')
                elif mode == 'cross_failed':
                    rf.write_text(json.dumps({
                        'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                        'receipts': [{
                            'account_id': '1', 'target_path': str(dest_p),
                            'status': 'FAILED', 'task_status': 'FAILED', 'phase': 'FAILED',
                            'size': 2000, 'bytes_uploaded': 0, 'updated_at': self.clock.now - 5,
                        }],
                    }), encoding='utf-8')
                elif mode == 'cross_running':
                    rf.write_text(json.dumps({
                        'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                        'receipts': [{
                            'account_id': '1', 'target_path': str(dest_p),
                            'status': 'RUNNING', 'task_status': 'RUNNING', 'phase': 'UPLOADING',
                            'size': 2000, 'bytes_uploaded': 500, 'updated_at': self.clock.now - 5,
                        }],
                    }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, mode)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, mode)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), mode)

            # Delayed write lands as priority=0, clear rows, advance 90,000s -> MUST NOT stale_skipped or threshold_paused!
            self.files[t.hash][0].priority = 0
            self.rows.clear()
            self.clock.sleep(90000)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_final.get('library_skipped_pending') or {}, mode)
            self.assertNotIn(0, entry_final.get('stale_skipped') or [], mode)
            self.assertTrue(entry_final.get('guard_paused'), mode)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), mode)

    def test_p1_4_r15_alias_dest_probe_timeout_keeps_wal_and_returns_uncertain(self):
        import os
        for probe_kind in ('isfile', 'getsize'):
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            now = self.clock.now
            cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')
            rf = self.root / f'r15_p14_{probe_kind}_receipts.json'
            t = self.auto(f'r15_p14_{probe_kind}', name='AliasPack.S02.2024.1080p.WEB-DL',
                          kind='tv', tmdb=259401, state='stoppedDL', progress=0.5)
            self.records[t.hash].seasons = 'S02'
            self.records[t.hash].episodes = ''
            t.added_on = int(now - 3600)
            self.files[t.hash] = [
                self.file('AliasPack.S02/AliasPack.S02E01.1080p.mkv', index=0, priority=1, progress=0.5, size=2000),
                self.file('AliasPack.S02/AliasPack.S02E02.1080p.mkv', index=1, priority=1, progress=1.0, size=2000),
            ]
            # Seed WAL clear_reads=1 for file 0
            self.p.data['file_upload_guard'] = {
                'qb': {
                    t.hash: {
                        'added_on': t.added_on,
                        'guard_paused': True,
                        'guard_pause_added_on': t.added_on,
                        'guard_paused_at': now - 60,
                        'unresolved': [0],
                        'unresolved_reasons': {'0': 'progress'},
                        'unresolved_since': {'0': now - 60},
                        'states': {'0': 'UNKNOWN'},
                        'library_skipped_pending': {
                            '0': {'name': self.files[t.hash][0].name, 'size': 2000, 'ts': now - 60, 'clear_reads': 1},
                        },
                        'skipped': [],
                        'library_skipped': {},
                        'stale_skipped': [],
                        'legacy_unmigrated': [],
                    },
                },
            }
            # Own-session alias S02E02 -> S01E02 (ev_dest) + cross-hash S01E01 (lib_dest)
            ev_dest = self.library / f'AliasPack.S01E02.r15_{probe_kind}.1080p.mkv'
            lib_dest = self.library / f'AliasPack.S01E01.r15_{probe_kind}.1080p.mkv'
            ev_dest.write_bytes(b'x' * 2000)
            lib_dest.write_bytes(b'y' * 2000)
            self.library_file(
                ev_dest.name, type='tv', tmdbid=259401, seasons='S01', episodes='E02',
                download_hash=t.hash, date=cur_date,
                src='/media/downloads/AliasPack.S02/AliasPack.S02E02.1080p.mkv',
            )
            self.library_file(
                lib_dest.name, type='tv', tmdbid=259401, seasons='S01', episodes='E01',
                download_hash=f'other_alias_{probe_kind}', date=cur_date,
            )
            rf.write_text(json.dumps({
                'sampled_at': now, 'complete': True, 'account_id': '1',
                'receipts': [
                    {'account_id': '1', 'target_path': str(ev_dest), 'status': 'DONE',
                     'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                     'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300},
                    {'account_id': '1', 'target_path': str(lib_dest), 'status': 'DONE',
                     'task_status': 'SUCCEEDED', 'phase': 'COMPLETED', 'size': 2000,
                     'bytes_uploaded': 2000, 'uploaded_at': now - 300, 'updated_at': now - 300},
                ],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0

            orig_isfile = os.path.isfile
            orig_getsize = os.path.getsize

            def slow_ev_isfile(path):
                if str(path) == str(ev_dest):
                    self.clock.sleep(1.01)
                    raise TimeoutError('alias ev_dest isfile timeout')
                return orig_isfile(path)

            def slow_ev_getsize(path):
                if str(path) == str(ev_dest):
                    self.clock.sleep(1.01)
                    raise TimeoutError('alias ev_dest getsize timeout')
                return orig_getsize(path)

            patch_target = 'os.path.isfile' if probe_kind == 'isfile' else 'os.path.getsize'
            patch_fn = slow_ev_isfile if probe_kind == 'isfile' else slow_ev_getsize
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]), \
                    patch(patch_target, side_effect=patch_fn):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
                # Also verify _content_library_hit returns None (uncertain) instead of False on alias probe timeout
                bundle = (getattr(self.p, '_guard_extra_targets', None) or {}).get(259401)
                self.assertIsNotNone(bundle, probe_kind)
                hit = self.p._content_library_hit(
                    t, bundle[0], self.clock.now + 5.0, fresh=True,
                    keys={('tv', 259401, '1080p', 'SDR', '', 2, 1)},
                    imported_seasons=bundle[2],
                )
            self.assertIsNone(hit, probe_kind)
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, probe_kind)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, probe_kind)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), probe_kind)

            # Delayed write lands as priority=0 + 90,000s -> MUST NOT stale_skipped or threshold_paused!
            self.files[t.hash][0].priority = 0
            self.rows.clear()
            self.clock.sleep(90000)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_final.get('library_skipped_pending') or {}, probe_kind)
            self.assertNotIn(0, entry_final.get('stale_skipped') or [], probe_kind)
            self.assertTrue(entry_final.get('guard_paused'), probe_kind)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), probe_kind)

    def test_p1_5_r15_cache_mp_sources_crossing_round_deadline_blocks_stale_skipped_unblock(self):
        now = self.clock.now
        rf = self.root / 'r15_p15_receipts.json'
        t = self.auto('r15_p15_dl', name='DeadlinePack.S01.2024.1080p.WEB-DL',
                      kind='tv', tmdb=259501, state='stoppedDL', progress=0.5)
        self.records[t.hash].seasons = 'S01'
        self.records[t.hash].episodes = ''
        t.added_on = int(now - 3600)
        self.files[t.hash] = [
            self.file('DeadlinePack.S01/DeadlinePack.S01E01.1080p.mkv', index=0, priority=0, progress=0.0, size=2000),
            self.file('DeadlinePack.S01/DeadlinePack.S01E02.1080p.mkv', index=1, priority=1, progress=1.0, size=2000),
        ]
        self.p.data['file_upload_guard'] = {
            'qb': {
                t.hash: {
                    'added_on': t.added_on,
                    'guard_paused': True,
                    'guard_pause_added_on': t.added_on,
                    'guard_paused_at': now - 90000,
                    'unresolved': [0],
                    'unresolved_reasons': {'0': 'skipped'},
                    'unresolved_since': {'0': now - 90000},
                    'states': {'0': 'UNKNOWN'},
                    'stale_skipped': [0],
                    'skipped': [],
                    'library_skipped': {},
                    'library_skipped_pending': {},
                    'legacy_unmigrated': [],
                },
            },
        }
        rf.write_text(json.dumps({'sampled_at': now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._content_targets_ids = {259501}
        self.p._content_targets = {}
        self.p._content_target_ts = {}
        # Pre-seed own-session TRANSFER_FAILED evidence in _content_own_evidence (would be missed if round_dl crossed silently)
        self.p._content_own_evidence = {
            (t.hash.lower(), 259501): {
                ('/mnt/media/DeadlinePack.S01E01.mkv', now - 100, (now - 100, 1), False, 2000,
                 '/media/downloads/DeadlinePack.S01/DeadlinePack.S01E01.1080p.mkv',
                 'DeadlinePack.S01E01.1080p.mkv', 1, 1, (1, 1), False, False),
            },
        }
        self.p._round_deadline = self.clock.now + 1.5
        orig_cache_mp = self.p._cache_mp_sources

        def slow_cache_mp(torrents, deadline=None):
            res = orig_cache_mp(torrents, deadline=deadline)
            self.clock.sleep(1.6)
            return res

        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]), \
                patch.object(self.p, '_cache_mp_sources', side_effect=slow_cache_mp):
            blocked = self.p._upload_blocked(self.downloader, t, refresh=True)
        self.assertTrue(blocked)
        self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set())
        entry = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertIn(0, entry.get('unresolved') or [])
        self.assertIn(0, entry.get('stale_skipped') or [])
