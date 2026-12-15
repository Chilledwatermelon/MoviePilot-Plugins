from unittest.mock import Mock, call

from test_qboptimizerplus_v1121 import GIB
from test_qboptimizerplus_v1127 import MIB, SchedulingReplay


class StalledSamplingTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.task = self.new('task', state='stalledDL', time_active=1800, num_seeds=0, num_complete=1,
                             progress=.5, downloaded=500, completed=500, amount_left=500)
        self.entries = self.plugin._schedule_entries('slow_backlog_state')

    def observe(self, seconds=300, *, valid=True, switch=None, probe=None):
        self.clock.sleep(seconds)
        return self.plugin._sample_stalled(self.task, valid, switch or {}, probe or {}, self.clock.time())

    def assert_reset(self):
        self.assertFalse([key for key in self.entries['task'] if key.startswith('stalled_')])

    def test_any_byte_or_progress_change_breaks_both_streaks(self):
        for complete in (0, 1):
            self.task.num_complete = complete
            for field, value in (('downloaded', 501), ('downloaded', 499), ('completed', 501),
                                 ('amount_left', 499), ('progress', .500001), ('progress', .499999)):
                with self.subTest(complete=complete, field=field, value=value):
                    original = getattr(self.task, field)
                    self.assertFalse(self.observe())
                    self.assertFalse(self.observe())
                    setattr(self.task, field, value)
                    self.assertFalse(self.observe())
                    self.assert_reset()
                    setattr(self.task, field, original)

    def test_raw_values_must_be_valid(self):
        for field in ('dlspeed', 'time_active', 'num_seeds', 'num_complete', 'downloaded', 'progress'):
            original = getattr(self.task, field)
            invalid = [False, True, -1, '0', None, float('inf'), float('-inf'), float('nan')]
            invalid.extend({'dlspeed': [1], 'progress': [1.01], 'time_active': [1799]}.get(field, []))
            for value in invalid:
                with self.subTest(field=field, value=value):
                    self.assertFalse(self.observe())
                    if value is None:
                        delattr(self.task, field)
                    else:
                        setattr(self.task, field, value)
                    self.assertFalse(self.observe())
                    self.assert_reset()
                    setattr(self.task, field, original)

    def test_primary_accepts_missing_byte_counters_and_requires_valid_progress(self):
        self.task.time_active = 600
        self.task.num_complete = 0
        del self.task.downloaded, self.task.completed, self.task.amount_left
        for progress in (True, -1, float('nan'), float('inf'), 1.1):
            self.task.progress = progress
            self.assertFalse(self.observe())
            self.assertNotIn('task', self.entries)
        self.task.progress = .3
        self.assertFalse(self.observe())
        self.assertFalse(self.observe())
        self.assertTrue(self.observe())

    def test_tier_changes_do_not_reuse_evidence(self):
        for complete in (1, 0):
            self.task.num_complete = complete
            self.assertFalse(self.observe())
            self.assertFalse(self.observe())
            self.task.num_complete = 1 - complete
            self.assertFalse(self.observe())
            self.assert_reset()

    def test_downloading_requires_confirmation_and_cannot_start_before_1800(self):
        self.task.state = 'downloading'
        self.assertFalse(self.observe())
        self.assertNotIn('task', self.entries)
        self.entries['task'] = self.entry(self.task, confirmed_slow=True)
        self.task.time_active = 1799
        self.assertFalse(self.observe())
        self.assert_reset()
        self.task.time_active = 1800
        self.assertFalse(self.observe())
        self.assertFalse(self.observe())
        self.assertTrue(self.observe())

    def test_first_connection_grace_cannot_be_bypassed_by_duplicate_sample(self):
        self.assertFalse(self.observe())
        self.assertFalse(self.observe())
        self.task.num_seeds = 1
        self.assertFalse(self.observe())
        self.assertFalse(self.observe(0))
        self.assertEqual(self.entries['task']['stalled_samples'], 3)
        self.assertTrue(self.entries['task']['stalled_connected'])
        self.assertTrue(self.observe())
        self.task.num_seeds = 0
        self.assertTrue(self.observe())
        self.task.num_seeds = 1
        self.assertTrue(self.observe())
        self.task.downloaded += 1
        self.assertFalse(self.observe())
        self.assert_reset()

    def test_positive_probe_protects_both_tiers_until_expiry(self):
        for complete in (0, 1):
            self.task.num_complete = complete
            self.assertFalse(self.observe())
            self.assertFalse(self.observe(0, probe=self.entry(self.task, speed=.01)))
            self.assert_reset()
            self.assertFalse(self.observe(self.plugin.PROBE_CACHE_TTL - 1))
            self.assert_reset()
            self.assertFalse(self.observe(1))
            self.assertEqual(self.entries['task']['stalled_samples'], 1)
            self.assertFalse(self.observe(valid=False))

    def test_cached_seeders_exclude_only_primary(self):
        self.task.num_complete = 0
        self.plugin._schedule_entries('probed_seeders')['task'] = self.entry(self.task, seeders=3)
        self.task.time_active = 1799
        self.assertFalse(self.observe())
        self.assertNotIn('task', self.entries)
        self.task.time_active = 1800
        self.assertFalse(self.observe())
        self.assertFalse(self.observe())
        self.assertTrue(self.observe())

    def test_legacy_streak_resume_and_session_change_need_fresh_samples(self):
        now = self.clock.time()
        self.entries['task'] = self.entry(self.task, stalled_since=now - 600, stalled_last=now - 300,
                                           stalled_samples=2, confirmed_slow=True)
        self.assertFalse(self.observe(0))
        self.assertEqual(self.entries['task']['stalled_samples'], 1)
        self.assertFalse(self.observe())
        self.assertFalse(self.observe(switch=dict(action='resume', ts=self.clock.time())))
        self.assertEqual(self.entries['task']['stalled_samples'], 1)
        self.assertFalse(self.observe())
        self.task.added_on += 1
        self.assertFalse(self.observe())
        self.assertEqual(self.entries['task']['stalled_samples'], 1)
        self.assertFalse(self.entries['task']['confirmed_slow'])
        self.plugin._current_downloader = 'other'
        self.assertFalse(self.observe())
        self.assertEqual(self.plugin._schedule_entries('slow_backlog_state')['task']['stalled_samples'], 1)


class StalledSchedulingTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        for index in range(50):
            self.sized(f'oversize{index}', 50)
        self.plugin.data['threshold_switch'] = {}
        self.plugin._drain_select = Mock(wraps=self.plugin._drain_select)
        self.budget(10)

    def stalled(self, key='task', remaining=5, **fields):
        size = remaining * GIB
        params = dict(state='stalledDL', time_active=1800, num_seeds=0, num_complete=1, progress=.5,
                      size=2 * size, downloaded=size, completed=size, amount_left=size,
                      files=[self.file(key + '.mkv', size=2 * size, progress=.5)])
        params.update(fields)
        self.plugin.data['threshold_switch'][key] = dict(action='resume', ts=self.clock.time())
        (self.root / (key + '.mkv.!qB')).touch()
        return self.new(key, **params)

    def sprint(self):
        self.budget(20)
        completed = int(5 * GIB * .935)
        return self.stalled(num_complete=0, size=15 * GIB, progress=completed / (15 * GIB), downloaded=completed,
                            completed=completed, amount_left=15 * GIB - completed,
                            files=[self.file('task.mkv', size=5 * GIB, progress=.935),
                                   self.file('next.mkv', size=10 * GIB)])

    def tick(self, seconds=300):
        self.next_round(seconds)
        self.plugin._drain_select.reset_mock()
        admission = self.metrics()['admission']
        self.schedule()
        return admission

    def warm_up(self):
        self.tick(0)
        self.tick()
        self.downloader.stop_torrents.assert_not_called()
        self.downloader.start_torrents.assert_not_called()

    def assert_yielded(self, task):
        self.assertEqual(task.state, 'stoppedDL')
        self.assertIn(task.hash, self.plugin.data['threshold_paused'])
        self.assertEqual(self.plugin.data['threshold_switch'][task.hash],
                         dict(ts=self.clock.time(), action='pause', yield_pause=True,
                              downloader='qb', added_on=task.added_on))
        self.qbc.torrents_delete.assert_not_called()

    def assert_excluded(self, key):
        args = self.plugin._drain_select.call_args.args
        self.assertNotIn(key, {item[0] for item in args[0]})
        self.assertNotIn(key, args[2])
        self.assertNotIn(key, args[9])

    def test_partial_primary_yields_softly_before_slow_confirmation(self):
        task = self.stalled(num_complete=0, time_active=600)
        self.budget(5)
        self.warm_up()
        replacement = self.sized('ready', 5)
        self.tick()
        self.assertEqual(task.state, 'stoppedDL')
        self.assertEqual(replacement.state, 'downloading')
        self.assertIn('task', self.plugin._drain_select.call_args.args[3])
        self.assertNotIn('yield_pause', self.plugin.data['threshold_switch']['task'])

    def test_confirmed_primary_and_blocked_seeders_yield_together(self):
        tasks = [self.stalled('unseeded', 1, num_complete=0), self.stalled('connected', 1, num_seeds=1),
                 self.stalled('tracker', 1), self.stalled('available', 1, num_complete=0, availability=1.2),
                 self.stalled('downloading', 1, state='downloading', num_seeds=1)]
        self.plugin.data['slow_backlog_state'] = {'qb': {'downloading': self.entry(tasks[-1], confirmed_slow=True)}}
        self.plugin.data['speed_ema'] = {'connected': 150}
        self.warm_up()
        replacement = self.sized('ready', 5)
        self.tick()
        self.assertEqual(replacement.state, 'downloading')
        for task in tasks:
            self.assert_yielded(task)
            self.assert_excluded(task.hash)

    def test_first_connection_defers_hard_yield_for_one_round(self):
        task = self.stalled()
        self.budget(5)
        self.warm_up()
        replacement = self.sized('ready', 5)
        task.num_seeds = 1
        self.tick()
        self.downloader.stop_torrents.assert_not_called()
        self.assertEqual(self.plugin.data['slow_backlog_state']['qb']['task']['stalled_samples'], 3)
        self.tick()
        self.assert_yielded(task)
        self.assertEqual(replacement.state, 'downloading')

    def test_stalled_sprint_releases_only_its_weight_and_keeps_move_headroom(self):
        task = self.sprint()
        self.warm_up()
        self.assertAlmostEqual(self.plugin._drain_select.call_args.kwargs['sprint_weight'] / GIB, 10.325)
        replacement = self.sized('ready', 12)
        admission = self.tick()
        self.assert_yielded(task)
        self.assertFalse(self.plugin.data['slow_backlog_state']['qb']['task']['confirmed_slow'])
        self.assertEqual(self.plugin._drain_select.call_count, 1)
        self.assert_excluded('task')
        self.assertEqual(admission['move_headroom_bytes'], 5 * GIB)
        self.assertEqual(admission['sprint_bytes'], 0)
        self.assertEqual(admission['budget_bytes'], 15 * GIB)
        self.assertEqual(replacement.state, 'downloading')
        self.budget(25)
        self.tick()
        self.assert_excluded('task')
        self.assertEqual(task.state, 'stoppedDL')

    def test_recovered_sprint_retains_priority_and_never_accumulates_slow_samples(self):
        task = self.sprint()
        self.warm_up()
        task.dlspeed = 1
        replacement = self.sized('ready', 12)
        admission = self.tick()
        entry = self.plugin.data['slow_backlog_state']['qb']['task']
        self.assertEqual(entry['slow_streak'], 0)
        self.assertNotIn('stalled_snapshot', entry)
        self.assertAlmostEqual(admission['budget_bytes'] / GIB, 9.675)
        self.assertIn('task', self.plugin._drain_select.call_args.args[2])
        self.assertEqual(replacement.state, 'stoppedDL')
        self.downloader.stop_torrents.assert_not_called()

    def test_hard_yield_cannot_return_through_soft_quota(self):
        task = self.stalled()
        self.budget(16)
        self.warm_up()
        self.sized('ready', 11)
        self.tick()
        self.assert_yielded(task)
        self.assert_excluded('task')
        self.downloader.start_torrents.assert_called_once_with(ids=['ready'])

    def test_overflow_and_sixth_round_cannot_revive_before_full_cooldown(self):
        task = self.stalled(remaining=12)
        self.budget(20)
        self.warm_up()
        self.sized('ready', 8)
        self.tick()
        self.assert_yielded(task)
        self.assert_excluded('task')
        self.plugin.data['slow_fair_counter']['qb'] = 5
        for seconds in (300, 1499):
            self.tick(seconds)
            self.assert_excluded('task')
            self.assertEqual(task.state, 'stoppedDL')
            self.downloader.start_torrents.assert_called_once_with(ids=['ready'])
        self.tick(1)
        self.assertEqual(task.state, 'downloading')
        self.assertEqual(self.downloader.start_torrents.call_args_list, [call(ids=['ready']), call(ids=['task'])])
        self.assertEqual(self.plugin.data['threshold_switch']['task'], dict(ts=self.clock.time(), action='resume'))

    def test_cooldown_survives_leaving_backlog_mode(self):
        task = self.stalled()
        self.warm_up()
        self.sized('ready', 5)
        self.tick()
        self.assert_yielded(task)
        for key, torrent in self.torrents.items():
            if key.startswith('oversize'):
                torrent.progress = 1
        self.tick()
        self.assertFalse(self.plugin.data['backlog_drain_state']['qb'])
        self.assertEqual(task.state, 'stoppedDL')
        self.tick(1500)
        self.assertEqual(task.state, 'downloading')

    def test_missing_competitor_restores_sprint_and_original_budget(self):
        task = self.sprint()
        self.warm_up()
        self.sized('too_large', 16)
        admission = self.tick()
        self.assertEqual(self.plugin._drain_select.call_count, 2)
        trial, fallback = self.plugin._drain_select.call_args_list
        self.assertNotIn(task.hash, trial.args[2])
        self.assertIn(task.hash, fallback.args[2])
        self.assertAlmostEqual(admission['sprint_bytes'] / GIB, 10.325)
        self.assertAlmostEqual(admission['budget_bytes'] / GIB, 9.675)
        self.assertEqual(admission['move_headroom_bytes'], 5 * GIB)
        self.assertEqual(admission['stalled_yield'], 0)
        self.downloader.stop_torrents.assert_not_called()

    def test_running_tasks_alone_trigger_neither_soft_nor_hard_yield(self):
        self.stalled('early', 2, num_complete=0, time_active=600)
        self.stalled('slow', 2)
        self.sized('running', 4, state='downloading', dlspeed=5 * MIB)
        self.warm_up()
        self.tick()
        self.assertEqual(self.plugin._drain_select.call_count, 2)
        args = self.plugin._drain_select.call_args.args
        self.assertTrue({'early', 'slow'} <= args[2])
        self.assertNotIn('early', args[3])
        self.downloader.stop_torrents.assert_not_called()

    def test_ineligible_paused_tasks_cannot_justify_hard_yield(self):
        task = self.stalled()
        self.budget(14)
        self.warm_up()
        keys = {'slow', 'cooling', 'dead', 'pending', 'protected', 'recovering', 'upload', 'keep'}
        for key in sorted(keys):
            self.sized(key, 1, time_active=86400, num_complete=0 if key == 'dead' else 1,
                       tags='keep' if key == 'keep' else '')
        data = self.plugin.data
        data['threshold_paused'] = sorted(keys)
        data['threshold_switch']['cooling'] = dict(action='pause', ts=self.clock.time())
        data['slow_backlog_state']['qb']['slow'] = self.entry(self.torrents['slow'], confirmed_slow=True)
        data['speed_ema']['dead'] = 0
        data['partfile_pending'] = {'pending': {'downloader': 'qb'}}
        self.next_round(300)
        self.plugin._protected_hashes.add('protected')
        self.plugin._recovering_hashes.add('recovering')
        self.plugin._evidence_cache['upload'] = dict(blocked=True)
        selections = []
        select = self.plugin._drain_select

        def record_selection(*args, **kwargs):
            plan = select(*args, **kwargs)
            selections.append(plan['chosen'].copy())
            return plan

        self.plugin._drain_select = record_selection
        self.schedule()
        self.assertEqual(selections, [keys, keys | {task.hash}])
        self.downloader.stop_torrents.assert_not_called()

    def test_probe_reservation_alone_does_not_count_as_replacement(self):
        task = self.stalled()
        self.budget(16)
        self.warm_up()
        self.mock_tracker()
        self.sized('probe', 1, num_complete=0)
        self.tick()
        self.assertEqual(self.plugin._metrics['probe']['reserve_slots'], 1)
        self.assertEqual(self.plugin._drain_select.call_count, 2)
        self.assertIn(task.hash, self.plugin._drain_select.call_args.args[2])
        self.assertEqual(task.state, 'stalledDL')

    def test_dead_cooldown_shortcut_alone_never_sets_hard_pause(self):
        task = self.sized('task', 5, state='stalledDL', num_seeds=0, num_complete=0, time_active=1800)
        self.plugin.data['threshold_switch']['task'] = dict(action='resume', ts=self.clock.time())
        self.plugin.data['slow_backlog_state'] = {'qb': {'task': self.entry(task, confirmed_slow=True)}}
        self.plugin.data['replacement_miss'] = {'task': dict(ts=self.clock.time(), reason='SEARCH_ERROR')}
        self.plugin._confirmed_dead.add('task')
        self.sized('ready', 5)
        self.budget(5)
        self.schedule()
        self.assertEqual(task.state, 'stoppedDL')
        self.assertEqual(self.plugin.data['threshold_switch']['task'], dict(ts=self.clock.time(), action='pause'))

    def test_other_forced_task_leaves_no_space_for_replacement(self):
        task = self.stalled()
        self.warm_up()
        self.sized('locked', 10, state='downloading', dlspeed=5 * MIB)
        self.plugin.data['threshold_switch']['locked'] = dict(action='resume', ts=self.clock.time() - 400)
        replacement = self.sized('ready', 6)
        self.tick()
        trial, fallback = self.plugin._drain_select.call_args_list
        self.assertEqual(trial.args[2], {'locked'})
        self.assertIn(task.hash, fallback.args[2])
        self.assertEqual(task.state, 'stalledDL')
        self.assertEqual(replacement.state, 'stoppedDL')
        self.assertNotIn('yield_pause', self.plugin.data['threshold_switch']['locked'])

    def test_pause_failure_neither_marks_cooldown_nor_starts_replacement(self):
        task = self.stalled()
        self.warm_up()
        self.sized('ready', 9)
        original = self.plugin.data['threshold_switch']['task'].copy()
        self.downloader.stop_torrents.side_effect = [False]
        self.tick()
        self.downloader.stop_torrents.assert_called_once_with(ids=['task'])
        self.assertEqual(task.state, 'stalledDL')
        self.assertEqual(self.plugin.data['threshold_switch']['task'], original)
        self.assertNotIn('task', self.plugin.data['threshold_paused'])
        self.assertEqual(self.plugin._metrics['rejected']['pause_failed'], 1)
        self.downloader.start_torrents.assert_not_called()

    def test_yield_cooldown_matches_both_downloader_and_added_on(self):
        switches = self.plugin.data['threshold_switch']
        for key in ('other', 'readded', 'same'):
            task = self.sized(key, 2, time_active=1800)
            switches[key] = dict(action='pause', ts=self.clock.time(), yield_pause=True,
                                 downloader='other' if key == 'other' else 'qb',
                                 added_on=task.added_on - (1 if key == 'readded' else 0))
        self.plugin.data['threshold_paused'] = list(switches)
        self.sized('running', 1, state='downloading', dlspeed=MIB)
        self.tick(60)
        self.assert_excluded('same')
        self.assertEqual(self.torrents['same'].state, 'stoppedDL')
        self.assertEqual(self.torrents['other'].state, 'downloading')
        self.assertEqual(self.torrents['readded'].state, 'downloading')

    def test_missing_files_and_upload_guards_clear_snapshot_and_connection(self):
        for key in ('missing', 'blocked', 'backlog', 'side_blocked'):
            self.stalled(key, 1, num_seeds=1)
        self.warm_up()
        self.files['missing'] = []
        self.next_round(300)
        for key in ('blocked', 'backlog', 'side_blocked'):
            self.plugin._evidence_cache[key] = {key: True}
        self.schedule()
        for entry in self.plugin.data['slow_backlog_state']['qb'].values():
            self.assertFalse([key for key in entry if key.startswith('stalled_')])
        self.downloader.stop_torrents.assert_not_called()
