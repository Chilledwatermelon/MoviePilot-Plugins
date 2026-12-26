"""v1.12.50 换种接手、同目录并行、720p 防重、慢种保留与老大包轮转的离线回归。"""

import json
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_qboptimizerplus_v1121 import GIB
from test_qboptimizerplus_v1127 import SchedulingReplay
from test_qboptimizerplus_v11217 import MIB
from test_qboptimizerplus_v11220 import HOUR, ZombieCase
from test_qboptimizerplus_v11221 import TrialCase
from test_qboptimizerplus_v11230 import ContentCase
from test_qboptimizerplus_v11248 import LibraryFolderCase


class ReleaseTests(ContentCase):
    def test_version_matches_manifest(self):
        package = json.loads((Path(__file__).resolve().parents[1] / 'package.v2.json').read_text(encoding='utf-8'))
        plugin = package['QbOptimizerPlus']
        self.assertEqual(self.p.plugin_version, '1.12.50')
        self.assertEqual(plugin['version'], '1.12.50')
        self.assertEqual(next(iter(plugin['history'])), 'v1.12.50')


class TakeoverCase(ZombieCase):
    """停滞的旧种换到了同一份文件：两个任务写的是同一个路径。"""

    def setUp(self):
        super().setUp()
        self.p._qb_add_stopped = True
        self.mature(size=8 * GIB)
        self.new_task(state='stoppedDL', tags='MoviePilot')
        self.files['new'][0].name = self.files['old'][0].name
        self.new.content_path = self.old.content_path
        self.p._ownership_torrents = list(self.torrents.values())

    def reconcile(self):
        return self.p._reconcile_replacement_pending(self.downloader, 'qb', only_zombie=True)['old']


class TakeoverTests(TakeoverCase):
    """留新种，只移除旧种的记录，已下的文件留给新种接着用。"""

    def assertTakenOver(self, result):
        self.assertEqual(result['status'], 'replaced', result)
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='old')
        self.assertEqual(set(self.torrents), {'new'})
        self.assertTrue(self.paths[0].exists())
        self.assertFalse(self.p.data['replacement_pending'])
        self.assertIsNone(self.persisted_intent())

    def assertBothKept(self):
        self.qbc.torrents_delete.assert_not_called()
        self.assertEqual(set(self.torrents), {'old', 'new'})
        self.assertTrue(self.paths[0].exists())
        self.assertIn('old', self.p.data['replacement_pending'])

    def test_old_record_removed_and_partial_data_kept(self):
        # 就算核对结果说文件可以删，接手时也只移除记录。
        with patch.object(self.p, '_can_delete_files', return_value=True):
            self.assertTakenOver(self.reconcile())

    def test_delete_quota_of_stalled_tasks_is_not_needed(self):
        self.p._zombie_deletes_this_run = self.p._zombie_clean_max_per_round
        self.assertTakenOver(self.reconcile())
        self.assertEqual(self.p._zombie_deletes_this_run, self.p._zombie_clean_max_per_round)

    def test_old_task_that_moves_again_is_kept(self):
        for fields in (dict(dlspeed=MIB, state='downloading'), dict(completed=self.old.completed + MIB),
                       dict(last_activity=self.clock.now)):
            with self.subTest(fields=fields), patch.multiple(self.old, **fields):
                self.reconcile()
                self.assertBothKept()

    def test_other_size_or_unknown_files_are_no_takeover(self):
        takes_over = lambda: self.p._replacement_takes_over(self.downloader, self.old, self.entry)
        self.assertTrue(takes_over())
        with patch.object(self.files['new'][0], 'size', 9 * GIB):
            self.p._files_cache.clear()
            self.assertFalse(takes_over())
            self.reconcile()
            self.assertBothKept()
        for key in ('old', 'new'):
            with self.subTest(key=key), patch.dict(self.files, {key: []}):
                self.p._files_cache.clear()
                self.assertFalse(takes_over())
        self.p._files_cache.clear()
        self.assertFalse(self.p._replacement_takes_over(self.downloader, self.old, dict(self.entry, new_hash='')))

    def test_new_task_with_more_files_takes_over_but_with_fewer_does_not(self):
        extra = self.file('old/Sample.mkv', size=MIB)
        self.files['new'].append(extra)
        self.assertTrue(self.p._replacement_takes_over(self.downloader, self.old, self.entry))
        self.files['old'].append(extra)
        self.files['new'].pop()
        self.p._files_cache.clear()
        self.assertFalse(self.p._replacement_takes_over(self.downloader, self.old, self.entry))


class TakeoverStartTests(TakeoverCase, SchedulingReplay):
    def torrent(self, key='old', *args, **fields):
        # 停滞判断会记下内容路径，建任务时就要给对。
        fields.setdefault('content_path', str(self.root / 'old'))
        return super().torrent(key, *args, **fields)

    def test_new_task_starts_right_after_takeover(self):
        self.p._enable_moved_clean = True
        self.snapshot()
        self.assertEqual(self.reconcile()['status'], 'replaced')
        self.metrics()
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['new'])
        self.assertEqual(set(self.torrents), {'new'})
        self.assertTrue(self.paths[0].exists())

    def test_takeover_aborts_when_old_moves_in_initial_or_final_snapshot(self):
        for when in ('initial', 'final'):
            with self.subTest(when=when):
                self.setUp()
                self.snapshot()
                method = '_deletion_snapshot' if when == 'final' else '_zombie_verify_old'
                orig = getattr(self.p, method)

                def mutate(*args, **kwargs):
                    if when == 'final':
                        self.old.last_activity = self.clock.now
                    ret = orig(*args, **kwargs)
                    if when == 'initial':
                        self.old.state = 'downloading'
                        self.old.dlspeed = MIB
                        self.old.last_activity = self.clock.now
                    return ret

                with patch.object(self.p, method, side_effect=mutate):
                    result = self.reconcile()
                self.assertEqual(result['status'], 'pending')
                self.qbc.torrents_delete.assert_not_called()
                self.assertTrue(self.paths[0].exists())

    def test_takeover_rejects_unselected_or_renamed_new_files(self):
        self.files['new'][0].priority = 0
        self.files['new'].append(self.file('old/Knot.2021.alt.mkv', size=8 * GIB))
        self.snapshot()
        self.assertEqual(self.reconcile()['status'], 'pending')
        self.qbc.torrents_delete.assert_not_called()
        self.setUp()
        self.snapshot()
        orig = self.p._zombie_verify_old

        def rename_after(*args, **kwargs):
            ret = orig(*args, **kwargs)
            self.files['new'][0].name = 'old/Knot.2021.renamed.mkv'
            return ret

        with patch.object(self.p, '_zombie_verify_old', side_effect=rename_after):
            self.assertEqual(self.reconcile()['status'], 'pending')
        self.qbc.torrents_delete.assert_not_called()

    def test_takeover_requires_startable_new_and_starts_in_shared_folder_and_cleans_state(self):
        for mutate in (
            lambda: setattr(self.new, 'tags', ''),
            lambda: setattr(self.new, 'time_active', 50),
            lambda: setattr(self.new, 'state', 'checkingDL'),
            lambda: self.p._protected_hashes.add('new'),
        ):
            self.setUp()
            mutate()
            self.snapshot()
            self.assertEqual(self.reconcile()['status'], 'pending')
            self.qbc.torrents_delete.assert_not_called()

        self.setUp()
        self.torrent('done', name='Other', files=[self.file('old/other.mkv', progress=1)],
                     state='stoppedUP', tags='MoviePilot,已整理', progress=1, downloaded=1000,
                     completed=1000, completion_on=1, time_active=900)
        (self.root / 'old' / 'other.mkv').write_bytes(bytes(1000))
        self.p.data['content_in_flight_reservations'] = {'qb': {'old': dict(sig=['old', self.old.added_on], gen=1)}}
        self.snapshot()
        self.assertEqual(self.reconcile()['status'], 'replaced')
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='old')
        self.assertNotIn('old', self.p.data.get('content_in_flight_reservations', {}).get('qb', {}))
        self.assertNotIn('old', self.p.data.get('zombie_stall_state', {}).get('qb', {}))
        self.metrics()
        self.schedule()
        self.assertEqual(self.new.state, 'downloading')
        self.assertNotIn('new', self.p._backoff_entries())

    def test_takeover_blocks_late_peer_migration_rename_priority_change_and_corrupt_receipt(self):
        for mode in ('move-existing', 'rename-idle', 'new-priority'):
            with self.subTest(mode=mode):
                self.setUp()
                other = self.root / 'Else'
                other.mkdir()
                (other / 'old').mkdir()
                moved = mode == 'move-existing'
                peer_root = other if moved else self.root
                peer = self.torrent(
                    'peer', name='Other', save_path=str(peer_root), content_path=str(peer_root / 'old'),
                    files=[self.file(self.files['new'][0].name if moved else 'old/other.mkv', progress=.5, size=8 * GIB)],
                    state='downloading' if moved else 'stoppedDL', tags='MoviePilot', progress=.5,
                    downloaded=4 * GIB, completed=4 * GIB, dlspeed=MIB if moved else 0, time_active=900, size=8 * GIB)
                self.snapshot()
                orig = self.p._deletion_snapshot

                def mutate(*args, **kwargs):
                    if mode == 'move-existing':
                        peer.save_path = str(self.root)
                        peer.content_path = self.new.content_path
                    elif mode == 'rename-idle':
                        self.files['peer'][0].name = self.files['new'][0].name
                    elif mode == 'new-priority':
                        self.files['new'][0].priority = 0
                    return orig(*args, **kwargs)

                with patch.object(self.p, '_deletion_snapshot', side_effect=mutate):
                    self.assertEqual(self.reconcile()['status'], 'pending')
                self.qbc.torrents_delete.assert_not_called()

        # 残缺接手凭证（缺少 old_hash / old_added_on / ts）不得放行未启动新种认领本地文件
        self.setUp()
        self.torrent('done', name='Other', files=[self.file('old/other.mkv', progress=1)],
                     state='stoppedUP', tags='MoviePilot,已整理', progress=1, downloaded=1000,
                     completed=1000, completion_on=1, time_active=900)
        (self.root / 'old' / 'other.mkv').write_bytes(bytes(1000))
        self.snapshot()
        self.assertEqual(self.reconcile()['status'], 'replaced')
        row = self.p._schedule_entries('replacement_takeover_receipts')['new']
        for k in ('old_hash', 'old_added_on', 'ts'):
            row.pop(k, None)
        self.metrics()
        self.schedule()
        self.assertEqual(self.new.state, 'stoppedDL')
        self.assertEqual(self.p._backoff_entries().get('new', {}).get('reason'), 'path_conflict')


class HigherResolutionTests(LibraryFolderCase):
    """库里有更清晰的同一集或同一部电影时，720p 也算已有。其他分辨率之间仍各留各的。"""

    def movie(self, res, **fields):
        return self.auto('film', name=f'Film.1991.{res}.BluRay', tmdb=43, **fields)

    def episode(self, res, number=1):
        self.auto('one', name=f'Show.S01E{number:02d}.{res}.WEB-DL', kind='tv')
        self.records['one'].seasons, self.records['one'].episodes = 'S01', f'E{number:02d}'

    def library_movie(self, res):
        name = f'Film (1991) - {res}.mkv'
        self.put(self.film, name)
        self.imported(self.film / name, kind='movie', tmdb=43)

    def test_movie_pairs(self):
        for have, want, expected in (('1080p', '720p', True), ('2160p', '720p', True), ('720p', '720p', True),
                                     ('720p', '1080p', False), ('480p', '720p', False), ('1080p', '480p', False),
                                     ('2160p', '1080p', False), ('1080p', '2160p', False)):
            with self.subTest(have=have, want=want):
                self.rows.clear()
                for path in self.film.glob('*'):
                    path.unlink()
                self.library_movie(have)
                self.movie(want)
                self.advance(self.p.LIBRARY_DIR_SCAN_TTL + 1)
                self.assertEqual(self.prepare(), {'film'} if expected else set())
                self.torrents.clear()

    def test_episode_known_only_from_the_folder(self):
        names = [f'Season 1/Show (2025) - S01E{n:02d} - 1080p.mkv' for n in (1, 2)]
        self.put(self.show, *names)
        self.imported(self.show / names[1], seasons='S01', episodes='E02')
        self.episode('720p')
        self.assertEqual(self.prepare(), {'one'})
        self.episode('720p', 3)
        self.advance(60)
        self.assertFalse(self.prepare())

    def test_pack_downloads_only_what_is_missing_in_any_better_version(self):
        names = [f'Season 1/Show (2025) - S01E{n:02d} - {res}.mkv' for n, res in ((1, '1080p'), (2, '2160p'))]
        self.put(self.show, *names)
        for n, name in enumerate(names, 1):
            self.imported(self.show / name, seasons='S01', episodes=f'E{n:02d}')
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        task = self.pack(res='720p', state='stoppedDL')
        self.assertFalse(self.prepare())
        self.assertTrue(self.p._content_start_allowed(self.downloader, task, self.clock.now + 5))
        self.assertEqual([f.priority for f in self.files['pack']], [0, 0, 1, 1])
        self.put(self.show, *(f'Season 1/Show (2025) - S01E{n:02d} - 1080p.mkv' for n in (3, 4)))
        self.advance(self.p.LIBRARY_DIR_SCAN_TTL + 1)
        self.assertEqual(self.prepare(), {'pack'})

    def test_switch_off_keeps_versions_apart(self):
        self.library_movie('1080p')
        self.movie('720p')
        self.p._dedupe_movie_by_resolution = False
        self.assertFalse(self.prepare())
        key = ('tv', 42, '720p', 'SDR', '', 1, 1)
        self.p._dedupe_tv_by_resolution = False
        self.assertEqual(self.p._expand_library_version_keys(key), (key,))

    def test_better_copy_never_confirms_the_file_of_this_task(self):
        task = self.movie('720p')
        key = ('movie', 43, '720p', 'SDR', '')
        for res, expected in (('1080p', False), ('720p', True)):
            with self.subTest(res=res):
                self.library_movie(res)
                self.advance(self.p.LIBRARY_DIR_SCAN_TTL + 1)
                self.assertEqual(self.prepare(), {'film'})
                self.assertIs(bool(self.p._guard_library_file_confirmed(
                    task, self.files['film'][0], {key}, self.p._content_targets, self.p._content_target_ts,
                    self.clock.now + 5)), expected)

    def test_better_copy_is_no_proof_that_this_task_was_imported(self):
        for key in (('tv', 42, '720p', 'SDR', '', 1, 1), ('movie', 43, '720p', 'SDR', '')):
            with self.subTest(key=key):
                own = self.p._expand_library_version_keys(key, higher_res=False)
                self.assertEqual({k[2] for k in own}, {'720p'})
                self.assertEqual({k[2] for k in self.p._expand_library_version_keys(key)},
                                 {'720p', '1080p', '1080i', '2160p', '2160i', '4320p', '4320i'})
                self.assertEqual({k[2] for k in self.p._lookup_target_keys(None, key, higher_res=False)}, {'720p'})


class PlanCase(TrialCase):
    def plan(self, items, *, slow=(), budget=60, moving=(), running=None, refuse=(), slots=None, **options):
        """items 每项是（任务，剩余 GB）。slow 默认都在跑，其余默认是等着首次启动的新种。"""
        items = [(key, int(gib * GIB), 1) for key, gib in items]
        slow = set(slow)
        running = slow if running is None else set(running)
        waiting = {key for key, _, _ in items} - running
        defaults = dict(items=items, budget=budget * GIB, forced=set(), slow=slow, blocked=set(), wait_credit={},
                        switch_ts={}, probe_candidates=[], new_hashes=waiting - slow, waiting_slow=set(),
                        active_slow=slow, running_hashes=running, moving=frozenset(moving),
                        start_paths={key: ['/' + key] for key in waiting}, can_resume=lambda key: key not in refuse)
        self.p._fair_round = 1
        with patch.object(self.p, '_admission_slots', return_value=15 if slots is None else slots):
            return self.p._drain_select(**(defaults | options))['chosen']


class SlowKeepTests(PlanCase):
    """慢种的 35% 限额只在真有普通任务等空位时才生效，正在下、有速度的有空位就不停。"""

    def setUp(self):
        super().setUp()
        # 限额只在高积压时有，这里等着的任务再少也保持高积压。
        self.p.BACKLOG_DRAIN_EXIT = -1

    def test_refused_task_does_not_keep_the_limit(self):
        items = [('slow', 30), ('new', 10)]
        self.assertEqual(self.plan(items, slow={'slow'}, refuse={'new'}), {'slow'})
        # 路径和已选任务冲突的同样启动不了。
        paths = {'new': ['/same'], 'twin': ['/same']}
        self.assertEqual(self.plan([*items, ('twin', 5)], slow={'slow'}, start_paths=paths) - {'new', 'twin'}, {'slow'})

    def test_same_folder_or_same_episode_as_a_chosen_task_is_a_refusal(self):
        items = [('slow', 30), ('first', 5), ('new', 10)]
        self.assertEqual(self.plan(items, slow={'slow'}, forced={'first'},
                                   start_paths={'first': ['/same'], 'new': ['/same']}), {'slow', 'first'})
        # 同一集已有别的版本在下，大慢种也不用等它。
        with patch.dict(self.p._content_tasks, new=SimpleNamespace(hash='new')), \
                patch.object(self.p, '_owners_block_content', return_value=True):
            self.assertEqual(self.plan(items, slow={'slow'}, running={'slow', 'first'}), {'slow', 'first'})
            self.assertEqual(self.plan([('old', 12), ('first', 5), ('new', 10)], slow={'old'}, running={'first'},
                                       slow_probe_old={'old'}), {'old', 'first'})

    def test_real_waiting_task_keeps_the_limit_for_slow_without_speed(self):
        # 名额用完、新种还在等：没速度的受 35% 限制，有速度的只要放得下就留。
        items = [('slow', 30), ('new', 10)]
        self.assertEqual(self.plan(items, slow={'slow'}, slots=0), set())
        self.assertEqual(self.plan(items, slow={'slow'}, slots=0, moving={'slow'}), {'slow'})
        self.assertEqual(self.plan([('slow', 20), ('new', 10)], slow={'slow'}, slots=0), {'slow'})
        self.assertEqual(self.plan([('slow', 70), ('new', 10)], slow={'slow'}, slots=0, moving={'slow'}), set())

    def test_new_task_always_goes_first(self):
        self.assertEqual(self.plan([('slow', 30), ('new', 10)], slow={'slow'}, budget=35, moving={'slow'}), {'new'})
        self.assertEqual(self.plan([('slow', 25), ('new', 10)], slow={'slow'}, budget=35, moving={'slow'}),
                         {'new', 'slow'})

    def test_exhausted_thaw_slots_are_not_a_refusal(self):
        self.p._spool_thaw_slots = 1
        items = [('slow', 30), ('a', 5), ('b', 5)]
        self.assertNotIn('slow', self.plan(items, slow={'slow'}))
        self.p._spool_thaw_slots = None
        self.assertEqual(self.plan(items, slow={'slow'}), {'slow', 'a', 'b'})

    def running_slow(self, speed, key='slow', left=30, slow=True, **fields):
        task = self.partial(key, 4 * GIB, left * GIB, **(dict(
            state='downloading', time_active=3600, dlspeed=int(speed * MIB), num_seeds=2,
            added_on=self.clock.time() - 36 * HOUR) | fields))
        self.mark_slow(task, speed)
        if not slow:
            self.p._schedule_entries('slow_backlog_state').pop(key)
        return task

    def test_speed_decides_who_stays_while_an_ordinary_task_cools_down(self):
        self.budget(60)
        middle = self.partial('middle', 10 * GIB, 5 * GIB)
        self.owned(middle)
        for average, current, stays in ((.09, .09, False), (.11, .11, True), (.3, 0, True), (.02, .3, True)):
            with self.subTest(average=average, current=current):
                self.next_round(1800)
                self.p.data['threshold_switch'] = {'middle': dict(action='pause', ts=self.clock.time() - 100)}
                slow = self.running_slow(average)
                slow.dlspeed = int(current * MIB)
                self.schedule()
                self.assertEqual(slow.state, 'downloading' if stays else 'stoppedDL')
                middle.state = 'stoppedDL'
                self.owned(middle)

    def states_after(self, *resumed, budget):
        """resumed 是 10 分钟前刚启动的任务，越靠后越晚。另有一个普通任务刚停不久，限额因此生效。"""
        now = self.clock.time()
        self.partial('middle', 10 * GIB, 5 * GIB)
        self.owned(*(task for task in self.torrents.values() if task.state == 'stoppedDL' and task.progress))
        self.p.data['threshold_switch'] = {'middle': dict(action='pause', ts=now - 100)} | {
            key: dict(action='resume', ts=now - 600 + i) for i, key in enumerate(resumed)}
        self.budget(budget)
        self.schedule()
        return {key: task.state == 'downloading' for key, task in self.torrents.items() if key != 'middle'}

    def test_just_resumed_task_without_speed_does_not_push_out_one_with_speed(self):
        for fields in ({}, dict(num_seeds=0, num_complete=0, slow=False)):
            for resumed in (('still',), ('moving', 'still')):
                for spare in (set(), {'still'}):
                    with self.subTest(fields=fields, resumed=resumed, spare=spare):
                        self.next_round(1800)
                        self.running_slow(.3, 'moving', 25)
                        self.running_slow(0, 'still', 20, **fields)
                        self.p._spare_started = spare
                        self.assertEqual(self.states_after(*resumed, budget=40), dict(moving=True, still=False))

    def test_just_resumed_task_without_speed_keeps_its_time_when_both_fit(self):
        for resumed in (('still',), ('still', 'moving')):
            with self.subTest(resumed=resumed):
                self.next_round(1800)
                self.running_slow(.3, 'moving', 25)
                self.running_slow(0, 'still', 15)
                self.assertEqual(self.states_after(*resumed, budget=40), dict(moving=True, still=True))
        # 有速度的自己就装不下，不用给它留位置。
        self.next_round(1800)
        self.running_slow(.3, 'moving', 50)
        self.running_slow(0, 'still', 15)
        self.assertEqual(self.states_after('still', budget=40), dict(moving=False, still=True))

    def test_task_started_in_spare_space_makes_room_for_a_new_one(self):
        # 同时有别的任务在等，所以没速度的要靠保护期才留得下。按份额轮到的照旧，捡空位启动的给新种让位。
        for spare, left, gib, expected in (
                (False, 30, 15, dict(still=True, new=False)), (True, 30, 15, dict(still=False, new=True)),
                (True, 24, 15, dict(still=True, new=True)), (True, 30, 60, dict(still=True, new=False))):
            with self.subTest(spare=spare, left=left, gib=gib):
                self.next_round(1800)
                self.running_slow(0, 'still', left)
                self.p._spare_started = {'still'} if spare else set()
                self.fresh_new('new', gib, num_seeds=50, num_complete=50)
                self.assertEqual(self.states_after('still', budget=40), expected)
        # 捡空位的恢复得更晚，也不能排在按份额轮到的前面。
        self.next_round(1800)
        self.running_slow(0, 'share', 15)
        self.running_slow(0, 'still', 20)
        self.p._spare_started = {'still'}
        self.fresh_new('new', 35, num_seeds=50, num_complete=50)
        self.assertEqual(self.states_after('share', 'still', budget=60), dict(share=True, still=False, new=True))

    def test_who_counts_as_started_in_spare_space(self):
        self.budget(60)
        self.running_slow(.05, 'share', 15, state='stoppedDL', dlspeed=0)
        self.running_slow(.05, 'beyond', 20, state='stoppedDL', dlspeed=0, time_active=600)
        self.running_slow(0, 'gone', 12, slow=False, state='stoppedDL', num_seeds=0, num_complete=0)
        self.p._is_confirmed_old_task = lambda task, now=None: False
        self.owned(*self.torrents.values())
        self.schedule()
        self.assertEqual({task.state for task in self.torrents.values()}, {'downloading'})
        self.assertEqual(self.p._spare_started, {'beyond', 'gone'})
        # 新种来了，它们让出位置，停下后不再算。
        self.fresh_new('new', 35, num_seeds=50, num_complete=50)
        self.next_round(180)
        self.schedule()
        self.assertEqual({key for key, task in self.torrents.items() if task.state == 'downloading'}, {'share', 'new'})
        self.next_round(180)
        self.schedule()
        self.assertEqual(self.p._spare_started, set())

    def test_on_a_tight_disk_it_only_makes_room_for_new_tasks_that_may_start(self):
        # 磁盘紧张时只有刚来的新种能启动，隔天的要等，不用给它让位。
        for hours, expected in ((.5, dict(still=False, new=True)), (25, dict(still=True, new=False))):
            with self.subTest(hours=hours):
                self.next_round(1800)
                now = self.clock.time()
                self.p._min_disk_space_threshold = 20
                for key in ('s1', 's2'):
                    self.p._schedule_entries('speed_ema_meta')[key] = self.entry(
                        self.partial(key, 20 * GIB, 4 * GIB, time_active=3600), ema=3.0)
                self.owned(self.torrents['s1'], self.torrents['s2'])
                self.running_slow(0, 'still', 22)
                self.p._spare_started = {'still'}
                self.p.data['threshold_switch'] = {'still': dict(action='resume', ts=now - 600)}
                self.fresh_new('new', 8, age_hours=hours)
                self.set_free_gb(48)
                self.schedule()
                recovery = self.admission['disk_recovery']
                self.assertEqual((recovery['mode'], recovery['block_new']), ('tight', True))
                self.assertEqual({key: self.torrents[key].state == 'downloading' for key in ('still', 'new')}, expected)

    def test_just_resumed_ordinary_task_keeps_its_protection(self):
        # 不是慢种的照旧：刚开始就有半小时保护，后来的新种再热门也不能把它换下来。
        self.running_slow(.3, 'moving', 25)
        self.running_slow(1, 'ordinary', 20, slow=False)
        self.fresh_new('hot', 25, num_seeds=50, num_complete=50)
        self.assertEqual(self.states_after('ordinary', budget=40), dict(moving=False, ordinary=True, hot=False))

    def test_limit_still_applies_to_starting_a_stopped_one(self):
        for left, starts in ((30, False), (20, True)):
            with self.subTest(left=left):
                self.next_round(1800)
                self.running_slow(.3, left=left, state='stoppedDL', dlspeed=0)
                self.assertEqual(self.states_after(budget=60), dict(slow=starts))

    def test_task_without_episode_number_no_longer_holds_the_space(self):
        self.budget(60)
        slow = self.running_slow(.05)
        night = self.fresh_new('night', 2)
        waiting = {'night'}
        self.p._awaiting_episode_number = lambda key: key in waiting
        self.schedule()
        self.assertEqual((slow.state, night.state), ('downloading', 'stoppedDL'))
        self.assertEqual((self.admission['waiting'], self.admission['waiting_episode']), (0, 1))
        self.assertIn('另有 1 个认不出集号', ' '.join(str(c.args[0]) for c in self.log.info.call_args_list))
        # 认出集号后照常启动。
        waiting.clear()
        self.next_round(180)
        self.schedule()
        self.assertEqual(night.state, 'downloading')
        self.assertEqual((self.admission['waiting'], self.admission['waiting_episode']), (1, 0))

    def test_moving_slow_runs_before_motionless_slow_quota(self):
        self.running_slow(.3, 'moving', 30)
        self.running_slow(0, 'still', 14)
        self.assertEqual(self.states_after(budget=40), dict(moving=True, still=False))

    def test_held_uses_remaining_budget_and_slots_not_gross_budget(self):
        self.running_slow(0, 'still', 22)
        self.p._spare_started = {'still'}
        self.running_slow(.4, 'other', 12, slow=False)
        self.fresh_new('new', 32, num_seeds=50, num_complete=50)
        self.assertEqual(self.states_after('still', 'other', budget=40), dict(still=True, other=True, new=False))

    def test_frozen_stale_ema_does_not_hold_moving_slot(self):
        self.running_slow(.3, 'ghost', 30, dlspeed=0, num_seeds=0, num_complete=0)
        self.p._schedule_entries('speed_ema_meta')['ghost']['ts'] -= 24 * 3600
        self.downloader.get_speed_limit.return_value = (1024, 1024)
        self.fresh_new('real', 20, num_seeds=50, num_complete=50)
        self.p._spare_started = {'ghost'}
        self.assertEqual(self.states_after('ghost', budget=40), dict(ghost=False, real=True))

    def test_refused_records_path_conflicts_even_above_remaining_limit(self):
        items = [('a', 35), ('x', 26), ('slow', 25)]
        self.assertEqual(
            self.plan(items, slow={'slow'}, hot={'a'}, start_paths={'a': ['/same'], 'x': ['/same']}),
            {'a', 'slow'},
        )
        self.assertEqual(self.plan(items, slow={'slow'}, hot={'a'}, refuse={'x'}), {'a', 'slow'})


class OldLargeRotationTests(PlanCase):
    """下过一部分的大慢种按多久没试轮流来，空位多就多试几个。"""

    def olds(self, *keys, tried=(), **fields):
        tasks = [self.old(key, added_on=self.clock.time() - 500 * HOUR, **fields) for key in keys]
        for key, hours in dict(tried).items():
            self.p._schedule_entries('speed_ema_meta')[key]['ts'] = self.clock.time() - hours * HOUR
        self.owned(*tasks)
        return tasks

    def started(self):
        return [c.kwargs['ids'][0] for c in self.downloader.start_torrents.call_args_list]

    def later(self, **speeds):
        """过 3 分钟再跑一轮，返回新启动的任务。speeds 是在跑的任务这段时间的速度（MB/s），没写的下不动。"""
        self.next_round(180)
        for key, task in self.torrents.items():
            if task.state == 'downloading':
                task.time_active += 180
                task.dlspeed = int(speeds.get(key, 0) * MIB)
                task.downloaded += task.dlspeed * 180
        self.downloader.start_torrents.reset_mock()
        self.schedule()
        return self.started()

    def test_longest_untried_goes_first(self):
        self.budget(30)
        self.olds('a', 'b', 'c', tried=dict(a=30, b=300, c=100))
        self.p.data['wait_credit'] = {'a': dict(credit=6, ts=self.clock.time())}
        self.schedule()
        self.assertEqual(self.started(), ['b'])

    def test_number_follows_the_free_space(self):
        for budget, expected in ((20, 1), (43, 1), (45, 2), (55, 2), (57, 3), (150, 3)):
            with self.subTest(budget=budget):
                picked = self.plan([(key, 12) for key in 'abcde'], slow=set('abcde'), running=(), budget=budget,
                                   slow_probe_old=set('abcde'))
                self.assertEqual(len(picked), expected)
                self.assertTrue(expected == 1 or budget - 12 * expected >= 20)

    def test_never_more_than_three_in_trial_across_rounds(self):
        self.budget(300)
        self.olds(*'abcdefg', tried={key: 300 - i for i, key in enumerate('abcdefg')})
        self.schedule()
        self.assertEqual(self.started(), ['a', 'b', 'c'])
        self.assertEqual(self.later(), [])
        # 有速度的继续下，名额让给下一个。
        self.assertEqual(self.later(a=.2), ['d'])
        # 试满时间仍下不动的停掉，同一轮就换下一批。
        self.assertEqual(self.later(a=.2), ['e', 'f'])
        self.assertEqual({key: task.state for key, task in self.torrents.items()},
                         dict(a='downloading', b='stoppedDL', c='stoppedDL', d='downloading', e='downloading',
                              f='downloading', g='stoppedDL'))

    def test_a_running_trial_counts_as_the_first_one(self):
        items, options = [(key, 12) for key in 'abcde'], dict(slow=set('abcde'), running=(), slow_probe_old=set('abcde'))
        for trying, budget, expected in ((1, 31, 0), (1, 33, 1), (1, 150, 2), (2, 150, 1), (3, 150, 0), (4, 150, 0)):
            with self.subTest(trying=trying, budget=budget):
                self.p._old_large_trying = trying
                self.assertEqual(len(self.plan(items, budget=budget, **options)), expected)

    def test_who_takes_a_trial_slot(self):
        old = self.clock.time() - 500 * HOUR

        def trying(minutes=6, trial=True, **fields):
            self.next_round(1800)
            task = self.old('x', **(dict(left=12, added_on=old, state='downloading') | fields))
            self.trials.pop('x', None)
            if trial:
                self.p._track_slow_trial_resume(task)
                self.trials['x']['resumed_at'] -= minutes * 60
            self.schedule()
            return self.p._old_large_trying

        self.budget(300)
        self.assertEqual(trying(), 1)
        for case in (dict(left=8), dict(added_on=self.clock.time() - HOUR), dict(ema=.3), dict(dlspeed=int(.2 * MIB)),
                     dict(trial=False)):
            with self.subTest(case=case):
                self.assertEqual(trying(**case), 0)
        # 下过六成以上的不会被判失败，没速度也不能一直占着名额。
        done = dict(left=12, resident=30)
        self.assertEqual((trying(14, **done), trying(16, **done)), (1, 0))

    def test_goes_before_leftover_slow_and_dead_tasks(self):
        items = [('small', 30), ('gone', 30), ('big', 40)]
        options = dict(slow={'small', 'big'}, dead={'gone'}, running=(), slow_probe_old={'big'}, new_hashes=set())
        self.assertEqual(self.plan(items, budget=60, **options), {'big'})
        # 剩下的空位照样给它们。
        self.assertEqual(self.plan(items, budget=100, **options), {'big', 'small', 'gone'})
        # 大慢种还在冷却时排最后，不和它们抢。
        cooling = dict(blocked={'big'}, switch_ts={'big': dict(action='pause', ts=self.clock.time() - 600)})
        self.assertEqual(self.plan(items, budget=60, **options, **cooling), {'small', 'gone'})
        self.assertEqual(self.plan(items[2:], budget=60, **options, **cooling), {'big'})

    def test_slow_task_without_seeds_is_no_longer_forgotten(self):
        items = [('big', 12), ('small', 3), ('new', 5)]
        options = dict(slow={'big', 'small'}, dead={'big', 'small'}, running=(), slow_probe_old={'big'})
        self.assertEqual(self.plan(items[:2], **options), {'big', 'small'})
        # 新种先来，它们只用剩下的空位。
        self.assertEqual(self.plan(items, budget=6, **options), {'new'})
        self.assertEqual(self.plan(items, slots=0, **options), {'big'})

    def test_task_without_seeds_is_tried_and_then_cools_down(self):
        self.budget(300)
        gone = dict(ema=0, num_seeds=0, num_complete=0)
        small = self.olds('small', left=3, **gone)
        self.owned(*small, *self.olds('a', 'b', 'c', 'd', tried=dict(a=90, b=20, c=80, d=70), **gone))
        self.schedule()
        self.assertCountEqual(self.started(), ['small', 'a', 'c', 'd'])
        self.assertEqual((self.later(), self.later(), self.later()), ([], [], ['b']))
        self.assertEqual({key for key, task in self.torrents.items() if task.state == 'stoppedDL'}, set('acd'))
        for key in 'acd':
            self.assertEqual(self.trials[key]['until'], self.clock.time() + 6 * HOUR)
        self.assertEqual(self.later(), [])

    def test_failed_start_goes_to_the_end_of_the_queue(self):
        self.budget(30)
        self.olds('a', 'b', tried=dict(a=300, b=30))
        self.downloader.refused.update('ab')
        self.schedule()
        self.assertEqual(self.started()[0], 'a')
        for expected in ('b', 'a'):
            # 每轮只有第一个算数，另一个是失败后补位。
            self.p._old_large_failed.pop(expected, None)
            self.downloader.start_torrents.reset_mock()
            self.next_round(180)
            self.schedule()
            self.assertEqual(self.started()[0], expected)

    def test_refill_after_a_failure_keeps_the_reserve(self):
        # 磁盘偏紧时启动失败会当轮补位，补位也要给新种留 20G。
        self.set_free_gb(90)
        self.olds('a', 'b', 'c', left=11, resident=15, tried=dict(a=300, b=200, c=100))
        self.downloader.refused.add('a')
        self.schedule()
        self.assertEqual(self.admission['disk_recovery']['mode'], 'soft')
        self.assertEqual(self.started(), ['a', 'b'])

    def test_cooling_tasks_fill_an_empty_disk_one_at_a_time(self):
        options = dict(slow={'a', 'b'}, running=(), budget=150, slow_probe_old={'a', 'b'}, blocked={'a', 'b'},
                       switch_ts={key: dict(action='pause', ts=self.clock.time() - 600) for key in 'ab'})
        self.assertEqual(len(self.plan([('a', 12), ('b', 12)], **options)), 1)
        self.assertEqual(self.plan([('a', 12), ('b', 12), ('new', 5)], **options), {'new'})

    def test_round_with_a_new_task_leaves_them_waiting_unless_it_cannot_start(self):
        items = [('old', 12), ('new', 5)]
        options = dict(slow={'old'}, running=(), slow_probe_old={'old'})
        self.assertEqual(self.plan(items, **options), {'new'})
        self.assertEqual(self.plan(items, refuse={'new'}, **options), {'old'})

    def test_twenty_gib_reserve_is_not_consumed_by_dead_tasks(self):
        for high in (True, False):
            with self.subTest(high=high):
                self.setUp()
                if high:
                    self.p.BACKLOG_DRAIN_EXIT = -1
                self.budget(45)
                a, b = self.olds('a', 'b', tried=dict(a=300, b=200))
                d = self.old('dead', left=9, ema=0, num_seeds=0, num_complete=0,
                             added_on=self.clock.time() - 500 * HOUR)
                self.owned(a, b, d)
                self.schedule()
                self.assertEqual(self.started(), ['a', 'b'])
                # 跨轮继续试跑两个老大包时，20 GiB 预留仍持续生效，死种不能在下一轮偷跑。
                self.assertEqual(self.later(), [])
                self.assertEqual(d.state, 'stoppedDL')

    def test_fair_rotation_and_recovery_mode_never_evict_moving_slow_task(self):
        for mode in ('fair', 'soft', 'tight'):
            with self.subTest(mode=mode):
                self.setUp()
                self.p.BACKLOG_DRAIN_EXIT = -1
                self.set_free_gb(90)
                if mode == 'fair':
                    self.p.data['slow_fair_counter'] = {'qb': self.p.SLOW_FAIR_INTERVAL - 1}
                    self.budget(40)
                    a = self.old('moving', left=34, resident=4, ema=.3, state='downloading', dlspeed=int(.3 * MIB))
                    b = self.old('still', left=9, resident=4, ema=0)
                else:
                    a = self.old('moving', left=34, resident=4, ema=.3, state='downloading', dlspeed=int(.3 * MIB))
                    b = self.old('still', left=9, resident=45 if mode == 'soft' else 100, ema=0)
                self.owned(b)
                self.schedule()
                self.assertEqual(a.state, 'downloading')
                self.assertEqual(b.state, 'stoppedDL')

    def test_spare_started_does_not_mark_already_running_or_leak_across_downloaders(self):
        self.budget(45)
        t = self.old('a', left=12, ema=0, num_seeds=0, num_complete=0, added_on=self.clock.time() - 500 * HOUR)
        t.state = 'downloading'
        self.owned()
        self.schedule()
        self.assertEqual(self.downloader.start_torrents.call_args_list, [])
        self.assertEqual(self.p._spare_started, set())
        # 另一个下载器上的同 hash spare 记录不得误伤当前下载器的保护期任务。
        self.p._spare_started = {'still'}
        self.p._spare_started_sessions = {('qb2', 'still'): 100}
        s = self.old('still', left=22, ema=0, state='downloading', dlspeed=0)
        self.p.data['threshold_switch'] = {'still': dict(action='resume', ts=self.clock.time())}
        n = self.fresh_new('new', 32, num_seeds=50, num_complete=50)
        self.budget(40)
        self.schedule()
        self.assertEqual(s.state, 'downloading')
        self.assertEqual(n.state, 'stoppedDL')

    def test_sunk_refill_uses_longest_untried_order_and_records_failures(self):
        self.set_free_gb(90)
        self.olds('a', 'b', 'c', 'd', left=11, resident=15, tried=dict(a=300, b=10, c=20, d=200))
        self.downloader.refused.update('abcd')
        self.schedule()
        self.assertEqual(self.started(), ['a', 'd', 'c', 'b'])
        self.assertEqual(set(self.p._old_large_failed), {'a', 'b', 'c', 'd'})
        self.assertEqual(self.p._spare_started, set())

    def test_spare_started_cleans_on_finish_cooling_and_low_backlog_yield(self):
        self.budget(40)
        self.olds('a', tried=dict(a=100))
        self.schedule()
        self.assertEqual(self.p._spare_started, {'a'})
        self.fresh_new('new', 32, num_seeds=50, num_complete=50)
        self.later()
        self.assertEqual(self.torrents['a'].state, 'stoppedDL')
        self.assertEqual(self.torrents['new'].state, 'downloading')
        self.assertEqual(self.p._spare_started, set())


class SharedFolderStartTests(SchedulingReplay):
    """同一文件夹里没有共同文件的新种不再干等：旁边的任务停着，或下完并整理过，就可以开始。"""

    TAGS = 'MoviePilot,已整理'

    def setUp(self):
        super().setUp()
        self.folder = self.root / 'Show'
        self.folder.mkdir()
        self.done = self.task('done', 1, 2, progress=1, state='stoppedUP', tags=self.TAGS, completion_on=1)
        self.fresh = self.task('fresh', 3, 4)
        self.budget(5)
        self.metrics()

    def task(self, key, *numbers, progress=0, disk=None, **fields):
        """disk 指盘上有哪几集，默认下过的都在。"""
        for n in numbers if disk is None and progress else disk or ():
            (self.folder / (f'E{n:02d}.mkv' + ('' if progress >= 1 else '.!qB'))).write_bytes(bytes(int(1000 * progress)))
        done = int(1000 * progress) * len(numbers)
        return self.new(key, **(dict(name='Show', content_path=str(self.folder), progress=progress, downloaded=done,
                                     completed=done, time_active=900 if progress else 0,
                                     files=[self.file(f'Show/E{n:02d}.mkv', progress=progress) for n in numbers])
                                | fields))

    def own(self, *keys):
        self.plugin._save_threshold_paused(set(keys), [self.torrents[k] for k in keys])

    def started(self):
        return [c.kwargs['ids'][0] for c in self.downloader.start_torrents.call_args_list]

    def again(self, seconds=700):
        self.next_round(seconds)
        self.metrics()
        self.downloader.start_torrents.reset_mock()

    def deferred(self):
        return {key: row['reason'] for key, row in self.plugin._backoff_entries().items()}

    def test_starts_beside_finished_and_imported_task(self):
        for state in ('stoppedUP', 'uploading', 'stalledUP', 'forcedUP', 'queuedUP'):
            with self.subTest(state=state):
                self.done.state, self.fresh.state = state, 'stoppedDL'
                self.again()
                self.schedule()
                self.assertEqual(self.started(), ['fresh'])
        self.assertEqual(self.done.state, 'queuedUP')
        self.qbc.torrents_delete.assert_not_called()

    def test_starts_beside_unstarted_pack_whose_files_belong_to_the_finished_one(self):
        self.task('twin', 1, 2)
        self.schedule()
        self.assertEqual(self.started(), ['fresh'])
        self.assertEqual(self.torrents['twin'].state, 'stoppedDL')
        # 来路不明的文件仍然不放行。
        self.fresh.state = 'stoppedDL'
        self.files['twin'].append(self.file('Show/E09.mkv'))
        (self.folder / 'E09.mkv').write_bytes(bytes(10))
        self.again()
        self.schedule()
        self.assertEqual(self.started(), [])

    def test_waits_for_neighbour_that_downloads_or_is_not_imported_yet(self):
        for fields in (dict(state='downloading', progress=.5), dict(state='stalledDL', progress=.5),
                       dict(state='checkingUP'), dict(state='moving'), dict(tags='MoviePilot'), dict(tags='未已整理'),
                       dict(tags=None)):
            with self.subTest(fields=fields), patch.multiple(self.done, **fields):
                self.again()
                self.schedule()
                self.assertEqual(self.started(), [])
                self.assertEqual(self.deferred().get('fresh'), 'path_conflict')
        self.again()
        self.schedule()
        self.assertEqual(self.started(), ['fresh'])

    def test_waits_when_a_file_is_shared_or_already_on_disk(self):
        shared = unicodedata.normalize('NFD', 'é')
        for mine, his in (('Show/E02.mkv', None), ('show/e02.MKV', None), ('Show/E02.mkv/part.mkv', None),
                          (f'Show/{shared}.mkv', 'Show/é.mkv')):
            with self.subTest(mine=mine):
                files = dict(fresh=[*self.files['fresh'], self.file(mine)])
                if his:
                    files['done'] = [*self.files['done'], self.file(his, progress=1)]
                with patch.dict(self.files, files):
                    self.again()
                    self.schedule()
                    self.assertEqual(self.started(), [])
        for name in ('E03.mkv', 'E04.mkv.!qB'):
            with self.subTest(name=name):
                (self.folder / name).touch()
                self.again()
                self.schedule()
                self.assertEqual(self.started(), [])
                (self.folder / name).unlink()

    def test_unknown_files_and_protected_neighbour_stay_blocked(self):
        for key in ('done', 'fresh'):
            with self.subTest(key=key), patch.dict(self.files, {key: []}):
                self.again()
                self.schedule()
                self.assertEqual(self.started(), [])
        for field in ('_recovering_hashes', '_protected_hashes', '_rebuild_slots', '_rechecked_this_run'):
            with self.subTest(field=field):
                self.again()
                getattr(self.plugin, field).add('done')
                self.schedule()
                self.assertEqual(self.started(), [])
                getattr(self.plugin, field).discard('done')

    def test_new_task_that_is_not_ours_or_has_records_stays_blocked(self):
        def clear():
            self.again()
            occupied = self.plugin._occupied_paths(self.downloader, self.snapshot())
            return self.plugin._resume_path_clear(self.downloader, self.fresh, [str(self.folder)], occupied, ())

        self.assertTrue(clear())
        for field, value in (('tags', ''), ('time_active', 5)):
            with self.subTest(field=field), patch.object(self.fresh, field, value):
                self.assertFalse(clear())
        for table, value in [('partfile_pending', {'fresh': dict(downloader='qb')}),
                             *(('file_upload_guard', {'qb': {'fresh': self.entry(self.fresh, **fields)}}) for fields in (
                                 dict(states={'0': 'CONFIRMED'}), dict(confirmed_files=[0]), dict(prior_moved=[0]),
                                 dict(unresolved=[0], unresolved_reasons={'0': 'transfer_evidence'})))]:
            with self.subTest(table=table, value=value), patch.dict(self.plugin.data, {table: value}):
                self.assertFalse(clear())
        self.assertTrue(clear())

    def test_only_one_per_folder_at_a_time(self):
        self.task('other', 5, 6)
        self.schedule()
        self.assertEqual(len(self.started()), 1)
        self.again()
        self.schedule()
        self.assertEqual(self.started(), [])

    def test_partial_or_empty_paused_task_resumes_beside_finished_one(self):
        self.torrents.pop('fresh')
        for key, progress in (('half', .4), ('empty', 0)):
            with self.subTest(key=key):
                task = self.task(key, 7, progress=progress, time_active=900)
                self.own(key)
                self.again()
                self.schedule()
                self.assertEqual(self.started(), [key])
                self.torrents.pop(key)
                (self.folder / 'E07.mkv.!qB').unlink(missing_ok=True)
                self.assertEqual(task.state, 'downloading')

    def changed(self, change):
        """启动前最后一刻发生变化。"""
        original = self.plugin._try_start

        def start(*args, **kwargs):
            change()
            return original(*args, **kwargs)

        return patch.object(self.plugin, '_try_start', side_effect=start)

    def test_finished_neighbour_may_change_its_seeding_state_meanwhile(self):
        self.done.state = 'uploading'
        with self.changed(lambda: setattr(self.torrents['done'], 'state', 'stalledUP')):
            self.schedule()
        self.assertEqual(self.started(), ['fresh'])

    def test_neighbour_changed_between_planning_and_start(self):
        def writer():
            self.task('writer', 3, state='downloading')

        def running():
            self.torrents['pack'].state = 'downloading'

        def kept():
            self.fresh.tags = 'MoviePilot,keep'

        self.task('pack', 8, progress=.5)
        for change in (writer, running, kept):
            with self.subTest(change=change.__name__), self.changed(change), \
                    patch.object(self.torrents['pack'], 'state', 'stoppedDL'):
                self.again()
                self.schedule()
                self.assertEqual(self.started(), [])
            self.torrents.pop('writer', None)
        self.fresh.tags = 'MoviePilot'
        self.again()
        self.schedule()
        self.assertEqual(self.started(), ['fresh'])

    def test_read_limit_leaves_the_rest_for_the_next_round(self):
        self.plugin.MAX_RESUME_OWNER_READS = 2
        for n in range(3):
            folder = self.root / f'Pack{n}'
            folder.mkdir()
            (folder / 'E01.mkv').write_bytes(bytes(1000))
            self.new(f'full{n}', content_path=str(folder), state='stoppedUP', progress=1, downloaded=1000,
                     completed=1000, time_active=9, completion_on=1, tags=self.TAGS,
                     files=[self.file(f'Pack{n}/E01.mkv', progress=1)])
            self.new(f'part{n}', content_path=str(folder), files=[self.file(f'Pack{n}/E02.mkv')])
        self.schedule()
        first = self.started()
        self.assertTrue(first)
        self.assertLess(len(first), 4)
        self.assertEqual(self.deferred(), {})
        for _ in range(3):
            self.next_round(180)
            self.metrics()
            self.schedule()
        self.assertEqual(set(self.started()), {'fresh', 'part0', 'part1', 'part2'})

    def test_quick_refill_never_shares_and_does_not_delay_the_main_round(self):
        occupied = self.plugin._occupied_paths(self.downloader, self.snapshot())
        paths = self.plugin._main_paths(self.fresh)
        self.plugin._quick_mode = True
        self.assertFalse(self.plugin._resume_path_clear(self.downloader, self.fresh, paths, occupied, ()))
        self.plugin._defer_new(self.fresh, 'path_conflict')
        self.plugin._flush_backoff()
        self.plugin._quick_mode = False
        self.next_round(30)
        self.assertEqual(self.deferred(), {'fresh': 'path_conflict'})
        self.schedule()
        self.assertEqual(self.started(), ['fresh'])
        # 主轮自己查过、确认冲突的，照旧等满 10 分钟。
        self.fresh.state = 'stoppedDL'
        with patch.object(self.done, 'state', 'moving'):
            self.again()
            self.schedule()
        self.again(180)
        self.schedule()
        self.assertEqual(self.started(), [])
        self.again()
        self.schedule()
        self.assertEqual(self.started(), ['fresh'])


    def test_eleven_and_twenty_one_siblings_do_not_starve_folder(self):
        for count, expected_ticks in ((11, 1), (21, 2)):
            with self.subTest(count=count):
                self.setUp()
                for i in range(1, count):
                    self.task(f'fresh{i}', i * 2 + 3, i * 2 + 4)
                started = []
                for tick in range(expected_ticks):
                    self.schedule()
                    self.assertLessEqual(self.plugin._window_owner_reads, self.plugin.MAX_RESUME_OWNER_READS)
                    expected_resume_cap = (self.plugin.MAX_RESUME_OWNER_READS if count <= self.plugin.MAX_RESUME_OWNER_READS
                                           else self.plugin.MAX_RESUME_OWNER_READS * 2)
                    self.assertLessEqual(self.plugin._resume_owner_reads, expected_resume_cap)
                    started = self.started()
                    if started:
                        break
                    self.assertEqual(self.deferred(), {})
                    self.again(180)
                self.assertEqual(started, ['fresh'])

    def test_large_shared_folder_final_check_catches_late_file_rename(self):
        for count in (21, 22):
            with self.subTest(count=count):
                self.setUp()
                for i in range(1, count):
                    self.task(f'fresh{i:02}', i * 2 + 3, i * 2 + 4)
                self.schedule()
                self.assertEqual(self.started(), [])
                self.again(180)
                with self.changed(lambda: setattr(self.files['done'][0], 'name', 'Show/E03.mkv')):
                    self.schedule()
                self.assertEqual(self.started(), [])
                self.assertIn('fresh', self.deferred())

    def test_unstarted_new_blocks_overlapping_multi_file_sibling_and_keep_completed_owner(self):
        for mutate in (
            lambda: self.task('twin', 3, 5),
            lambda: (self.task('twin', 3, 5), setattr(self.files['twin'][0], 'size', 2000)),
            lambda: (self.task('twin', 3, 5), setattr(self.files['twin'][0], 'name', 'Show/E03.mkv/part.mkv')),
        ):
            self.setUp()
            mutate()
            self.schedule()
            self.assertEqual(self.started(), [])

        self.setUp()
        self.done.tags = 'MoviePilot,已整理,keep'
        self.done.state = 'uploading'
        self.schedule()
        self.assertEqual(self.started(), [])

    def test_partial_resumes_past_isolated_zero_percent_library_dup_shell(self):
        self.torrents.clear()
        self.files.clear()
        ep_path = self.folder / 'E07.mkv'
        (self.folder / 'E07.mkv.!qB').write_bytes(bytes(500))
        partial = self.new('partial', name='Show.E07', content_path=str(ep_path), progress=0.5,
                           downloaded=500, completed=500, time_active=900,
                           files=[self.file('Show/E07.mkv', size=1000, progress=0.5)])
        self.new('shell', name='Show.E07', content_path=str(ep_path), progress=0,
                 downloaded=0, completed=0, time_active=0, tags='MoviePilot,已入库防重',
                 files=[self.file('Show/E07.mkv', size=1000, progress=0)])
        self.own('partial')
        self.plugin._library_dup_confirmed = {'shell'}
        self.plugin._library_dup_hashes = {'shell'}
        occupied = self.plugin._occupied_paths(self.downloader, self.snapshot())
        self.assertTrue(self.plugin._resume_path_clear(
            self.downloader, partial, self.plugin._main_paths(partial), occupied, {'partial'}))


class CriticalBacklogAuditTests(ContentCase):
    """既往 4 路 Codex 6.3 急修回归：identity_known、library_dup first_seen 升级保活、[毛家] 0% 仅删记录。"""

    def test_piece_neighbor_indexes_rejects_unknown_identity_files(self):
        files = [
            SimpleNamespace(index=0, priority=0, size=1000, progress=0.0005, identity_known=True, progress_known=True),
            SimpleNamespace(index=1, priority=1, size=1000, progress=0.0, identity_known=False, progress_known=True),
            SimpleNamespace(index=2, priority=0, size=1000, progress=1.0, identity_known=False, progress_known=True),
            SimpleNamespace(index=3, priority=1, size=1000, progress=0.0, identity_known=True, progress_known=True),
        ]
        self.assertEqual(self.p._piece_neighbor_indexes(files), {3})

    def test_library_dup_keys_digest_upgrade_preserves_first_seen_with_one_round_delay(self):
        self.p._enable_library_dup_auto_delete = True
        self.library_file()
        task = self.auto('dup', name='Knot.2021.2160p', state='stoppedDL', progress=0, downloaded=0, completed=0)
        old_first = self.clock.time() - (self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 3600)
        media_id = self.p._media_identity_digest({('movie', 42, '2160p', 'SDR', '')})
        self.p.data['library_dup_state'] = {
            'qb': {
                'dup': dict(
                    added_on=task.added_on,
                    first_seen=old_first,
                    last_seen=self.clock.time() - 600,
                    file_identity=self.p._shell_identity(self.files['dup']),
                    keys_digest='legacy-digest-before-upgrade',
                    media_identity=media_id,
                )
            }
        }
        # 同媒体身份仅识别键升级：首轮保留原 first_seen、更新 keys_digest 且延后一轮删除
        self.prepare()
        row = self.p.data['library_dup_state']['qb']['dup']
        self.assertEqual(row['first_seen'], old_first)
        self.assertEqual(row['media_identity'], media_id)
        self.assertNotEqual(row['keys_digest'], 'legacy-digest-before-upgrade')
        self.qbc.torrents_delete.assert_not_called()
        # 下一轮复核稳定后立即执行 record_only 删除
        self.advance(180)
        self.prepare()
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='dup')

    def test_library_dup_media_identity_change_resets_grace_for_empty_and_partial(self):
        for partial in (False, True):
            with self.subTest(partial=partial):
                self.setUp()
                self.p._enable_library_dup_auto_delete = True
                self.p._enable_library_dup_partial_clean = True
                self.library_file('Knot.2021.4K.mkv', tmdbid=42)
                if not partial:
                    task = self.auto('dup', state='stoppedDL', progress=0, downloaded=0, completed=0)
                else:
                    folder = self.root / 'dup'
                    folder.mkdir()
                    fname = 'Knot.2021.2160p.mkv'
                    (folder / fname).write_bytes(b'part')
                    task = self.auto('dup', name='Knot.2021.2160p', kind='电影', state='stoppedDL', progress=.35,
                                     size=10 * GIB, amount_left=6 * GIB, save_path=str(folder),
                                     content_path=str(folder / fname), added_on=self.clock.now - 3000)
                    self.files['dup'] = [self.file(fname, size=10 * GIB, progress=.35)]
                    self.p.save_data('threshold_paused', {'qb': ['dup']})
                    self.p.save_data('threshold_paused_owners', {'qb': {'dup': task.added_on}})
                self.prepare()
                first_t0 = self.p.data['library_dup_state']['qb']['dup']['first_seen']
                self.advance(25 * HOUR)
                self.records['dup'].tmdbid = 99
                self.library_file('Other.2021.4K.mkv', tmdbid=99, id=2)
                self.prepare()
                self.assertGreater(self.p.data['library_dup_state']['qb']['dup']['first_seen'], first_t0)
                self.qbc.torrents_delete.assert_not_called()
                self.advance(180)
                self.prepare()
                self.qbc.torrents_delete.assert_not_called()

    def test_zero_percent_library_dup_shell_deletes_record_when_local_owned_by_active_peer(self):
        for mode, expected in (('valid', True), ('unselected', False), ('oversize', False),
                               ('double', False), ('stale', False)):
            with self.subTest(mode=mode):
                self.setUp()
                self.p._enable_library_dup_auto_delete = True
                self.library_file()
                folder = self.root / 'SharedMovie'
                folder.mkdir()
                fname = 'SharedMovie/Knot.2021.2160p.mkv'
                (self.root / (fname + '.!qB')).write_bytes(bytes(2500 if mode == 'oversize' else 500))
                if mode == 'double':
                    (self.root / fname).write_bytes(bytes(500))
                peer = self.auto('peer', name='Knot.2021.2160p', state='stoppedDL', progress=0.25,
                                 downloaded=500, completed=500, save_path=str(self.root),
                                 content_path=str(self.root / fname),
                                 files=[self.file(fname, size=2000, progress=0.25,
                                                  priority=0 if mode == 'unselected' else 1)])
                shell = self.auto('shell', name='Knot.2021.2160p', state='stoppedDL', progress=0,
                                  downloaded=0, completed=0, save_path=str(self.root),
                                  content_path=str(self.root / fname),
                                  files=[self.file(fname, size=2000, progress=0)])
                self.p._ownership_torrents = [peer, shell]
                self.p.data['library_dup_state'] = {
                    'qb': {'shell': dict(added_on=shell.added_on,
                                         first_seen=self.clock.time() - (self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 60))}
                }
                self.p._content_keys['shell'] = {('movie', 42, '2160p', 'SDR', '')}
                self.p._library_dup_confirmed = {'shell'}
                self.p._library_dup_hashes = {'shell'}
                if mode == 'stale':
                    self.torrents.pop('peer')
                self.assertIs(self.p._verify_library_dup_delete(self.downloader, shell, self.clock.now + 5), expected)

    def test_library_dup_movie_part_change_resets_grace_for_empty_and_partial(self):
        for partial in (False, True):
            with self.subTest(partial=partial):
                self.setUp()
                self.p._enable_library_dup_auto_delete = True
                self.p._enable_library_dup_partial_clean = True
                self.library_file('Knot.2021.4K.Part1.mkv', part='1')
                folder = self.root / 'dup_part'
                folder.mkdir()
                fname = 'Knot.2021.2160p.Part1.mkv'
                if partial:
                    (folder / fname).write_bytes(b'part')
                task = self.auto('dup', name=fname[:-4], kind='电影', progress=.35 if partial else 0,
                                 size=10 * GIB, amount_left=6 * GIB if partial else 10 * GIB,
                                 save_path=str(folder), content_path=str(folder / fname),
                                 added_on=self.clock.now - 3000,
                                 **({} if partial else dict(downloaded=0, completed=0)))
                self.files['dup'] = [self.file(fname, size=10 * GIB, progress=task.progress)]
                self.p.save_data('threshold_paused', {'qb': ['dup']})
                self.p.save_data('threshold_paused_owners', {'qb': {'dup': task.added_on}})
                self.records['dup'].part = '1'
                self.prepare()
                first_t0 = self.p.data['library_dup_state']['qb']['dup']['first_seen']
                self.advance(25 * HOUR)
                self.records['dup'].part = '2'
                self.rows.clear()
                self.library_file('Knot.2021.4K.Part2.mkv', id=2, part='2')
                self.p._get_torrent_files(self.downloader, 'dup', force_refresh=True)
                self.prepare()
                self.assertGreater(self.p.data['library_dup_state']['qb']['dup']['first_seen'], first_t0)
                self.qbc.torrents_delete.assert_not_called()
                self.advance(180)
                self.prepare()
                self.qbc.torrents_delete.assert_not_called()


class Round3AuditRegressionTests(TakeoverStartTests):
    """三轮终审新增回归：接手大小写/双载荷/损坏凭证、tight 预留、低积压移动慢种、跨下载器补位清理。"""

    def test_takeover_rejects_case_mismatch_late_double_and_bad_receipts(self):
        for mode in ('control', 'case', 'double', 'ts', 'self', 'future', 'invalid'):
            with self.subTest(mode=mode):
                self.setUp()
                self.torrent('done', name='Other', files=[self.file('old/other.mkv', progress=1)],
                             state='stoppedUP', tags='MoviePilot,已整理', progress=1,
                             downloaded=1000, completed=1000, completion_on=1, time_active=900)
                (self.root / 'old' / 'other.mkv').write_bytes(bytes(1000))
                if mode == 'case':
                    self.files['new'][0].name = self.files['new'][0].name.replace('.mkv', '.MKV')
                self.snapshot()
                orig = self.p._deletion_snapshot

                def mutate(*args, **kwargs):
                    if mode == 'double':
                        (self.root / self.files['old'][0].name).write_bytes(bytes(400))
                    return orig(*args, **kwargs)

                with patch.object(self.p, '_deletion_snapshot', side_effect=mutate):
                    result = self.reconcile()
                if mode in ('case', 'double'):
                    self.assertEqual(result['status'], 'pending')
                    self.qbc.torrents_delete.assert_not_called()
                    continue
                self.assertEqual(result['status'], 'replaced')
                row = self.p._schedule_entries('replacement_takeover_receipts')['new']
                if mode == 'ts':
                    row['ts'] = 1
                elif mode == 'self':
                    row['old_hash'] = 'new'
                elif mode == 'future':
                    row['old_added_on'] = self.clock.time() + 3600
                elif mode == 'invalid':
                    self.p.data['replacement_takeover_receipts']['qb']['new'] = None
                    self.p._prune_downloader_state('qb', self.snapshot())
                    continue
                self.metrics()
                self.schedule()
                if mode == 'control':
                    self.assertEqual(self.new.state, 'downloading')
                else:
                    self.assertEqual(self.new.state, 'stoppedDL')
                    self.assertEqual(self.p._backoff_entries().get('new', {}).get('reason'), 'path_conflict')

    def test_takeover_aborts_on_final_snapshot_local_payload_or_progress_mutation(self):
        import os as _os
        for mode in ('hardlink_neighbor', 'hardlink_solo', 'append_data', 'replace_inode',
                     'move_away', 'progress_bump'):
            with self.subTest(mode=mode):
                self.setUp()
                if mode == 'hardlink_neighbor':
                    self.torrent('done', name='Other', files=[self.file('old/other.mkv', progress=1)],
                                 state='stoppedUP', tags='MoviePilot,已整理', progress=1,
                                 downloaded=1000, completed=1000, completion_on=1, time_active=900)
                    (self.root / 'old' / 'other.mkv').write_bytes(bytes(1000))
                self.snapshot()
                orig = self.p._deletion_snapshot
                payload = self.paths[0]
                link_target = self.root / 'outside_hardlink.mkv'
                moved_target = self.root / 'moved_payload.mkv'

                def mutate(*args, **kwargs):
                    if mode in ('hardlink_neighbor', 'hardlink_solo'):
                        _os.link(payload, link_target)
                    elif mode == 'append_data':
                        with open(payload, 'ab') as fh:
                            fh.write(b'extra-bytes')
                    elif mode == 'replace_inode':
                        tmp_copy = self.root / 'replacement_inode.tmp'
                        st = payload.stat()
                        tmp_copy.write_bytes(payload.read_bytes())
                        _os.utime(tmp_copy, ns=(st.st_atime_ns, st.st_mtime_ns))
                        _os.replace(tmp_copy, payload)
                    elif mode == 'move_away':
                        _os.replace(payload, moved_target)
                    elif mode == 'progress_bump':
                        self.files['old'][0].progress = min(0.8, self.files['old'][0].progress + 0.05)
                    return orig(*args, **kwargs)

                with patch.object(self.p, '_deletion_snapshot', side_effect=mutate):
                    result = self.reconcile()
                self.assertEqual(result['status'], 'pending', (mode, result))
                self.qbc.torrents_delete.assert_not_called()
                expected_torrents = {'old', 'new', 'done'} if mode == 'hardlink_neighbor' else {'old', 'new'}
                self.assertEqual(set(self.torrents), expected_torrents)
                self.assertNotIn('new', self.p._schedule_entries('replacement_takeover_receipts'))


class Round3ScheduleAuditTests(OldLargeRotationTests):
    """三轮终审调度回归：tight 模式 20 GiB 预留、低积压移动慢种保护、跨下载器 _spare_started 隔离。"""

    def test_old_large_reserve_holds_in_tight_and_soft_modes_across_backlogs(self):
        for high in (True, False):
            for kind in ('dead', 'paused_slow', 'soft', 'tight', 'brand_new'):
                with self.subTest(high=high, kind=kind):
                    self.setUp()
                    if high:
                        self.p.BACKLOG_DRAIN_EXIT = -1
                    self.set_free_gb(95)
                    a, b = self.olds('a', 'b', tried={'a': 300, 'b': 200})
                    self.schedule()
                    self.assertEqual(self.started(), ['a', 'b'])
                    self.next_round(180)
                    for task in (a, b):
                        task.time_active += 180
                    if kind == 'brand_new':
                        d = self.fresh_new('d', 9, num_seeds=50, num_complete=50)
                    else:
                        seeds = 0 if kind == 'dead' else 2
                        d = self.old('d', left=9, resident={'soft': 45, 'tight': 100}.get(kind, 4),
                                     ema=0, num_seeds=seeds, num_complete=seeds,
                                     added_on=self.clock.time() - 500 * HOUR)
                        self.owned(d)
                    self.downloader.start_torrents.reset_mock()
                    self.schedule()
                    if kind == 'brand_new':
                        self.assertEqual(self.started(), ['d'])
                        self.assertEqual(d.state, 'downloading')
                    else:
                        self.assertEqual(self.started(), [])
                        self.assertEqual(d.state, 'stoppedDL')

    def test_low_backlog_soft_recovery_keeps_moving_slow_over_idle_sunk_slow(self):
        for high in (True, False):
            with self.subTest(high=high):
                self.setUp()
                if high:
                    self.p.BACKLOG_DRAIN_EXIT = -1
                self.set_free_gb(90)
                a = self.old('moving', left=34, resident=4, ema=.3, state='downloading', dlspeed=int(.3 * MIB))
                b = self.old('still', left=9, resident=45, ema=0, num_seeds=2, num_complete=2)
                self.owned(b)
                self.schedule()
                self.assertEqual(a.state, 'downloading')
                self.assertEqual(b.state, 'stoppedDL')

    def test_prune_other_downloader_preserves_spare_started_for_active_downloader(self):
        self.p.BACKLOG_DRAIN_EXIT = -1
        task = self.partial('still', 4 * GIB, 22 * GIB, state='downloading', time_active=3600,
                            dlspeed=0, num_seeds=2, added_on=self.clock.time() - 36 * HOUR)
        self.mark_slow(task, 0)
        for key in list(self.p._schedule_tables):
            self.p._save_schedule_entries(key)
        self.fresh_new('new', 32, num_seeds=50, num_complete=50)
        self.p._spare_started = {'still'}
        self.p._spare_started_sessions = {('qb', 'still'): task.added_on, ('qb2', 'still'): 100}
        self.p._current_downloader = 'qb2'
        self.p._prune_downloader_state('qb2', [])
        self.p._current_downloader = 'qb'
        self.assertIn('still', self.p._spare_started)
        self.assertIn(('qb', 'still'), self.p._spare_started_sessions)
        middle = self.partial('middle', 10 * GIB, 5 * GIB)
        self.owned(middle)
        now = self.clock.time()
        self.p.data['threshold_switch'] = {
            'middle': dict(action='pause', ts=now - 100),
            'still': dict(action='resume', ts=now - 600),
        }
        self.budget(40)
        self.schedule()
        self.assertEqual(task.state, 'stoppedDL')
        self.assertEqual(self.torrents['new'].state, 'downloading')
