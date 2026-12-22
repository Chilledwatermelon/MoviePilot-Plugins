"""v1.12.38 同哈希旧整理防重、多集分段包逐集裁剪、大队列防锁死/热缓存与上传保护自愈离线回归。"""

import json
import math
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from test_qboptimizerplus_v1121 import ROOT
from test_qboptimizerplus_v11236 import GuardCase, MOVIE, episode


class ManifestV11238Tests(GuardCase):
    def test_manifest_and_history_forward_compatible(self):
        manifest = json.loads((ROOT / 'package.v2.json').read_text())
        plugin = manifest['QbOptimizerPlus']
        self.assertTrue(tuple(map(int, self.p.plugin_version.split('.'))) >= (1, 12, 38))
        self.assertEqual(plugin['version'], self.p.plugin_version)
        self.assertIn('v1.12.38', plugin['history'])
        self.assertTrue(plugin['history']['v1.12.38'])


class SameHashPriorDedupTests(GuardCase):
    def test_same_hash_readded_hits_library_dup_when_transfer_predates_cutoff(self):
        added = int(self.clock.now)
        task = self.auto('dup1', state='downloading', added_on=added)
        prior_date = datetime.fromtimestamp(added - 36000).strftime('%Y-%m-%d %H:%M:%S')
        self.library_file(download_hash='dup1', date=prior_date)
        self.prepare()
        self.assertIn('dup1', self.p._library_dup_confirmed)
        self.downloader.stop_torrents.assert_called_with(ids=['dup1'])
        self.assertIn(self.p.LIBRARY_DUP_TAG, task.tags)
        self.assertFalse(self.p._content_start_allowed(self.downloader, task, math.inf))
        self.assertEqual(self.p._last_start_reason, 'library_dup')

    def test_same_hash_same_session_transfer_still_excluded(self):
        added = int(self.clock.now)
        self.auto('cur1', state='downloading', added_on=added)
        same_date = datetime.fromtimestamp(added + 120).strftime('%Y-%m-%d %H:%M:%S')
        self.library_file(download_hash='cur1', date=same_date)
        self.prepare()
        self.assertNotIn('cur1', self.p._library_dup_confirmed)
        self.downloader.stop_torrents.assert_not_called()

    def test_same_hash_partfile_rebuilt_uses_original_added_on_cutoff(self):
        added = int(self.clock.now)
        self.auto('rebuilt1', state='downloading', added_on=added)
        self.p.data['partfile_rebuilt'] = {
            'rebuilt1': {'orig_added_on': added - 100_000, 'added_on': added}
        }
        mid_date = datetime.fromtimestamp(added - 99_500).strftime('%Y-%m-%d %H:%M:%S')
        self.library_file(download_hash='rebuilt1', date=mid_date)
        self.prepare()
        self.assertNotIn('rebuilt1', self.p._library_dup_confirmed)

    def test_same_hash_prior_missing_on_fuse_does_not_hit(self):
        added = int(self.clock.now)
        task = self.auto('gone1', added_on=added)
        prior_date = datetime.fromtimestamp(added - 7200).strftime('%Y-%m-%d %H:%M:%S')
        row = self.library_file(download_hash='gone1', date=prior_date)
        Path(row.dest).unlink()
        self.prepare()
        self.assertNotIn('gone1', self.p._library_dup_confirmed)
        self.assertTrue(self.p._content_start_allowed(self.downloader, task, math.inf))

    def test_target_ts_pruned_and_content_targets_remain_two_tuples(self):
        added = int(self.clock.now)
        self.auto('a', added_on=added)
        prior_date = datetime.fromtimestamp(added - 3600).strftime('%Y-%m-%d %H:%M:%S')
        self.library_file(download_hash='a', date=prior_date)
        self.prepare()
        for rows in self.p._content_targets.values():
            for row in rows:
                self.assertEqual(len(row), 2)
        self.assertTrue(self.p._content_target_ts)
        self.rows.clear()
        self.prepare()
        self.assertEqual(self.p._content_target_ts, {})

    def test_same_hash_corrupt_date_clears_prior_ts_and_non_merge_isolated(self):
        added = int(self.clock.now)
        self.auto('dup1', added_on=added)
        prior_date = datetime.fromtimestamp(added - 36000).strftime('%Y-%m-%d %H:%M:%S')
        row = self.library_file(download_hash='dup1', date=prior_date)
        self.prepare()
        self.assertIn('dup1', self.p._library_dup_confirmed)

        # Round 2: transfer row loses valid date -> stale _content_target_ts must be cleared!
        row.date = ''
        row.ts = 0
        self.prepare()
        self.assertNotIn('dup1', self.p._library_dup_confirmed)
        self.assertEqual(self.p._content_target_ts, {})

        # Direct non-merge _content_transfer_targets call must NOT mutate self.p._content_target_ts
        row.date = prior_date
        res = self.p._content_transfer_targets({42}, math.inf)
        self.assertIsNotNone(res)
        self.assertEqual(self.p._content_target_ts, {})


class SegmentedPackTests(GuardCase):
    def _segmented_pack(self, key='seg', *, episodes='E01-E03', state='stoppedDL',
                        names=('Show.S01E01.2160p.mkv', 'Show.S01E02.2160p.mkv', 'Show.S01E03.2160p.mkv'),
                        priorities=None, tmdb=42, progress=0.0):
        name = f'Show.S01{episodes}.2160p'
        prios = priorities or [1] * len(names)
        files = [self.file(fn, progress=0.0, priority=p) for fn, p in zip(names, prios)]
        task = self.auto(key, name=name, kind='tv', tmdb=tmdb, state=state, progress=progress, files=files)
        self.records[key].seasons = 'S01'
        self.records[key].episodes = episodes
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        return task

    def _lib_ep(self, num, *, download_hash='other', date=None, tmdb=42):
        kwargs = dict(type='tv', tmdbid=tmdb, seasons='S01', episodes=f'E{num:02d}', download_hash=download_hash)
        if date is not None:
            kwargs['date'] = date
        return self.library_file(f'Show.S01E{num:02d}.2160p.mkv', **kwargs)

    def test_segmented_pack_spec_recognizes_multi_ep_and_excludes_single_and_full_season(self):
        seg = self._segmented_pack('seg')
        spec = self.p._segmented_pack_spec(self.records['seg'], seg.name)
        self.assertIsNotNone(spec)
        self.assertEqual(spec[0], ('tv', 42, '2160p', 'SDR', '', 1))
        self.assertEqual(spec[1], frozenset({episode(1), episode(2), episode(3)}))

        single = self.auto('ep1', name='Show.S01E01.2160p', kind='tv')
        self.records['ep1'].seasons = 'S01'
        self.records['ep1'].episodes = 'E01'
        self.assertIsNone(self.p._segmented_pack_spec(self.records['ep1'], single.name))
        self.assertIsNone(self.p._pack_spec(self.records['ep1'], single.name))

        full = self.pack('full')
        self.assertIsNone(self.p._segmented_pack_spec(self.records['full'], full.name))
        full_spec = self.p._pack_spec(self.records['full'], full.name)
        self.assertEqual(full_spec, (('tv', 42, '2160p', 'SDR', '', 1), None))

    def test_segmented_pack_trims_library_dup_episodes_and_downloads_remaining(self):
        task = self._segmented_pack('seg')
        self._lib_ep(1)
        self._lib_ep(2)
        self.prepare()
        self.assertNotIn('seg', self.p._library_dup_confirmed)
        self.assertTrue(self.p._content_start_allowed(self.downloader, task, math.inf))
        self.assertEqual([f.priority for f in self.files['seg']], [0, 0, 1])
        self.assertEqual(self.p._content_selected_keys['seg'], {episode(3)})
        saved = self.p.data['content_pack_skipped_files']['qb']['seg']['files']
        self.assertEqual(set(saved.keys()), {'0', '1'})
        self.assertEqual(saved['0']['reason'], 'library_dup')

    def test_segmented_pack_trims_sibling_dup_and_restores_when_sibling_removed(self):
        sib = self.auto('sib', name='Show.S01E01.2160p', kind='tv', state='downloading', progress=0.2)
        self.records['sib'].seasons = 'S01'
        self.records['sib'].episodes = 'E01'
        seg = self._segmented_pack('seg')
        self.prepare()
        self.assertTrue(self.p._content_start_allowed(self.downloader, seg, math.inf))
        self.assertEqual([f.priority for f in self.files['seg']], [0, 1, 1])
        self.assertEqual(self.p._content_selected_keys['seg'], {episode(2), episode(3)})
        self.assertEqual(self.p.data['content_pack_skipped_files']['qb']['seg']['files']['0']['reason'], 'sibling_dup')

        del self.torrents[sib.hash]
        self.prepare()
        self.assertEqual([f.priority for f in self.files['seg']], [1, 1, 1])
        self.assertEqual(self.p._content_selected_keys['seg'], {episode(1), episode(2), episode(3)})
        self.assertNotIn('seg', self.p.data.get('content_pack_skipped_files', {}).get('qb', {}))

    def test_segmented_pack_manifest_mismatch_falls_back_conservatively(self):
        seg = self._segmented_pack('seg', episodes='E01-E03',
                                   names=('Show.S01E01.2160p.mkv', 'Show.S01E02.2160p.mkv'))
        self._lib_ep(1)
        self.prepare()
        with patch.object(self.downloader.qbc, 'torrents_file_priority',
                          wraps=self.downloader.qbc.torrents_file_priority) as prio:
            self.assertTrue(self.p._content_start_allowed(self.downloader, seg, math.inf))
            prio.assert_not_called()
        self.assertNotIn('seg', self.p._protected_hashes)
        self.assertEqual([f.priority for f in self.files['seg']], [1, 1])

    def test_segmented_pack_selection_persists_across_pass1_and_pass2_stage_a(self):
        seg = self._segmented_pack('seg')
        self._lib_ep(1)
        self._lib_ep(2)
        self.prepare()
        self.assertTrue(self.p._content_start_allowed(self.downloader, seg, math.inf))
        self.assertEqual(self.p._content_selected_keys['seg'], {episode(3)})

        self.prepare()
        self.assertEqual(self.p._content_selected_keys['seg'], {episode(3)})
        self.assertEqual(self.p._content_keys['seg'], {episode(1), episode(2), episode(3)})
        self.prepare(incremental=True)
        self.assertEqual(self.p._content_selected_keys['seg'], {episode(3)})

        self._lib_ep(3)
        self.prepare()
        self.assertIn('seg', self.p._library_dup_confirmed)

    def test_segmented_pack_all_episodes_covered_blocks_start_without_trimming(self):
        self.auto('sib', name='Show.S01E02.2160p', kind='tv', state='downloading', progress=0.1)
        self.records['sib'].seasons = 'S01'
        self.records['sib'].episodes = 'E02'
        seg = self._segmented_pack('seg', episodes='E01-E02',
                                   names=('Show.S01E01.2160p.mkv', 'Show.S01E02.2160p.mkv'))
        self._lib_ep(1)
        self.prepare()
        with patch.object(self.downloader.qbc, 'torrents_file_priority',
                          wraps=self.downloader.qbc.torrents_file_priority) as prio:
            self.assertFalse(self.p._content_start_allowed(self.downloader, seg, math.inf))
            prio.assert_not_called()
        self.assertEqual(self.p._last_start_reason, 'sibling_dup')

    def test_segmented_pack_survives_reset_run_state_without_deadlocking_sibling_or_unskipping(self):
        sib = self.auto('sib', name='Show.S01E01.2160p', kind='tv', state='downloading', progress=0.2)
        self.records['sib'].seasons = 'S01'
        self.records['sib'].episodes = 'E01'
        seg = self._segmented_pack('seg')
        self.prepare()
        self.assertTrue(self.p._content_start_allowed(self.downloader, seg, math.inf))
        self.assertEqual([f.priority for f in self.files['seg']], [0, 1, 1])

        # seg starts downloading E02-E03, sib becomes threshold-paused with progress=0.2
        seg.state = 'downloading'
        seg.progress = 0.1
        sib.state = 'stoppedDL'
        # Simulate new main round _reset_run_state() clearing _files_cache & _content_pack_checked
        self.p._reset_run_state()
        self.p._enable_library_dup_guard = True
        self.p.DISKLESS_TARGET_ROOTS = (str(self.library),)
        self.prepare()
        self.assertEqual(self.p._content_selected_keys['seg'], {episode(2), episode(3)})
        self.assertEqual([f.priority for f in self.files['seg']], [0, 1, 1])
        self.assertIn('seg', self.p.data.get('content_pack_skipped_files', {}).get('qb', {}))
        self.assertFalse(self.p._sibling_conflict_for(sib))

    def test_segmented_pack_plan_group_allows_start_despite_sibling_conflict_on_one_episode(self):
        self.auto('sib', name='Show.S01E01.2160p', kind='tv', state='downloading', progress=0.2)
        self.records['sib'].seasons = 'S01'
        self.records['sib'].episodes = 'E01'
        seg = self._segmented_pack('seg')
        self.prepare()
        self.assertIn('seg', self.p._content_pack_checked)
        self.assertEqual(self.plan(seg), {'seg'})

    def test_segmented_pack_mismatch_fuse_timeout_stays_tmdb_local_not_global(self):
        # Active segmented pack with manifest mismatch (only 2 of 3 files) + FUSE timeout ->
        # must stay local_unknown_tmdbs={42}, NOT escalate to global_unknown!
        self._segmented_pack('seg', episodes='E01-E03', state='downloading', progress=0.1,
                             names=('Show.S01E01.2160p.mkv', 'Show.S01E02.2160p.mkv'))
        with patch.object(self.p, '_content_library_hit', return_value=None):
            self.prepare()
        self.assertFalse(self.p._local_content_unknown)
        self.assertEqual(self.p._local_unknown_tmdbs, {42})


class SchedulerLivenessTests(GuardCase):
    def test_large_queue_promotes_potential_holder_to_head_preventing_global_unknown(self):
        self.auto('holder', tmdb=90, progress=0.35, state='stoppedDL')
        for i in range(7):
            self.auto(f't{i:02d}', tmdb=100 + i)
        self.p._content_tail_retry_queue['qb'] = ['t00']
        head, tail, retry_q = self.p._content_eval_order(self.torrents, set(), set(), read_only=True)
        self.assertIn('holder', head)
        self.assertNotIn('holder', tail)
        self.assertEqual(retry_q, ['t00'])

        self.prepare()
        self.assertFalse(self.p._local_content_unknown)
        self.assertFalse(self.p._cross_downloader_unknown)
        self.assertIn('holder', self.p._content_dup_checked)

    def test_large_queue_non_exclusive_retry_caps_queue_and_preserves_cursor(self):
        for i in range(16):
            self.auto(f't{i:02d}', tmdb=200 + i)
        self.p._content_tail_retry_queue['qb'] = ['t14', 't15']
        self.p._content_eval_cursor['qb'] = 't02'
        self.p._content_tail_batch_limit['qb'] = 6
        self.prepare()
        self.assertFalse(self.p._content_solo_ran)
        for k in ('t14', 't15', 't03', 't04', 't05', 't06'):
            self.assertIn(k, self.p._content_dup_checked)
        self.assertEqual(self.p._content_eval_cursor['qb'], 't06')
        self.assertNotIn('qb', self.p._content_tail_retry_queue)

        self.p._content_tail_batch_limit.pop('qb', None)
        self.p._content_eval_cursor['qb'] = ''
        with patch.object(self.p, '_content_library_hit', return_value=None):
            self.prepare()
        self.assertLessEqual(len(self.p._content_tail_retry_queue.get('qb', ())), self.p.CONTENT_RETRY_QUEUE_CAP)

        # P2-1: when retry_q > 4 and all tail items pass in one round, remaining_retry is filtered & cursor resets
        self.p._content_tail_retry_queue['qb'] = ['t10', 't11', 't12', 't13', 't14', 't15']
        self.p._content_tail_batch_limit.pop('qb', None)
        self.prepare()
        self.assertNotIn('qb', self.p._content_tail_retry_queue)
        self.assertEqual(self.p._content_eval_cursor.get('qb', ''), '')

    def test_pass2_head_never_demoted_to_b3_and_b0_full_refresh_clears_despite_b3_failure(self):
        self.auto('h1', tmdb=301, state='downloading', progress=0.2)
        for i in range(4):
            self.auto(f'k{i}', tmdb=310 + i)
        self.auto('z_slow', tmdb=399)
        self.prepare()
        self.assertIn('h1', self.p._content_dup_checked)

        self.p._prev_local_global_unknown = True
        self.p._content_tail_last_timed_out['qb'] = {'h1', 'z_slow'}

        orig_targets = self.p._content_transfer_targets

        def flaky_targets(ids, deadline):
            if 399 in ids:
                return None
            return orig_targets(ids, deadline)

        with patch.object(self.p, '_content_transfer_targets', side_effect=flaky_targets):
            self.prepare(incremental=True, deadline=self.clock.now + 10)

        self.assertIn('h1', self.p._content_dup_checked)
        self.assertFalse(self.p._pending_full_library_refresh)
        self.assertFalse(self.p._local_content_unknown)
        self.assertEqual(self.p._local_unknown_tmdbs, {399})

    def test_pass2_b0_new_full_refresh_on_peer_recovery_does_not_skip_b1a_tmdbs(self):
        t1 = self.auto('t1', tmdb=100)
        t2 = self.auto('t2', tmdb=100)
        self.p._downloaders = ['qb', 'qb2']
        # Pass 1: peer qb2 is globally unknown
        self.p.data['content_dup_active_keys'] = {
            'qb2': dict(v=2, ts=self.clock.now, keys=[], unexpanded_seasons=[], unknown=True,
                        unknown_tmdbs=[], verified_released_keys=[])
        }
        self.prepare()
        self.assertTrue(self.p._prev_other_global_unknown)
        # Between Pass 1 and Pass 2: t2 save_path changes -> goes to B1a (DB still empty during B1a);
        # then in B0 peer qb2 recovers and transfer row appears in DB!
        t2.save_path = '/downloads/alt'
        orig_other = self.p._other_content_keys

        def recover_peer(dl):
            self.p.data['content_dup_active_keys']['qb2']['unknown'] = False
            self.library_file('Peer.2021.2160p.mkv', tmdbid=100)
            return orig_other(dl)

        with patch.object(self.p, '_other_content_keys', side_effect=recover_peer):
            self.prepare(incremental=True, deadline=self.clock.now + 10)
        self.assertFalse(self.p._pending_full_library_refresh)
        self.assertIn('t1', self.p._library_dup_confirmed)
        self.assertIn('t2', self.p._library_dup_confirmed)
        self.assertFalse(self.p._content_start_allowed(self.downloader, t1, math.inf))

    def test_quick_refill_hydrates_after_reset_run_state_and_live_rechecks_before_start(self):
        self.auto('a', tmdb=401)
        b = self.auto('b', tmdb=402)
        row_a = self.library_file('A.2021.2160p.mkv', tmdbid=401)
        self.prepare()

        # Real quick_refill() runs _reset_run_state() first, then sets _quick_mode = True
        self.p._reset_run_state()
        self.p._enable_library_dup_guard = True
        self.p.DISKLESS_TARGET_ROOTS = (str(self.library),)
        self.p._quick_mode = True
        try:
            with patch.object(self.p, '_content_transfer_targets', wraps=self.p._content_transfer_targets) as q:
                self.prepare()
                q.assert_not_called()
            self.assertIn(row_a.dest, self.p._dest_exists_cache)
            self.assertIn('b', self.p._quick_warm_reused)

            # External import arrives after main round -> mandatory single live recheck catches it before start!
            self.library_file('B.2021.2160p.mkv', tmdbid=402)
            self.assertFalse(self.p._content_start_allowed(self.downloader, b, math.inf))
            self.assertEqual(self.p._last_start_reason, 'library_dup')
        finally:
            self.p._quick_mode = False

    def test_quick_warm_cache_invalidated_on_unhealthy_round_and_never_reused_for_active(self):
        a = self.auto('a', tmdb=401)
        row_a = self.library_file('A.2021.2160p.mkv', tmdbid=401)
        self.prepare()
        self.assertIn('qb', self.p._quick_content_warm_cache)

        # Active download in quick_refill MUST verify live FUSE, NOT reuse stale confirmed to stop!
        Path(row_a.dest).unlink()
        a.state = 'downloading'
        a.progress = 0.05
        self.downloader.stop_torrents.reset_mock()
        self.p._reset_run_state()
        self.p._enable_library_dup_guard = True
        self.p.DISKLESS_TARGET_ROOTS = (str(self.library),)
        self.p._quick_mode = True
        try:
            self.prepare()
            self.assertNotIn('a', self.p._library_dup_confirmed)
            self.downloader.stop_torrents.assert_not_called()
        finally:
            self.p._quick_mode = False

        # Unhealthy main round (global_unknown=True) MUST invalidate old warm cache!
        self.p._quick_content_warm_cache['qb'] = {'ts': self.clock.now}
        self.auto('bad', tmdb=0, state='downloading')
        self.prepare()
        self.assertTrue(self.p._local_content_unknown)
        self.assertNotIn('qb', self.p._quick_content_warm_cache)

    def test_quick_refill_warm_cache_preserves_dest_exists_and_queries_only_new_or_released(self):
        self.auto('a', tmdb=401)
        self.auto('b', tmdb=402)
        row_a = self.library_file('A.2021.2160p.mkv', tmdbid=401)
        self.prepare()
        self.assertIn(row_a.dest, self.p._dest_exists_cache)

        self.p._quick_mode = True
        try:
            with patch.object(self.p, '_content_transfer_targets', wraps=self.p._content_transfer_targets) as q:
                self.prepare()
                q.assert_not_called()
            self.assertIn(row_a.dest, self.p._dest_exists_cache)
            self.assertIn('a', self.p._library_dup_confirmed)
            self.assertIn('b', self.p._content_dup_checked)

            self.auto('c', tmdb=403)
            with patch.object(self.p, '_content_transfer_targets', wraps=self.p._content_transfer_targets) as q:
                self.prepare()
                q.assert_called_once()
                self.assertEqual(q.call_args.args[0], {403})
            self.assertIn(row_a.dest, self.p._dest_exists_cache)
            self.assertIn('c', self.p._content_dup_checked)
        finally:
            self.p._quick_mode = False

    def test_diagnostic_log_emits_structured_summary_and_causes(self):
        self.auto('bad', tmdb=0, state='downloading')
        self.log.info.reset_mock()
        self.prepare()
        msgs = [call.args[0] for call in self.log.info.call_args_list if call.args]
        diag = [m for m in msgs if '【订阅防重诊断】' in m]
        self.assertTrue(diag)
        self.assertIn('global_unknown=True', diag[-1])
        self.assertIn('causes=', diag[-1])


class UploadGuardRecoveryTests(GuardCase):
    def _make_guard_pack(self, key='gpack', *, files_spec, guard_paused_at,
                         unresolved=(), reasons=None, states=None, state='stoppedDL',
                         episodes='E01-E02', progress=0.5):
        added = int(self.clock.now) - 200 * 3600
        files = [self.file(fn, progress=prog, priority=prio) for fn, prog, prio in files_spec]
        task = self.auto(key, name=f'Show.S01{episodes}.2160p', kind='tv', state=state,
                         progress=progress, added_on=added, files=files)
        self.records[key].seasons = 'S01'
        self.records[key].episodes = episodes
        self.records[key].date = added
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        self.p._schedule_tables.clear()
        self.p.data.setdefault('file_upload_guard', {}).setdefault('qb', {})[key] = {
            'added_on': task.added_on,
            'guard_paused': True,
            'guard_paused_at': guard_paused_at,
            'guard_pause_added_on': task.added_on,
            'initial_selected': list(range(len(files_spec))),
            'skipped': [],
            'unresolved': list(unresolved),
            'unresolved_reasons': dict(reasons or {}),
            'states': dict(states or {}),
        }
        return task

    def test_d1_missing_unknown_file_confirmed_via_library_fuse_and_unblocks_recheck(self):
        now = self.clock.now
        task = self._make_guard_pack(
            'g1',
            files_spec=[('Show.S01E01.2160p.mkv', 1.0, 1), ('Show.S01E02.2160p.mkv', 0.0, 1)],
            guard_paused_at=now - 3600,
            unresolved=[0],
            reasons={'0': 'progress'},
            states={'0': 'UNKNOWN', '1': 'UNKNOWN'},
        )
        self.library_file('Show.S01E01.2160p.mkv', type='tv', tmdbid=42,
                          seasons='S01', episodes='E01', download_hash='g1')
        self.p._enable_download_threshold = True
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
             patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [task])
        self.assertEqual(self.files['g1'][0].priority, 0)
        self.assertEqual(self.files['g1'][1].priority, 1)
        entry = self.p.data['file_upload_guard']['qb']['g1']
        self.assertNotIn('guard_paused', entry)
        self.assertIn('g1', self.p.data.get('threshold_paused', []))

    def test_d2_zero_progress_legacy_unresolved_self_heals_and_keeps_guarded_cases(self):
        now = self.clock.now
        task = self._make_guard_pack(
            'g2',
            files_spec=[('Show.S01E01.2160p.mkv', 0.0, 1), ('Show.S01E02.2160p.mkv', 0.0, 1)],
            guard_paused_at=now - 1000,
            unresolved=[0],
            reasons={'0': 'legacy'},
            states={'0': 'UNKNOWN', '1': 'UNKNOWN'},
            progress=0.0,
        )
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
             patch.object(self.p, '_get_transfer_records', return_value=[]):
            blocked = self.p._upload_blocked(self.downloader, task, refresh=True)
        self.assertFalse(blocked)
        entry = self.p.data['file_upload_guard']['qb']['g2']
        self.assertEqual(entry['unresolved'], [])
        self.assertEqual(entry['unresolved_reasons'], {})

        task_v = self._make_guard_pack(
            'g2b',
            files_spec=[('Show.S01E01.2160p.mkv', 0.0, 1), ('Show.S01E02.2160p.mkv', 0.0, 1)],
            guard_paused_at=now - 1000,
            unresolved=[0],
            reasons={'0': 'legacy'},
            states={'0': 'LOCAL_PRESENT', '1': 'UNKNOWN'},
            progress=0.0,
        )
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
             patch.object(self.p, '_get_transfer_records', return_value=[]):
            blocked_v = self.p._upload_blocked(self.downloader, task_v, refresh=True)
        self.assertTrue(blocked_v)
        self.assertEqual(self.p.data['file_upload_guard']['qb']['g2b']['unresolved_reasons']['0'], 'local_vanished')

    def test_d3_stale_24h_unknown_file_in_multi_file_pack_auto_skipped_and_releases(self):
        now = self.clock.now
        task = self._make_guard_pack(
            'g3',
            files_spec=[('Show.S01E01.2160p.mkv', 1.0, 1), ('Show.S01E02.2160p.mkv', 0.0, 1)],
            guard_paused_at=now - 92 * 3600,
            unresolved=[0],
            reasons={'0': 'progress'},
            states={'0': 'UNKNOWN', '1': 'UNKNOWN'},
        )
        self.p._enable_download_threshold = True
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
             patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [task])
            self.assertEqual(self.files['g3'][0].priority, 0)
            self.assertEqual(self.files['g3'][1].priority, 1)
            entry = self.p.data['file_upload_guard']['qb']['g3']
            self.assertEqual(entry.get('stale_skipped'), [0])
            self.assertEqual(entry.get('skipped'), [])
            self.assertNotIn('guard_paused', entry)
            self.assertIn('g3', self.p.data.get('threshold_paused', []))

            self.assertFalse(self.p._upload_blocked(self.downloader, task, refresh=True))

            self.files['g3'][0].priority = 1
            self.assertTrue(self.p._upload_blocked(self.downloader, task, refresh=True))
            self.assertNotIn('stale_skipped', self.p.data['file_upload_guard']['qb']['g3'])

    def test_d3_fail_closed_for_single_file_under_24h_or_upload_pending(self):
        now = self.clock.now
        t_single = self._make_guard_pack(
            'g4a',
            files_spec=[('Show.S01E01.2160p.mkv', 1.0, 1)],
            guard_paused_at=now - 96 * 3600,
            unresolved=[0],
            reasons={'0': 'progress'},
            states={'0': 'UNKNOWN'},
            episodes='E01',
        )
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
             patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t_single])
        self.assertEqual(self.files['g4a'][0].priority, 1)
        self.assertTrue(self.p.data['file_upload_guard']['qb']['g4a'].get('guard_paused'))

        t_young = self._make_guard_pack(
            'g4b',
            files_spec=[('Show.S01E01.2160p.mkv', 1.0, 1), ('Show.S01E02.2160p.mkv', 0.0, 1)],
            guard_paused_at=now - 12 * 3600,
            unresolved=[0],
            reasons={'0': 'progress'},
            states={'0': 'UNKNOWN', '1': 'UNKNOWN'},
        )
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
             patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t_young])
        self.assertEqual(self.files['g4b'][0].priority, 1)
        self.assertTrue(self.p.data['file_upload_guard']['qb']['g4b'].get('guard_paused'))

        t_pend = self._make_guard_pack(
            'g4c',
            files_spec=[('Show.S01E01.2160p.mkv', 1.0, 1), ('Show.S01E02.2160p.mkv', 0.0, 1)],
            guard_paused_at=now - 96 * 3600,
            unresolved=[0],
            reasons={'0': 'transfer_evidence'},
            states={'0': 'UPLOAD_PENDING', '1': 'UNKNOWN'},
        )
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
             patch.object(self.p, '_get_transfer_records', return_value=[]), \
             patch.object(self.p, '_classify_transfer_evidence', return_value='UPLOAD_PENDING'):
            self.p._recheck_upload_guard_paused(self.downloader, [t_pend])
        self.assertEqual(self.files['g4c'][0].priority, 1)
        self.assertTrue(self.p.data['file_upload_guard']['qb']['g4c'].get('guard_paused'))

    def test_d1_respects_spool_guard_stale_receipt_matching_copy_manual_wash_and_readonly(self):
        now = self.clock.now
        # Case 1: spool_guard enabled with stale/incomplete receipts -> D1 MUST fail-closed!
        task = self._make_guard_pack(
            'g5a',
            files_spec=[('Show.S01E01.2160p.mkv', 1.0, 1), ('Show.S01E02.2160p.mkv', 0.0, 1)],
            guard_paused_at=now - 3600,
            unresolved=[0],
            reasons={'0': 'progress'},
            states={'0': 'UNKNOWN', '1': 'UNKNOWN'},
        )
        receipts_file = self.root / 'receipts.json'
        receipts_file.write_text(json.dumps({'sampled_at': now - 300, 'complete': False, 'receipts': []}))
        self.p._enable_spool_guard = True
        self.p._spool_receipts_file = str(receipts_file)
        self.library_file('Show.S01E01.2160p.mkv', type='tv', tmdbid=42,
                          seasons='S01', episodes='E01', download_hash='g5a')
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
             patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [task])
        self.assertEqual(self.files['g5a'][0].priority, 1)
        self.assertTrue(self.p.data['file_upload_guard']['qb']['g5a'].get('guard_paused'))
        # Also verify D1 did not pollute _content_targets_ids!
        self.assertNotIn(42, self.p._content_targets_ids)

        # Case 2: manual wash task -> D1 MUST NOT override!
        self.p._enable_spool_guard = False
        task_m = self._make_guard_pack(
            'g5b',
            files_spec=[('Show.S01E01.2160p.mkv', 1.0, 1), ('Show.S01E02.2160p.mkv', 0.0, 1)],
            guard_paused_at=now - 3600,
            unresolved=[0],
            reasons={'0': 'progress'},
            states={'0': 'UNKNOWN', '1': 'UNKNOWN'},
        )
        self.records['g5b'].username = 'manual_user'
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
             patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [task_m])
        self.assertEqual(self.files['g5b'][0].priority, 1)
        self.assertTrue(self.p.data['file_upload_guard']['qb']['g5b'].get('guard_paused'))

        # Case 3: read_only=True must NOT pollute _dest_exists_cache
        self.p._dest_exists_cache.clear()
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
             patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._upload_blocked(self.downloader, task, refresh=True, read_only=True)
        self.assertEqual(self.p._dest_exists_cache, {})

    def test_d3_blocks_empty_shell_0s_vanished_matching_and_preserves_stale_on_completion(self):
        now = self.clock.now
        # Case 1: File 1 already priority=0 -> File 0 is the ONLY priority=1 file -> MUST NOT skip!
        t_shell = self._make_guard_pack(
            'g6a',
            files_spec=[('Show.S01E01.2160p.mkv', 1.0, 1), ('Show.S01E02.2160p.mkv', 0.0, 0)],
            guard_paused_at=now - 96 * 3600,
            unresolved=[0],
            reasons={'0': 'progress'},
            states={'0': 'UNKNOWN', '1': 'UNKNOWN'},
        )
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
             patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t_shell])
        self.assertEqual([f.priority for f in self.files['g6a']], [1, 0])
        self.assertTrue(self.p.data['file_upload_guard']['qb']['g6a'].get('guard_paused'))

        # Case 2: Newly vanished file (was LOCAL_PRESENT, not in prior unresolved) MUST NOT inherit 30h guard_paused_at!
        t_van = self._make_guard_pack(
            'g6b',
            files_spec=[
                ('Show.S01E01.2160p.mkv', 0.5, 1),
                ('Show.S01E02.2160p.mkv', 0.2, 1),
                ('Show.S01E03.2160p.mkv', 0.0, 1),
            ],
            guard_paused_at=now - 30 * 3600,
            unresolved=[],
            reasons={},
            states={'0': 'LOCAL_PRESENT', '1': 'LOCAL_PRESENT', '2': 'UNKNOWN'},
            episodes='E01-E03',
        )
        with patch.object(self.p, '_local_files', return_value=({0}, set())), \
             patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t_van])
        self.assertEqual([f.priority for f in self.files['g6b']], [1, 1, 1])
        entry_v = self.p.data['file_upload_guard']['qb']['g6b']
        self.assertTrue(entry_v.get('guard_paused'))
        self.assertGreaterEqual(entry_v['unresolved_since']['1'], now - 5)

        # Case 3: Matching copy record (transfer_evidence) > 24h -> MUST NOT touch priority!
        t_copy = self._make_guard_pack(
            'g6c',
            files_spec=[('Show.S01E01.2160p.mkv', 1.0, 1), ('Show.S01E02.2160p.mkv', 0.0, 1)],
            guard_paused_at=now - 96 * 3600,
            unresolved=[0],
            reasons={'0': 'transfer_evidence'},
            states={'0': 'UNKNOWN', '1': 'UNKNOWN'},
        )
        copy_row = self.row('Show.S01E01.2160p.mkv', mode='copy', date=now - 100)
        copy_row.src = next(iter(self.p._source_paths(t_copy, 'Show.S01E01.2160p.mkv')))
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
             patch.object(self.p, '_get_transfer_records', return_value=[copy_row]):
            self.p._recheck_upload_guard_paused(self.downloader, [t_copy])
        self.assertEqual([f.priority for f in self.files['g6c']], [1, 1])
        self.assertTrue(self.p.data['file_upload_guard']['qb']['g6c'].get('guard_paused'))

        # Case 4: After stale_skipped=[0] and remaining File 1 finishes (completed_full=True),
        # stale_skipped stays intact (no relock!) AND does NOT mark moved >= media or zombie_guard_clean!
        t_done = self._make_guard_pack(
            'g6d',
            files_spec=[('Show.S01E01.2160p.mkv', 1.0, 1), ('Show.S01E02.2160p.mkv', 0.0, 1)],
            guard_paused_at=now - 96 * 3600,
            unresolved=[0],
            reasons={'0': 'progress'},
            states={'0': 'UNKNOWN', '1': 'UNKNOWN'},
        )
        self.p._enable_download_threshold = True
        with patch.object(self.p, '_local_files', return_value=(set(), set())), \
             patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t_done])
            self.assertEqual([f.priority for f in self.files['g6d']], [0, 1])
            # File 1 completes locally -> torrent.progress becomes 1.0
            self.files['g6d'][1].progress = 1.0
            t_done.progress = 1.0
            t_done.state = 'uploading'
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
             patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.assertFalse(self.p._upload_blocked(self.downloader, t_done, refresh=True))
            ev = self.p._evidence_cache['g6d']
            self.assertEqual(self.p.data['file_upload_guard']['qb']['g6d'].get('stale_skipped'), [0])
            self.assertFalse(ev['moved'] >= ev['media'])
            self.assertFalse(self.p._zombie_guard_clean(t_done, evidence=ev))
            self.assertTrue(self.p._has_guard_history(self.p.data['file_upload_guard']['qb']['g6d']))
