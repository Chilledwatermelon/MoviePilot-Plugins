"""v1.12.49 跳过集的公共分块碎片、快速补位重复试启动的离线回归。"""

import json
from pathlib import Path
from unittest.mock import patch

from test_qboptimizerplus_v1121 import GIB
from test_qboptimizerplus_v11230 import ContentCase
import test_qboptimizerplus_v11234 as previous


class ReleaseTests(ContentCase):
    def test_version_matches_manifest(self):
        package = json.loads((Path(__file__).resolve().parents[1] / 'package.v2.json').read_text(encoding='utf-8'))
        plugin = package['QbOptimizerPlus']
        self.assertEqual(self.p.plugin_version, '1.12.49')
        self.assertEqual(plugin['version'], '1.12.49')
        self.assertEqual(next(iter(plugin['history'])), 'v1.12.49')


class FinishedNeighborTests(ContentCase):
    """第 1 集已入库而跳过，只带一点和第 2 集共用分块的碎片。第 2 集下完并取消勾选后，后面的集仍要能继续下。"""

    pack = previous.SeasonPackTests.pack
    cover = previous.SeasonPackTests.cover
    allow = previous.SeasonPackTests.allow
    skipped = previous.SeasonPackTests.skipped

    def setUp(self):
        super().setUp()
        self.task = self.pack(episodes=('01', '02', '03', '04'))
        self.cover()
        self.prepare()
        self.assertTrue(self.allow(self.task))
        self.assertEqual(set(self.skipped()), {'0'})
        self.first, self.second, self.third, self.fourth = self.files['pack']
        self.first.progress = .0007
        self.second.progress, self.second.priority = 1, 0
        self.third.progress = .1
        self.task.progress = .28
        self.qbc.torrents_file_priority.reset_mock()

    def next_round(self):
        self.advance(180)
        self.prepare()

    def restore(self, targets=None):
        return self.p._restore_season_pack_skipped_files(
            self.downloader, self.task, targets or {}, self.clock.now + 5)

    def chosen(self, key):
        return [f.priority for f in self.files[key]]

    def assertProtected(self):
        self.assertIn('pack', self.p._protected_hashes)
        self.assertIn('pack', self.p._content_dup_unknown)
        self.assertIn('0', self.skipped())
        self.qbc.torrents_file_priority.assert_not_called()

    def test_pack_can_continue_and_skipped_episode_stays_skipped(self):
        for _ in range(2):
            self.next_round()
            self.assertNotIn('pack', self.p._content_dup_unknown)
            self.assertNotIn('pack', self.p._protected_hashes)
            self.assertTrue(self.allow(self.task))
        self.assertEqual(set(self.skipped()), {'0'})
        self.assertEqual(self.chosen('pack'), [0, 0, 1, 1])
        self.qbc.torrents_file_priority.assert_not_called()

    def test_neighbor_without_finished_download_still_protects(self):
        for fields in (dict(progress=0), dict(progress=.5), dict(progress=.999), dict(size=0), dict(progress=None),
                       dict(progress=float('nan')), dict(progress=1.5)):
            with self.subTest(fields=fields), patch.multiple(self.second, **fields):
                self.next_round()
                self.assertProtected()

    def test_finished_file_that_is_not_adjacent_still_protects(self):
        self.second.progress = 0
        self.third.progress, self.third.priority = 1, 0
        self.next_round()
        self.assertProtected()

    def test_skipped_episode_returns_after_library_copy_is_gone(self):
        self.next_round()
        self.assertTrue(self.restore())
        self.assertFalse(self.skipped())
        self.assertEqual(self.chosen('pack'), [6, 0, 1, 1])

    def test_neighbor_changed_before_restoring_blocks_the_write(self):
        self.next_round()
        before = self.p._get_torrent_files(self.downloader, 'pack', force_refresh=True)
        self.second.progress = 0
        after = self.p._get_torrent_files(self.downloader, 'pack', force_refresh=True)
        with patch.object(self.p, '_fresh_pack_files', side_effect=[before, after]):
            self.assertFalse(self.restore())
        self.assertProtected()

    def test_other_version_takes_turns_and_never_shares_an_episode(self):
        twin = self.auto('twin', name='Show.S01.2160p.WEB-DL', kind='tv',
                         files=[self.file(f'Show.S01E0{i}.2160p.WEB-DL.mkv') for i in (1, 2, 3, 4)])
        self.records['twin'].seasons, self.records['twin'].episodes = 'S01', ''
        self.cover(2)
        # 这一版在下：另一版整包等着，勾选不动。
        self.task.state = 'downloading'
        self.next_round()
        self.assertFalse(self.allow(twin))
        self.assertEqual(self.p._last_start_reason, 'sibling_dup')
        self.assertEqual(self.chosen('twin'), [1, 1, 1, 1])
        # 两版都停着：另一版只能下这一版还没碰过的第 4 集。
        self.task.state = 'stoppedDL'
        self.next_round()
        self.assertTrue(self.allow(twin))
        self.assertEqual(self.chosen('twin'), [0, 0, 0, 1])
        # 另一版在下：这一版只下自己的第 3 集。另一版停下后，第 4 集回到这一版。
        twin.state = 'downloading'
        self.next_round()
        self.assertTrue(self.allow(self.task))
        self.assertEqual(self.chosen('pack'), [0, 0, 1, 0])
        twin.state = 'stoppedDL'
        self.next_round()
        self.assertEqual(self.chosen('pack'), [0, 0, 1, 1])
        self.assertEqual(set(self.skipped()), {'0'})

    def test_cleanup_of_stalled_packs_keeps_the_strict_rule(self):
        self.assertFalse(self.p._zombie_files_eligible(
            self.p._get_torrent_files(self.downloader, 'pack', force_refresh=True)))


class QuickRefillNoEpisodeTests(ContentCase):
    """认不出集号的剧集必定启动失败，快速补位不该每轮都去试。"""

    def setUp(self):
        super().setUp()
        # 运行锁是固定路径的文件锁，换成本用例自己的，免得同时在跑的其他测试进程占着它。
        self.module.open = lambda path, *args, **kwargs: open(
            self.root / 'run.lock' if path == '/tmp/qboptimizerplus.lock' else path, *args, **kwargs)
        self.p._enabled = self.p._enable_spool_guard = self.p._enable_download_threshold = True
        self.p._enable_unkeyed_file_rescue = True
        self.qbc.app_preferences.return_value = {'add_stopped_enabled': True}
        self.sample(100)
        self.p.data['backlog_drain_state'] = {'qb': True}
        name = 'Scream.Night.20261205.2160p.WEB-DL.H265'
        self.night = self.auto('night', name, kind='tv', tmdb=77, tags='MoviePilot', size=GIB,
                               files=[self.file(name + '.mkv', size=GIB)])
        self.records['night'].seasons = self.records['night'].episodes = ''

    def movie(self):
        return self.auto('movie', tags='MoviePilot', size=GIB, files=[self.file('Knot.2021.2160p.mkv', size=GIB)])

    def refill(self):
        """返回（启动数，真正去试启动的任务，本轮统计）。"""
        with patch.object(self.p, '_start_guarded', wraps=self.p._start_guarded) as start:
            started = self.p.quick_refill()
        line = [str(c.args[0]) for c in self.log.info.call_args_list if '【快速补位】{' in str(c.args[0])][-1]
        return started, [c.args[1].hash for c in start.call_args_list], json.loads(line.split('】', 1)[1])

    def test_only_startable_task_is_tried(self):
        self.movie()
        started, tried, stats = self.refill()
        self.assertEqual((started, tried), (1, ['movie']))
        self.assertEqual(stats['rejected'], {})
        self.assertEqual(stats['candidates'], 1)
        self.downloader.start_torrents.assert_called_once_with(ids=['movie'])

    def test_low_disk_round_builds_candidates_twice_and_never_tries_it(self):
        self.p._fresh_fast_track = True
        self.p._get_free_space_gb.return_value = 100
        with patch.object(self.p, '_owned_paused_sunk_inventory', return_value=(40 * GIB, 40 * GIB, 1)), \
                patch.object(self.p, '_build_refill_candidates', wraps=self.p._build_refill_candidates) as build:
            _, tried, stats = self.refill()
        self.assertEqual(stats['disk_recovery']['mode'], 'soft')
        self.assertEqual(build.call_count, 2)
        self.assertEqual(tried, [])
        self.assertEqual(stats['rejected'], {})

    def test_starts_again_once_episode_is_recognised(self):
        self.assertEqual(self.refill()[:2], (0, []))
        self.assertTrue(self.p._awaiting_episode_number('night'))
        self.records['night'].seasons, self.records['night'].episodes = 'S01', 'E05'
        self.advance(60)
        self.sample(100)
        self.prepare()
        self.assertFalse(self.p._awaiting_episode_number('night'))
        self.clock.sleep(60)
        self.sample(100)
        self.assertEqual(self.refill()[:2], (1, ['night']))

    def test_condition_matches_start_check(self):
        self.prepare()
        self.assertTrue(self.p._awaiting_episode_number('night'))
        self.assertFalse(self.p._content_start_allowed(self.downloader, self.night, self.clock.now + 5))
        self.assertEqual(self.p._last_start_reason, 'no_episode')
        key = ('tv', 77, '2160p', 'SDR', '', 1, 5)
        for change in (patch.dict(self.p._content_selected_keys, night={key}),
                       patch.dict(self.p._content_unexpanded_seasons, night={(77, '2160p', 'SDR', 1)}),
                       patch.dict(self.p._content_rescued_specs, night=('no_res_tv', (77, frozenset()))),
                       patch.object(self.p, '_content_auto', set())):
            with change:
                self.assertFalse(self.p._awaiting_episode_number('night'))
        self.assertFalse(self.p._awaiting_episode_number('missing'))
