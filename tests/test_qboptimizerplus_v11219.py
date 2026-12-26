"""v1.12.19 主轮与快补位的收尾门槛、预算和已移走残壳回放。"""

from unittest.mock import patch

from test_qboptimizerplus_v1121 import GIB, Obj
from test_qboptimizerplus_v11217 import MIB, V11217Case


class FinisherTests(V11217Case):
    def quick_tiers(self):
        ranked = self.p._quick_paused_candidates(self.snapshot(), {}, set(), {}, recovery=True)
        return {task.hash: tier for tier, task in ranked}

    def fast_running(self, gib=10):
        return self.fresh_new('fast', gib, state='downloading', dlspeed=6 * MIB, time_active=300)

    def test_connected_seeds_do_not_promote_slow_finishers_in_either_round(self):
        tasks = []
        for index, speed in enumerate((0, 0.01, 0.04)):
            task = self.partial(f'slow{index}', 12 * GIB, 4 * GIB, num_seeds=8, time_active=3600)
            self.mark_slow(task, ema=speed)
            tasks.append(task)
        self.owned(*tasks)
        self.assertEqual(self.quick_tiers(), {t.hash: 1 for t in tasks})
        self.schedule()
        metrics = self.p._metrics['admission']['fresh']
        self.assertEqual(metrics['finishers'], 0)
        self.assertEqual(metrics['slow_finishers_demoted'], 3)

    def test_confirmed_slow_at_boundary_retains_priority(self):
        task = self.partial('boundary', 3 * GIB, GIB, time_active=3600)
        self.owned(task)
        self.mark_slow(task, ema=0.10)
        self.assertEqual(self.quick_tiers(), {'boundary': 0})
        self.schedule()
        metrics = self.p._metrics['admission']['fresh']
        self.assertEqual((metrics['finishers'], metrics['slow_finishers_demoted']), (1, 0))
        self.assertEqual(task.state, 'downloading')

    def test_current_recovery_precedes_active_ema_and_active_zero_overrides_probe(self):
        task = self.partial('recover', 12 * GIB, 4 * GIB, num_seeds=6, time_active=3600)
        self.owned(task)
        self.mark_slow(task, ema=0)
        self.p._schedule_entries('speed_ema_meta')[task.hash]['ema'] = 2.0
        self.p._schedule_entries('probe_speed_meta')[task.hash] = self.entry(task, speed=8)
        self.assertFalse(self.p._finisher_viable(task, confirmed_slow=False))
        self.assertFalse(self.p._finisher_viable(task, current=float('inf')))
        self.assertTrue(self.p._finisher_viable(task, current=0.10))
        self.assertEqual(self.quick_tiers(), {'recover': 1})

        task.state = 'downloading'
        task.dlspeed = MIB // 8
        self.schedule()
        self.assertLess(self.p._active_speed(task), 0.10)
        self.assertEqual(self.p._metrics['admission']['fresh']['finishers'], 1)

    def test_only_same_session_unexpired_probe_can_replace_missing_ema(self):
        task = self.partial('sample', 3 * GIB, GIB, num_seeds=20)
        probe = self.p._schedule_entries('probe_speed_meta')
        self.assertFalse(self.p._finisher_viable(task))
        probe[task.hash] = self.entry(task, speed=0.09)
        self.assertFalse(self.p._finisher_viable(task))
        probe[task.hash]['speed'] = 0.10
        self.assertTrue(self.p._finisher_viable(task))
        self.assertFalse(self.p._finisher_viable(task, confirmed_slow=True))
        self.clock.sleep(self.p.PROBE_CACHE_TTL)
        self.assertFalse(self.p._finisher_viable(task))
        probe[task.hash] = self.entry(task, speed=5)
        self.p._schedule_entries('slow_backlog_state')[task.hash] = self.entry(task, confirmed_slow=True)
        self.assertFalse(self.p._finisher_viable(task))
        self.p._schedule_entries('speed_ema_meta')[task.hash] = self.entry(task, ema=3)
        self.assertTrue(self.p._finisher_viable(task))
        task.added_on += 1
        self.assertFalse(self.p._finisher_viable(task))
        probe[task.hash] = self.entry(task, speed=1)
        self.assertTrue(self.p._finisher_viable(task))

    def test_slow_partials_cannot_reserve_space_against_running_fresh(self):
        fast = self.fast_running()
        tasks = [self.partial(f'slow{i}', 12 * GIB, 4 * GIB, num_seeds=12) for i in range(3)]
        self.owned(*tasks)
        for task in tasks:
            self.mark_slow(task, ema=0.04)
        self.set_free_gb(62)
        self.schedule()
        metrics = self.p._metrics['admission']['fresh']
        self.assertEqual(metrics['slow_finishers_demoted'], 3)
        self.assertEqual((metrics['finisher_reserve_bytes'], metrics['kept_fresh']), (0, 1))
        self.assertEqual(fast.state, 'downloading')
        self.downloader.stop_torrents.assert_not_called()
        self.downloader.start_torrents.assert_not_called()

    def test_multiple_viable_finishers_reserve_at_most_five_gib(self):
        fast = self.fast_running()
        tasks = [self.partial(f'fin{i}', 12 * GIB, 4 * GIB) for i in range(3)]
        self.owned(*tasks)
        for task in tasks:
            self.p._schedule_entries('speed_ema_meta')[task.hash] = self.entry(task, ema=2)
        self.set_free_gb(65)
        self.schedule()
        metrics = self.p._metrics['admission']['fresh']
        self.assertEqual(metrics['finishers'], 3)
        self.assertEqual(metrics['finisher_reserve_bytes'], 5 * GIB)
        self.assertEqual(metrics['kept_fresh'], 1)
        self.assertEqual(fast.state, 'downloading')
        self.assertEqual(sum(task.state == 'downloading' for task in tasks), 1)

    def test_four_gib_finisher_wins_with_twelve_gib_budget(self):
        fast = self.fast_running()
        task = self.partial('fin', 20 * GIB, 4 * GIB)
        self.owned(task)
        self.p._schedule_entries('speed_ema_meta')[task.hash] = self.entry(task, ema=2)
        self.set_free_gb(62)
        self.schedule()
        metrics = self.p._metrics['admission']['fresh']
        self.assertEqual(metrics['finisher_reserve_bytes'], 4 * GIB)
        self.assertEqual((metrics['keep'], metrics['kept_fresh']), (1, 0))
        self.assertEqual((task.state, fast.state), ('downloading', 'stoppedDL'))

    def test_over_budget_guarded_and_cooling_finishers_reserve_nothing(self):
        fast = self.fast_running(3)
        large = self.partial('large', 12 * GIB, 4 * GIB)
        blocked = self.partial('blocked', 3 * GIB, GIB)
        cooling = self.partial('cooling', 3 * GIB, GIB)
        guarded = self.partial('guarded', 3 * GIB, GIB)
        self.owned(large, blocked, cooling, guarded)
        for task in (large, blocked, cooling, guarded):
            self.p._schedule_entries('speed_ema_meta')[task.hash] = self.entry(task, ema=3)
        self.p.data['threshold_switch'] = {blocked.hash: self.entry(blocked, action='pause')}
        self.p._schedule_entries('fresh_slow_state')[cooling.hash] = self.entry(cooling, until=self.clock.time() + 600)
        self.guard_pause(guarded)
        self.set_free_gb(53)
        self.schedule()
        metrics = self.p._metrics['admission']['fresh']
        self.assertEqual(metrics['finishers'], 4)
        self.assertEqual(metrics['finisher_reserve_bytes'], 0)
        self.assertEqual(fast.state, 'downloading')

    def test_metrics_reflect_final_pass_when_stalled_task_cannot_yield(self):
        fast = self.fast_running()
        task = self.partial('stalled', 12 * GIB, 4 * GIB, state='stalledDL', time_active=3600, num_seeds=1)
        self.mark_slow(task, ema=0.25)
        for age in (600, 300):
            self.p._sample_stalled(task, True, {}, {}, self.clock.time() - age)
        for index in range(36):
            self.fresh_new(f'oversize{index}', 20, age_hours=30)
        self.set_free_gb(62)
        with patch.object(self.p, '_drain_select', wraps=self.p._drain_select) as select:
            self.schedule()
        trial, final = select.call_args_list
        self.assertIn(fast.hash, trial.args[2])
        self.assertNotIn(fast.hash, final.args[2])
        metrics = self.p._metrics['admission']['fresh']
        self.assertEqual((metrics['kept_fresh'], metrics['finisher_reserve_bytes']), (0, 4 * GIB))

    def test_switch_off_preserves_ranking_and_both_wait_credit_tables(self):
        self.p._fresh_fast_track = False
        fast = self.fast_running()
        task = self.partial('slow', 12 * GIB, 4 * GIB, num_seeds=5)
        self.owned(task)
        self.mark_slow(task, ema=0.10)
        self.p.data['wait_credit'] = {
            'fast': dict(credit=4, ts=self.clock.time() - 1800),
            'slow': dict(credit=1, ts=self.clock.time() - 1800),
        }
        self.set_free_gb(62)
        with patch.object(self.p, '_finisher_viable', side_effect=AssertionError):
            self.assertEqual(self.quick_tiers(), {'slow': 1})
            self.schedule()
        self.assertEqual((fast.state, task.state), ('downloading', 'stoppedDL'))
        for key, expected in (('fast', 3), ('slow', 1.5)):
            self.assertEqual(self.p.data['wait_credit'][key]['credit'], expected)
            self.assertEqual(self.p.data['wait_credit_meta']['qb'][key]['credit'], expected)
        self.assertNotIn('fresh', self.p._metrics['admission'])
        self.assertNotIn('all_moved_skipped', self.p._metrics['admission'])


class MovedShellTests(V11217Case):
    def shell(self, *, started=False, extra_file=False):
        folder = self.root / 'shared'
        folder.mkdir()
        target = self.root / 'library.mkv'
        target.write_bytes(bytes(1000))
        self.downloads.get_by_hash.return_value = Obj(username='RSS', download_hash='shell', tmdbid=42)
        self.rows = [self.row('shared/E1.mkv', download_hash='shell', dest=str(target))]
        files = [self.file('shared/E1.mkv', progress=0.5 if started else 0)]
        if extra_file:
            files.append(self.file('shared/E2.mkv'))
        activity = dict(progress=0.5, downloaded=500, completed=500, time_active=900) if started else {}
        task = self.new('shell', content_path=str(folder), files=files, size=1000 * len(files), **activity)
        self.owned(task)
        return task

    def prime_evidence(self, task):
        self.assertFalse(self.p._upload_blocked(self.downloader, task))
        self.assertEqual(self.p._evidence_cache[task.hash]['moved'], {0})

    def test_expired_backoff_repeated_full_rounds_never_attempt_recovery_or_pause(self):
        task = self.shell(started=True)
        self.p._defer_new(task, 'all_moved')
        self.p._flush_backoff()
        for _ in range(2):
            self.clock.sleep(601)
            self.assertFalse(self.p._deferred(task))
            admission = self.report()['admission']
            self.assertEqual(admission['attempts'], 0)
            self.assertEqual(admission['fresh']['all_moved_skipped'], 1)
            self.assertEqual(admission['paused'], 0)
            self.assertTrue(self.p._deferred(task))
            self.assertEqual(self.p._backoff_entries()[task.hash]['reason'], 'all_moved')
            self.assertIn(task.hash, self.p.data['threshold_paused'])
            self.assertNotIn(task.hash, self.p._schedule_entries('moved_shells_pending'))
            self.assertFalse(any('恢复失败' in str(c) for c in self.log.warning.call_args_list))
        self.downloader.start_torrents.assert_not_called()
        self.downloader.stop_torrents.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_shared_directory_skips_recovery_but_sibling_blocks_record_cleanup(self):
        task = self.shell()
        sibling = self.root / 'shared/E2.mkv.!qB'
        sibling.write_bytes(b'partial')
        self.prime_evidence(task)
        self.qbc.torrents_files.reset_mock()
        self.query.all.reset_mock()
        with patch.object(self.p, '_only_sidecars', wraps=self.p._only_sidecars) as sidecars:
            self.schedule()
        sidecars.assert_called_once()
        admission = self.p._metrics['admission']
        self.assertEqual((admission['attempts'], admission['fresh']['all_moved_skipped']), (0, 1))
        self.assertEqual(self.p._backoff_entries()[task.hash]['reason'], 'all_moved')
        self.assertEqual(sibling.read_bytes(), b'partial')
        self.downloader.start_torrents.assert_not_called()
        self.downloader.stop_torrents.assert_not_called()
        self.qbc.torrents_files.assert_not_called()
        self.qbc.torrents_info.assert_not_called()
        self.query.all.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_switch_off_still_rechecks_clean_zero_activity_shell_record_only(self):
        self.p._fresh_fast_track = False
        task = self.shell()
        self.prime_evidence(task)
        self.schedule()
        self.qbc.torrents_delete.assert_called_once_with(torrent_hashes=task.hash, delete_files=False)
        self.assertEqual(self.p._metrics['admission']['all_moved_skipped'], 1)
        self.assertNotIn('fresh', self.p._metrics['admission'])
        self.assertTrue((self.root / 'library.mkv').is_file())

    def test_changed_live_files_abort_cleanup_after_selection(self):
        task = self.shell()
        self.prime_evidence(task)
        # 仅 qB 端变化，选种沿用当轮快照，临删时必须再读取一次。
        self.files[task.hash][0].name = 'shared/replaced.mkv'
        self.schedule()
        self.assertEqual(self.p._metrics['admission']['fresh']['all_moved_skipped'], 1)
        self.assertGreaterEqual(self.qbc.torrents_files.call_count, 2)
        self.qbc.torrents_delete.assert_not_called()

    def test_incomplete_or_inconsistent_proof_cannot_skip_selection(self):
        task = self.shell()
        self.prime_evidence(task)
        self.assertTrue(self.p._all_moved_before_selection(task))
        evidence = self.p._evidence_cache[task.hash]
        guard = self.p._schedule_entries('file_upload_guard')[task.hash]
        for changes in ({'media': set()}, {'moved': set()}, {'missing': set()}, {'blocked': True},
                        {'side_blocked': True}, {'partial': {0}}, {'backlog': True}):
            with self.subTest(evidence=changes), patch.dict(evidence, changes):
                self.assertFalse(self.p._all_moved_before_selection(task))
        for changes in ({'receipt_errors': [0]}, {'added_on': task.added_on - 1}, {'unresolved': [0]},
                        {'states': {'0': 'LOCAL_PRESENT'}}, {'guard_pause_pending': True}):
            with self.subTest(guard=changes), patch.dict(guard, changes):
                self.assertFalse(self.p._all_moved_before_selection(task))
        files = self.p._files_cache[task.hash][1]
        for status, snapshot in (('UNKNOWN', files), ('READY', [])):
            with patch.dict(self.p._files_cache, {task.hash: (status, snapshot)}):
                self.assertFalse(self.p._all_moved_before_selection(task))
        for field, value in (('name', 'shared/changed.mkv'), ('size', 2000), ('priority', 0), ('identity_known', False)):
            with self.subTest(field=field), patch.object(files[0], field, value):
                self.assertFalse(self.p._all_moved_before_selection(task))
        with patch.object(self.p, '_local_files', side_effect=OSError):
            self.assertFalse(self.p._all_moved_before_selection(task))

    def test_readded_session_rechecks_and_can_resume(self):
        task = self.shell()
        self.prime_evidence(task)
        task.added_on = self.clock.time()
        self.owned(task)
        self.rows.clear()
        self.schedule()
        self.assertEqual(self.p._metrics['admission']['fresh']['all_moved_skipped'], 0)
        self.downloader.start_torrents.assert_called_once_with(ids=[task.hash])
        self.qbc.torrents_delete.assert_not_called()

    def test_partial_move_skips_only_confirmed_episode_then_resumes(self):
        task = self.shell(extra_file=True)
        self.prime_evidence(task)
        self.schedule()
        self.assertEqual(self.p._metrics['admission']['fresh']['all_moved_skipped'], 0)
        self.assertEqual([f.priority for f in self.files[task.hash]], [0, 1])
        self.assertEqual(task.state, 'downloading')
        self.qbc.torrents_delete.assert_not_called()

    def test_local_partial_restored_after_guard_scan_can_resume(self):
        task = self.shell()
        self.prime_evidence(task)
        (self.root / 'shared/E1.mkv.!qB').touch()
        self.schedule()
        self.assertEqual(self.p._metrics['admission']['fresh']['all_moved_skipped'], 0)
        self.assertEqual(task.state, 'downloading')
        self.qbc.torrents_delete.assert_not_called()

    def test_invalidated_evidence_after_file_refresh_reenters_normal_verification(self):
        task = self.shell()
        self.prime_evidence(task)
        self.files[task.hash][0].name = 'shared/changed.mkv'
        self.p._get_torrent_files(self.downloader, task.hash, force_refresh=True)
        self.assertNotIn(task.hash, self.p._evidence_cache)
        self.schedule()
        admission = self.p._metrics['admission']
        self.assertEqual((admission['attempts'], admission['fresh']['all_moved_skipped']), (1, 0))
        self.assertIn(task.hash, self.p._protected_hashes)
        self.qbc.torrents_delete.assert_not_called()


class SchedulingInvariantsTests(V11217Case):
    def test_recent_resume_protects_zombie_during_switch_cooldown(self):
        task = self.partial('zombie', 4 * GIB, 12 * GIB, state='downloading', time_active=7200,
                            dlspeed=MIB // 8, added_on=self.clock.time() - 2 * 86400)
        self.mark_slow(task, ema=0.10)
        self.p.data['threshold_switch'] = {
            task.hash: dict(action='resume', ts=self.clock.time() - self.p.SWITCH_COOLDOWN + 1)}
        other = self.fresh_new('other', 10, state='downloading', dlspeed=6 * MIB, time_active=300)
        self.set_free_gb(62)
        self.schedule()
        self.assertEqual(self.p._metrics['admission']['fresh']['zombies'], 1)
        self.assertEqual((task.state, other.state), ('downloading', 'stoppedDL'))
        self.downloader.stop_torrents.assert_called_once_with(ids=[other.hash])

    def test_zero_speed_forced_sprint_retains_move_headroom(self):
        task = self.partial('forced', 7 * GIB, GIB, state='forcedDL', num_seeds=2, time_active=3600)
        other = self.fresh_new('other', 5)
        self.set_free_gb(62)
        self.schedule()
        admission = self.p._metrics['admission']
        self.assertEqual(admission['fresh']['slow_finishers_demoted'], 1)
        self.assertEqual(admission['sprint_bytes'], GIB)
        self.assertEqual(admission['move_headroom_bytes'], 8 * GIB)
        self.assertEqual(admission['budget_bytes'], 4 * GIB)
        self.assertEqual((task.state, other.state), ('forcedDL', 'stoppedDL'))
        self.qbc.torrents_set_force_start.assert_not_called()
        self.downloader.stop_torrents.assert_not_called()

    def test_cooling_fresh_task_cannot_restart_during_non_backlog_probe(self):
        task = self.fresh_new('cooling', 2, state='downloading', dlspeed=MIB // 16, time_active=900)
        self.fresh_new('busy', 5, state='downloading', dlspeed=6 * MIB, time_active=300)
        self.schedule()
        self.assertEqual(task.state, 'stoppedDL')
        self.next_round(600)
        self.metrics()
        self.assertGreater(self.p._schedule_entries('fresh_slow_state')[task.hash]['until'], self.clock.time())
        self.assertFalse(self.p._never_started(task))
        self.schedule()
        self.assertEqual(self.p._metrics['probe']['candidates'], 1)
        self.assertEqual(self.p._metrics['probe']['started'], 0)
        self.assertEqual(task.state, 'stoppedDL')
        self.downloader.start_torrents.assert_not_called()
