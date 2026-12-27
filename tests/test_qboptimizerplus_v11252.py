"""v1.12.52 整季包边传边下、大包按实际占用算空位、换种误判重核、有空位接着下、快速补位少查库的离线回归。"""

import json
from pathlib import Path
from unittest.mock import patch

from test_qboptimizerplus_v1121 import GIB
from test_qboptimizerplus_v1123 import SchedulingCase
from test_qboptimizerplus_v11217 import MIB
from test_qboptimizerplus_v11221 import TrialCase
from test_qboptimizerplus_v11230 import ContentCase
from test_qboptimizerplus_v11251 import RoundCase


class ReleaseTests(ContentCase):
    def test_version_matches_manifest(self):
        package = json.loads((Path(__file__).resolve().parents[1] / 'package.v2.json').read_text(encoding='utf-8'))
        plugin = package['QbOptimizerPlus']
        self.assertEqual(self.p.plugin_version, '1.12.52')
        self.assertEqual(plugin['version'], '1.12.52')
        self.assertEqual(next(iter(plugin['history'])), 'v1.12.52')


class UploadingPackTests(SchedulingCase):
    """整季包里一集移走上传时，只取消勾选这一集，其余集接着下。"""

    def setUp(self):
        super().setUp()
        self.plugin._enable_spool_guard = True
        self.sample(20)
        self.rows = [self.row('E1.mkv', download_hash='pack')]
        self.write_receipts()

    def pack(self, *progress, **fields):
        files = [self.file(f'E{i}.mkv', progress=value) for i, value in enumerate(progress or (1, .2, 0), 1)]
        moved = {row.src for row in self.rows}
        for file in files:
            path = self.root / file.name
            if file.progress and str(path) not in moved:
                (path if file.progress == 1 else path.with_name(path.name + '.!qB')).write_bytes(bytes(file.size))
        return self.new('pack', **(dict(state='downloading', files=files, progress=.4, downloaded=100, completed=100,
                                        time_active=60) | fields))

    def chosen(self):
        return [file.priority for file in self.files['pack']]

    def later(self, seconds=180, *receipts):
        self.advance(seconds)
        self.sample(20)
        self.write_receipts(*receipts)

    def paused_by_guard(self):
        return self.torrents['pack'].state == 'stoppedDL' and self.guard().get('guard_paused') is True

    def test_other_episodes_keep_downloading_until_the_upload_is_confirmed(self):
        self.pack()
        self.run_round()
        self.assertEqual((self.torrents['pack'].state, self.chosen()), ('downloading', [0, 1, 1]))
        self.assertEqual((self.guard()['unresolved'], self.guard()['states']['0']), ([0], 'UPLOAD_PENDING'))
        self.assertEqual(self.guard()['uploading_skipped'], [0])
        self.assertNotIn('guard_paused', self.guard())
        self.assertEqual(self.guard()['skipped'], [])
        self.later()
        self.run_round()
        self.assertEqual(self.qbc.torrents_file_priority.call_count, 1)
        self.later(180, self.receipt(self.rows[0]))
        self.run_round()
        self.assertEqual((self.torrents['pack'].state, self.chosen()), ('downloading', [0, 1, 1]))
        self.assertEqual((self.guard()['unresolved'], self.guard()['skipped']), ([], [0]))
        self.assertEqual(self.plugin.data['moved_synced_state']['qb']['pack']['moved'], [0])
        self.downloader.stop_torrents.assert_not_called()
        self.qbc.torrents_recheck.assert_not_called()

    def test_next_episode_can_join_while_the_first_is_still_uploading(self):
        self.pack(1, 1, 0)
        self.run_round()
        self.assertEqual(self.chosen(), [0, 1, 1])
        self.rows.append(self.row('E2.mkv', download_hash='pack', id=2))
        (self.root / 'E2.mkv').unlink()
        self.later()
        self.run_round()
        self.assertEqual((self.torrents['pack'].state, self.chosen()), ('downloading', [0, 0, 1]))
        self.assertEqual(self.guard()['uploading_skipped'], [0, 1])

    def test_slow_upload_falls_back_to_pausing_the_pack(self):
        self.pack()
        self.run_round()
        self.later(self.plugin.UPLOAD_KEEP_RUNNING_SECONDS + 1)
        self.run_round()
        self.assertTrue(self.paused_by_guard())
        self.later(180, self.receipt(self.rows[0]))
        self.run_round()
        self.assertEqual((self.torrents['pack'].state, self.guard()['skipped']), ('downloading', [0]))
        self.qbc.torrents_recheck.assert_not_called()

    def test_failed_upload_pauses_and_alerts(self):
        self.pack()
        self.run_round()
        self.later(180, self.receipt(self.rows[0], status='FAILED', task_status='FAILED', phase='FAILED'))
        self.run_round()
        self.assertTrue(self.paused_by_guard())
        self.assertTrue(self.guard()['alerted'])
        self.assertEqual(self.chosen(), [0, 1, 1])

    def test_frozen_upload_cache_pauses_the_pack(self):
        self.pack()
        self.sample(20, frozen=True)
        self.run_round()
        self.assertEqual((self.torrents['pack'].state, self.chosen()), ('stoppedDL', [1, 1, 1]))

    def test_last_episode_still_waits_for_the_upload(self):
        self.pack(1, 1)
        self.torrents['pack'].progress = .99
        self.run_round()
        self.assertTrue(self.paused_by_guard())
        self.assertEqual(self.chosen(), [1, 1])

    def test_unconfirmed_deselection_pauses_the_pack(self):
        self.pack()
        self.qbc.torrents_file_priority.side_effect = lambda **_: True
        self.run_round()
        self.assertTrue(self.paused_by_guard())
        self.assertEqual(self.chosen(), [1, 1, 1])

    def test_other_checks_still_treat_the_pack_as_uploading(self):
        self.pack()
        self.run_round()
        task = self.snapshot()[0]
        self.plugin._evidence_cache.clear()
        for refresh in (False, True):
            self.assertTrue(self.plugin._upload_blocked(self.downloader, task, refresh=refresh))
            self.assertFalse(self.plugin._download_blocked(self.downloader, task, refresh=refresh))
        self.assertTrue(self.plugin._upload_blocked(self.downloader, task, refresh=True, read_only=True))
        files = self.plugin._get_torrent_files(self.downloader, 'pack')
        self.assertFalse(self.plugin._recover_torrent(self.downloader, task, files, {}, set(), '', errored=False))
        self.assertFalse(self.plugin._delete_torrent(self.downloader, task, [task], '', record_only=True))
        self.assertIn('pack', self.torrents)
        self.qbc.torrents_recheck.assert_not_called()

    def test_any_other_doubt_keeps_the_old_pause(self):
        # 另一集也不见了、却没有整理记录：不能只当作在上传。
        self.pack(1, 1, .2)
        (self.root / 'E2.mkv').unlink()
        self.plugin.data['file_upload_guard'] = {'qb': {'pack': dict(
            added_on=self.torrents['pack'].added_on, states={'1': 'LOCAL_PRESENT'}, unresolved=[], skipped=[])}}
        self.run_round()
        self.assertTrue(self.paused_by_guard())
        self.assertEqual(self.chosen(), [1, 1, 1])

    def test_record_of_another_task_keeps_the_old_pause(self):
        self.pack()
        self.rows[0].download_hash = 'other'
        self.new('other', state='stoppedUP', progress=1, completed=100, files=[self.file('E1.mkv', progress=1)])
        self.run_round()
        self.assertEqual((self.torrents['pack'].state, self.chosen()), ('stoppedDL', [1, 1, 1]))

    def test_quick_round_does_not_change_the_selection(self):
        self.pack()
        self.plugin._quick_mode = True
        task = self.snapshot()[0]
        self.assertTrue(self.plugin._download_blocked(self.downloader, task, refresh=True))
        self.assertEqual(self.chosen(), [1, 1, 1])
        self.plugin._quick_mode = False
        self.plugin._protected_hashes.clear()
        self.assertFalse(self.plugin._download_blocked(self.downloader, task, refresh=True))
        self.plugin._quick_mode = True
        self.assertFalse(self.plugin._download_blocked(self.downloader, task, refresh=True))
        self.assertEqual(self.chosen(), [0, 1, 1])

    def test_pack_paused_earlier_resumes_before_the_upload_ends(self):
        self.pack()
        self.plugin.UPLOAD_KEEP_RUNNING_SECONDS = 0
        self.run_round()
        self.assertTrue(self.paused_by_guard())
        self.plugin.UPLOAD_KEEP_RUNNING_SECONDS = 900
        self.later()
        self.run_round()
        self.assertEqual((self.torrents['pack'].state, self.chosen()), ('downloading', [0, 1, 1]))
        self.assertNotIn('guard_paused', self.guard())

    def test_manual_pause_is_left_alone(self):
        self.pack(state='stoppedDL', tags='')
        self.run_round()
        self.assertEqual((self.torrents['pack'].state, self.chosen()), ('stoppedDL', [1, 1, 1]))


class FrozenReplacementTests(SchedulingCase):
    """换种时被误判成“不是同一部片”而冻结的种子，重新核对后放行。"""

    def frozen(self, name='Knot.2021.2160p.WEB-DL', files=None, **row):
        self.new('old', name='Knot.2021.1080p', files=[self.file('Knot.2021.1080p.mkv')])
        task = self.new('new', name=name, files=files or [self.file(f'{name}.mkv')])
        self.plugin.data['replacement_blocked'] = {'qb': {'new': dict(
            added_on=task.added_on, old_hash='old', old_added_on=self.torrents['old'].added_on, old_tmdb_id='42',
            seasons=[], episode_pairs=[], reason='media_mismatch') | row}}
        self.plugin._protected_hashes.add('new')
        return task

    def recheck(self):
        self.plugin._schedule_tables.pop('replacement_blocked', None)
        self.plugin._recheck_replacement_blocked(self.downloader, self.snapshot())
        return self.plugin.data['replacement_blocked']['qb'].get('new')

    def test_search_leaves_the_cached_media_untouched(self):
        self.media.names = ['X战警2', 'X2']

        def process(mediainfo, sites):
            mediainfo.names = []
            return []

        self.search.process.side_effect = process
        self.plugin._search_candidates(None, self.media, 'Knot.2021.1080p')
        self.search.process.assert_called_once()
        self.assertEqual(self.media.names, ['X战警2', 'X2'])

    def test_same_movie_is_released(self):
        self.frozen()
        self.assertIsNone(self.recheck())
        self.assertNotIn('new', self.plugin._protected_hashes)

    def test_same_movie_is_released_after_the_old_task_is_gone(self):
        self.frozen()
        self.torrents.pop('old')
        self.assertIsNone(self.recheck())

    def test_another_movie_stays_frozen_and_is_checked_every_six_hours(self):
        self.frozen()
        self.recognize.side_effect = lambda metainfo: (
            type(self.media)(**(vars(self.media) | {'tmdb_id': 43})) if '2160p' in metainfo.org_string else self.media)
        row = self.recheck()
        self.assertEqual((row['reason'], row['rechecked_at']), ('media_mismatch', self.clock.time()))
        self.recognize.side_effect = None
        self.assertIsNotNone(self.recheck())
        self.advance(self.plugin.REPLACEMENT_BLOCKED_RECHECK_SECONDS + 1)
        self.assertIsNone(self.recheck())

    def test_foreign_video_inside_the_task_keeps_it_frozen(self):
        self.frozen(files=[self.file('Knot.2021.2160p.mkv'), self.file('Another.2019.2160p.mkv')])
        self.assertIsNotNone(self.recheck())

    def test_series_needs_the_right_season_and_episodes(self):
        self.media.type = self.module.MediaType.TV
        pairs = [[1, 1], [1, 2]]
        for name, released in (('Knot.2021.S01.2160p', True), ('Knot.2021.S02.2160p', False)):
            with self.subTest(name=name):
                season = name.split('.')[2]
                self.frozen(name, [self.file(f'Knot.{season}E0{i}.2160p.mkv') for i in (1, 2)],
                            seasons=[1], episode_pairs=pairs)
                self.torrents.pop('old')
                self.assertEqual(self.recheck() is None, released)
        self.frozen('Knot.2021.S01.2160p', [self.file('Knot.S01E01.2160p.mkv')], seasons=[1], episode_pairs=pairs)
        self.torrents.pop('old')
        self.assertIsNotNone(self.recheck())


class InventoryReadTests(RoundCase):
    """盘点停着的半成品：读库次数不随任务数增加，快速补位沿用主轮的结论。"""

    def copies(self, count):
        self.p._enable_library_dup_guard = True
        self.p._enable_library_dup_auto_delete = True
        self.p._enable_library_dup_partial_clean = True
        keys = [f'dup{i}' for i in range(count)]
        for key in keys:
            self.partial(key, 10 * GIB, 5 * GIB, state='stoppedDL').name = f'{key}.2021.2160p'
            self.p._files_cache[key] = ('READY', [self.file(f'{key}.mkv', index=0, size=15 * GIB, progress=.6)])
        self.owned(*self.torrents.values())
        self.p._content_auto = set(keys)
        self.p._library_dup_confirmed = set(keys)
        self.p._library_dup_hashes = set(keys)
        self.p.save_data('library_dup_state', {'qb': {
            key: {'added_on': self.torrents[key].added_on, 'first_seen': self.clock.time() - 60} for key in keys}})

    def sunk(self):
        return self.p._owned_paused_sunk_inventory(self.snapshot())[1]

    def quick(self):
        self.p._quick_mode = True
        self.p._files_cache.clear()

    def test_reads_do_not_grow_with_the_number_of_tasks(self):
        reads = []
        for count in (2, 40):
            self.copies(count)
            self.sunk()
            original, calls = self.p.get_data, []
            with patch.object(self.p, 'get_data', side_effect=lambda *args: calls.append(args) or original(*args)):
                self.assertEqual(self.sunk(), 0)
            reads.append(len(calls))
        self.assertEqual(reads[0], reads[1])
        self.assertLess(reads[1], 10)

    def test_quick_round_keeps_the_verdict_of_the_main_round(self):
        self.copies(1)
        self.assertEqual(self.sunk(), 0)
        self.quick()
        self.assertEqual(self.sunk(), 0)
        # 用户取消勾选了一部分，已选大小跟着变，不再当成等着自动删。
        self.torrents['dup0'].size -= GIB
        self.assertGreater(self.sunk(), 0)

    def test_quick_round_without_a_verdict_still_counts(self):
        self.copies(1)
        self.quick()
        self.assertEqual(self.sunk(), 10 * GIB)

    def test_main_round_that_finds_a_manual_choice_drops_the_verdict(self):
        self.copies(1)
        self.sunk()
        self.p._files_cache['dup0'][1][0].priority = 0
        self.assertEqual(self.sunk(), 10 * GIB)
        self.quick()
        self.assertEqual(self.sunk(), 10 * GIB)

    def test_verdict_is_dropped_with_the_task(self):
        self.copies(2)
        self.sunk()
        self.torrents['dup0'].added_on += 1
        del self.torrents['dup1']
        self.p._prune_downloader_state('qb', self.snapshot())
        self.assertEqual(self.p._dup_clean_verdicts, {})


class SpareTrialTests(TrialCase):
    """老任务试速没达标：还有速度、空位又没人用就接着下，有人等着用才停下歇 6 小时。"""

    def setUp(self):
        super().setUp()
        self.p._min_disk_space_threshold = 20

    def step(self, budget=40, speed=.05):
        task = self.torrents['old']
        self.next_round(300)
        task.time_active += 300
        task.dlspeed = int(speed * MIB)
        task.downloaded += int(speed * MIB * 300)
        self.set_free_gb(budget + 20)
        self.schedule()
        return task.state

    def started(self, seeds=3, **fields):
        task = self.old(num_seeds=seeds, **fields)
        self.owned(task)
        self.set_free_gb(60)
        self.schedule()
        self.assertEqual(task.state, 'downloading')
        return task

    def cooled(self):
        return self.p._trial_cooling(self.torrents['old'])

    def logged(self, text):
        return any(text in str(call) for call in self.log.info.call_args_list)

    def test_task_that_still_moves_keeps_an_unused_slot(self):
        self.started()
        self.assertEqual([self.step() for _ in range(4)], ['downloading'] * 4)
        self.assertFalse(self.cooled())
        self.assertTrue(self.logged('空位也没人用，接着下 1 个'))
        # 一旦没了速度，照旧停下歇着。
        self.assertEqual([self.step(speed=0) for _ in range(4)][-1], 'stoppedDL')
        self.assertTrue(self.cooled())

    def test_task_without_speed_or_seeds_is_stopped(self):
        for label, seeds, speed in (('no_speed', 3, 0), ('no_seeds', 0, .05)):
            with self.subTest(label=label):
                self.tearDown()
                self.setUp()
                self.started(seeds=seeds, num_complete=5)
                self.assertEqual([self.step(speed=speed) for _ in range(3)][-1], 'stoppedDL')
                self.assertTrue(self.cooled())

    def test_task_makes_room_for_one_that_is_waiting(self):
        self.started()
        self.step()
        # 新来的 16G 放不进剩下的 8G，停掉慢的才放得下。
        self.fresh_new('new', 30, added_on=self.clock.time() - 60)
        self.assertEqual(self.step(budget=32), 'stoppedDL')
        self.assertTrue(self.cooled())

    def test_just_resumed_task_makes_room_for_an_older_waiting_one(self):
        self.started()
        self.step()
        # 刚恢复的 15 分钟内占着位置，等着的 30G 放不进剩下的 20G；停掉它就放得下。
        waiting = self.partial('waiting', 2 * GIB, 30 * GIB, added_on=self.clock.time() - 36 * 3600, num_seeds=5)
        self.owned(self.torrents['old'], waiting)
        self.assertEqual(self.step(budget=32), 'stoppedDL')
        self.assertTrue(self.cooled())
        self.next_round(180)
        self.schedule()
        self.assertEqual(waiting.state, 'downloading')

    def test_two_slow_tasks_make_room_together(self):
        """两个慢任务单独让位都不够，合起来就够时，一起停下让位，不能让后面的一直等。"""
        tasks = [self.old(key, num_seeds=3) for key in ('old', 'old2')]
        self.owned(*tasks)
        self.set_free_gb(100)
        for _ in range(2):
            self.schedule()
        self.assertEqual([t.state for t in tasks], ['downloading'] * 2)

        def step(budget):
            self.next_round(300)
            for task in tasks:
                task.time_active += 300
                task.dlspeed = int(.05 * MIB)
                task.downloaded += int(.05 * MIB * 300)
            self.set_free_gb(budget + 20)
            self.schedule()
            return [t.state for t in tasks]

        # 没人等的时候，两个都接着下。
        self.assertEqual([step(60) for _ in range(3)], [['downloading'] * 2] * 3)
        waiting = self.partial('waiting', 2 * GIB, 34 * GIB, added_on=self.clock.time() - 36 * 3600, num_seeds=5)
        self.owned(*tasks, waiting)
        self.assertEqual(step(40), ['stoppedDL'] * 2)
        self.next_round(180)
        self.schedule()
        self.assertEqual(waiting.state, 'downloading')

    def test_over_budget_stops_it_as_before(self):
        self.started()
        self.step()
        # 空间变少，已选的超出预算：空位再没人用也要停。
        self.assertEqual(self.step(budget=6), 'stoppedDL')

    def test_task_too_big_for_the_room_does_not_push_it_out(self):
        self.started()
        self.step()
        self.fresh_new('huge', 90, added_on=self.clock.time() - 60)
        self.assertEqual(self.step(budget=40), 'downloading')
        self.assertFalse(self.cooled())

    def test_tight_disk_stops_it_as_before(self):
        self.started()
        self.step()
        for i in range(2):
            task = self.partial(f's{i}', 60 * GIB, 60 * GIB, added_on=self.clock.time() - 40 * 3600)
            self.mark_slow(task, .01)
            self.owned(self.torrents['old'], *(self.torrents[f's{j}'] for j in range(i + 1)))
        self.assertEqual(self.step(budget=30), 'stoppedDL')


class PackRoomTests(TrialCase):
    """新的整季包比总预算小、却放不进空位时，也按边下边搬实际占的几集算，不再等整包大小的空位。"""

    def setUp(self):
        super().setUp()
        self.p._min_disk_space_threshold = 20
        self.set_free_gb(60)
        # 总预算 40G，在跑的占掉 30G，还剩 10G。
        self.running = self.partial('running', 2 * GIB, 30 * GIB, state='downloading', dlspeed=20 * MIB, num_seeds=9,
                                    time_active=1800, added_on=self.clock.time() - 7200)
        self.p._schedule_entries('speed_ema_meta')['running'] = self.entry(self.running, ema=20.0, active_ema=20.0)

    def pack(self, key='pack', episodes=12, size=2, **fields):
        task = self.fresh_new(key, episodes * size, **(dict(
            seq_dl=True, content_path=str(self.root / key), num_complete=8, num_seeds=8) | fields))
        self.files[key] = [self.file(f'{key}/{key}.S01E{i:02d}.mkv', size=size * GIB, index=i - 1)
                           for i in range(1, episodes + 1)]
        return task

    def test_pack_smaller_than_the_budget_starts_in_the_room_left(self):
        pack = self.pack()
        self.schedule()
        self.assertEqual((pack.state, self.running.state), ('downloading', 'downloading'))
        self.assertEqual(self.p._pack_preflights, {'pack'})

    def test_same_size_that_cannot_be_moved_piece_by_piece_keeps_waiting(self):
        for label, change in (('single_file', lambda t: self.files.__setitem__(t.hash, [
                self.file('pack.mkv', size=24 * GIB, index=0)]) or setattr(t, 'content_path', str(self.root / 'pack.mkv'))),
                              ('not_sequential', lambda t: setattr(t, 'seq_dl', False))):
            with self.subTest(label=label):
                self.tearDown()
                self.setUp()
                task = self.pack()
                change(task)
                self.schedule()
                self.assertEqual((task.state, self.running.state), ('stoppedDL', 'downloading'))

    def test_pack_that_fits_as_a_whole_needs_no_extra_check(self):
        pack = self.pack(episodes=4)
        self.schedule()
        self.assertEqual(pack.state, 'downloading')
        self.assertEqual(self.p._pack_preflights, set())

    def test_three_episodes_that_do_not_fit_still_wait(self):
        pack = self.pack(episodes=6, size=5)
        self.schedule()
        self.assertEqual((pack.state, self.running.state), ('stoppedDL', 'downloading'))
