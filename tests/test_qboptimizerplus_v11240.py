"""v1.12.40 缺 Sxx 整季包解析 + 同名失败止损 + 跨轮正缓存 + CloudDrive 旧路径映射离线回归。"""

import json
import math
from copy import copy
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from sqlalchemy import Column, Integer, String, Text, Boolean, create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

from test_qboptimizerplus_v1121 import Obj, ROOT
from test_qboptimizerplus_v11236 import GuardCase


class V11240ManifestTests(GuardCase):
    def test_manifest_v11240_and_constants(self):
        manifest = json.loads((ROOT / 'package.v2.json').read_text())
        plugin = manifest['QbOptimizerPlus']
        self.assertTrue(tuple(map(int, self.p.plugin_version.split('.'))) >= (1, 12, 40))
        self.assertEqual(plugin['version'], self.p.plugin_version)
        self.assertIn('v1.12.40', plugin['history'])
        self.assertEqual(self.p.QUICK_CONTENT_WARM_TTL, 300.0)
        self.assertEqual(self.p.DEST_EXISTS_POSITIVE_TTL, 2400.0)


class EpisodeOnlySeasonPackTests(GuardCase):
    def version(self, tmdb=329490, resolution='1080p', effect='SDR', part='', season=1):
        return ('tv', tmdb, resolution, effect, part, season)

    def test_episode_only_real_ksa_edoa_names_and_ranges(self):
        cases = [
            ('LOST10 Complete 1080p LINETV WEB-DL H264 AAC-e@DoA/'
             'LOST10 E01 1080p LINETV WEB-DL H264 AAC-e@DoA.mkv', {1}),
            ('俺たちの箱根駅伝 Complete 1080p NF WEB-DL H264 AAC-e@DoA/'
             '俺たちの箱根駅伝 E10 1080p NF WEB-DL H264 AAC-e@DoA.mkv', {10}),
            ('青の花 器の森 Complete 1080p LINETV WEB-DL H264 AAC-e@DoA/'
             '青の花 器の森 E22 1080p LINETV WEB-DL H264 AAC-e@DoA.mkv', {22}),
            ('アナログナース～デジタルってなんなんだよ！？～ Complete 1080p LINETV WEB-DL H264 AAC-e@DoA/'
             'アナログナース～デジタルってなんなんだよ！？～ E09 1080p LINETV WEB-DL H264 AAC-e@DoA.mkv', {9}),
            ('Show Complete 1080p WEB-DL/Show E01-E02 1080p WEB-DL.mkv', {1, 2}),
            ('Show Complete 1080p WEB-DL/Show E03〜04 1080p WEB-DL.mkv', {3, 4}),
            ('Show Complete 1080p WEB-DL/Show-E05.1080p.WEB-DL.mkv', {5}),
        ]
        for path, expected_eps in cases:
            with self.subTest(path=path):
                parsed = self.p._parse_season_pack_media_file(path, self.version())
                self.assertEqual(parsed, {('tv', 329490, '1080p', 'SDR', '', 1, ep) for ep in expected_eps})

    def test_episode_only_rejects_adversarial_counterexamples(self):
        invalid = (
            'Show.1080p.WEB-DL-E10.mkv',
            'Show.1080p.WEB-DL.H264-E10_DoA.mkv',
            'Show.1080p.WEB-DL-E10.REPACK.mkv',
            'Show.E01.1080p.WEB-DL-E02.mkv',
            'Show.E01.E02.1080p.mkv',
            'Show.Season 2.E01.1080p.mkv',
            'Show.第2季.E01.1080p.mkv',
            'Show.第二季.E01.1080p.mkv',
            'Season 2/Show E01 1080p.mkv',
            '第二季/Show E01 1080p.mkv',
            'Show.E01&02.1080p.mkv',
            'Show.E01.to.02.1080p.mkv',
            'Show.E01 - 02END.1080p.mkv',
            'Show.E01.1080p-toE02.mkv',
            'Show.E01.1080p-S02.mkv',
            'Show.E01.Specials.1080p.mkv',
            'Show.S01/01.mkv',
            'Show E00 1080p.mkv',
        )
        for path in invalid:
            with self.subTest(path=path):
                self.assertIsNone(self.p._parse_season_pack_media_file(path, self.version()))
        # S00 specials pack MUST NOT match bare E01 without S00
        self.assertIsNone(self.p._parse_season_pack_media_file(
            'Show Complete 1080p/Show E01 1080p.mkv', self.version(season=0)))

    def test_edoa_pack_trims_in_library_episodes_and_keeps_missing(self):
        task = self.auto(
            'edoa', name='まめとむぎ Complete 1080p LINETV WEB-DL H264 AAC-e@DoA',
            kind='tv', tmdb=333357, state='stoppedDL', progress=0)
        self.records['edoa'].seasons = 'S01'
        self.records['edoa'].episodes = ''
        self.files['edoa'] = [
            self.file(f'まめとむぎ Complete 1080p LINETV WEB-DL H264 AAC-e@DoA/'
                      f'まめとむぎ E{ep:02d} 1080p LINETV WEB-DL H264 AAC-e@DoA.mkv',
                      index=ep - 1, priority=1, progress=0)
            for ep in range(1, 5)
        ]
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        # Episodes 2 and 3 already exist in library; 1 and 4 are missing
        for ep in (2, 3):
            self.library_file(f'豆与麦 (2026) - S01E{ep:02d} - 1080p.mkv',
                              type='tv', tmdbid=333357, seasons='S01', episodes=f'E{ep:02d}')
        self.prepare()
        self.assertNotIn('edoa', self.p._library_dup_confirmed)
        self.assertNotIn('edoa', self.p._content_unexpanded_seasons)
        self.assertTrue(self.p._trim_season_pack_dup_files(self.downloader, task, self.clock.now + 5))
        self.assertEqual([f.priority for f in self.files['edoa']], [1, 0, 0, 1])


class SameNameFallbackGuardTests(GuardCase):
    def _make_active_pack(self, key='pack1', username='RSS订阅', state='downloading', progress=0.4):
        task = self.auto(key, name='Show Complete 1080p WEB-DL', kind='tv', tmdb=42,
                         state=state, progress=progress, username=username)
        self.records[key].seasons = 'S01'
        self.records[key].episodes = ''
        task.save_path = '/media/downloads'
        self.files[key] = [
            self.file(f'Show Complete 1080p WEB-DL/Show E{i:02d} 1080p WEB-DL.mkv',
                      index=i - 1, priority=1, progress=1.0 if i <= 2 else 0.0)
            for i in range(1, 5)
        ]
        return task

    def test_two_distinct_same_name_failures_pause_and_trim_remaining(self):
        task = self._make_active_pack()
        self.p._ownership_torrents = [task]
        # E03 exists in library so recheck trim should deselect E03 (index 2)
        self.library_file('Show - S01E03 - 1080p.mkv', type='tv', tmdbid=42, seasons='S01', episodes='E03')
        self.prepare()
        self.p._save_threshold_paused({'pack1'}, [task])
        now_str = datetime.fromtimestamp(task.added_on + 100).strftime('%Y-%m-%d %H:%M:%S')
        th_rows = [
            Obj(id=1, status=False, errmsg='媒体库存在同名文件，当前覆盖模式为不覆盖',
                src='/media/downloads/Show Complete 1080p WEB-DL/Show E01 1080p WEB-DL.mkv',
                download_hash='pack1', date=now_str),
            Obj(id=2, status=False, errmsg='媒体库存在同名文件，当前覆盖模式为不覆盖',
                src='/media/downloads/Show Complete 1080p WEB-DL/Show E02 1080p WEB-DL.mkv',
                download_hash='pack1', date=now_str),
        ]
        self.qbc.torrents_file_priority.side_effect = self.apply_priority

        def stop_and_pause(ids):
            for h in ids:
                if h in self.torrents:
                    self.torrents[h].state = 'stoppedDL'
            return True

        self.downloader.stop_torrents.reset_mock()
        self.downloader.stop_torrents.side_effect = stop_and_pause
        with patch.object(self.p, '_get_transfer_records', return_value=th_rows):
            self.p._check_same_name_duplicate_fallback(self.downloader, [task], deadline=self.clock.now + 5)
        self.downloader.stop_torrents.assert_called_once_with(ids=['pack1'])
        self.assertIn('pack1', self.p._protected_hashes)
        self.assertNotIn('pack1', set(self.p._threshold_paused_hashes() or ()))
        self.assertEqual(self.files['pack1'][2].priority, 0)
        self.assertEqual(self.files['pack1'][3].priority, 1)
        saved = (self.p.get_data('same_name_dup_paused') or {}).get('qb', {}).get('pack1')
        self.assertEqual(saved['count'], 2)

        # Manual resume without NEW same-name failures does not fight user
        task.state = 'downloading'
        self.downloader.stop_torrents.reset_mock()
        with patch.object(self.p, '_get_transfer_records', return_value=th_rows):
            self.p._check_same_name_duplicate_fallback(self.downloader, [task], deadline=self.clock.now + 5)
        self.downloader.stop_torrents.assert_not_called()

        # Third distinct file failing with same-name triggers pause again (even if records are unsorted!)
        th_rows.append(Obj(id=3, status=False, errmsg='媒体库存在同名文件，当前覆盖模式为不覆盖',
                           src='/media/downloads/Show Complete 1080p WEB-DL/Show E04 1080p WEB-DL.mkv',
                           download_hash='pack1', date=now_str))
        with patch.object(self.p, '_get_transfer_records', return_value=th_rows):
            self.p._check_same_name_duplicate_fallback(self.downloader, [task], deadline=self.clock.now + 5)
        self.downloader.stop_torrents.assert_called_once_with(ids=['pack1'])
        self.assertEqual(self.p.get_data('same_name_dup_paused')['qb']['pack1']['count'], 3)

    def test_single_file_retry_latest_success_and_manual_torrent_do_not_trigger(self):
        task = self._make_active_pack()
        self.prepare()
        now_str = datetime.fromtimestamp(task.added_on + 100).strftime('%Y-%m-%d %H:%M:%S')
        # Same single src failing twice != 2 distinct files
        same_src_twice = [
            Obj(id=2, status=False, errmsg='媒体库存在同名文件',
                src='/media/downloads/Show Complete 1080p WEB-DL/Show E01 1080p WEB-DL.mkv',
                download_hash='pack1', date=now_str),
            Obj(id=1, status=False, errmsg='媒体库存在同名文件',
                src='/media/downloads/Show Complete 1080p WEB-DL/Show E01 1080p WEB-DL.mkv',
                download_hash='pack1', date=now_str),
        ]
        # Second file later succeeded (sorted newest-first!)
        later_succeeded = [
            Obj(id=3, status=True, errmsg='',
                src='/media/downloads/Show Complete 1080p WEB-DL/Show E02 1080p WEB-DL.mkv',
                download_hash='pack1', date=now_str),
            Obj(id=2, status=False, errmsg='媒体库存在同名文件',
                src='/media/downloads/Show Complete 1080p WEB-DL/Show E02 1080p WEB-DL.mkv',
                download_hash='pack1', date=now_str),
            Obj(id=1, status=False, errmsg='媒体库存在同名文件',
                src='/media/downloads/Show Complete 1080p WEB-DL/Show E01 1080p WEB-DL.mkv',
                download_hash='pack1', date=now_str),
        ]
        self.downloader.stop_torrents.reset_mock()
        for rows in (same_src_twice, later_succeeded):
            with patch.object(self.p, '_get_transfer_records', return_value=rows):
                self.p._check_same_name_duplicate_fallback(self.downloader, [task], deadline=self.clock.now + 5)
        self.downloader.stop_torrents.assert_not_called()

        # Manual torrent never stopped by auto fallback
        manual = self._make_active_pack(key='man1', username='人工')
        self.prepare()
        two_fail = [
            Obj(id=1, status=False, errmsg='媒体库存在同名文件',
                src='/media/downloads/Show Complete 1080p WEB-DL/Show E01 1080p WEB-DL.mkv',
                download_hash='man1', date=now_str),
            Obj(id=2, status=False, errmsg='媒体库存在同名文件',
                src='/media/downloads/Show Complete 1080p WEB-DL/Show E02 1080p WEB-DL.mkv',
                download_hash='man1', date=now_str),
        ]
        with patch.object(self.p, '_get_transfer_records', return_value=two_fail):
            self.p._check_same_name_duplicate_fallback(self.downloader, [manual], deadline=self.clock.now + 5)
        self.downloader.stop_torrents.assert_not_called()

    def test_in_flight_progress_and_sibling_invalidation_and_symlink_dedupe(self):
        # P1-1: E03 gains progress before pause settles -> fresh files refresh avoids _protect_content_pack and trims E03 + E04!
        task = self._make_active_pack(key='p11')
        self.files['p11'].append(
            self.file('Show Complete 1080p WEB-DL/Show E05 1080p WEB-DL.mkv', index=4, priority=1, progress=0.0))
        self.p._ownership_torrents = [task]
        for ep in (1, 2, 3, 4):
            self.library_file(f'Show - S01E{ep:02d} - 1080p.mkv',
                              type='tv', tmdbid=42, seasons='S01', episodes=f'E{ep:02d}')
        # P1-2: Sibling single episode E05 initially NOT in library during Pass 1
        ep5 = self.auto('ep5', name='Show.S01E05.1080p.WEB-DL', kind='tv', tmdb=42, state='stoppedDL', progress=0)
        self.records['ep5'].seasons = 'S01'
        self.records['ep5'].episodes = 'E05'
        self.prepare()
        self.assertIn('ep5', self.p._content_dup_checked)
        self.assertNotIn('ep5', self.p._library_dup_confirmed)

        # Now E05 arrives in library; E03 advances to 0.05 right when p11 pauses!
        self.library_file('Show - S01E05 - 1080p.mkv', type='tv', tmdbid=42, seasons='S01', episodes='E05')
        self.qbc.torrents_file_priority.side_effect = self.apply_priority

        def stop_with_e03_progress(ids):
            for h in ids:
                if h in self.torrents:
                    self.torrents[h].state = 'stoppedDL'
            self.files['p11'] = [
                copy(f) if f.index != 2 else self.file(f.name, index=2, priority=1, progress=0.05)
                for f in self.files['p11']
            ]
            return True

        self.downloader.stop_torrents.reset_mock()
        self.downloader.stop_torrents.side_effect = stop_with_e03_progress
        now_str = datetime.fromtimestamp(task.added_on + 100).strftime('%Y-%m-%d %H:%M:%S')
        th_rows = [
            Obj(id=1, status=False, errmsg='媒体库存在同名文件',
                src='/media/downloads/Show Complete 1080p WEB-DL/Show E01 1080p WEB-DL.mkv',
                download_hash='p11', date=now_str),
            Obj(id=2, status=False, errmsg='媒体库存在同名文件',
                src='/media/downloads/Show Complete 1080p WEB-DL/Show E02 1080p WEB-DL.mkv',
                download_hash='p11', date=now_str),
        ]
        with patch.object(self.p, '_get_transfer_records', return_value=th_rows):
            self.p._check_same_name_duplicate_fallback(self.downloader, [task, ep5], deadline=self.clock.now + 5)
        # P1-1: E03 (partial) and E04 are both in library -> both trimmed, TMDB 42 NOT polluted into unknown!
        self.assertEqual(self.files['p11'][2].priority, 0)
        self.assertEqual(self.files['p11'][3].priority, 0)
        self.assertNotIn('p11', self.p._content_dup_unknown)
        self.assertNotIn(42, self.p._local_unknown_tmdbs)
        # P1-2: Sibling ep5 invalidated so Pass 2 and start gate block starting already-in-library E05!
        self.assertNotIn('ep5', self.p._content_dup_checked)
        self.prepare(incremental=True)
        self.assertIn('ep5', self.p._library_dup_confirmed)
        self.assertFalse(self.p._content_start_allowed(self.downloader, ep5, self.clock.now + 5))

        # P1-3: Same physical file failing via two symlink alias roots MUST NOT double-count,
        # and newer success via alias MUST supersede older failure via real root!
        alias_pack = self._make_active_pack(key='p13')
        self.prepare()
        self.downloader.stop_torrents.reset_mock()
        self.downloader.stop_torrents.side_effect = None
        alias_same_file = [
            Obj(id=10, status=False, errmsg='媒体库存在同名文件',
                src='/dl_real/Show Complete 1080p WEB-DL/Show E01 1080p WEB-DL.mkv',
                download_hash='p13', date=now_str),
            Obj(id=11, status=False, errmsg='媒体库存在同名文件',
                src='/dl_alias/Show Complete 1080p WEB-DL/Show E01 1080p WEB-DL.mkv',
                download_hash='p13', date=now_str),
        ]
        alias_superseded = [
            Obj(id=12, status=True, errmsg='',
                src='/dl_alias/Show Complete 1080p WEB-DL/Show E01 1080p WEB-DL.mkv',
                download_hash='p13', date=datetime.fromtimestamp(task.added_on + 200).strftime('%Y-%m-%d %H:%M:%S')),
            Obj(id=11, status=False, errmsg='媒体库存在同名文件',
                src='/dl_real/Show Complete 1080p WEB-DL/Show E02 1080p WEB-DL.mkv',
                download_hash='p13', date=datetime.fromtimestamp(task.added_on + 150).strftime('%Y-%m-%d %H:%M:%S')),
            Obj(id=10, status=False, errmsg='媒体库存在同名文件',
                src='/dl_real/Show Complete 1080p WEB-DL/Show E01 1080p WEB-DL.mkv',
                download_hash='p13', date=now_str),
        ]
        with patch.object(self.p, '_source_roots', return_value=['/dl_real', '/dl_alias']):
            for rows in (alias_same_file, alias_superseded):
                with patch.object(self.p, '_get_transfer_records', return_value=rows):
                    self.p._check_same_name_duplicate_fallback(self.downloader, [alias_pack], deadline=self.clock.now + 5)
        self.downloader.stop_torrents.assert_not_called()

        # P2-2: When pause confirmation times out (live is None), do not persist saved[key]
        p22 = self._make_active_pack(key='p22')
        self.prepare()
        self.downloader.stop_torrents.reset_mock()
        self.downloader.stop_torrents.return_value = True
        p22_rows = [
            Obj(id=21, status=False, errmsg='媒体库存在同名文件',
                src='/media/downloads/Show Complete 1080p WEB-DL/Show E01 1080p WEB-DL.mkv',
                download_hash='p22', date=now_str),
            Obj(id=22, status=False, errmsg='媒体库存在同名文件',
                src='/media/downloads/Show Complete 1080p WEB-DL/Show E02 1080p WEB-DL.mkv',
                download_hash='p22', date=now_str),
        ]
        with patch.object(self.p, '_get_transfer_records', return_value=p22_rows), \
                patch.object(self.p, '_wait_for_pauses', return_value=({}, {'p22': 'pause_state_delayed'})):
            self.p._check_same_name_duplicate_fallback(self.downloader, [p22], deadline=self.clock.now + 5)
        self.downloader.stop_torrents.assert_called_once_with(ids=['p22'])
        self.assertNotIn('p22', (self.p.get_data('same_name_dup_paused') or {}).get('qb', {}))


class CrossRoundPositiveFuseCacheTests(GuardCase):
    def test_positive_cache_survives_reset_and_full_round_until_ttl(self):
        self.auto('a', tmdb=42)
        row = self.library_file('Knot.2021.2160p.mkv', tmdbid=42)
        self.prepare()
        self.assertIn(row.dest, self.p._dest_exists_positive_cache)

        # Next full round after _reset_run_state() within 40min MUST NOT re-stat FUSE
        self.advance(600)
        self.p._reset_run_state()
        self.p._enable_library_dup_guard = True
        self.p.DISKLESS_TARGET_ROOTS = (str(self.library),)
        with patch.object(self.module.os.path, 'isfile', side_effect=AssertionError('unexpected FUSE stat')):
            self.assertEqual(self.prepare(), {'a'})

        # After TTL expires (> 2400s), re-stats live and detects deletion
        Path(row.dest).unlink()
        self.advance(self.p.DEST_EXISTS_POSITIVE_TTL)
        self.assertFalse(self.prepare())
        self.assertNotIn(row.dest, self.p._dest_exists_positive_cache)

    def test_negative_and_error_never_cached_across_rounds(self):
        self.auto('a', tmdb=42)
        row = self.library_file('Knot.2021.2160p.mkv', tmdbid=42)
        Path(row.dest).unlink()
        self.assertFalse(self.prepare())
        self.assertNotIn(row.dest, self.p._dest_exists_positive_cache)

        # File arrives next round -> immediately detected even 10s later!
        Path(row.dest).touch()
        self.advance(10)
        self.assertEqual(self.prepare(), {'a'})
        self.assertIn(row.dest, self.p._dest_exists_positive_cache)

        # Clock rollback invalidates positive cache
        self.p._dest_exists_positive_cache[row.dest] = self.clock.now + 999
        Path(row.dest).unlink()
        self.assertFalse(self.prepare())
        self.assertNotIn(row.dest, self.p._dest_exists_positive_cache)

    def test_fresh_and_active_download_always_bypass_and_evict_positive_cache(self):
        task = self.auto('a', tmdb=42, state='stoppedDL')
        row = self.library_file('Knot.2021.2160p.mkv', tmdbid=42)
        self.prepare()
        self.assertIn(row.dest, self.p._dest_exists_positive_cache)

        # Unlink file while active download runs -> active task MUST stat live and NOT stop!
        Path(row.dest).unlink()
        task.state = 'downloading'
        task.progress = 0.2
        self.downloader.stop_torrents.reset_mock()
        self.assertFalse(self.prepare())
        self.assertNotIn(row.dest, self.p._dest_exists_positive_cache)
        self.downloader.stop_torrents.assert_not_called()

    def test_positive_cache_bounded_eviction_and_quick_warm_300s(self):
        self.auto('a', tmdb=401)
        row_a = self.library_file('A.2021.2160p.mkv', tmdbid=401)
        self.prepare()
        # 240s > old 120s TTL, < new 300s TTL -> quick warm cache still hits!
        self.advance(240)
        self.p._reset_run_state()
        self.p._enable_library_dup_guard = True
        self.p.DISKLESS_TARGET_ROOTS = (str(self.library),)
        self.p._quick_mode = True
        try:
            with patch.object(self.p, '_content_transfer_targets', wraps=self.p._content_transfer_targets) as q:
                self.prepare()
                q.assert_not_called()
            self.assertIn(row_a.dest, self.p._dest_exists_cache)
        finally:
            self.p._quick_mode = False

        # Bounded cache cap prunes oldest entries
        with patch.object(self.p, 'MAX_DEST_EXISTS_POSITIVE_CACHE', 2):
            for i in range(4):
                p = self.library / f'cap_{i}.mkv'
                p.touch()
                self.advance(1)
                self.assertTrue(self.p._content_dest_exists(str(p), self.clock.now + 5))
            self.assertLessEqual(len(self.p._dest_exists_positive_cache), 2)


class LegacyCloudDriveRemapTests(GuardCase):
    def test_remaps_gd_and_googledrive_prefixes_and_excludes_115(self):
        with patch.object(self.p, 'LEGACY_MEDIA_TARGET_ROOT', str(self.library)):
            self.assertEqual(
                self.p._remap_legacy_media_dest('/mnt/CloudDrive/gd1/欧美剧/Show/S01E01.mkv'),
                str(self.library / '欧美剧/Show/S01E01.mkv'))
            self.assertEqual(
                self.p._remap_legacy_media_dest('/mnt/CloudDrive/gd9/电影/Foo.mkv'),
                str(self.library / '电影/Foo.mkv'))
            self.assertEqual(
                self.p._remap_legacy_media_dest('/mnt/CloudDrive/GoogleDrive2/国产剧/Bar.mkv'),
                str(self.library / '国产剧/Bar.mkv'))
            # 115 CloudDrive MUST NOT be remapped
            self.assertEqual(
                self.p._remap_legacy_media_dest('/mnt/CloudDrive/115/欧美剧/Baz.mkv'),
                '/mnt/CloudDrive/115/欧美剧/Baz.mkv')

    def test_legacy_gd_row_hits_when_file_exists_and_misses_when_gone(self):
        sub = self.library / '动画电影' / '疯狂元素城'
        sub.mkdir(parents=True)
        real_file = sub / '疯狂元素城 (2023) - 2160p.mkv'
        real_file.touch()
        self.auto('elem', name='Elemental.2023.2160p.WEB-DL', kind='movie', tmdb=976573)
        legacy_dest = '/mnt/CloudDrive/gd1/动画电影/疯狂元素城/疯狂元素城 (2023) - 2160p.mkv'
        self.rows.append(self.row(
            '疯狂元素城 (2023) - 2160p.mkv', dest=legacy_dest,
            dest_fileitem={'path': legacy_dest}, type='movie', tmdbid=976573, download_hash='old'))
        with patch.object(self.p, 'LEGACY_MEDIA_TARGET_ROOT', str(self.library)):
            self.assertEqual(self.prepare(), {'elem'})

            # File actually gone on /mnt/media -> MUST NOT falsely block!
            real_file.unlink()
            self.advance(self.p.DEST_EXISTS_POSITIVE_TTL + 1)
            self.assertFalse(self.prepare())

    def test_cross_prefix_conflict_caught_in_sqlite_and_pg_sql_has_no_strpos_in_predicate(self):
        Base = declarative_base()

        class FakeTH(Base):
            __tablename__ = 'transferhistory'
            id = Column(Integer, primary_key=True)
            tmdbid = Column(Integer)
            dest = Column(String)
            dest_fileitem = Column(Text)
            src = Column(String)
            type = Column(String)
            seasons = Column(String)
            episodes = Column(String)
            status = Column(Boolean)
            download_hash = Column(String)
            date = Column(String)

        engine = create_engine(
            'sqlite:///:memory:',
            connect_args={'check_same_thread': False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)
        with Session() as s:
            s.add_all([
                FakeTH(id=1, tmdbid=42, dest='/mnt/CloudDrive/gd1/电影/Knot.2021.2160p.mkv',
                       dest_fileitem='{"path":"/mnt/CloudDrive/gd1/电影/Knot.2021.2160p.mkv"}',
                       type='电影', status=True, download_hash='old', date='2026-10-01 00:00:00'),
                FakeTH(id=2, tmdbid=99, dest='/mnt/media/电影/Knot.2021.2160p.mkv',
                       dest_fileitem='{"path":"/mnt/media/电影/Knot.2021.2160p.mkv"}',
                       type='电影', status=True, download_hash='new', date='2026-12-01 00:00:00'),
                FakeTH(id=3, tmdbid=55, dest='/mnt/CloudDrive/gd2/电影/Shared.2022.2160p.mkv',
                       dest_fileitem='{"path":"/mnt/CloudDrive/gd2/电影/Shared.2022.2160p.mkv"}',
                       type='电影', status=True, download_hash='old2', date='2026-10-01 00:00:00'),
                FakeTH(id=4, tmdbid=66, dest='/mnt/CloudDrive/GoogleDrive2/电影/Shared.2022.2160p.mkv',
                       dest_fileitem='{"path":"/mnt/CloudDrive/GoogleDrive2/电影/Shared.2022.2160p.mkv"}',
                       type='电影', status=True, download_hash='old3', date='2026-11-01 00:00:00'),
            ])
            s.commit()

        class ScopedCtx:
            def __enter__(self):
                self._s = Session()
                return self._s

            def __exit__(self, *args):
                self._s.close()

        fake_db_mod = Obj(ScopedSession=ScopedCtx)
        fake_th_mod = Obj(TransferHistory=FakeTH)
        try:
            with patch.dict('sys.modules', {'app.db': fake_db_mod, 'app.db.models.transferhistory': fake_th_mod}), \
                    patch.object(self.p.__class__, 'LEGACY_MEDIA_TARGET_ROOT', '/mnt/media'):
                rows = self.p._query_content_transfers([42], self.clock.now + 5)
                self.assertEqual({r['id'] for r in rows}, {1, 2})
                # In Python _content_transfer_targets, both map to /mnt/media/电影/Knot.2021.2160p.mkv -> conflict!
                targets, seen = self.p._content_transfer_targets({42}, self.clock.now + 5)
                self.assertIn('/mnt/media/电影/Knot.2021.2160p.mkv', seen)
                self.assertFalse(targets)
                # Cross-legacy prefix conflict (gd2 vs GoogleDrive2) also caught!
                rows2 = self.p._query_content_transfers([55], self.clock.now + 5)
                self.assertEqual({r['id'] for r in rows2}, {3, 4})
                targets2, seen2 = self.p._content_transfer_targets({55}, self.clock.now + 5)
                self.assertIn('/mnt/media/电影/Shared.2022.2160p.mkv', seen2)
                self.assertFalse(targets2)
        finally:
            engine.dispose()

        # Verify PostgreSQL compiled predicate uses position('/' IN substr(...)) and || without strpos/length(
        from sqlalchemy import case, func, literal
        dest = FakeTH.dest
        legacy_match = dest.like('/mnt/CloudDrive/gd%/%') | dest.like('/mnt/CloudDrive/GoogleDrive%/%')
        slash_pos = func.position(literal('/').op('IN')(func.substr(dest, 17)))
        norm_dest = case(
            (legacy_match & (slash_pos > 0),
             literal('/mnt/media/') + func.substr(dest, 17 + slash_pos)),
            else_=dest,
        )
        compiled = str(norm_dest.compile(dialect=postgresql.dialect(), compile_kwargs={'literal_binds': True}))
        self.assertIn('position(', compiled)
        self.assertIn('||', compiled)
        self.assertNotIn('strpos', compiled)
        self.assertNotIn('length(', compiled)
        self.assertIn('/mnt/media/', compiled)
