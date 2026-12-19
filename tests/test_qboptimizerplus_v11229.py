import unittest
from copy import copy
from unittest.mock import patch

from test_qboptimizerplus_v1121 import GIB, Meta, Obj
from test_qboptimizerplus_v11228 import HOUR, MIB, ActiveTrialTests, LibraryTests, SearchTests


class V11229RegressionTests(ActiveTrialTests):
    def test_trial_changed_does_not_block_unrelated_resumes(self):
        old = self.run_trial(300)
        self.budget(40)
        good = self.partial('good', 2 * GIB, 8 * GIB, state='stoppedDL', dlspeed=0,
                            added_on=self.clock.now - 36 * HOUR, num_seeds=5)
        self.p._save_threshold_paused({'good'}, [old, good])
        self.p._schedule_entries('speed_ema_meta')['good'] = dict(added_on=good.added_on, ts=self.clock.now,
                                                                  ema=5.0, active_ema=5.0)
        self.p.data['speed_ema_meta'] = self.p._schedule_tables['speed_ema_meta']
        self.p.data.setdefault('speed_ema', {})['good'] = 5.0
        live = copy(old)
        live.downloaded += 6 * MIB
        orig_session = self.p._session
        with patch.object(self.p, '_session',
                          side_effect=lambda qbc, h: live if h == 'old' and old.state == 'downloading' else orig_session(qbc, h)):
            self.schedule()
        self.assertEqual(old.state, 'downloading')
        self.assertEqual(good.state, 'downloading')
        self.downloader.stop_torrents.assert_not_called()
        self.downloader.start_torrents.assert_called_once_with(ids=['good'])
        self.assertEqual(self.p._metrics['rejected'].get('trial_changed'), 1)
        self.assertEqual(self.p._metrics['rejected'].get('pause_failed', 0), 0)

    def test_trial_changed_on_budget_eviction_pauses_normally_without_cooling(self):
        old = self.run_trial(300)
        self.budget(16)
        # budget 16 GiB: knapsack prefers 8 GiB good (5 MB/s) over 12 GiB old; live speed spike skips trial fail
        good = self.partial('good', 2 * GIB, 8 * GIB, state='stoppedDL', dlspeed=0,
                            added_on=self.clock.now - 36 * HOUR, num_seeds=5)
        self.p._save_threshold_paused({'good'}, [old, good])
        self.p._schedule_entries('speed_ema_meta')['good'] = dict(added_on=good.added_on, ts=self.clock.now,
                                                                  ema=5.0, active_ema=5.0)
        self.p.data['speed_ema_meta'] = self.p._schedule_tables['speed_ema_meta']
        self.p.data.setdefault('speed_ema', {})['good'] = 5.0
        live = copy(old)
        live.dlspeed = MIB
        orig_session = self.p._session
        with patch.object(self.p, '_session',
                          side_effect=lambda qbc, h: live if h == 'old' and old.state == 'downloading' else orig_session(qbc, h)):
            self.schedule()
        self.assertEqual(old.state, 'stoppedDL')
        self.assertEqual(good.state, 'downloading')
        self.assertNotIn('until', self.trials['old'])
        self.assertEqual(self.p._metrics['rejected'].get('trial_changed'), 1)
        self.assertEqual(self.p._metrics['rejected'].get('pause_failed', 0), 0)

    def test_unconfirmed_old_zero_speed_trial_stops_at_300s_without_three_rounds(self):
        old = self.run_trial(300)
        self.p.data['slow_backlog_state']['qb']['old']['confirmed_slow'] = False
        self.p.data['slow_backlog_state']['qb']['old']['slow_streak'] = 0
        old.time_active = 600
        self.trials['old']['resume_active'] = 300
        self.schedule()
        self.assertEqual(old.state, 'stoppedDL')
        self.downloader.stop_torrents.assert_called_once_with(ids=['old'])
        self.assertEqual(self.admission['fresh']['slow_trial_failed'], 1)
        self.assertEqual(self.trials['old']['until'], self.clock.now + 6 * HOUR)

    def test_unselected_priority_zero_file_does_not_trigger_trial_changed(self):
        old = self.run_trial(300)
        self.files['old'] = [
            Obj(index=0, name='pack/ep01.mkv', size=0, progress=0, priority=0, identity_known=True),
            Obj(index=1, name='pack/ep02.mkv', size=12 * GIB, progress=0, priority=1, identity_known=True),
        ]
        self.schedule()
        self.assertEqual(old.state, 'stoppedDL')
        self.downloader.stop_torrents.assert_called_once_with(ids=['old'])
        self.assertEqual(self.p._metrics['rejected'].get('trial_changed', 0), 0)

    def test_two_consecutive_dual_zero_trial_failures_extend_cooldown_to_24h(self):
        old = self.run_trial(300)
        old.num_seeds = 0
        old.num_complete = 0
        old.dlspeed = 0
        self.schedule()
        self.assertEqual(self.trials['old']['zero_fail_streak'], 1)
        self.assertEqual(self.trials['old']['until'], self.clock.now + 6 * HOUR)

        self.clock.sleep(6 * HOUR + 10)
        old.state = 'downloading'
        self.p._track_slow_trial_resume(old)
        self.clock.sleep(60)
        old.time_active += 60
        self.quick(free=200)
        self.next_round(240)
        old.time_active += 240
        self.schedule()
        self.assertEqual(old.state, 'stoppedDL')
        self.assertEqual(self.trials['old']['zero_fail_streak'], 2)
        self.assertEqual(self.trials['old']['until'], self.clock.now + 24 * HOUR)


class V11229MovieBudgetPrefilterTests(SearchTests):
    def test_over_budget_movie_candidates_skip_metainfo_parse(self):
        self.info['size'] = 5 * GIB
        self.info['available_bytes'] = 10 * GIB
        big_a = self.candidate('Knot.2021.2160p.WEB-DL.a', hash='a', size=20 * GIB, seeders=10)
        big_b = self.candidate('Knot.2021.2160p.WEB-DL.b', hash='b', size=15 * GIB, seeders=8)
        ok = self.candidate('Knot.2021.1080p.WEB-DL', hash='c', size=5 * GIB, seeders=6)
        with patch.object(self.module, 'MetaInfo', wraps=Meta) as parser:
            best, reason = self.select(big_a, big_b, ok)
        self.assertIs(best, ok)
        self.assertEqual(reason, '')
        self.assertEqual(parser.call_count, 1)
        self.assertTrue(self.audit['had_budget_filtered'])
        self.assertEqual(self.info['budget_diag']['budget_filtered'], 2)
        self.assertEqual(self.info['budget_diag']['min_candidate_bytes'], 15 * GIB)


class V11229ZombieLibraryLogsTests(LibraryTests):
    def test_zombie_library_success_and_abort_emit_named_logs(self):
        self.movie()
        with patch.object(self.p, '_zombie_final_invariant_check', return_value=None):
            self.assertEqual(self.partial_queue(), [])
        infos = [args[0] for args, _ in self.log.info.call_args_list if args]
        self.assertTrue(any('【僵尸临删中止】' in msg and 'old' in msg for msg in infos))
        self.assertIn('old', self.p._schedule_entries('zombie_library_waiting'))

        self.p._zombie_library_checks = 0
        self.assertEqual(self.partial_queue(), [])
        infos = [args[0] for args, _ in self.log.info.call_args_list if args]
        self.assertTrue(any('【僵尸在库】已删除' in msg and self.old.name in msg for msg in infos))
        self.assertNotIn('old', self.p._schedule_entries('zombie_library_waiting'))


if __name__ == '__main__':
    unittest.main()
