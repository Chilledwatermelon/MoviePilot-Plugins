"""v1.12.53 媒体库断开重连、制作组名误判与 HDR10P 的离线回归。"""

import json
import os
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from test_qboptimizerplus_v11230 import ContentCase
from test_qboptimizerplus_v11248 import LibraryFolderCase
from test_qboptimizerplus_v11251 import RoundCase


class ReleaseTests(ContentCase):
    def test_version_matches_manifest(self):
        package = json.loads((Path(__file__).resolve().parents[1] / 'package.v2.json').read_text(encoding='utf-8'))
        plugin = package['QbOptimizerPlus']
        self.assertEqual(self.p.plugin_version, '1.12.53')
        self.assertEqual(plugin['version'], '1.12.53')
        self.assertEqual(next(iter(plugin['history'])), 'v1.12.53')


class OfflineLibrary:
    """挂载断开重连的几十秒里，根目录还在、里面是空的。"""

    def drop(self):
        os.rename(self.library, f'{self.library}.real')
        os.mkdir(self.library)

    def restore(self):
        os.rmdir(self.library)
        os.rename(f'{self.library}.real', self.library)

    def drop_before(self, name):
        """第一次调用 os / os.path 里的某个函数之前，媒体库刚好断开。"""
        module, attr = (os.path, name[5:]) if name.startswith('path.') else (os, name)
        original, dropped, lock = getattr(module, attr), [], threading.Lock()

        def wrapped(path, *args, **kwargs):
            with lock:
                if not dropped and str(path).startswith(str(self.library)):
                    dropped.append(path)
                    self.drop()
            return original(path, *args, **kwargs)

        return patch.object(module, attr, side_effect=wrapped)


class OfflineLibraryTests(OfflineLibrary, LibraryFolderCase):
    def setUp(self):
        super().setUp()
        # 库里有、MP 没有入库记录；库里有、MP 也有记录；库里真的没有。
        self.put(self.film, 'Film (1991) - 2160p.mkv')
        self.unrecorded = self.auto('unrecorded', name='Film.1991.2160p.BluRay', tmdb=43)
        self.episode_file = self.show / 'Season 1/Show (2025) - S01E01 - 1080p.mkv'
        self.put(self.show, self.episode_file.relative_to(self.show))
        self.imported(self.episode_file, seasons='S01', episodes='E01')
        self.recorded, self.wanted = self.single('recorded', 1), self.single('wanted', 2)

    def single(self, key, episode):
        task = self.auto(key, name=f'Show.S01E{episode:02d}.1080p.WEB-DL', kind='tv')
        self.records[key].seasons, self.records[key].episodes = 'S01', f'E{episode:02d}'
        return task

    def later(self, seconds=180):
        self.advance(seconds)
        self.p._reset_run_state()
        return self.prepare()

    def allowed(self, task):
        return self.p._content_start_allowed(self.downloader, task, self.clock.monotonic() + 30)

    def assert_normal(self):
        self.assertEqual(self.later(), {'unrecorded', 'recorded'})
        self.assertEqual([self.allowed(task) for task in (self.unrecorded, self.recorded, self.wanted)],
                         [False, False, True])

    def test_folder_index_is_not_rebuilt_from_an_empty_root(self):
        self.assert_normal()
        index = self.p._library_tmdb_dir_index_cache['index']
        self.advance(self.p.LIBRARY_DIR_INDEX_TTL + 1)
        self.drop()
        self.assertFalse(self.allowed(self.wanted))
        self.assertEqual(self.p._last_start_reason, 'library_dup_unknown')
        self.assertIs(self.p._library_tmdb_dir_index_cache['index'], index)
        self.restore()
        for _ in range(3):
            self.assert_normal()

    def test_root_emptied_right_before_it_is_listed(self):
        with patch.object(self.p, '_root_dir_ready', return_value=True):
            self.drop()
            self.assertIsNone(self.p._get_library_tmdb_dir_index(self.clock.monotonic() + 30))
            self.assertIsNone(self.p._library_tmdb_dir_index_cache)

    def test_whole_round_while_offline_starts_nothing_and_recovers(self):
        self.assert_normal()
        self.drop()
        # 目录内容 5 分钟内读过的照用，读过的已经过期就先不启动。
        for seconds, startable in ((180, [False, False, True]), (self.p.LIBRARY_DIR_SCAN_TTL, [False, False, False])):
            with self.subTest(seconds=seconds):
                self.later(seconds)
                self.assertEqual([self.allowed(task) for task in (self.unrecorded, self.recorded, self.wanted)],
                                 startable)
                self.assertFalse(self.p._local_content_unknown)
        self.restore()
        self.assert_normal()

    def test_missing_file_counts_only_while_the_library_is_online(self):
        dest, gone = str(self.episode_file), str(self.show / 'gone.mkv')

        def exists(path):
            return self.p._content_dest_exists(path, self.clock.monotonic() + 1, fresh=True)

        self.assertIs(exists(dest), True)
        self.assertIs(exists(gone), False)
        # 分别在查文件之前、确认“不存在”之前断开。
        for moment in ('path.isfile', 'stat'):
            with self.subTest(moment=moment), self.drop_before(moment):
                self.assertIsNone(exists(gone))
                self.assertNotIn(gone, self.p._dest_exists_cache)
                self.assertIsNone(exists(dest))
            self.restore()
        self.assertIs(exists(dest), True)

    def test_parallel_check_drops_misses_seen_while_offline(self):
        self.p._force_dest_prewarm = True
        names = [f'Season 1/Show (2025) - S01E{n:02d} - 1080p.mkv' for n in range(3, 7)]
        for number, name in enumerate(names, 3):
            self.imported(self.show / name, seasons='S01', episodes=f'E{number:02d}')
        self.prepare()
        pairs = [(self.wanted, self.episodes(1, 3, 4, 5, 6))]

        def check():
            self.p._dest_exists_cache.clear()
            self.p._dest_exists_positive_cache.clear()
            self.p._prewarm_content_dest_exists(pairs, self.p._content_targets, self.clock.monotonic() + 30)
            return dict(self.p._dest_exists_cache)

        self.assertEqual(check(), {str(self.episode_file): True} | {str(self.show / name): False for name in names})
        with self.drop_before('path.isfile'):
            self.assertEqual(check(), {})

    def test_folder_read_while_offline_is_unknown_not_empty(self):
        def read():
            return self.p._scan_library_tmdb_dir(42, '电视剧', self.clock.monotonic() + 30, fresh=True)

        self.assertEqual(len(read()), 1)
        self.drop()
        self.assertIsNone(read())
        self.restore()
        self.assertEqual(len(read()), 1)
        os.rename(self.show, f'{self.show}.moved')
        self.assertEqual(read(), [])

    def test_finished_release_is_not_dropped_while_offline(self):
        self.prepare()
        key, row = next(iter(self.episodes(1))), self.rows[0]

        def holds_after_check():
            holds = {'recorded': ({key}, set())}
            verified = self.p._verify_completed_releases(
                {'recorded': self.recorded}, holds, {'recorded': {key: [row]}},
                self.p._content_targets, self.clock.monotonic() + 30)
            return bool(verified), holds['recorded'][0]

        self.drop()
        self.assertEqual(holds_after_check(), (False, {key}))
        self.restore()
        self.assertEqual(holds_after_check(), (True, set()))

    def test_size_of_a_vanished_file(self):
        def size(path):
            return self.p._library_file_size(str(path), self.clock.monotonic() + 1)

        self.assertEqual((size(self.episode_file), size(self.show / 'gone.mkv')), (1, 0))
        self.drop()
        self.assertIsNone(size(self.episode_file))
        self.restore()
        with patch('os.path.getsize', side_effect=TimeoutError):
            self.assertIsNone(size(self.episode_file))

    def test_library_copy_seen_before_the_gap_is_not_judged_empty(self):
        """并发预查时文件还在，量大小时媒体库断开：不能当成 0 字节的坏文件再下一遍。"""
        self.p._enable_spool_guard = True
        self.prepare()
        dest = str(self.episode_file)
        # 实际的时间线：预查把结果留给本轮后面的核对使用。
        self.p._dest_exists_cache[dest] = True
        self.p._dest_exists_fresh_pass_dests = {dest}
        self.drop()
        with patch.object(self.p, '_receipt_state', return_value='CONFIRMED'):
            # 分别按“库里已有”的对照表和其他任务的入库记录去核对。
            for targets, strict in ((self.p._content_targets, False), ({}, True)):
                with self.subTest(strict=strict):
                    details = {}
                    self.assertFalse(self.p._guard_library_file_confirmed(
                        self.wanted, self.file('Show.S01E01.1080p.mkv'), self.episodes(1), targets,
                        self.p._content_target_ts, self.clock.monotonic() + 30, strict_cross_negative=strict,
                        out_details=details))
                    self.assertTrue(details.get('probe_error'))
            problem = {}
            self.assertFalse(self.p._alias_dest_evidence_valid(
                self.wanted, 42, dest, self.clock.now - 100, self.clock.monotonic() + 30, fresh=True,
                out_probe_error=problem))
            self.assertTrue(problem.get('probe_error'))


class RunningPackTests(OfflineLibrary, RoundCase):
    """正在下的整季包：自己传过的集在媒体库断开时改看上传回执，不因此停下。"""

    def setUp(self):
        super().setUp()
        self.p._enable_spool_guard = True
        self.p._spool_account_id = 'drive'
        self.task = self.pack(1, .3, 0, state='downloading')
        local = self.root / self.files['pack'][0].name
        local.unlink()
        name = 'Show (2026) - S01E01 - 1080p.mkv'
        self.moved = self.library_file(name, type='电视剧', seasons='S01', episodes='E01', download_hash='pack',
                                       src=str(local), size=self.files['pack'][0].size)
        with open(self.library / name, 'wb') as handle:
            handle.truncate(self.moved.size)
        self.sample(20)
        self.write_receipts(self.receipt(self.moved))
        self.prepare()

    def blocked(self):
        self.p._evidence_cache.clear()
        self.p._receipts_cache = None
        return self.p._download_blocked(self.downloader, self.task, refresh=True)

    def test_uploaded_episode_does_not_stop_the_pack(self):
        self.assertFalse(self.blocked())
        self.drop()
        self.assertFalse(self.blocked())
        self.assertEqual(self.p.data['file_upload_guard']['qb']['pack']['states']['0'], 'CONFIRMED')
        self.downloader.stop_torrents.assert_not_called()

    def test_failed_upload_still_stops_the_pack(self):
        self.drop()
        self.write_receipts(self.receipt(self.moved, status='FAILED', task_status='FAILED', phase='FAILED'))
        self.assertTrue(self.blocked())

    def test_slow_library_is_still_treated_as_unknown(self):
        with patch.object(self.p, '_content_dest_exists', return_value=None):
            self.assertTrue(self.blocked())


class ReleaseGroupTests(ContentCase):
    """制作组名里碰巧有 DV、HDR 字母，不是画质标记。"""

    def setUp(self):
        super().setUp()
        self.task = self.auto()

    def effect(self, name):
        keys = self.p._content_version_keys(self.records['a'], name)
        return next(iter(keys))[3] if keys else None

    def test_group_letters_are_not_an_effect(self):
        for group in ('UGDV', 'DVL', 'HDVWEB', 'CAMDV', 'DVT', 'MYHDR', 'HDRGROUP', 'HLGX', 'DVL@Site'):
            for ext in ('', '.mkv', '.ts'):
                with self.subTest(group=group, ext=ext):
                    tail = f'H.265-{group}{ext}'
                    self.assertEqual(self.effect(f'Knot.2021.2160p.WEB-DL.DDP5.1.{tail}'), 'SDR')
                    self.assertEqual(self.effect(f'Knot.2021.2160p.WEB-DL.HDR.{tail}'), 'HDR')
                    self.assertEqual(self.effect(f'Knot.2021.2160p.WEB-DL.DV.HDR.{tail}'), 'DV')

    def test_real_markers_after_the_last_hyphen_still_count(self):
        for tail, effect in (('H.265-DV', 'DV'), ('H.265-HDR', 'HDR'), ('H.265-DVHDR', 'DV'), ('H.265.10-bitDV', 'DV'),
                             ('WEB-DLDV', 'DV'), ('WEB-DLHDR10', 'HDR'), ('H.265-DoVi', 'DV')):
            with self.subTest(tail=tail):
                self.assertEqual(self.effect(f'Knot.2021.2160p.{tail}'), effect)

    def test_unclear_markers_stay_unclear(self):
        for name in ('H.265-NFDV', 'H.265-HDRTV', 'TrueHD-TVdv', 'H.265-MADV', 'H.265-DVP8', 'H.265-DV5', 'WEB-DLDVP8',
                     'xDV.H.265-UGDV', 'UGDV.H.265-GROUP', 'H.265-UGDV.extra'):
            with self.subTest(name=name):
                self.assertIsNone(self.effect(f'Knot.2021.2160p.{name}'))

    def test_group_in_an_import_record(self):
        # 第二条是认不出集号的剧集记录，要把两个文件名连起来看。
        for kind, dest, src in (('电影', 'Knot (2021).mkv', 'Knot.2021.2160p.WEB-DL.HDR.H.265-DVL.mkv'),
                                ('电视剧', 'Knot-DVL.mkv', 'Knot.2160p.WEB-DL.HDR.H.265.mkv')):
            with self.subTest(kind=kind):
                row = self.library_file(dest, type=kind, src=f'/downloads/{src}')
                self.prepare()
                found = [item[6] for item in self.p._content_src_evidence[42] if item[1] == row.dest]
                self.assertEqual(found, [frozenset({('2160p', 'HDR')})])

    def test_group_followed_by_other_fields(self):
        """片名自己写不全版本时会接上别的名字和字段一起看，每个名字末尾的制作组都要认得出来。"""
        record = self.records['a']
        record.quality, record.resource_pix = 'WEB-DL', '2160p'
        self.assertEqual(self.effect('Knot.2021.WEB-DL.H.265-UGDV'), 'SDR')
        record.resource_pix = None
        self.p._enable_unkeyed_file_rescue = True
        for kind, episode, version in (('电影', '', ('movie', 42, '2160p', 'SDR', '')),
                                       ('电视剧', '.S01E02', ('tv', 42, '2160p', 'SDR', '', 1, 2))):
            with self.subTest(kind=kind):
                record.type, self.task.name = kind, f'Knot{episode}.2160p.WEB-DL.H.265-DVL'
                self.assertEqual(
                    self.p._rescue_unkeyed_task(self.downloader, self.task, record, self.clock.monotonic() + 30,
                                                files_override=[self.file(f'Knot-UGDV/Knot{episode}-UGDV.mkv')]),
                    ('keys', {version}))

    def test_hdr10p_is_hdr10_plus(self):
        for marker, effect in (('HDR10P', 'HDR'), ('HDR10p', 'HDR'), ('DV.HDR10P', 'DV'), ('DVHDR10P', 'DV'),
                               ('HDR10Plus', 'HDR'), ('HDR10+', 'HDR')):
            with self.subTest(marker=marker):
                self.assertEqual(self.effect(f'Knot.2021.2160p.WEB-DL.DDP5.1.Atmos.{marker}.H.265-GROUP'), effect)


class NamedPackTests(RoundCase):
    """整季包每个文件名都带着制作组，以前一个都认不出，整包不会自动开始。"""

    def test_packs_expand_and_start(self):
        for name, effect in (('Show.S01.1080p.WEB-DL.AAC2.0.H.264-UGDV', 'SDR'),
                             ('Show.S01.2160p.WEB-DL.DV.HDR.H.265-DVL', 'DV'),
                             ('Show.S01.2160p.WEB-DL.DDP5.1.HDR10P.H.265-GROUP', 'HDR')):
            with self.subTest(name=name):
                task = self.pack(0, 0, 0, name=name)
                self.advance(180)
                self.p._reset_run_state()
                self.prepare()
                self.assertTrue(self.allowed(task))
                res = name.split('.')[2]
                self.assertEqual(self.p._content_selected_keys['pack'],
                                 {('tv', 42, res, effect, '', 1, n) for n in (1, 2, 3)})

    def test_episode_already_in_library_is_deselected(self):
        self.episode(1)
        task = self.pack(0, 0, 0, name='Show.S01.1080p.WEB-DL.AAC2.0.H.264-UGDV')
        self.prepare()
        self.assertTrue(self.allowed(task))
        self.assertEqual(self.chosen(), [0, 1, 1])


if __name__ == '__main__':
    unittest.main()
