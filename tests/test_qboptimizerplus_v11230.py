"""v1.12.30 上传缓存、限速归属、冻结隔离和订阅防重的离线回归。"""

import json
import math
from contextlib import nullcontext
from copy import copy, deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from test_qboptimizerplus_v1121 import GIB, Obj, OptimizerCase
from test_qboptimizerplus_v11221 import TrialCase


class SpoolCase(OptimizerCase):
    def setUp(self):
        super().setUp()
        self.p = self.plugin
        self.p._enable_spool_guard = True

    @property
    def state(self):
        return self.p.data['spool_backpressure_state']['qb']

    def guard(self, used=910, **kwargs):
        self.sample(used, **kwargs)
        self.p._apply_spool_guard(self.downloader, list(self.torrents.values()))

    def thaw(self):
        for _ in range(2):
            self.advance(15)
            self.guard(730)


class SpoolTests(SpoolCase):
    def test_switches_defaults_onlyonce_and_version(self):
        package = json.loads((Path(__file__).resolve().parents[1] / 'package.v2.json').read_text())
        self.assertEqual(self.p.plugin_version, package['QbOptimizerPlus']['version'])
        self.assertTrue(package['QbOptimizerPlus']['history']['v1.12.30'])
        self.assertTrue(package['QbOptimizerPlus']['history']['v1.12.31'])
        form, defaults = self.p.get_form()
        switches = set()

        def visit(nodes):
            for node in nodes:
                if node.get('component') == 'VSwitch':
                    switches.add(node['props'].get('model'))
                if isinstance(node.get('content'), list):
                    visit(node['content'])

        visit(form)
        keys = {'enable_spool_freeze_limit', 'enable_library_dup_guard', 'enable_library_dup_auto_delete'}
        self.assertTrue(keys <= switches)
        for value, expected in [('false', False), ('1', True), ('junk', False), (True, True)]:
            self.p.init_plugin(dict(downloaders=['qb'], onlyonce=True, **dict.fromkeys(keys, value)))
            for key in keys:
                self.assertIs(defaults[key], False)
                self.assertIs(self.p.get_default_config()[key], False)
                self.assertIs(getattr(self.p, '_' + key), expected)
                self.assertIs(self.p.update_config.call_args.args[0][key], expected)

    def test_pressure_priority_waiting_and_notifications(self):
        self.guard(910, rejected_total=0)
        start = self.clock.now
        self.assertEqual(self.state['freeze_reason'], 'ratio')
        for i, (reason, values) in enumerate([
                ('admission_rejected', dict(admission_rejected=True, frozen=True, rejected_total=1)),
                ('new_reject', dict(frozen=True, rejected_total=2)),
                ('collector_frozen', dict(frozen=True, rejected_total=2)),
                ('waiting_low_samples', dict(rejected_total=2))]):
            self.advance(1)
            self.guard(910 if i < 3 else 780, **values)
            self.assertEqual(self.p._spool_snapshot['reason'], reason)
        self.assertEqual(self.state['freeze_reason'], 'collector_frozen')
        self.p._send.assert_called_once()
        for _ in range(2):
            self.advance(1)
            self.guard(730, rejected_total=2)
        self.assertEqual(self.state['freeze_windows'], [[start, self.clock.now]])
        self.assertEqual(self.p._send.call_count, 2)
        self.assertTrue(all(call.args[0] == 'limit' for call in self.p._send.call_args_list))

    def test_bad_sample_save_failure_and_read_only(self):
        with patch.object(self.p, 'save_data', return_value=False):
            self.p._refresh_spool()
        self.p._send.assert_not_called()
        snapshot = deepcopy(self.p._spool_snapshot)
        self.assertEqual(snapshot['reason'], 'sample_unavailable')
        for key in ('used_bytes', 'max_bytes', 'ratio'):
            self.assertIsNone(snapshot[key])
        self.assertTrue(snapshot['error'])
        self.sample(870)
        with patch.object(self.p, 'save_data') as save:
            self.assertLess(self.p._refresh_spool(read_only=True), 0)
            save.assert_not_called()
        self.assertEqual(snapshot, self.p._spool_snapshot)
        self.p._refresh_spool()
        self.assertEqual(self.p._spool_snapshot['reason'], 'budget_exhausted')

    def test_threshold_logging_distinguishes_disabled_freeze_brake_budget(self):
        with patch.object(self.p, '_finish_moved_shells', return_value=0) as finish:
            for enabled, used, brake, expected in [
                    (False, None, False, '功能已禁用'), (True, None, False, '采样不可用'),
                    (True, 920, False, '92.0%'), (True, 840, False, '可准入额度不足'),
                    (True, 10, True, '刹车尚未解除')]:
                self.advance(1)
                self.p.data.clear()
                self.p._enable_download_threshold = enabled
                if used is not None:
                    self.sample(used, in_flight_completing=10 * GIB)
                if brake:
                    self.p.data['spool_speed_limit'] = {'qb': dict(active=True, gen=1)}
                self.p._manage_download_threshold(self.downloader, [], 'qb')
                self.assertIn(expected, self.log.info.call_args.args[0])
            self.assertEqual(finish.call_count, 5)

    def test_thaw_empty_three_rounds_no_double_spend_or_refill(self):
        self.guard()
        self.thaw()
        for left in (2, 1, 0):
            if left != 2:
                self.advance(1)
                self.guard(700)
            self.assertEqual(self.p._spool_thaw_slots, 2)
            self.p._spool_thaw_slots = 0
            self.guard(710)
            self.assertEqual(self.state.get('thaw_rounds_left', 0), left)
            self.assertEqual(self.state['thawing'], left > 0)
            self.assertEqual(self.p._spool_thaw_slots, 0)
        self.assertNotIn('thaw_rounds_left', self.state)
        self.advance(1)
        self.guard(700)
        self.assertIsNone(self.p._spool_thaw_slots)

    def test_thaw_quick_zero_budget_high_ratio_and_refreeze(self):
        self.guard()
        self.thaw()
        self.advance(1)
        self.p._quick_mode = True
        self.guard(700)
        self.advance(1)
        self.guard(700, in_flight_completing=300 * GIB)
        self.guard(780)
        self.assertEqual(self.state['thaw_rounds_left'], 2)
        self.guard()
        self.assertFalse(self.state['thawing'])
        self.assertNotIn('thaw_rounds_left', self.state)
        self.assertEqual(len(self.state['freeze_windows']), 2)

    def test_low_sample_reset_between_low_and_pressure_thresholds(self):
        self.guard()
        self.advance(15)
        self.guard(730)
        self.assertEqual(self.state['low_samples'], 1)
        self.advance(15)
        self.guard(780)
        self.assertEqual(self.state['low_samples'], 0)
        self.assertEqual(self.p._spool_snapshot['reason'], 'waiting_low_samples')
        self.advance(15)
        self.guard(740)
        self.assertEqual(self.state['low_samples'], 1)
        self.assertTrue(self.state['frozen'])
        self.advance(15)
        self.guard(730)
        self.assertFalse(self.state['frozen'])

    def test_pause_exception_does_not_skip_other_running_tasks(self):
        for key in ('first', 'second'):
            self.torrent(key, state='downloading')
        self.downloader.stop_torrents.side_effect = [TimeoutError(), True]
        self.guard()
        self.assertEqual(self.p.data['spool_paused']['qb'], ['second'])

    def test_legacy_thaw_handoff_preserves_threshold_owners(self):
        self.p._enable_download_threshold = self.p._fresh_fast_track = True
        tasks = [self.torrent(key, state='pausedDL') for key in ('hard', 'trial', 'guard', 'keep', 'dup', 'done')]
        tasks[3].tags = 'keep'
        tasks[-1].progress = 1
        owners = {t.hash: t.added_on for t in tasks}
        self.p.data.update(spool_paused={'qb': list(owners) + ['gone']}, threshold_paused=list(owners),
                           threshold_paused_owners={'qb': owners}, spool_backpressure_state={'qb': dict(thawing=True)},
                           file_upload_guard={'qb': {'guard': dict(guard_paused=True)}})
        for table, key in [('slow_hard_cooldown', 'hard'), ('slow_trial_state', 'trial')]:
            self.p.data[table] = {'qb': {key: dict(added_on=owners[key], until=self.clock.now + 60)}}
        self.p._library_dup_hashes.add('dup')
        self.guard(700)
        self.assertFalse(self.state['thawing'])
        self.assertFalse(self.p.data['spool_paused']['qb'])
        self.assertEqual(self.p.data['threshold_paused_owners']['qb'], owners)

    def test_window_cap_and_merged_elapsed(self):
        for _ in range(12):
            self.guard()
            self.thaw()
            self.advance(1)
        self.assertEqual(len(self.state['freeze_windows']), 10)
        self.p._freeze_windows = [[10, 20], [15, 40], [65, None]]
        self.assertEqual(self.p._non_frozen_elapsed(5, 80), 30)
        self.assertEqual(self.p._non_frozen_elapsed(70, 80), 0)

    def test_zombie_timeout_series_scope_and_reset(self):
        task = self.torrent()
        for source, expected in [('zero', [900, 1800]), ('zombie', [1800, 7200, 21600, 43200, 43200]),
                                 ('timeout', [900, 1800, 3600, 10800])]:
            for i, seconds in enumerate(expected, 1):
                self.p._record_miss(task.hash, 'SEARCH_TIMEOUT', source=source, added_on=task.added_on)
                entry = self.p.data['replacement_miss_scoped']['qb'][task.hash]
                self.assertEqual(entry['count'], i)
                self.assertEqual(entry['retry_after'] - entry['ts'], seconds)
                self.clock.sleep(seconds - 1)
                self.assertEqual(self.p._replacement_cooling_hashes([task]), {task.hash})
                self.assertFalse(self.p._replacement_cooling_hashes([task], include_timeout=False))
                entry['retry_after'] += 100000
                self.clock.sleep(1)
                if seconds in (10800, 43200):
                    self.assertFalse(self.p._replacement_cooling_hashes([task]))
        self.p._record_miss(task.hash, 'SEARCH_TIMEOUT', source='zombie', added_on=task.added_on)
        self.p._current_downloader = 'other'
        self.assertFalse(self.p._replacement_cooling_hashes([task]))
        self.p._current_downloader = 'qb'
        task.added_on += 1
        self.assertFalse(self.p._replacement_cooling_hashes([task]))


class BrakeTests(SpoolCase):
    def setUp(self):
        super().setUp()
        self.p._enable_spool_freeze_limit = True
        self.p._enable_disk_monitor = True
        self.limits = [512, 77]
        self.downloader.get_speed_limit.side_effect = lambda: tuple(self.limits)
        self.downloader.set_speed_limit.side_effect = self.set_limit

    def set_limit(self, download_limit, upload_limit):
        self.limits[:] = [download_limit, upload_limit]
        return True

    @property
    def entry(self):
        return self.p.data['spool_speed_limit']['qb']

    def release(self, **kwargs):
        return self.p._release_spool_speed_limit_for('qb', self.downloader, **kwargs)

    def test_restore_manual_and_preserve_upload(self):
        self.guard()
        self.assertEqual(self.limits, [1, 77])
        self.assertFalse(self.entry['uncertain'])
        self.limits[1] = 42
        self.thaw()
        self.assertEqual(self.limits, [512, 42])
        self.assertFalse(self.p._spool_brake_active)
        self.assertEqual(self.p.data['protected_manual_limit'], {'qb': 512})
        self.p._maybe_release_low_disk_limit(self.downloader, 'qb')
        self.assertEqual(self.limits, [512, 42])
        self.limits[0] = 2048
        self.p._maybe_release_low_disk_limit(self.downloader, 'qb')
        self.assertFalse(self.p.data['protected_manual_limit'])

    def test_manual_override_zero_two_or_other_until_next_epoch(self):
        for value in (0, 2, 100):
            self.guard()
            self.assertEqual(self.limits[0], 1)
            self.limits[0] = value
            self.guard()
            self.assertFalse(self.entry['active'])
            self.assertTrue(self.entry['manual_override'])
            self.guard()
            self.assertEqual(self.limits[0], value)
            self.thaw()
            self.advance(1)

    def test_invalid_limits_and_failed_preregistration(self):
        for limits in [(None, 0), (False, 1), (1, -1), (0, None), (0, math.inf), (0, '0')]:
            self.limits[:] = limits
            self.guard()
        self.limits[:] = [0, 77]
        save = self.p.save_data
        with patch.object(self.p, 'save_data', side_effect=lambda k, v: False if k == 'spool_speed_limit' else save(k, v)):
            self.guard()
        self.downloader.set_speed_limit.assert_not_called()
        self.assertNotIn('spool_speed_limit', self.p.data)

    def test_failed_apply_rolls_back_or_keeps_unknown_and_io(self):
        self.p.data['io_limit'] = {'qb': 512}
        self.downloader.set_speed_limit.side_effect = OSError()
        self.guard()
        self.assertNotIn('qb', self.p.data['spool_speed_limit'])
        self.assertEqual(self.p.data['io_limit']['qb'], 512)
        self.downloader.get_speed_limit.side_effect = [(512, 77), OSError()]
        self.guard()
        self.assertTrue(self.entry['uncertain'])
        self.assertEqual(self.entry['previous_limit_kbps'], 0)
        self.assertEqual(self.entry['previous_io_limit'], 512)
        self.assertEqual(self.p.data['io_limit']['qb'], 512)
        self.downloader.get_speed_limit.side_effect = lambda: (1, 77)
        self.guard()
        self.assertFalse(self.entry['uncertain'])
        self.assertFalse(self.p.data['io_limit'])

    def test_failed_rpc_but_readback_confirms_both_directions(self):
        self.downloader.set_speed_limit.side_effect = lambda **kw: self.set_limit(**kw) and False
        self.guard()
        self.assertFalse(self.entry['uncertain'])
        self.assertTrue(self.release())
        self.assertEqual(self.limits, [512, 77])

    def test_stuck_brake_closes_all_gates_and_retries(self):
        self.guard()
        self.downloader.set_speed_limit.side_effect = OSError()
        self.thaw()
        self.assertFalse(self.p._spool_frozen)
        self.assertTrue(self.entry['active'])
        self.assertTrue(self.p._spool_blocked())
        self.assertFalse(self.p._set_force_start(self.downloader, ['h'], True))
        self.assertFalse(self.p._set_download_speed_limit(self.downloader, 0))
        self.downloader.get_speed_limit.reset_mock()
        self.p._maybe_release_low_disk_limit(self.downloader, 'qb')
        self.assertFalse(self.p._monitor_disk_and_io(self.downloader, 'qb'))
        self.downloader.get_speed_limit.assert_not_called()
        self.downloader.get_speed_limit.side_effect = OSError()
        self.assertFalse(self.release())
        self.downloader.get_speed_limit.side_effect = lambda: tuple(self.limits)
        self.downloader.set_speed_limit.side_effect = self.set_limit
        self.assertTrue(self.release())
        self.assertFalse(self.p._spool_blocked())

    def test_low_disk_owner_and_io_restored_as_unlimited(self):
        self.limits[0] = 12000
        self.p.data['io_limit'] = {'qb': 12000}
        self.guard()
        self.thaw()
        self.assertEqual(self.limits, [0, 77])
        self.p._get_free_space_gb.return_value = 1
        self.assertTrue(self.p._check_downloader_low_disk(self.downloader, 'qb'))
        self.assertEqual(self.p.data['low_disk_limit'], {'qb': 1024})
        self.guard()
        self.assertTrue(self.entry['previous_was_low_disk'])
        self.p._get_free_space_gb.return_value = 200
        self.thaw()
        self.p._maybe_release_low_disk_limit(self.downloader, 'qb')
        self.assertFalse(self.p.data['low_disk_limit'])
        self.assertEqual(self.limits[0], 0)

    def test_release_uses_independent_free_space_and_keeps_stricter_limit(self):
        self.guard()
        self.p._get_free_space_gb.return_value = 2
        self.assertTrue(self.release())
        self.assertEqual(self.p.data['low_disk_limit']['qb'], 512)
        self.assertNotIn('protected_manual_limit', self.p.data)
        self.limits[0] = 0
        self.guard()
        self.assertTrue(self.release())
        self.assertEqual(self.limits, [1024, 77])

    def test_disable_removed_downloader_and_hot_reload(self):
        self.guard()
        generation = self.entry['gen']
        config = dict(enabled=True, enable_spool_guard=True, enable_spool_freeze_limit=True, downloaders=['qb'])
        self.p.init_plugin(config)
        self.assertEqual(self.entry['gen'], generation)
        self.assertEqual(self.limits[0], 1)
        self.p.init_plugin(dict(config, downloaders=[]))
        self.assertEqual(self.limits[0], 512)
        self.helper.get_services.assert_called_with(name_filters=['qb'])

    def test_generation_pending_and_stale_epoch(self):
        self.p._change_brake_authorization(True, {'qb'})
        self.p._run_lifecycle_epoch = self.p._lifecycle_epoch
        self.guard()
        old_gen = self.entry['gen']
        with patch.object(self.p, '_acquire_optimization_lock_bounded', return_value=nullcontext(False)), \
                patch.object(self.p, '_schedule_brake_release') as retry:
            self.p.stop_service()
            retry.assert_called_once()
        self.assertEqual(self.entry['pending_release_gen'], old_gen)
        self.assertTrue(self.p._release_pending_brakes())
        self.p._change_brake_authorization(True, {'qb'})
        self.guard()
        self.assertEqual(self.limits[0], 512)
        self.p._run_lifecycle_epoch = self.p._lifecycle_epoch
        self.guard()
        self.assertGreater(self.entry['gen'], old_gen)
        self.assertNotIn('pending_release_gen', self.entry)
        self.assertFalse(self.release(expected_gen=old_gen))
        self.assertEqual(self.limits[0], 1)

    def test_finally_drains_pending_before_unlock_even_after_exception(self):
        self.p._change_brake_authorization(True, {'qb'})

        def run():
            self.guard()
            self.p._change_brake_authorization(False, set())
            raise RuntimeError('round interrupted')

        with patch.object(self.p, '_run_optimization', side_effect=run), self.assertRaises(RuntimeError):
            self.p._optimize_torrents_locked()
        self.assertEqual(self.limits[0], 512)
        self.assertIsNone(self.p._run_lifecycle_epoch)

    def test_external_change_on_release(self):
        self.guard()
        self.limits[0] = 2
        self.downloader.set_speed_limit.reset_mock()
        self.assertTrue(self.release())
        self.downloader.set_speed_limit.assert_not_called()
        self.assertNotIn('qb', self.p.data['spool_speed_limit'])

    def test_retry_worker_deduplicated_and_lock_bounded(self):
        with patch.object(self.p, '_optimization_lock', side_effect=lambda: nullcontext(False)):
            start = self.clock.now
            with self.p._acquire_optimization_lock_bounded(5) as acquired:
                self.assertFalse(acquired)
            self.assertEqual(self.clock.now - start, 5)
        with patch.object(self.module.threading, 'Thread') as thread:
            self.p._schedule_brake_release()
            self.p._schedule_brake_release()
            thread.return_value.start.assert_called_once()
            self.assertTrue(thread.call_args.kwargs['daemon'])


class FrozenIsolationTests(SpoolCase):
    def setUp(self):
        super().setUp()
        self.p._enable_zombie_partial_clean = self.p._fresh_fast_track = True
        self.p._enable_zero_seed_clean = self.p._enable_timeout_clean = True
        self.task = self.torrent(state='stalledDL', time_active=8000, num_seeds=0, num_complete=0, progress=.1)

    def test_brake_blocks_cleanup_sources_quick_and_memory_only_commit(self):
        self.p.data['spool_speed_limit'] = {'qb': dict(active=True, uncertain=True, gen=2)}
        for name in ('zombie_zero_sources', 'zombie_stall_state'):
            self.p.data[name] = {'qb': dict(old={'observations': 4}), 'other': dict(x=1)}
        self.p._update_zombie_stall_state(self.downloader, [self.task])
        for name in ('zombie_zero_sources', 'zombie_stall_state'):
            self.assertEqual(self.p.data[name], {'qb': {}, 'other': {'x': 1}})
        for method in (self.p._clean_zero_seed_torrents, self.p._clean_timeout_torrents):
            self.assertEqual(method(self.downloader, [self.task], 'qb'), (0, []))
            self.assertFalse(method(self.downloader, [self.task], 'qb', collect=True))
        self.assertNotIn('recent_dead', self.p.data)
        self.p._track_slow_trial_resume(self.task)
        self.sample(50)
        self.p._quick_sample_trials(math.inf)
        self.qbc.torrents_info.assert_not_called()
        with patch.object(self.p, 'get_data', side_effect=AssertionError):
            self.assertFalse(self.p._zombie_drop_still_safe_memory(self.task, {'invalid': True}))

    def test_unknown_or_nonzero_global_limit_blocks_source_and_trial_sampling(self):
        self.p._enable_spool_guard = False
        self.p._track_slow_trial_resume(self.task)
        for speed in (None, False, 1, 4096, math.nan, '0'):
            self.downloader.get_speed_limit.return_value = speed, 0
            self.p._observe_zombie_sources([self.task])
            self.p._quick_sample_trials(math.inf)
        self.qbc.torrents_info.assert_not_called()
        self.assertNotIn('zombie_zero_sources', self.p.data)
        self.downloader.get_speed_limit.return_value = (0, 33)
        self.p._observe_zombie_sources([self.task])
        self.assertEqual(self.p.data['zombie_zero_sources']['qb']['old']['samples'], 1)

    def test_failed_pause_discards_only_open_trials(self):
        self.p._track_slow_trial_resume(self.task)
        trial = self.p._schedule_entries('slow_trial_state')['old']
        trial.update(until=123, zero_fail_streak=1, paused_at=100)
        self.downloader.stop_torrents.return_value = False
        self.guard()
        self.assertFalse(set(trial) & set(self.p.SLOW_TRIAL_OPEN_KEYS))
        self.assertEqual((trial['until'], trial['zero_fail_streak'], trial['paused_at']), (123, 1, 100))
        self.assertEqual(self.p.data['spool_paused']['qb'], [])

    def test_open_trial_without_hard_baseline_still_cleared(self):
        self.p._track_slow_trial_resume(self.task)
        self.p._spool_brake_active = True
        self.p._track_threshold_pause(self.task, self.clock.now)
        trial = self.p._schedule_entries('slow_trial_state')['old']
        self.assertFalse(set(trial) & set(self.p.SLOW_TRIAL_OPEN_KEYS))
        self.assertNotIn('until', trial)

    def test_pending_pause_straddling_freeze_never_counts_failure(self):
        self.p._track_threshold_resume(self.task)
        self.p._track_slow_trial_resume(self.task)
        start = self.clock.now
        self.p._freeze_windows = [[start + 1, start + 3]]
        self.clock.sleep(15)
        self.task.state = 'stoppedDL'
        self.p._schedule_entries('threshold_pause_pending')['old'] = dict(
            added_on=self.task.added_on, ts=self.clock.now, trial_failed=True)
        with patch.object(self.p, '_slow_trial_failure_eligible', side_effect=AssertionError):
            self.p._recheck_threshold_pause_pending([self.task])
        for key in ('slow_trial_state', 'slow_hard_cooldown'):
            entry = self.p._schedule_entries(key)['old']
            self.assertNotIn('resumed_at', entry)
            self.assertNotIn('until', entry)
            self.assertFalse(entry.get('streak'))

    def test_stalled_snapshot_does_not_span_freeze(self):
        self.p._sample_stalled(self.task, True, {}, {}, self.clock.now)
        prior = self.clock.now
        self.p._freeze_windows = [[prior + 1, prior + 9]]
        self.clock.sleep(30)
        self.p._sample_stalled(self.task, True, {}, {}, self.clock.now)
        row = self.p._schedule_entries('slow_backlog_state')['old']
        self.assertEqual(row['stalled_since'], self.clock.now)
        self.assertEqual(row['stalled_samples'], 1)


class SchedulerTests(TrialCase):
    def test_wait_credit_scoped_and_legacy_exclude_frozen_time(self):
        first, second = self.old('a', ema=.2), self.old('b', ema=.2)
        self.owned(first, second)
        now = self.clock.now
        self.p.data['spool_backpressure_state'] = {'qb': dict(freeze_windows=[[now - 5000, now - 1400]])}
        self.p.data['wait_credit'] = {'a': dict(credit=0, ts=now - 7200)}
        self.p.data['wait_credit_meta'] = {'qb': {'b': dict(added_on=second.added_on, credit=1, ts=now - 7200)}}
        self.budget(1)
        self.schedule()
        for key, credit in [('a', 1), ('b', 2)]:
            self.assertEqual(self.p.data['wait_credit'][key]['credit'], credit)
            self.assertEqual(self.p.data['wait_credit_meta']['qb'][key]['credit'], credit)

    def test_unknown_global_limit_skips_slow_sampling(self):
        task = self.old(state='downloading')
        self.downloader.get_speed_limit.side_effect = OSError()
        with patch.object(self.p, '_sample_stalled', wraps=self.p._sample_stalled) as stalled:
            self.schedule()
            self.assertFalse(stalled.call_args.args[1])
        self.assertNotIn(task.hash, self.p._schedule_entries('fresh_slow_state'))


class ContentCase(OptimizerCase):
    def setUp(self):
        super().setUp()
        self.p = self.plugin
        self.p._enable_library_dup_guard = True
        self.library = self.root / 'library'
        self.library.mkdir()
        (self.library / '分类').mkdir()  # 根目录是空的表示挂载断开
        self.p.DISKLESS_TARGET_ROOTS = (str(self.library),)
        self.records = {}
        self.downloads.get_by_hashes.side_effect = lambda hashes: {k: self.records.get(k) for k in hashes}
        self.downloads.get_by_hash.side_effect = self.records.get

    def auto(self, key='a', name='Knot.2021.2160p', *, username='RSS订阅', kind='movie', tmdb=42,
             state='stoppedDL', **fields):
        task = self.torrent(key, name, state=state, **fields)
        self.records[key] = Obj(download_hash=key, username=username, type=kind, tmdbid=tmdb, date=task.added_on)
        return task

    def library_file(self, name='Knot.2021.4K.mkv', **fields):
        path = self.library / name
        path.touch()
        row = self.row(name, **(dict(dest=str(path), type='movie', tmdbid=42, download_hash='other') | fields))
        self.rows.append(row)
        return row

    def prepare(self, **kwargs):
        self.p._ownership_torrents = list(self.torrents.values())
        self.p._prepare_content_dup_guard(self.downloader, self.p._ownership_torrents, **kwargs)
        return self.p._library_dup_hashes


class VersionTests(ContentCase):
    def test_exact_whitelist_history_hash_age_and_protection(self):
        self.library_file()
        for username in ('RSS订阅', '热门订阅', '猫眼订阅', 'rss订阅', 'RSS', '人工', 'RSS订阅 '):
            self.auto(username, username=username)
        self.auto('keep', tags='keep')
        self.auto('protected')
        self.p._protected_hashes.add('protected')
        self.auto('pending')
        self.p.data['partfile_pending'] = {'pending': dict(downloader='qb')}
        self.auto('wrong')
        self.records['wrong'].download_hash = 'other'
        self.auto('late')
        self.records['late'].date -= 86401
        self.auto('edge')
        self.records['edge'].date -= 86400
        self.torrent('none', name='Knot.2021.4K')
        self.assertEqual(self.prepare(), {'RSS订阅', '热门订阅', '猫眼订阅', 'edge'})

    def test_effect_resolution_part_and_media_type(self):
        self.auto()
        version = self.p._content_version_keys
        row = self.records['a']
        for marker, effect in [('DVD', 'SDR'), ('DVDRip', 'SDR'), ('DV.HDR10+', 'DV'), ('DoVi', 'DV'),
                               ('Dolby Vision', 'DV'), ('HDR10+', 'HDR'), ('HDR10Plus', 'HDR'), ('HLG', 'HDR'),
                               ('EDR', 'HDR'), ('HDR', 'HDR'), ('HDR10', 'HDR'), ('', 'SDR')]:
            with self.subTest(marker=marker):
                self.assertEqual(version(row, 'Knot.4K.' + marker), {('movie', 42, '2160p', effect, '')})
        self.assertFalse(version(row, 'Knot.DV'))
        self.assertFalse(version(row, 'Knot.1080p.4K'))
        self.assertEqual(version(row, 'Knot.4k.Part01'), version(row, 'Knot.2160p.CD1'))
        self.assertNotEqual(version(row, 'Knot.4k.Part01'), version(row, 'Knot.4k.Part2'))
        row.type = '电视剧'
        self.assertEqual(version(row, 'Knot.S00E01.4K'), {('tv', 42, '2160p', 'SDR', '', 0, 1)})

    def test_episode_ranges_and_contradictions(self):
        self.auto(kind='tv')
        row = self.records['a']
        version = self.p._content_version_keys
        for name in ('S01E01-S02E03', 'S01.Complete', 'S01E07-E01', 'S01E01-201', 'S01E00'):
            self.assertFalse(version(row, name + '.4k'), name)
        row.seasons, row.episodes = 'S00', 'E01-E03'
        self.assertEqual(len(version(row, 'Knot.S00E01-E03.4K')), 3)
        self.assertFalse(version(row, 'Knot.S00E02.4K'))
        self.assertFalse(version(row, 'Knot.S01E01.4K'))
        with patch.object(self.module, 'MetaInfo', return_value=Obj(begin_season=0, begin_episode=1)):
            self.assertFalse(version(row, 'Knot.S00E01-E03-S02E06.4K'))
        row.episodes = 'E01-E200'
        self.assertEqual(len(version(row, 'Knot.S00.4K')), 200)
        for malformed in ('', 'E07-E02', 'E1-E201', 'E01-XX', 'E01-'):
            row.episodes = malformed
            self.assertFalse(version(row, 'Knot.S00.4K'))
        row.seasons, row.episodes = '', ''
        self.assertEqual(version(row, 'Knot.S01E05.4K'), {('tv', 42, '2160p', 'SDR', '', 1, 5)})
        row.seasons, row.episodes = 'S01', 'E01'
        self.assertFalse(version(row, 'Knot.S01.Complete.4K'))

    def test_transfer_target_prefers_dest_version_over_conflicting_src(self):
        self.auto(name='Knot.2021.2160p.HDR.mkv')
        row = self.library_file('Knot.2021.2160p.mkv')
        row.src = '/downloads/Knot.2021.2160p.HDR.mkv'
        # dest 为 SDR，不应因 src 含 HDR 而误拦真正的 HDR 升级版；但应拦截同为 SDR 的版本。
        self.assertFalse(self.prepare())
        self.auto('sdr', name='Knot.2021.2160p.mkv')
        self.assertEqual(self.prepare(), {'sdr'})

    def test_download_history_timeout_does_not_poison_session_cache(self):
        task = self.auto()
        self.library_file()
        with patch.object(self.p, '_bounded_rpc', return_value=None):
            self.p._cache_mp_sources([task], deadline=self.clock.monotonic() + 5)
        self.assertNotIn('a', self.p._content_history_sessions)
        self.assertEqual(self.prepare(), {'a'})

    def test_standard_tv_and_transfer_history_avoid_expensive_metainfo(self):
        self.auto('ep', name='Knot.S01E05.2160p.HDR.mkv', kind='tv')
        self.auto('pack', name='Knot.S01.2160p.WEB-DL.mkv', kind='tv')
        self.records['ep'].seasons, self.records['ep'].episodes = 'S01', 'E05'
        self.records['pack'].seasons, self.records['pack'].episodes = 'S01', ''
        self.library_file('Knot (2024) - S01E05 - 2160p - HDR.mp4', type='tv', seasons='S01', episodes='E05')
        with patch.object(self.module, 'MetaInfo', side_effect=AssertionError('unexpected MetaInfo call')):
            self.assertEqual(self.prepare(), {'ep'})

    def test_all_episodes_require_external_live_evidence(self):
        self.auto(name='Knot.S00E01-E02.4k', kind='tv')
        self.library_file('Knot.S00E01.2160p.mkv', type='tv')
        self.assertFalse(self.prepare())
        row = self.library_file('Knot.S00E02.2160p.mkv', type='tv', download_hash='a')
        self.assertFalse(self.prepare())
        row.download_hash = 'foreign'
        self.assertEqual(self.prepare(), {'a'})
        Path(row.dest).unlink()
        self.advance(self.p.DEST_EXISTS_POSITIVE_TTL + 1)
        self.assertFalse(self.prepare())
        self.assertFalse(self.p.data['library_dup_state']['qb'])

    def test_newest_failure_conflicting_identity_directory_missing_mount_and_broken_link(self):
        self.auto()
        row = self.library_file()
        latest = copy(row)
        latest.id = 2
        latest.status = False
        self.rows.append(latest)
        self.assertEqual(self.prepare(), {'a'})
        latest.tmdbid = 99
        self.assertFalse(self.prepare())
        latest.status = True
        self.assertFalse(self.prepare())
        self.rows.pop()
        path = Path(row.dest)
        path.unlink()
        path.mkdir()
        self.advance(self.p.DEST_EXISTS_POSITIVE_TTL + 1)
        self.assertFalse(self.prepare())
        path.rmdir()
        path.symlink_to(self.library / 'missing')
        self.assertFalse(self.prepare())
        self.p.DISKLESS_TARGET_ROOTS = ('/missing',)
        with patch.object(self.module.os.path, 'isfile') as stat:
            self.assertFalse(self.prepare())
            stat.assert_not_called()

    def test_batch_cost_chunked_and_only_matching_dest_stat(self):
        for i in range(365):
            self.auto(str(i), tmdb=1 + i % 205)
        self.library_file(tmdbid=1)
        self.library_file('Knot.2021.720p.mkv', tmdbid=2)
        with patch.object(self.p, '_pending_hashes', wraps=self.p._pending_hashes) as pending, \
                patch.object(self.module.os.path, 'isfile', return_value=True) as stat:
            tasks = list(self.torrents.values())
            self.p._cache_mp_sources(tasks)
            self.assertEqual(self.prepare(deadline=self.clock.now + 8), {'0', '205'})
            self.downloads.get_by_hashes.assert_called_once()
            pending.assert_called_once()
            self.assertEqual(self.query.all.call_count, 3)
            transfer = self.modules['app.db.models.transferhistory'].TransferHistory
            self.assertEqual(transfer.dest.in_.call_count, 3)
            stat.assert_called_once()


class LibraryTests(ContentCase):
    def test_release_only_guard_owned_pause_after_library_disappears(self):
        active = self.auto('active', state='downloading', progress=.5)
        self.auto('manual_pause', state='pausedDL', progress=.5)
        row = self.library_file()
        self.prepare()
        self.assertNotIn('threshold_paused', self.p.data)
        active.state = 'stoppedDL'
        self.advance(self.p.DEST_EXISTS_POSITIVE_TTL + 1)
        Path(row.dest).unlink()
        self.assertFalse(self.prepare())
        self.assertEqual(self.p.data['threshold_paused'], ['active'])
        self.assertEqual(self.p.data['threshold_paused_owners']['qb'], {'active': active.added_on})
        self.assertFalse(self.p.data['library_dup_paused']['qb'])

    def test_quick_refill_reuses_guard_and_deadline(self):
        self.auto(tags='MoviePilot', size=GIB, files=[self.file('Knot.mkv', size=GIB)])
        self.library_file()
        self.p._enabled = self.p._enable_spool_guard = self.p._enable_download_threshold = True
        self.qbc.app_preferences.return_value = {'add_stopped_enabled': True}
        self.sample(100)
        self.p.data['backlog_drain_state'] = {'qb': True}
        deadline = self.clock.now + 8
        with patch.object(self.p, '_prepare_content_dup_guard', wraps=self.p._prepare_content_dup_guard) as prepare:
            self.assertEqual(self.p.quick_refill(), 0)
            self.assertEqual(prepare.call_args.kwargs['deadline'], deadline)
        self.assertEqual(self.p._library_dup_hashes, {'a'})
        self.downloader.start_torrents.assert_not_called()

    def test_stat_timeout_or_exception_fails_open(self):
        self.auto()
        self.library_file()
        original = self.p._bounded_rpc

        def unavailable(fn, end, *args, **kwargs):
            if fn is self.module.os.path.isfile:
                return None
            return original(fn, end, *args, **kwargs)

        with patch.object(self.p, '_bounded_rpc', side_effect=unavailable):
            self.assertFalse(self.prepare())
        with patch.object(self.module.os.path, 'isfile', side_effect=OSError()):
            self.assertFalse(self.prepare())

    def test_all_active_states_stop_without_threshold_or_failure(self):
        self.library_file()
        states = ('downloading', 'stalledDL', 'queuedDL', 'forcedDL', 'metaDL', 'forcedMetaDL',
                  'checkingDL', 'checkingResumeData', 'allocating')
        for state in states:
            task = self.auto(state, state=state, progress=.3)
            self.p._track_slow_trial_resume(task)
        self.p.data['spool_paused'] = {'qb': list(states)}
        self.assertEqual(self.prepare(), set(states))
        self.assertEqual(self.downloader.stop_torrents.call_count, len(states))
        self.assertFalse(self.p.data['spool_paused']['qb'])
        for key in ('threshold_paused', 'threshold_paused_owners', 'wait_credit', 'slow_hard_cooldown'):
            self.assertNotIn(key, self.p.data)
        for row in self.p.data['slow_trial_state']['qb'].values():
            self.assertFalse(set(row) & set(self.p.SLOW_TRIAL_OPEN_KEYS))
        with patch.object(self.p, '_try_start', side_effect=AssertionError):
            for task in self.torrents.values():
                self.assertFalse(self.p._start_guarded(self.downloader, task))
                self.assertEqual(self.p._last_start_reason, 'library_dup')
        self.qbc.torrents_delete.assert_not_called()

    def test_session_sig_readded_or_file_changed_refetches_and_rechecks(self):
        task = self.auto()
        self.library_file()
        self.assertEqual(self.prepare(), {'a'})
        self.records['a'].username = '人'
        task.added_on += 1
        self.assertFalse(self.prepare(incremental=True))
        self.records['a'].username = 'RSS订阅'
        self.p._get_torrent_files(self.downloader, 'a')
        self.assertFalse(self.p._start_guarded(self.downloader, task))
        self.assertEqual(self.p._last_start_reason, 'library_dup')
        self.p._files_cache['a'][1][0].name = 'new.mkv'
        self.assertEqual(self.prepare(incremental=True), {'a'})
        task.name = 'Knot.2021.1080p'
        self.assertFalse(self.prepare(incremental=True))
        task.save_path += '/new'
        self.assertFalse(self.prepare(incremental=True))
        self.assertEqual(self.downloads.get_by_hashes.call_count, 6)

    def test_default_never_deletes_and_departures_pruned(self):
        self.auto()
        self.library_file()
        self.prepare()
        self.advance(7200)
        self.prepare()
        self.qbc.torrents_delete.assert_not_called()
        self.torrents.clear()
        self.prepare()
        self.assertFalse(self.p.data['library_dup_state']['qb'])

    def test_delete_only_after_grace_zero_payload_and_same_session(self):
        task = self.auto()
        self.library_file()
        self.p._enable_library_dup_auto_delete = True
        self.prepare()
        self.advance(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS - 1)
        self.prepare()
        self.qbc.torrents_delete.assert_not_called()
        task.added_on += 1
        self.advance(1)
        self.prepare()
        self.qbc.torrents_delete.assert_not_called()
        self.advance(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS)
        self.prepare()
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='a')
        self.assertFalse(self.p.data['library_dup_state']['qb'])

    def test_any_progress_payload_or_missing_files_prevents_deletion(self):
        self.library_file()
        self.p._enable_library_dup_auto_delete = True
        self.auto('started', progress=.00001)
        self.auto('local', files=[self.file('local.mkv')])
        (self.root / 'local.mkv.!qB').touch()
        self.auto('missing', files=[])
        self.auto('partial', files=[self.file('partial.mkv', progress=.1)])
        self.auto('error', state='error')
        self.prepare()
        self.advance(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS)
        self.prepare()
        self.qbc.torrents_delete.assert_not_called()

    def test_final_destination_or_source_or_session_changes_abort(self):
        task = self.auto()
        self.library_file()
        self.p._enable_library_dup_auto_delete = True
        self.prepare()
        self.advance(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS)
        with patch.object(self.module.os.path, 'isfile', side_effect=[True, False]):
            self.prepare()
        self.assertIn('a', self.torrents)
        self.downloads.get_by_hash.side_effect = lambda key: Obj(download_hash=key, username='人')
        self.prepare()
        self.downloads.get_by_hash.side_effect = self.records.get
        live = copy(task)
        live.progress = .01
        self.qbc.torrents_info.side_effect = lambda **kw: [live]
        self.prepare()
        self.qbc.torrents_delete.assert_not_called()

    def test_old_cleanup_paths_cannot_consume_library_hit_or_use_it_as_keeper(self):
        task = self.auto(state='error')
        self.library_file()
        self.prepare()
        peer = self.auto('peer', username='手动')
        with patch.object(self.p, '_delete_torrent', side_effect=AssertionError), \
                patch.object(self.p, '_upload_blocked', side_effect=AssertionError), \
                patch.object(self.p, '_dedupe_same_files', side_effect=AssertionError):
            self.p._clean_already_in_library_new_torrents(self.downloader, [task])
            self.p._sync_moved_files(self.downloader, [task])
            self.p._dedupe_torrents(self.downloader, [task, peer])
            self.p._handle_error_torrents(self.downloader, [task], 'qb')
            self.p._clean_moved_torrents(self.downloader, [task], 'qb')
            with patch.object(self.p, '_run_replacement_queues') as queues:
                self.p._scan_replacements(self.downloader, [task], 'qb')
                self.assertFalse(queues.call_args.args[1])

    def test_main_precedes_upload_guard_and_incremental_precedes_threshold(self):
        self.auto(state='downloading')
        self.auto('manual', username='human', state='downloading')
        self.library_file()
        calls = []
        original = self.p._prepare_content_dup_guard

        def prepare(*args, **kw):
            original(*args, **kw)
            calls.append(('refresh' if kw.get('incremental') else 'prepare', set(self.p._library_dup_hashes)))

        with patch.object(self.p, '_prepare_content_dup_guard', side_effect=prepare), \
                patch.object(self.p, '_recheck_upload_guard_paused', side_effect=lambda *_: calls.append('upload')), \
                patch.object(self.p, '_manage_download_threshold', side_effect=lambda *_: calls.append('threshold')):
            self.p._optimize_torrents_locked()
        self.assertEqual(calls, [('prepare', {'a'}), 'upload', ('refresh', {'a'}), 'threshold'])


class SiblingTests(ContentCase):
    def test_overlap_any_episode_does_not_stop_active_siblings(self):
        self.auto('b', name='Knot.S02E01-E03.4K', kind='tv', state='allocating')
        self.auto('c', name='Knot.S02E02.4K', kind='tv', state='checkingDL')
        task = self.auto('a', name='Knot.S02E03-E05.4K', kind='tv')
        self.prepare()
        self.downloader.stop_torrents.assert_not_called()
        self.assertFalse(self.p._start_guarded(self.downloader, task))
        self.assertEqual(self.p._last_start_reason, 'sibling_dup')

    def test_planning_is_local_then_failed_start_rolls_back_and_success_publishes(self):
        a, b = self.auto(), self.auto('b')
        self.prepare()
        planned = set()
        self.p._plan_group([('a', 10, 9), ('b', 10, 8)], 20, planned, {'a', 'b'}, 2,
                           {'a': ['/a'], 'b': ['/b']}, None)
        self.assertEqual(planned, {'a'})
        self.assertFalse(self.p._active_content_keys)
        with patch.object(self.p, '_try_start', side_effect=[False, True]) as start:
            self.assertFalse(self.p._start_guarded(self.downloader, a))
            self.assertFalse(self.p._active_content_keys)
            self.assertTrue(self.p._start_guarded(self.downloader, b))
            self.assertFalse(self.p._start_guarded(self.downloader, a))
            self.assertEqual(self.p._last_start_reason, 'sibling_dup')
            self.assertEqual(start.call_count, 2)
        self.assertEqual(len(self.p.data['content_dup_active_keys']['qb']['keys']), 1)

    def test_uncertain_start_keeps_preclaimed_keys(self):
        task = self.auto()
        self.prepare()

        def uncertain(*args, **kw):
            self.assertEqual(self.p._active_content_keys, self.p._content_keys['a'])
            self.p._uncertain_start = True
            return False

        with patch.object(self.p, '_try_start', side_effect=uncertain):
            self.assertFalse(self.p._start_guarded(self.downloader, task))
        self.assertEqual(self.p._active_content_keys, self.p._content_keys['a'])
        self.assertTrue(self.p.data['content_dup_active_keys']['qb']['keys'])

    def test_live_cross_probe_ttl_and_unknown_human_exception(self):
        task = self.auto()
        human = self.auto('manual', username='人')
        remote = self.auto('remote', state='forcedMetaDL')
        del self.torrents['remote']
        self.p._downloaders = ['qb', 'other']
        peer = Mock()
        peer.get_torrents.return_value = [remote], None
        with patch.object(self.p, '_resolve_qb_downloader_by_name', return_value=peer) as resolve:
            self.prepare()
            self.assertFalse(self.p._start_guarded(self.downloader, task))
            self.assertEqual(self.p._last_start_reason, 'sibling_dup')
            self.clock.sleep(600)
            self.prepare()
            resolve.assert_called_once_with('other')
            self.clock.sleep(1)
            peer.get_torrents.side_effect = TimeoutError()
            self.prepare()
            self.assertTrue(self.p._cross_downloader_unknown)
            with patch.object(self.p, '_try_start', return_value=True):
                self.assertFalse(self.p._start_guarded(self.downloader, task))
                self.assertEqual(self.p._last_start_reason, 'cross_downloader_unknown')
                self.assertTrue(self.p._start_guarded(self.downloader, human))
            peer.get_torrents.side_effect = None
            peer.get_torrents.return_value = [], None
            self.prepare()
            self.assertFalse(self.p._cross_downloader_unknown)
            self.assertFalse(self.p._active_content_keys)

    def test_single_downloader_ignores_unconfigured_snapshot_and_expired_deadline(self):
        task = self.auto()
        self.p.data['content_dup_active_keys'] = {'other': dict(ts=self.clock.now, keys=[['movie', 42, '2160p', 'SDR', '']])}
        with patch.object(self.p, '_resolve_qb_downloader_by_name', side_effect=AssertionError):
            self.prepare()
        self.assertFalse(self.p._cross_downloader_unknown)
        self.assertFalse(self.p._active_content_keys)
        self.assertFalse(self.p._start_guarded(self.downloader, task, deadline=self.clock.now))
        self.assertEqual(self.p._last_start_reason, 'deadline')

