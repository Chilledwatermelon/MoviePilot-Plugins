import json
from unittest.mock import call, patch

from test_qboptimizerplus_v1121 import GIB, ROOT
from test_qboptimizerplus_v1125 import BacklogCase


MIB = 1024 ** 2


class HistoryTests(BacklogCase):
    def prefetch(self):
        self.plugin._prefetch_transfer_records(self.downloader, self.snapshot())

    def records(self, torrent, **kwargs):
        files = self.plugin._get_torrent_files(self.downloader, torrent.hash)
        return self.plugin._get_transfer_records(torrent, files, **kwargs)

    def test_directory_escaping_alias_old_hash_order_and_dedup(self):
        top = '中文_% [A]'
        path = top + '/E01.mkv'
        torrent = self.new('a', state='downloading', files=[self.file(path + '.!qB')])
        self.rows = [self.row(path, id=1, ts=torrent.added_on - 61),
                     self.row(path, id=2), self.row(path, id=3, status=False),
                     self.row(top + '/sub/E01.ass', id=4, download_hash='other'),
                     self.row('outside.mkv', id=5, download_hash='a'),
                     self.row(top + '2/wrong.mkv', id=6)]
        self.prefetch()
        self.assertEqual([r.id for r in self.records(torrent)], [5, 4, 3, 2])
        self.assertEqual([r.id for r in self.records(torrent, include_old=True)], [5, 4, 3, 2, 1])
        self.history.list_by_hash.assert_not_called()
        column = self.modules['app.db.models.transferhistory'].TransferHistory.src
        column.startswith.assert_called_once_with(str(self.root / top) + '/', autoescape=True)
        self.rows.pop()
        self.assertEqual([r.id for r in self.records(torrent, force_refresh=True)], [5, 4, 3, 2])
        self.history.list_by_hash.assert_called_once_with('a')

    def test_identity_and_explicit_invalidation(self):
        torrent = self.new('a', state='downloading')
        other = self.new('b', state='downloading')
        self.prefetch()
        self.plugin._invalidate_transfer_records('a')
        self.records(torrent)
        self.records(other)
        self.assertEqual(self.history.list_by_hash.call_count, 1)
        other.added_on += 1
        self.records(other)
        self.prefetch()
        self.plugin._current_downloader = 'other'
        self.records(torrent)
        self.plugin._current_downloader = 'qb'
        self.files['b'][0].name = 'changed.mkv'
        self.plugin._get_torrent_files(self.downloader, 'b', force_refresh=True)
        self.records(other)
        self.assertEqual(self.history.list_by_hash.call_count, 4)
        self.prefetch()
        self.plugin._invalidate_transfer_records()
        self.assertFalse(self.plugin._transfer_index)

    def test_partial_batch_error_falls_back_and_query_failure_blocks(self):
        torrent = self.new('a', state='downloading', progress=1)
        self.query.all.side_effect = [[self.row('a.mkv')], TimeoutError(), TimeoutError()]
        self.prefetch()
        self.assertFalse(self.plugin._transfer_index)
        self.assertTrue(self.plugin._upload_blocked(self.downloader, torrent))
        self.history.list_by_hash.assert_called_once_with('a')

    def test_900_active_hash_and_path_queries_are_chunked(self):
        for i in range(900):
            self.new(str(i), state='downloading')
        self.prefetch()
        for torrent in self.torrents.values():
            self.assertEqual(self.records(torrent), [])
        self.assertEqual(self.query.all.call_count, 4)
        model = self.modules['app.db.models.transferhistory'].TransferHistory
        for column in (model.download_hash, model.src):
            self.assertEqual([len(c.args[0]) for c in column.in_.call_args_list], [500, 400])
        self.history.list_by_hash.assert_not_called()

    def test_900_new_do_not_fetch_files_and_local_media_skips_refresh(self):
        for i in range(900):
            self.new(str(i))
        self.prefetch()
        self.qbc.torrents_files.assert_not_called()
        self.query.all.assert_not_called()
        torrent = self.new('local', state='uploading', progress=1, completion_on=self.clock.time() - 86400)
        (self.root / 'local.mkv').touch()
        self.plugin._enable_moved_clean = True
        self.assertEqual(self.plugin._clean_moved_torrents(self.downloader, [torrent], 'qb'), 0)
        self.query.all.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_start_and_priority_recheck_after_prefetch(self):
        torrent = self.new('a', state='downloading', files=[self.file('a.mkv', progress=1), self.file('b.mkv')])
        self.rows = [self.row('a.mkv')]
        self.prefetch()
        self.assertFalse(self.plugin._upload_blocked(self.downloader, torrent))
        self.rows.append(self.row('a.mkv', id=2, status=False))
        self.plugin._sync_moved_files(self.downloader, [torrent])
        self.qbc.torrents_file_priority.assert_not_called()
        self.assertIn('a', self.plugin._protected_hashes)
        self.next_round()
        torrent.state = 'stoppedDL'
        self.plugin.data['threshold_paused'] = ['a']
        self.rows.pop()
        self.prefetch()
        self.rows.append(self.row('a.mkv', id=3, status=False))
        self.assertFalse(self.plugin._start_guarded(self.downloader, torrent))
        self.downloader.start_torrents.assert_not_called()


class DrainTests(BacklogCase):
    def plan(self, candidates, budget=20, items=(), hot=()):
        self.plugin._fair_round = 1
        keys = {t.hash for t in candidates} | set(hot)
        return self.plugin._drain_select(items, budget * GIB, set(), set(), set(), {}, {}, candidates,
                                         keys, set(), hot=hot)

    def test_no_slow_round_reserves_three_limits_and_reuses_window(self):
        for i in range(60):
            self.sized(f'n{i:02}', 1)
        self.mock_tracker()
        self.budget(15)
        self.schedule()
        self.assertEqual(self.plugin._new_starts, 15)
        self.assertEqual(self.plugin._lightweight_starts, 4)
        self.assertEqual(len(self.plugin._checked_new), 15)
        self.assertEqual(self.plugin._spool_reserved, 15 * GIB)
        self.assertEqual(len(self.plugin.data['probe_paused']['qb']), 4)

    def test_dynamic_caps_and_no_candidate(self):
        candidates = [self.sized(str(i), size) for i, size in enumerate([4, 1, 1, 2, 1])]
        for pool, budget in [([], 20), (candidates, 14)]:
            plan = self.plan(pool, budget)
            self.assertFalse(plan['probe_hashes'])
            for key in ('probe_reserve_bytes', 'probe_reserve_slots', 'probe_reserve_checks'):
                self.assertEqual(plan[key], 0)
        self.plugin._spool_admit_bytes = 3 * GIB
        self.plugin._checked_new.add('1')
        self.plugin._new_starts = 13
        plan = self.plan(candidates, items=[('1', GIB, 1)])
        self.assertEqual(plan['probe_hashes'], {'1', '2'})
        self.assertEqual(plan['probe_reserve_checks'], 1)
        self.assertEqual(plan['probe_reserve_slots'], 2)
        self.assertEqual(plan['probe_reserve_bytes'], 2 * GIB)

    def test_tier_zero_can_take_all_space(self):
        candidate = self.sized('probe', 3)
        plan = self.plan([candidate], items=[('hot', 20 * GIB, 10)], hot={'hot'})
        self.assertEqual(plan['chosen'], {'hot'})
        self.assertFalse(plan['probe_hashes'])

    def test_first_scan_and_failure_refill_keep_probe_checks(self):
        for i in range(60):
            self.sized(f'l{i:02}', 6)
        for i in range(4):
            self.sized(f'p{i}', 1)
        self.downloader.refused = {f'l{i:02}' for i in range(60)}
        self.mock_tracker()
        self.budget(100)
        self.schedule()
        self.assertEqual(self.plugin._lightweight_starts, 4)
        self.assertLessEqual(len(self.plugin._checked_new), 30)
        self.assertEqual(self.plugin._spool_reserved, 4 * GIB)
        self.assertEqual(len(self.plugin.data['admission_times']['qb']), 4)

    def test_growth_does_not_steal_reserve_or_defer_for_budget(self):
        for i in range(55):
            self.sized(f'{i:02}', 1)
        original = self.qbc.torrents_files.side_effect

        def growing(torrent_hash):
            if torrent_hash == '00' and '00' in self.plugin._files_cache:
                return [self.file('00.mkv', size=2 * GIB)]
            return original(torrent_hash)

        self.qbc.torrents_files.side_effect = growing
        self.mock_tracker()
        self.budget(15)
        self.schedule()
        self.assertEqual(self.torrents['00'].state, 'stoppedDL')
        self.assertFalse(self.plugin._deferred(self.torrents['00']))
        self.assertEqual(self.plugin._lightweight_starts, 4)
        self.assertEqual(self.plugin._spool_reserved, 15 * GIB)

    def test_temporary_budget_legacy_and_permanent_backoff(self):
        torrent = self.new('a')
        self.plugin._defer_new(torrent, 'budget')
        self.assertFalse(self.plugin._backoff_entries())
        self.plugin._backoff_entries()['a'] = self.entry(torrent, reason='budget', until=self.clock.time() + 600)
        self.assertFalse(self.plugin._deferred(torrent))
        for reason in ('guard', 'path_conflict', 'files', 'history', 'priority'):
            self.plugin._defer_new(torrent, reason)
            self.assertTrue(self.plugin._deferred(torrent))
            self.clock.sleep(600)
            self.assertFalse(self.plugin._deferred(torrent))


class ProbeTests(BacklogCase):
    def test_completed_and_three_promotion_reasons_only_stop_slow(self):
        for key in ('done', 'hot', 'sprint', 'connected', 'slow'):
            self.sized(key, 1)

        def samples(obj, hashes, deadline):
            self.torrents['done'].progress = 1
            self.torrents['done'].state = 'uploading'
            self.torrents['hot'].dlspeed = 5 * MIB
            self.torrents['sprint'].progress = .85
            self.torrents['sprint'].dlspeed = MIB
            self.torrents['connected'].num_seeds = 1
            self.torrents['connected'].dlspeed = MIB
            return dict.fromkeys(hashes, 5)

        self.plugin._poll_tracker_seeders = samples
        self.light()
        self.downloader.stop_torrents.assert_called_once_with(ids=['slow'])
        self.assertEqual(self.torrents['done'].state, 'uploading')
        self.assertEqual(set(self.plugin.data['threshold_switch']), {'connected', 'sprint', 'hot'})
        self.assertEqual(set(self.plugin.data['probe_paused']['qb']), {'slow'})
        self.assertEqual(self.plugin._spool_reserved, 5 * GIB)
        self.assertEqual(self.plugin._new_starts, 5)
        self.assertEqual(len(self.plugin.data['admission_times']['qb']), 5)
        self.qbc.torrents_reannounce.assert_not_called()
        self.assertFalse(self.qbc.torrents_set_force_start.call_args.kwargs['enable'])

    def test_hot_promotion_requires_budget_and_healthy_spool(self):
        self.mock_tracker()
        self.sized('a', 1, dlspeed=8 * MIB)
        self.plugin._get_free_space_gb.return_value = 50.1
        self.light()
        self.assertEqual(self.torrents['a'].state, 'stoppedDL')
        self.assertNotIn('threshold_switch', self.plugin.data)
        self.plugin._spool_frozen = True
        self.plugin._get_free_space_gb.return_value = 200
        self.assertFalse(self.plugin._promote_probe(self.downloader, self.torrents['a'], GIB, set()))

    def test_short_unanswered_and_just_connected_never_cache_zero(self):
        for key, seconds, seeds, connected in [('short', 2, 0, 0), ('timeout', 12, None, 0), ('warm', 12, 0, 1)]:
            with self.subTest(key=key):
                self.next_round()
                torrent = self.new(key, num_complete=0, num_seeds=connected)
                self.mock_tracker(seeds)
                self.plugin._probe_new_torrents(self.downloader, [torrent], {}, set(), '', GIB, lightweight=True,
                                                 deadline=self.clock.time() + seconds)
                for table in ('probe_speed_meta', 'probed_seeders'):
                    self.assertNotIn(key, self.plugin.data[table]['qb'])

    def test_rate_limit_rotation_downloader_isolation_and_redaction(self):
        secret = 'not-a-real-passkey'
        for host in ('one', 'two'):
            for i in range(3):
                self.new(host + str(i), tracker=f'https://user:{secret}@{host}.test:443/{secret}/announce')
        self.mock_tracker()
        self.light()
        self.assertEqual([c.kwargs['ids'][0] for c in self.downloader.start_torrents.call_args_list],
                         ['one0', 'two0', 'one1', 'two1'])
        history = self.plugin.data['probe_tracker_times']['qb']
        self.assertEqual(set(history), {'one.test', 'two.test'})
        history['one.test'] = [self.clock.time()] * 12
        self.next_round(3599)
        self.assertFalse(self.plugin._tracker_order([self.torrents['one2']]))
        self.plugin._current_downloader = 'other'
        self.assertTrue(self.plugin._tracker_order([self.torrents['one2']]))
        self.plugin._current_downloader = 'qb'
        self.clock.sleep(1)
        self.assertTrue(self.plugin._tracker_order([self.torrents['one2']]))
        self.qbc.torrents_trackers.return_value = [dict(url=self.torrents['one2'].tracker, status=4, msg=secret)]
        status = self.plugin._get_tracker_seed_status(self.downloader, 'one2')
        self.assertNotIn(secret, str(status) + str(self.log.mock_calls) + json.dumps(self.plugin.data))

    def test_readded_or_missing_before_force_never_touches_replacement(self):
        self.new('a')
        self.new('b')

        def changed(keys):
            result = self.downloader.start(keys)
            if keys == ['b']:
                self.torrents['a'].added_on += 1
                self.torrents.pop('b')
            return result

        self.downloader.start_torrents.side_effect = lambda ids: changed(ids)
        self.light()
        self.qbc.torrents_set_force_start.assert_not_called()
        self.downloader.stop_torrents.assert_not_called()

    def test_empty_tracker_resolved_once_and_capped_before_start(self):
        for i in range(100):
            self.new(str(i), tracker='', private=True)
        self.qbc.torrents_trackers.return_value = [dict(url='** [DHT] **'),
                                                   dict(url='https://example.org/announce?passkey=secret')]
        self.mock_tracker()
        self.light()
        self.assertEqual(self.downloader.start_torrents.call_count, 2)
        self.assertLessEqual(self.qbc.torrents_trackers.call_count, self.plugin.MAX_PROBE_CHECKS)
        self.assertEqual(len(self.plugin.data['probe_tracker_times']['qb']['example.org']), 2)

    def test_completes_between_force_release_and_stop(self):
        torrent = self.new('a')
        self.mock_tracker()

        def release(enable, torrent_hashes):
            if not enable:
                torrent.progress = 1
                torrent.state = 'uploading'

        self.qbc.torrents_set_force_start.side_effect = release
        self.light()
        self.downloader.stop_torrents.assert_not_called()
        self.assertFalse(self.plugin.data.get('probe_paused'))

    def test_lightweight_probe_tolerates_async_start_transition(self):
        torrent = self.new('p1', state='stoppedDL', dlspeed=0)
        calls = {'n': 0}
        self.downloader.start_torrents.side_effect = lambda ids: True
        original_info = self.qbc.torrents_info.side_effect

        def info_with_async_flip(torrent_hashes=None, **kwargs):
            calls['n'] += 1
            if calls['n'] >= 2:
                torrent.state = 'downloading'
                torrent.dlspeed = 6 * MIB
                torrent.num_seeds = 8
            return original_info(torrent_hashes=torrent_hashes, **kwargs)

        self.qbc.torrents_info.side_effect = info_with_async_flip
        self.mock_tracker(20)
        self.light()
        self.assertIn('p1', self.plugin._promoted_probes)
        self.assertGreaterEqual(calls['n'], 2)

    def test_session_changes_during_sample(self):
        torrent = self.new('a')

        def changed(obj, hashes, deadline):
            torrent.added_on += 1
            return {'a': 0}

        self.plugin._poll_tracker_seeders = changed
        self.assertFalse(self.light())
        self.downloader.stop_torrents.assert_not_called()
        self.assertFalse(self.plugin.data['probe_speed_meta']['qb'])
        self.assertFalse(self.plugin.data['probed_seeders']['qb'])

    def test_private_unknown_site_only_admitted_formally(self):
        self.new('a', private=True, tracker='')
        self.assertFalse(self.light())
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['a'])


class QuickRefillTests(BacklogCase):
    def setUp(self):
        super().setUp()
        self.plugin._enabled = True
        self.plugin._cron = '*/5 * * * *'
        self.plugin._enable_spool_guard = True
        self.sample(100)
        self.plugin.data['backlog_drain_state'] = {'qb': True}
        self.plugin.data['slow_fair_counter'] = {'qb': 5}
        self.plugin.data['wait_credit'] = {'a': {'credit': 1, 'ts': 123}}

    def test_registration_and_shared_nonblocking_lock(self):
        services = self.plugin.get_service()
        self.assertEqual([s['id'] for s in services], ['QbOptimizerPlus', 'QbOptimizerPlusQuickRefill'])
        self.assertEqual(services[1]['func'], self.plugin.quick_refill)
        self.module.CronTrigger.assert_called_once_with(second=30)
        self.new('a')
        with self.plugin._optimization_lock() as acquired:
            self.assertTrue(acquired)
            self.assertEqual(self.plugin.quick_refill(), 0)
            self.plugin.optimize_torrents()
        self.qbc.app_preferences.assert_not_called()
        self.assertNotIn('optimization_finished', self.plugin.data)

    def test_disabled_non_backlog_and_cooldown_no_qb_calls(self):
        self.new('a')
        with patch.object(self.plugin, '_enabled', False):
            self.assertEqual(self.plugin.quick_refill(), 0)
        with patch.object(self.plugin, '_enable_download_threshold', False):
            self.assertEqual(self.plugin.quick_refill(), 0)
        self.plugin.data['backlog_drain_state']['qb'] = False
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.plugin.data['backlog_drain_state']['qb'] = True
        self.plugin.data['optimization_finished'] = self.clock.time() - 44
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.helper.get_services.assert_not_called()
        self.clock.sleep(1)
        self.assertEqual(self.plugin.quick_refill(), 1)
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.qbc.app_preferences.assert_called_once()

    def test_frozen_stale_unreadable_thawing_and_low_disk(self):
        self.new('a')
        for mode in ('low', 'stale', 'missing', 'frozen', 'thawing'):
            with self.subTest(mode=mode):
                self.clock.sleep(60)
                self.plugin.data['spool_backpressure_state'] = {'qb': {'thawing': mode == 'thawing'}}
                self.plugin._get_free_space_gb.return_value = 50 if mode == 'low' else 200
                self.sample(900 if mode == 'frozen' else 100, sampled_at=self.clock.time() - (61 if mode == 'stale' else 0))
                if mode == 'missing':
                    self.status.write_text('invalid')
                self.assertEqual(self.plugin.quick_refill(), 0)
        self.qbc.app_preferences.assert_not_called()
        self.downloader.start_torrents.assert_not_called()
        self.downloader.stop_torrents.assert_not_called()

    def test_hot_then_latest_small_only_no_other_main_round_actions(self):
        self.sized('old', 1, added_on=1)
        self.sized('recent', 1, added_on=10)
        self.sized('latest', 1, added_on=20)
        self.sized('large', 5, added_on=100)
        self.new('manual', time_active=1)
        self.new('excluded', tags='moviepilot,keep')
        hot = self.sized('hot', 7, time_active=10)
        self.plugin.data['probe_paused'] = {'qb': {'hot': self.entry(hot)}}
        self.plugin.data['probed_seeders'] = {'qb': {'hot': self.entry(hot, seeders=50, source='tracker')}}
        self.assertEqual(self.plugin.quick_refill(), 3)
        self.assertEqual(self.downloader.start_torrents.call_args_list,
                         [call(ids=['hot']), call(ids=['latest']), call(ids=['recent'])])
        self.assertEqual(self.plugin._spool_reserved, 9 * GIB)
        self.assertEqual(self.plugin.data['slow_fair_counter'], {'qb': 5})
        self.assertEqual(self.plugin.data['wait_credit'], {'a': {'credit': 1, 'ts': 123}})
        self.assertFalse(self.plugin.data['probe_paused']['qb'])
        self.assertEqual(len(self.plugin.data['threshold_switch']), 3)
        self.qbc.torrents_delete.assert_not_called()
        self.qbc.torrents_set_force_start.assert_not_called()
        self.downloader.stop_torrents.assert_not_called()
        self.submit.assert_not_called()
        self.recognize.assert_not_called()

    def test_shared_rolling_admission_expires_at_five_minutes(self):
        for i in range(60):
            self.new(str(i))
        self.mock_tracker()
        self.run_round()
        self.assertEqual(len(self.plugin.data['admission_times']['qb']), 15)
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.clock.sleep(60)
        self.sample(100)
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.clock.sleep(240)
        self.sample(100)
        self.assertEqual(self.plugin.quick_refill(), 3)
        self.assertEqual(len(self.plugin.data['admission_times']['qb']), 3)
        self.next_round()
        self.sample(100)
        self.run_round()
        self.assertEqual(self.plugin._new_starts, 12)
        self.assertEqual(len(self.plugin.data['admission_times']['qb']), 15)

    def test_running_excluded_move_headroom_and_speed_gate(self):
        self.plugin._get_free_space_gb.return_value = 70
        running = self.new('keep', state='downloading', tags='keep', dlspeed=50 * MIB,
                           files=[self.file('keep.mkv', size=10 * GIB, progress=.9)])
        self.sized('a', 1)
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.clock.sleep(45)
        running.dlspeed -= 1
        self.assertEqual(self.plugin.quick_refill(), 1)
        self.downloader.stop_torrents.assert_not_called()

    def test_six_checks_and_no_cleanup_on_all_moved_or_db_failure(self):
        for i in range(9):
            self.new(str(i))
        self.query.all.side_effect = TimeoutError()
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.assertEqual(len(self.plugin._checked_new), 6)
        self.assertEqual(self.query.all.call_count, 6)
        self.downloader.start_torrents.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_completed_owners_do_not_trigger_bulk_file_reads(self):
        for i in range(200):
            self.new(str(i), progress=1, state='uploading')
        self.new('a')
        self.assertEqual(self.plugin.quick_refill(), 1)
        self.qbc.torrents_files.assert_called_once_with(torrent_hash='a')

    def test_high_speed_needs_ten_gib_and_honors_quota(self):
        self.new('active', state='downloading', dlspeed=50 * MIB)
        for key in 'abc':
            self.new(key)
        self.plugin.data['admission_times'] = {'qb': [self.clock.time()] * 14}
        self.plugin._get_free_space_gb.return_value = 59
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.qbc.torrents_files.assert_not_called()
        self.clock.sleep(45)
        self.plugin._get_free_space_gb.return_value = 61
        self.assertEqual(self.plugin.quick_refill(), 1)
        self.assertEqual(len(self.plugin.data['admission_times']['qb']), 15)

    def test_unreadable_spool_even_if_main_guard_disabled(self):
        self.plugin._enable_spool_guard = False
        self.new('a')
        self.status.write_text('{}')
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.downloader.start_torrents.assert_not_called()
        self.qbc.app_preferences.assert_not_called()

    def test_uncertain_stops_further_admission(self):
        for key in 'abc':
            self.new(key)
        self.downloader.timeout_after_start.add('a')
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.downloader.start_torrents.assert_called_once_with(ids=['a'])
        self.assertEqual(len(self.plugin.data['admission_times']['qb']), 1)
        self.assertTrue(self.plugin._uncertain_start)

    def test_time_budget_checked_again_after_file_read(self):
        self.new('a')
        self.new('b')

        def slow_files(torrent_hash):
            self.clock.sleep(8)
            return self.files[torrent_hash]

        self.qbc.torrents_files.side_effect = slow_files
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.qbc.torrents_files.assert_called_once()
        self.downloader.start_torrents.assert_not_called()

    def test_conflict_and_readded_session_are_rejected(self):
        running = self.new('active', state='downloading')
        self.new('a', content_path=running.content_path)
        self.new('b')
        original = self.qbc.torrents_info.side_effect

        def changed(torrent_hashes):
            if torrent_hashes == 'b':
                self.torrents['b'].added_on += 1
            return original(torrent_hashes)

        self.qbc.torrents_info.side_effect = changed
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.downloader.start_torrents.assert_not_called()
        self.assertEqual(self.plugin._backoff_entries()['a']['reason'], 'path_conflict')

    def test_seq_dl_season_pack_uses_effective_weight_in_quick_refill(self):
        self.plugin._get_free_space_gb.return_value = 90
        pack_files = [self.file(f'Show/E{i:02d}.mkv', size=5 * GIB, progress=0) for i in range(1, 33)]
        self.new('pack', state='downloading', seq_dl=True, dlspeed=1 * MIB, files=pack_files)
        self.sized('hot', 2)
        self.assertEqual(self.plugin.quick_refill(), 1)
        self.downloader.start_torrents.assert_called_once_with(ids=['hot'])
        self.clock.sleep(45)
        self.torrents['pack'].seq_dl = False
        self.sized('hot2', 2)
        self.assertEqual(self.plugin.quick_refill(), 0)


class MetricsTests(BacklogCase):
    def report(self):
        self.log.reset_mock()
        self.run_round()
        lines = [c.args[0] for c in self.log.info.call_args_list if 'phase_ms=' in c.args[0]]
        self.assertEqual(len(lines), 1)
        record = {}
        rest = lines[0].split('】', 1)[1]
        for key in ('phase_ms', 'admission', 'rejected', 'probe'):
            self.assertTrue(rest.startswith(key + '='))
            rest = rest[len(key) + 1:]
            record[key], end = json.JSONDecoder().raw_decode(rest)
            rest = rest[end:].strip()
        return record

    def test_empty_frozen_and_deadline(self):
        self.assertEqual(self.report()['probe']['skip_reason'], 'empty')
        self.new('a')
        self.plugin._enable_spool_guard = True
        self.sample(900)
        self.assertEqual(self.report()['probe']['skip_reason'], 'spool_frozen')
        self.plugin._enable_spool_guard = False
        self.plugin._monitor_disk_and_io.side_effect = lambda *args: self.clock.sleep(241)
        self.assertEqual(self.report()['probe']['skip_reason'], 'deadline')

    def test_rejected_pause_failure_and_phase_breakdown(self):
        self.sized('a', 1)
        self.downloader.refused.add('a')
        report = self.report()
        self.assertEqual(report['rejected']['start_failed'], 1)
        self.assertEqual(report['admission']['attempts'], 1)
        for phase in ('snapshot', 'history', 'evidence', 'cleanup', 'io', 'window', 'select', 'refill', 'probe'):
            self.assertIn(phase, report['phase_ms'])
        self.sized('running', 20, state='downloading')
        self.budget(5)
        self.downloader.stop_torrents.side_effect = lambda ids: False
        self.assertEqual(self.report()['probe']['skip_reason'], 'pause_failed')

    def test_probe_counts_and_timing(self):
        for i in range(60):
            self.sized(f'p{i:02}', 1)
        self.budget(15)
        self.mock_tracker()
        report = self.report()
        self.assertEqual(report['probe']['started'], 4)
        self.assertEqual(report['probe']['slow'], 4)
        self.assertEqual(report['probe']['skip_reason'], 'none')
        self.assertEqual(report['phase_ms']['probe'], 12000)
        self.assertEqual(report['admission']['new_starts'], 15)

    def test_manifest_matches_plugin(self):
        manifest = json.loads((ROOT / 'package.v2.json').read_text())['QbOptimizerPlus']
        self.assertIn(f"v{self.plugin.plugin_version}", manifest['history'])
        self.assertEqual(manifest['version'], self.plugin.plugin_version)
        self.assertIn('v1.12.6', manifest['history'])
