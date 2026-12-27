import threading
from collections import Counter
from copy import copy
from unittest.mock import Mock, patch

from test_qboptimizerplus_v1121 import GIB, MediaType, Obj, OptimizerCase
from test_qboptimizerplus_v1127 import SchedulingReplay

MIB = 1024 ** 2


class ReplacementSafetyTests(OptimizerCase):
    def setUp(self):
        super().setUp()
        self.old = self.torrent(time_active=86400, availability=0, num_complete=0, num_seeds=0)
        self.plugin._ownership_torrents = [self.old]
        self.plugin._metrics = {'admission': Counter(), 'rejected': Counter()}

    def test_direct_drop_progress_and_tracker_evidence(self):
        for seconds in (21600, 86400):
            self.old.time_active = seconds
            for progress in (.01, .85, 1, -1, None):
                self.old.progress = progress
                for gone in (False, True):
                    self.assertFalse(self.plugin._droppable_dead(self.old, gone))
        self.old.progress = .009
        self.assertTrue(self.plugin._droppable_dead(self.old, True))
        for availability, seeds, verdict in ((-1, 0, 'unknown'), (.5, -1, 'unknown'),
                                             (.5, 0, 'dead'), (-1, 1, 'alive')):
            self.old.availability = availability
            self.qbc.torrents_trackers.return_value = [dict(status=2, num_seeds=seeds)]
            self.assertEqual(self.plugin._verify_no_seeders(self.downloader, self.old)[0], verdict)
        self.assertTrue(self.plugin._automatic_source(Obj(username='QB种子优化Plus')))
        self.assertFalse(self.plugin._automatic_source(Obj(username='API Client')))

    def test_recheck_both_drop_paths_against_live_session(self):
        for cooling in (False, True):
            for key, value in (('dlspeed', 1), ('num_seeds', 1), ('progress', .0001),
                               ('completed', 1), ('downloaded', 1)):
                self.advance(21601)
                current = copy(self.old)
                setattr(current, key, value)
                self.torrents['old'] = current
                if cooling:
                    self.plugin._record_miss('old', 'NO_CANDIDATE', True, True, self.old.added_on)
                self.assertFalse(self.replace(self.old)[0])
        self.qbc.torrents_delete.assert_not_called()

    def tv(self, seasons, old_names, new_names):
        self.media.type = MediaType.TV
        title = 'Knot.' + '.'.join(f'S{s:02}' for s in seasons)
        self.old.name = title + '.1080p'
        self.files['old'] = [self.file(name + '.mkv') for name in old_names]
        new = self.torrent('new', title + '.2160p', added_on=self.clock.time(),
                           files=[self.file(name + '.mkv') for name in new_names])
        entry = dict(old_save_path=self.old.save_path, candidate_tmdbid=42, seasons=seasons,
                     submitted_at=self.clock.time(), episodes=[])
        return self.downloader, self.old, new, self.files['new'], entry

    def test_episode_coverage_preserves_seasons_and_supports_single_season(self):
        args = self.tv([1, 2], ['S01E01', 'S02E01'], ['S01E01', 'S01E02'])
        self.assertEqual(self.plugin._replacement_ready_detail(*args), (False, 'episode_uncovered'))
        args[3][1].name = 'S02E01.mkv'
        self.assertTrue(self.plugin._replacement_ready(*args))
        args[3][1].name = 'E01.mkv'
        self.assertEqual(self.plugin._replacement_ready_detail(*args), (False, 'unparsed_media'))
        self.advance(2)
        self.old.added_on += 1
        self.assertTrue(self.plugin._replacement_ready(*self.tv([1], ['E01'], ['S01E01'])))

    def test_old_multiseason_package_never_submits_flattened_episode_numbers(self):
        self.tv([1, 2], ['S01E02', 'S02E02'], ['S01E02', 'S02E02'])
        self.files['old'][0].priority = 0
        self.search.process.return_value = [self.candidate('Knot.S01.S02.Complete.2160p')]
        self.submit.return_value = 'other'
        self.assertEqual(self.replace(self.old), (False, None))
        self.assertIsNone(self.submit.call_args.kwargs['episodes'])
        self.assertEqual(self.plugin.data['replacement_pending']['old']['episode_pairs'], [[2, 2]])

    def test_cooling_cannot_delete_after_selection_includes_unparsed_media(self):
        self.tv([1], ['S01E01', 'Bonus'], ['S01E01'])
        self.plugin._record_miss('old', 'NO_CANDIDATE', True, True, self.old.added_on)
        self.assertFalse(self.replace(self.old)[0])
        self.search.process.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_replacement_detail_reasons_and_legacy_boolean(self):
        args = self.tv([1], ['S01E01'], ['S01E01'])
        new = args[2]
        for update, reason in (({'old_added_on': 1}, 'stale_session'), ({'new_hash': 'other'}, 'hash_mismatch'),
                               ({'candidate_tmdbid': 0}, 'media_mismatch'), ({'seasons': [2]}, 'season_mismatch'),
                               ({'old_save_path': '/changed'}, 'path_changed')):
            with patch.dict(args[-1], update):
                self.assertEqual(self.plugin._replacement_ready_detail(*args), (False, reason))
                self.assertIs(self.plugin._replacement_ready(*args), False)
        for name, reason in (('Knot.S01.Special', 'special_mismatch'), ('Knot.S01.BDMV', 'disc_blocked')):
            with patch.object(new, 'name', name):
                self.assertEqual(self.plugin._replacement_ready_detail(*args), (False, reason))
        self.recognize.return_value = None
        self.assertEqual(self.plugin._replacement_ready_detail(*args), (False, 'recognize_error'))

    def test_unparsed_selected_old_media_never_disappears(self):
        args = self.tv([1], ['S01E01', 'Extra', 'S01E03'], ['S01E01', 'S01E03'])
        self.assertEqual(self.plugin._replacement_ready_detail(*args), (False, 'unparsed_media'))
        self.plugin._evidence_cache['old']['moved'] = {0}
        self.assertFalse(self.plugin._replacement_ready(*args))
        self.plugin._evidence_cache['old']['moved'] = {1}
        self.assertTrue(self.plugin._replacement_ready(*args))
        self.plugin._evidence_cache['old']['moved'].clear()
        self.search.process.return_value = [self.candidate('Knot.S01.Complete.2160p')]
        self.assertFalse(self.replace(self.old)[0])
        self.submit.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def pending(self):
        self.search.process.return_value = [self.candidate()]
        self.submit.return_value = 'new'
        self.assertEqual(self.replace(self.old), (False, None))
        return self.torrent('new', 'Knot.2021.2160p', added_on=self.clock.time())

    def test_conflict_blocks_only_wrong_session_once(self):
        new = self.pending()
        self.files['new'][0].name = 'Other.2021.mkv'
        result = self.plugin._reconcile_replacement_pending(self.downloader, 'qb')['old']
        self.assertEqual((result['status'], result['reason'], result['detail']),
                         ('failed', 'IDENTITY_UNCONFIRMED', 'media_mismatch'))
        self.assertEqual(self.plugin.data['replacement_miss']['old']['added_on'], self.old.added_on)
        self.assertEqual(self.plugin._reconcile_replacement_pending(self.downloader, 'qb'), {})
        self.assertEqual(len(self.plugin._events['kept']), 1)
        self.advance(1)
        self.assertIn('new', self.plugin._pending_hashes())
        new.added_on += 1
        self.plugin._prune_downloader_state('qb', [self.old, new])
        self.assertNotIn('new', self.plugin._pending_hashes())
        self.qbc.torrents_delete.assert_not_called()

    def test_unknown_files_expire_and_pending_save_is_checked(self):
        self.pending()
        self.qbc.torrents_files.side_effect = TimeoutError()
        self.assertEqual(self.plugin._reconcile_replacement_pending(self.downloader, 'qb')['old']['status'], 'pending')
        self.advance(900)
        self.assertEqual(self.plugin._reconcile_replacement_pending(self.downloader, 'qb')['old']['status'], 'failed')
        self.qbc.torrents_delete.assert_not_called()

    def test_post_submit_storage_error_reserves_space_and_protects_both(self):
        save = self.plugin.save_data

        def fail_pending(key, data):
            if key == 'replacement_pending' and data['old']['new_hash']:
                return False
            return save(key, data)

        self.plugin.save_data = fail_pending
        self.search.process.return_value = [self.candidate()]
        self.submit.return_value = 'new'
        self.assertEqual(self.replace(self.old)[1]['reason'], 'PENDING_SAVE_FAILED')
        self.assertTrue({'old', 'new'} <= self.plugin._protected_hashes)
        self.assertEqual(self.plugin._spool_reserved, 1000)
        self.qbc.torrents_delete.assert_not_called()

    def test_transient_post_submit_failure_recovers_same_binding_next_round(self):
        save = self.plugin.save_data

        def fail_binding(key, data):
            if key == 'replacement_pending' and data.get('old', {}).get('new_hash'):
                raise OSError('write failed')
            return save(key, data)

        self.search.process.return_value = [self.candidate()]
        self.submit.return_value = 'new'
        with patch.object(self.plugin, 'save_data', side_effect=fail_binding):
            self.assertEqual(self.replace(self.old)[1]['reason'], 'PENDING_SAVE_FAILED')
        self.assertIsNone(self.plugin.data['replacement_pending']['old']['new_hash'])
        self.advance(30)
        self.torrent('new', 'Knot.2021.2160p', added_on=self.clock.time())
        self.assertTrue({'new', 'old'} <= self.plugin._pending_hashes())
        result = self.plugin._reconcile_replacement_pending(self.downloader, 'qb')
        self.assertEqual(result['old']['status'], 'replaced')
        self.assertFalse(self.plugin.data['replacement_submitted']['qb'])
        self.assertFalse(self.plugin._pending_hashes())
        self.submit.assert_called_once()

    def test_success_and_failure_count_once_in_sync_and_cross_round_reconciliation(self):
        self.search.process.return_value = [self.candidate()]

        def submit(**kwargs):
            self.torrent('new', 'Knot.2021.2160p', added_on=self.clock.time())
            return 'new'

        self.submit.side_effect = submit
        args = self.downloader, self.old, [self.old], '换种', '测试'
        self.assertEqual(self.plugin._replace_torrent(*args, source='timeout'), (True, None))
        self.assertEqual(self.plugin._reconcile_replacement_pending(self.downloader, 'qb'), {})
        self.assertEqual(len(self.plugin._events['replaced']), 1)
        self.assertEqual(self.plugin._metrics['admission']['replacement_replaced'], 1)
        self.advance(1)
        self.assertFalse(self.plugin._reconcile_replacement_pending(self.downloader, 'qb'))
        self.assertEqual(self.plugin._metrics['admission']['replacement_replaced'], 1)
        self.qbc.torrents_delete.assert_called_once()

    def test_delayed_existing_and_wrong_returned_hash_do_not_pollute_history(self):
        new = self.pending()
        new.added_on -= 300
        p = self.plugin
        result = p._reconcile_replacement_pending(self.downloader, 'qb')['old']
        self.assertEqual(result['reason'], 'CONFLICT_EXISTING')
        self.assertFalse(p.data.get('redownload_history'))
        self.assertEqual(p.data['replacement_conflicts']['qb']['old']['items'][0]['conflict_hash'], 'new')
        self.advance(1)
        p._ownership_torrents = [self.old, new]
        self.search.process.return_value = [self.candidate(infohash='expected')]

        def submit(**kwargs):
            self.torrent('unexpected', 'Knot.2021.2160p', added_on=self.clock.time())
            return 'unexpected'

        self.submit.side_effect = submit
        ok, failure = self.replace(self.old)
        self.assertFalse(ok)
        self.assertEqual((failure['reason'], failure['detail']), ('IDENTITY_UNCONFIRMED', 'hash_mismatch'))
        self.assertIn('unexpected', p._pending_hashes())
        self.assertFalse(p.data.get('redownload_history'))
        self.assertEqual(p._metrics['admission']['replacement_failed'], 2)
        self.qbc.torrents_delete.assert_not_called()

    def test_unsafe_record_only_leaves_old_until_path_taken_over(self):
        self.pending()
        (self.root / (self.files['old'][0].name + '.!qB')).write_bytes(b'partial')
        self.plugin._can_delete_files = Mock(return_value=False)
        self.assertEqual(self.plugin._reconcile_replacement_pending(self.downloader, 'qb')['old']['status'], 'pending')
        self.assertEqual(self.plugin._metrics['admission']['replacement_deferred_orphan_risk'], 1)
        self.qbc.torrents_delete.assert_not_called()
        self.files['new'] = self.files['old']
        self.assertEqual(self.plugin._reconcile_replacement_pending(self.downloader, 'qb')['old']['status'], 'replaced')
        self.assertEqual(self.plugin._reconcile_replacement_pending(self.downloader, 'qb'), {})
        self.qbc.torrents_delete.assert_called_once_with(torrent_hashes='old', delete_files=False)


class RecheckTests(SchedulingReplay):
    def pack(self, state):
        files = [self.file('Pack/E00.mkv', progress=1)]
        files.extend(self.file(f'Pack/E{i}.mkv', size=GIB) for i in range(1, 8))
        self.rows = [self.row('Pack/E00.mkv')]
        return self.new('pack', state=state, seq_dl=True, progress=.1,
                        files=files, content_path=str(self.root / 'Pack'))

    def test_stopped_sync_and_resume_skip_recheck_until_selection_changes(self):
        task = self.pack('stoppedDL')
        admission = self.metrics()['admission']
        self.plugin._sync_moved_files(self.downloader, self.snapshot())
        self.assertEqual(self.files['pack'][0].priority, 0)
        self.assertEqual(self.plugin.data['file_upload_guard']['qb']['pack']['skipped'], [0])
        self.assertEqual(admission['paused_recheck_avoided'], 1)
        self.assertEqual(self.plugin.data['moved_synced_state']['qb']['pack']['moved'], [0])
        self.next_round()
        task.state = 'downloading'
        self.plugin._sync_moved_files(self.downloader, self.snapshot())
        self.qbc.torrents_recheck.assert_not_called()
        self.next_round()
        self.files['pack'][2].priority = 0
        self.plugin._sync_moved_files(self.downloader, self.snapshot())
        self.qbc.torrents_recheck.assert_called_once()

    def test_main_and_quick_recheck_session_before_priority(self):
        task = self.pack('stoppedDL')
        for quick in (True, False):
            for key, change in (('added_on', 1), ('save_path', '/other')):
                self.next_round()
                before = self.snapshot()[0]
                self.plugin._quick_mode = quick
                self.plugin._upload_blocked(self.downloader, before)
                setattr(task, key, change)
                self.assertFalse(self.plugin._skip_moved_files_verified(self.downloader, before, {0}))
                setattr(task, key, getattr(before, key))
        self.qbc.torrents_file_priority.assert_not_called()

    def test_successful_error_recheck_snapshot_and_fresh_evidence(self):
        task = self.pack('error')
        self.plugin.data['threshold_paused'] = ['pack']
        metrics = self.metrics()['admission']
        self.plugin._sync_moved_files(self.downloader, self.snapshot())
        self.assertIn('pack', self.plugin._recheck_snapshots)
        task.state = 'checkingDL'
        self.snapshot()
        reserve = lambda: self.plugin._owner_reservations(self.downloader, set(), 20 * GIB)['pack']['weight']
        self.assertEqual(reserve(), 3 * GIB)
        self.rows.append(self.row('Pack/E1.mkv', status=False, id=3))
        self.assertEqual(reserve(), 7 * GIB)
        self.assertEqual(metrics['recheck_seq_reservations'], 1)
        self.assertEqual(metrics['recheck_full_reservations'], 1)

    def test_error_handler_recheck_requires_positive_verified_file_evidence(self):
        self.plugin._enable_error_handle = True
        task = self.new('errors', state='missingFiles', seq_dl=True,
                        files=[self.file(f'E{i}.mkv', size=GIB) for i in range(6)])
        for file in self.files['errors']:
            (self.root / file.name).touch()
        self.plugin.data['threshold_paused'] = ['errors']
        self.plugin._handle_error_torrents(self.downloader, self.snapshot(), 'qb')
        self.assertIn('errors', self.plugin._recheck_snapshots)
        guard = self.plugin._evidence_cache[task.hash]
        files = self.plugin._get_torrent_files(self.downloader, task.hash)
        info = self.plugin._remaining_download_info(self.downloader, task)
        for field, value in (('progress_known', False), ('size', 0), ('progress', 1.01)):
            with patch.object(files[0], field, value):
                self.assertFalse(self.plugin._safe_recheck_info(guard, files, info))
        self.assertFalse(self.plugin._safe_recheck_info(dict(guard, moved={0}), files, info))
        self.assertFalse(self.plugin._safe_recheck_info(guard, files, (*info[:3], 2, 0)))

    def test_checking_is_reserved_once_for_spool_and_disk(self):
        task = self.pack('checkingDL')
        self.files['pack'][0].priority = 0
        self.plugin._enable_spool_guard = True
        self.plugin._refresh_spool = Mock()
        self.sized('small', 2)
        self.budget(100)
        self.plugin._spool_admit_bytes = GIB
        self.plugin._start_reservations[task.hash] = (task.added_on, 7 * GIB)
        self.plugin._spool_reserved = 7 * GIB
        metrics = self.metrics()['admission']
        self.schedule()
        self.assertEqual(metrics['owner_reserved_bytes'], 7 * GIB)
        self.assertEqual(metrics['spool_overlap_bytes'], 7 * GIB)
        self.assertEqual(metrics['budget_bytes'], GIB)
        self.downloader.start_torrents.assert_not_called()
        self.plugin._start_reservations.clear()
        self.plugin._spool_reserved = 0
        self.plugin._spool_admit_bytes = 8 * GIB
        self.schedule()
        self.assertEqual(metrics['budget_bytes'], GIB)
        self.downloader.start_torrents.assert_not_called()

    def test_main_selection_change_before_skip_cancels_write(self):
        self.pack('downloading')
        task = self.snapshot()[0]
        self.assertFalse(self.plugin._upload_blocked(self.downloader, task))
        self.files['pack'][2].priority = 0
        self.assertFalse(self.plugin._skip_moved_files_verified(self.downloader, task, {0}))
        self.qbc.torrents_file_priority.assert_not_called()
        self.assertNotIn('moved_synced_state', self.plugin.data)

    def test_rejected_recheck_and_cross_round_checking(self):
        task = self.pack('missingFiles')
        self.qbc.torrents_recheck.return_value = False
        self.plugin._sync_moved_files(self.downloader, self.snapshot())
        self.assertFalse(self.plugin._recheck_snapshots)
        task.state = 'checkingDL'
        self.next_round()
        metrics = self.metrics()['admission']
        self.plugin._owner_reservations(self.downloader, set(), 20 * GIB)
        self.assertEqual(metrics['cross_round_checking_bytes'], 7 * GIB)


class QuickFallbackTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.plugin._enabled = True
        self.plugin.data['backlog_drain_state'] = {'qb': True}
        self.task = self.sized('paused', 5, time_active=7200)
        self.plugin._save_threshold_paused({'paused'}, self.snapshot())
        self.plugin.data['speed_ema_meta'] = {'qb': {'paused': self.entry(self.task, ema=2)}}

    def refill(self):
        self.sample(100)
        return self.plugin.quick_refill()

    def test_one_healthy_task_per_round_and_owner_cleanup(self):
        second = self.sized('second', 3, time_active=7200)
        self.plugin._save_threshold_paused({'paused', 'second'}, self.snapshot())
        self.plugin.data['speed_ema_meta']['qb']['second'] = self.entry(second, ema=3)
        self.assertEqual(self.refill(), 1)
        self.assertEqual(second.state, 'downloading')
        self.assertEqual(self.plugin.data['threshold_paused'], ['paused'])
        self.assertEqual(self.plugin.data['threshold_paused_owners']['qb'], {'paused': self.task.added_on})
        self.assertEqual(self.plugin.data['threshold_switch']['second']['action'], 'resume')
        self.assertIn('quick_paused_fallback_started', str(self.log.info.call_args_list))
        self.assertEqual(len(self.plugin.data['admission_times']['qb']), 1)

    def test_weak_ownership_and_bad_health_do_not_start(self):
        p = self.plugin
        original = p.data.pop('threshold_paused_owners')
        self.assertEqual(self.refill(), 0)
        p.data['threshold_paused_owners'] = original
        for table, detail in (
                ('threshold_paused_owners', self.task.added_on - 1),
                ('recent_dead', self.entry(self.task, until=self.clock.time() + 3600)),
                ('slow_backlog_state', self.entry(self.task, confirmed_slow=True)),
                ('slow_hard_cooldown', self.entry(self.task, until=self.clock.time() + 3600)),
                ('speed_ema_meta', self.entry(self.task, ema=1.99)),
                ('probe_speed_meta', self.entry(self.task, speed=0)),
                ('file_upload_guard', self.entry(self.task, guard_paused=True)),
                ('add_stopped_backoff', self.entry(self.task, reason='files', until=self.clock.time() + 3600))):
            with self.subTest(table=table), patch.dict(p.data, {table: {'qb': {'paused': detail}}}):
                self.clock.sleep(60)
                self.assertEqual(self.refill(), 0)
        p.data['threshold_switch'] = {'paused': self.entry(self.task, action='pause', downloader='qb', yield_pause=True)}
        self.clock.sleep(60)
        self.assertEqual(self.refill(), 0)
        self.downloader.start_torrents.assert_not_called()

    def test_unmeasured_requires_recent_tracker_and_measured_zero_veto(self):
        p = self.plugin
        p.data['probed_seeders'] = {'qb': {'paused': self.entry(self.task, source='tracker', seeders=9)}}
        p.data['speed_ema_meta']['qb']['paused']['ema'] = 0
        self.assertEqual(self.refill(), 0)
        p.data.pop('speed_ema_meta')
        self.clock.sleep(60)
        p.data['probed_seeders']['qb']['paused']['seeders'] = 4
        self.assertEqual(self.refill(), 0)
        self.clock.sleep(60)
        p.data['probed_seeders']['qb']['paused']['seeders'] = 5
        self.assertEqual(self.refill(), 1)

    def test_active_or_regular_start_preempts_fallback(self):
        run = self.sized('other', 1, state='downloading', dlspeed=MIB)
        self.assertEqual(self.refill(), 0)
        self.clock.sleep(60)
        run.dlspeed = 0
        self.sized('new', 1)
        self.assertEqual(self.refill(), 1)
        self.downloader.start_torrents.assert_called_once_with(ids=['new'])

    def test_unconfirmed_start_keeps_pause_ownership_and_reserved_budget(self):
        self.downloader.start_torrents.side_effect = lambda ids: True
        self.assertEqual(self.refill(), 0)
        self.assertTrue(self.plugin._uncertain_start)
        self.assertEqual(self.plugin._spool_reserved, 5 * GIB)
        self.assertEqual(self.plugin.data['threshold_paused'], ['paused'])
        self.assertEqual(self.plugin.data['threshold_paused_owners']['qb']['paused'], self.task.added_on)
        self.assertNotIn('paused', self.plugin.data.get('threshold_switch', {}))

    def test_quick_budget_quota_and_first_six_deep_checks(self):
        self.plugin._get_free_space_gb.return_value = self.plugin._min_disk_space_threshold + 9
        self.assertEqual(self.refill(), 0)
        self.plugin._get_free_space_gb.return_value = 200
        self.clock.sleep(60)
        with patch.object(self.plugin, '_admission_slots', return_value=0):
            self.assertEqual(self.refill(), 0)
        for i in range(7):
            task = self.sized(f'other{i}', 3, time_active=7200)
            self.plugin.data['speed_ema_meta']['qb'][task.hash] = self.entry(task, ema=3)
            self.files[task.hash] = []
        self.plugin._save_threshold_paused(set(self.torrents), self.snapshot())
        self.clock.sleep(60)
        self.assertEqual(self.refill(), 0)
        self.assertEqual(len(self.plugin._checked_new), 6)
        self.downloader.start_torrents.assert_not_called()

    def test_file_evidence_and_overbudget_then_sequential_discount(self):
        self.plugin._get_free_space_gb.return_value = 65
        self.files['paused'] = [self.file(f'Pack/E{i}.mkv', size=4 * GIB) for i in range(7)]
        self.assertEqual(self.refill(), 0)
        self.clock.sleep(60)
        self.task.seq_dl = True
        del self.files['paused'][0].progress
        self.assertEqual(self.refill(), 0)
        self.clock.sleep(60)
        self.files['paused'][0].progress = 0
        self.assertEqual(self.refill(), 1)
        self.assertEqual(self.plugin._spool_reserved, 12 * GIB)

    def test_async_qb_start_confirms_within_short_poll_and_reject_reason(self):
        started = [False]
        post_polls = [0]
        original_info = self.qbc.torrents_info.side_effect

        def delayed_start(ids):
            started[0] = True
            return True

        def poll_info(torrent_hashes=None):
            if started[0] and torrent_hashes == 'paused':
                post_polls[0] += 1
                if post_polls[0] >= 2:
                    self.task.state = 'downloading'
            return original_info(torrent_hashes=torrent_hashes)

        self.downloader.start_torrents.side_effect = delayed_start
        self.qbc.torrents_info.side_effect = poll_info
        self.assertEqual(self.refill(), 1)
        self.assertEqual(post_polls[0], 2)
        self.assertEqual(self.task.state, 'downloading')
        self.assertFalse(self.plugin._uncertain_start)
        self.assertNotIn('paused', self.plugin.data['threshold_paused'])

        self.clock.sleep(60)
        blocked = self.sized('blocked', 5, time_active=7200)
        self.files['blocked'] = [self.file('Shared/a.mkv', size=5 * GIB)]
        self.new('active_owner', state='downloading', dlspeed=0, files=[self.file('Shared/a.mkv', size=5 * GIB)])
        self.plugin._save_threshold_paused({'blocked'}, self.snapshot())
        self.plugin.data['speed_ema_meta']['qb']['blocked'] = self.entry(blocked, ema=5)
        self.task.progress = 1
        self.task.state = 'stoppedUP'
        self.assertEqual(self.refill(), 0)
        self.assertIn('"skip_reason": "rejected"', str(self.log.info.call_args_list[-1]))


class SearchBudgetTests(OptimizerCase):
    def setUp(self):
        super().setUp()
        self.plugin._enable_zero_seed_clean = True
        self.plugin._enable_timeout_clean = True
        self.plugin._timeout_hours = 1

    def test_single_flight_across_instances_discards_late_results(self):
        started = threading.Event()
        release = threading.Event()

        def delayed(**kwargs):
            started.set()
            release.wait(3)
            return [self.candidate()]

        self.search.process.side_effect = delayed
        self.plugin.SEARCH_CALL_TIMEOUT = .05
        old = self.torrent()
        try:
            self.assertEqual(self.replace(old)[1]['reason'], 'SEARCH_TIMEOUT')
            self.assertTrue(started.is_set())
            other = self.module.QbOptimizerPlus()
            self.assertEqual(other._search_call(self.search.process, self.clock.time() + 1), 'SEARCH_BUSY')
            second = self.torrent('next')
            self.assertEqual(self.replace(second)[1]['reason'], 'SEARCH_BUSY')
            self.assertNotIn('next', self.plugin.data['replacement_miss'])
            self.assertEqual(self.plugin._replacement_searches, 1)
            self.search.process.assert_called_once()
        finally:
            release.set()
            self.assertTrue(self.module._SEARCH_LOCK.acquire(timeout=2))
            self.module._SEARCH_LOCK.release()
        self.submit.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()
        self.assertNotIn('redownload_history', self.plugin.data)
        self.assertFalse(self.plugin._verified_empty_search(old))

    def test_keyword_second_page_timeout_even_with_first_page_candidate(self):
        self.plugin._cleanup_deadline = self.clock.time() + 2
        self.search.search_by_title.side_effect = lambda page, **kw: (
            [self.candidate()] if not page else self.clock.sleep(3) or [])
        self.assertEqual(self.replace(self.torrent())[1]['reason'], 'SEARCH_TIMEOUT')
        self.assertEqual(self.search.search_by_title.call_count, 2)
        self.submit.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_pagination_cap_backs_off_without_drop_or_yield(self):
        task = self.torrent()
        self.search.search_by_title.return_value = [self.candidate(seeders=0)]
        self.assertEqual(self.replace(task)[1]['reason'], 'SEARCH_TIMEOUT')
        self.assertEqual(self.search.search_by_title.call_count, 3)
        miss = self.plugin._get_replacement_miss(task.hash)
        self.assertEqual(miss['retry_after'], miss['ts'] + 900)
        self.assertEqual(self.plugin._replacement_cooling_hashes([task]), {task.hash})
        self.assertFalse(self.plugin._replacement_cooling_hashes([task], include_timeout=False))
        self.assertFalse(self.plugin._replacement_resume_hold(task))
        self.advance(899)
        self.assertEqual(self.replace(task), (False, None))
        self.search.process.assert_called_once()
        self.advance(1)
        self.assertFalse(self.plugin._replacement_cooling_hashes([task]))
        self.assertEqual(self.replace(task)[1]['reason'], 'SEARCH_TIMEOUT')
        self.assertEqual(self.search.process.call_count, 2)
        self.qbc.torrents_delete.assert_not_called()

    def test_pagination_cap_still_selects_valid_candidate(self):
        task = self.torrent()
        good = self.candidate('Knot.2021.2160p', seeders=20)
        filler = self.candidate('Knot.2021.1080p', seeders=0)
        self.search.search_by_title.side_effect = lambda page, **kw: [good] if page == 0 else [filler]
        self.submit.return_value = 'new'
        self.assertEqual(self.replace(task), (False, None))
        self.assertEqual(self.search.search_by_title.call_count, 3)
        self.submit.assert_called_once()
        self.assertIn('old', self.plugin.data['replacement_pending'])

    def test_standalone_timeout_routes_positive_tracker_once_and_never_drops(self):
        task = self.slow(num_complete=0)
        self.qbc.torrents_trackers.return_value = [dict(status=2, num_seeds=1)]
        p = self.plugin
        for _ in range(2):
            queue = p._clean_timeout_torrents(self.downloader, [task], 'qb', collect=True)
            self.assertEqual(len(queue), 1)
            self.assertFalse(queue[0][-1])
        self.qbc.torrents_trackers.assert_called_once()
        task.state = 'downloading'
        task.time_active = 86400
        self.assertEqual(p._clean_timeout_torrents(self.downloader, [task], 'qb')[0], 0)
        self.qbc.torrents_delete.assert_not_called()

    def test_conflict_cache_bypasses_history_then_releases_on_session_change(self):
        old = self.torrent()
        owner = self.torrent('owner')
        self.plugin._ownership_torrents = [old, owner]
        self.submit.return_value = 'owner'
        self.search.process.return_value = [self.candidate()]
        for _ in range(2):
            self.assertEqual(self.replace(old)[1]['reason'], 'CONFLICT_EXISTING')
            self.advance(60)
            self.plugin._ownership_torrents = [old, owner]
        self.submit.assert_called_once()
        self.assertFalse(self.plugin.data.get('redownload_history'))
        owner.added_on += 1
        self.submit.return_value = 'new'
        self.assertEqual(self.replace(old), (False, None))
        self.assertEqual(self.submit.call_count, 2)
        self.assertFalse(self.plugin.data['replacement_conflicts']['qb'])

    def test_conflict_expiry_disappearance_old_session_and_alternative(self):
        old = self.torrent()
        owner = self.torrent('owner')
        info = self.plugin._snapshot_torrent(old)
        info['original_media'] = self.media
        candidate = self.candidate()
        alternative = self.candidate('Knot.2021.720p')
        meta = self.module.MetaInfo(old.name)
        self.plugin._ownership_torrents = [old, owner]
        for mode in ('expires', 'old', 'gone'):
            self.plugin._remember_conflict(info, candidate.torrent_info, 'owner', owner.added_on)
            best, _ = self.plugin._select_best_torrent([candidate, alternative], info, meta)
            self.assertIs(best, alternative)
            if mode == 'expires':
                self.clock.sleep(self.plugin.CONFLICT_TTL)
            elif mode == 'old':
                info['added_on'] += 1
            else:
                self.plugin._ownership_torrents = [old]
            self.assertIs(self.plugin._select_best_torrent([candidate], info, meta)[0], candidate)

    def slow(self, key='slow', **kwargs):
        task = self.torrent(key, files=[self.file(key + '.mkv', size=10 * GIB)], time_active=8000,
                            state='stoppedDL', **kwargs)
        p = self.plugin
        p._ownership_torrents = list(self.torrents.values())
        p._save_threshold_paused({key}, [task])
        p._schedule_entries('speed_ema_meta')[key] = dict(added_on=task.added_on, ts=self.clock.time() - 3000,
                                                         active_ema=.2, ema=9)
        self.downloads.get_by_hash.return_value = Obj(username='QB种子优化Plus')
        return task

    def test_managed_paused_uses_active_ema_and_keeps_on_empty_and_cooldown(self):
        task = self.slow()
        p = self.plugin
        self.assertEqual(p._clean_timeout_torrents(self.downloader, [task], 'qb')[0], 0)
        self.search.process.assert_called_once()
        self.assertTrue(p._verified_empty_search(task))
        task.time_active = 86400
        self.assertEqual(p._clean_timeout_torrents(self.downloader, [task], 'qb'), (0, []))
        self.qbc.torrents_delete.assert_not_called()

    def test_pause_rejects_unknown_manual_old_session_guards_sprint_and_resident(self):
        task = self.slow()
        p = self.plugin
        entry = p._schedule_entries('speed_ema_meta')[task.hash]

        def candidates():
            return p._clean_timeout_torrents(self.downloader, [task], 'qb', collect=True)

        self.assertTrue(candidates())
        for field, value in (('added_on', 1), ('active_ema', 4), ('legacy', True), ('active_ema', None)):
            with patch.dict(entry, {field: value}):
                self.assertFalse(candidates())
        with patch.dict(p.data, {'threshold_paused_owners': {}}):
            self.assertFalse(candidates())
        self.downloads.get_by_hash.return_value.username = 'API Client'
        self.assertFalse(candidates())
        self.downloads.get_by_hash.return_value.username = 'RSS'
        with patch.dict(p._evidence_cache[task.hash], {'backlog': True}):
            self.assertFalse(candidates())
        files = p._get_torrent_files(self.downloader, task.hash)
        for progress in (.9, 1):
            with patch.object(files[0], 'progress', progress):
                self.assertFalse(candidates())

    def test_fair_quotas_tracker_routing_and_borrowing(self):
        p = self.plugin
        small = self.torrent('small', num_complete=0, availability=.1, completed=10, time_active=8000)
        large = self.torrent('large', num_complete=0, availability=.1, completed=1000, time_active=8000)
        slow = self.slow(num_complete=0)
        self.qbc.torrents_trackers.side_effect = lambda torrent_hash: [
            dict(status=2, num_seeds=5 if torrent_hash == 'slow' else 0)]
        tasks = [small, large, slow]
        dead = p._clean_zero_seed_torrents(self.downloader, tasks, 'qb', collect=True)
        timeout = p._clean_timeout_torrents(self.downloader, tasks, 'qb', collect=True)
        self.assertEqual([item[0].hash for item in dead], ['large', 'small'])
        self.assertEqual([item[0].hash for item in timeout], ['slow'])
        p._run_replacement_queues(self.downloader, tasks, dead, timeout)
        self.assertEqual(set(p.data['replacement_miss']), {'large', 'slow'})
        self.assertEqual(p._replacement_searches, 2)
        self.assertIn('large', p.data['recent_dead']['qb'])
        self.advance(21601)
        p.data.pop('replacement_miss')
        p._run_replacement_queues(self.downloader, tasks, [dead[0], *dead], [])
        self.assertEqual(set(p.data['replacement_miss']), {'large', 'small'})
        self.assertEqual(p._replacement_searches, 2)
        self.qbc.torrents_delete.assert_not_called()


class DisklessResumeTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.library = self.root / 'library'
        self.library.mkdir()
        (self.library / '分类').mkdir()  # 根目录是空的表示挂载断开
        self.plugin.DISKLESS_TARGET_ROOTS = (str(self.library),)
        self.downloads.get_by_hash.side_effect = lambda key: Obj(download_hash=key, tmdbid=42)

    def completed(self, key, *names):
        return self.new(key, state='pausedUP', progress=1,
                        files=[self.file(name, progress=1) for name in names])

    def audit(self):
        self.plugin._audit_diskless_completed(self.downloader, self.snapshot())
        self.assertFalse(self.plugin._evidence_cache)
        self.assertNotIn('file_upload_guard', self.plugin.data)
        self.qbc.torrents_delete.assert_not_called()
        self.qbc.torrents_file_priority.assert_not_called()
        self.qbc.torrents_recheck.assert_not_called()
        self.downloader.start_torrents.assert_not_called()
        return self.plugin.data['diskless_audit']['qb']

    def test_index_bounds_parsing_and_latest_failure_wins(self):
        self.completed('pack', 'Show.S01E05.mkv')
        target = self.library / 'Show.S01E05.mkv'
        target.write_bytes(bytes(1000))
        good = self.row('Show.S01E05.v2.mkv', dest=str(target), tmdbid=42, seasons='S01', episodes='E05')
        self.rows = [self.row(f'Show.S02E{index:03}.mkv', tmdbid=42) for index in range(499)] + [good]
        with patch.object(self.module, 'MetaInfo', wraps=self.module.MetaInfo) as parser:
            stats = self.audit()
            self.assertEqual(stats['cross_version_complete'], 1)
            self.assertEqual(stats['parse_calls'], parser.call_count)
            self.assertLessEqual(parser.call_count, 3)
        failed = copy(good)
        failed.status = False
        failed.id += 1
        self.rows.append(failed)
        self.assertEqual(self.audit()['identity_conflict'], 1)
        failed.ts += 1
        stats = self.audit()
        self.assertEqual(stats['cross_version_complete'], 0)
        self.assertEqual(stats['upload_unconfirmed'], 1)

    def test_exact_source_cannot_confirm_wrong_destination_episode(self):
        self.completed('pack', 'Show.S01E01.mkv')
        path = self.library / 'Show.S02E01.mkv'
        path.write_bytes(bytes(1000))
        self.rows = [self.row('Show.S01E01.mkv', dest=str(path), tmdbid=42)]
        with patch.object(self.plugin, '_same_size_target') as stat:
            stats = self.audit()
            self.assertEqual(stats['identity_conflict'], 1)
            self.assertEqual(stats['exact_complete'], 0)
            stat.assert_not_called()

    def test_multiple_large_packs_yield_without_advancing_unfinished_cursor(self):
        for key in 'abc':
            self.completed(key, f'{key}.mkv')
        original = self.qbc.torrents_files.side_effect
        keys = []

        def delayed(torrent_hash):
            keys.append(torrent_hash)
            if torrent_hash != 'c':
                self.clock.sleep(6)
            return original(torrent_hash)

        self.qbc.torrents_files.side_effect = delayed
        for _ in range(4):
            self.assertEqual(self.audit()['cursor'], 0)
        self.assertEqual(self.audit()['completed'], 1)
        self.assertEqual(keys[:5], ['a', 'a', 'b', 'b', 'c'])
        self.plugin._audit_diskless_completed(self.downloader, [])
        self.assertNotIn('qb', self.plugin.data['diskless_audit_progress'])

    def test_completion_is_per_file_and_selection(self):
        self.completed('multi', 'a.mkv', 'b.mkv', 'c.mkv')
        self.files['multi'][0].priority = 0
        self.files['multi'][1].progress = .99
        path = self.library / 'out.mkv'
        path.write_bytes(bytes(1000))
        self.rows = [self.row(name, dest=str(path)) for name in ('a.mkv', 'b.mkv', 'c.mkv')]
        stats = self.audit()
        self.assertEqual(stats['files'], {'exact': 1, 'incomplete': 1, 'unselected': 1})
        self.assertEqual(stats['exact_complete'], 0)

    def test_movie_cross_version_and_untrusted_or_symlinked_target(self):
        self.completed('film', 'Film.2020.1080p.mkv')
        self.downloads.get_by_hash.side_effect = None
        self.downloads.get_by_hash.return_value = Obj(download_hash='film', tmdbid=42, type=MediaType.MOVIE)
        path = self.library / 'Film.2020.mkv'
        path.write_bytes(bytes(1000))
        row = self.row('Film.2020.2160p.mkv', tmdbid=42, type='电影', dest=str(path))
        self.rows = [row]
        self.assertEqual(self.audit()['cross_version_complete'], 1)
        outside = self.root / 'outside.mkv'
        outside.write_bytes(bytes(1000))
        link = self.library / 'link.mkv'
        link.symlink_to(outside)
        for dest in (outside, link, 'relative.mkv', self.library / '..' / 'outside.mkv'):
            row.dest = str(dest)
            with patch.object(self.plugin, '_same_size_target') as stat:
                self.assertEqual(self.audit()['upload_unconfirmed'], 1)
                stat.assert_not_called()

    def test_resume_after_two_timeouts_yields_to_next_torrent(self):
        self.completed('a', *(f'Pack/E{i}.mkv' for i in range(5)))
        self.completed('b', 'B.mkv')
        called = []
        original = self.plugin._diskless_file_status

        def expensive(torrent, file, *args):
            called.append((torrent.hash, file.index))
            answer = original(torrent, file, *args)
            if torrent.hash == 'a':
                self.clock.sleep(3)
            return answer

        self.plugin._diskless_file_status = expensive
        first = self.audit()
        self.assertEqual((first['checked'], first['completed'], first['deferred'], first['cursor']), (1, 0, 1, 0))
        second = self.audit()
        self.assertEqual((second['cursor'], second['resumed_files']), (0, 2))
        third = self.audit()
        self.assertEqual((third['resumed_files'], third['completed']), (4, 2))
        self.assertEqual(called, [('a', 0), ('a', 1), ('a', 2), ('a', 3), ('b', 0), ('a', 4)])
        self.assertFalse(self.plugin.data['diskless_audit_progress']['qb'])

    def test_changed_selection_and_new_session_discard_partial_scan(self):
        task = self.completed('a', 'E01.mkv', 'E02.mkv', 'E03.mkv')
        original = self.plugin._diskless_file_status

        def slow(*args):
            result = original(*args)
            self.clock.sleep(6)
            return result

        self.plugin._diskless_file_status = slow
        self.assertEqual(self.audit()['deferred'], 1)
        self.files['a'][1].priority = 0
        self.assertEqual(self.audit()['resumed_files'], 0)
        task.added_on += 1
        self.assertEqual(self.audit()['resumed_files'], 0)

    def test_cross_version_parent_season_range_episodes_and_noisy_row(self):
        self.completed('pack', 'Show.S01/Show.S01E05.mkv')
        target = self.library / 'Show (2024) - S01E05 - 1080p.mkv'
        target.write_bytes(bytes(1000))
        # 源文件名仅含集号（季号在父目录及数据库 seasons 字段），且同键混入一条错季噪声记录。
        good = self.row('Show.S01/E05.mkv', dest=str(target), tmdbid=42, seasons='S01', episodes='E05', id=2)
        noisy = self.row('Show.S02E05.bad.mkv', dest=str(target), tmdbid=42, seasons='S01', episodes='E05', id=1)
        self.rows = [noisy, good]
        self.assertEqual(self.audit()['cross_version_complete'], 1)
        self.assertEqual(self.plugin._parse_number_spec('E01-E04'), {1, 2, 3, 4})
        self.assertEqual(self.plugin._parse_number_spec('E15~16'), {15, 16})

    def test_deferred_giant_pack_moves_behind_all_normal_tasks(self):
        for key in ('a', 'b', 'c', 'd'):
            self.completed(key, f'{key}.mkv')
        original = self.qbc.torrents_files.side_effect
        seen = []

        def delayed(torrent_hash):
            seen.append(torrent_hash)
            if torrent_hash == 'a':
                self.clock.sleep(6)
            return original(torrent_hash)

        self.qbc.torrents_files.side_effect = delayed
        self.audit()
        self.audit()
        third = self.audit()
        self.assertEqual(third['completed'], 3)
        self.assertEqual(seen[:5], ['a', 'a', 'b', 'c', 'd'])


class SchedulingSafetyTests(SchedulingReplay):
    def test_no_zero_or_weak_replacement_becomes_hot_via_tracker(self):
        task = self.sized('candidate', 3)
        p = self.plugin
        p._schedule_entries('probed_seeders')[task.hash] = self.entry(task, seeders=50, source='tracker')
        self.assertTrue(p._is_hot_for_selection(task, None))
        self.assertFalse(p._is_hot_for_selection(task, 0, 8))
        for speed in (0, .1):
            p._schedule_entries('probe_speed_meta')[task.hash] = self.entry(task, speed=speed)
            self.assertFalse(p._is_hot_for_selection(task, None))
        p._schedule_entries('probe_speed_meta').clear()
        p._schedule_entries('probed_seeders')[task.hash]['source'] = 'fallback'
        self.assertFalse(p._is_hot_for_selection(task, None))

    def test_hard_cooldown_two_real_resume_intervals_and_session_expiry(self):
        task = self.sized('slow', 4, time_active=8000)
        p = self.plugin
        for attempt in range(2):
            p._track_threshold_resume(task)
            self.clock.sleep(300)
            task.downloaded += 4 * MIB
            p._schedule_entries('speed_ema_meta')['slow'] = self.entry(task, ema=.04)
            p._track_threshold_pause(task, self.clock.time())
            self.assertEqual(p._hard_cooling(task), attempt == 1)
        self.assertEqual(p.data['slow_hard_cooldown']['qb']['slow']['until'], self.clock.time() + 3600)
        p._save_threshold_paused({'slow'}, self.snapshot())
        for quick in (False, True):
            self.next_round(1)
            p._quick_mode = quick
            self.assertFalse(p._start_guarded(self.downloader, task, paused_by_plugin={'slow'}))
            self.assertEqual(p._last_start_detail, 'slow_hard_cooldown')
        self.next_round(1800)
        self.schedule()
        self.downloader.start_torrents.assert_not_called()
        task.added_on += 1
        self.assertFalse(p._hard_cooling(task))
        task.added_on -= 1
        self.next_round(1798)
        self.assertFalse(p._hard_cooling(task))

    def test_hard_cooldown_resets_on_byte_or_speed_recovery(self):
        task = self.sized('slow', 4)
        p = self.plugin
        for speed, delta in ((0, 0), (0, 5 * MIB), (.01, 0), (.05, 0), (.01, 0)):
            p._track_threshold_resume(task)
            self.clock.sleep(300)
            task.downloaded += delta
            p._schedule_entries('speed_ema_meta')['slow'] = self.entry(task, ema=speed)
            p._track_threshold_pause(task, self.clock.time())
            self.assertFalse(p._hard_cooling(task))

    def test_oversize_normal_rounds_clear_rotation_but_keep_daily_limit(self):
        task = self.sized('large', 20)
        notified = set()

        def check(over):
            return self.plugin._oversize_alerts([(task, task.size)] if over else [], ['large'], notified, self.clock.time())

        self.assertTrue(check(True))
        stamp = self.clock.time()
        self.clock.sleep(60)
        check(False)
        check(False)
        self.assertFalse(notified)
        self.assertFalse(check(True))
        entry = self.plugin.data['oversize_state']['qb']['large']
        self.assertEqual(entry['last_alert_at'], stamp)
        self.assertEqual(entry['ts'], self.clock.time())
        self.clock.sleep(86340)
        self.assertTrue(check(True))
        task.added_on += 1
        self.assertTrue(check(True))
        self.plugin._current_downloader = 'elsewhere'
        self.assertTrue(check(True))

    def test_upload_confirmation_budget_and_deadline_do_not_change_probe_delays(self):
        p = self.plugin
        self.assertEqual(p.GUARD_PAUSE_CONFIRM_DELAYS, (.2, .3, .5))
        p._enable_spool_guard = True
        self.sample(20)
        self.write_receipts()
        self.downloader.stop_torrents.side_effect = lambda ids: True
        started = self.clock.time()
        for index in range(5):
            name = f'pack{index}'
            task = self.new(name, state='downloading', files=[self.file(name + '.mkv', progress=1)])
            self.rows.append(self.row(name + '.mkv', download_hash=name))
            self.assertTrue(p._upload_blocked(self.downloader, task))
            self.assertTrue(self.guard(name)['guard_pause_pending'])
            if not index:
                self.assertEqual(self.clock.time() - started, 2.5)
        self.assertLessEqual(self.clock.time() - started, 8)
        before = self.clock.time()
        p._upload_pause_budget = 8
        p._wait_for_pause(self.qbc, task, before + .4, upload=True)
        self.assertEqual(self.clock.time() - before, .25)
