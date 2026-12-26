"""v1.12.21 试跑冷却、老大包限额、停滞让位和启动来源离线回放。"""

from copy import copy, deepcopy
from unittest.mock import patch

from test_qboptimizerplus_v1121 import GIB, Obj
from test_qboptimizerplus_v11217 import MIB, V11217Case
from test_qboptimizerplus_v11220 import ZombieCase


class TrialCase(V11217Case):
    def old(self, key='old', left=12, resident=4, ema=.06, **fields):
        defaults = dict(time_active=3600, added_on=self.clock.time() - 36 * 3600, num_seeds=2)
        task = self.partial(key, resident * GIB, left * GIB, **(defaults | fields))
        self.mark_slow(task, ema)
        return task

    @property
    def trials(self):
        return self.p._schedule_entries('slow_trial_state')

    @property
    def admission(self):
        return self.p._metrics['admission']

    def open_trial(self):
        task = self.old()
        self.p._track_slow_trial_resume(task)
        for _ in range(2):
            self.clock.sleep(300)
            task.time_active += 300
            self.p._sample_slow_trial(task, True, 0, self.clock.time())
        self.mark_slow(task, ema=0)
        return task


class TrialTests(TrialCase):
    def test_version_age_and_disabled_window(self):
        self.assertGreaterEqual(tuple(int(x) for x in self.p.plugin_version.split('.')), (1, 12, 21))
        now = self.clock.time()
        for hours, threshold in ((6, 21600), (0, 86400), (-1, 86400), (None, 86400)):
            self.p._new_first_hours = hours
            for added in (None, False, 0, -1, float('nan'), float('inf'), now + 1, now - threshold + 1):
                self.assertFalse(self.p._is_confirmed_old_task(Obj(added_on=added), now))
            self.assertTrue(self.p._is_confirmed_old_task(Obj(added_on=now - threshold)))
        self.p._fresh_fast_track = False
        self.assertFalse(self.p._is_confirmed_old_task(Obj(added_on=1)))

    def test_real_resume_two_samples_confirmed_pause_cooling_and_expiry(self):
        task = self.old()
        self.owned(task)
        self.p.data['wait_credit'] = {'old': dict(credit=6, ts=self.clock.time())}
        self.schedule()
        self.assertEqual(task.state, 'downloading')
        self.assertEqual(self.trials['old']['resume_seq'], 1)
        self.assertEqual(self.p.data['threshold_switch']['old'], dict(action='resume', ts=self.clock.time()))
        for budget in (20, 1):
            self.next_round(300)
            task.time_active += 300
            self.budget(budget)
            self.schedule()
        self.assertEqual(task.state, 'stoppedDL')
        now = self.clock.time()
        self.assertEqual(self.trials['old'], dict(added_on=task.added_on, last_resume_seq=1,
                                                 paused_at=now, failed_at=now, until=now + 21600))
        self.assertEqual(self.admission['fresh']['slow_trial_failed'], 1)
        self.assertEqual(self.p.data['threshold_switch']['old'], dict(action='pause', ts=now))
        self.assertEqual(self.p.data['wait_credit']['old'], dict(credit=0.0, ts=now))
        self.assertEqual(self.p.data['wait_credit_meta']['qb']['old']['credit'], 0)
        self.assertFalse(self.p._hard_cooling(task))
        self.next_round(21599)
        self.budget(40)
        self.schedule()
        self.assertEqual(self.admission['fresh']['trial_cooling'], 1)
        self.assertEqual(task.state, 'stoppedDL')
        self.next_round(1)
        self.assertFalse(self.p._trial_cooling(task))
        self.schedule()
        self.assertEqual(task.state, 'downloading')
        self.assertEqual(self.trials['old']['last_resume_seq'], 2)
        self.assertNotIn('until', self.trials['old'])

    def test_expired_cooldown_accrues_only_after_expiry_and_never_crosses_sessions(self):
        a, b = self.old('a', ema=.2), self.old('b', ema=.2)
        self.owned(a, b)
        now = self.clock.time()
        self.p.data['wait_credit'] = {key: dict(credit=0, ts=now - 23400) for key in ('a', 'b')}
        self.trials['a'] = dict(added_on=a.added_on, until=now - 1800)
        self.trials['b'] = dict(added_on=b.added_on - 1, until=now + 100)
        self.budget(1)
        self.schedule()
        self.assertEqual(self.p.data['wait_credit']['a']['credit'], .5)
        self.assertEqual(self.p.data['wait_credit']['b']['credit'], 6)

    def test_invalid_failure_evidence_always_consumes_open_trial(self):
        task = self.open_trial()
        now = self.clock.time()
        base = self.trials['old'].copy()
        meta = self.p._schedule_entries('speed_ema_meta')
        for trial_changes, task_changes, speed_changes, flags in (
                ({}, {}, {}, dict(confirmed=False)), ({}, {}, {}, dict(confirmed=1)),
                ({}, {}, {}, dict(guarded=True)), ({}, dict(state='downloading'), {}, {}),
                ({}, dict(progress=1), {}, {}), (dict(resumed_at=0), {}, {}, {}),
                (dict(resumed_at=now - 299), {}, {}, {}), (dict(last_speed_mbps=.1), {}, {}, {}),
                (dict(valid_samples=1), {}, {}, {}), (dict(valid_samples=2.0), {}, {}, {}),
                (dict(resume_bytes=None), {}, {}, {}), ({}, dict(downloaded=-1), {}, {}),
                ({}, dict(downloaded=task.downloaded - 1), {}, {}),
                ({}, dict(downloaded=task.downloaded + 60 * MIB), {}, {}),
                ({}, {}, dict(active_ema=.1), {}), ({}, {}, dict(active_ema=None), {}),
                ({}, dict(dlspeed=.1 * MIB), {}, {}), ({}, dict(dlspeed=False), {}, {}),
                ({}, {}, dict(ts=now - 600), {}), ({}, {}, dict(ts=now + 1), {}),
                ({}, {}, dict(ts=None), {})):
            with self.subTest(trial=trial_changes, task=task_changes, speed=speed_changes, flags=flags):
                credit = {'old': dict(credit=5, ts=now)}
                self.trials['old'] = base | trial_changes
                meta['old'] = self.entry(task, active_ema=0) | speed_changes
                live = copy(task)
                vars(live).update(task_changes)
                self.assertFalse(self.p._finish_slow_trial_pause(live, now, credit, **({'confirmed': True} | flags)))
                self.assertEqual(credit['old']['credit'], 5)
                expected = dict(added_on=task.added_on, last_resume_seq=1)
                if flags.get('confirmed', True) is True and self.p._unfinished_pause(live):
                    expected['paused_at'] = now
                self.assertEqual(self.trials['old'], expected)

    def test_sample_dedup_progress_latches_and_counter_rollback(self):
        task = self.old()
        now = self.clock.time()
        for change in (dict(downloaded=task.downloaded - 1), dict(time_active=task.time_active - 1)):
            self.p._track_slow_trial_resume(task)
            with patch.multiple(task, **change):
                self.p._sample_slow_trial(task, True, 0, now)
            self.assertFalse(set(self.trials['old']) & set(self.p.SLOW_TRIAL_OPEN_KEYS))
        for speed, delta in ((.10, 0), (0, 5 * MIB)):
            self.p._track_slow_trial_resume(task)
            entry = self.trials['old']
            self.p._sample_slow_trial(task, False, speed, now)
            for field in ('time_active', 'downloaded'):
                with patch.object(task, field, None):
                    self.p._sample_slow_trial(task, True, speed, now)
            self.assertEqual(entry['valid_samples'], 0)
            with patch.object(task, 'downloaded', task.downloaded + delta):
                self.p._sample_slow_trial(task, True, speed, now)
            self.p._sample_slow_trial(task, True, 0, now)
            self.assertEqual((entry['valid_samples'], entry['max_delta'], entry['had_progress']), (1, delta, True))

    def test_session_sequence_isolation_prune_and_cleanup(self):
        task = self.open_trial()
        original = self.trials['old'].copy()
        self.p._current_downloader = 'other'
        self.assertEqual(self.trials, {})
        self.p._track_slow_trial_resume(task)
        self.p._current_downloader = 'qb'
        task.added_on += 1
        self.p._clear_slow_trial_open(task)
        self.assertEqual(self.trials['old'], original)
        self.p._sample_slow_trial(task, False, None, self.clock.time())
        self.assertNotIn('old', self.trials)
        self.p._track_slow_trial_resume(task)
        self.assertEqual(self.trials['old']['resume_seq'], 1)
        task.added_on += 1
        self.p._prune_downloader_state('qb', [task])
        self.assertNotIn('old', self.trials)
        self.p._track_slow_trial_resume(task)
        self.p._cleanup_removed_session_state(task)
        self.assertNotIn('old', self.trials)
        self.assertIn('old', self.p.data['slow_trial_state']['other'])

    def test_pending_confirmation_clears_without_failure_or_credit_reset(self):
        task = self.open_trial()
        self.p.data['wait_credit'] = {'old': dict(credit=5, ts=self.clock.time())}
        self.p._schedule_entries('threshold_pause_pending')['old'] = self.entry(task, yield_pause=False)
        self.assertEqual(self.p._recheck_threshold_pause_pending(self.snapshot()), {'old'})
        self.assertEqual(self.trials['old'], dict(added_on=task.added_on, last_resume_seq=1, paused_at=self.clock.time()))
        self.assertEqual(self.p.data['wait_credit']['old']['credit'], 5)

    def test_nonrunning_and_complete_cleanup_and_valid_recovery(self):
        tasks = [self.old(state, state=state) for state in ('stoppedDL', 'queuedDL', 'checkingDL', 'downloading', 'pausedUP')]
        for task in tasks:
            self.p._track_slow_trial_resume(task)
            self.trials[task.hash].update(failed_at=self.clock.time(), until=self.clock.time() + 60)
        tasks[-1].progress = 1
        tasks[-2].dlspeed = 2 * MIB
        self.schedule()
        saved = self.p.data['slow_trial_state']['qb']
        self.assertNotIn('pausedUP', saved)
        for task in tasks[:3]:
            self.assertNotIn('resumed_at', saved[task.hash])
            self.assertIn('until', saved[task.hash])
        self.assertTrue(saved['downloading']['had_progress'])
        self.assertNotIn('until', saved['downloading'])
        self.assertNotIn('failed_at', saved['downloading'])

    def test_speed_limit_must_be_explicit_zero(self):
        task = self.old(state='downloading')
        self.p._track_slow_trial_resume(task)
        for speed_limit in (None, False, 2048, 1, 0):
            self.next_round(120)
            self.downloader.get_speed_limit.return_value = (speed_limit, 0)
            self.schedule()
            self.assertEqual(self.trials['old']['valid_samples'], int(type(speed_limit) is int and speed_limit == 0))

    def test_trial_blocks_all_start_paths_but_is_not_a_candidate_guard(self):
        task = self.partial('a', 4 * GIB, 2 * GIB)
        self.owned(task)
        self.p._schedule_entries('speed_ema_meta')['a'] = self.entry(task, active_ema=4, ema=4)
        self.assertTrue(self.p._fresh_ok(task))
        self.assertTrue(self.p._quick_paused_candidates(self.snapshot(), {}, set(), {}))
        self.trials['a'] = self.entry(task, until=self.clock.time() + 60)
        self.assertFalse(self.p._candidate_guard(task, {}, set())[0])
        self.assertFalse(self.p._fresh_ok(task))
        self.assertFalse(self.p._quick_paused_candidates(self.snapshot(), {}, set(), {}))
        self.assertFalse(self.p._start_guarded(self.downloader, task, paused_by_plugin={'a'}))
        self.assertEqual(self.p._last_start_detail, 'slow_trial_cooldown')
        self.schedule()
        self.assertEqual(self.admission['fresh']['trial_cooling'], 1)
        self.downloader.start_torrents.assert_not_called()

    def test_disabled_preserves_credit_starts_and_trial_data(self):
        self.p._fresh_fast_track = False
        a, b = self.old('a'), self.old('b')
        self.owned(a, b)
        self.trials['a'] = self.entry(a, until=self.clock.time() + 30)
        before = deepcopy(self.trials)
        self.p.data['wait_credit'] = {'a': dict(credit=3, ts=self.clock.time() - 3600)}
        self.schedule()
        self.assertEqual(self.p.data['wait_credit']['a']['credit'], 4)
        self.assertEqual((a.state, b.state), ('downloading', 'downloading'))
        self.assertEqual(self.trials, before)
        self.assertNotIn('fresh', self.admission)

    def test_trial_write_error_does_not_reject_a_started_task(self):
        task = self.old()
        self.owned(task)
        with patch.object(self.p, '_track_slow_trial_resume', side_effect=RuntimeError):
            self.schedule()
        self.assertEqual(task.state, 'downloading')
        self.assertEqual(self.admission['ordinary_resume_started'], 1)
        self.assertTrue(any('试跑基线保存失败' in call.args[0] for call in self.log.warning.call_args_list))


class StalledTests(TrialCase):
    def stalled(self, key='stall', **changes):
        fields = dict(state='stalledDL', num_seeds=0, num_complete=0, availability=.5, time_active=600)
        return self.fresh_new(key, 12, age_hours=36, **(fields | changes))

    def test_exact_two_sample_floor_and_generic_three_sample_fallback(self):
        now = self.clock.time()
        for elapsed in (240, 599, 600):
            task = self.stalled(str(elapsed))
            self.assertIs(self.p._sample_stalled(task, True, {}, {}, now - elapsed), False)
            self.assertIs(self.p._sample_stalled(task, True, {}, {}, now), elapsed == 600)
            entry = self.p._schedule_entries('slow_backlog_state')[task.hash]
            self.assertEqual(entry['stalled_samples'], 2)
            self.assertFalse(entry['confirmed_slow'])
        for key in ('young', 'disabled', 'seeds', 'complete', 'available', 'probe'):
            task = self.stalled(key, time_active=2000)
            if key == 'young':
                task.added_on = now - 3600
            elif key == 'seeds':
                task.num_seeds = 1
            elif key == 'complete':
                task.num_complete = 1
            elif key == 'available':
                task.availability = 1
            elif key == 'probe':
                self.p._schedule_entries('probed_seeders')[key] = self.entry(task, seeders=1)
            self.p._fresh_fast_track = key != 'disabled'
            with self.subTest(key=key):
                self.assertFalse(self.p._sample_stalled(task, True, {}, {}, now - 600))
                self.assertFalse(self.p._sample_stalled(task, True, {}, {}, now))
                self.assertTrue(self.p._sample_stalled(task, True, {}, {}, now + 1))

    def test_confirmed_secondary_requires_active_time_zero_seeds_and_stalled_state(self):
        now = self.clock.time()
        for key, fields in (('ok', {}), ('short', dict(time_active=1799)), ('seed', dict(num_seeds=1)),
                            ('running', dict(state='downloading'))):
            task = self.stalled(key, **(dict(time_active=1800, num_complete=2) | fields))
            self.mark_slow(task)
            self.assertFalse(self.p._sample_stalled(task, True, {}, {}, now - 600))
            self.assertIs(self.p._sample_stalled(task, True, {}, {}, now), key == 'ok')

    def test_resume_invalid_sampling_and_movement_restart_observation(self):
        now = self.clock.time()
        for key in ('resume', 'progress', 'guard', 'probe'):
            task = self.stalled(key)
            self.assertFalse(self.p._sample_stalled(task, True, {}, {}, now - 600))
            switch = dict(action='resume', ts=now - 240) if key == 'resume' else {}
            if key == 'progress':
                task.downloaded += 1
            sample = dict(speed=2, ts=now) if key == 'probe' else {}
            self.assertFalse(self.p._sample_stalled(task, key != 'guard', switch, sample, now))
            self.assertFalse(self.p._sample_stalled(task, True, switch, {}, now + 1))

    def prepare_primary(self, budget):
        self.p.BACKLOG_DRAIN_ENTER = 1
        task = self.stalled()
        self.p._sample_stalled(task, True, {}, {}, self.clock.time() - 600)
        self.budget(budget)
        return task

    def test_primary_yields_to_actionable_new_without_marking_slow(self):
        task = self.prepare_primary(12)
        ready = self.fresh_new('ready', 12)
        self.schedule()
        self.assertEqual((task.state, ready.state), ('stoppedDL', 'downloading'))
        self.assertTrue(self.p.data['threshold_switch']['stall']['yield_pause'])
        self.assertFalse(self.p.data['slow_backlog_state']['qb']['stall']['confirmed_slow'])

    def test_second_pass_protects_primary_when_only_slow_competitor_fits(self):
        task = self.prepare_primary(12)
        other = self.old(ema=.25)
        self.owned(other)
        with patch.object(self.p, '_drain_select', wraps=self.p._drain_select) as selected:
            self.schedule()
        first, second = selected.call_args_list
        self.assertNotIn('stall', {h for h, _, _ in first.args[0]})
        self.assertIn('stall', second.args[2])
        self.assertEqual((task.state, other.state), ('stalledDL', 'stoppedDL'))
        self.assertFalse(self.p.data['slow_backlog_state']['qb']['stall']['confirmed_slow'])

    def test_fallback_cannot_keep_over_budget_running_task(self):
        task = self.prepare_primary(11)
        self.fresh_new('oversize', 50)
        self.schedule()
        self.assertEqual(task.state, 'stoppedDL')


class DiagnosticsTests(TrialCase):
    def test_zero_fields_exist_even_on_early_exit(self):
        self.p._fetch_qb_server_state.return_value = {}
        self.schedule()
        for field in ('started', 'new_starts', 'fresh_starts', 'fresh_lane_started',
                      'recovery_new_started', 'ordinary_resume_started'):
            self.assertIn(field, self.admission)
            self.assertIs(type(self.admission[field]), int)
            self.assertEqual(self.admission[field], 0)

    def test_fresh_diagnostics_and_quick_counter(self):
        self.schedule()
        for field in ('slow_probe_old', 'slow_trial_failed', 'trial_cooling'):
            self.assertIs(type(self.admission['fresh'][field]), int)
            self.assertEqual(self.admission['fresh'][field], 0)
        self.p.data['backlog_drain_state'] = {'qb': True}
        self.fresh_new('new', 2)
        stats = self.quick(100)
        self.assertEqual(stats['started'], 1)
        self.assertEqual(stats['quick_refill_started'], stats['started'])

    def test_backlog_resume_log_shows_capped_credit(self):
        self.p.BACKLOG_DRAIN_ENTER = 1
        task = self.old(ema=.2)
        self.owned(task)
        self.p.data['wait_credit'] = {'old': dict(credit=6, ts=self.clock.time())}
        self.schedule()
        self.assertEqual(self.p.data['wait_credit']['old']['credit'], 6)
        self.assertTrue(any('已等待约 1.0 小时' in call.args[0] for call in self.log.info.call_args_list))


class ZombieCompatibilityTests(ZombieCase):
    def test_trial_cooldown_does_not_block_verified_zombie_cleanup(self):
        self.p._fresh_fast_track = True
        self.mature()
        self.p._schedule_entries('slow_trial_state')['old'] = dict(
            added_on=self.old.added_on, last_resume_seq=1, until=self.clock.time() + 21600)
        self.p._save_schedule_entries('slow_trial_state')
        self.assertTrue(self.p._trial_cooling(self.old))
        self.assertTrue(self.p._zombie_ready(self.old, self.baseline, self.ready_files))
        self.assertTrue(self.authorize(self.evidence()))
        self.assertTrue(self.drop())
        self.assertNotIn('old', self.p._schedule_entries('slow_trial_state'))

    def test_real_resume_tracks_zombie_rotation_and_trial_independently(self):
        self.p._fresh_fast_track = True
        self.partial()
        start = self.baseline['stall_since']
        self.assertTrue(self.p._start_guarded(self.downloader, self.old, 100 * GIB,
                                              disk_available=130 * GIB, paused_by_plugin={'old'}))
        self.assertTrue(self.baseline['plugin_rotation']['active'])
        self.assertEqual(self.p._schedule_entries('slow_trial_state')['old']['resume_seq'], 1)
        self.old.state = 'stalledDL'
        self.old.time_active += 60
        self.observe(60)
        self.old.state = 'stoppedDL'
        self.p._clear_slow_trial_open(self.old)
        self.observe(60)
        self.assertFalse(self.baseline['plugin_rotation']['active'])
        self.assertEqual(self.baseline['stall_since'], start)


class OldLargeTests(TrialCase):
    def drain(self, *, blocked=frozenset(), switches=None, extra=(), **options):
        self.p._fair_round = self.p.SLOW_FAIR_INTERVAL
        items = [('a', 12 * GIB, 4), ('b', 12 * GIB, 3), *extra]
        slow = {'a', 'b'}
        # 40G 只够放一个：第二个放进去后，给新种留的空位就不足 20G。
        defaults = dict(items=items, budget=40 * GIB, forced=set(), slow=slow, blocked=blocked,
                        wait_credit={'a': dict(credit=6), 'b': dict(credit=2)}, switch_ts=switches or {},
                        probe_candidates=[], new_hashes=set(), waiting_slow=slow, sunk=slow, active_slow=slow,
                        slow_probe_old=slow, start_paths={h: ['/' + h] for h, _, _ in items})
        return self.p._drain_select(**(defaults | options))['chosen']

    def test_non_backlog_one_old_only_and_credit_capped_or_frozen(self):
        self.budget(40)
        a, b = self.old('a'), self.old('b')
        small = self.old('small', left=10)
        self.owned(a, b, small)
        self.p.data['wait_credit'] = {h: dict(credit=c, ts=self.clock.time() - 7200)
                                      for h, c in (('a', 5), ('b', .25), ('small', 0))}
        self.schedule()
        self.assertEqual(self.admission['fresh']['slow_probe_old'], 2)
        self.assertEqual((a.state, b.state, small.state), ('downloading', 'stoppedDL', 'downloading'))
        self.assertEqual([self.p.data['wait_credit'][h]['credit'] for h in ('a', 'b', 'small')], [1, .25, 0])
        self.assertTrue(all(row['ts'] == self.clock.time() for row in self.p.data['wait_credit'].values()))

    def test_quick_recovery_excludes_only_old_large_below_boundary(self):
        tasks = [self.old(), self.old('young', added_on=self.clock.time() - 100),
                 self.old('boundary', ema=.1), self.old('small', left=6)]
        self.owned(*tasks)
        ranked = self.p._quick_paused_candidates(self.snapshot(), {}, set(), {}, recovery=True)
        self.assertEqual({task.hash for _, task in ranked}, {'young', 'boundary', 'small'})

    def test_fair_credit_tie_prioritizes_earlier_switch_only_when_enabled(self):
        kwargs = dict(slow_probe_old=set(), budget=12 * GIB, switches={'a': dict(ts=20), 'b': dict(ts=10)})
        self.assertEqual(self.drain(**kwargs), {'b'})
        self.p._fresh_fast_track = False
        self.assertEqual(self.drain(**kwargs), {'a'})

    def test_all_backlog_paths_share_one_slot_including_idle_recent(self):
        for mode in ('normal', 'soft', 'tight'):
            for age in (0, 100, 301):
                with self.subTest(mode=mode, age=age):
                    switches = {h: dict(ts=self.clock.time() - age) for h in 'ab'} if age else {}
                    self.assertEqual(self.drain(recovery_mode=mode, block_new=mode == 'tight',
                                                blocked=set(switches), switches=switches), {'a'})
        self.assertEqual(self.drain(can_resume=lambda h: h == 'b'), {'b'})
        self.assertEqual(self.drain(blocked={'a', 'b'}, extra=[('other', GIB, 1)]), {'other'})
        self.assertEqual(self.drain(blocked={'a'}), {'b'})

    def test_priority_including_slow_and_cooling_finishers_and_probes(self):
        extra = [('p', GIB, 1)]
        for kwargs in (dict(fresh_lane={'p'}), dict(new_hashes={'p'}),
                       dict(finisher={'p'}, slow={'a', 'b', 'p'}, blocked={'p'},
                            switches={'p': dict(ts=self.clock.time() - 301)})):
            self.assertEqual(self.drain(extra=extra, **kwargs), {'p'})
        with patch.object(self.p, '_probe_reservation', return_value=({'probe'}, GIB, 1)):
            self.assertFalse(self.drain())
        self.assertEqual(self.drain(extra=extra, new_hashes={'p'}, recovery_mode='tight', block_new=True), {'a'})
        self.assertEqual(self.drain(extra=extra, new_hashes={'p'}, can_resume=lambda h: h != 'p'), {'a'})

    def test_priority_requires_real_path_budget_slot_and_ownership(self):
        def actionable(**changes):
            args = dict(fresh_lane=set(), new_hashes={'n'}, finisher=set(), block_new=False,
                        chosen={'other'}, hard_unstartable=set(), slow=set(), dead=set(), blocked=set(),
                        recent=set(), start_paths={'n': ['/n'], 'other': ['/other']},
                        pool_weights={'n': 2}, remaining=2, has_slot=lambda h: True, can_resume=None)
            return self.p._has_actionable_priority(**(args | changes))

        self.assertTrue(actionable())
        for kwargs in (dict(block_new=True), dict(start_paths={}), dict(pool_weights={}), dict(pool_weights={'n': 0}),
                       dict(remaining=1), dict(has_slot=lambda h: False), dict(can_resume=lambda h: False),
                       dict(start_paths={'n': ['/other/E1'], 'other': ['/other']}),
                       dict(deferred_check=lambda h: True), dict(attempted={'n'}), dict(slow={'n'}),
                       dict(recent={'n'}), dict(dead={'n'}), dict(blocked={'n'}), dict(hard_unstartable={'n'})):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(actionable(**kwargs))
        self.assertTrue(actionable(priority_started={'n'}, block_new=True))
        self.assertTrue(actionable(probes={'probe'}, block_new=True))
        self.assertTrue(actionable(finisher={'n'}, slow={'n'}, blocked={'n'}, block_new=True))
        self.assertFalse(actionable(finisher={'n'}, recent={'n'}))
        self.assertFalse(actionable(finisher={'n'}, attempted={'n'}))
        self.assertTrue(actionable(chosen={'n'}, slow={'n'}, blocked={'n'}, attempted={'n'}, remaining=0))
        self.assertFalse(actionable(chosen={'n'}, hard_unstartable={'n'}))
        self.assertFalse(actionable(chosen={'n'}, start_paths={}))

    def test_non_backlog_mixed_sources_and_old_exclusion(self):
        old = self.old()
        fin = self.old('fin', left=2, ema=.12)
        self.owned(old, fin)
        fresh = self.fresh_new('fresh', 2)
        new = self.fresh_new('new', 2, age_hours=30)
        self.schedule()
        self.assertEqual([t.state for t in (old, fin, fresh, new)], ['stoppedDL'] + ['downloading'] * 3)
        self.assertEqual(self.admission['started'], 3)
        for field in ('fresh_starts', 'fresh_lane_started', 'recovery_new_started', 'ordinary_resume_started'):
            self.assertEqual(self.admission[field], 1)
        self.assertEqual(self.admission['new_start_bytes'], 2 * GIB)
        self.assertEqual(set(self.trials), {'fin'})

    def test_post_swap_priority_cancels_old_selection_before_launch(self):
        self.p.BACKLOG_DRAIN_ENTER = 1
        self.budget(25)
        low = self.sized('low', 13, state='downloading', time_active=3600, dlspeed=MIB / 10, downloaded=100,
                         added_on=self.clock.time() - 36 * 3600)
        self.p.data['threshold_switch'] = {'low': dict(action='resume', ts=self.clock.time())}
        self.fresh_new('oversize', 80)
        for _ in range(2):
            self.schedule()
            self.next_round(300)
            low.downloaded += 100
        self.metrics()
        old = self.old()
        self.owned(old)
        sub = self.fresh_new('sub', 13, age_hours=30)
        self.p._schedule_entries('speed_ema_meta')['sub'] = self.entry(sub, ema=5)
        with patch.object(self.p, '_low_replacement', wraps=self.p._low_replacement) as swap:
            self.schedule()
        self.assertEqual(swap.call_args.args[1], {'old', 'low'})
        self.assertEqual(self.admission['low_throughput_yield'], 1)
        self.assertEqual((low.state, sub.state, old.state), ('stoppedDL', 'downloading', 'stoppedDL'))
        self.assertEqual(self.admission['chosen'], 1)

    def test_sunk_refill_never_starts_old_after_successful_priority(self):
        old = self.old(resident=16)
        fail = self.partial('fail', 16 * GIB, 20 * GIB)
        self.owned(old, fail)
        fresh = self.fresh_new('fresh', 2)
        self.downloader.refused.add('fail')
        self.budget(40)
        with patch.object(self.p, '_has_actionable_priority', wraps=self.p._has_actionable_priority) as priority:
            self.schedule()
        self.assertEqual(self.admission['disk_recovery']['mode'], 'soft')
        self.assertEqual((fresh.state, old.state), ('downloading', 'stoppedDL'))
        self.assertEqual(priority.call_args.kwargs['priority_started'], {'fresh'})

    def test_sunk_refill_failed_priority_releases_exactly_one_slot(self):
        a, b = self.old('a', resident=16), self.old('b', resident=16)
        self.owned(a, b)
        self.fresh_new('fail', 2)
        self.downloader.refused.add('fail')
        self.budget(40)
        with patch.object(self.p, '_has_actionable_priority', wraps=self.p._has_actionable_priority) as priority:
            self.schedule()
        self.assertEqual(sum(t.state == 'downloading' for t in (a, b)), 1)
        self.assertIn('fail', priority.call_args.kwargs['attempted'])
        self.assertEqual(self.admission['ordinary_resume_started'], 1)
