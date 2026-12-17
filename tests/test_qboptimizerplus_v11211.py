import json
from unittest.mock import Mock, call, patch

from test_qboptimizerplus_v1121 import GIB, Obj
from test_qboptimizerplus_v1127 import MIB, SchedulingReplay


class SelectionTests(SchedulingReplay):
    def test_scoped_ema_decays_only_when_paused_and_once_on_resume(self):
        task = self.sized('old', 5, state='downloading', dlspeed=9 * MIB)
        self.schedule()
        self.downloader.stop(['old'])
        self.next_round(7200)
        p = self.plugin
        ema = p._session_speeds([task])
        for _ in range(2):
            self.assertEqual(p._effective_schedule_speed(task, ema, {}, self.clock.time()), 5)
        self.assertEqual(p.data['speed_ema']['old'], 9)
        p._current_downloader = 'other'
        self.assertFalse(p._session_speeds([task]))
        p._current_downloader = 'qb'
        p.data['threshold_switch'] = {'old': dict(action='resume', ts=self.clock.time())}
        task.state = 'downloading'
        task.dlspeed = MIB
        self.schedule()
        self.assertEqual(p.data['speed_ema']['old'], 2.6)
        task.added_on += 1
        p._prune_downloader_state('qb', self.snapshot())
        self.assertFalse(p._session_speeds([task]))

    def test_invalid_speed_and_untrusted_seeds_are_not_hot(self):
        task = self.new('new', num_seeds=30)
        for value in (None, True, -1, float('nan'), float('inf')):
            self.assertFalse(self.plugin._is_hot_for_selection(task, value, value))
        self.assertTrue(self.plugin._hot_candidate(task))
        self.plugin._schedule_entries('probed_seeders')['new'] = self.entry(task, source='tracker', seeders=3)
        self.assertTrue(self.plugin._is_hot_for_selection(task, None))
        self.assertFalse(self.plugin._is_hot_for_selection(task, .1))
        self.assertTrue(self.plugin._is_hot_for_selection(task, .1, 3))
        self.assertTrue(self.plugin._is_hot_for_selection(task, 3))

    def test_dead_slow_loses_credit_and_cannot_win_sixth_round(self):
        t = self.sized('dead', 5, time_active=3600, num_complete=0)
        self.plugin.data.update(threshold_paused=['dead'], speed_ema={'dead': 0},
                                wait_credit={'dead': dict(credit=6, ts=self.clock.time())},
                                slow_backlog_state={'qb': {'dead': self.entry(t, confirmed_slow=True)}},
                                slow_fair_counter={'qb': 5})
        for i in range(50):
            self.sized(str(i), 5)
        self.budget(5)
        self.schedule()
        self.assertEqual(self.plugin.data['wait_credit']['dead']['credit'], 0)
        self.assertEqual(t.state, 'stoppedDL')

    def test_competitive_hot_caps_large_old_and_slow_fair_slots(self):
        self.plugin._fair_round = 6
        items = [('old', 48 * GIB, 9), ('slow', 48 * GIB, 1), ('hot', 45 * GIB, 5)]
        plan = self.plugin._drain_select(items, 50 * GIB, set(), {'slow'}, set(), {'slow': {'credit': 6}},
                                         {}, [], {'hot', 'old'}, {'slow'}, hot={'hot'}, long_wait=['old'])
        self.assertEqual(plan['chosen'], {'hot'})

    def test_quota_is_spent_on_winners_in_dp_and_density_fill(self):
        items = [('big', 9 * GIB, 1), ('held', 8 * GIB, 8), ('small', GIB, 4), ('tiny', 100, 3)]
        self.plugin._fair_round = 1
        self.plugin._new_starts = 14
        plan = self.plugin._drain_select(items, 10 * GIB, set(), set(), set(), {}, {}, [],
                                         {'big', 'small', 'tiny'}, set())
        self.assertEqual(plan['chosen'], {'held', 'small'})

    def test_shared_path_and_thaw_slot_go_to_higher_value(self):
        self.plugin._spool_thaw_slots = 1
        for key in ('slow', 'fast'):
            self.new(key, time_active=100, content_path=str(self.root / 'same.mkv'),
                     files=[self.file('same.mkv')])
        self.plugin.data.update(threshold_paused=['slow', 'fast'], speed_ema={'slow': .1, 'fast': 8})
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['fast'])


class LowThroughputTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.task = self.sized('low', 12, state='downloading', time_active=3600, downloaded=100, dlspeed=MIB / 10)
        self.plugin.data['threshold_switch'] = {'low': dict(action='resume', ts=self.clock.time())}
        self.plugin.data['probe_speed_meta'] = {'qb': {'low': self.entry(self.task, speed=20)}}
        self.budget(15)
        for i in range(50):
            self.sized('huge' + str(i), 30)

    def tick(self, seconds=300):
        self.next_round(seconds)
        self.task.downloaded += 100
        self.schedule()

    def prepare(self, size=12):
        self.tick(0)
        self.tick()
        self.downloader.stop_torrents.assert_not_called()
        ready = self.sized('ready', size)
        self.plugin.data['probed_seeders'] = {'qb': {'ready': self.entry(ready, source='tracker', seeders=3)}}
        return ready

    def test_600_seconds_overrides_prior_and_sets_full_cooldown(self):
        ready = self.prepare()
        self.tick()
        self.assertEqual(ready.state, 'downloading')
        self.assertEqual(self.task.state, 'stoppedDL')
        self.assertTrue(self.plugin.data['threshold_switch']['low']['yield_pause'])
        self.assertGreater(self.plugin.data['slow_backlog_state']['qb']['low']['positive_until'], self.clock.time())
        self.tick(1799)
        self.assertEqual(self.task.state, 'stoppedDL')

    def test_no_yield_when_replacement_fits_baseline(self):
        ready = self.prepare(3)
        self.plugin.data['probe_speed_meta']['qb']['ready'] = self.entry(ready, speed=5)
        self.tick()
        self.downloader.stop_torrents.assert_not_called()

    def test_readded_substitute_aborts_before_pause(self):
        self.prepare()
        snapshot = self.downloader.snapshot

        def readded(torrent_hashes=None):
            rows = snapshot(torrent_hashes)
            if torrent_hashes == 'ready':
                rows[0].added_on += 1
            return rows

        self.qbc.torrents_info.side_effect = readded
        self.tick()
        self.downloader.stop_torrents.assert_not_called()
        self.downloader.start_torrents.assert_not_called()

    def test_invalid_byte_counter_breaks_sampling(self):
        self.tick(0)
        for value in (None, float('nan'), True, -1):
            self.task.downloaded = value
            self.next_round(300)
            self.schedule()
            self.assertNotIn('low_since', self.plugin.data['slow_backlog_state']['qb']['low'])
        self.downloader.stop_torrents.assert_not_called()

    def test_counter_jump_and_gap_clear_streak(self):
        self.prepare()
        self.task.downloaded = 300 * MIB
        self.tick()
        self.tick(451)
        self.task.downloaded = 0
        self.tick()
        self.assertNotIn('low_since', self.plugin.data['slow_backlog_state']['qb']['low'])
        self.downloader.stop_torrents.assert_not_called()

    def test_live_acceleration_aborts_pause(self):
        self.prepare()
        original = self.downloader.snapshot

        def live(torrent_hashes=None):
            result = original(torrent_hashes)
            if torrent_hashes == 'low':
                result[0].dlspeed = MIB
            return result

        self.qbc.torrents_info.side_effect = live
        self.tick()
        self.downloader.stop_torrents.assert_not_called()
        self.downloader.start_torrents.assert_not_called()

    def test_pause_failure_prevents_replacement(self):
        self.prepare()
        self.downloader.stop_torrents.side_effect = [False]
        self.tick()
        self.downloader.start_torrents.assert_not_called()

    def test_delayed_pause_is_confirmed_before_starting_substitute(self):
        ready = self.prepare()
        self.downloader.stop_torrents.side_effect = lambda ids: True

        def delayed(torrent_hashes=None):
            result = self.downloader.snapshot(torrent_hashes)
            if torrent_hashes == 'low' and self.downloader.stop_torrents.called:
                self.downloader.stop(['low'])
            return result

        self.qbc.torrents_info.side_effect = delayed
        self.tick()
        self.assertEqual(ready.state, 'downloading')
        self.assertIn('low', self.plugin.data['threshold_paused'])
        self.assertTrue(self.plugin.data['threshold_switch']['low']['yield_pause'])

    def test_unconfirmed_pause_neither_spends_capacity_nor_claims_pause(self):
        self.prepare()
        self.downloader.stop_torrents.side_effect = lambda ids: True
        self.tick()
        self.downloader.start_torrents.assert_not_called()
        self.assertNotIn('low', self.plugin.data['threshold_paused'])
        self.assertEqual(self.plugin.data['threshold_switch']['low']['action'], 'resume')

    def test_sprint_detected_during_pause_recheck_cancels_swap(self):
        self.prepare()
        read = self.qbc.torrents_files.side_effect
        reads = 0

        def refreshed(torrent_hash):
            nonlocal reads
            files = read(torrent_hash)
            if torrent_hash == 'low':
                reads += 1
                if reads > 1:
                    files[0].progress = .9
            return files

        self.qbc.torrents_files.side_effect = refreshed
        self.tick()
        self.assertGreater(reads, 1)
        self.downloader.stop_torrents.assert_not_called()
        self.downloader.start_torrents.assert_not_called()

    def test_rejected_replacement_rolls_back(self):
        self.prepare()
        self.downloader.refused.add('ready')
        self.tick()
        self.assertEqual(self.downloader.start_torrents.call_args_list, [call(ids=['ready']), call(ids=['low'])])
        self.assertEqual(self.task.state, 'downloading')
        self.assertNotIn('low', self.plugin.data['threshold_paused'])

    def test_unknown_replacement_keeps_capacity_reserved(self):
        self.prepare()
        self.downloader.timeout_after_start.add('ready')
        self.tick()
        self.assertTrue(self.plugin._uncertain_start)
        self.assertEqual(self.task.state, 'stoppedDL')
        self.assertEqual(self.plugin._spool_reserved, 12 * GIB)

    def test_precheck_abort_preserves_baseline_resume_and_rollback_clears_metric(self):
        ready = self.prepare()
        hot = self.sized('hot', 2)
        self.plugin.data['probe_speed_meta']['qb']['hot'] = self.entry(hot, speed=8)
        original = self.downloader.snapshot

        def live(torrent_hashes=None):
            result = original(torrent_hashes)
            if torrent_hashes == 'low':
                result[0].dlspeed = MIB
            return result

        self.qbc.torrents_info.side_effect = live
        metrics = self.metrics()
        self.tick()
        self.downloader.stop_torrents.assert_not_called()
        self.assertEqual(hot.state, 'downloading')
        self.assertEqual(ready.state, 'stoppedDL')
        self.assertEqual(metrics['admission']['low_throughput_yield'], 0)

        self.downloader.stop(['hot'])
        self.torrents.pop('hot')
        self.qbc.torrents_info.side_effect = original
        self.downloader.refused.add('ready')
        self.task.dlspeed = MIB / 10
        self.tick(0)
        self.tick()
        self.tick()
        metrics = self.metrics()
        self.tick()
        self.assertEqual(self.task.state, 'downloading')
        self.assertEqual(metrics['admission']['low_throughput_yield'], 0)


class PackAdmissionTests(SchedulingReplay):
    def pack(self, key, **fields):
        return self.new(key, size=24 * GIB, seq_dl=True, content_path=str(self.root / key),
                        files=[self.file(f'{key}/E{i}.mkv', size=2 * GIB) for i in range(12)], **fields)

    def quick(self):
        self.plugin._enabled = self.plugin._enable_spool_guard = True
        self.plugin.data['backlog_drain_state'] = {'qb': True}
        self.sample(100)
        self.plugin.quick_refill()
        return json.loads(self.log.info.call_args.args[0].split('】', 1)[1])

    def test_pack_larger_than_raw_budget_uses_verified_weight(self):
        self.pack('pack')
        self.budget(8)
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['pack'])
        self.assertEqual(self.plugin._spool_reserved, 6 * GIB)

    def test_attachment_weight_and_side_block(self):
        task = self.pack('pack', state='downloading')
        self.files['pack'].append(self.file('pack/extra.bin', size=4 * GIB, progress=.25))
        info = self.plugin._remaining_download_info(self.downloader, task)
        guard = dict(blocked=False, backlog=False, side_blocked=False)
        self.plugin._evidence_cache['pack'] = guard
        self.assertEqual(self.plugin._effective_download_weight(self.downloader, task, info, set()), 9 * GIB)
        guard['side_blocked'] = True
        self.assertEqual(self.plugin._effective_download_weight(self.downloader, task, info, set()), 27 * GIB)

    def test_four_pack_preflights_rotate(self):
        for i in range(9):
            self.pack(str(i))
        self.budget(5)
        self.schedule()
        self.assertEqual(self.plugin._pack_preflights, set('0123'))
        self.next_round()
        self.schedule()
        self.assertEqual(self.plugin._pack_preflights, set('4567'))
        self.downloader.start_torrents.assert_not_called()

    def test_pack_window_only_preflights_overbudget_and_keeps_hot_ahead(self):
        for i in range(4):
            self.new(f'fit{i}', size=6 * GIB, seq_dl=True, content_path=str(self.root / f'fit{i}'),
                     files=[self.file(f'fit{i}/E{j}.mkv', size=2 * GIB) for j in range(3)])
        for i in range(4):
            self.pack(f'over{i}')
        hot = self.sized('hot', 4)
        self.plugin.data['probe_speed_meta'] = {'qb': {'hot': self.entry(hot, speed=10)}}
        self.plugin._new_starts = self.plugin.MAX_ADD_STOPPED_ADMIT_PER_RUN - 2
        self.budget(8)
        self.schedule()
        self.assertEqual(hot.state, 'downloading')
        self.assertTrue(self.plugin._pack_preflights <= {'over0', 'over1', 'over2', 'over3'})
        self.assertFalse(self.plugin._pack_preflights & {'fit0', 'fit1', 'fit2', 'fit3'})

    def test_single_extra_window_fills_hole_after_large_batch(self):
        for i in range(15):
            self.sized(f'a{i:02}', 13)
        self.sized('b', 6)
        self.budget(20)
        self.schedule()
        self.assertEqual(self.plugin._spool_reserved, 19 * GIB)
        self.assertLessEqual(len(self.plugin._checked_new), 30)

    def test_quick_single_hot_pack_respects_real_weight_and_no_pause(self):
        tasks = [self.pack(key) for key in ('a', 'b', 'c')]
        self.plugin.data['probe_speed_meta'] = {'qb': {t.hash: self.entry(t, speed=4) for t in tasks}}
        self.plugin._get_free_space_gb.return_value = 65
        stats = self.quick()
        self.assertEqual((stats['started'], stats['checked']), (1, 1))
        self.assertEqual(self.plugin._spool_reserved, 6 * GIB)
        self.downloader.stop_torrents.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_unknown_weight_and_speed_gate_have_null_budget(self):
        task = self.new('unknown', state='downloading', files=[])
        stats = self.quick()
        self.assertEqual(stats['skip_reason'], 'weight_unknown')
        self.assertIsNone(stats['budget_gb'])
        self.clock.sleep(60)
        self.plugin._get_free_space_gb.return_value = 58
        task.dlspeed = 60 * MIB
        stats = self.quick()
        self.assertEqual(stats['skip_reason'], 'speed_gate')
        self.assertIsNone(stats['budget_gb'])

    def test_quick_overbudget_pack_requires_measured_speed(self):
        task = self.pack('unmeasured')
        self.plugin.data['probed_seeders'] = {'qb': {task.hash: self.entry(task, source='tracker', seeders=10)}}
        self.plugin._get_free_space_gb.return_value = 65
        stats = self.quick()
        self.assertEqual(stats['checked'], 0)
        self.downloader.start_torrents.assert_not_called()

    def test_quick_formal_ema_pack_can_start_under_ten_gib(self):
        task = self.pack('measured')
        self.files[task.hash] = self.files[task.hash][:4]
        task.size = 8 * GIB
        self.plugin.data['speed_ema_meta'] = {'qb': {task.hash: self.entry(task, ema=5)}}
        self.plugin._get_free_space_gb.return_value = 58
        stats = self.quick()
        self.assertEqual(stats['started'], 1)
        self.assertEqual(self.plugin._spool_reserved, 6 * GIB)

    def test_quick_budget_reasons_split_running_disk_spool_and_frozen(self):
        self.plugin._get_free_space_gb.return_value = 50
        self.assertEqual(self.quick()['skip_reason'], 'disk_budget')
        self.sized('running', 17, state='downloading')
        self.clock.sleep(60)
        self.plugin._get_free_space_gb.return_value = 65
        self.assertEqual(self.quick()['skip_reason'], 'running_weight')
        self.clock.sleep(60)
        self.plugin._get_free_space_gb.return_value = 100
        with patch.object(self.plugin, '_refresh_spool', side_effect=lambda: setattr(self.plugin, '_spool_admit_bytes', GIB)):
            self.assertEqual(self.quick()['skip_reason'], 'spool_budget')
        self.clock.sleep(60)
        self.plugin.data['spool_backpressure_state'] = {'qb': dict(frozen=True)}
        self.assertEqual(self.quick()['skip_reason'], 'spool_frozen')


class EpisodePathTests(SchedulingReplay):
    def episode(self, key, name=None, attachment=False, **fields):
        name = name or key
        files = [self.file('Show/' + name + '.mkv')]
        if attachment:
            files.append(self.file('Show/shared.srt'))
        return self.new(key, name='Show', content_path=str(self.root / 'Show' / (name + '.mkv')),
                        files=files, **fields)

    def test_concurrent_episodes_and_directory_safety_for_probes(self):
        first = self.episode('E04', state='downloading', downloaded=55)
        second = self.episode('E05')
        (self.root / 'Show').mkdir()
        (self.root / 'Show/E04.mkv.!qB').touch()
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['E05'])
        self.assertIn(second.content_path, self.plugin._started_paths)
        self.assertNotIn(str(self.root / 'Show'), self.plugin._started_paths)
        self.assertIn(str(self.root / 'Show'), self.plugin._schedule_paths(first))
        self.plugin._quick_mode = True
        self.assertIn(str(self.root / 'Show'), self.plugin._main_paths(second))

    def test_new_episode_pair_and_shared_attachment(self):
        self.episode('E04', attachment=True)
        self.episode('E05', attachment=True)
        self.episode('E06')
        self.episode('dup', name='E04')
        self.schedule()
        self.assertEqual(self.downloader.start_torrents.call_args_list, [call(ids=['E04']), call(ids=['E06'])])

    def test_managed_exact_file_conflict_cannot_use_directory_exemption(self):
        main = self.episode('main', name='E04', progress=.4, downloaded=400, time_active=1000)
        self.files['main'][0].progress = .4
        self.episode('other', name='E04')
        (self.root / 'Show').mkdir()
        (self.root / 'Show/E04.mkv.!qB').write_bytes(bytes(400))
        self.plugin._save_threshold_paused({main.hash}, self.snapshot())
        self.schedule()
        self.downloader.start_torrents.assert_not_called()

    def test_directory_mismatch_and_symlink_fall_back_to_top(self):
        task = self.episode('E04')
        self.plugin._get_torrent_files(self.downloader, task.hash)
        folder = self.root / 'Show'
        for content in (str(folder), str(folder / 'other.mkv')):
            with patch.object(task, 'content_path', content):
                self.assertIn(str(folder), self.plugin._main_paths(task))
        folder.mkdir()
        (folder / 'E04.mkv').symlink_to(self.root / 'elsewhere')
        self.assertIn(str(folder), self.plugin._main_paths(task))

    def test_stale_directory_backoff_thaws_for_verified_leaf(self):
        self.episode('E04', state='downloading')
        task = self.episode('E05')
        (self.root / 'Show').mkdir()
        self.plugin._backoff_entries()[task.hash] = self.entry(
            task, reason='path_conflict', paths=[str(self.root / 'Show')], until=self.clock.time() + 600)
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['E05'])

    def test_matching_content_path_first_across_and_within_groups(self):
        for i in range(14):
            for suffix in ('a', 'b'):
                self.new(str(i) + suffix, name=f'A{i}')
        for i in range(50):
            self.episode(f'Z{i:02}')
        self.episode('000', name='Z00')
        with patch.object(self.plugin, '_dedupe_file_groups') as groups:
            self.plugin._dedupe_torrents(self.downloader, self.snapshot())
        self.assertEqual({t.hash for t in groups.call_args_list[0].args[1][:2]}, {'Z00', '000'})
        self.assertEqual(groups.call_count, 10)
        self.assertEqual(self.plugin._dedupe_members, 40)

    def test_large_shared_folder_does_not_starve_other_shows_or_main_window(self):
        (self.root / 'BigShow').mkdir()
        (self.root / 'BigShow/existing.mkv.!qB').touch()
        for i in range(20):
            self.new(f'big{i:02}', name='BigShow',
                     content_path=str(self.root / 'BigShow' / f'E{i:02}.mkv'),
                     files=[self.file(f'BigShow/E{i:02}.mkv')])
        self.episode('E04', state='downloading', downloaded=55)
        self.episode('E05')
        (self.root / 'Show').mkdir()
        (self.root / 'Show/E04.mkv.!qB').touch()
        hot = self.sized('hot_movie', 2)
        self.plugin.data['probe_speed_meta'] = {'qb': {'hot_movie': self.entry(hot, speed=12)}}
        self.budget(10)
        self.schedule()
        self.assertEqual(self.torrents['E05'].state, 'downloading')
        self.assertEqual(hot.state, 'downloading')
        self.assertLessEqual(len(self.plugin._path_preflights), self.plugin.MAX_PATH_PREFLIGHTS)
        self.assertFalse(any(h.startswith('big') for h in self.plugin._path_preflights))
        self.assertLessEqual(len(self.plugin._checked_new | self.plugin._path_preflights),
                             self.plugin.MAX_ADD_STOPPED_CHECKS)

    def test_empty_leftover_folder_releases_fresh_episodes_without_preflight_reads(self):
        (self.root / 'EmptyShow').mkdir()
        for i in range(12):
            self.new(f'ep{i:02}', name='EmptyShow',
                     content_path=str(self.root / 'EmptyShow' / f'E{i:02}.mkv'),
                     files=[self.file(f'EmptyShow/E{i:02}.mkv')])
        occupied = self.plugin._occupied_paths(self.downloader, self.snapshot())
        self.assertFalse(occupied)
        self.assertFalse(self.plugin._path_preflights)
        self.qbc.torrents_files.assert_not_called()

    def test_path_preflight_cursor_rotates_to_skipped_large_group(self):
        for folder, count in [('A_Mid', 6), ('B_Big', 11), ('C_Small', 2)]:
            (self.root / folder).mkdir()
            (self.root / folder / 'seed.mkv.!qB').touch()
            for i in range(count):
                self.new(f'{folder}_{i}', name=folder,
                         content_path=str(self.root / folder / f'E{i:02}.mkv'),
                         files=[self.file(f'{folder}/E{i:02}.mkv')])
        first = self.plugin._plan_path_preflights(self.snapshot(), set())
        self.assertEqual({h.split('_')[0] for h in first}, {'A', 'C'})
        self.plugin._path_preflights.clear()
        second = self.plugin._plan_path_preflights(self.snapshot(), set())
        self.assertEqual({h.split('_')[0] for h in second}, {'B'})


class MovedShellTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.plugin._enable_spool_guard = True
        self.sample(100)
        self.target = self.root / 'library.mkv'
        self.target.write_bytes(bytes(1000))
        self.shell = self.new('shell')
        self.history_row = self.row('shell.mkv', dest=str(self.target), download_hash='gone')
        self.rows = [self.history_row]
        self.write_receipts(self.receipt(self.history_row))
        self.downloads.get_by_hash.return_value = Obj(username='RSS订阅', download_hash='shell')
        self.plugin._original_identity = Mock(side_effect=AssertionError('当前精确源不应调用媒体识别'))
        self.snapshot()

    def verify(self):
        if self.plugin._upload_blocked(self.downloader, self.shell, refresh=True):
            return False
        return self.plugin._verified_moved_shell(
            self.shell, self.plugin._get_torrent_files(self.downloader, 'shell'))

    def test_strict_automatic_sources(self):
        for name in ('RSS', '订阅', ' RSS_订阅 ', 'Subscribe', 'ＲＡＮＫ', '榜单', 'popular', 'qb种子优化'):
            self.assertTrue(self.plugin._automatic_source(Obj(username=name)), name)
        for name in ('F' + 'rank', 'popularuser', 'myRSS', '订阅者', 'qb种子优化测试', None):
            self.assertFalse(self.plugin._automatic_source(Obj(username=name)), name)

    def test_current_source_same_hash_at_cutoff_removed_and_counted(self):
        self.history_row.ts = self.shell.added_on - 60
        self.history_row.download_hash = self.shell.hash
        self.run_round()
        self.qbc.torrents_delete.assert_called_once_with(torrent_hashes='shell', delete_files=False)
        self.assertTrue(any('清理已整理移走的种子: 1个' in c.args[0] for c in self.log.info.call_args_list))
        self.plugin._original_identity.assert_not_called()
        self.assertTrue(self.target.exists())

    def test_current_source_cross_hash_owner_gone(self):
        self.schedule()
        self.qbc.torrents_delete.assert_called_once_with(torrent_hashes='shell', delete_files=False)
        self.plugin._original_identity.assert_not_called()

    def test_tied_latest_failure_cannot_authorize_deletion(self):
        self.rows.append(self.row('shell.mkv', dest=str(self.target), status=False, download_hash='gone'))
        self.assertFalse(self.verify())
        self.qbc.torrents_delete.assert_not_called()

    def test_cross_hash_exact_source_without_spool_guard(self):
        self.plugin._enable_spool_guard = False
        self.write_receipts()
        self.assertTrue(self.verify())
        self.plugin._original_identity.assert_not_called()

    def test_unconfirmed_wrong_size_deselected_and_wrong_source_preserved(self):
        self.assertTrue(self.verify())
        self.downloads.get_by_hash.return_value.download_hash = 'other'
        self.assertFalse(self.verify())
        self.downloads.get_by_hash.return_value.download_hash = 'shell'
        self.downloads.get_by_hash.return_value.username = 'F' + 'rank'
        self.assertFalse(self.verify())
        self.downloads.get_by_hash.return_value.username = 'RSS'
        self.target.write_bytes(bytes(999))
        self.assertFalse(self.verify())
        self.target.write_bytes(bytes(1000))
        self.files['shell'][0].priority = 0
        self.assertFalse(self.verify())
        self.files['shell'][0].priority = 1
        self.write_receipts()
        self.assertFalse(self.verify())
        self.write_receipts(self.receipt(self.history_row))
        self.history_row.size = 0
        self.assertFalse(self.verify())
        self.qbc.torrents_delete.assert_not_called()

    def test_previous_history_still_requires_original_identity(self):
        self.history_row.ts = self.shell.added_on - 61
        self.plugin._original_identity = Mock(return_value=None)
        self.assertFalse(self.verify())
        self.plugin._original_identity.assert_called_once_with(self.shell)

    def test_prior_history_with_overlapping_cache_still_rechecks_owner(self):
        self.assertTrue(self.verify())
        self.history_row.ts = self.shell.added_on - 61
        self.guard('shell')['prior_moved'] = {'0': dict(src=self.history_row.src, dest=self.history_row.dest)}
        self.new('gone', state='downloading', progress=.1)
        self.plugin._original_identity = Mock(return_value=True)
        for _ in range(2):
            self.next_round(1)
            self.assertFalse(self.verify())
            self.assertIn('0', self.guard('shell')['prior_moved'])
            self.assertFalse(self.plugin._evidence_cache['shell']['library'])

    def test_only_diskless_completed_owner_releases_exact_path(self):
        owner = self.new('gone', state='stoppedUP', progress=1)
        for state in ('stoppedUP', 'pausedUP'):
            owner.state = state
            self.next_round(1)
            self.assertTrue(self.verify())
        self.plugin.data['replacement_pending'] = {'gone': {'downloader': 'qb'}}
        self.next_round(1)
        self.assertFalse(self.verify())
        self.plugin.data.pop('replacement_pending')
        payload = self.root / 'gone.mkv.!qB'
        payload.touch()
        self.next_round(1)
        self.assertFalse(self.verify())
        payload.unlink()
        for state, progress in [('uploading', 1), ('stoppedDL', 0), ('downloading', .5)]:
            owner.state, owner.progress = state, progress
            self.next_round(1)
            self.assertFalse(self.verify())

    def test_confirmed_cache_requires_live_receipt_target_and_no_failure(self):
        self.assertTrue(self.verify())
        self.rows = []
        self.plugin._original_identity = Mock(return_value=True)
        self.next_round(1)
        self.assertTrue(self.verify())
        self.assertEqual(self.plugin._evidence_cache['shell']['live_cache'], {0})
        self.target.write_bytes(b'short')
        self.assertFalse(self.verify())
        self.assertFalse(self.plugin._evidence_cache['shell']['library'])
        self.target.write_bytes(bytes(1000))
        self.write_receipts()
        self.assertFalse(self.verify())
        self.assertFalse(self.plugin._evidence_cache['shell']['library'])
        self.write_receipts(self.receipt(self.history_row))
        self.rows = [self.row('shell.mkv', status=False, ts=self.clock.time())]
        self.next_round(1)
        self.assertFalse(self.verify())
        self.assertFalse(self.plugin._evidence_cache['shell']['library'])

    def test_quick_handoff_precedes_backoff_in_main_round(self):
        self.plugin._enabled = True
        self.plugin.data['backlog_drain_state'] = {'qb': True}
        self.plugin.quick_refill()
        self.qbc.torrents_delete.assert_not_called()
        self.assertEqual(self.plugin.data['add_stopped_backoff']['qb']['shell']['reason'], 'all_moved')
        self.assertEqual(self.plugin.data['moved_shells_pending']['qb']['shell']['origin'], 'quick')
        self.run_round()
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='shell')
        for key in ('file_upload_guard', 'add_stopped_backoff', 'moved_shells_pending'):
            self.assertNotIn('shell', self.plugin.data[key]['qb'])

    def start_guarded_shell(self):
        self.shell.time_active = 900
        self.shell.progress = .7
        self.shell.downloaded = 700
        self.files['shell'][0].progress = .7
        self.history_row.download_hash = 'shell'
        self.plugin.data['file_upload_guard'] = {'qb': {'shell': self.entry(
            self.shell, guard_paused=True, guard_pause_added_on=self.shell.added_on)}}
        self.next_round(1)

    def test_guard_relinquishes_only_after_verified_save_and_record_only_delete(self):
        self.start_guarded_shell()
        save = self.plugin.save_data

        def ignore_pending(key, value):
            if key != 'moved_shells_pending':
                return save(key, value)

        with patch.object(self.plugin, 'save_data', side_effect=ignore_pending):
            self.plugin._recheck_upload_guard_paused(self.downloader, self.snapshot())
        self.assertTrue(self.guard('shell')['guard_paused'])
        self.assertNotIn('shell', self.plugin._schedule_entries('moved_shells_pending'))
        self.next_round(1)
        self.plugin._recheck_upload_guard_paused(self.downloader, self.snapshot())
        self.assertNotIn('guard_paused', self.guard('shell'))
        self.assertEqual(self.plugin.data['moved_shells_pending']['qb']['shell']['origin'], 'guard')
        self.assertEqual(self.plugin._review_moved_shells(self.downloader, self.snapshot()), 1)
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='shell')
        self.downloader.start_torrents.assert_not_called()
        self.assertTrue(self.target.exists())

    def test_delete_unconfirmed_readded_and_timeout_after_real_departure(self):
        self.assertTrue(self.verify())
        self.plugin._queue_moved_shell(self.shell, 'quick')
        self.qbc.torrents_delete.side_effect = lambda **kwargs: True
        self.assertEqual(self.plugin._review_moved_shells(self.downloader, self.snapshot()), 0)
        self.assertIn('shell', self.plugin.data['moved_shells_pending']['qb'])
        self.assertNotIn('shell', self.plugin._removed_hashes)

        def readd(**kwargs):
            self.shell.added_on += 1

        self.qbc.torrents_delete.side_effect = readd
        self.next_round(601)
        self.write_receipts(self.receipt(self.history_row))
        self.assertEqual(self.plugin._review_moved_shells(self.downloader, self.snapshot()), 0)
        self.assertNotIn('shell', self.plugin._removed_hashes)
        self.plugin._prune_downloader_state('qb', self.snapshot())
        self.assertFalse(self.plugin.data['moved_shells_pending']['qb'])

        def timeout(**kwargs):
            self.downloader.delete(**kwargs)
            raise TimeoutError

        self.next_round(1)
        self.qbc.torrents_delete.side_effect = timeout
        self.assertTrue(self.verify())
        self.plugin._queue_moved_shell(self.shell, 'quick')
        self.assertEqual(self.plugin._review_moved_shells(self.downloader, self.snapshot()), 1)
        self.assertIn('shell', self.plugin._removed_hashes)

    def test_guard_shell_with_returning_payload_returns_to_guard_ownership(self):
        self.start_guarded_shell()
        self.plugin._recheck_upload_guard_paused(self.downloader, self.snapshot())
        (self.root / 'shell.mkv').write_bytes(bytes(700))
        self.next_round()
        self.assertEqual(self.plugin._review_moved_shells(self.downloader, self.snapshot()), 0)
        self.assertTrue(self.guard('shell')['guard_paused'])
        self.assertFalse(self.plugin.data['moved_shells_pending']['qb'])
        self.qbc.torrents_delete.assert_not_called()

    def test_review_caps_eight_and_rejects_changed_manifest(self):
        self.assertTrue(self.verify())
        self.plugin._queue_moved_shell(self.shell, 'quick')
        self.files['shell'][0].name = 'other.mkv'
        for i in range(10):
            task = self.new('z' + str(i))
            self.plugin._get_torrent_files(self.downloader, task.hash)
            self.plugin._queue_moved_shell(task, 'quick')
        self.assertEqual(self.plugin._review_moved_shells(self.downloader, self.snapshot()), 0)
        self.assertEqual(len(self.plugin._reviewed_shells), 8)
        self.assertIn('shell', self.plugin._reviewed_shells)
        self.qbc.torrents_delete.assert_not_called()
        self.next_round(1)
        self.plugin._review_moved_shells(self.downloader, self.snapshot())
        self.assertEqual(len(self.plugin._reviewed_shells), 3)

    def test_dict_subclass_torrent_preserves_state_enum_after_review_delete(self):
        class AttrDictTorrent(dict):
            def __getattr__(self, item):
                try:
                    return self[item]
                except KeyError as err:
                    raise AttributeError(item) from err

            def __setattr__(self, key, value):
                self[key] = value

            @property
            def state_enum(self):
                st = str(self.get('state', '')).lower()
                return Obj(is_downloading=st in ('downloading', 'stalleddl'),
                           is_uploading=st in ('uploading', 'stalledup'))

        self.assertTrue(self.verify())
        self.plugin._queue_moved_shell(self.shell, 'quick')
        dl = self.sized('active', 2, state='downloading', dlspeed=5 * MIB)
        wrapped = {k: AttrDictTorrent(vars(v)) for k, v in self.torrents.items()}
        self.torrents.clear()
        self.torrents.update(wrapped)
        self.run_round()
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='shell')
        self.assertTrue(hasattr(self.plugin._as_torrent_obj(wrapped['active']), 'state_enum'))
        self.assertEqual(self.torrents['active'].state, 'downloading')
        self.assertFalse(self.log.error.called)


class GuardRecoveryTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.t = self.new('sticky')
        self.plugin.data['file_upload_guard'] = {'qb': {
            'sticky': self.entry(self.t, states={'0': 'UNKNOWN'}, unresolved=[0],
                                 unresolved_reasons={'0': 'transfer_evidence'})}}

    def blocked(self):
        return self.plugin._upload_blocked(self.downloader, self.t, refresh=True)

    def test_two_independent_clean_rounds_release_transfer_evidence(self):
        self.assertTrue(self.blocked())
        self.plugin._protected_hashes.clear()
        self.assertTrue(self.blocked())
        self.next_round()
        self.assertFalse(self.blocked())
        self.assertEqual(self.guard('sticky')['unresolved'], [])
        self.assertFalse(self.guard('sticky')['unresolved_reasons'])

    def test_no_release_for_vanished_local_or_skipped_files(self):
        for fields in (dict(had_local_payload=True), dict(skipped=[0]),
                       dict(unresolved_reasons={'0': 'local_vanished'})):
            self.plugin.data['file_upload_guard']['qb']['sticky'] = self.entry(
                self.t, **dict(dict(unresolved=[0], unresolved_reasons={'0': 'transfer_evidence'}), **fields))
            for _ in range(3):
                self.next_round()
                self.assertTrue(self.blocked())
                self.assertNotIn('clean_transfer_identity', self.guard('sticky'))

    def test_intervening_transfer_failure_resets_corroboration(self):
        self.assertTrue(self.blocked())
        self.rows = [self.row('sticky.mkv', status=False)]
        self.next_round()
        self.assertTrue(self.blocked())
        self.assertNotIn('clean_transfer_identity', self.guard('sticky'))
        self.rows = []
        self.next_round()
        self.assertTrue(self.blocked())
        self.assertNotIn('clean_transfer_identity', self.guard('sticky'))

    def test_unreadable_manifest_breaks_two_clean_rounds(self):
        self.assertTrue(self.blocked())
        self.next_round()
        with patch.object(self.qbc, 'torrents_files', side_effect=TimeoutError):
            self.assertTrue(self.blocked())
        self.next_round()
        self.assertTrue(self.blocked())
        self.next_round()
        self.assertFalse(self.blocked())


class DisklessAuditTests(SchedulingReplay):
    def completed(self, key, **fields):
        self.plugin.DISKLESS_TARGET_ROOTS = (str(self.root),)
        task = self.new(key, state='pausedUP', progress=1, **fields)
        for file in self.files[key]:
            file.progress = 1
        return task

    def audit(self):
        metrics = self.metrics()
        self.plugin._audit_diskless_completed(self.downloader, self.snapshot())
        audit = self.plugin.data['diskless_audit']['qb']
        self.assertEqual(metrics['admission']['diskless_audit'], audit)
        self.assertFalse(self.plugin._evidence_cache)
        self.assertNotIn('file_upload_guard', self.plugin.data)
        self.qbc.torrents_delete.assert_not_called()
        self.downloader.start_torrents.assert_not_called()
        return audit

    def test_rotates_ten_without_writing_cleanup_evidence(self):
        for i in range(13):
            self.completed(f'x{i:02}')
        stats = self.audit()
        self.assertEqual((stats['checked'], stats['cursor'], stats['missing_episode']), (10, 10, 10))
        self.next_round()
        self.qbc.torrents_files.reset_mock()
        stats = self.audit()
        self.assertEqual(self.qbc.torrents_files.call_args_list[0], call(torrent_hash='x10'))
        self.assertEqual(stats['cursor'], 7)

    def test_five_second_deadline_before_next_item(self):
        self.completed('x')
        self.completed('y')
        read = self.qbc.torrents_files.side_effect

        def delayed(torrent_hash):
            self.clock.sleep(5)
            return read(torrent_hash)

        self.qbc.torrents_files.side_effect = delayed
        stats = self.audit()
        self.assertTrue(stats['timed_out'])
        self.assertEqual(stats['checked'], 1)
        self.query.all.assert_not_called()

    def test_exact_cross_version_and_independent_failures(self):
        self.plugin._enable_spool_guard = True
        self.downloads.get_by_hash.side_effect = lambda key: Obj(download_hash=key, tmdbid=42)
        for key in ('exact', 'local', 'conflict', 'pending', 'missing'):
            self.completed(key)
        self.completed('other', files=[self.file('Show.S01E02.v1.mkv')])
        (self.root / 'local.mkv').write_bytes(b'x')
        for source, dest, tmdb, size in [('exact.mkv', 'one.mkv', 42, 1000),
                                         ('conflict.mkv', 'two.mkv', 43, 1000),
                                         ('pending.mkv', 'three.mkv', 42, 1000),
                                         ('Show.S01E02.v2.mkv', 'Show.S01E02.mkv', 42, 2500)]:
            path = self.root / dest
            path.write_bytes(bytes(size))
            self.rows.append(self.row(source, dest=str(path), tmdbid=tmdb, size=size, download_hash='departed'))
        self.write_receipts(self.receipt(self.rows[0]), self.receipt(self.rows[3]))
        stats = self.audit()
        for key in ('exact_complete', 'cross_version_complete', 'local_present', 'identity_conflict',
                    'missing_episode', 'upload_unconfirmed'):
            self.assertEqual(stats[key], 1, stats)
        self.assertEqual(stats['files']['cross_version'], 1)
        self.assertEqual(stats['errors'], 0)

    def test_episode_disagreement_does_not_count_as_cross_version(self):
        self.completed('other', files=[self.file('Show.S01E02.mkv')])
        self.downloads.get_by_hash.return_value = Obj(download_hash='other', tmdbid=42)
        target = self.root / 'Show.S01E03.mkv'
        target.write_bytes(bytes(1000))
        self.rows = [self.row('Other.S01E02.mkv', dest=str(target), tmdbid=42)]
        stats = self.audit()
        self.assertEqual(stats['cross_version_complete'], 0)
        self.assertEqual(stats['identity_conflict'], 1)

    def test_partial_local_pack_counts_missing_files_individually(self):
        self.completed('pack', files=[self.file('pack/E1.mkv'), self.file('pack/E2.mkv'), self.file('pack/E3.mkv')])
        (self.root / 'pack').mkdir()
        (self.root / 'pack/E1.mkv').touch()
        target = self.root / 'library.mkv'
        target.write_bytes(bytes(1000))
        self.rows = [self.row('pack/E2.mkv', dest=str(target), download_hash='pack')]
        stats = self.audit()
        self.assertEqual(stats['files'], {'local_present': 1, 'exact': 1, 'missing_episode': 1})
        self.assertEqual(stats['exact_complete'], 0)

    def test_early_return_logs_audit_even_for_excluded_task(self):
        self.completed('excluded', tags='keep')
        report = self.report()
        self.assertEqual(report['admission']['diskless_audit']['checked'], 1)
        self.qbc.torrents_delete.assert_not_called()

    def test_empty_tmdb_match_builds_episode_index_once_for_multi_episode_pack(self):
        self.completed('pack', files=[self.file(f'Show.S01E{i:02}.mkv') for i in range(1, 6)])
        self.downloads.get_by_hash.return_value = Obj(download_hash='pack', tmdbid=42)
        self.rows = [self.row(f'Other.S01E{i:02}.mkv', tmdbid=99) for i in range(1, 6)]
        original = self.plugin._field
        tmdbid_checks = 0

        def counting(row, field, default=None):
            nonlocal tmdbid_checks
            if field == 'tmdbid' and row in self.rows:
                tmdbid_checks += 1
            return original(row, field, default)

        with patch.object(self.plugin, '_field', side_effect=counting):
            stats = self.audit()
        self.assertEqual(stats['files']['missing_episode'], 5)
        self.assertEqual(tmdbid_checks, 5)

    def test_unconfirmed_receipt_short_circuits_before_target_stat(self):
        self.plugin._enable_spool_guard = True
        self.completed('pending')
        self.rows = [self.row('pending.mkv', dest=str(self.root / 'missing.mkv'), download_hash='pending')]
        self.write_receipts()
        with patch.object(self.plugin, '_same_size_target', side_effect=AssertionError('不应先做目标 stat')):
            stats = self.audit()
        self.assertEqual(stats['upload_unconfirmed'], 1)


class SearchAndMetadataTests(SchedulingReplay):
    def test_reannounce_only_running_unknown_seeders(self):
        for key, state in [('pause', 'stoppedDL'), ('dl', 'downloading'), ('stall', 'stalledDL')]:
            self.new(key, state=state, num_complete=0, time_active=3600)
        self.plugin.data['threshold_paused'] = ['pause']
        self.plugin._enable_zero_seed_clean = True
        self.plugin._verify_no_seeders = Mock(return_value=('unknown', ''))
        self.plugin._reannounce = Mock()
        self.plugin._clean_zero_seed_torrents(self.downloader, self.snapshot(), 'qb')
        self.assertEqual(self.plugin._verify_no_seeders.call_count, 3)
        self.plugin._reannounce.assert_called_once_with(self.downloader, ['dl', 'stall'])

    def test_keyword_after_filtered_media_search_uses_same_filters(self):
        old = self.torrent()
        self.search.process.return_value = [self.candidate(seeders=0), self.candidate('Knot.2021.BDMV')]
        self.search.search_by_title.side_effect = [[self.candidate('Knot.2021.720p', seeders=0), self.candidate()], []]
        self.submit.return_value = 'alternate'
        self.replace(old)
        self.search.process.assert_called_once()
        self.assertEqual(self.search.search_by_title.call_count, 2)
        self.submit.assert_called_once()
        self.assertEqual(self.submit.call_args.kwargs['context'].torrent_info.title, 'Knot.2021.2160p')
        self.qbc.torrents_delete.assert_not_called()

    def test_no_keyword_after_budget_or_timeout_no_false_empty_result(self):
        old = self.torrent()
        self.search.process.return_value = [self.candidate(size=300 * GIB)]
        self.replace(old)
        self.search.search_by_title.assert_not_called()
        self.plugin.data.pop('replacement_miss', None)
        self.next_round()
        self.plugin._cleanup_deadline = self.clock.time() + 45

        def slow(**kwargs):
            self.clock.sleep(45)
            return [self.candidate(seeders=0)]

        self.search.process.side_effect = slow
        self.replace(old)
        self.assertEqual(self.search.process.call_count, 2)
        self.search.search_by_title.assert_not_called()
        self.assertFalse(self.plugin._verified_empty_search(old))
        self.qbc.torrents_delete.assert_not_called()

    def test_exhausted_zero_byte_magnets_counted_only_after_48_hours(self):
        entries = {}
        for key, age in [('long', 48 * 3600), ('recent', 48 * 3600 - 1)]:
            t = self.new(key, files=[], size=0, added_on=self.clock.time() - age)
            entries[key] = self.entry(t, first=t.added_on, attempts=6, exhausted=True, paused=True,
                                      until=self.clock.time() + 3600)
        self.plugin.data['metadata_wait'] = {'qb': entries}
        metrics = self.metrics()
        self.plugin._schedule_metadata(self.downloader, self.snapshot())
        self.assertEqual(metrics['admission']['exhausted_magnets_48h'], 1)
        self.downloader.start_torrents.assert_not_called()
