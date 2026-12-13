from unittest.mock import Mock, call

from test_qboptimizerplus_v1121 import GIB
from test_qboptimizerplus_v1123 import SchedulingCase


class BacklogCase(SchedulingCase):
    def sized(self, key, gib, **fields):
        size = int(gib * GIB)
        return self.new(key, size=size, files=[self.file(key + '.mkv', size=size)], **fields)

    def budget(self, gib):
        self.plugin._fetch_qb_server_state.return_value = {'free_space_on_disk': (50 + gib) * GIB}

    def entry(self, torrent, **fields):
        return dict(added_on=torrent.added_on, ts=self.clock.time(), **fields)

    def light(self, budget=5 * GIB, speeds=None, **kwargs):
        self.paused = set()
        return self.plugin._probe_new_torrents(self.downloader, self.snapshot(), speeds if speeds is not None else {},
                                               self.paused, '', budget, lightweight=True, **kwargs)

    def mock_tracker(self, count=4):
        self.plugin._poll_tracker_seeders = Mock(side_effect=lambda obj, hashes, deadline: dict.fromkeys(hashes, count))


class BacklogWindowTests(BacklogCase):
    def test_mode_thresholds_and_downloader_isolation(self):
        plugin = self.plugin
        for count, expected in ((49, False), (50, True), (49, True), (36, True), (35, False), (49, False)):
            with self.subTest(count=count):
                self.assertEqual(plugin._backlog_mode(count), expected)
        self.assertEqual(plugin.data['slow_fair_counter']['qb'], 0)
        plugin._backlog_mode(50)
        plugin._current_downloader = 'other'
        self.assertFalse(plugin._backlog_mode(49))
        self.assertEqual(plugin.data['backlog_drain_state'], {'qb': True, 'other': False})

    def test_mode_counts_unfinished_owned_and_new_only(self):
        for i in range(48):
            self.new(str(i))
        self.new('manual', time_active=1)
        self.new('done', progress=1)
        self.new('paused', time_active=10)
        self.plugin.data['threshold_paused'] = ['paused', 'done']
        t = self.new('probe', time_active=10)
        self.plugin.data['probe_paused'] = {'qb': {'probe': self.entry(t)}}
        self.budget(0)
        self.schedule()
        self.assertTrue(self.plugin.data['backlog_drain_state']['qb'])
        self.plugin.data['backlog_drain_state']['qb'] = False
        t.added_on += 1
        self.next_round()
        self.schedule()
        self.assertFalse(self.plugin.data['backlog_drain_state']['qb'])

    def test_800_probe_pauses_bounded_and_formal_start_releases_ownership(self):
        owned = {}
        for i in range(800):
            t = self.new(f'{i:03}', downloaded=17, time_active=12, tags='')
            owned[t.hash] = self.entry(t)
        self.plugin.data['probe_paused'] = {'qb': owned}
        self.assertFalse(self.plugin._alive(self.snapshot()))
        self.assertEqual(len(self.plugin._alive(self.snapshot(), include_add_stopped=True)), 800)
        self.qbc.torrents_files.assert_not_called()
        self.run_round()
        self.assertEqual(self.plugin._new_starts, 15)
        self.assertEqual(len(self.plugin.data['probe_paused']['qb']), 785)
        self.assertFalse(self.plugin.data['threshold_paused'])
        self.assertLessEqual(self.qbc.torrents_files.call_count, 30)
        self.assertLessEqual(self.history.list_by_hash.call_count, 15)
        self.assertLessEqual(len(self.plugin._checked_new), 30)
        self.downloads.get_by_hash.assert_not_called()
        self.downloads.get_by_hashes.assert_not_called()
        self.assertEqual(self.torrents['000'].state, 'downloading')

    def test_probe_partial_and_local_paths_block_conflicting_new(self):
        first = self.new('partial', downloaded=1)
        second = self.new('local', time_active=1)
        (self.root / 'local.mkv.!qB').touch()
        self.plugin.data['probe_paused'] = {'qb': {t.hash: self.entry(t) for t in (first, second)}}
        paths = self.plugin._occupied_paths(self.downloader, self.snapshot())
        self.assertTrue({first.content_path, second.content_path} <= paths)
        self.qbc.torrents_files.assert_not_called()
        other = self.new('conflict', content_path=first.content_path)
        self.snapshot()
        self.assertFalse(self.plugin._start_guarded(self.downloader, other, occupied=paths))
        self.assertEqual(self.plugin._last_start_reason, 'path_conflict')

    def test_hot_first_recent_small_oldest_slots_and_tracker_zero_last(self):
        now = self.clock.time()
        recent = [self.sized(f'r{i:02}', 1, added_on=now - i, num_complete=0) for i in range(30)]
        old = [self.sized(f'old{i}', 7, added_on=now - 100000 - i) for i in range(2)]
        hot = self.sized('hot', 4, num_complete=0)
        fast = self.sized('fast', 5, num_complete=0)
        zero = self.sized('zero', 1, num_complete=3)
        weak = self.sized('weak', 1, num_complete=0)
        self.plugin.data['probe_paused'] = {'qb': {'zero': self.entry(zero)}}
        self.plugin.data['probed_seeders'] = {'qb': {
            'hot': self.entry(hot, seeders=80, source='tracker'),
            'zero': self.entry(zero, seeders=0, source='tracker'),
            'weak': self.entry(weak, seeders=0, source='fallback')}}
        self.plugin.data['probe_speed_meta'] = {'qb': {'fast': self.entry(fast, speed=8)}}
        ordered = self.plugin._backlog_order(self.snapshot(), 10 * GIB, 15, {})
        self.assertEqual([t.hash for t in ordered[:4]], ['fast', 'hot', recent[0].hash, recent[1].hash])
        self.assertEqual({t.hash for t in ordered[13:15]}, {t.hash for t in old})
        self.assertEqual(ordered[-1].hash, 'zero')
        self.assertEqual(self.plugin._schedule_seeders(zero), 3)
        self.assertEqual(self.plugin._get_seeder_count(hot), 0)
        self.assertEqual(self.plugin._schedule_seeders(hot), 80)
        self.assertEqual(self.plugin._seeder_bonus(100000), 4)

    def test_normal_window_keeps_wait_then_alert_then_age(self):
        for key, stamp in [('a', 3), ('b', 1), ('c', 2)]:
            self.new(key, added_on=stamp)
        self.plugin.data['oversize_state'] = {'qb': {'b': {'ts': 1}}}
        selected, *_ = self.plugin._new_window(self.downloader, self.snapshot(), {'a': {'credit': 1}}, set(), GIB, 3)
        self.assertEqual([t.hash for t in selected], ['a', 'c', 'b'])

    def test_cached_seeders_influence_knapsack_only_until_expiry(self):
        self.sized('a', 1, num_complete=2)
        hot = self.sized('b', 1, num_complete=0)
        self.plugin.data['probed_seeders'] = {'qb': {'b': self.entry(hot, seeders=100, source='tracker')}}
        self.budget(1)
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['b'])
        self.assertEqual(self.plugin._get_seeder_count(hot), 0)
        self.plugin._current_downloader = 'other'
        self.assertEqual(self.plugin._schedule_seeders(hot), 0)
        self.plugin._current_downloader = 'qb'
        self.clock.sleep(6 * 3600)
        self.assertEqual(self.plugin._schedule_seeders(hot), 0)


class ProbeBudgetTests(BacklogCase):
    def backlog(self):
        for i in range(50):
            self.sized(f'{i:02}', 3 if i < 15 else 1)
        self.mock_tracker()

    def test_zero_spare_no_extra_start(self):
        self.backlog()
        self.budget(3)
        self.schedule()
        self.assertEqual(self.plugin._spool_reserved, 3 * GIB)
        self.downloader.start_torrents.assert_called_once_with(ids=['00'])
        self.qbc.torrents_set_force_start.assert_not_called()

    def test_two_gib_spare_after_formal_selection(self):
        self.backlog()
        self.budget(5)
        self.schedule()
        self.assertEqual(self.plugin._spool_reserved, 5 * GIB)
        self.assertEqual(self.plugin._new_starts, 3)
        self.assertEqual(self.torrents['00'].state, 'downloading')
        self.assertEqual(set(self.plugin.data['probe_paused']['qb']), {'15', '16'})
        self.assertFalse(self.plugin.data['threshold_paused'])
        self.assertFalse(self.plugin.data['speed_ema'])

    def test_lightweight_batch_max_item_sort_and_spool_cap(self):
        self.mock_tracker()
        self.sized('oversize', 6, added_on=6)
        for key in ['b', 'a', 'c', 'd']:
            self.sized(key, 1, added_on=4 if key == 'd' else 2)
        self.plugin._spool_admit_bytes = 2 * GIB
        self.plugin._spool_reserved = GIB
        self.assertEqual(len(self.light(20 * GIB)), 2)
        self.assertEqual(self.plugin._spool_reserved, 3 * GIB)
        self.assertEqual(self.downloader.start_torrents.call_args_list, [call(ids=['d']), call(ids=['a'])])
        self.assertFalse(self.paused)
        self.assertNotIn('oversize', self.plugin._checked_new)

    def test_five_gib_batch_and_eight_starts_share_new_slots(self):
        self.mock_tracker()
        for i in range(30):
            self.sized(str(i), 1)
        self.assertEqual(len(self.light(50 * GIB)), 5)
        self.assertEqual(self.plugin._spool_reserved, 5 * GIB)
        self.next_round()
        for t in self.torrents.values():
            t.size = self.files[t.hash][0].size = 1000
        self.assertEqual(len(self.light()), 8)
        self.assertFalse(self.light())
        self.next_round()
        self.plugin._new_starts = 13
        self.assertEqual(len(self.light()), 2)
        self.assertEqual(self.plugin._new_starts, 15)

    def test_changed_file_demand_rechecked_without_sequential_discount(self):
        self.plugin._enable_moved_clean = True
        self.sized('pack', 2, seq_dl=True)
        self.mock_tracker()
        original = self.qbc.torrents_files.side_effect

        def growing_pack(torrent_hash):
            if torrent_hash in self.plugin._files_cache:
                return [self.file(f'pack/{i}.mkv', size=GIB) for i in range(6)]
            return original(torrent_hash)

        self.qbc.torrents_files.side_effect = growing_pack
        self.assertFalse(self.light())
        self.assertEqual(self.plugin._spool_reserved, 0)
        self.downloader.start_torrents.assert_not_called()

    def test_stale_zero_pruned_before_full_round_reprobe(self):
        t = self.new('a', time_active=12, num_complete=0)
        self.mock_tracker(2)
        self.plugin.data['probe_paused'] = {'qb': {'a': self.entry(t)}}
        self.plugin.data['speed_ema'] = {'a': 0, 'unrelated': 3}
        self.plugin.data['probe_speed_meta'] = {'qb': {'a': self.entry(t, speed=0)}}
        self.next_round(21600)
        self.plugin._prune_downloader_state('qb', self.snapshot())
        self.assertEqual(self.plugin.data['speed_ema'], {'unrelated': 3})
        self.assertEqual(len(self.light(speeds=self.plugin.data['speed_ema'].copy())), 1)
        self.assertEqual(self.plugin.data['probed_seeders']['qb']['a']['seeders'], 2)

    def test_shared_round_deadline_is_not_reset_for_second_downloader(self):
        self.plugin._downloaders = ['qb', 'other']
        self.plugin._QbOptimizerPlus__get_downloader = Mock(return_value=self.downloader)
        before = self.clock.time()
        deadlines = []

        def monitor(*args):
            deadlines.append(self.plugin._round_deadline)
            self.clock.sleep(125)

        self.plugin._monitor_disk_and_io.side_effect = monitor
        self.new('manual', time_active=5)
        self.run_round()
        self.assertEqual(deadlines, [before + 240, before + 240])
        self.assertLess(self.plugin._round_deadline, self.clock.time())

    def test_pause_failure_uncertain_frozen_thaw_and_low_disk_skip_probe(self):
        self.backlog()
        self.budget(5)
        self.sized('run', 6, state='downloading')
        self.downloader.stop_torrents.side_effect = None
        self.downloader.stop_torrents.return_value = False
        self.schedule()
        self.downloader.start_torrents.assert_not_called()
        for field, value in [('_uncertain_start', True), ('_emergency_low_disk', True),
                             ('_spool_frozen', True), ('_spool_thaw_slots', 2)]:
            with self.subTest(field=field):
                self.next_round()
                setattr(self.plugin, field, value)
                self.assertFalse(self.light())
        self.downloader.start_torrents.assert_not_called()

    def test_tracker_timeout_and_slow_first_start_share_twelve_seconds(self):
        self.new('a')
        self.new('b')
        self.plugin._probe_wait_seconds = 40
        self.plugin._get_tracker_seed_status = Mock(return_value=None)
        self.plugin._poll_tracker_seeders = Mock(wraps=self.plugin._poll_tracker_seeders)
        before = self.clock.time()

        def delayed_start(ids):
            self.clock.sleep(4)
            return self.downloader.start(ids)

        self.downloader.start_torrents.side_effect = delayed_start
        self.light()
        self.assertEqual(self.clock.time() - before, 12)
        self.assertEqual(self.plugin._poll_tracker_seeders.call_args.kwargs['deadline'], before + 12)
        self.assertEqual(self.plugin.data['probed_seeders']['qb']['a']['source'], 'fallback')

    def test_round_deadline_stops_new_probes_but_finalizes_started(self):
        self.new('a')
        self.new('b')
        self.plugin._round_deadline = self.clock.time() + 1

        def delayed_start(ids):
            self.clock.sleep(1)
            return self.downloader.start(ids)

        self.downloader.start_torrents.side_effect = delayed_start
        self.light()
        self.downloader.start_torrents.assert_called_once_with(ids=['a'])
        self.assertIn('a', self.plugin.data['probe_paused']['qb'])
        self.assertEqual(self.plugin._spool_reserved, 1000)
        self.plugin._process_queued_torrents(self.downloader, self.snapshot(), [])
        self.qbc.torrents_reannounce.assert_not_called()
        self.assertFalse(self.light())

    def test_zero_initial_can_be_reprobed_after_six_hours_formal_ema_cannot(self):
        self.mock_tracker(0)
        self.new('a', num_complete=0)
        self.new('formal', num_complete=0)
        speeds = {'formal': 0}
        self.assertEqual(len(self.light(speeds=speeds)), 1)
        self.assertEqual(speeds['a'], 0)
        self.next_round(21599)
        self.assertFalse(self.light(speeds=speeds))
        self.next_round(1)
        self.assertEqual(len(self.light(speeds=speeds)), 1)
        self.assertEqual(self.downloader.start_torrents.call_args_list, [call(ids=['a'])] * 2)

    def test_real_speed_replaces_probe_meta_and_survives_ttl(self):
        self.mock_tracker(0)
        t = self.new('a')
        self.light()
        self.next_round()
        self.schedule()
        t.dlspeed = 4 * 1024 ** 2
        self.next_round()
        self.schedule()
        self.assertNotIn('a', self.plugin.data['probe_speed_meta']['qb'])
        self.assertGreater(self.plugin.data['speed_ema']['a'], 0)
        self.next_round(21600)
        self.plugin._prune_downloader_state('qb', self.snapshot())
        self.assertFalse(self.plugin.data['probed_seeders']['qb'])
        self.assertGreater(self.plugin.data['speed_ema']['a'], 0)


class ProbeOwnershipTests(BacklogCase):
    def test_delayed_batch_confirmation_after_false_stop(self):
        self.mock_tracker()
        self.new('a')
        self.new('b')
        self.downloader.stop_torrents.side_effect = lambda ids: False
        before = self.clock.time()

        def snapshots(torrent_hashes):
            if self.qbc.torrents_info.call_count == 3:
                self.downloader.stop(['a'])
            return self.downloader.snapshot(torrent_hashes)

        self.qbc.torrents_info.side_effect = snapshots
        self.light()
        self.assertEqual(self.clock.time() - before, 13)
        self.assertEqual(set(self.plugin.data['probe_paused']['qb']), {'a'})
        self.assertFalse(self.plugin.data.get('probe_pause_pending'))
        self.assertFalse(self.paused)
        self.assertFalse(self.qbc.torrents_set_force_start.call_args.kwargs['enable'])

    def test_pending_promotes_only_same_unfinished_pause_next_round(self):
        self.mock_tracker()
        for key in ('paused', 'running', 'gone', 'complete', 'readd'):
            self.new(key)
        self.downloader.stop_torrents.side_effect = lambda ids: True
        self.light()
        self.assertEqual(len(self.plugin.data['probe_pause_pending']['qb']), 5)
        self.assertFalse(self.plugin.data.get('probe_paused'))
        self.torrents.pop('gone')
        self.torrents['complete'].progress = 1
        self.torrents['readd'].added_on += 1
        self.downloader.stop(['paused', 'complete', 'readd'])
        self.next_round()
        self.plugin._enable_download_threshold = False
        self.run_round()
        self.assertEqual(set(self.plugin.data['probe_paused']['qb']), {'paused'})
        self.assertFalse(self.plugin.data['probe_pause_pending']['qb'])
        self.assertFalse(self.plugin.data.get('threshold_paused'))
        self.assertFalse(self.plugin._alive([self.torrents['paused']]))

    def test_ordinary_pending_and_expired_light_pending(self):
        self.mock_tracker()
        a = self.new('a')
        self.downloader.stop_torrents.side_effect = lambda ids: True
        paused = set()
        self.plugin._probe_new_torrents(self.downloader, self.snapshot(), {}, paused, '')
        self.assertFalse(paused)
        entry = self.plugin.data['probe_pause_pending']['qb']['a']
        self.assertFalse(entry['lightweight'])
        self.downloader.stop(['a'])
        self.plugin.data['probe_pause_pending']['qb']['expired'] = self.entry(self.new('expired'))
        self.plugin.data['probe_pause_pending']['qb']['expired']['ts'] -= 1800
        self.next_round()
        self.plugin._recheck_probe_paused(self.snapshot())
        self.assertEqual(self.plugin.data['threshold_paused_owners']['qb'], {'a': a.added_on})
        self.assertFalse(self.plugin.data.get('probe_paused'))
        self.assertFalse(self.plugin.data['probe_pause_pending']['qb'])

    def test_stop_does_not_adopt_completed_deleted_or_readded(self):
        self.mock_tracker()
        for key in ('done', 'gone', 'readd', 'ok'):
            self.new(key)

        def replace_during_stop(ids):
            self.downloader.stop(ids)
            self.torrents['done'].progress = 1
            self.torrents.pop('gone')
            self.torrents['readd'].added_on += 1
            return True

        self.downloader.stop_torrents.side_effect = replace_during_stop
        self.light()
        self.assertEqual(set(self.plugin.data['probe_paused']['qb']), {'ok'})
        self.assertFalse(self.plugin.data.get('probe_pause_pending'))

    def test_prune_identity_and_downloader_for_all_scoped_tables(self):
        t = self.new('a', time_active=1)
        keys = ('probe_paused', 'probe_pause_pending', 'probed_seeders', 'probe_speed_meta', 'slow_backlog_state')
        for key in keys:
            self.plugin.data[key] = {'qb': {'a': self.entry(t), 'gone': self.entry(t)}, 'other': {'a': self.entry(t)}}
        t.added_on += 1
        self.plugin._prune_downloader_state('qb', self.snapshot())
        for key in keys:
            self.assertFalse(self.plugin.data[key]['qb'])
            self.assertIn('a', self.plugin.data[key]['other'])
        self.assertFalse(self.plugin._alive(self.snapshot(), include_add_stopped=True))


class SlowBacklogTests(BacklogCase):
    def confirmed(self, *torrents):
        self.plugin.data['slow_backlog_state'] = {'qb': {
            t.hash: dict(added_on=t.added_on, slow_streak=3, fast_streak=0, confirmed_slow=True) for t in torrents}}

    def test_three_slow_two_fast_valid_samples_pause_and_middle_band(self):
        t = self.new('a', state='downloading', time_active=1800)
        for speed, confirmed in [(.49, False), (.49, False), (.49, True), (.8, True), (.6, True), (.8, True), (.8, False)]:
            t.dlspeed = speed * 1024 ** 2
            self.schedule()
            self.assertEqual(self.plugin.data['slow_backlog_state']['qb']['a']['confirmed_slow'], confirmed)
            self.next_round()
        self.confirmed(t)
        self.next_round()
        self.downloader.stop(['a'])
        self.plugin.data['threshold_paused'] = ['a']
        self.schedule()
        self.assertTrue(self.plugin.data['slow_backlog_state']['qb']['a']['confirmed_slow'])

    def test_invalid_samples_and_keep_sprint_protection(self):
        for state in ('queuedDL', 'checkingDL', 'checkingResumeData', 'allocating'):
            self.new(state, state=state, time_active=3600)
        self.new('young', state='downloading', time_active=1799)
        self.new('protected', state='downloading', time_active=3600)
        self.plugin._protected_hashes.add('protected')
        self.new('keep', state='downloading', time_active=3600, tags='keep')
        self.new('sprint', state='downloading', time_active=3600, files=[self.file('sprint.mkv', progress=.9)])
        self.schedule()
        self.assertFalse(self.plugin.data.get('slow_backlog_state'))
        self.next_round()
        self.new('limited', state='downloading', time_active=3600)
        self.downloader.get_speed_limit.return_value = (1024, 0)
        self.schedule()
        self.assertFalse(self.plugin.data.get('slow_backlog_state'))

    def test_forced_slow_weight_counts_toward_35_percent_and_fast_first(self):
        locked = self.sized('locked', 4, state='downloading', time_active=1800)
        small = self.sized('small', 3, time_active=1800)
        large = self.sized('large', 4, time_active=1800)
        self.confirmed(locked, small, large)
        self.plugin.data['threshold_paused'] = ['small', 'large']
        self.plugin.data['threshold_switch'] = {'locked': dict(ts=self.clock.time(), action='resume')}
        for i in range(50):
            self.sized(f'f{i:02}', 9)
        self.budget(20)
        self.schedule()
        self.assertEqual(self.torrents['locked'].state, 'downloading')
        self.assertEqual(self.torrents['small'].state, 'downloading')
        self.assertEqual(self.torrents['large'].state, 'stoppedDL')
        self.assertEqual(self.torrents['f00'].state, 'downloading')
        self.assertEqual(self.plugin._spool_reserved, 12 * GIB)

    def test_unseeded_running_task_cannot_bypass_backlog_budget(self):
        t = self.sized('dead', 5, state='downloading', time_active=86400, num_complete=0)
        self.confirmed(t)
        for i in range(50):
            self.sized(f'f{i:02}', 5)
        self.budget(5)
        self.schedule()
        self.assertEqual(t.state, 'stoppedDL')
        self.assertEqual(self.plugin._spool_reserved, 5 * GIB)
        self.assertEqual(self.torrents['f00'].state, 'downloading')

    def test_slow_scoring_caps_credit_without_losing_true_wait(self):
        t = self.sized('slow', 4, state='downloading', time_active=3600, dlspeed=1024 ** 2 / 4, num_complete=0)
        self.confirmed(t)
        self.plugin.data['wait_credit'] = {'slow': {'credit': 6, 'ts': self.clock.time()}}
        self.plugin._drain_select = Mock(wraps=self.plugin._drain_select)
        for i in range(50):
            self.sized(f'f{i:02}', 5)
        self.budget(5)
        self.schedule()
        items = self.plugin._drain_select.call_args.args[0]
        value = next(value for key, _, value in items if key == 'slow')
        self.assertAlmostEqual(value, (0.25 + 1 + 0.0001) * 1.05 + 0.10)
        self.assertEqual(self.plugin.data['wait_credit']['slow']['credit'], 6)

    def test_slow_refill_can_exceed_quota_when_fast_fit(self):
        slow = self.sized('slow', 12, time_active=1800)
        self.confirmed(slow)
        self.plugin.data['threshold_paused'] = ['slow']
        self.sized('fast', 8)
        for i in range(48):
            self.sized(str(i), 30)
        self.budget(20)
        self.schedule()
        self.assertEqual(self.plugin._spool_reserved, 20 * GIB)
        self.assertEqual(self.torrents['fast'].state, 'downloading')
        self.assertEqual(self.torrents['slow'].state, 'downloading')

    def test_soft_probe_reservation_never_displaces_fast_or_exceeds_total(self):
        slow = self.sized('slow', 5, state='downloading', time_active=1800)
        self.confirmed(slow)
        self.mock_tracker()
        hot = {}
        for i in range(15):
            t = self.sized(f'h{i:02}', 13, num_complete=0)
            hot[t.hash] = self.entry(t, seeders=100, source='tracker')
        self.plugin.data['probed_seeders'] = {'qb': hot}
        for i in range(35):
            self.sized(f'p{i:02}', 1)
        self.budget(20)
        self.schedule()
        self.assertEqual(self.torrents['h00'].state, 'downloading')
        self.assertEqual(self.torrents['slow'].state, 'stoppedDL')
        self.assertEqual(len(self.plugin.data['probe_paused']['qb']), 5)
        self.assertEqual(self.plugin._spool_reserved, 20 * GIB)

    def test_sixth_round_large_oldest_slow_keeps_full_cooldown(self):
        oldest = self.sized('oldest', 8, time_active=1800)
        newer = self.sized('newer', 8, time_active=1800)
        self.confirmed(oldest, newer)
        self.plugin.data['wait_credit'] = {'oldest': dict(credit=6, ts=self.clock.time()),
                                           'newer': dict(credit=3, ts=self.clock.time())}
        self.plugin.data['threshold_paused'] = ['oldest', 'newer']
        for i in range(52):
            self.sized(f'fast{i:02}', 10)
        self.plugin.data['slow_fair_counter'] = {'qb': 4}
        self.plugin.data['backlog_drain_state'] = {'qb': True}
        self.budget(10)
        self.schedule()
        self.assertEqual(self.torrents['oldest'].state, 'stoppedDL')
        self.assertEqual(self.plugin.data['wait_credit']['oldest']['credit'], 6)
        self.next_round(1800)
        self.schedule()
        self.assertEqual(self.torrents['oldest'].state, 'downloading')
        self.assertEqual(self.torrents['newer'].state, 'stoppedDL')
        self.assertEqual(self.plugin.data['threshold_switch']['oldest']['action'], 'resume')
        self.next_round(1799)
        self.schedule()
        self.assertEqual(self.torrents['oldest'].state, 'downloading')
        self.next_round(1)
        self.schedule()
        self.assertEqual(self.torrents['oldest'].state, 'stoppedDL')
