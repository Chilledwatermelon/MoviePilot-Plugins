from unittest.mock import Mock, call

from test_qboptimizerplus_v1121 import GIB, Obj, OptimizerCase


class AddStoppedTests(OptimizerCase):
    def setUp(self):
        super().setUp()
        self.plugin._enable_download_threshold = True
        self.plugin._min_disk_space_threshold = 50
        self.plugin._qb_add_stopped = True
        self.qbc.app_preferences.return_value = {'add_stopped_enabled': True}
        self.plugin._fetch_qb_server_state = Mock(return_value={'free_space_on_disk': 200 * GIB})

    def new(self, key, **fields):
        data = dict(state='stoppedDL', tags='tv, moviePilot', content_path=str(self.root / f'{key}.mkv'))
        data.update(fields)
        return self.torrent(key, name=key, **data)

    def schedule(self):
        self.plugin._ownership_torrents = list(self.torrents.values())
        self.plugin._manage_download_threshold(self.downloader, self.plugin._ownership_torrents, 'qb')
        self.log.error.assert_not_called()

    def test_only_866_new_in_full_round(self):
        for i in range(866):
            self.new(str(i))
        plugin = self.plugin
        plugin._enable_unrecognized_clean = plugin._enable_moved_clean = True
        plugin.get_data = Mock(wraps=plugin.get_data)
        plugin.save_data = Mock(wraps=plugin.save_data)
        plugin._maybe_release_low_disk_limit = Mock()
        plugin._optimize_torrents_locked()
        self.log.error.assert_not_called()
        self.assertEqual(self.downloader.start_torrents.call_count, 15)
        self.assertEqual(len(plugin._evidence_cache), 15)
        self.assertLessEqual(self.qbc.torrents_files.call_count, 30)
        self.assertLessEqual(self.history.list_by_hash.call_count, 15)
        self.assertLess(plugin.get_data.call_count, 300)
        self.assertLess(plugin.save_data.call_count, 60)
        self.downloads.get_by_hash.assert_not_called()
        self.downloads.get_by_hashes.assert_not_called()
        self.downloader.delete_torrents.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()
        self.recognize.assert_not_called()
        plugin._maybe_release_low_disk_limit.assert_called_once()
        self.assertIn('qB总计 866 个（可操作 0，添加即停止待调度 866，受保护/排除 0）', str(self.log.info.call_args_list))

    def test_untagged_history_exact_batch_once(self):
        for i in range(866):
            self.new(str(i), tags='NOTMOVIEPILOT')
        self.downloads.get_by_hashes.return_value = {'1': Obj(download_hash='1'), '2': Obj(download_hash='22')}
        self.plugin._optimize_torrents_locked()
        self.log.error.assert_not_called()
        self.downloads.get_by_hashes.assert_called_once()
        self.downloads.get_by_hash.assert_not_called()
        self.downloader.start_torrents.assert_called_once_with(ids=['1'])

    def test_preferences_refresh_and_isolate(self):
        plugin = self.plugin
        torrent = self.new('a', state='pausedDL')
        self.qbc.app_preferences.side_effect = [
            {'add_stopped_enabled': 'TrUe'}, {'add_stopped_enabled': 'false', 'start_paused_enabled': True},
            {'start_paused_enabled': 1}, TimeoutError(), {'add_stopped_enabled': True}, {}]
        for expected in (True, False, True, False, True):
            plugin._load_temp_path(self.downloader)
            self.assertEqual(plugin._is_add_stopped_new(torrent), expected)
        plugin._enable_download_threshold = False
        self.assertFalse(plugin._is_add_stopped_new(torrent))
        plugin._enable_download_threshold = True
        plugin._current_downloader = 'other'
        plugin._reset_run_state()
        self.assertFalse(plugin._qb_add_stopped)
        plugin._load_temp_path(self.downloader)
        self.assertFalse(plugin._is_add_stopped_new(torrent))
        self.assertEqual(self.qbc.app_preferences.call_count, 6)

    def test_each_activity_field_and_manual_pause(self):
        torrent = self.new('a')
        self.assertTrue(self.plugin._never_started(torrent, set()))
        for field in ('completed', 'downloaded', 'time_active', 'progress'):
            for value in (None, -1, 0.00001, 'bad', '1e-500', False):
                with self.subTest(field=field, value=value):
                    setattr(torrent, field, value)
                    self.assertFalse(self.plugin._is_add_stopped_new(torrent))
                    self.assertFalse(self.plugin._never_started(torrent, {'a'}))
            delattr(torrent, field)
            self.assertFalse(self.plugin._is_add_stopped_new(torrent))
            setattr(torrent, field, 0)
        torrent.completion_on = 42
        self.assertFalse(self.plugin._is_add_stopped_new(torrent))
        torrent.completion_on = -1
        torrent.tags = ''
        self.assertFalse(self.plugin._is_add_stopped_new(torrent))
        self.assertEqual(self.plugin._alive([torrent], include_add_stopped=True), [])
        self.assertTrue(self.plugin._never_started(torrent, {'a'}))

    def test_conflict_by_content_top_and_active_check(self):
        self.new('a')
        self.new('b', content_path=str(self.root / 'a.mkv'))
        self.new('c', files=[self.file('a.mkv.!qB')])
        self.new('d', files=[self.file('season/ep2.mkv')])
        self.torrent('check', state='checkingDL', files=[self.file('season/ep1.mkv')])
        self.plugin._optimize_torrents_locked()
        self.log.error.assert_not_called()
        self.downloader.start_torrents.assert_called_once_with(ids=['a'])
        self.downloader.delete_torrents.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_thaw_and_credit_age_order(self):
        self.plugin._spool_thaw_slots = 2
        self.new('c', added_on=3)
        self.new('b', added_on=1)
        self.new('a', added_on=2)
        self.plugin.data['wait_credit'] = {'c': {'credit': 3, 'ts': self.clock.time()}}
        self.schedule()
        self.assertEqual(self.downloader.start_torrents.call_args_list, [call(ids=['c']), call(ids=['b'])])

    def test_shared_content_skipped_before_expensive_window_checks(self):
        for i in range(500):
            self.new(f'a{i:03}', content_path=str(self.root / 'same'))
        for i in range(366):
            self.new(f'b{i:03}')
        self.schedule()
        started = [c.kwargs['ids'][0] for c in self.downloader.start_torrents.call_args_list]
        self.assertEqual(len(started), 15)
        self.assertEqual(sum(key.startswith('a') for key in started), 1)
        self.assertLessEqual(self.qbc.torrents_files.call_count, 30)

    def test_real_file_paths_checked_again_at_start(self):
        self.new('a')
        self.new('b')
        original = self.qbc.torrents_files.side_effect
        def files(torrent_hash):
            if torrent_hash == 'b' and 'b' in self.plugin._files_cache:
                return [self.file('a.mkv')]
            return original(torrent_hash)
        self.qbc.torrents_files.side_effect = files
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['a'])

    def test_metadata_and_normal_new_share_admission_limit(self):
        for key in ('magnet1', 'magnet2'):
            self.new(key, size=0, files=[])
        for i in range(30):
            self.new(str(i))
        self.plugin._optimize_torrents_locked()
        self.log.error.assert_not_called()
        self.assertEqual(self.downloader.start_torrents.call_count, 15)
        self.assertEqual(self.plugin._new_starts, 15)
        self.assertEqual(set(self.plugin.data['metadata_wait']['qb']), {'magnet1', 'magnet2'})

    def test_metadata_unknown_manual_and_cap(self):
        self.new('manual', size=0, files=[])
        self.plugin.data['metadata_wait'] = {'qb': {'manual': {'paused': False, 'first': self.clock.time()}}}
        self.new('unknown', size=0)
        del self.files['unknown']
        for i in range(866):
            self.new(str(i), size=0, files=[])
        self.plugin._optimize_torrents_locked()
        self.log.error.assert_not_called()
        self.assertEqual(self.downloader.start_torrents.call_args_list, [call(ids=['0']), call(ids=['1'])])
        self.assertLessEqual(self.qbc.torrents_files.call_count, self.plugin.MAX_METADATA_CHECKS)
        self.assertIn('manual', self.plugin.data['metadata_wait']['qb'])
        self.assertNotIn('unknown', self.plugin.data['metadata_wait']['qb'])
        self.assertEqual(self.plugin.data.get('speed_ema', {}), {})

    def test_seq_unverified_and_backlog_recheck(self):
        self.plugin._enable_moved_clean = True
        torrent = self.new('a', seq_dl=True, files=[self.file(f'{i}.mkv', size=GIB) for i in range(6)])
        info = self.plugin._remaining_download_info(self.downloader, torrent)
        self.assertEqual(self.plugin._effective_download_weight(self.downloader, torrent, info, set()), 6 * GIB)
        self.assertNotIn('a', self.plugin._evidence_cache)
        self.assertFalse(self.plugin._upload_blocked(self.downloader, torrent))
        self.assertEqual(self.plugin._effective_download_weight(self.downloader, torrent, info, set()), 3 * GIB)
        (self.root / '0.mkv').touch()
        self.rows = [self.row('0.mkv', status=False)]
        self.assertFalse(self.plugin._start_guarded(self.downloader, torrent, disk_available=4 * GIB, occupied=set()))
        self.assertTrue(self.plugin._evidence_cache['a']['backlog'])
        self.downloader.start_torrents.assert_not_called()

    def test_move_headroom_only_applies_to_disk(self):
        self.plugin._enable_spool_guard = True
        self.plugin._refresh_spool = Mock()
        self.plugin._spool_admit_bytes = 10 * GIB
        self.torrent('run', files=[self.file('run.mkv', size=8 * GIB, progress=.875)])
        self.new('a', files=[self.file('a.mkv', size=8 * GIB)])
        self.plugin._fetch_qb_server_state.return_value = {'free_space_on_disk': 64 * GIB}
        self.schedule()
        self.downloader.start_torrents.assert_not_called()
        self.advance(60)
        self.plugin._load_temp_path(self.downloader)
        self.plugin._spool_admit_bytes = 10 * GIB
        self.plugin._fetch_qb_server_state.return_value = {'free_space_on_disk': 200 * GIB}
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['a'])
        self.assertEqual(self.plugin._spool_reserved, 8 * GIB)

    def test_recognition_success_counts_as_attempt(self):
        self.plugin._enable_unrecognized_clean = True
        self.plugin._max_unrecognized_process = 3
        self.plugin._original_identity = Mock(return_value=self.media)
        self.plugin._clean_unrecognized_torrents(self.downloader, [self.torrent(str(i)) for i in range(100)], 'qb')
        self.assertEqual(self.plugin._original_identity.call_count, 3)

    def test_queue_fresh_batch_and_deadline(self):
        plugin = self.plugin
        plugin._enable_score_priority = True
        plugin._new_first_hours = 2
        plugin._set_qb_torrent_priority = Mock(return_value=True)
        queued = [self.torrent(str(i), name=f'queued{i}', state='queuedDL') for i in range(866)]
        plugin._boost_priority_torrents(self.downloader, queued, 'qb')
        self.assertEqual(plugin._set_qb_torrent_priority.call_count, plugin.MAX_FRESH_PRIORITY)
        plugin._new_first_hours = 0
        plugin._get_tracker_seed_status = Mock(return_value=None)
        plugin._probe_wait_seconds = 40
        self.downloader.get_torrents.side_effect = lambda ids: ([self.torrents[h] for h in ids], None)
        before = self.clock.time()
        plugin._boost_priority_torrents(self.downloader, queued, 'qb')
        self.assertEqual(self.clock.time() - before, 60)
        self.assertEqual(self.qbc.torrents_reannounce.call_count, 2)
        self.assertFalse(self.qbc.torrents_set_force_start.call_args.kwargs['enable'])

    def probe(self, torrents, budget=GIB):
        self.downloader.get_torrents.side_effect = lambda ids: ([self.torrents[h] for h in ids], None)
        self.paused = set()
        return self.plugin._probe_new_torrents(self.downloader, torrents, {}, self.paused, '', budget)

    def test_866_oversize_no_api_or_start(self):
        torrents = [self.new(str(i), size=201 * GIB) for i in range(866)]
        self.schedule()
        self.assertFalse(self.probe(torrents))
        self.qbc.torrents_files.assert_not_called()
        self.downloader.start_torrents.assert_not_called()
        self.assertFalse(self.plugin._evidence_cache)

    def test_866_probes_check_and_start_caps(self):
        torrents = [self.new(str(i)) for i in range(866)]
        original = self.plugin._upload_blocked
        self.plugin._upload_blocked = Mock(return_value=True)
        self.assertFalse(self.probe(torrents))
        self.assertEqual(self.plugin._upload_blocked.call_count, 25)
        self.advance(600)
        self.plugin._load_temp_path(self.downloader)
        self.plugin._upload_blocked = Mock(wraps=original)
        self.plugin._poll_tracker_seeders = Mock(return_value={t.hash: 3 for t in torrents})
        self.assertEqual(len(self.probe(torrents)), 10)
        self.assertEqual(self.plugin._upload_blocked.call_count, 10)
        self.assertEqual(self.downloader.start_torrents.call_count, 10)
        self.assertEqual(len(self.paused), 10)

    def test_probe_batch_budget_and_overlap(self):
        a = self.new('a')
        b = self.new('b', content_path=a.content_path)
        self.plugin._poll_tracker_seeders = Mock(return_value={'a': 1, 'c': 2})
        self.probe([a, b, self.new('c'), self.new('d')], budget=2500)
        self.assertEqual(self.paused, {'a', 'c'})
        self.assertEqual(self.plugin._spool_reserved, 2000)

    def test_second_probe_start_fails(self):
        self.downloader.start_torrents.side_effect = [True, False, True]
        self.plugin._poll_tracker_seeders = Mock(return_value={'a': 1, 'c': 2})
        self.assertEqual(len(self.probe([self.new(key) for key in 'abc'])), 2)
        self.assertEqual(self.paused, {'a', 'c'})
        self.downloader.stop_torrents.assert_called_once_with(ids=['a', 'c'])
        self.assertEqual(self.qbc.torrents_set_force_start.call_args_list, [
            call(enable=True, torrent_hashes=['a', 'c']), call(enable=False, torrent_hashes=['a', 'c'])])
        self.assertEqual(set(self.plugin.data['probed_new']), self.paused)
        self.assertEqual(set(self.plugin.data['probe_retry']), {'b'})

    def test_poll_exception_saves_ownership_in_finally(self):
        self.plugin._poll_tracker_seeders = Mock(side_effect=TimeoutError)
        self.assertFalse(self.probe([self.new('a')]))
        self.assertEqual(self.plugin.data['threshold_paused'], ['a'])
        self.assertFalse(self.plugin.data['probed_new'])
        self.assertIn('a', self.plugin.data['probe_retry'])
        self.assertFalse(self.qbc.torrents_set_force_start.call_args.kwargs['enable'])

    def test_stop_exception_or_false_only_claim_confirmed(self):
        self.plugin._poll_tracker_seeders = Mock(return_value={'a': 1, 'b': 2})
        self.downloader.stop_torrents.side_effect = [TimeoutError(), False]
        for suffix in ('1', '2'):
            stopped = self.new('a' + suffix)
            running = self.new('b' + suffix)
            self.qbc.torrents_info.side_effect = lambda **kw: [stopped, Obj(hash=running.hash, state='downloading')]
            self.probe([stopped, running])
            self.assertEqual(self.paused, {stopped.hash})
