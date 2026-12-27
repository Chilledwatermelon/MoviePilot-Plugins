"""v1.12.16 的离线调度、磁力归属和无盘清理回放。"""

import json
import math
from collections import Counter
from copy import copy, deepcopy
from itertools import combinations
from unittest.mock import Mock, call, patch

from test_qboptimizerplus_v1121 import GIB, Obj
from test_qboptimizerplus_v1127 import SchedulingReplay


MIB = 1024 ** 2


class RecoveryCase(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.p = self.plugin
        self.p._enabled = True
        self.p._min_disk_space_threshold = 50
        self.p._enable_moved_clean = True
        self.p.data['backlog_drain_state'] = {'qb': True}
        self.metrics()

    def partial(self, key, resident=34 * GIB, left=4 * GIB, **fields):
        size = resident + left
        progress = resident / size
        (self.root / (key + '.mkv.!qB')).touch()
        return self.new(key, size=size, progress=progress, downloaded=resident, completed=resident,
                        amount_left=left, files=[self.file(key + '.mkv', size=size, progress=progress)], **fields)

    def owned(self, *tasks):
        self.p._save_threshold_paused({task.hash for task in tasks}, self.snapshot())

    def guard_pause(self, task, **fields):
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[task.hash] = self.entry(
            task, guard_paused=True, guard_pause_added_on=task.added_on, **fields)

    def escaped(self, task, paused=True):
        self.p.data.setdefault('meta_escaped_reclaim', {}).setdefault('qb', {})[task.hash] = dict(
            added_on=task.added_on, paused=paused)

    def full_quota(self):
        self.p.data['admission_times'] = {'qb': [self.clock.time()] * self.p.MAX_ADD_STOPPED_ADMIT_PER_RUN}

    def quick(self, free=70):
        self.sample(free)
        self.p._get_free_space_gb.return_value = free
        count = self.p.quick_refill()
        stats = json.loads(self.log.info.call_args.args[0].split('】', 1)[1])
        self.assertNotEqual(stats['skip_reason'], 'exception', stats)
        self.assertEqual(count, stats['started'])
        return stats

    def seq(self, key, resident=35 * GIB, left=60 * GIB):
        task = self.partial(key, resident, left, seq_dl=True, content_path=str(self.root / key))
        self.files[key] = [self.file(f'{key}/E{i}.mkv', size=2 * GIB) for i in range(8)]
        return task


class ResidentAndOwnershipTests(RecoveryCase):
    def test_empty_files_hard_protect_completed_and_invalidate_transfer(self):
        task = self.new('done', state='pausedUP', progress=1)
        self.guard_pause(task, clean_transfer_identity='previous')
        self.assertTrue(self.p._upload_blocked(self.downloader, task, files=[]))
        self.assertIn(task.hash, self.p._protected_hashes)
        self.assertNotIn(task.hash, self.p._completed_guard_protected)
        self.assertNotIn('clean_transfer_identity', self.guard('done'))

    def test_verified_zero_does_not_reuse_downloaded_when_completed_missing(self):
        task = self.partial('old')
        del task.completed
        self.assertEqual(self.p._sunk_bytes(task), 34 * GIB)
        self.p._get_torrent_files(self.downloader, task.hash)
        self.p._evidence_cache['old'] = {'moved': {0}}
        self.assertEqual(self.p._resident_bytes_with_status(task), (0, True))
        self.assertEqual(self.p._sunk_bytes(task), 0)
        self.assertFalse(self.p._sunk_resident_dirty)

    def test_cached_zero_uses_added_completed_and_paths_and_survives_reset(self):
        task = self.partial('cached')
        self.p._get_torrent_files(self.downloader, task.hash)
        self.p._evidence_cache[task.hash] = {'moved': {0}}
        self.assertEqual(self.p._sunk_bytes(task), 0)
        self.p._flush_sunk_resident()
        self.next_round()
        self.assertEqual(self.p._resident_bytes_with_status(task), (0, True))
        self.assertEqual(self.p._sunk_bytes(task, ignore_resident_cache=True), task.completed)
        for field, value in [('added_on', 12), ('completed', GIB), ('save_path', '/changed')]:
            with self.subTest(field=field), patch.object(task, field, value):
                self.assertEqual(self.p._resident_bytes_with_status(task), (task.completed, False))

    def test_verified_equal_fallback_removes_stale_cache_once(self):
        task = self.partial('x', GIB, GIB)
        files = [self.file('moved.mkv', progress=1), self.file('live.mkv', size=GIB, progress=0)]
        self.files['x'] = files
        fresh = self.p._get_torrent_files(self.downloader, task.hash)
        self.p._evidence_cache['x'] = {'moved': {0}}
        self.assertEqual(self.p._sunk_bytes(task), 0)
        self.p._flush_sunk_resident()
        fresh[1].progress = 1
        self.assertEqual(self.p._sunk_bytes(task), GIB)
        with patch.object(self.p, 'save_data', wraps=self.p.save_data) as save:
            self.p._flush_sunk_resident()
            self.p._flush_sunk_resident()
            save.assert_called_once_with('sunk_resident_cache', {'qb': {}})

    def test_bounded_snapshot_reads_cache_without_adding_scan_table(self):
        task = self.partial('x')
        self.p.data['sunk_resident_cache'] = {'qb': {'x': self.entry(
            task, completed=task.completed, paths=list(self.p._session_paths(task)), resident=0)}}
        self.assertEqual(len(self.p.SCAN_TABLES), 20)
        self.assertEqual(len(set(self.p.SCAN_TABLES)), 20)
        snapshot = self.p._build_scan_snapshot(self.clock.time() + 8)
        with patch.object(self.p, 'get_data', side_effect=AssertionError), patch.object(self.p, 'save_data', side_effect=AssertionError):
            self.assertEqual(self.p._resident_bytes_with_status(task, scan_snapshot=snapshot), (0, True))
            self.assertEqual(self.p._owned_paused_sunk_inventory([task], scan_snapshot=snapshot), (0, 0, 0))
            self.assertFalse(self.p._sunk_resident_dirty)

    def test_bounded_snapshot_rejects_late_or_failed_cache_read(self):
        def read(fn, deadline, table):
            if table == 'sunk_resident_cache':
                if failed:
                    raise OSError
                self.clock.sleep(9)
            return {}

        for failed in (False, True):
            with self.subTest(failed=failed), patch.object(self.p, '_bounded_rpc', side_effect=read):
                self.assertIsNone(self.p._build_scan_snapshot(self.clock.time() + 8))

    def test_legacy_local_probe_and_foreign_scopes(self):
        tasks = [self.partial(key, GIB) for key in ('old', 'local', 'foreign', 'probe', 'stale')]
        stamp = tasks[0].added_on
        self.p.data['threshold_paused_owners'] = {'qb': {'local': stamp, 'stale': stamp - 1}, 'qb2': {'foreign': stamp}}
        self.p.data['probe_paused'] = {'qb': {'probe': self.entry(tasks[3])}}
        result = self.p._owned_paused_sunk_inventory(tasks, paused_hashes={'local', 'old', 'foreign', 'stale'})
        self.assertEqual(result, (3 * GIB, 5 * GIB, 3))

    def test_upper_bound_includes_ready_and_zero_resident_positive_progress_only(self):
        task = self.partial('big', GIB, 110 * GIB)
        zero = self.sized('zero', 500)
        other = self.partial('other', GIB, 500 * GIB)
        self.owned(task, zero)
        self.p._get_torrent_files(self.downloader, task.hash)
        self.p._evidence_cache['big'] = {'moved': {0}}
        self.assertEqual(self.p._owned_paused_sunk_inventory([task, zero, other], upper_bound=True),
                         (task.size, task.size + GIB, 1))

    def test_unverified_probe_ignores_resident_cache_during_formal_selection(self):
        task = self.partial('probe')
        self.p.data['probe_paused'] = {'qb': {task.hash: self.entry(task)}}
        self.p.data['sunk_resident_cache'] = {'qb': {task.hash: self.entry(
            task, completed=task.completed, paths=list(self.p._session_paths(task)), resident=0)}}
        self.assertEqual(self.p._owned_paused_sunk_inventory([task])[0], 0)
        self.assertEqual(self.p._owned_paused_sunk_inventory([task], conservative_unverified_probe=True)[0], task.completed)

    def test_high_sunk_free_space_boundaries(self):
        for floor, soft in ((50, 120), (90, 150)):
            self.p._min_disk_space_threshold = floor
            for free, sunk, mode, high in ((soft - .01, 100, 'tight', True), (soft, 100, 'soft', True),
                                           (soft - .01, 99, 'soft', False), (soft, 99, 'normal', False)):
                with self.subTest(floor=floor, free=free, sunk=sunk):
                    state = self.p._disk_recovery_state(free, sunk * GIB, resumable_sunk=1)
                    self.assertEqual((state['mode'], state['high_sunk'], state['block_new']), (mode, high, mode == 'tight'))


class QuickRecoveryTests(RecoveryCase):
    def test_metadata_wait_excludes_new_guard_and_fallback_by_session(self):
        new, guard, paused, readded = [self.sized(key, 1) for key in ('new', 'guard', 'paused', 'readded')]
        self.owned(paused)
        self.guard_pause(guard)
        self.p.data['metadata_wait'] = {'qb': {'new': {}, 'guard': self.entry(guard), 'paused': self.entry(paused),
                                                'readded': dict(added_on=readded.added_on - 1)}}
        self.p.data['speed_ema_meta'] = {'qb': {'paused': self.entry(paused, ema=5)}}
        self.quick()
        self.downloader.start_torrents.assert_called_once_with(ids=['readded'])
        self.assertEqual(self.p._metadata_hashes, {new.hash, guard.hash, paused.hash})
        self.assertFalse(self.p._quick_paused_candidates(self.snapshot(), {}, set(), {}))

    def test_quota_full_without_exempt_candidates_avoids_qb(self):
        self.new('plain')
        self.full_quota()
        self.p.data['meta_admitted'] = {'qb': {'plain': dict(ts=self.clock.time() - 300)}}
        self.assertEqual(self.quick()['skip_reason'], 'quota')
        self.qbc.app_preferences.assert_not_called()
        self.p._get_free_space_gb.assert_not_called()

    def test_quota_full_skips_zero_guard_but_resumes_payload_and_releases_both_owners(self):
        zero = self.new('zero')
        small = self.partial('small', MIB)
        self.guard_pause(zero)
        self.guard_pause(small)
        self.owned(small)
        self.full_quota()
        self.assertEqual(self.quick()['started'], 1)
        self.downloader.start_torrents.assert_called_once_with(ids=['small'])
        self.assertFalse(self.p.data['threshold_paused'])
        self.assertFalse(self.p.data['threshold_paused_owners']['qb'])
        self.assertTrue(self.guard('zero')['guard_paused'])

    def test_quota_full_admits_recent_zero_metadata_fallback(self):
        ready = self.sized('ready', 1, time_active=123)
        self.owned(ready)
        self.p.data['speed_ema_meta'] = {'qb': {'ready': self.entry(ready, ema=4)}}
        self.p.data['meta_admitted'] = {'qb': {'ready': self.entry(ready)}}
        self.full_quota()
        self.assertEqual(self.quick()['started'], 1)
        self.assertFalse(self.p.data['meta_admitted']['qb'])
        self.assertEqual(len(self.p.data['admission_times']['qb']), self.p.MAX_ADD_STOPPED_ADMIT_PER_RUN)

    def test_oversize_plain_spends_no_check_and_cannot_fall_back(self):
        tasks = [self.partial(str(i), 20 * GIB, 50 * GIB) for i in range(8)]
        self.owned(*tasks)
        self.p.data['speed_ema_meta'] = {'qb': {t.hash: self.entry(t, ema=10) for t in tasks}}
        stats = self.quick()
        self.assertEqual((stats['quick_recovery_oversize_skipped'], stats['rejected']['budget']), (8, 8))
        self.assertEqual(stats['checked'], 0)
        self.qbc.torrents_files.assert_not_called()
        self.downloader.start_torrents.assert_not_called()

    def test_hash_order_rotates_across_all_guards_and_session_backoff(self):
        tasks = [self.seq(key) for key in 'edcab']
        self.owned(*tasks)
        for task in tasks:
            self.guard_pause(task)
            self.files[task.hash] = []
        order = []
        for _ in range(6):
            stats = self.quick()
            self.assertEqual(stats['quick_recovery_seq_probed'], 1)
            order.append(self.p._quick_recovery_pack_cursors['qb'])
            self.clock.sleep(60)
        self.assertEqual(order, list('abcdea'))
        self.assertFalse(self.p.data.get('add_stopped_backoff'))
        self.assertEqual(self.p._quick_recovery_fail_until['qb']['a'], (tasks[0].added_on, self.clock.time() + 240))

    def test_five_fit_failures_reserve_sixth_check_for_sequential_guard(self):
        tasks = [self.partial(f'fit{i}', 5 * GIB, GIB) for i in range(7)]
        for task in tasks:
            self.files[task.hash] = []
        seq = self.seq('series')
        self.guard_pause(seq)
        self.owned(*tasks)
        stats = self.quick()
        self.assertEqual((stats['checked'], stats['quick_recovery_seq_probed'], stats['started']), (6, 1, 1))
        self.assertEqual(self.p._spool_reserved, 6 * GIB)
        self.downloader.start_torrents.assert_called_once_with(ids=['series'])

    def test_small_guards_respect_remaining_checks_before_sequential_probe(self):
        seq = self.seq('seq')
        self.owned(seq)
        for key in ('small1', 'small2', 'small3'):
            task = self.partial(key, MIB)
            self.guard_pause(task)
            self.files[key] = []
        original = self.p._quick_refill_locked

        def already_checked(stats, deadline):
            stats['checked'] = 4
            return original(stats, deadline)

        self.p._quick_refill_locked = already_checked
        stats = self.quick()
        self.assertEqual((stats['checked'], stats['quick_recovery_seq_probed']), (6, 1))
        self.downloader.start_torrents.assert_called_once_with(ids=['seq'])

    def test_fit_becomes_sequential_after_budget_shrinks(self):
        first = self.partial('first', 40 * GIB, 12 * GIB)
        seq = self.seq('seq', 10 * GIB, 15 * GIB)
        self.owned(first, seq)
        self.guard_pause(first)
        stats = self.quick()
        self.assertEqual((stats['started'], stats['quick_recovery_seq_probed']), (2, 1))
        self.assertEqual(self.p._spool_reserved, 18 * GIB)

    def test_probe_owned_sunk_recovers_from_sample_without_threshold_release(self):
        task = self.partial('probe', num_complete=0)
        self.p.data['probe_paused'] = {'qb': {'probe': self.entry(task)}}
        self.p.data['probe_speed_meta'] = {'qb': {'probe': self.entry(task, speed=.20)}}
        with patch.object(self.p, '_release_threshold_owner', side_effect=AssertionError):
            stats = self.quick()
        self.assertEqual(stats['quick_sunk_recovery_started'], 1)
        self.assertFalse(self.p.data['probe_paused']['qb'])

    def test_failure_backoff_blocks_hot_probe_bypass_and_expires_on_readd(self):
        task = self.partial('p')
        self.p.data['probe_paused'] = {'qb': {'p': self.entry(task)}}
        self.p.data['probe_speed_meta'] = {'qb': {'p': self.entry(task, speed=10)}}
        self.downloader.refused.add('p')
        self.assertEqual(self.quick()['checked'], 1)
        self.clock.sleep(60)
        self.assertEqual(self.quick()['checked'], 0)
        task.added_on += 1
        self.p.data['probe_paused']['qb']['p'] = self.entry(task)
        self.downloader.refused.clear()
        self.clock.sleep(60)
        self.assertEqual(self.quick()['started'], 1)
        self.assertFalse(self.p._quick_recovery_fail_until['qb'])

    def test_tight_anti_idle_flips_immediately_after_sequential_success(self):
        seq = self.seq('seq', 100 * GIB)
        self.owned(seq)
        self.new('ordinary')
        self.guard_pause(self.new('zero'))
        self.guard_pause(self.partial('escaped', MIB))
        self.escaped(self.torrents['escaped'])
        stats = self.quick()
        self.assertEqual(stats['disk_recovery']['resumable_sunk'], 0)
        self.assertTrue(stats['disk_recovery']['block_new'])
        self.downloader.start_torrents.assert_called_once_with(ids=['seq'])

    def test_soft_guard_and_new_share_one_slot_small_payload_is_independent(self):
        big = self.partial('big', 105 * GIB, 300 * GIB)
        self.owned(big)
        self.guard_pause(self.new('zero'))
        self.guard_pause(self.new('small', progress=.5, downloaded=GIB, completed=0))
        self.new('ordinary')
        stats = self.quick(200)
        self.assertEqual((stats['quick_new_started'], stats['quick_new_start_bytes']), (1, 1000))
        self.assertEqual(self.downloader.start_torrents.call_args_list, [call(ids=['small']), call(ids=['zero'])])

    def test_path_conflict_does_not_count_as_resumable_sunk(self):
        conflicted = self.partial('conflict')
        self.owned(conflicted)
        self.new('free')
        original = self.p._path_conflict
        self.p._path_conflict = lambda paths, index, key: key == 'conflict' or original(paths, index, key)
        stats = self.quick()
        self.assertFalse(stats['disk_recovery']['block_new'])
        self.downloader.start_torrents.assert_called_once_with(ids=['free'])

    def test_sunk_all_moved_queues_shell_without_new_backoff(self):
        self.sample(70)
        task = self.partial('moved')
        self.owned(task)
        self.p._evidence_cache[task.hash] = dict(media={0}, moved={0}, side_blocked=False, backlog=False)
        self.p._quick_mode = True
        with patch.object(self.p, '_upload_blocked', return_value=False), patch.object(self.p, '_queue_moved_shell') as queue:
            self.assertFalse(self.p._start_guarded(self.downloader, task, paused_by_plugin={task.hash}, sunk_recovery=True))
        queue.assert_called_once_with(task, 'quick')
        self.assertFalse(self.p._backoff_entries())
        plain = self.new('plain_moved')
        self.p._evidence_cache[plain.hash] = dict(media={0}, moved={0}, side_blocked=False, backlog=False)
        with patch.object(self.p, '_upload_blocked', return_value=False), patch.object(self.p, '_queue_moved_shell') as queue:
            self.assertFalse(self.p._start_guarded(self.downloader, plain, sunk_recovery=False))
        queue.assert_called_once_with(plain, 'quick')
        self.assertEqual(self.p._backoff_entries()['plain_moved']['reason'], 'all_moved')


class MainRoundDualQuotaTests(RecoveryCase):
    def test_high_sunk_soft_and_tight_anti_idle_cap_new_at_two_across_drain_refill_and_probes(self):
        for mode_name, free_gb, sunk_left in (('soft', 200, 300), ('tight_anti_idle', 90, 300)):
            with self.subTest(mode=mode_name):
                self.setUp()
                big = self.partial('big', 105 * GIB, sunk_left * GIB)
                self.owned(big)
                for i in range(6):
                    self.sized(f'n{i}', 1)
                self.budget(free_gb - 50)
                self.p._get_free_space_gb.return_value = free_gb
                self.mock_tracker()
                self.schedule()
                started_new = [k for k in self.torrents if k.startswith('n') and self.torrents[k].state == 'downloading']
                self.assertEqual(len(started_new), 2)
                self.assertEqual(self.p._metrics['probe']['skip_reason'], 'disk_recovery')

        # 已用 1 个新坑时，普通与轻量试速均限 max_starts=1
        for backlog in (False, True):
            with self.subTest(lightweight=backlog):
                self.setUp()
                self.p.data['backlog_drain_state'] = {'qb': backlog}
                big = self.partial('big', 105 * GIB, 300 * GIB)
                self.owned(big)
                self.sized('only_one', 2)
                # 仅 1 个新种在正式窗口，另 3 个走试速（预算足够但仅剩 1 个新坑）
                for i in range(3):
                    self.sized(f'p{i}', 2)
                self.budget(150)
                self.p._get_free_space_gb.return_value = 200
                self.mock_tracker()
                # 让主轮通过 _probe_new_torrents(max_starts=1) 实测限流
                self.p._metrics = self.metrics()
                self.p._probe_new_torrents(
                    self.downloader, [self.torrents[f'p{i}'] for i in range(3)], {}, set(), '【测试】',
                    disk_available=50 * GIB, occupied=set(), lightweight=backlog,
                    deadline=self.clock.time() + 20, max_starts=1)
                self.assertEqual(self.p._metrics['probe']['started'], 1)
                self.p._metrics = self.metrics()
                self.p._probe_new_torrents(
                    self.downloader, [self.torrents[f'p{i}'] for i in range(3)], {}, set(), '【测试】',
                    disk_available=50 * GIB, occupied=set(), lightweight=backlog,
                    deadline=self.clock.time() + 20, max_starts=0)
                self.assertEqual(self.p._metrics['probe']['skip_reason'], 'disk_recovery')
                self.assertEqual(self.p._metrics['probe']['started'], 0)

    def test_low_replacement_cannot_swap_past_high_sunk_cap(self):
        low = self.sized('low', 12, state='downloading', dlspeed=int(0.1 * MIB), time_active=3600, downloaded=100)
        n1 = self.sized('n1', 2)
        n2 = self.sized('n2', 2)
        n3 = self.sized('n3', 10)
        self.p.data['probed_seeders'] = {'qb': {'n3': self.entry(n3, source='tracker', seeders=5)}}
        items = [('low', 12 * GIB, 0.2), ('n1', 2 * GIB, 5.0), ('n2', 2 * GIB, 5.0), ('n3', 10 * GIB, 20.0)]
        info = {
            'low': (low, 12 * GIB, 0.1, True, 12 * GIB, None),
            'n1': (n1, 2 * GIB, 5.0, False, 2 * GIB, None),
            'n2': (n2, 2 * GIB, 5.0, False, 2 * GIB, None),
            'n3': (n3, 10 * GIB, 20.0, False, 10 * GIB, None),
        }
        start_paths = {k: [str(self.root / f'{k}.mkv')] for k in ('n1', 'n2', 'n3')}
        swap = self.p._low_replacement(
            {'low'}, {'low', 'n1', 'n2'}, items, info, 5 * GIB, set(), {'n3'}, {'n1', 'n2', 'n3'},
            0, start_paths, lambda _: True, recovery_mode='soft', block_new=False, max_new_slots=2)
        self.assertIsNone(swap)

    def test_independent_dual_quotas_counterexamples(self):
        # 反例1：300s 滚动额度已满（15/15），meta_exempt READY 托管任务仍可启动
        ready = self.sized('ready', 2)
        self.owned(ready)
        self.p.data['meta_admitted'] = {'qb': {'ready': self.entry(ready)}}
        self.full_quota()
        self.budget(30)
        self.schedule()
        self.assertEqual(ready.state, 'downloading')
        self.assertFalse(self.p.data['meta_admitted']['qb'])

        # 反例2：高沉没 soft 两条 READY 占满 2 个新坑，已有沉没 _probe_owned 半成品仍可恢复
        self.setUp()
        big = self.partial('big', 105 * GIB, 300 * GIB)
        self.owned(big)
        for i in range(3):
            self.sized(f'new{i}', 2)
        sunk_probe = self.partial('sunk_probe', 2 * GIB, 2 * GIB)
        self.p.data['probe_paused'] = {'qb': {'sunk_probe': self.entry(sunk_probe)}}
        self.budget(150)
        self.p._get_free_space_gb.return_value = 200
        self.mock_tracker()
        self.schedule()
        started_plain = [k for k in ('new0', 'new1', 'new2') if self.torrents[k].state == 'downloading']
        self.assertEqual(len(started_plain), 2)
        self.assertEqual(sunk_probe.state, 'downloading')
        self.assertFalse(self.p.data['probe_paused']['qb'])

    def test_pack_window_tiered_preflight_prioritizes_sunk_probe_pack(self):
        for quota, plain_count in ((1, 1), (15, 4)):
            with self.subTest(quota=quota, plain_count=plain_count):
                self.setUp()
                packs = []
                for i in range(plain_count):
                    p = self.sized(f'a_plain{i}', 80, seq_dl=True, content_path=str(self.root / f'a_plain{i}'))
                    self.files[p.hash] = [self.file(f'a_plain{i}/E{e}.mkv', size=2 * GIB) for e in range(8)]
                    packs.append(p)
                zprobe = self.seq('zprobe', 10 * GIB, 80 * GIB)
                self.p.data['probe_paused'] = {'qb': {'zprobe': self.entry(zprobe)}}
                packs.append(zprobe)
                ordered = self.p._pack_window(packs, 20 * GIB, quota, 0, set(), {}, set(), {'zprobe'})
                self.assertIn('zprobe', self.p._pack_preflights)
                self.assertEqual(len(self.p._pack_preflights), min(self.p.MAX_PACK_PREFLIGHTS, quota, len(packs)))
                if quota == 1:
                    self.assertEqual(self.p._pack_preflights, {'zprobe'})
                    self.assertEqual(ordered[0].hash, 'zprobe')

        # 主轮 tight 下 zprobe 优先预检折算启动并阻断普通新种
        self.setUp()
        big = self.partial('big', 105 * GIB, 300 * GIB)
        self.owned(big)
        for i in range(4):
            p = self.sized(f'a_pack{i}', 80, seq_dl=True, content_path=str(self.root / f'a_pack{i}'))
            self.files[p.hash] = [self.file(f'a_pack{i}/E{e}.mkv', size=2 * GIB) for e in range(8)]
        zprobe = self.seq('zprobe', 10 * GIB, 80 * GIB)
        self.p.data['probe_paused'] = {'qb': {'zprobe': self.entry(zprobe)}}
        plain = self.sized('plain_new', 2)
        self.budget(40)
        self.p._get_free_space_gb.return_value = 90
        self.schedule()
        self.assertEqual(zprobe.state, 'downloading')
        self.assertEqual(plain.state, 'stoppedDL')
        self.assertTrue(self.p._metrics['admission']['disk_recovery']['block_new'])

    def test_on_main_sunk_started_flips_block_new_across_all_paths(self):
        # 路径1：刚解锁 _recovering_hashes（不计入初始 resumable_sunk）启动沉没后翻转禁新
        big = self.partial('big', 105 * GIB, 300 * GIB)
        sunk_rec = self.partial('sunk_rec', 10 * GIB, 4 * GIB)
        self.owned(big, sunk_rec)
        plain = self.sized('plain', 2)
        self.p._recovering_hashes.add('sunk_rec')
        self.budget(40)
        self.p._get_free_space_gb.return_value = 90
        orig_drain = self.p._drain_select

        def unlock_and_select(*args, **kwargs):
            self.p._recovering_hashes.discard('sunk_rec')
            return orig_drain(*args, **kwargs)

        with patch.object(self.p, '_drain_select', side_effect=unlock_and_select):
            self.schedule()
        self.assertEqual(sunk_rec.state, 'downloading')
        self.assertEqual(plain.state, 'stoppedDL')
        self.assertTrue(self.p._metrics['admission']['disk_recovery']['block_new'])

        # 路径2：普通 refill 启 zprobe（沉没）后阻断后续 zznew
        self.setUp()
        big = self.partial('big', 105 * GIB, 300 * GIB)
        self.owned(big)
        zprobe = self.partial('zprobe', 5 * GIB, 3 * GIB)
        self.p.data['probe_paused'] = {'qb': {'zprobe': self.entry(zprobe)}}
        zznew = self.sized('zznew', 2)
        self.budget(40)
        self.p._get_free_space_gb.return_value = 90
        # 初始 window 为空触发 extra 补窗，补窗返回 [zprobe, zznew]
        calls = {'n': 0}
        orig_win = self.p._new_window

        def two_step_window(*args, **kwargs):
            calls['n'] += 1
            if calls['n'] == 1:
                return [], [], set(), 0
            return [zprobe, zznew], [], {'zprobe', 'zznew'}, 2

        with patch.object(self.p, '_new_window', side_effect=two_step_window):
            self.schedule()
        self.assertEqual(zprobe.state, 'downloading')
        self.assertEqual(zznew.state, 'stoppedDL')
        self.assertTrue(self.p._metrics['admission']['disk_recovery']['block_new'])

        # 路径3：动态禁新跳过 swap 替补时先释放预留，再成功恢复原任务 release
        self.setUp()
        big = self.partial('big', 105 * GIB, 300 * GIB)
        low = self.sized('low', 12, state='downloading', dlspeed=int(0.1 * MIB), time_active=3600, downloaded=100)
        sunk_rec = self.partial('sunk_rec', 10 * GIB, 4 * GIB)
        self.owned(big, sunk_rec)
        sub = self.sized('sub', 12)
        self.p.data['probed_seeders'] = {'qb': {'sub': self.entry(sub, source='tracker', seeders=5)}}
        self.p._recovering_hashes.add('sunk_rec')
        self.budget(18)
        self.p._get_free_space_gb.return_value = 68

        def fake_plan(*args, **kwargs):
            return dict(chosen={'low', 'sunk_rec'}, probe_hashes=set(), probe_reserve_bytes=0,
                        probe_reserve_slots=0, probe_reserve_checks=0)

        with patch.object(self.p, '_drain_select', side_effect=fake_plan), \
                patch.object(self.p, '_low_replacement', return_value=('low', 'sub')), \
                patch.object(self.p, '_low_session_valid', return_value=True):
            self.schedule()
        self.assertEqual(sunk_rec.state, 'downloading')
        self.assertEqual(sub.state, 'stoppedDL')
        self.assertEqual(low.state, 'downloading')
        self.assertTrue(self.p._metrics['admission']['disk_recovery']['block_new'])

    def test_start_bytes_metrics_count_confirmed_only_not_uncertain_or_promoted(self):
        ok = self.sized('ok', 2)
        unc = self.sized('unc', 3)
        self.downloader.timeout_after_start.add('unc')
        self.budget(40)
        self.schedule()
        self.assertEqual(self.p._metrics['admission']['new_start_bytes'], 2 * GIB)

        # 试速 uncertain 不计 probe_start_bytes；确认成功且转正的只计 probe_start_bytes，不重复计 new_start_bytes
        self.setUp()
        p_ok = self.sized('p_ok', 2, dlspeed=int(5 * MIB))
        p_unc = self.sized('p_unc', 3)
        self.downloader.timeout_after_start.add('p_unc')
        self.p._metrics = self.metrics()
        self.p._probe_new_torrents(
            self.downloader, [p_unc], {}, set(), '【试速】',
            disk_available=20 * GIB, occupied=set(), lightweight=True, deadline=self.clock.time() + 20)
        self.assertEqual(self.p._metrics['probe']['probe_start_bytes'], 0)

        self.next_round()
        self.p._metrics = self.metrics()
        self.mock_tracker(5)
        self.p._probe_new_torrents(
            self.downloader, [p_ok], {}, set(), '【试速】',
            disk_available=20 * GIB, occupied=set(), lightweight=True, deadline=self.clock.time() + 20)
        self.assertEqual(self.p._metrics['probe']['promoted'], 1)
        self.assertEqual(self.p._metrics['probe']['probe_start_bytes'], 2 * GIB)
        self.assertEqual(self.p._metrics['admission'].get('new_start_bytes', 0), 0)


class MagnetTwoPhaseAndEscapedTests(RecoveryCase):
    def test_metadata_free_gb_none_does_not_raise_and_pauses_active_metadl(self):
        meta = self.new('m1', state='metaDL', size=0, files=[])
        self.p._get_free_space_gb.return_value = None
        self.p._schedule_metadata(self.downloader, self.snapshot(), defer_if_sunk=True)
        self.assertEqual(meta.state, 'stoppedDL')
        self.assertTrue(self.p.data['metadata_wait']['qb']['m1']['paused'])

    def test_sequential_pack_discount_and_two_phase_magnet_defer_and_upper_bound(self):
        # 首次发现搬移 + READY 交接保守上界 max(base_sunk, size) 触发延迟阻断
        task = self.partial('big', 20 * GIB, 90 * GIB)
        self.owned(task)
        self.p._get_torrent_files(self.downloader, task.hash)
        self.p._evidence_cache['big'] = {'moved': {0}}
        # 实际 resident=0，但 upper_bound=max(0, size)=110 GiB -> 触发 high_sunk 延迟
        active_meta = self.new('m_run', state='metaDL', size=0, files=[])
        fresh_meta = self.new('m_new', state='stoppedDL', size=0, files=[])
        self.p._get_free_space_gb.return_value = 110
        self.p._schedule_metadata(self.downloader, self.snapshot(), defer_if_sunk=True)
        self.assertTrue(self.p._deferred_metadata_start)
        self.assertEqual(active_meta.state, 'stoppedDL')
        self.assertEqual(fresh_meta.state, 'stoppedDL')
        self.assertIn('m_run', self.p._deferred_magnets)
        self.assertIn('m_new', self.p._deferred_magnets)

        # Phase 2 在 block_auto_payload=True 时不启动磁力；在允许新种时启动且受 max_meta_starts 限制
        self.p._run_deferred_metadata_starts(self.downloader, self.snapshot(), block_auto_payload=True)
        self.assertEqual(fresh_meta.state, 'stoppedDL')
        started = self.p._run_deferred_metadata_starts(self.downloader, self.snapshot(), max_meta_starts=1)
        self.assertEqual(started, 1)
        self.assertEqual(sum(1 for t in (active_meta, fresh_meta) if t.state in ('downloading', 'metaDL')), 1)

    def test_free_space_drop_120_to_79_protects_running_metadl_on_weight_unknown_and_deadline(self):
        for reason in ('weight_unknown', 'deadline'):
            with self.subTest(reason=reason):
                self.setUp()
                sunk = self.partial('sunk', 60 * GIB, 10 * GIB)
                self.owned(sunk)
                meta = self.new('m_run', state='metaDL', size=0, files=[])
                # Phase 1 水位 120 GiB -> normal，不暂停在跑 metaDL
                self.p._get_free_space_gb.return_value = 120
                self.p._schedule_metadata(self.downloader, self.snapshot(), defer_if_sunk=True)
                self.assertEqual(meta.state, 'metaDL')
                # 主轮水位骤降到 79 GiB，同时触发早退
                self.budget(29)  # 50 + 29 = 79 GiB
                if reason == 'weight_unknown':
                    running = self.sized('run_unk', 5, state='downloading')
                    self.files['run_unk'] = []
                    self.schedule()
                else:
                    with patch.object(self.p, '_occupied_paths', return_value=None):
                        self.schedule()
                self.assertEqual(meta.state, 'stoppedDL')
                self.assertEqual(self.p._metrics['probe']['skip_reason'], reason)

    def test_21_ready_magnets_preserve_21st_owner_and_no_double_exhausted_metric(self):
        now = self.clock.time()
        waiting = {}
        for i in range(21):
            t = self.sized(f'r{i:02}', 1)
            waiting[t.hash] = dict(first=now - 100, attempts=0, paused=True, until=now - 10 + i, added_on=t.added_on)
        ex = self.new('ex', state='stoppedDL', size=0, files=[])
        waiting['ex'] = dict(first=now - 50 * 3600, attempts=6, paused=True, exhausted=True,
                             until=now + 3600, added_on=ex.added_on)
        sunk = self.partial('sunk', 60 * GIB, 10 * GIB)
        self.owned(sunk)
        self.p.data['metadata_wait'] = {'qb': waiting}
        self.p._get_free_space_gb.return_value = 100
        self.p._schedule_metadata(self.downloader, self.snapshot(), defer_if_sunk=True)
        self.assertIn('r20', self.p.data['metadata_wait']['qb'])
        self.assertIn('r20', self.p._metadata_hashes)
        self.assertEqual(self.p._metrics['admission']['exhausted_magnets_48h'], 1)
        # 独立 Phase 2 不丢第 21 个归属且不翻倍 exhausted_magnets_48h
        self.p._run_deferred_metadata_starts(self.downloader, self.snapshot(), max_meta_starts=1)
        self.assertIn('r20', self.p.data['metadata_wait']['qb'])
        self.assertIn('r20', self.p._metadata_hashes)
        self.assertEqual(self.p._metrics['admission']['exhausted_magnets_48h'], 1)

    def test_active_elapsed_accumulates_across_temp_pauses_and_low_disk_keeps_attempts(self):
        meta = self.new('m1', state='metaDL', size=0, files=[])
        self.p._get_free_space_gb.return_value = 150
        self.p._schedule_metadata(self.downloader, self.snapshot())
        # 运行 500s 后被临时暂停（deferred）
        self.clock.sleep(500)
        entry = self.p.data['metadata_wait']['qb']['m1']
        self.assertTrue(self.p._pause_metadata(self.downloader, meta, entry, deferred=True))
        self.assertAlmostEqual(entry['active_elapsed'], 500, delta=1)
        self.assertEqual(entry['attempts'], 0)
        # 恢复后再跑 405s -> 累计 905s >= 900s，触发 attempts=1 并清零 active_elapsed
        meta.state = 'metaDL'
        entry['paused'] = False
        entry['since'] = self.clock.time()
        self.clock.sleep(405)
        self.p._schedule_metadata(self.downloader, self.snapshot())
        entry = self.p.data['metadata_wait']['qb']['m1']
        self.assertEqual(meta.state, 'stoppedDL')
        self.assertEqual(entry['attempts'], 1)
        self.assertEqual(entry['active_elapsed'], 0)
        # low_disk 时即使超 900s 也不递增 attempts
        meta.state = 'metaDL'
        entry['paused'] = False
        entry['since'] = self.clock.time() - 1000
        self.p._get_free_space_gb.return_value = 20
        self.p._schedule_metadata(self.downloader, self.snapshot())
        entry = self.p.data['metadata_wait']['qb']['m1']
        self.assertEqual(meta.state, 'stoppedDL')
        self.assertEqual(entry['attempts'], 1)

    def test_metadata_timeout_recheck_confirms_stop_on_meta_and_metadl_and_clears_uncertain(self):
        # 1) MetadataReceived 自动停止回查确认成功
        m_stop = self.new('m_stop', state='stoppedDL', size=0, files=[])
        self.p._qb_stop_on_metadata = True
        self.downloader.start_torrents.side_effect = lambda ids=None: (
            setattr(m_stop, 'size', 2 * GIB) or setattr(m_stop, 'state', 'stoppedDL') or False)
        self.assertTrue(self.p._start_guarded(self.downloader, m_stop, metadata=True))
        self.assertFalse(self.p._uncertain_start)
        self.assertEqual(len(self.p.data['admission_times']['qb']), 1)
        self.assertIn('m_stop', self.p.data['meta_admitted']['qb'])

        # 2) metaDL 超时回查确认成功，且观察到 metaDL 时清除 uncertain_start
        self.setUp()
        m_dl = self.new('m_dl', state='stoppedDL', size=0, files=[])
        self.downloader.start_torrents.side_effect = lambda ids=None: (
            setattr(m_dl, 'state', 'metaDL') or False)
        self.assertTrue(self.p._start_guarded(self.downloader, m_dl, metadata=True))
        self.assertFalse(self.p._uncertain_start)
        self.p.data['metadata_wait'] = {'qb': {'m_dl': dict(
            first=self.clock.time(), attempts=0, paused=False, added_on=m_dl.added_on, uncertain_start=True)}}
        self.p._get_free_space_gb.return_value = 150
        self.p._schedule_metadata(self.downloader, self.snapshot())
        self.assertNotIn('uncertain_start', self.p.data['metadata_wait']['qb']['m_dl'])

    def test_meta_admitted_ts_binds_record_admission_and_rechecks_300s_boundary(self):
        m = self.new('m', state='stoppedDL', size=0, files=[])
        admit_ts = self.clock.time()
        self.assertTrue(self.p._start_guarded(self.downloader, m, metadata=True))
        self.assertEqual(self.p.data['meta_admitted']['qb']['m']['ts'], admit_ts)
        self.assertEqual(self.p.data['meta_admitted']['qb']['m']['ts'], self.p._last_admission_ts)

        # 299s 进门 + 核验耗时 3s = 302s 跨界，满额时在 L8618 紧邻预扣费复核拦截
        self.next_round()
        ready = self.sized('ready', 2)
        self.owned(ready)
        self.p.data['meta_admitted'] = {'qb': {'ready': dict(added_on=ready.added_on, ts=self.clock.time() - 299)}}
        self.full_quota()
        orig_blocked = self.p._upload_blocked

        def slow_check(*args, **kwargs):
            self.clock.sleep(3)
            return orig_blocked(*args, **kwargs)

        with patch.object(self.p, '_upload_blocked', side_effect=slow_check):
            self.assertFalse(self.p._start_guarded(self.downloader, ready, paused_by_plugin={'ready'}))
        self.assertEqual(self.p._last_start_reason, 'quota')

    def test_meta_escaped_reclaim_lifecycle_three_rounds_sprint_no_waiting_guard_and_moved_drop(self):
        # 0 / 1 / 255 MiB 连续三轮 tight 禁新（含冲刺 87.5%/93.75% 排除 sprint/forced 与 no_waiting 不早退）
        for label, size_bytes, prog in (('zero', 2 * GIB, 0.0), ('1mib', 1 * MIB + 128 * 1024, 0.875),
                                        ('255mib', 272 * MIB, 0.9375)):
            with self.subTest(case=label):
                self.setUp()
                sunk_hold = self.partial('sunk_hold', 60 * GIB, 200 * GIB)
                sunk_live = self.partial('sunk_live', 10 * GIB, 4 * GIB, state='downloading', dlspeed=int(5 * MIB))
                self.owned(sunk_hold)
                done_bytes = int(size_bytes * prog)
                esc = self.new('esc', state='downloading', size=size_bytes, progress=prog,
                               downloaded=done_bytes, completed=done_bytes, amount_left=size_bytes - done_bytes,
                               files=[self.file('esc.mkv', size=size_bytes, progress=prog)])
                self.p.data['metadata_wait'] = {'qb': {'esc': dict(first=self.clock.time() - 60, attempts=0,
                                                                   paused=False, added_on=esc.added_on)}}
                self.p.data['backlog_drain_state'] = {'qb': False}
                self.p._collect_escaped_metadata(self.snapshot())
                self.assertIn('esc', self.p.data['meta_escaped_reclaim']['qb'])
                # Round 1: tight（含冲刺且无新种），必须回收暂停 esc
                self.budget(29)  # 79 GiB
                self.schedule()
                self.assertEqual(esc.state, 'stoppedDL')
                self.assertTrue(self.p.data['meta_escaped_reclaim']['qb']['esc']['paused'])
                # Round 2: tight 下 esc 保持禁新
                self.next_round(60)
                self.budget(29)
                self.schedule()
                self.assertEqual(esc.state, 'stoppedDL')
                # Round 3: normal 轮启失败不清除标记 -> 次轮 tight 再次禁新
                self.next_round(60)
                self.downloader.refused.add('esc')
                self.budget(150)
                self.schedule()
                self.assertIn('esc', self.p.data['meta_escaped_reclaim']['qb'])
                self.next_round(60)
                self.downloader.refused.clear()
                self.owned(sunk_hold, esc)
                self.budget(29)
                self.schedule()
                self.assertEqual(esc.state, 'stoppedDL')
                self.assertEqual(sunk_live.state, 'downloading')

        # 无等待任务(not paused and not window) 时，tight 下在跑 esc 不得触发 no_waiting 早退
        self.setUp()
        sunk_probe = self.partial('sunk_probe', 60 * GIB, 200 * GIB)
        self.p.data['probe_paused'] = {'qb': {'sunk_probe': self.entry(sunk_probe)}}
        sunk_live = self.partial('sunk_live', 10 * GIB, 4 * GIB, state='downloading', dlspeed=int(5 * MIB))
        esc_nw = self.new('esc_nw', state='downloading', size=2 * GIB, progress=0.0,
                          downloaded=0, completed=0, amount_left=2 * GIB,
                          files=[self.file('esc_nw.mkv', size=2 * GIB, progress=0.0)])
        self.escaped(esc_nw, paused=False)
        self.p.data['backlog_drain_state'] = {'qb': False}
        self.budget(29)
        self.schedule()
        self.assertEqual(esc_nw.state, 'stoppedDL')
        self.assertNotEqual(self.p._metrics['probe'].get('skip_reason'), 'no_waiting')

        # guard 移交、快轮延后、搬移后驻留跌破 256 MiB 拦截
        self.setUp()
        sunk = self.partial('sunk', 60 * GIB, 10 * GIB)
        self.owned(sunk)
        esc_g = self.partial('esc_g', 300 * MIB, 100 * MIB)
        self.escaped(esc_g, paused=False)
        self.guard_pause(esc_g)
        self.p._evidence_cache['esc_g'] = dict(media={0}, moved={0}, side_blocked=False, backlog=False)
        self.p._recheck_upload_guard_paused(self.downloader, self.snapshot())
        self.assertTrue(self.p.data['meta_escaped_reclaim']['qb']['esc_g']['paused'])
        # 搬移后实际驻留跌破 256 MiB：_try_start 在 block_escaped_reclaim=True 下拦截
        self.sample(70)
        f0 = self.file('a.mkv', size=300 * MIB, progress=1, priority=0)
        f1 = self.file('b.mkv', size=100 * MIB, progress=0.1)
        f0.index, f1.index = 0, 1
        self.files['esc_g'] = [f0, f1]
        self.p._get_torrent_files(self.downloader, 'esc_g', force_refresh=True)
        self.p._evidence_cache['esc_g'] = dict(media={0, 1}, moved={0}, side_blocked=False, backlog=False)
        with patch.object(self.p, '_upload_blocked', return_value=False), \
                patch.object(self.p, '_skip_moved_files_verified', return_value=True):
            self.assertFalse(self.p._start_guarded(
                self.downloader, esc_g, paused_by_plugin={'esc_g'}, block_escaped_reclaim=True))
            self.assertEqual(self.p._last_start_reason, 'disk_recovery')
            self.assertEqual(self.p._last_start_detail, 'escaped_reclaim_blocked')

        # 256 MiB 真沉没放行
        self.setUp()
        sunk = self.partial('sunk', 60 * GIB, 10 * GIB)
        real_sunk = self.partial('real_sunk', 256 * MIB, 2 * GIB)
        self.owned(sunk, real_sunk)
        self.escaped(real_sunk, paused=True)
        self.p._get_torrent_files(self.downloader, 'real_sunk', force_refresh=True)
        self.p._evidence_cache['real_sunk'] = dict(media={0}, moved=set(), side_blocked=False, backlog=False)
        self.budget(29)
        self.schedule()
        self.assertEqual(real_sunk.state, 'downloading')
        self.assertNotIn('real_sunk', self.p.data['meta_escaped_reclaim']['qb'])

    def test_user_resumed_escaped_releases_ownership_at_three_snapshots_and_preserves_unconfirmed_pending(self):
        def setup_escaped(with_owner=True, pending_escaped=True):
            self.setUp()
            t = self.partial('esc', 10 * MIB, 2 * GIB, state='downloading')
            self.escaped(t, paused=with_owner)
            if with_owner:
                self.owned(t)
                self.guard_pause(t)
                self.p.data['spool_paused'] = {'qb': ['esc']}
            self.p.data['threshold_pause_pending'] = {'qb': {'esc': dict(
                ts=self.clock.time(), added_on=t.added_on, yield_pause=False,
                **({'meta_escaped': True} if pending_escaped else {}))}}
            return t

        # 1) 快轮 8s/9s deadline 早退前仍立即释放归属
        setup_escaped(with_owner=True, pending_escaped=True)
        self.sample(70)
        self.p._get_free_space_gb.return_value = 70
        orig_get = self.downloader.get_torrents

        def slow_get(*args, **kwargs):
            res = orig_get(*args, **kwargs)
            self.clock.sleep(9)
            return res

        with patch.object(self.downloader, 'get_torrents', side_effect=slow_get):
            self.assertEqual(self.p.quick_refill(), 0)
        self.assertFalse(self.p.data['threshold_paused'])
        self.assertFalse(self.p.data['spool_paused']['qb'])
        self.assertFalse(self.guard('esc').get('guard_paused'))
        self.assertNotIn('esc', self.p.data['threshold_pause_pending']['qb'])

        # 2) 无确认归属在途 meta_escaped pending 与普通 pending 均不误动
        setup_escaped(with_owner=False, pending_escaped=True)
        self.p._release_active_escaped_ownership(self.snapshot())
        self.assertIn('esc', self.p.data['threshold_pause_pending']['qb'])

        setup_escaped(with_owner=True, pending_escaped=False)
        self.p._release_active_escaped_ownership(self.snapshot())
        self.assertIn('esc', self.p.data['threshold_pause_pending']['qb'])

        # 3) refresh(L2113) 释放旧阈值归属后，用户随后手动暂停不会被误恢复
        t = setup_escaped(with_owner=True, pending_escaped=True)
        self.p._release_active_escaped_ownership(self.snapshot())
        self.assertFalse(self.p.data['threshold_paused'])
        t.state = 'stoppedDL'
        self.budget(40)
        self.schedule()
        self.assertEqual(t.state, 'stoppedDL')

    def test_checking_and_allocating_preserve_metadata_guard_and_spool_states(self):
        for st in ('checkingDL', 'checkingResumeData', 'allocating'):
            with self.subTest(state=st):
                self.setUp()
                t = self.partial('chk', 10 * GIB, 2 * GIB, state=st)
                self.owned(t)
                self.guard_pause(t)
                self.p.data['metadata_wait'] = {'qb': {'chk': dict(first=self.clock.time(), attempts=0,
                                                                   paused=True, added_on=t.added_on)}}
                self.p.data['spool_paused'] = {'qb': ['chk']}
                self.p._enable_spool_guard = True
                self.p._spool_frozen = False
                self.p._spool_admit_bytes = 50 * GIB
                self.p._get_free_space_gb.return_value = 150
                self.p._schedule_metadata(self.downloader, self.snapshot())
                self.p._recheck_upload_guard_paused(self.downloader, self.snapshot())
                self.p._apply_spool_guard(self.downloader, self.snapshot())
                self.assertIn('chk', self.p.data['metadata_wait']['qb'])
                self.assertTrue(self.guard('chk')['guard_paused'])
                self.assertIn('chk', self.p.data['spool_paused']['qb'])

    def test_spool_thaw_ready_handoff_try_start_clear_and_spool_guard_session_and_zero_budget(self):
        # 1) spool 解冻后 spool_paused_ready 交接，正式恢复 _try_start 清 spool_paused
        self.sample(150)
        t = self.sized('sp', 2, state='stoppedDL')
        self.owned(t)
        self.p.data['spool_paused'] = {'qb': ['sp']}
        self.p.data['metadata_wait'] = {'qb': {'sp': dict(first=self.clock.time(), attempts=0,
                                                          paused=False, added_on=t.added_on)}}
        self.p._enable_spool_guard = True
        self.p._spool_frozen = False
        self.p._spool_admit_bytes = 50 * GIB
        self.p._get_free_space_gb.return_value = 150
        self.p._schedule_metadata(self.downloader, self.snapshot())
        self.assertNotIn('sp', self.p.data['metadata_wait']['qb'])
        self.assertIn('sp', self.p.data['threshold_paused'])
        self.assertTrue(self.p._start_guarded(self.downloader, t, paused_by_plugin={'sp'}))
        self.assertNotIn('sp', self.p.data['spool_paused']['qb'])

        # 2) _apply_spool_guard 跨会话复核剔除旧会话 tracked
        self.setUp()
        readded = self.sized('re', 2, state='stoppedDL')
        self.p.data['threshold_paused'] = ['re']
        self.p.data['threshold_paused_owners'] = {'qb': {'re': readded.added_on - 10}}
        self.p.data['spool_paused'] = {'qb': ['re']}
        self.p._enable_spool_guard = True
        self.p._spool_frozen = False
        self.p._spool_admit_bytes = 50 * GIB
        self.p._apply_spool_guard(self.downloader, self.snapshot())
        self.assertNotIn('re', self.p.data['spool_paused']['qb'])

        # 3) _apply_spool_guard 零预算(frozen=False, admit=0)时活跃下载任务释放 spool_paused 与 threshold_paused
        self.setUp()
        act = self.sized('act', 2, state='downloading')
        self.owned(act)
        self.p.data['spool_paused'] = {'qb': ['act']}
        self.p._enable_spool_guard = True
        self.p._spool_frozen = False
        self.p._spool_admit_bytes = 0
        with patch.object(self.p, '_refresh_spool'):
            self.p._apply_spool_guard(self.downloader, self.snapshot())
        self.assertNotIn('act', self.p.data['spool_paused']['qb'])
        self.assertNotIn('act', self.p.data['threshold_paused'])


class DisklessShellCleanV11216Tests(SchedulingReplay):
    PHASE_KEYS = {'files', 'local', 'history', 'status', 'toctou', 'delete'}

    def setUp(self):
        super().setUp()
        self.p = self.plugin
        self.p._enabled = True
        self.p._enable_diskless_shell_clean = True
        self.p._diskless_shell_clean_cross_version = False
        self.library = self.root / 'library'
        self.library.mkdir()
        (self.library / '分类').mkdir()  # 根目录是空的表示挂载断开
        self.p.DISKLESS_TARGET_ROOTS = (str(self.library),)
        self.downloads.get_by_hash.side_effect = lambda key: Obj(download_hash=key, tmdbid=42)
        self.metrics()

    def completed(self, key, name='Show.S01E01.mkv', *, completion_offset=7200):
        t = self.new(key, state='pausedUP', progress=1, files=[self.file(name, progress=1)])
        t.completion_on = self.clock.time() - completion_offset
        dest = self.library / name
        if not dest.exists():
            dest.write_bytes(bytes(1000))
        self.rows.append(self.row(name, dest=str(dest), tmdbid=42, seasons='S01', episodes='E01'))
        return t

    def test_toctou_aborts_on_media_drift_replacement_blocked_keep_and_completion_drift(self):
        # 1) Step A: refreshed_media 进度跌落 25% / 缺失 / priority=0
        for variant in ('progress_drop', 'missing_media', 'priority_zero'):
            with self.subTest(step_a=variant):
                self.setUp()
                t = self.completed('a1')
                orig_ready = self.p._files_ready_known
                calls = {'n': 0}

                def drift_files(dl, key, **kw):
                    calls['n'] += 1
                    ok, fls = orig_ready(dl, key, **kw)
                    if calls['n'] == 2:
                        if variant == 'progress_drop':
                            f = copy(fls[0]); f.progress = 0.25
                            return True, [f]
                        if variant == 'missing_media':
                            return True, [self.file('readme.nfo', progress=1)]
                        f = copy(fls[0]); f.priority = 0
                        return True, [f]
                    return ok, fls

                with patch.object(self.p, '_files_ready_known', side_effect=drift_files):
                    self.assertEqual(self.p._clean_diskless_completed_shells(self.downloader, [t], 'qb'), 0)
                self.qbc.torrents_delete.assert_not_called()
                self.assertEqual(self.p._metrics['admission']['diskless_shell_clean']['toctou_aborted'], 1)

        # 2) Step C: 二次本地检查后新增 replacement_blocked（清内存缓存生效）
        self.setUp()
        t = self.completed('a1')
        self.p._schedule_tables['replacement_blocked'] = {'qb': {}}
        orig_local = self.p._local_files
        local_calls = {'n': 0}

        def inject_blocked(*args, **kwargs):
            local_calls['n'] += 1
            if local_calls['n'] == 2:
                self.p.data['replacement_blocked'] = {'qb': {'a1': dict(added_on=t.added_on)}}
            return orig_local(*args, **kwargs)

        with patch.object(self.p, '_local_files', side_effect=inject_blocked):
            self.assertEqual(self.p._clean_diskless_completed_shells(self.downloader, [t], 'qb'), 0)
        self.qbc.torrents_delete.assert_not_called()
        self.assertEqual(self.p._metrics['admission']['diskless_shell_clean']['toctou_aborted'], 1)

        # 3) Step D: pending 读取期间加 keep，或 completion_on 漂移(7200->3600)/过近/归零
        for variant in ('keep_tag', 'completion_drift', 'completion_too_recent', 'completion_zero'):
            with self.subTest(step_d=variant):
                self.setUp()
                t = self.completed('a1', completion_offset=7200)
                orig_session = self.p._session

                def drift_session(qbc, key):
                    obj = copy(orig_session(qbc, key))
                    if variant == 'keep_tag':
                        obj.tags = 'MOVIEPILOT,keep'
                    elif variant == 'completion_drift':
                        obj.completion_on = self.clock.time() - 3600
                    elif variant == 'completion_too_recent':
                        obj.completion_on = self.clock.time() - 10
                    elif variant == 'completion_zero':
                        obj.completion_on = 0
                    return obj

                with patch.object(self.p, '_session', side_effect=drift_session):
                    self.assertEqual(self.p._clean_diskless_completed_shells(self.downloader, [t], 'qb'), 0)
                self.qbc.torrents_delete.assert_not_called()
                self.assertEqual(self.p._metrics['admission']['diskless_shell_clean']['toctou_aborted'], 1)

    def test_b1_late_entry_no_streak_and_exception_after_deadline_prefers_timed_out(self):
        # 入口延迟 1.9s（剩余 6.1s < 8 - 0.1）超时不累计 streak
        t1 = self.completed('a1')
        self.p._cleanup_deadline = self.clock.time() + 6.1

        def stall(*args, **kwargs):
            self.clock.sleep(7)
            return True, self.files['a1']

        with patch.object(self.p, '_files_ready_known', side_effect=stall):
            self.assertEqual(self.p._clean_diskless_completed_shells(self.downloader, [t1], 'qb'), 0)
        st = self.p.data['diskless_shell_clean_state']['qb']
        self.assertNotIn('timeout_streak', st)
        self.assertEqual(st['last_hash'], '')

        # 异常且超时优先走 timed_out 且不推进游标
        self.setUp()
        t1 = self.completed('a1')
        self.completed('a2', 'Show.S01E02.mkv')

        def boom_after_deadline(*args, **kwargs):
            self.clock.sleep(9)
            raise OSError('fuse hang')

        with patch.object(self.p, '_files_ready_known', side_effect=boom_after_deadline):
            self.assertEqual(self.p._clean_diskless_completed_shells(self.downloader, self.snapshot(), 'qb'), 0)
        summary = self.p._metrics['admission']['diskless_shell_clean']
        self.assertEqual((summary['timed_out'], summary['errors']), (1, 0))
        self.assertEqual(self.p.data['diskless_shell_clean_state']['qb']['last_hash'], '')

    def test_b2_head_two_full_budget_timeouts_defer_6h_readd_invalidates_and_all_deferred_zero_rpc(self):
        t1 = self.completed('a1', 'Show.S01E01.mkv')
        t2 = self.completed('a2', 'Show.S01E02.mkv')

        def slow_a1(dl, key, **kw):
            if key == 'a1':
                self.clock.sleep(9)
            return True, self.files[key]

        # 第 1 轮满预算超时：timeout_streak=1，不推进游标
        with patch.object(self.p, '_files_ready_known', side_effect=slow_a1):
            self.p._clean_diskless_completed_shells(self.downloader, [t1, t2], 'qb')
        st1 = self.p.data['diskless_shell_clean_state']['qb']
        self.assertEqual((st1['timeout_hash'], st1['timeout_streak'], st1['last_hash']), ('a1', 1, ''))

        # 第 2 轮满预算超时：进入 6h deferred 并推进游标越过 a1
        self.p._cleanup_deadline = math.inf
        with patch.object(self.p, '_files_ready_known', side_effect=slow_a1):
            self.p._clean_diskless_completed_shells(self.downloader, [t1, t2], 'qb')
        st2 = self.p.data['diskless_shell_clean_state']['qb']
        self.assertIn('a1', st2['deferred'])
        self.assertAlmostEqual(st2['deferred']['a1']['until'] - self.clock.time(), 6 * 3600, delta=5)
        self.assertEqual(st2['last_hash'], 'a1')
        self.assertNotIn('timeout_streak', st2)

        # 全员 deferred 零 RPC 早退
        self.qbc.torrents_files.reset_mock()
        self.downloads.get_by_hash.reset_mock()
        self.p._clean_diskless_completed_shells(self.downloader, [t1], 'qb')
        self.qbc.torrents_files.assert_not_called()
        self.downloads.get_by_hash.assert_not_called()
        summary = self.p._metrics['admission']['diskless_shell_clean']
        self.assertEqual((summary['deferred_active'], summary['deferred_skipped']), (1, 1))
        self.assertGreater(summary['earliest_retry_ts'], self.clock.time())
        self.assertEqual(set(summary['phase_ms']), self.PHASE_KEYS)

        # 重添同 hash（added_on 变化）同时失效 deferred 与 timeout_streak
        t1.added_on += 10
        st2['timeout_hash'] = 'a1'
        st2['timeout_added_on'] = t1.added_on - 10
        st2['timeout_streak'] = 1
        self.p.data['diskless_shell_clean_state']['qb'] = st2
        self.p._cleanup_deadline = math.inf
        self.assertEqual(self.p._clean_diskless_completed_shells(self.downloader, [t1], 'qb'), 1)
        self.assertNotIn('a1', self.p.data['diskless_shell_clean_state']['qb']['deferred'])

    def test_empty_candidates_corrupt_state_and_fixed_six_phase_ms_keys_on_all_exits(self):
        # 1) 禁用与 paths_unknown 均输出固定 6 键 phase_ms
        self.p._enable_diskless_shell_clean = False
        self.p._clean_diskless_completed_shells(self.downloader, [], 'qb')
        self.assertEqual(set(self.p._metrics['admission']['diskless_shell_clean']['phase_ms']), self.PHASE_KEYS)

        self.p._enable_diskless_shell_clean = True
        self.p._paths_known = False
        self.p._clean_diskless_completed_shells(self.downloader, [], 'qb')
        self.assertEqual(set(self.p._metrics['admission']['diskless_shell_clean']['phase_ms']), self.PHASE_KEYS)
        self.p._paths_known = True

        # 2) 空候选清脏
        self.p.data['diskless_shell_clean_state'] = {'qb': dict(last_hash='old', deferred={'x': dict(until=9e12, added_on=1)})}
        self.p._clean_diskless_completed_shells(self.downloader, [], 'qb')
        self.assertEqual(self.p.data['diskless_shell_clean_state']['qb']['last_hash'], '')
        self.assertEqual(self.p.data['diskless_shell_clean_state']['qb']['deferred'], {})
        self.assertEqual(set(self.p._metrics['admission']['diskless_shell_clean']['phase_ms']), self.PHASE_KEYS)

        # 3) 旧/畸形状态容错（含 bool timeout_streak）
        for corrupt in ('bad_table', {'qb': 'bad_state'},
                        {'qb': dict(last_hash=123, deferred=['bad'], timeout_hash='a1',
                                    timeout_added_on=None, timeout_streak=True)}):
            with self.subTest(corrupt=corrupt):
                self.setUp()
                t = self.completed('a1')
                self.p.data['diskless_shell_clean_state'] = corrupt
                self.assertEqual(self.p._clean_diskless_completed_shells(self.downloader, [t], 'qb'), 1)
                self.assertEqual(set(self.p._metrics['admission']['diskless_shell_clean']['phase_ms']), self.PHASE_KEYS)

    def test_remove_verified_torrent_info_and_warning_logs_include_short_hash(self):
        full_hash = '0123456789abcdef0123456789abcdef01234567'
        t = self.completed(full_hash)
        self.log.reset_mock()
        self.assertTrue(self.p._remove_verified_torrent(self.downloader, t, '【测试】', delete_files=False))
        info_msgs = [c.args[0] for c in self.log.info.call_args_list]
        self.assertTrue(any('[0123456789]' in msg for msg in info_msgs), info_msgs)

        full_hash2 = 'fedcba9876543210fedcba9876543210fedcba98'
        t2 = self.completed(full_hash2, 'Show.S01E02.mkv')
        self.log.reset_mock()
        self.qbc.torrents_delete.side_effect = RuntimeError('rpc timeout')
        self.assertFalse(self.p._remove_verified_torrent(self.downloader, t2, '【测试】', delete_files=False))
        warn_msgs = [c.args[0] for c in self.log.warning.call_args_list]
        self.assertTrue(any('[fedcba9876]' in msg for msg in warn_msgs), warn_msgs)

    def test_truncated_budget_preserves_head_timeout_streak_and_late_delete_counts_removed(self):
        t1 = self.completed('a1', 'Show.S01E01.mkv')
        t2 = self.completed('a2', 'Show.S01E02.mkv')

        def slow_a1(dl, key, **kw):
            if key == 'a1':
                self.clock.sleep(9)
            return True, self.files[key]

        # Round 1: 满预算超时 -> timeout_streak=1
        with patch.object(self.p, '_files_ready_known', side_effect=slow_a1):
            self.p._clean_diskless_completed_shells(self.downloader, [t1, t2], 'qb')
        self.assertEqual(self.p.data['diskless_shell_clean_state']['qb']['timeout_streak'], 1)

        # Round 2: 截断外层预算(仅剩 3s) -> 必须保留 timeout_streak=1，不得清空
        self.p._cleanup_deadline = self.clock.time() + 3.0
        with patch.object(self.p, '_files_ready_known', side_effect=slow_a1):
            self.p._clean_diskless_completed_shells(self.downloader, [t1, t2], 'qb')
        st_mid = self.p.data['diskless_shell_clean_state']['qb']
        self.assertEqual((st_mid['timeout_hash'], st_mid['timeout_streak']), ('a1', 1))
        self.assertNotIn('a1', st_mid['deferred'])

        # Round 3: 恢复满预算再超时 -> 顺利晋升 6h deferred
        self.p._cleanup_deadline = math.inf
        with patch.object(self.p, '_files_ready_known', side_effect=slow_a1):
            self.p._clean_diskless_completed_shells(self.downloader, [t1, t2], 'qb')
        self.assertIn('a1', self.p.data['diskless_shell_clean_state']['qb']['deferred'])

        # 临删成功时恰好越过 deadline：必须计入 removed 并推进游标，不得误报 timed_out
        self.setUp()
        t_ok = self.completed('b1', 'Show.S01E03.mkv')
        orig_remove = self.p._remove_verified_torrent

        def slow_success_remove(*args, **kwargs):
            self.clock.sleep(9)
            return orig_remove(*args, **kwargs)

        with patch.object(self.p, '_remove_verified_torrent', side_effect=slow_success_remove):
            removed = self.p._clean_diskless_completed_shells(self.downloader, [t_ok], 'qb')
        self.assertEqual(removed, 1)
        summary = self.p._metrics['admission']['diskless_shell_clean']
        self.assertEqual((summary['removed'], summary['exact_removed'], summary['timed_out']), (1, 1, 0))
        self.assertEqual(self.p.data['diskless_shell_clean_state']['qb']['last_hash'], 'b1')


class MetricsSafetyTests(RecoveryCase):
    def test_all_metrics_containers_safe_across_main_metadata_guard_defer_reject_and_probes(self):
        containers = (
            ('none', lambda: None),
            ('empty_dict', lambda: {}),
            ('counter', lambda: Counter()),
            ('plain_dicts', lambda: dict(admission={}, probe={}, rejected={})),
        )
        for label, factory in containers:
            for lightweight in (False, True):
                with self.subTest(container=label, lightweight=lightweight):
                    self.setUp()
                    self.p.data['backlog_drain_state'] = {'qb': lightweight}
                    self.p._metrics = factory()
                    # 1) _upload_blocked 空文件
                    done = self.new('done', state='pausedUP', progress=1)
                    self.assertTrue(self.p._upload_blocked(self.downloader, done, files=[]))
                    # 2) _defer_new 与 _record_reject
                    cand = self.sized('cand', 1)
                    self.p._defer_new(cand, 'guard')
                    self.p._record_reject('budget')
                    # 3) _schedule_metadata
                    meta = self.new('meta', state='stoppedDL', size=0, files=[])
                    self.p._get_free_space_gb.return_value = 150
                    self.p._schedule_metadata(self.downloader, self.snapshot())
                    # 4) 主轮 _manage_download_threshold
                    self.next_round()
                    self.p._metrics = factory()
                    self.p.data['backlog_drain_state'] = {'qb': lightweight}
                    self.budget(40)
                    self.mock_tracker(3)
                    self.p._manage_download_threshold(self.downloader, self.snapshot(), 'qb')
                    # 5) 直接调用 _probe_new_torrents（普通与轻量）确保 100% 停种且归属落盘
                    self.next_round()
                    self.p._metrics = factory()
                    pr = self.sized('pr_task', 2, dlspeed=int(0.05 * MIB))
                    self.mock_tracker(0)
                    paused_set = set()
                    self.p._probe_new_torrents(
                        self.downloader, [pr], {}, paused_set, '【试速】',
                        disk_available=20 * GIB, occupied=set(), lightweight=lightweight,
                        deadline=self.clock.time() + 20)
                    self.assertEqual(pr.state, 'stoppedDL')
                    if lightweight:
                        self.assertIn('pr_task', self.p.data['probe_paused']['qb'])
                    else:
                        self.assertIn('pr_task', self.p.data['threshold_paused'])


class AuditFixRegressionTests(RecoveryCase):
    def test_ready_empty_moved_clears_stale_sunk_resident_cache(self):
        task = self.partial('stale_res', 10 * GIB, 2 * GIB)
        self.p.data['sunk_resident_cache'] = {'qb': {task.hash: self.entry(
            task, completed=task.completed, paths=list(self.p._session_paths(task)), resident=0)}}
        self.p._get_torrent_files(self.downloader, task.hash, force_refresh=True)
        self.p._evidence_cache[task.hash] = {'moved': set()}
        self.assertEqual(self.p._resident_bytes_with_status(task), (10 * GIB, True))
        self.assertTrue(self.p._sunk_resident_dirty)
        self.p._flush_sunk_resident()
        self.assertEqual(self.p.data['sunk_resident_cache']['qb'], {})

    def test_non_high_sunk_soft_allows_multiple_quick_new_starts(self):
        mid = self.partial('mid', 50 * GIB, 200 * GIB)
        self.owned(mid)
        for i in range(3):
            self.sized(f'n{i}', 1)
        stats = self.quick(90)
        self.assertEqual(stats['disk_recovery']['mode'], 'soft')
        self.assertFalse(stats['disk_recovery']['high_sunk'])
        self.assertEqual(stats['quick_new_started'], 3)
        self.assertEqual(stats['started'], 3)

    def test_tight_block_new_with_only_deferred_guard_returns_disk_recovery(self):
        big = self.partial('big', 60 * GIB, 200 * GIB, num_complete=0)
        active = self.partial('run_sunk', 5 * GIB, 4 * GIB, state='downloading', dlspeed=int(5 * MIB))
        zero_g = self.new('zero_g')
        self.owned(big)
        self.guard_pause(zero_g)
        stats = self.quick(70)
        self.assertTrue(stats['disk_recovery']['block_new'])
        self.assertEqual(stats['started'], 0)
        self.assertEqual(stats['skip_reason'], 'disk_recovery')
        self.assertEqual(active.state, 'downloading')

    def test_dynamic_sunk_start_updates_active_sunk_in_quick(self):
        seq = self.seq('seq', 100 * GIB)
        self.owned(seq)
        self.new('ordinary')
        stats = self.quick(70)
        self.assertTrue(stats['disk_recovery']['block_new'])
        self.assertEqual(stats['disk_recovery']['active_sunk'], 1)
        self.downloader.start_torrents.assert_called_once_with(ids=['seq'])

    def test_not_schedulable_early_exit_runs_deferred_magnet_phase2(self):
        big = self.partial('big', 105 * GIB, 300 * GIB, tags='keep')
        self.owned(big)
        m1 = self.new('m1', state='stoppedDL', size=0, files=[])
        m2 = self.new('m2', state='stoppedDL', size=0, files=[])
        m3 = self.new('m3', state='stoppedDL', size=0, files=[])
        self.p._exclude_labels = 'keep'
        self.p._downloaders = ['qb']
        self.p._enable_download_threshold = True
        self.p._enable_diskless_shell_clean = False
        self.p._enable_disk_monitor = False
        self.p._get_free_space_gb.return_value = 90
        self.p._metrics = self.metrics()
        with patch.object(self.p, '_QbOptimizerPlus__get_downloader', return_value=self.downloader), \
                patch.object(self.p, '_check_downloader_low_disk', return_value=False), \
                patch.object(self.p, '_maybe_release_low_disk_limit'):
            self.p._run_optimization()
        started_m = [t.hash for t in (m1, m2, m3) if t.state in ('downloading', 'metaDL')]
        self.assertEqual(len(started_m), 2)
        self.assertFalse(self.p._deferred_metadata_start)

    def test_paused_escaped_not_cleared_before_refresh_blocks_late_moved_drop(self):
        sunk = self.partial('sunk', 60 * GIB, 200 * GIB)
        esc = self.partial('esc', 300 * MIB, 100 * MIB)
        self.owned(sunk, esc)
        self.escaped(esc, paused=True)
        f0 = self.file('a.mkv', size=300 * MIB, progress=1, priority=0)
        f1 = self.file('b.mkv', size=100 * MIB, progress=0.1)
        f0.index, f1.index = 0, 1
        self.files['esc'] = [f0, f1]
        self.p._get_torrent_files(self.downloader, 'esc', force_refresh=True)
        # evidence 阶段尚未搬移（resident=300 MiB），但在 _try_start(refresh=True) 时 f0 已搬走（resident=10 MiB）
        self.p._evidence_cache['esc'] = dict(media={0, 1}, moved=set(), side_blocked=False, backlog=False)
        orig_upload = self.p._upload_blocked

        def move_on_refresh(dl, task, refresh=False, **kw):
            if task.hash == 'esc' and refresh:
                self.p._evidence_cache['esc'] = dict(media={0, 1}, moved={0}, side_blocked=False, backlog=False)
                return False
            return orig_upload(dl, task, refresh=refresh, **kw)

        self.budget(29)
        with patch.object(self.p, '_upload_blocked', side_effect=move_on_refresh), \
                patch.object(self.p, '_skip_moved_files_verified', return_value=True):
            self.schedule()
        self.assertEqual(esc.state, 'stoppedDL')
        self.assertIn('esc', self.p.data['meta_escaped_reclaim']['qb'])


