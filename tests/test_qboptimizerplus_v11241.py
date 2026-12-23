"""v1.12.41 换种单季重核 + 上传保护跨源/阈值复核 + 季号别名 + EP01/平滑正缓存 + 电影同分辨率防重离线回归。"""

import json
import math
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_qboptimizerplus_v1121 import Obj, ROOT
from test_qboptimizerplus_v11236 import GuardCase


class V11241ManifestAndConfigTests(GuardCase):
    def test_manifest_v11241_constants_and_form_switch(self):
        manifest = json.loads((ROOT / 'package.v2.json').read_text())
        plugin = manifest['QbOptimizerPlus']
        self.assertTrue(tuple(map(int, self.p.plugin_version.split('.'))) >= (1, 12, 41))
        self.assertEqual(plugin['version'], self.p.plugin_version)
        self.assertIn('v1.12.41', plugin['history'])
        self.assertEqual(self.p.REPLACEMENT_BLOCKED_RECHECK_SECONDS, 6 * 3600)
        self.assertEqual(self.p.DEST_EXISTS_POSITIVE_STAGGER_MAX, 100)
        self.assertEqual(self.p.DEST_EXISTS_POSITIVE_HARD_TTL, 4800.0)
        self.assertIs(self.p.SPOOL_DEFAULTS['dedupe_movie_by_resolution'], False)
        self.assertIs(self.p._dedupe_movie_by_resolution, False)

        form_json = json.dumps(self.p.get_form()[0], ensure_ascii=False)
        self.assertIn('dedupe_movie_by_resolution', form_json)


class ReplacementSeasonMismatchRecheckTests(GuardCase):
    def _mock_tv_modules(self, title='Find Me in Your Memory', year='2020', tmdb=99477):
        import re
        from app.schemas.types import MediaType as RealMediaType

        class FakeMeta:
            def __init__(self, text):
                self.title = title
                self.cn_name = title
                self.en_name = title
                self.year = year
                s_nums = [int(x) for x in re.findall(r'(?i)(?<![a-z0-9])S0*(\d{1,2})(?![0-9])', text)]
                e_nums = [int(x) for x in re.findall(r'(?i)(?<![a-z0-9])EP?0*(\d{1,3})(?![0-9])', text)]
                self.season_list = sorted(set(s_nums))
                self.episode_list = sorted(set(e_nums))

        fake_media = Obj(type=RealMediaType.TV, tmdb_id=tmdb, title=title, en_title=title,
                         year=year, names=[title], original_title=title)

        class FakeMediaChain:
            def recognize_by_meta(self, metainfo=None):
                return fake_media

        return RealMediaType, FakeMeta, FakeMediaChain, fake_media

    def test_replacement_ready_detail_allows_single_season_missing_sxx_and_rejects_wrong_or_multi(self):
        FakeMediaType, FakeMeta, FakeMediaChain, fake_media = self._mock_tv_modules()
        old = Obj(hash='old_h', name='Find.Me.in.Your.Memory.S01.2020.1080p', state='stoppedDL',
                  added_on=1700000000, progress=0.05, save_path='/downloads')
        new = Obj(hash='new_h',
                  name='[那个男人的记忆法].Find.Me.in.Your.Memory.2020.Complete.KKTV.WEB-DL.1080p.H264.AAC-CMCTV',
                  state='stoppedDL', added_on=1700000100, progress=0.0, save_path='/downloads')
        new_files = [
            self.file(f'{new.name}/Find.Me.in.Your.Memory.2020.Ep{ep:02d}.KKTV.1080p.mkv',
                      index=ep - 1, priority=1, size=1000)
            for ep in range(1, 5)
        ]
        self.files['new_h'] = new_files
        self.files['old_h'] = [
            self.file(f'old/Find.Me.in.Your.Memory.S01E{ep:02d}.2020.1080p.mkv',
                      index=ep - 1, priority=1, size=1000)
            for ep in range(1, 5)
        ]
        self.p._paths_known = True
        entry = {
            'old_media_type': FakeMediaType.TV,
            'old_title': 'Find Me in Your Memory',
            'old_year': '2020',
            'old_tmdb_id': 99477,
            'candidate_tmdbid': 99477,
            'old_save_path': '/downloads',
            'old_tops': ['old'],
            'seasons': [1],
            'episode_pairs': [[1, ep] for ep in range(1, 5)],
            'submitted_at': 1700000050,
        }
        self.p._evidence_cache['old_h'] = {'blocked': False, 'moved': set(), 'media': {0, 1, 2, 3}}

        with patch.dict(self.p._replacement_ready_detail.__globals__, {
            'MediaChain': FakeMediaChain,
            'MetaInfo': FakeMeta,
        }), patch.object(self.p, '_original_identity', return_value=fake_media), \
                patch.object(self.p, '_same_media', return_value=True), \
                patch.object(self.p, '_remaining_episodes', return_value=(False, {(1, ep) for ep in range(1, 5)})):
            # Case 1: Single season {1}, candidate missing Sxx -> passes file-level verification
            ok, reason = self.p._replacement_ready_detail(self.downloader, old, new, new_files, entry)
            self.assertTrue(ok, f'expected ok, got reason={reason}')
            self.assertEqual(reason, '')

            # Case 2: Multi-season {1, 2}, candidate missing Sxx -> MUST still reject season_mismatch
            multi_entry = dict(entry, seasons=[1, 2])
            ok_m, reason_m = self.p._replacement_ready_detail(self.downloader, old, new, new_files, multi_entry)
            self.assertFalse(ok_m)
            self.assertEqual(reason_m, 'season_mismatch')

            # Case 3: Explicit wrong season S02 vs {1} -> MUST still reject season_mismatch
            wrong_new = Obj(hash='new_h', name='Find.Me.in.Your.Memory.S02.2020.1080p',
                            state='stoppedDL', added_on=1700000100, progress=0.0, save_path='/downloads')
            ok_w, reason_w = self.p._replacement_ready_detail(self.downloader, old, wrong_new, new_files, entry)
            self.assertFalse(ok_w)
            self.assertEqual(reason_w, 'season_mismatch')

            # Case 4: Candidate missing Sxx, but one file explicitly has S02E01 -> MUST reject
            bad_files = [
                self.file(f'{new.name}/Find.Me.in.Your.Memory.S02E01.2020.1080p.mkv',
                          index=0, priority=1, size=1000)
            ]
            self.files['new_h'] = bad_files
            self.p._files_cache.pop('new_h', None)
            ok_f, reason_f = self.p._replacement_ready_detail(self.downloader, old, new, bad_files, entry)
            self.assertFalse(ok_f)

            # Case 5 (P1-2): Candidate missing Sxx, file stem has Ep01, but parent dir says Season 2 or 第二季 -> MUST reject!
            for bad_dir in ('Season 2', '第二季'):
                dir_files = [
                    self.file(f'{bad_dir}/Find.Me.in.Your.Memory.2020.Ep01.1080p.mkv',
                              index=0, priority=1, size=1000)
                ]
                ok_d, reason_d = self.p._replacement_ready_detail(self.downloader, old, new, dir_files, entry)
                self.assertFalse(ok_d, f'dir {bad_dir} should be rejected')
                self.assertEqual(reason_d, 'season_mismatch')

    def test_recheck_replacement_blocked_unlocks_and_respects_guards_and_throttle(self):
        FakeMediaType, FakeMeta, FakeMediaChain, fake_media = self._mock_tv_modules()
        old = Obj(hash='old_h', name='Find.Me.in.Your.Memory.2020.1080p', state='stoppedDL',
                  added_on=1700000000, progress=0.05)
        task = Obj(hash='243b92a8',
                   name='[那个男人的记忆法].Find.Me.in.Your.Memory.2020.Complete.KKTV.WEB-DL.1080p.H264.AAC-CMCTV',
                   state='stoppedDL', added_on=1797687654, progress=0.832)
        self.files['243b92a8'] = [
            self.file(f'{task.name}/Find.Me.in.Your.Memory.2020.Ep{ep:02d}.KKTV.1080p.mkv',
                      index=ep - 1, priority=1, size=1000)
            for ep in range(1, 5)
        ]

        class FakeDhOper:
            def get_by_hashes(self, hashes):
                return {
                    'old_h': Obj(download_hash='old_h', seasons='S01', tmdbid=99477),
                    '243b92a8': Obj(download_hash='243b92a8', seasons='S01', tmdbid=99477),
                }

        self.files['old_h'] = [
            self.file(f'old/Find.Me.in.Your.Memory.S01E{ep:02d}.2020.1080p.mkv',
                      index=ep - 1, priority=1, size=1000)
            for ep in range(1, 5)
        ]
        self.p._evidence_cache['old_h'] = {'blocked': False, 'moved': set(), 'media': {0, 1, 2, 3}}

        # Even with _enable_library_dup_guard=False, direct DownloadHistoryOper lookup unlocks it!
        self.p._enable_library_dup_guard = False
        self.p.data['replacement_blocked'] = {
            'qb': {
                '243b92a8': {'reason': 'season_mismatch', 'added_on': 1797687654, 'old_hash': 'old_h'},
                'other_media': {'reason': 'media_mismatch', 'added_on': 1797687654, 'old_hash': 'old_h'},
            }
        }
        other_media = Obj(hash='other_media', name='Other.Show.2020', state='stoppedDL',
                          added_on=1797687654, progress=0.1)
        self.p._protected_hashes.add('243b92a8')

        with patch.dict('sys.modules', {
            'app.chain.media': SimpleNamespace(MediaChain=FakeMediaChain),
            'app.core.metainfo': SimpleNamespace(MetaInfo=FakeMeta),
            'app.schemas.types': SimpleNamespace(MediaType=FakeMediaType),
            'app.db.downloadhistory_oper': SimpleNamespace(DownloadHistoryOper=FakeDhOper),
        }), patch.object(self.p, '_original_identity', return_value=fake_media), \
                patch.object(self.p, '_same_media', return_value=True), \
                patch.object(self.p, '_remaining_episodes', return_value=(False, {(1, ep) for ep in range(1, 5)})):
            # Subcase A: old is actively downloading -> stays blocked and sets rechecked_at
            old.state = 'downloading'
            self.p._recheck_replacement_blocked(self.downloader, [old, task, other_media])
            self.assertIn('243b92a8', self.p.data['replacement_blocked']['qb'])
            self.assertIn('rechecked_at', self.p.data['replacement_blocked']['qb']['243b92a8'])
            self.assertIn('other_media', self.p.data['replacement_blocked']['qb'])

            # Subcase B: within 6h throttle -> skipped even after old pauses
            old.state = 'stoppedDL'
            self.clock.now += 3600
            self.p._recheck_replacement_blocked(self.downloader, [old, task, other_media])
            self.assertIn('243b92a8', self.p.data['replacement_blocked']['qb'])

            # Subcase C: after 6h -> rechecks, verifies Ep01..Ep04 against S01, unlocks 243b92a8, leaves media_mismatch
            self.clock.now += 6 * 3600
            self.p._recheck_replacement_blocked(self.downloader, [old, task, other_media])
            self.assertNotIn('243b92a8', self.p.data['replacement_blocked']['qb'])
            self.assertNotIn('243b92a8', self.p._protected_hashes)
            self.assertIn('other_media', self.p.data['replacement_blocked']['qb'])

    def test_recheck_replacement_blocked_p1_wrong_season_subdir_and_save_rollback(self):
        FakeMediaType, FakeMeta, FakeMediaChain, fake_media = self._mock_tv_modules()
        # P1-1: old is gone, task has explicit S02 -> MUST NOT self-certify and unlock!
        wrong_s02 = Obj(hash='wrong_s02', name='Find.Me.in.Your.Memory.S02.2020.1080p',
                        state='stoppedDL', added_on=1797687654, progress=0.1)
        self.files['wrong_s02'] = [
            self.file('Find.Me.in.Your.Memory.S02/Find.Me.in.Your.Memory.S02E01.2020.1080p.mkv',
                      index=0, priority=1, size=1000)
        ]
        # P1-2: missing Sxx in name, but Season 2 subdir -> MUST NOT unlock!
        bad_dir_task = Obj(hash='bad_dir', name='Find.Me.in.Your.Memory.2020.Complete.1080p',
                           state='stoppedDL', added_on=1797687654, progress=0.1)
        self.files['bad_dir'] = [
            self.file('Season 2/Find.Me.in.Your.Memory.2020.Ep01.1080p.mkv',
                      index=0, priority=1, size=1000)
        ]
        # P1-3: valid task, but save_data fails -> MUST rollback blocked & restore _protected_hashes without raising!
        good_task = Obj(hash='good_rb', name='Find.Me.in.Your.Memory.2020.Complete.1080p',
                        state='stoppedDL', added_on=1797687654, progress=0.1)
        self.files['good_rb'] = [
            self.file('Find.Me.in.Your.Memory.2020.Complete/Find.Me.in.Your.Memory.2020.Ep01.1080p.mkv',
                      index=0, priority=1, size=1000)
        ]

        class FakeDhOper:
            def get_by_hashes(self, hashes):
                return {
                    'gone_old': Obj(download_hash='gone_old', seasons='S01', episodes='E01', tmdbid=99477),
                    'wrong_s02': Obj(download_hash='wrong_s02', seasons='S02', tmdbid=99477),
                    'bad_dir': Obj(download_hash='bad_dir', seasons='S01', tmdbid=99477),
                    'good_rb': Obj(download_hash='good_rb', seasons='S01', tmdbid=99477),
                }

        self.p.data['replacement_blocked'] = {
            'qb': {
                'wrong_s02': {'reason': 'season_mismatch', 'added_on': 1797687654, 'old_hash': 'gone_old'},
                'bad_dir': {'reason': 'season_mismatch', 'added_on': 1797687654, 'old_hash': 'gone_old'},
            }
        }
        self.p._schedule_tables.clear()
        with patch.dict('sys.modules', {
            'app.chain.media': SimpleNamespace(MediaChain=FakeMediaChain),
            'app.core.metainfo': SimpleNamespace(MetaInfo=FakeMeta),
            'app.schemas.types': SimpleNamespace(MediaType=FakeMediaType),
            'app.db.downloadhistory_oper': SimpleNamespace(DownloadHistoryOper=FakeDhOper),
        }):
            self.p._recheck_replacement_blocked(self.downloader, [wrong_s02, bad_dir_task])
            self.assertIn('wrong_s02', self.p.data['replacement_blocked']['qb'])
            self.assertIn('bad_dir', self.p.data['replacement_blocked']['qb'])

            # Now test P1-3 save failure rollback
            self.p.data['replacement_blocked'] = {
                'qb': {'good_rb': {'reason': 'season_mismatch', 'added_on': 1797687654, 'old_hash': 'gone_old'}}
            }
            self.p._schedule_tables.clear()
            self.p._protected_hashes.add('good_rb')
            with patch.object(self.p, 'save_data', return_value=False):
                self.p._recheck_replacement_blocked(self.downloader, [good_task])
            self.assertIn('good_rb', self.p._schedule_entries('replacement_blocked'))
            self.assertIn('good_rb', self.p._protected_hashes)


class UploadGuardRecheckAndSourceTests(GuardCase):
    def _make_pack(self, key, *, username='QB种子优化Plus', guard_paused=False, in_tp=True,
                   unresolved=(0, 1, 2)):
        now = self.clock.now
        task = self.auto(
            key, name='Envious.S03.2025.Complete.1080p.Netflix.WEB-DL',
            kind='tv', tmdb=261615, state='stoppedDL', progress=0.418, username=username,
        )
        self.records[key].seasons = 'S03'
        self.records[key].episodes = ''
        self.files[key] = [
            self.file(f'Envious.S03/Envious.S03E{ep:02d}.1080p.mkv', index=ep - 1,
                      priority=1, progress=1.0 if (ep - 1) in unresolved else 0.0, size=2000)
            for ep in range(1, 6)
        ]
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        entry = {
            'added_on': task.added_on,
            'unresolved': list(unresolved),
            'unresolved_reasons': {str(i): 'progress' for i in unresolved},
            'unresolved_since': {str(i): now - 3600 for i in unresolved},
            'states': {str(i): 'UNKNOWN' for i in range(5)},
            'skipped': [],
        }
        if guard_paused:
            entry['guard_paused'] = True
            entry['guard_paused_at'] = now - 3600
            entry['guard_pause_added_on'] = task.added_on
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[key] = entry
        if in_tp:
            self.p._enable_download_threshold = True
            self.p.data.setdefault('threshold_paused', []).append(key)
            self.p.data.setdefault('threshold_paused_owners', {}).setdefault('qb', {})[key] = task.added_on
        return task

    def test_envious_threshold_paused_plugin_replacement_rechecks_and_skips_in_library(self):
        task = self._make_pack('bcbb5af1', username=self.p.plugin_name, guard_paused=False, in_tp=True)
        for ep in (1, 2, 3):
            self.library_file(f'Envious.S03E{ep:02d}.1080p.mkv', type='tv', tmdbid=261615,
                              seasons='S03', episodes=f'E{ep:02d}', download_hash='other_hash')
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [task])
        # Confirmed in-library episodes [0, 1, 2] are skipped, remaining [3, 4] stay selected, not protected
        self.assertEqual([f.priority for f in self.files['bcbb5af1']], [0, 0, 0, 1, 1])
        self.assertNotIn('bcbb5af1', self.p._protected_hashes)
        self.assertIn('bcbb5af1', self.p.data['threshold_paused'])
        # P0-1 regression: immediate subsequent _upload_blocked(refresh=True) in same round MUST stay unblocked!
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.assertFalse(self.p._upload_blocked(self.downloader, task, refresh=True))
        self.assertNotIn('bcbb5af1', self.p._protected_hashes)
        self.assertEqual(self.p.data['file_upload_guard']['qb']['bcbb5af1'].get('unresolved'), [])

    def test_manually_paused_unresolved_task_not_hijacked_or_mutated(self):
        task = self._make_pack('man_pause', username=self.p.plugin_name, guard_paused=False, in_tp=False)
        self.p._enable_download_threshold = True
        for ep in (1, 2, 3):
            self.library_file(f'Envious.S03E{ep:02d}.1080p.mkv', type='tv', tmdbid=261615,
                              seasons='S03', episodes=f'E{ep:02d}', download_hash='other_hash')
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [task])
        # Must NOT touch manually paused task (not guard_paused and not in threshold_paused)
        self.assertEqual([f.priority for f in self.files['man_pause']], [1, 1, 1, 1, 1])
        self.assertNotIn('man_pause', self.p.data.get('threshold_paused', []))

    def test_manual_wash_rejects_other_hash_but_confirms_own_current_session_transfer(self):
        # Case 1: manual_user + another hash in library -> MUST reject (protect manual wash)
        t1 = self._make_pack('wash_other', username='manual_user', guard_paused=True, in_tp=False, unresolved=(0,))
        self.library_file('Envious.S03E01.1080p.mkv', type='tv', tmdbid=261615,
                          seasons='S03', episodes='E01', download_hash='someone_else')
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t1])
        self.assertEqual(self.files['wash_other'][0].priority, 1)
        self.assertTrue(self.p.data['file_upload_guard']['qb']['wash_other'].get('guard_paused'))

        # Case 2: manual_user + OWN current-session transfer -> confirms!
        from datetime import datetime
        t2 = self._make_pack('wash_self', username='manual_user', guard_paused=True, in_tp=False, unresolved=(0,))
        cur_date = datetime.fromtimestamp(self.clock.now - 60).strftime('%Y-%m-%d %H:%M:%S')
        self.library_file('Envious.S03E01.wash.1080p.mkv', type='tv', tmdbid=261615,
                          seasons='S03', episodes='E01', download_hash='wash_self',
                          date=cur_date)
        t2.added_on = int(self.clock.now - 600)
        self.p.data['file_upload_guard']['qb']['wash_self']['added_on'] = t2.added_on
        self.p.data['file_upload_guard']['qb']['wash_self']['guard_pause_added_on'] = t2.added_on
        self.p._enable_download_threshold = False
        self.p._schedule_tables.clear()
        self.p._guard_extra_targets.clear()
        self.downloader.start_torrents.reset_mock()
        self.downloader.start_torrents.return_value = True
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t2])
            self.assertEqual(self.files['wash_self'][0].priority, 0)
            # P0-1 regression: wash_self MUST actually start, clear guard_paused, and stay unblocked!
            self.assertTrue(self.downloader.start_torrents.called)
            self.assertNotIn('wash_self', self.p._protected_hashes)
            self.assertNotIn('guard_paused', self.p.data['file_upload_guard']['qb']['wash_self'])
            self.assertFalse(self.p._upload_blocked(self.downloader, t2, refresh=True))

        # P1-4 regression: invalid added_on=0 MUST reject self_only confirmation
        t2.added_on = 0
        key_e01 = {('tv', 261615, '1080p', 'SDR', '', 3, 1)}
        self.assertFalse(self.p._guard_library_file_confirmed(
            t2, self.files['wash_self'][0], key_e01,
            {('tv', 261615, '1080p', 'SDR', '', 3, 1): [(str(self.library / 'Envious.S03E01.wash.1080p.mkv'), 'wash_self')]},
            {(str(self.library / 'Envious.S03E01.wash.1080p.mkv'), 'wash_self'): self.clock.now - 60},
            self.clock.now + 5, self_only=True))


class SeasonAliasLookupTests(GuardCase):
    def test_season_alias_hits_imported_s01_for_s02_pack_and_keeps_missing(self):
        task = self.auto(
            '16c0929d', name='Beyond.Time.S02.2160p.WEB-DL.H265.HDR',
            kind='tv', tmdb=244555, state='stoppedDL', progress=0.8,
        )
        self.records['16c0929d'].seasons = 'S02'
        self.records['16c0929d'].episodes = ''
        task.added_on = int(self.clock.now - 3600)
        self.files['16c0929d'] = [
            self.file(f'Beyond.Time.S02/Beyond.Time.S02E{ep:02d}.2160p.HDR.mkv',
                      index=ep - 1, priority=1, progress=0.0, size=2000)
            for ep in range(1, 5)
        ]
        self.qbc.torrents_file_priority.side_effect = self.apply_priority

        from datetime import datetime
        cur_date = datetime.fromtimestamp(self.clock.now - 600).strftime('%Y-%m-%d %H:%M:%S')
        # Current session imported S02E01 as S01E01 (zero offset); other torrents already imported S01E02 & S01E03; E04 missing
        self.library_file('Beyond.Time.S01E01.2160p.HDR.mkv', type='tv', tmdbid=244555,
                          seasons='S01', episodes='E01', download_hash='16c0929d', date=cur_date,
                          src='/media/downloads/Beyond.Time.S02/Beyond.Time.S02E01.2160p.HDR.mkv')
        (self.library / 'Beyond.Time.S01E01.2160p.HDR.mkv').write_bytes(b'x' * 2000)
        self.library_file('Beyond.Time.S01E02.2160p.HDR.mkv', type='tv', tmdbid=244555,
                          seasons='S01', episodes='E02', download_hash='other1', date=cur_date)
        self.library_file('Beyond.Time.S01E03.2160p.HDR.mkv', type='tv', tmdbid=244555,
                          seasons='S01', episodes='E03', download_hash='other2', date=cur_date)

        self.prepare()
        # Verify alias resolved S02 -> S01 and trimmed E02, E03 (E01 is own current-session transfer, E04 missing)
        self.assertTrue(self.p._trim_season_pack_dup_files(self.downloader, task, self.clock.now + 5))
        self.assertEqual([f.priority for f in self.files['16c0929d']], [1, 0, 0, 1])

        # Verify _guard_library_file_confirmed also resolves S02E01 via S01E01 alias!
        key_e01 = {('tv', 244555, '2160p', 'HDR', '', 2, 1)}
        self.assertTrue(self.p._guard_library_file_confirmed(
            task, self.files['16c0929d'][0], key_e01,
            self.p._content_targets, self.p._content_target_ts, self.clock.now + 5))

        # Verify quick warm snapshot round-trip preserves _content_imported_seasons
        self.p._save_quick_content_warm_cache('qb')
        self.p._content_targets_ids.clear()
        self.p._content_imported_seasons.clear()
        self.p._hydrate_quick_content_warm_cache('qb')
        self.assertIn(('16c0929d', 244555), self.p._content_imported_seasons)

    def test_season_alias_rejects_ambiguous_multi_season_and_pre_session_rows(self):
        task = self.auto('ambig', name='Show.S02.1080p', kind='tv', tmdb=244556,
                         state='stoppedDL', progress=0.0)
        task.added_on = int(self.clock.now - 3600)
        key = ('tv', 244556, '1080p', 'SDR', '', 2, 1)

        # Ambiguous: imported both S01 and S03 -> no alias
        self.p._content_imported_seasons = {
            ('ambig', 244556): {
                (2, 1, 1, 1, self.clock.now - 100, '/lib/s1.mkv'),
                (2, 3, 2, 2, self.clock.now - 50, '/lib/s3.mkv'),
            }
        }
        self.assertEqual(self.p._aliased_tv_keys(task, key), (key,))

        # Pre-session old row (ts < cutoff) -> no alias
        self.p._content_imported_seasons = {('ambig', 244556): {(2, 1, 1, 1, self.clock.now - 86400, '/lib/s1.mkv')}}
        self.assertEqual(self.p._aliased_tv_keys(task, key), (key,))

        # Unambiguous current-session single season S01 with zero offset -> aliases S02 to S01
        self.p._content_imported_seasons = {('ambig', 244556): {(2, 1, 1, 1, self.clock.now - 100, '/lib/s1.mkv')}}
        self.assertEqual(
            self.p._aliased_tv_keys(task, key),
            (key, ('tv', 244556, '1080p', 'SDR', '', 1, 1)),
        )

        # P1-4: added_on=0 invalid epoch MUST NOT match any alias
        task.added_on = 0
        self.assertEqual(self.p._aliased_tv_keys(task, key), (key,))
        self.assertEqual(self.p._aliased_tv_seasons(task, (244556, '1080p', 'SDR', 2)),
                         ((244556, '1080p', 'SDR', 2),))

    def test_p1_4_zombie_and_delete_verifiers_use_fresh_imported_seasons_not_stale(self):
        task = self.auto('z_alias', name='Beyond.Time.S02.2160p.HDR', kind='tv', tmdb=244557,
                         state='stoppedDL', progress=0.0)
        self.records['z_alias'].seasons = 'S02'
        self.records['z_alias'].episodes = ''
        task.added_on = int(self.clock.now - 3600)
        self.files['z_alias'] = [
            self.file('Beyond.Time.S02/Beyond.Time.S02E01.2160p.HDR.mkv', index=0, priority=0, progress=0.0, size=2000),
            self.file('Beyond.Time.S02/Beyond.Time.S02E02.2160p.HDR.mkv', index=1, priority=1, progress=0.0, size=2000),
        ]
        # Library has S01E01 ONLY from another hash (z_alias itself has NO S01 import in fresh DB!)
        self.library_file('Beyond.Time.S01E01.2160p.HDR.mkv', type='tv', tmdbid=244557,
                          seasons='S01', episodes='E01', download_hash='other_hash')
        # Pollute stale self._content_imported_seasons as if z_alias previously had S01 alias
        self.p._content_imported_seasons = {('z_alias', 244557): {(1, self.clock.now - 100)}}
        self.p.data.setdefault('content_pack_skipped_files', {}).setdefault('qb', {})['z_alias'] = {
            'added_on': task.added_on,
            'name': task.name,
            'paths': list(self.p._session_paths(task)),
            'files': {'0': {
                'name': 'Beyond.Time.S02/Beyond.Time.S02E01.2160p.HDR.mkv',
                'size': 2000,
                'orig_priority': 1,
                'reason': 'library_dup',
                'keys': [['tv', 244557, '2160p', 'HDR', '', 2, 1]],
            }},
        }
        # Fresh DB query has NO S01 import for z_alias -> _zombie_pack_skip_clear MUST return False!
        with patch.object(self.p, '_get_download_history', return_value=self.records['z_alias']):
            self.assertFalse(self.p._zombie_pack_skip_clear(
                task, self.files['z_alias'], verify_library=True, deadline=self.clock.now + 5))


class EpKeywordAndStaggerCacheTests(GuardCase):
    def version(self, tmdb=99477, resolution='1080p', effect='SDR', part='', season=1):
        return ('tv', tmdb, resolution, effect, part, season)

    def test_ep_keyword_season_pack_parsing_and_adversarial_rejection(self):
        valid = [
            ('[那个男人的记忆法].Find.Me.in.Your.Memory.2020.Complete.KKTV.WEB-DL.1080p.H264.AAC-CMCTV/'
             '[那个男人的记忆法].Find.Me.in.Your.Memory.2020.Ep27.KKTV.WEB-DL.1080p.H264.AAC-CMCTV.mkv', {27}),
            ('Show.2020.Complete.1080p/Show.2020.EP01.1080p.mkv', {1}),
            ('Show.S01.1080p/Show.S01EP05.1080p.mkv', {5}),
            ('Show.2020.Complete.1080p/Show.EP01-EP02.1080p.mkv', {1, 2}),
            ('Show.2020.Complete.1080p/Show.EP03~04.1080p.mkv', {3, 4}),
            ('Show.S01.1080p/Show.S01EP07-08.1080p.mkv', {7, 8}),
        ]
        for path, expected_eps in valid:
            with self.subTest(valid=path):
                parsed = self.p._parse_season_pack_media_file(path, self.version())
                self.assertEqual(parsed, {('tv', 99477, '1080p', 'SDR', '', 1, ep) for ep in expected_eps})

        invalid = (
            'Show.1080p.WEB-DL-EP10.mkv',
            'Show.S01E01.EP#02.mkv',
            'Show.S01E01.EP02.mkv',
            'Show.EP01.EP02.1080p.mkv',
            'Show.S01E01.1080p-toEP02.mkv',
            'Show.EP00.1080p.mkv',
            'Season 2/Show.EP01.1080p.mkv',
            'Show.S01EP01/Show.S01EP02.1080p.mkv',
        )
        for path in invalid:
            with self.subTest(invalid=path):
                self.assertIsNone(self.p._parse_season_pack_media_file(path, self.version()))

    def test_smooth_staggered_positive_cache_expiration_and_strict_bypass(self):
        dests = []
        for idx in range(150):
            d = self.library / f'file_{idx:03d}.mkv'
            d.write_bytes(b'x')
            dests.append(str(d))

        # Populate all 150 entries with monotonically increasing timestamps
        for idx, dest in enumerate(dests):
            self.clock.now += 0.01
            self.assertTrue(self.p._content_dest_exists(dest, self.clock.now + 10))

        # Advance past soft TTL (2400s) but below hard TTL (4800s)
        self.clock.now += 2405.0
        self.p._dest_exists_cache.clear()
        self.p._prepare_dest_exists_positive_stagger()
        # Oldest 100 evicted for re-stat; newest 50 placed in soft_grace
        self.assertEqual(len(self.p._dest_exists_positive_cache), 50)
        self.assertEqual(len(self.p._dest_exists_soft_grace), 50)
        self.assertEqual(self.p._dest_exists_soft_grace, set(dests[100:]))

        stat_calls = []
        real_isfile = __import__('os').path.isfile

        def counting_isfile(p):
            stat_calls.append(p)
            return real_isfile(p)

        with patch('os.path.isfile', side_effect=counting_isfile):
            for dest in dests:
                self.assertTrue(self.p._content_dest_exists(dest, self.clock.now + 10))
        # Only the 100 evicted entries hit FUSE; the 50 soft_grace entries served without stat!
        self.assertEqual(len(stat_calls), 100)
        self.assertEqual(set(stat_calls), set(dests[:100]))

        # fresh=True MUST bypass soft_grace and re-stat immediately!
        stat_calls.clear()
        with patch('os.path.isfile', side_effect=counting_isfile):
            self.assertTrue(self.p._content_dest_exists(dests[120], self.clock.now + 10, fresh=True))
        self.assertEqual(stat_calls, [dests[120]])
        self.assertNotIn(dests[120], self.p._dest_exists_soft_grace)

        # Next round stagger evicts remaining 49 aged entries so they re-stat smoothly
        self.clock.now += 60.0
        self.p._dest_exists_cache.clear()
        self.p._prepare_dest_exists_positive_stagger()
        self.assertEqual(len(self.p._dest_exists_soft_grace), 0)
        self.assertEqual(len(self.p._dest_exists_positive_cache), 101)

        # Hard TTL (4800s) unconditionally evicts even if more than 100 entries exist
        self.clock.now += 4900.0
        self.p._prepare_dest_exists_positive_stagger()
        self.assertEqual(len(self.p._dest_exists_positive_cache), 0)
        self.assertEqual(len(self.p._dest_exists_soft_grace), 0)


class MovieDedupeByResolutionTests(GuardCase):
    def _movie(self, key, name, *, tmdb=777, state='stoppedDL', progress=0.0,
               num_complete=0, added_on=None):
        task = self.auto(key, name=name, kind='movie', tmdb=tmdb, state=state, progress=progress)
        task.num_complete = num_complete
        if added_on is not None:
            task.added_on = added_on
        return task

    def test_default_disabled_preserves_effect_separation(self):
        self.p._dedupe_movie_by_resolution = False
        self.library_file('Dune.2021.2160p.DV.mkv', type='movie', tmdbid=777, download_hash='lib_dv')
        hdr = self._movie('m_hdr', 'Dune.2021.2160p.HDR.WEB-DL')
        self.prepare()
        self.assertNotIn('m_hdr', self.p._library_dup_confirmed)
        self.assertTrue(self.p._content_start_allowed(self.downloader, hdr, self.clock.now + 5))

    def test_enabled_library_4k_dv_blocks_4k_hdr_sdr_but_allows_1080p(self):
        self.p._dedupe_movie_by_resolution = True
        self.library_file('Dune.2021.2160p.DV.mkv', type='movie', tmdbid=777, download_hash='lib_dv')
        hdr_4k = self._movie('m_hdr', 'Dune.2021.2160p.HDR.WEB-DL')
        sdr_4k = self._movie('m_sdr', 'Dune.2021.2160p.WEB-DL')
        sdr_1080 = self._movie('m_1080', 'Dune.2021.1080p.WEB-DL')
        self.prepare()
        self.assertIn('m_hdr', self.p._library_dup_confirmed)
        self.assertIn('m_sdr', self.p._library_dup_confirmed)
        self.assertNotIn('m_1080', self.p._library_dup_confirmed)
        self.assertFalse(self.p._content_start_allowed(self.downloader, hdr_4k, self.clock.now + 5))
        self.assertFalse(self.p._content_start_allowed(self.downloader, sdr_4k, self.clock.now + 5))
        self.assertTrue(self.p._content_start_allowed(self.downloader, sdr_1080, self.clock.now + 5))

    def test_queued_unprobed_dv_beats_hdr_and_sdr_and_dead_dv_falls_back_to_hdr(self):
        self.p._dedupe_movie_by_resolution = True
        # All 3 are add_stopped with num_complete=0 (never started, unprobed!)
        dv = self._movie('m_dv', 'Dune.2021.2160p.DV.WEB-DL', num_complete=0, added_on=1700000300)
        hdr = self._movie('m_hdr', 'Dune.2021.2160p.HDR.WEB-DL', num_complete=5, added_on=1700000200)
        sdr = self._movie('m_sdr', 'Dune.2021.2160p.WEB-DL', num_complete=10, added_on=1700000100)
        self.prepare()
        # Unprobed DV MUST NOT be skipped despite num_complete=0 -> DV wins, HDR & SDR blocked!
        self.assertTrue(self.p._content_start_allowed(self.downloader, dv, self.clock.now + 5))
        self.assertFalse(self.p._content_start_allowed(self.downloader, hdr, self.clock.now + 5))
        self.assertFalse(self.p._content_start_allowed(self.downloader, sdr, self.clock.now + 5))

        # Now mark DV as tracker-probed 0 seeders -> DV excluded from best_queued, HDR wins, SDR still blocked!
        self.p.data.setdefault('probed_seeders', {}).setdefault('qb', {})['m_dv'] = {
            'added_on': dv.added_on, 'ts': self.clock.now, 'source': 'tracker', 'seeders': 0,
        }
        self.p._schedule_tables.clear()
        self.prepare()
        self.assertTrue(self.p._content_start_allowed(self.downloader, hdr, self.clock.now + 5))
        self.assertFalse(self.p._content_start_allowed(self.downloader, sdr, self.clock.now + 5))

    def test_p1_5_error_or_guard_paused_dv_never_starves_hdr_and_second_dv_still_blocks(self):
        self.p._dedupe_movie_by_resolution = True
        # 5a: DV in state='error' MUST NOT enter _movie_best_queued or starve healthy HDR
        dv_err = self._movie('m_dv_err', 'Blade.2024.2160p.DV.WEB-DL', tmdb=801, state='error', num_complete=5)
        hdr_ok = self._movie('m_hdr_ok', 'Blade.2024.2160p.HDR.WEB-DL', tmdb=801, state='stoppedDL', num_complete=5)
        self.prepare()
        self.assertTrue(self.p._content_start_allowed(self.downloader, hdr_ok, self.clock.now + 5))

        # 5b: Two healthy DVs + HDR -> if dv1 becomes protected mid-round, dv2 MUST still block HDR!
        dv1 = self._movie('m_dv1', 'Matrix.1999.2160p.DV.WEB-DL', tmdb=802, state='stoppedDL', num_complete=5)
        dv2 = self._movie('m_dv2', 'Matrix.1999.2160p.DV.REMUX', tmdb=802, state='stoppedDL', num_complete=5)
        hdr2 = self._movie('m_hdr2', 'Matrix.1999.2160p.HDR.WEB-DL', tmdb=802, state='stoppedDL', num_complete=5)
        self.prepare()
        self.p._protected_hashes.add('m_dv1')
        self.assertFalse(self.p._content_start_allowed(self.downloader, hdr2, self.clock.now + 5))
        self.assertTrue(self.p._content_start_allowed(self.downloader, dv2, self.clock.now + 5))
        # Once both DVs are protected, HDR unblocks
        self.p._protected_hashes.add('m_dv2')
        self.assertTrue(self.p._content_start_allowed(self.downloader, hdr2, self.clock.now + 5))

    def test_partial_hdr_beats_queued_dv_and_cross_downloader_blocks_and_tv_unaffected(self):
        self.p._dedupe_movie_by_resolution = True
        # Partial HDR (50%) must finish instead of starting queued 0% DV
        hdr_p = self._movie('m_hdr_p', 'Dune.2021.2160p.HDR.WEB-DL', progress=0.5, num_complete=5)
        dv_q = self._movie('m_dv_q', 'Dune.2021.2160p.DV.WEB-DL', progress=0.0, num_complete=5)
        self.prepare()
        self.assertTrue(self.p._content_start_allowed(self.downloader, hdr_p, self.clock.now + 5))
        self.assertFalse(self.p._content_start_allowed(self.downloader, dv_q, self.clock.now + 5))

        # Cross-downloader 2160p DV active blocks local 2160p SDR
        sdr_x = self._movie('m_sdr_x', 'Avatar.2009.2160p.WEB-DL', tmdb=888, num_complete=5)
        self.prepare()
        self.p._other_active_keys = {('movie', 888, '2160p', 'DV', '')}
        self.assertFalse(self.p._content_start_allowed(self.downloader, sdr_x, self.clock.now + 5))
        self.p._other_active_keys = set()

        # TV shows MUST remain unaffected by dedupe_movie_by_resolution=True
        self.library_file('Show.S01E01.2160p.DV.mkv', type='tv', tmdbid=999,
                          seasons='S01', episodes='E01', download_hash='tv_lib')
        tv_sdr = self.auto('tv_sdr', name='Show.S01E01.2160p.WEB-DL', kind='tv', tmdb=999,
                           state='stoppedDL', progress=0.0)
        self.records['tv_sdr'].seasons = 'S01'
        self.records['tv_sdr'].episodes = 'E01'
        self.prepare()
        self.assertNotIn('tv_sdr', self.p._library_dup_confirmed)
        self.assertTrue(self.p._content_start_allowed(self.downloader, tv_sdr, self.clock.now + 5))
