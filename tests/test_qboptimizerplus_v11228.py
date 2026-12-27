"""v1.12.28 预算、跨版本入库、试跑和候选退避的离线回放。"""

import json
import math
import os
from copy import copy
from pathlib import Path
from unittest.mock import Mock, patch

from test_qboptimizerplus_v1121 import GIB, MediaType, Meta
from test_qboptimizerplus_v11220 import HOUR, MIB, ZombieCase
from test_qboptimizerplus_v11221 import TrialCase
from test_qboptimizerplus_v11223 import log_records


class ReplacementBudgetTests(ZombieCase):
    def setUp(self):
        super().setUp()
        self.mature()
        self.p._enable_moved_clean = True
        self.p._qb_add_stopped = True
        self.new_task(state='stoppedDL', tags='MoviePilot')

    @property
    def pending(self):
        return self.p.data['replacement_pending']['old']

    def reconcile(self):
        self.p._qb_add_stopped = True
        return self.p._reconcile_replacement_pending(self.downloader, 'qb', only_zombie=True)['old']

    def budget(self, deadline=math.inf):
        return self.p._zombie_new_budget(
            self.downloader, self.old, self.new, list(self.torrents.values()), 8 * GIB, deadline)

    def neighbor(self, key, files):
        task = self.torrent(key, files=files, seq_dl=True)
        self.p._evidence_cache[key] = dict(blocked=False, side_blocked=False, backlog=False)
        return task

    def test_houchu_and_161034_spool_replay(self):
        # 《后厨》32 个未完成媒体，原始余量与顺序折算差额取 15:56 的实测值。
        raw = 12096372736
        largest = (raw - 9773122453) // 3
        sizes = [largest] + [(raw - largest) // 31] * 30
        sizes.append(raw - sum(sizes))
        self.neighbor('houchu', [self.file(f'后厨/S01E{i:02d}.mkv', n) for i, n in enumerate(sizes, 1)])
        with patch.object(self.p, '_spool_blocked', side_effect=AssertionError), \
                patch.object(self.p, '_upload_blocked', side_effect=AssertionError), \
                patch.object(self.p, 'save_data', side_effect=AssertionError):
            self.assertTrue(self.budget())
        detail = self.p._last_zombie_budget_detail
        self.assertEqual((detail['raw'], detail['eff']), (raw, largest * 3))
        # 16:10:34 同步采样，按十进制 GB 重建相同总量与折算量。
        self.torrents.pop('houchu')
        self.neighbor('pack', [self.file(f'pack/{i}.mkv', 2_824_666_667) for i in range(9)])
        self.torrent('single', files=[self.file('other.mkv', 80_271_000_000 - 9 * 2_824_666_667)])
        self.p._spool_admit_bytes = 79_150_000_000
        self.p._get_free_space_gb.return_value = 50 + 93_463_000_000 / GIB
        self.assertTrue(self.budget())
        detail = self.p._last_zombie_budget_detail
        self.assertEqual(detail['raw'], 80_271_000_000)
        self.assertAlmostEqual(detail['eff'] / 1e9, 63.323, places=3)
        self.assertGreater(detail['spool_avail'], 8 * GIB)
        self.p._evidence_cache.clear()
        self.assertFalse(self.budget())
        self.assertEqual(self.p._last_zombie_budget_detail['budget_reason'], 'spool_shortfall')

    def test_fallback_guards_attachments_headroom_and_oserror(self):
        files = [self.file(f'show/{i}.mkv', 2 * GIB) for i in range(10)]
        files.extend([self.file('show/sub.srt', GIB, .5), self.file('show/final.mkv', GIB, .9)])
        t = self.neighbor('show', files)
        self.assertTrue(self.budget())
        self.assertEqual(self.p._last_zombie_budget_detail['eff'], 6.5 * GIB)
        self.assertEqual(self.p._last_zombie_budget_detail['headroom'], GIB)
        for guard in ('blocked', 'backlog', 'side_blocked', 'guard_paused', 'receipt_errors'):
            with self.subTest(guard=guard), patch.dict(self.p._evidence_cache[t.hash], {guard: True}):
                self.assertTrue(self.budget())
                self.assertEqual(self.p._last_zombie_budget_detail['eff'], self.p._last_zombie_budget_detail['raw'])
        for context in (patch.object(self.p, '_local_files', side_effect=OSError),
                        patch.object(self.p, '_enable_moved_clean', False), patch.object(t, 'seq_dl', False)):
            with context:
                self.assertTrue(self.budget())
                self.assertEqual(self.p._last_zombie_budget_detail['eff'], self.p._last_zombie_budget_detail['raw'])
        for i in (0, 1):
            files[i].progress = 1
        with patch.object(self.p, '_local_files', return_value=({0, 1}, set())):
            self.assertTrue(self.budget())
            self.assertEqual(self.p._last_zombie_budget_detail['eff'], self.p._last_zombie_budget_detail['raw'])

    def test_shortfalls_invalid_and_session_guards(self):
        for free, spool, reason in ((57, 20, 'disk_shortfall'), (58, 7, 'spool_shortfall'),
                                    (57, 7, 'both_shortfall'), (None, 10, 'free_unknown')):
            self.p._get_free_space_gb.return_value = free
            self.p._spool_admit_bytes = spool * GIB
            self.assertFalse(self.budget())
            self.assertEqual(self.p._last_zombie_budget_detail['budget_reason'], reason)
        self.assertFalse(self.budget(0))
        self.assertEqual(self.p._last_zombie_budget_detail['budget_reason'], 'deadline')
        for field, reason in (('_spool_frozen', 'spool_frozen'), ('_refresh_weight_unknown', 'weight_unknown')):
            with patch.object(self.p, field, True):
                self.assertFalse(self.budget())
                self.assertEqual(self.p._last_zombie_budget_detail['budget_reason'], reason)
        self.p._pending_spool_reserved['old', 'new'] = GIB
        self.assertFalse(self.budget())
        self.assertEqual(self.p._last_zombie_budget_detail['budget_reason'], 'own_invalid')
        self.p._spool_reserved = GIB
        self.p._start_reservations['new'] = (self.new.added_on - 1, GIB)
        self.assertFalse(self.budget())
        self.assertEqual(self.p._last_zombie_budget_detail['budget_reason'], 'own_session_mismatch')
        self.torrents['copy'] = copy(self.new)
        self.assertFalse(self.budget())
        self.assertEqual(self.p._last_zombie_budget_detail['budget_reason'], 'duplicate_session')
        self.torrents.pop('copy')
        self.torrent('unknown', files=[])
        self.assertFalse(self.budget())
        self.assertEqual(self.p._last_zombie_budget_detail['budget_reason'], 'files_not_ready')
        with patch.object(self.p, '_get_torrent_files_state', return_value=('READY', [])):
            self.assertFalse(self.budget())
            self.assertEqual(self.p._last_zombie_budget_detail['budget_reason'], 'invalid_weight')

    def test_actual_reservation_idempotent_across_rounds_and_priority(self):
        self.pending['candidate_size'] = 3 * GIB
        self.p._pending_spool_reserved['old', 'new'] = self.p._spool_reserved = 3 * GIB
        self.p._start_reservations['new'] = (self.new.added_on, 3 * GIB)
        self.p._get_free_space_gb.return_value = 57
        for _ in range(2):
            self.assertEqual(self.reconcile()['reason'], 'zombie_new_blocked')
            self.assertEqual(self.p._spool_reserved, 8 * GIB)
            self.assertEqual(self.p._pending_spool_reserved['old', 'new'], 8 * GIB)
            self.assertEqual(self.p._start_reservations['new'], (self.new.added_on, 8 * GIB))
            self.assertEqual(self.p._reconcile_round_reservations({}, {})[:2], (8 * GIB, 0))
        self.advance(901)
        self.assertEqual(self.p._reconcile_round_reservations({}, {})[:2], (8 * GIB, 8 * GIB))
        self.p._get_free_space_gb.return_value = 58
        self.assertEqual(self.reconcile()['status'], 'replaced')
        self.assertEqual(self.p._replacement_priority, {'new': self.new.added_on})
        self.assertFalse(self.p.data['replacement_pending'])

    def test_budget_wait_log_and_earliest_expiry(self):
        self.p._get_free_space_gb.return_value = 51
        self.assertEqual(self.reconcile()['reason'], 'zombie_new_blocked')
        since = self.pending['budget_wait_since']
        self.assertTrue(any('zombie_new_blocked old → new preflight in_neighbors=True detail=budget ' in c.args[0]
                            and 'disk_shortfall' in c.args[0] for c in self.log.warning.call_args_list))
        self.advance(901)
        self.assertEqual(self.reconcile()['status'], 'pending')
        self.p._get_free_space_gb.return_value = 200
        self.p._zombie_deletes_this_run = 2
        self.assertEqual(self.reconcile()['reason'], 'zombie_quota')
        self.assertEqual(self.pending['budget_wait_since'], since)
        self.assertEqual(self.p._replacement_expiry(self.pending), since + HOUR)
        self.advance(HOUR - 901)
        self.assertEqual(self.reconcile()['status'], 'failed')
        self.qbc.torrents_delete.assert_not_called()

    def test_invalid_wait_stamps_and_metadata_loss(self):
        submitted = self.entry['submitted_at']
        for value in (None, 0, submitted - 1, self.clock.now + 1, math.inf):
            self.assertEqual(self.p._replacement_expiry(dict(self.entry, budget_wait_since=value)), submitted + 900)
        self.p._get_free_space_gb.return_value = 51
        self.assertEqual(self.reconcile()['status'], 'pending')
        self.files['new'] = []
        self.advance(900)
        self.assertEqual(self.reconcile()['status'], 'failed')
        self.qbc.torrents_delete.assert_not_called()

    def test_non_budget_block_does_not_extend_metadata_grace(self):
        self.new.tags = ''
        self.reconcile()
        self.assertNotIn('budget_wait_since', self.pending)
        self.advance(900)
        self.assertEqual(self.reconcile()['status'], 'failed')
        self.qbc.torrents_delete.assert_not_called()


class LibraryTests(ZombieCase):
    def setUp(self):
        super().setUp()
        self.p._enable_spool_guard = False
        self.library = self.root / 'library'
        self.library.mkdir()
        (self.library / '分类').mkdir()  # 根目录是空的表示挂载断开
        self.p.DISKLESS_TARGET_ROOTS = (str(self.library),)

    def library_row(self, stem, **changes):
        dest = self.library / (stem + '.mkv')
        dest.write_bytes(b'library')
        row = self.row('new/' + stem + '.mkv', download_hash='NEW', year=self.record.year,
                       tmdbid=self.record.tmdbid, type=self.record.type, dest=str(dest), size=7)
        vars(row).update(changes)
        self.rows.append(row)
        self.write_receipts(*(self.receipt(r) for r in self.rows))
        return row

    def movie(self, title='Cold.Pursuit', year=2019):
        self.media.title, self.media.year = title, year
        self.partial()
        self.old.name = f'{title}.{year}.1080p'
        self.record.title, self.record.year = title, year
        self.files['old'][0].name = 'old/' + self.old.name + '.mkv'
        self.paths[0] = self.paths[0].rename(self.root / (self.files['old'][0].name + '.!qB'))
        self.observe()
        self.observe(3 * HOUR)
        self.observe(3 * HOUR)
        return self.library_row(f'{title}.{year}.2160p')

    def delete_library(self, **kwargs):
        return self.p._delete_torrent(self.downloader, self.old, [], '测试', zombie_library=True,
                                      zombie_baseline=self.baseline, **kwargs)

    def proof(self):
        return self.p._zombie_library_proof(self.old, self.ready_files, math.inf)

    def test_cold_pursuit_during_search_cooldown(self):
        self.movie()
        with patch.object(self.p, '_replacement_cooling_hashes', return_value={'old'}):
            self.assertEqual(self.partial_queue(), [])
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='old')
        self.assertEqual(self.p._zombie_deletes_this_run, 1)
        self.assertEqual(self.p._zombie_metrics['library_removed'], 1)
        self.search.search_torrents.assert_not_called()
        self.submit.assert_not_called()

    def test_cocaine_bear_quota_wait_is_session_bound_and_releases_on_invalid_receipt(self):
        row = self.movie('Cocaine.Bear', 2023)
        self.p._zombie_deletes_this_run = self.p._zombie_clean_max_per_round
        self.assertFalse(self.partial_queue())
        self.assertTrue(self.p._zombie_resume_suppressed(self.old, self.downloader))
        self.assertFalse(self.p._start_guarded(self.downloader, self.old))
        with patch.object(self.old, 'added_on', self.old.added_on + 1):
            self.assertFalse(self.p._zombie_resume_suppressed(self.old, self.downloader))
        self.assertFalse(self.partial_queue())
        self.write_receipts(self.receipt(row, bytes_uploaded=6))
        self.assertFalse(self.p._zombie_resume_suppressed(self.old, self.downloader))
        self.qbc.torrents_delete.assert_not_called()

    def test_reject_identity_conflicts_and_non_single_movie_packages(self):
        row = self.movie()
        self.assertTrue(self.proof())
        for field, value in (('tmdbid', 43), ('tmdbid', None), ('type', MediaType.TV.value), ('type', None),
                             ('year', 2020), ('year', ''), ('download_hash', 'OLD'), ('download_hash', ''),
                             ('status', False), ('mode', 'copy'), ('size', 8), ('episodes', 'E01')):
            with self.subTest(field=field), patch.object(row, field, value, create=True):
                self.assertFalse(self.proof())
        with patch.object(self.old, 'name', 'Cold.Pursuit.2019.Collection'):
            self.assertFalse(self.proof())
        extra = copy(self.ready_files[0])
        extra.name = 'old/other.mkv'
        self.assertFalse(self.p._zombie_library_proof(self.old, [*self.ready_files, extra], math.inf))
        conflict = copy(row)
        conflict.tmdbid, conflict.src = 43, 'other.mkv'
        self.rows.append(conflict)
        self.assertEqual(self.delete_library(), 'ABORTED')
        self.qbc.torrents_delete.assert_not_called()

    def test_receipt_always_required_and_target_size_exact(self):
        row = self.movie()
        for updates in (dict(status='FAILED'), dict(task_status='CANCELLED'), dict(phase='WRITING'),
                        dict(size=6), dict(bytes_uploaded=6), dict(account_id='other')):
            with self.subTest(**updates):
                self.write_receipts(self.receipt(row, **updates))
                self.assertFalse(self.proof())
        self.write_receipts(self.receipt(row), age=91)
        self.assertFalse(self.proof())
        self.write_receipts(self.receipt(row))
        Path(row.dest).write_bytes(b'wrong size')
        self.assertFalse(self.proof())
        Path(row.dest).unlink()
        self.assertEqual(self.delete_library(), 'ABORTED')
        self.qbc.torrents_delete.assert_not_called()

    def test_prepared_reloads_receipt_history_and_target(self):
        row = self.movie()
        save = self.p.save_data
        for change in ('receipt', 'history', 'target'):
            row.status = True
            self.write_receipts(self.receipt(row))
            Path(row.dest).write_bytes(b'library')

            def mutate(table, data):
                result = save(table, data)
                if table == 'zombie_delete_intent' and (self.persisted_intent() or {}).get('state') == 'prepared':
                    if change == 'receipt':
                        self.write_receipts()
                    elif change == 'history':
                        row.status = False
                    else:
                        Path(row.dest).write_bytes(b'overwritten')
                return result

            with self.subTest(change=change), patch.object(self.p, 'save_data', side_effect=mutate):
                self.assertEqual(self.delete_library(), 'ABORTED')
                self.assertEqual(self.p._last_zombie_abort_reason, 'zombie_prepared_changed')
                self.assertFalse(self.persisted_intent())
        self.qbc.torrents_delete.assert_not_called()

    def test_conflicting_modes_hardlink_and_limits(self):
        self.movie()
        for invalid in (dict(verified_drop=True), dict(record_only=True), dict(zombie_drop=True),
                        dict(replacement={'source': 'zombie'})):
            self.assertEqual(self.delete_library(**invalid), 'ABORTED')
            self.assertEqual(self.p._last_zombie_abort_reason, 'invalid_mode')
        self.p._zombie_library_checks = self.p.ZOMBIE_LIBRARY_CHECK_LIMIT
        with patch.object(self.p, '_zombie_library_proof', side_effect=AssertionError):
            self.assertTrue(self.partial_queue())
            self.assertFalse(self.p._clean_zombie_torrents(self.downloader, [self.old], 'qb', collect=True, deadline=0))
        os.link(self.paths[0], self.root / 'other-link')
        self.assertEqual(self.delete_library(), 'ABORTED')
        self.qbc.torrents_delete.assert_not_called()

    def test_tv_requires_all_remaining_pairs_and_matching_targets(self):
        self.media.type = MediaType.TV
        self.partial(count=2)
        self.old.name = 'Knot.S01'
        for i, file in enumerate(self.files['old']):
            file.name = f'old/Knot.S01E0{i + 1}.mkv'
            self.paths[i] = self.paths[i].rename(self.root / (file.name + '.!qB'))
        self.observe()
        self.observe(3 * HOUR)
        self.observe(3 * HOUR)
        self.library_row('Knot.S01E01')
        self.assertFalse(self.proof())
        second = self.library_row('Knot.S01E02')
        with patch.object(second, 'src', 'Knot.S01E03.mkv'):
            self.assertFalse(self.proof())
        self.assertTrue(self.proof())
        self.assertEqual(self.delete_library(), 'REMOVED')
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='old')


class ActiveTrialTests(TrialCase):
    def run_trial(self, elapsed=300, **updates):
        task = self.old(state='downloading', dlspeed=0, **updates)
        self.p._track_slow_trial_resume(task)
        self.p.data['slow_backlog_state'] = self.p._schedule_tables['slow_backlog_state']
        self.p.data['speed_ema_meta'] = self.p._schedule_tables['speed_ema_meta']
        self.clock.sleep(60)
        task.time_active += 60
        self.full_quota()
        self.quick(free=200)
        self.assertEqual(self.trials['old']['valid_samples'], 1)
        self.assertEqual(self.trials['old']['first_sample_ts'], self.clock.now)
        self.downloader.stop_torrents.assert_not_called()
        self.next_round(elapsed - 60)
        task.time_active += elapsed - 60
        return task

    def test_299s_still_running(self):
        task = self.run_trial(299)
        self.schedule()
        self.assertEqual(task.state, 'downloading')
        self.downloader.stop_torrents.assert_not_called()
        self.assertNotIn('until', self.trials['old'])

    def test_300s_no_competition_confirm_then_cool_six_hours(self):
        task = self.run_trial()
        self.schedule()
        self.assertEqual(task.state, 'stoppedDL')
        self.downloader.stop_torrents.assert_called_once_with(ids=['old'])
        self.downloader.start_torrents.assert_not_called()
        self.assertEqual(self.trials['old']['until'], self.clock.now + 6 * HOUR)
        self.assertEqual(self.admission['fresh']['slow_trial_failed'], 1)
        self.assertEqual(self.p.data['wait_credit']['old']['credit'], 0)

    def test_live_recovery_cancels_stop(self):
        task = self.run_trial()
        live = copy(task)
        live.downloaded += 6 * MIB
        with patch.object(self.p, '_session', return_value=live):
            self.schedule()
        self.assertEqual(task.state, 'downloading')
        self.downloader.stop_torrents.assert_not_called()
        self.assertNotIn('until', self.trials['old'])

    def test_live_speed_recheck_and_limited_or_forced_never_paused(self):
        task = self.run_trial()
        live = copy(task)
        live.dlspeed = MIB
        with patch.object(self.p, '_session', return_value=live):
            self.schedule()
        self.downloader.stop_torrents.assert_not_called()
        for changes in (dict(dl_limit=100), dict(state='forcedDL'), dict(state='checkingDL')):
            with self.subTest(**changes), patch.dict(vars(task), changes):
                self.schedule()
                self.downloader.stop_torrents.assert_not_called()

    def test_unconfirmed_stop_preserves_active_and_blocks_refill(self):
        task = self.run_trial()
        self.downloader.stop_torrents.side_effect = lambda ids: True
        with patch.object(self.p, '_wait_for_pauses', return_value=({}, {})):
            self.schedule()
        self.assertEqual(task.state, 'downloading')
        self.assertIn('old', self.p.data['threshold_pause_pending']['qb'])
        self.assertNotIn('until', self.trials['old'])
        self.downloader.start_torrents.assert_not_called()
        task.state = 'stoppedDL'
        self.next_round(30)
        self.schedule()
        self.assertTrue(self.p._trial_cooling(task))
        self.downloader.start_torrents.assert_not_called()

    def test_replacement_wins_single_slot_via_guard_and_releases_own_reservation(self):
        task = self.fresh_new('replacement', 8)
        other = self.fresh_new('other', 8)
        self.p._replacement_priority[task.hash] = task.added_on
        self.p._start_reservations[task.hash] = (task.added_on, 8 * GIB)
        self.p._spool_reserved = 8 * GIB
        self.p.data['wait_credit'] = {'other': dict(credit=6, ts=self.clock.now)}
        self.budget(8)
        with patch.object(self.p, '_start_guarded', wraps=self.p._start_guarded) as guarded:
            self.schedule()
        self.assertEqual((task.state, other.state), ('downloading', 'stoppedDL'))
        self.assertEqual(guarded.call_args_list[0].args[1].hash, task.hash)
        self.assertEqual(self.p._spool_reserved, 8 * GIB)


class ZeroSourceTests(ZombieCase):
    def setUp(self):
        super().setUp()
        self.mature()
        self.old.num_complete = 0
        self.p._fresh_fast_track = True

    def observe_active(self, elapsed=300):
        task = copy(self.old)
        task.state = 'stalledDL'
        self.p._observe_zombie_sources([task])
        self.clock.sleep(elapsed)
        self.p._observe_zombie_sources([task])
        return task

    def test_paused_samples_do_not_count_and_300s_minimum(self):
        self.p._observe_zombie_sources([self.old])
        self.clock.sleep(300)
        self.p._observe_zombie_sources([self.old])
        self.assertFalse(self.p._zombie_zero_source_suppressed(self.old))
        task = self.observe_active(299)
        self.assertFalse(self.p._zombie_zero_source_suppressed(self.old))
        self.clock.sleep(1)
        self.p._observe_zombie_sources([task])
        self.assertTrue(self.p._zombie_zero_source_suppressed(self.old))
        self.advance(1)
        self.assertTrue(self.p._zombie_zero_source_suppressed(self.old, self.downloader))

    def test_full_eligibility_and_disable(self):
        self.observe_active()
        self.assertTrue(self.p._zombie_zero_source_suppressed(self.old))
        for changes in (dict(_enable_zombie_partial_clean=False), dict(_enable_auto_redownload=False),
                        dict(_zombie_clean_age_hours=120), dict(_zombie_clean_stall_hours=12),
                        dict(_zombie_clean_min_active_minutes=600), dict(_zombie_clean_max_ema_mbps=.01),
                        dict(_protected_hashes={'old'}), dict(_recovering_hashes={'old'})):
            with self.subTest(**changes), patch.multiple(self.p, **changes):
                self.assertFalse(self.p._zombie_zero_source_suppressed(self.old))
        with patch.object(self.p, '_resident_bytes', return_value=256 * MIB - 1):
            self.assertFalse(self.p._zombie_zero_source_suppressed(self.old))
        with patch.object(self.p, '_zombie_remaining', return_value=5 * GIB):
            self.assertFalse(self.p._zombie_zero_source_suppressed(self.old))

    def test_positive_seeds_progress_and_readd_invalidate_observations(self):
        for change in (dict(num_seeds=1), dict(num_complete=1), dict(downloaded=self.old.downloaded + 1),
                       dict(added_on=self.old.added_on + 1), dict(dlspeed=1)):
            self.observe_active()
            self.assertTrue(self.p._zombie_zero_source_suppressed(self.old))
            with self.subTest(**change), patch.dict(vars(self.old), change):
                self.assertFalse(self.p._zombie_zero_source_suppressed(self.old))
            self.assertFalse(self.p._zombie_zero_source_suppressed(self.old))

    def test_quick_recovery_start_guard_and_main_no_credit(self):
        self.observe_active()
        self.assertFalse(self.p._start_guarded(self.downloader, self.old, disk_available=200 * GIB))
        self.assertEqual(self.p._last_start_detail, 'zombie_suppressed')
        for recovery in (True, False):
            self.assertEqual(self.p._quick_paused_candidates([self.old], {}, set(), {}, recovery=recovery), [])
        self.p._metrics = dict(admission={}, probe={}, rejected={})
        self.p._fetch_qb_server_state = Mock(return_value={'free_space_on_disk': 200 * GIB})
        self.p.data['wait_credit'] = {'old': dict(credit=5, ts=self.clock.now)}
        self.p._manage_download_threshold(self.downloader, [self.old], 'qb')
        self.log.error.assert_not_called()
        self.assertEqual(self.p._metrics['admission']['fresh']['zombie_suppressed'], 1)
        self.assertEqual(self.p._metrics['admission']['fresh']['slow_probe_old'], 0)
        self.assertEqual(self.p.data['wait_credit']['old']['credit'], 0)
        self.downloader.start_torrents.assert_not_called()


class SearchTests(ZombieCase):
    def setUp(self):
        super().setUp()
        self.info = dict(hash='old', name='Knot.2021.1080p', size=1000, original_media=self.media,
                         source='zombie', known=True, available_bytes=10000)

    def select(self, *rows):
        self.audit = dict.fromkeys(self.p.ZOMBIE_SEARCH_BLOCKERS, False)
        self.audit.update(raw_candidates=len(rows), system_stopped=False, incomplete=False, truncated=False,
                          site_count=1, finished_sites=1)
        return self.p._select_best_torrent(rows, self.info, Meta(self.info['name']), zombie_audit=self.audit)

    def test_manifest(self):
        package = json.loads((Path(__file__).resolve().parents[1] / 'package.v2.json').read_text())['QbOptimizerPlus']
        self.assertGreaterEqual(tuple(map(int, self.p.plugin_version.split('.'))), (1, 12, 28))
        self.assertEqual(package['version'], self.p.plugin_version)
        self.assertTrue(package['history']['v1.12.28'])

    def test_nine_sites_filter_timeout_keeps_search_timeout_and_progress(self):
        self.p._cleanup_deadline = self.clock.now + 90

        def sites(meta, media, name, deadline, audit):
            self.clock.sleep(88)
            audit.update(site_count=9, finished_sites=9, failed_sites=0, raw_candidates=3, search_elapsed_ms=88000)
            return [self.candidate(f'Knot.2021.2160p.v{i}', hash=str(i), size=5000) for i in range(3)]

        def parse(name, description=''):
            if '2160p' in name:
                self.clock.sleep(2)
            return Meta(name, description)

        with patch.object(self.p, '_zombie_search_candidates', side_effect=sites), \
                patch.object(self.module, 'MetaInfo', side_effect=parse):
            self.assertEqual(self.p._re_download_torrent(self.info), (False, 'SEARCH_TIMEOUT'))
        diag, = log_records(self.log, '【换种预算诊断】')
        self.assertEqual(diag['reason'], 'SEARCH_TIMEOUT')
        self.assertEqual((diag['site_count'], diag['finished_sites'], diag['failed_sites']), (9, 9, 0))
        self.assertEqual((diag['scanned'], diag['total_candidates'], diag['timeout_stage']), (1, 3, 'filter'))
        self.assertEqual((diag['site_search_ms'], diag['filter_ms'], diag['recognition_ms']), (88000, 2000, 0))
        self.assertEqual(diag['deadline_left_ms'], 0)
        self.assertFalse(self.info['search_verified_for_zombie'])
        self.qbc.torrents_delete.assert_not_called()

    def test_cached_meta_is_shared_across_duplicates_and_recognition(self):
        a, b = self.candidate(hash='a'), self.candidate(hash='b')
        c = self.candidate(hash='c', description='CHS')
        with patch.object(self.module, 'MetaInfo', wraps=Meta) as parser:
            self.assertIs(self.select(a, b, c)[0], c)
        self.assertEqual(parser.call_count, 2)
        self.assertEqual(self.info['budget_diag']['scanned'], 3)
        self.assertEqual(self.info['budget_diag']['total_candidates'], 3)

    def test_recognition_and_site_timeout_diagnostics(self):
        self.p._cleanup_deadline = self.clock.now + 2
        self.recognize.side_effect = lambda **kwargs: self.clock.sleep(3)
        best, reason = self.p._select_best_torrent([self.candidate(hash='x')], self.info, Meta(self.info['name']),
                                                   self.p._cleanup_deadline, zombie_audit={})
        self.assertIsNone(best)
        self.assertEqual(reason, 'SEARCH_TIMEOUT')
        diag = self.info['budget_diag']
        self.assertEqual((diag['timeout_stage'], diag['recognition_ms']), ('recognition', 3000))
        with patch.object(self.p, '_zombie_search_candidates', return_value='SEARCH_TIMEOUT'):
            self.assertEqual(self.p._re_download_torrent(self.info), (False, 'SEARCH_TIMEOUT'))
        diag, = log_records(self.log, '【换种预算诊断】')
        self.assertEqual(diag['timeout_stage'], 'site_search')

    def test_verified_replacement_trial_failure_backoff_and_4k_priority(self):
        self.mature()
        self.new_task()
        result = self.p._reconcile_replacement_pending(self.downloader, 'qb', only_zombie=True)['old']
        self.assertEqual(result['status'], 'replaced')
        self.assertEqual(self.p.data['replacement_origins']['qb']['new']['added_on'], self.new.added_on)
        self.p._fresh_fast_track = True
        self.p._track_slow_trial_resume(self.new)
        for seconds in (60, 240):
            self.clock.sleep(seconds)
            self.new.time_active += seconds
            self.p._sample_slow_trial(self.new, True, 0, self.clock.now)
        self.p._schedule_entries('speed_ema_meta')['new'] = dict(added_on=self.new.added_on, ts=self.clock.now,
                                                               active_ema=0)
        self.new.state = 'stoppedDL'
        self.assertTrue(self.p._finish_slow_trial_pause(self.new, self.clock.now, {}, confirmed=True))
        self.p._ownership_torrents = []
        dead = self.candidate(hash='NEW', seeders=200)
        hd = self.candidate('Knot.2021.1080p.WEB-DL', hash='hd', seeders=100)
        uhd = self.candidate('Knot.2021.2160p.WEB-DL', hash='uhd', seeders=10)
        iso = self.candidate('Knot.2021.2160p.UHD.Disc', hash='disc', seeders=900)
        zero = self.candidate('Knot.2021.2160p.Other', hash='zero', seeders=0)
        self.assertIs(self.select(dead, hd, uhd, iso)[0], uhd)
        self.assertTrue(self.audit['had_backoff_filtered'])
        self.assertIs(self.select(dead, hd, iso, zero)[0], hd)
        self.assertIsNone(self.select(dead, iso, zero)[0])
        self.assertEqual(self.p._zombie_search_verdict(self.info, self.media, self.audit, 'NO_CANDIDATE'),
                         'CANDIDATE_BACKOFF')
        self.assertFalse(self.info.get('search_verified_for_zombie'))
        with patch.object(self.media, 'tmdb_id', 43):
            self.assertFalse(self.p._failed_replacement_hashes(self.media))
        self.advance(24 * HOUR)
        self.assertIs(self.select(dead, hd, uhd)[0], dead)

    def test_foreign_or_readded_sessions_cannot_poison_backoff(self):
        task = self.torrent('hash')
        self.p._backoff_failed_replacement(task, self.clock.now)
        self.p._schedule_entries('replacement_origins')['hash'] = dict(added_on=task.added_on - 1, tmdb_id='42')
        self.p._backoff_failed_replacement(task, self.clock.now)
        self.assertFalse(self.p._failed_replacement_hashes(self.media))

    def test_invalid_budget_wait_since_fails_closed(self):
        self.mature()
        self.new_task()
        entry = self.p.data['replacement_pending']['old']
        entry['budget_wait_since'] = entry['submitted_at'] - 10
        result = self.p._poll_replacement(self.downloader, self.old, entry,
                                          self.p.data['replacement_pending'], {}, False)
        self.assertEqual(result, '配额等待记录无效')

    def test_async_trial_pause_confirmation_resets_persisted_wait_credit(self):
        self.p._fresh_fast_track = True
        task = self.torrent('slow1', state='stoppedDL', time_active=3600, downloaded=100 * 1024 ** 2, dlspeed=0)
        self.p._track_slow_trial_resume(task)
        for seconds in (60, 240):
            self.clock.sleep(seconds)
            task.time_active += seconds
            self.p._sample_slow_trial(task, True, 0, self.clock.now)
        self.p._schedule_entries('speed_ema_meta')['slow1'] = dict(added_on=task.added_on, ts=self.clock.now,
                                                                   active_ema=0)
        self.p._schedule_entries('wait_credit_meta')['slow1'] = dict(credit=1.0, ts=self.clock.now - 10,
                                                                     added_on=task.added_on)
        self.p.data['wait_credit'] = {'slow1': dict(credit=1.0, ts=self.clock.now - 10)}
        self.p._schedule_entries('threshold_pause_pending')['slow1'] = dict(
            ts=self.clock.now - 5, added_on=task.added_on, trial_failed=True)
        promoted = self.p._recheck_threshold_pause_pending([task])
        self.assertEqual(promoted, {'slow1'})
        self.assertEqual(self.p._schedule_entries('wait_credit_meta')['slow1']['credit'], 0.0)
        self.assertEqual(self.p.data['wait_credit']['slow1']['credit'], 0.0)
        self.assertTrue(self.p._trial_cooling(task))
