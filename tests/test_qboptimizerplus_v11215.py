import json
import math
import time
from collections import Counter
from copy import copy
from unittest.mock import Mock, patch

from test_qboptimizerplus_v1121 import GIB, MediaType, Meta, Obj, OptimizerCase
from test_qboptimizerplus_v1127 import SchedulingReplay

MIB = 1024 ** 2


class SunkDiskRecoveryTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.plugin._enabled = True
        self.metrics()

    def sunk_task(self, key, total_gib, progress, *, state='pausedDL', **fields):
        total = int(total_gib * GIB)
        completed = int(total * progress)
        remaining = total - completed
        (self.root / (key + '.mkv.!qB')).touch()
        t = self.new(
            key,
            state=state,
            size=total,
            progress=progress,
            completed=completed,
            downloaded=completed,
            amount_left=remaining,
            files=[self.file(key + '.mkv', size=total, progress=progress)],
            **fields,
        )
        return t

    def test_sunk_bytes_and_paused_remaining_bytes_helpers(self):
        p = self.plugin
        t_zero = self.sized('z0', 10, state='pausedDL', progress=0.0, completed=0, downloaded=2 * GIB)
        self.assertEqual(p._sunk_bytes(t_zero), 0)
        t_done = self.sized('z1', 10, state='pausedUP', progress=1.0, completed=10 * GIB)
        self.assertEqual(p._sunk_bytes(t_done), 0)

        t_explicit_zero = self.sized('ez', 10, state='pausedDL', progress=0.5, completed=0, downloaded=5 * GIB)
        self.assertEqual(p._sunk_bytes(t_explicit_zero), 0)

        t_synthetic = Obj(hash='syn', progress=0.5, size=10 * GIB, downloaded=4 * GIB, state='pausedDL', added_on=1000)
        self.assertEqual(p._sunk_bytes(t_synthetic), 4 * GIB)

        t_cap = self.sized('cap', 10, state='pausedDL', progress=0.8, completed=12 * GIB)
        self.assertEqual(p._sunk_bytes(t_cap), 10 * GIB)

        t_left = Obj(hash='r1', size=10 * GIB, completed=4 * GIB, amount_left=5 * GIB, progress=0.5)
        self.assertEqual(p._paused_remaining_bytes(t_left), 5 * GIB)
        t_comp = Obj(hash='r2', size=10 * GIB, completed=4 * GIB, amount_left=0, progress=0.4)
        self.assertEqual(p._paused_remaining_bytes(t_comp), 6 * GIB)
        t_prog = Obj(hash='r3', size=10 * GIB, progress=0.7)
        self.assertEqual(p._paused_remaining_bytes(t_prog), int(10 * GIB * 0.3))
        t_fallback = Obj(hash='r4', size=0, progress=0.0)
        self.assertEqual(p._paused_remaining_bytes(t_fallback), p._candidate_size(t_fallback))

    def test_paused_sunk_inventory_includes_hard_cooling_and_recovery_state_modes(self):
        p = self.plugin
        p._min_disk_space_threshold = 50
        t1 = self.sized('s1', 20, state='pausedDL', progress=0.8, completed=16 * GIB)
        t2 = self.sized('s2', 20, state='pausedDL', progress=0.8, completed=16 * GIB)
        t_other = self.sized('other', 20, state='pausedDL', progress=0.8, completed=16 * GIB)
        t_tiny = self.sized('tiny', 1, state='pausedDL', progress=0.1, completed=100 * MIB)
        p._schedule_entries('slow_hard_cooldown')['s2'] = dict(added_on=t2.added_on, until=self.clock.time() + 3600)

        owned, all_sunk, count = p._paused_sunk_inventory(
            [t1, t2, t_other, t_tiny],
            owned_hashes={'s1', 's2', 'tiny'},
            owners={'s1': t1.added_on, 's2': t2.added_on, 'tiny': t_tiny.added_on},
        )
        self.assertEqual(owned, 32 * GIB)
        self.assertEqual(all_sunk, 48 * GIB)
        self.assertEqual(count, 2)

        st_normal = p._disk_recovery_state(150, 29 * GIB, resumable_sunk=1)
        self.assertEqual(st_normal['mode'], 'normal')
        self.assertFalse(st_normal['block_new'])

        st_soft_free = p._disk_recovery_state(100, 35 * GIB, resumable_sunk=1)
        self.assertEqual(st_soft_free['mode'], 'soft')
        self.assertFalse(st_soft_free['block_new'])

        st_soft_high = p._disk_recovery_state(200, 105 * GIB, resumable_sunk=1)
        self.assertEqual(st_soft_high['mode'], 'soft')
        self.assertFalse(st_soft_high['block_new'])

        st_tight_block = p._disk_recovery_state(75, 35 * GIB, resumable_sunk=1, active_sunk=0)
        self.assertEqual(st_tight_block['mode'], 'tight')
        self.assertTrue(st_tight_block['block_new'])

        st_tight_anti_idle = p._disk_recovery_state(75, 35 * GIB, resumable_sunk=0, active_sunk=0)
        self.assertEqual(st_tight_anti_idle['mode'], 'tight')
        self.assertFalse(st_tight_anti_idle['block_new'])

    def test_drain_select_soft_tight_and_sunk_slow_share(self):
        p = self.plugin
        p._fair_round = 1
        items = [
            ('sunk_norm', 10 * GIB, 2.0),
            ('sunk_slow', 20 * GIB, 0.5),
            ('new_hot', 10 * GIB, 50.0),
            ('dead_sunk', 5 * GIB, 0.01),
        ]
        plan_normal = p._drain_select(
            items, 20 * GIB, set(), {'sunk_slow'}, set(), {}, {}, [], {'new_hot'}, set(),
            hot={'new_hot'}, dead={'dead_sunk'}, sunk={'sunk_norm', 'sunk_slow', 'dead_sunk'},
            active_slow={'sunk_slow'}, recovery_mode='normal', block_new=False,
        )
        self.assertIn('new_hot', plan_normal['chosen'])

        plan_tight = p._drain_select(
            items, 30 * GIB, set(), {'sunk_slow'}, set(), {}, {}, [], {'new_hot'}, set(),
            hot={'new_hot'}, dead={'dead_sunk'}, sunk={'sunk_norm', 'sunk_slow', 'dead_sunk'},
            active_slow={'sunk_slow'}, recovery_mode='tight', block_new=True,
        )
        self.assertNotIn('new_hot', plan_tight['chosen'])
        self.assertEqual(plan_tight['chosen'], {'sunk_norm', 'sunk_slow'})
        self.assertEqual(plan_tight['probe_hashes'], set())

        plan_soft = p._drain_select(
            items, 40 * GIB, set(), {'sunk_slow'}, set(), {}, {}, [], {'new_hot'}, set(),
            hot={'new_hot'}, dead={'dead_sunk'}, sunk={'sunk_norm', 'sunk_slow', 'dead_sunk'},
            active_slow={'sunk_slow'}, recovery_mode='soft', block_new=False,
        )
        self.assertIn('sunk_norm', plan_soft['chosen'])
        self.assertIn('sunk_slow', plan_soft['chosen'])
        self.assertIn('new_hot', plan_soft['chosen'])

    def test_low_replacement_protects_sunk_from_new_in_recovery(self):
        p = self.plugin
        sunk_run = self.sized('sunk_run', 10, state='downloading', progress=0.5, completed=5 * GIB, dlspeed=int(0.1 * MIB))
        new_hot = self.sized('new_hot', 8, state='stoppedDL', progress=0.0, completed=0)
        sunk_hot = self.sized('sunk_hot', 8, state='pausedDL', progress=0.5, completed=4 * GIB)
        p._schedule_entries('speed_ema_meta')['new_hot'] = self.entry(new_hot, ema=20.0)
        p._schedule_entries('speed_ema_meta')['sunk_hot'] = self.entry(sunk_hot, ema=15.0)
        info = {
            'sunk_run': (sunk_run, 5 * GIB, 0.1, True, 5 * GIB, ''),
            'new_hot': (new_hot, 8 * GIB, 20.0, False, 8 * GIB, ''),
            'sunk_hot': (sunk_hot, 4 * GIB, 15.0, False, 4 * GIB, ''),
        }
        items = [
            ('sunk_run', 5 * GIB, 1.0),
            ('new_hot', 8 * GIB, 25.0),
            ('sunk_hot', 4 * GIB, 20.0),
        ]
        start_paths = {'new_hot': ['/dl/new_hot'], 'sunk_hot': ['/dl/sunk_hot']}

        res_soft_only_new = p._low_replacement(
            {'sunk_run'}, {'sunk_run'}, items[:2], info, 3 * GIB, set(), {'new_hot'}, {'new_hot'},
            0, start_paths, None, sunk={'sunk_run'}, recovery_mode='soft', block_new=False,
        )
        self.assertIsNone(res_soft_only_new)

        res_soft_sunk_hot = p._low_replacement(
            {'sunk_run'}, {'sunk_run'}, items, info, 3 * GIB, set(), {'new_hot', 'sunk_hot'}, {'new_hot'},
            0, start_paths, None, sunk={'sunk_run', 'sunk_hot'}, recovery_mode='soft', block_new=False,
        )
        self.assertEqual(res_soft_sunk_hot, ('sunk_run', 'sunk_hot'))

        res_tight = p._low_replacement(
            {'sunk_run'}, {'sunk_run'}, items[:2], info, 3 * GIB, set(), {'new_hot'}, {'new_hot'},
            0, start_paths, None, sunk=set(), recovery_mode='tight', block_new=True,
        )
        self.assertIsNone(res_tight)

    def test_main_round_tight_blocks_new_and_skips_probe_and_records_metrics(self):
        p = self.plugin
        p._min_disk_space_threshold = 50
        p.data['backlog_drain_state'] = {'qb': True}
        s1 = self.sunk_task('s1', 24, 0.75, time_active=3600)
        s2 = self.sunk_task('s2', 24, 0.75, time_active=3600)
        n1 = self.sized('n1', 2, state='stoppedDL', progress=0.0, completed=0, amount_left=2 * GIB)
        p._save_threshold_paused({'s1', 's2'}, self.snapshot())
        p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=5.0)
        p._schedule_entries('speed_ema_meta')['s2'] = self.entry(s2, ema=4.0)
        p._schedule_entries('speed_ema_meta')['n1'] = self.entry(n1, ema=30.0)
        self.budget(20)
        self.schedule()
        self.assertEqual(s1.state, 'downloading')
        self.assertEqual(s2.state, 'downloading')
        self.assertEqual(n1.state, 'stoppedDL')
        self.assertEqual(p._metrics['probe']['skip_reason'], 'disk_recovery')
        dr = p._metrics['admission']['disk_recovery']
        self.assertEqual(dr['mode'], 'tight')
        self.assertTrue(dr['block_new'])
        self.assertEqual(dr['resumable_sunk'], 2)

    def test_main_round_tight_anti_idle_allows_new_when_no_sunk_can_run(self):
        p = self.plugin
        p._min_disk_space_threshold = 50
        p.data['backlog_drain_state'] = {'qb': True}
        s_big = self.sunk_task('s_big', 66, 36 / 66, time_active=3600)
        n1 = self.sized('n1', 4, state='stoppedDL', progress=0.0, completed=0, amount_left=4 * GIB)
        p._save_threshold_paused({'s_big'}, self.snapshot())
        self.budget(20)
        self.schedule()
        dr = p._metrics['admission']['disk_recovery']
        self.assertEqual(dr['mode'], 'tight')
        self.assertFalse(dr['block_new'])
        self.assertEqual(n1.state, 'downloading')

    def test_sunk_bonus_not_applied_to_dead_and_capped_for_slow(self):
        p = self.plugin
        p._min_disk_space_threshold = 50
        p.data['backlog_drain_state'] = {'qb': True}
        s_dead = self.sunk_task('s_dead', 40, 0.5, time_active=7200, num_seeds=0, num_complete=0)
        s_slow = self.sunk_task('s_slow', 40, 0.5, time_active=7200, num_seeds=3, num_complete=3)
        for i in range(40):
            self.sized(f'pad{i:02}', 50, state='stoppedDL')
        p._save_threshold_paused({'s_dead', 's_slow'}, self.snapshot())
        p._schedule_entries('speed_ema_meta')['s_dead'] = self.entry(s_dead, ema=0.0)
        p._schedule_entries('speed_ema_meta')['s_slow'] = self.entry(s_slow, ema=0.2)
        p._schedule_entries('slow_backlog_state')['s_slow'] = self.entry(s_slow, confirmed_slow=True)
        captured = {}
        orig_drain = p._drain_select

        def spy_drain(items, *args, **kwargs):
            captured['items'] = dict((h, v) for h, _, v in items)
            return orig_drain(items, *args, **kwargs)

        p._drain_select = spy_drain
        self.budget(50)
        self.schedule()
        self.assertLess(captured['items']['s_dead'], 0.01)
        self.assertLessEqual(captured['items']['s_slow'], 2.5)

    def test_soft_mode_refill_prefers_sunk_and_never_defers_sunk_on_failure(self):
        p = self.plugin
        p._min_disk_space_threshold = 50
        p.data['backlog_drain_state'] = {'qb': True}
        s1 = self.sunk_task('s1', 40, 0.5, time_active=3600)
        s2 = self.sunk_task('s2', 40, 0.5, time_active=3600)
        n1 = self.sized('n1', 15, state='stoppedDL', progress=0.0, completed=0, amount_left=15 * GIB)
        for i in range(40):
            self.sized(f'pad{i:02}', 80, state='stoppedDL')
        p._save_threshold_paused({'s1', 's2'}, self.snapshot())
        p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=10.0)
        p._schedule_entries('speed_ema_meta')['s2'] = self.entry(s2, ema=1.0)
        p._schedule_entries('speed_ema_meta')['n1'] = self.entry(n1, ema=8.0)
        orig_start = p._start_guarded
        order = []

        def fake_start(dl, torrent, *args, **kwargs):
            order.append(torrent.hash)
            if torrent.hash in ('s1', 's2'):
                p._last_start_status = 'rejected'
                p._last_start_reason = 'guard'
                p._last_start_detail = 'upload_blocked'
                p._attempted_starts.add(torrent.hash)
                return False
            return orig_start(dl, torrent, *args, **kwargs)

        p._defer_new = Mock(wraps=p._defer_new)
        self.budget(35)
        with patch.object(p, '_start_guarded', side_effect=fake_start):
            self.schedule()
        self.assertIn('s1', order)
        self.assertIn('s2', order)
        deferred_hashes = [call.args[0].hash for call in p._defer_new.call_args_list]
        self.assertNotIn('s1', deferred_hashes)
        self.assertNotIn('s2', deferred_hashes)

    def test_main_round_tight_refill_failure_never_leaks_new_torrents(self):
        p = self.plugin
        p._min_disk_space_threshold = 50
        p.data['backlog_drain_state'] = {'qb': True}
        s1 = self.sunk_task('s1', 24, 0.75, time_active=3600)
        s2 = self.sunk_task('s2', 24, 0.75, time_active=3600)
        n1 = self.sized('n1', 2, state='stoppedDL', progress=0.0, completed=0, amount_left=2 * GIB)
        n2 = self.sized('n2', 2, state='stoppedDL', progress=0.0, completed=0, amount_left=2 * GIB)
        p._save_threshold_paused({'s1', 's2'}, self.snapshot())
        p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=8.0)
        p._schedule_entries('speed_ema_meta')['s2'] = self.entry(s2, ema=6.0)
        p._schedule_entries('speed_ema_meta')['n1'] = self.entry(n1, ema=30.0)
        p._schedule_entries('speed_ema_meta')['n2'] = self.entry(n2, ema=25.0)

        orig_start = p._start_guarded
        started = []

        def fail_s1(dl, torrent, *args, **kwargs):
            if torrent.hash == 's1':
                p._last_start_status = 'rejected'
                p._last_start_reason = 'guard'
                p._last_start_detail = 'upload_blocked'
                p._attempted_starts.add('s1')
                return False
            ok = orig_start(dl, torrent, *args, **kwargs)
            if ok:
                started.append(torrent.hash)
            return ok

        self.budget(10)
        with patch.object(p, '_start_guarded', side_effect=fail_s1):
            self.schedule()
        self.assertEqual(started, ['s2'])
        self.assertEqual(n1.state, 'stoppedDL')
        self.assertEqual(n2.state, 'stoppedDL')


class QuickRefillRecoveryTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.plugin._enabled = True
        self.plugin._min_disk_space_threshold = 50
        self.plugin.data['backlog_drain_state'] = {'qb': True}

    def sunk_task(self, key, total_gib, progress, *, state='pausedDL', **fields):
        total = int(total_gib * GIB)
        completed = int(total * progress)
        remaining = total - completed
        (self.root / (key + '.mkv.!qB')).touch()
        return self.new(
            key,
            state=state,
            size=total,
            progress=progress,
            completed=completed,
            downloaded=completed,
            amount_left=remaining,
            files=[self.file(key + '.mkv', size=total, progress=progress)],
            **fields,
        )

    def run_quick(self, free_gb):
        self.sample(free_gb)
        self.plugin._get_free_space_gb.return_value = free_gb
        return self.plugin.quick_refill()

    def test_tight_mode_resumes_sunk_without_building_new_candidates(self):
        p = self.plugin
        s1 = self.sunk_task('s1', 40, 0.85, time_active=3600)
        self.sized('n1', 2, state='stoppedDL', progress=0.0, completed=0, amount_left=2 * GIB)
        p._save_threshold_paused({'s1'}, self.snapshot())
        p.data['speed_ema_meta'] = {'qb': {'s1': self.entry(s1, ema=1.5)}}
        p._build_refill_candidates = Mock(wraps=p._build_refill_candidates)

        started = self.run_quick(70)
        self.assertEqual(started, 1)
        self.assertEqual(s1.state, 'downloading')
        p._build_refill_candidates.assert_not_called()
        log_text = str(self.log.info.call_args_list[-1])
        self.assertIn('"quick_sunk_recovery_started": 1', log_text)
        self.assertIn('"block_new": true', log_text)

    def test_tight_mode_active_sunk_returns_disk_recovery_and_blocks_new(self):
        p = self.plugin
        self.sunk_task('s_big', 70, 0.5, time_active=3600)
        self.sunk_task('s_run', 10, 0.5, state='downloading', dlspeed=int(1 * MIB), time_active=3600)
        self.sized('n1', 2, state='stoppedDL', progress=0.0, completed=0, amount_left=2 * GIB)
        p._save_threshold_paused({'s_big'}, self.snapshot())
        p._build_refill_candidates = Mock(wraps=p._build_refill_candidates)

        started = self.run_quick(70)
        self.assertEqual(started, 0)
        p._build_refill_candidates.assert_not_called()
        log_text = str(self.log.info.call_args_list[-1])
        self.assertIn('"block_new": true', log_text)
        self.assertIn('"active_sunk": 1', log_text)
        self.assertIn('"skip_reason": "rejected"', log_text)

    def test_tight_mode_no_resumable_candidate_returns_disk_recovery(self):
        p = self.plugin
        s_nocand = self.sunk_task('s_nocand', 70, 0.5, time_active=3600)
        self.sunk_task('s_run', 10, 0.5, state='downloading', dlspeed=int(1 * MIB), time_active=3600)
        self.sized('n1', 2, state='stoppedDL', progress=0.0, completed=0, amount_left=2 * GIB)
        p._save_threshold_paused({'s_nocand'}, self.snapshot())
        p._build_refill_candidates = Mock(wraps=p._build_refill_candidates)
        p.data.pop('speed_ema_meta', None)
        # 清掉默认 tracker 证据，使 s_nocand 不构成恢复候选
        self.plugin._schedule_seeders = Mock(return_value=0)
        self.plugin._probe_sample = Mock(return_value={})

        started = self.run_quick(70)
        self.assertEqual(started, 0)
        p._build_refill_candidates.assert_not_called()
        log_text = str(self.log.info.call_args_list[-1])
        self.assertIn('"skip_reason": "disk_recovery"', log_text)

    def test_5min_pingpong_cooldown_and_tier1_limit_one_per_round(self):
        p = self.plugin
        s_recent = self.sunk_task('s_recent', 20, 0.8, time_active=3600)
        s_slow1 = self.sunk_task('s_slow1', 20, 0.8, time_active=3600)
        s_slow2 = self.sunk_task('s_slow2', 20, 0.75, time_active=3600)
        p._save_threshold_paused({'s_recent', 's_slow1', 's_slow2'}, self.snapshot())
        p.data['speed_ema_meta'] = {'qb': {
            's_recent': self.entry(s_recent, ema=0.2),
            's_slow1': self.entry(s_slow1, ema=0.2),
            's_slow2': self.entry(s_slow2, ema=0.18),
        }}
        p.data['slow_backlog_state'] = {'qb': {
            's_recent': self.entry(s_recent, confirmed_slow=True),
            's_slow1': self.entry(s_slow1, confirmed_slow=True),
            's_slow2': self.entry(s_slow2, confirmed_slow=True),
        }}
        p.data['threshold_switch'] = {'s_recent': dict(ts=self.clock.time() - 120, action='pause')}

        started = self.run_quick(75)
        self.assertEqual(started, 1)
        self.assertEqual(s_recent.state, 'pausedDL')
        self.assertEqual(s_slow1.state, 'downloading')
        self.assertEqual(s_slow2.state, 'pausedDL')

    def test_soft_mode_resumes_sunk_then_fills_new(self):
        p = self.plugin
        s1 = self.sunk_task('s1', 40, 0.85, time_active=3600)
        n1 = self.sized('n1', 3, state='stoppedDL', progress=0.0, completed=0, amount_left=3 * GIB)
        p._save_threshold_paused({'s1'}, self.snapshot())
        p.data['speed_ema_meta'] = {'qb': {'s1': self.entry(s1, ema=3.0)}}

        started = self.run_quick(100)
        self.assertEqual(started, 2)
        self.assertEqual(s1.state, 'downloading')
        self.assertEqual(n1.state, 'downloading')

    def test_quick_fallback_start_confirm_delays_2s_window_and_early_break(self):
        p = self.plugin
        self.assertEqual(p.QUICK_START_CONFIRM_DELAYS, (0.2, 0.4, 0.6, 0.8))
        s1 = self.sunk_task('s1', 40, 0.85, time_active=3600)
        p._save_threshold_paused({'s1'}, self.snapshot())
        p.data['speed_ema_meta'] = {'qb': {'s1': self.entry(s1, ema=3.0)}}

        def delayed_start(ids=None):
            return True

        slept = []
        orig_sleep = self.clock.sleep

        def record_sleep(sec):
            slept.append(sec)
            if len(slept) == 3:
                s1.state = 'downloading'
            return orig_sleep(sec)

        self.downloader.start_torrents = Mock(side_effect=delayed_start)
        with patch.object(self.clock, 'sleep', side_effect=record_sleep):
            started = self.run_quick(70)
        self.assertEqual(started, 1)
        self.assertEqual(slept, [0.2, 0.4, 0.6])

    def test_quick_refill_tight_anti_idle_allows_new_when_all_sunk_unresumable(self):
        p = self.plugin
        self.sunk_task('s_big', 70, 0.5, time_active=3600)
        n1 = self.sized('n1', 2, state='stoppedDL', progress=0.0, completed=0, amount_left=2 * GIB)
        p._save_threshold_paused({'s_big'}, self.snapshot())
        p._build_refill_candidates = Mock(wraps=p._build_refill_candidates)

        started = self.run_quick(70)
        self.assertEqual(started, 1)
        self.assertEqual(n1.state, 'downloading')
        p._build_refill_candidates.assert_called_once()
        log_text = str(self.log.info.call_args_list[-1])
        self.assertIn('"mode": "tight"', log_text)
        self.assertIn('"block_new": false', log_text)


class BatchPauseConfirmTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.metrics()

    def test_wait_for_pauses_shared_window_and_terminal_reasons(self):
        p = self.plugin
        self.assertEqual(p.GUARD_PAUSE_CONFIRM_DELAYS, (0.2, 0.3, 0.5))
        self.assertEqual(p.THRESHOLD_PAUSE_CONFIRM_DELAYS, (0.25, 0.5, 0.75, 1.0))

        t_ok = self.sized('ok', 5, state='downloading')
        t_miss = self.sized('miss', 5, state='downloading')
        t_chg = self.sized('chg', 5, state='downloading')
        t_done = self.sized('done', 5, state='downloading')
        t_err = self.sized('err', 5, state='downloading')
        t_slow = self.sized('slow', 5, state='downloading')

        calls = Counter()

        def fake_session(qbc, h):
            calls[h] += 1
            if h == 'miss':
                return None
            if h == 'chg':
                c = copy(t_chg)
                c.added_on = t_chg.added_on + 1
                return c
            if h == 'done':
                c = copy(t_done)
                c.progress = 1.0
                return c
            if h == 'err':
                if calls[h] == 1:
                    raise RuntimeError('transient')
                c = copy(t_err)
                c.state = 'pausedDL'
                return c
            if h == 'ok':
                c = copy(t_ok)
                if calls[h] >= 4:
                    c.state = 'pausedDL'
                return c
            return copy(t_slow)

        sleeps = []
        orig_sleep = self.clock.sleep

        def rec_sleep(d):
            sleeps.append(d)
            return orig_sleep(d)

        targets = {'ok': t_ok, 'miss': t_miss, 'chg': t_chg, 'done': t_done, 'err': t_err, 'slow': t_slow}
        with patch.object(p, '_session', side_effect=fake_session), \
                patch.object(self.clock, 'sleep', side_effect=rec_sleep):
            confirmed, reasons = p._wait_for_pauses(self.qbc, targets, self.clock.monotonic() + 10)

        self.assertEqual(sleeps, [0.25, 0.5, 0.75, 1.0])
        self.assertEqual(set(confirmed), {'ok', 'err'})
        self.assertEqual(reasons['miss'], 'pause_session_missing')
        self.assertEqual(reasons['chg'], 'pause_session_changed')
        self.assertEqual(reasons['done'], 'pause_completed')
        self.assertEqual(reasons['slow'], 'pause_state_delayed')
        self.assertEqual(calls['miss'], 1)
        self.assertEqual(calls['chg'], 1)
        self.assertEqual(calls['done'], 1)

    def test_wait_for_pauses_deadline_preserves_query_error(self):
        p = self.plugin
        t_err = self.sized('err', 5, state='downloading')
        t_del = self.sized('del', 5, state='downloading')

        def fake_session(qbc, h):
            if h == 'err':
                raise RuntimeError('rpc down')
            return copy(t_del)

        with patch.object(p, '_session', side_effect=fake_session):
            confirmed, reasons = p._wait_for_pauses(self.qbc, {'err': t_err, 'del': t_del}, self.clock.monotonic() + 0.1)

        self.assertFalse(confirmed)
        self.assertEqual(reasons['err'], 'pause_query_error')
        self.assertEqual(reasons['del'], 'pause_deadline')

    def test_main_round_batch_pause_metrics_and_pending_dedupe(self):
        p = self.plugin
        p._min_disk_space_threshold = 50
        self.sized('r1', 15, state='downloading', dlspeed=int(0.5 * MIB))
        self.sized('r2', 15, state='downloading', dlspeed=int(0.4 * MIB))
        self.budget(5)
        save_calls = []
        orig_save = p.save_data

        def spy_save(key, val):
            if key == 'threshold_pause_pending':
                save_calls.append(dict(val))
            return orig_save(key, val)

        def fake_stop(ids=None):
            if ids == ['r2']:
                return False
            return True

        self.downloader.stop_torrents = Mock(side_effect=fake_stop)
        p.save_data = spy_save
        self.schedule()
        self.assertEqual(p._metrics['rejected']['pause_stop_rejected'], 1)
        self.assertEqual(p._metrics['rejected']['pause_state_delayed'], 1)
        self.assertEqual(p._metrics['rejected']['pause_failed'], 2)
        self.assertEqual(p._metrics['probe']['skip_reason'], 'pause_failed')
        self.assertEqual(len(save_calls), 1)
        self.assertIn('r1', p.data['threshold_pause_pending']['qb'])

    def test_phase_b_swap_invalid_does_not_taint_phase_a_and_substitute_fail_restores_release(self):
        p = self.plugin
        p._min_disk_space_threshold = 50
        p.data['backlog_drain_state'] = {'qb': True}
        low = self.sized('low', 12, state='downloading', dlspeed=int(0.1 * MIB),
                         time_active=3600, downloaded=100)
        base = self.sized('base', 10, state='downloading', dlspeed=int(0.5 * MIB),
                          time_active=3600, downloaded=100)
        p.data['threshold_switch'] = {'low': dict(action='resume', ts=self.clock.time())}
        p.data['probe_speed_meta'] = {'qb': {'low': self.entry(low, speed=20)}}
        for i in range(40):
            self.sized(f'pad{i:02}', 30, state='stoppedDL')
        self.budget(15)
        self.schedule()
        self.assertEqual(base.state, 'stoppedDL')
        self.assertEqual(low.state, 'downloading')
        base.state = 'downloading'
        self.next_round(300)
        low.downloaded += 100
        self.schedule()
        self.assertEqual(base.state, 'stoppedDL')
        base.state = 'downloading'
        sub = self.sized('sub', 12)
        p.data['probed_seeders'] = {'qb': {'sub': self.entry(sub, source='tracker', seeders=3)}}
        self.next_round(300)
        low.downloaded += 100
        with patch.object(p, '_low_session_valid', return_value=False) as mock_invalid:
            self.schedule()
        mock_invalid.assert_called_once()
        self.assertEqual(base.state, 'stoppedDL')
        self.assertEqual(low.state, 'downloading')
        self.assertEqual(sub.state, 'stoppedDL')
        self.assertNotEqual(p._metrics['probe']['skip_reason'], 'pause_failed')

        orig_start = p._start_guarded
        sub_attempted = []

        def fail_sub(dl, torrent, *args, **kwargs):
            if torrent.hash == 'sub':
                sub_attempted.append(torrent.hash)
                p._last_start_status = 'rejected'
                p._last_start_reason = 'guard'
                return False
            return orig_start(dl, torrent, *args, **kwargs)

        self.next_round(300)
        low.downloaded += 100
        with patch.object(p, '_low_session_valid', return_value=True) as mock_valid, \
                patch.object(p, '_start_guarded', side_effect=fail_sub):
            self.schedule()
        mock_valid.assert_called_once()
        self.assertEqual(sub_attempted, ['sub'])
        self.assertEqual(low.state, 'downloading')
        self.assertEqual(sub.state, 'stoppedDL')


class DisklessDeferredAndShellCleanTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.library = self.root / 'library'
        self.library.mkdir()
        (self.library / '分类').mkdir()  # 根目录是空的表示挂载断开
        self.plugin.DISKLESS_TARGET_ROOTS = (str(self.library),)
        self.downloads.get_by_hash.side_effect = lambda key: Obj(download_hash=key, tmdbid=42)

    def completed(self, key, *names, completion_offset=7200):
        t = self.new(key, state='pausedUP', progress=1,
                     files=[self.file(name, progress=1) for name in names])
        t.completion_on = self.clock.time() - completion_offset
        return t

    def test_audit_deferred_anti_starvation_fair_rotation_and_readonly(self):
        p = self.plugin
        d1 = self.completed('d1', 'Show.S01E01.mkv')
        d2 = self.completed('d2', 'Show.S01E02.mkv')
        self.completed('n1', 'Show.S01E03.mkv')
        self.completed('n2', 'Show.S01E04.mkv')
        p.data['diskless_audit_progress'] = {
            'qb': {
                'd1': dict(added_on=d1.added_on, timeouts=2, index=0, counts={}, identity=[]),
                'd2': dict(added_on=d2.added_on, timeouts=2, index=0, counts={}, identity=[]),
            }
        }
        p.data['diskless_audit'] = {'qb': dict(cursor=2, deferred_skips=0, deferred_last_hash='')}
        seen_per_round = []

        def fake_audit_task(dl, torrent, deadline, audit, progress):
            seen_per_round[-1].append(torrent.hash)
            if torrent.hash in ('d1', 'd2'):
                return None
            return Counter(exact=1)

        with patch.object(p, '_audit_diskless_task', side_effect=fake_audit_task):
            p.MAX_DISKLESS_AUDITS = 2
            for _ in range(3):
                seen_per_round.append([])
                p._audit_diskless_completed(self.downloader, self.snapshot())
            self.assertEqual(p.data['diskless_audit']['qb']['deferred_skips'], 3)
            self.assertEqual(p.data['diskless_audit']['qb']['deferred_picked'], 0)
            self.assertEqual(seen_per_round[0], ['n1', 'n2'])

            seen_per_round.append([])
            p._audit_diskless_completed(self.downloader, self.snapshot())
            st4 = p.data['diskless_audit']['qb']
            self.assertEqual(seen_per_round[-1][0], 'd1')
            self.assertEqual(st4['deferred_picked'], 1)
            self.assertEqual(st4['deferred_skips'], 0)
            self.assertEqual(st4['deferred_last_hash'], 'd1')

            for _ in range(4):
                seen_per_round.append([])
                p._audit_diskless_completed(self.downloader, self.snapshot())
            st8 = p.data['diskless_audit']['qb']
            self.assertEqual(seen_per_round[-1][0], 'd2')
            self.assertEqual(st8['deferred_last_hash'], 'd2')
            self.assertEqual(st8['deferred_picked'], 1)

        self.qbc.torrents_delete.assert_not_called()

    def test_opt_in_diskless_shell_clean_default_off_and_form_defaults(self):
        p = self.plugin
        self.assertFalse(p._enable_diskless_shell_clean)
        self.assertFalse(p._diskless_shell_clean_cross_version)
        _, defaults = p.get_form()
        self.assertFalse(defaults['enable_diskless_shell_clean'])
        self.assertFalse(defaults['diskless_shell_clean_cross_version'])
        self.completed('k1', 'Show.S01E01.mkv')
        self.assertEqual(p._clean_diskless_completed_shells(self.downloader, self.snapshot(), 'qb'), 0)
        self.qbc.torrents_delete.assert_not_called()

    def test_diskless_shell_clean_exact_vs_cross_version_and_delete_files_false(self):
        p = self.plugin
        p._enable_diskless_shell_clean = True
        p._diskless_shell_clean_cross_version = False
        p._metrics = dict(admission=Counter(), rejected=Counter(), probe={}, phase_ms=Counter())

        self.completed('a_exact', 'Show.S01E01.mkv')
        self.completed('b_cross', 'Show.S01E02.mkv')
        f_exact = self.library / 'Show.S01E01.mkv'
        f_exact.write_bytes(bytes(1000))
        f_cross = self.library / 'Show.S01E02.v2.mkv'
        f_cross.write_bytes(bytes(1000))
        self.rows = [
            self.row('Show.S01E01.mkv', dest=str(f_exact), tmdbid=42, seasons='S01', episodes='E01'),
            self.row('Show.S01E02.v2.mkv', dest=str(f_cross), tmdbid=42, seasons='S01', episodes='E02'),
        ]
        p.data['diskless_audit'] = {'qb': {'exact_complete': 999}}

        removed = p._clean_diskless_completed_shells(self.downloader, self.snapshot(), 'qb')
        self.assertEqual(removed, 1)
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='a_exact')
        self.assertEqual(p.data['diskless_shell_clean_state']['qb']['last_hash'], 'b_cross')

        p._diskless_shell_clean_cross_version = True
        self.qbc.torrents_delete.reset_mock()
        removed2 = p._clean_diskless_completed_shells(self.downloader, self.snapshot(), 'qb')
        self.assertEqual(removed2, 1)
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='b_cross')

    def test_diskless_shell_clean_toctou_abort_and_deadline_no_skip(self):
        p = self.plugin
        p._enable_diskless_shell_clean = True
        p._metrics = dict(admission=Counter(), rejected=Counter(), probe={}, phase_ms=Counter())
        t1 = self.completed('a1', 'Show.S01E01.mkv')
        t2 = self.completed('a2', 'Show.S01E02.mkv')
        f1 = self.library / 'Show.S01E01.mkv'
        f1.write_bytes(bytes(1000))
        f2 = self.library / 'Show.S01E02.mkv'
        f2.write_bytes(bytes(1000))
        self.rows = [
            self.row('Show.S01E01.mkv', dest=str(f1), tmdbid=42, seasons='S01', episodes='E01'),
            self.row('Show.S01E02.mkv', dest=str(f2), tmdbid=42, seasons='S01', episodes='E02'),
        ]

        orig_session = p._session

        def drift_session(qbc, key):
            obj = orig_session(qbc, key)
            if key == 'a1':
                obj = copy(obj)
                obj.added_on += 1
            return obj

        with patch.object(p, '_session', side_effect=drift_session):
            removed = p._clean_diskless_completed_shells(self.downloader, [t1], 'qb')
        self.assertEqual(removed, 0)
        self.qbc.torrents_delete.assert_not_called()
        self.assertEqual(p._metrics['admission']['diskless_shell_clean']['toctou_aborted'], 1)

        p.data['diskless_shell_clean_state'] = {'qb': dict(last_hash='', ts=0)}
        orig_status = p._diskless_file_status

        def timeout_on_a2(torrent, *args, **kwargs):
            if torrent.hash == 'a2':
                return 'deadline'
            return orig_status(torrent, *args, **kwargs)

        with patch.object(p, '_diskless_file_status', side_effect=timeout_on_a2):
            removed = p._clean_diskless_completed_shells(self.downloader, [t1, t2], 'qb')
        self.assertEqual(removed, 1)
        self.assertEqual(p.data['diskless_shell_clean_state']['qb']['last_hash'], 'a1')

    def test_diskless_shell_clean_cleans_completed_guard_protected_but_blocks_hard_protected(self):
        p = self.plugin
        p._enable_diskless_shell_clean = True
        p._diskless_shell_clean_cross_version = True
        p._metrics = dict(admission=Counter(), rejected=Counter(), probe={}, phase_ms=Counter())

        t_guard = self.completed('g1', 'Show.S01E01.mkv')
        t_hard = self.completed('h1', 'Show.S01E02.mkv')
        f1 = self.library / 'Show.S01E01.v2.mkv'
        f1.write_bytes(bytes(1000))
        f2 = self.library / 'Show.S01E02.mkv'
        f2.write_bytes(bytes(1000))
        self.rows = [
            self.row('Show.S01E01.v2.mkv', dest=str(f1), tmdbid=42, seasons='S01', episodes='E01'),
            self.row('Show.S01E02.mkv', dest=str(f2), tmdbid=42, seasons='S01', episodes='E02'),
        ]
        # 模拟主轮 _upload_blocked 先把缺失精确历史的已完成空壳标记进 _protected_hashes
        self.assertTrue(p._upload_blocked(self.downloader, t_guard))
        self.assertIn('g1', p._protected_hashes)
        self.assertIn('g1', p._completed_guard_protected)
        # h1 为硬保护（如 partfile/reconcile 写入），不在 _completed_guard_protected 中
        p._protected_hashes.add('h1')

        removed = p._clean_diskless_completed_shells(self.downloader, self.snapshot(), 'qb')
        self.assertEqual(removed, 1)
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='g1')
        summary = p._metrics['admission']['diskless_shell_clean']
        self.assertEqual(summary['cross_version_removed'], 1)
        self.assertEqual(summary['exact_removed'], 0)


class MagnetAndDiagnosticsTests(OptimizerCase):
    def setUp(self):
        super().setUp()
        self.old = self.torrent(time_active=86400, availability=0, num_complete=0, num_seeds=0)
        self.plugin._ownership_torrents = [self.old]
        self.plugin._metrics = dict(admission=Counter(), rejected=Counter(), probe={}, phase_ms=Counter())

    def test_owned_paused_zero_byte_magnet_is_no_payload_and_unowned_is_initializing(self):
        p = self.plugin
        mag = self.torrent('MAG1', 'magnet', state='stoppedDL', size=0, downloaded=0, completed=0, progress=0)
        mag.content_path = ''
        self.files['MAG1'] = []
        self.assertEqual(p._ownership(mag, 'NO_METADATA', [], set()), ('INITIALIZING', set()))
        p.data['metadata_wait'] = {'qb': {'mag1': dict(paused=False, added_on=mag.added_on)}}
        self.assertEqual(p._ownership(mag, 'NO_METADATA', [], set()), ('INITIALIZING', set()))
        p.data['metadata_wait'] = {'qb': {'mag1': dict(paused=True, added_on=mag.added_on)}}
        self.assertEqual(p._ownership(mag, 'NO_METADATA', [], set()), ('NO_PAYLOAD', set()))
        self.assertEqual(p._ownership(mag, 'NO_METADATA', [], {'mag1'}), ('INITIALIZING', set()))
        mag.size = 1024
        self.assertEqual(p._ownership(mag, 'NO_METADATA', [], set()), ('INITIALIZING', set()))

    def test_neighbor_stamp_catches_magnet_size_drift_and_records_delete_abort(self):
        p = self.plugin
        mag = self.torrent('mag1', 'magnet', state='stoppedDL', size=0, downloaded=0, completed=0, progress=0)
        mag.content_path = ''
        self.files['mag1'] = []
        p.data['metadata_wait'] = {'qb': {'mag1': dict(paused=True, added_on=mag.added_on)}}
        self.assertEqual(len(p._neighbor_stamp(mag)), 7)

        self.search.process.return_value = []
        self.search.search_by_title.return_value = []
        self.assertFalse(self.replace(self.old, False)[0])
        snap_calls = [0]
        orig_info = self.qbc.torrents_info

        def drifting_info(*args, **kwargs):
            rows = orig_info(*args, **kwargs)
            if not kwargs:
                snap_calls[0] += 1
                if snap_calls[0] >= 3:
                    mutated = []
                    for r in rows:
                        c = copy(r)
                        if c.hash == 'mag1':
                            c.size = 5000
                        mutated.append(c)
                    return mutated
            return rows

        with patch.object(self.qbc, 'torrents_info', side_effect=drifting_info):
            deleted = p._delete_torrent(self.downloader, self.old, [], '【测试】', verified_drop=True)
        self.assertFalse(deleted)
        self.qbc.torrents_delete.assert_not_called()
        self.assertGreaterEqual(p._metrics['rejected']['delete_abort_neighbors_changed'], 1)

    def test_can_delete_files_and_guarded_delete_abort_metrics(self):
        p = self.plugin
        self.assertFalse(p._delete_torrent(self.downloader, self.old, [], '【测试】', verified_drop=True))
        self.assertGreaterEqual(p._metrics['rejected']['delete_abort_unverified_empty_search'], 1)

        p._paths_known = False
        self.assertFalse(p._can_delete_files(self.downloader, self.old, [self.old], self.files['old']))
        self.assertGreaterEqual(p._metrics['rejected']['delete_files_blocked_paths_or_tops'], 1)

    def test_pending_hashes_case_normalization_and_candidate_guard(self):
        p = self.plugin
        p._schedule_entries('replacement_blocked')['AbCd'] = dict(added_on=100)
        p.data['replacement_pending'] = {'OldHash': dict(downloader='qb', new_hash='NewHash')}
        p._ownership_torrents = [Obj(hash='abcd', added_on=100)]
        pending = p._pending_hashes()
        self.assertIs(type(pending), set)
        self.assertTrue({'AbCd', 'abcd', 'OldHash', 'oldhash', 'NewHash', 'newhash'} <= pending)

        p._ownership_torrents = [Obj(hash='abcd', added_on=200)]
        pending2 = p._pending_hashes()
        self.assertNotIn('AbCd', pending2)
        self.assertNotIn('abcd', pending2)

        snap = dict(
            replacement_blocked={'qb': {'XyZ': {}}},
            replacement_submitted={'qb': {}},
            replacement_pending={'OldA': dict(downloader='qb', new_hash='NewB')},
            partfile_pending={},
        )
        scan_p = p._scan_pending_hashes(snap)
        self.assertTrue({'XyZ', 'xyz', 'OldA', 'olda', 'NewB', 'newb'} <= scan_p)

        t_upper = Obj(hash='NEWHASH', added_on=100)
        blocked, _ = p._candidate_guard(t_upper, {}, {'newhash'})
        self.assertTrue(blocked)

        p.data['replacement_pending'] = {'old1': dict(downloader='qb', new_hash='newhash')}
        p._ownership_torrents = [Obj(hash='NEWHASH', added_on=100)]
        self.assertIn('NEWHASH', p._pending_hashes())

    def test_legacy_replacement_miss_cooling_validation(self):
        p = self.plugin
        now = self.clock.time()
        t = self.torrent('leg1', added_on=now - 100)
        p.data['replacement_miss'] = {'leg1': dict(ts=now - 10, reason='NO_CANDIDATE')}
        self.assertIn('leg1', p._replacement_cooling_hashes([t]))
        p.data['replacement_miss'] = {'leg1': dict(ts=now - 10, reason='NO_CANDIDATE', downloader='other')}
        self.assertNotIn('leg1', p._replacement_cooling_hashes([t]))
        p._current_downloader = ''
        p.data['replacement_miss'] = {'leg1': dict(ts=now - 10, reason='NO_CANDIDATE', downloader='')}
        self.assertNotIn('leg1', p._replacement_cooling_hashes([t]))
        p._current_downloader = 'qb'
        t_new = self.torrent('leg2', added_on=now - 5)
        p.data['replacement_miss'] = {'leg2': dict(ts=now - 10, reason='NO_CANDIDATE', added_on=now - 50, downloader='qb')}
        self.assertNotIn('leg2', p._replacement_cooling_hashes([t_new]))
        p.data['replacement_miss'] = {'leg1': dict(ts=now - 10, reason='NO_CANDIDATE', added_on='bad', downloader='qb')}
        self.assertNotIn('leg1', p._replacement_cooling_hashes([t]))
        p.data['replacement_miss'] = {'leg1': dict(ts=now - 10, reason='NO_CANDIDATE', added_on=t.added_on, downloader='qb')}
        self.assertIn('leg1', p._replacement_cooling_hashes([t]))
