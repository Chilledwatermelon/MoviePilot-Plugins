from copy import deepcopy
from unittest.mock import Mock, call, patch

from test_downloadresiduecleaner_v122 import CleanerCase
from test_qboptimizerplus_v1121 import GIB, NotFound404Error, Obj, OptimizerCase


class FakeDownloader:
    """qB 持有可变状态，调用方只能读到独立的快照。"""

    def __init__(self, case):
        self.torrents = case.torrents
        self.files = case.files
        self.qbc = case.qbc
        self.qbc.app_preferences.return_value = {'add_stopped_enabled': True}
        self.qbc.torrents_files.side_effect = lambda torrent_hash: deepcopy(self.files[torrent_hash])
        self.qbc.torrents_info.side_effect = self.snapshot
        self.qbc.torrents_file_priority.side_effect = self.priority
        self.qbc.torrents_delete.side_effect = self.delete
        self.get_speed_limit = Mock(return_value=(0, 0))
        self.is_inactive = Mock(return_value=False)
        self.start_torrents = Mock(side_effect=self.start)
        self.stop_torrents = Mock(side_effect=self.stop)
        self.ignored_writes = set()
        self.timeout_after_start = set()
        self.refused = set()

    def snapshot(self, torrent_hashes=None):
        keys = self.torrents if torrent_hashes is None else torrent_hashes
        if isinstance(keys, str):
            keys = [keys]
        return [deepcopy(self.torrents[key]) for key in keys if key in self.torrents]

    def get_torrents(self, ids=None):
        return self.snapshot(ids), None

    def start(self, ids):
        for key in ids:
            if key in self.refused:
                return False
            torrent = self.torrents[key]
            torrent.state = 'downloading' if self.files[key] else 'metaDL'
            torrent.state_enum.is_downloading = True
            if key in self.timeout_after_start:
                raise TimeoutError(key)
        return True

    def stop(self, ids):
        for key in ids:
            self.torrents[key].state = 'stoppedDL'
            self.torrents[key].state_enum.is_downloading = False
        return True

    def priority(self, torrent_hash, file_ids, priority):
        if torrent_hash not in self.ignored_writes:
            for i, file in enumerate(self.files[torrent_hash]):
                if getattr(file, 'index', i) in file_ids:
                    file.priority = priority
        return True

    def delete(self, torrent_hashes, delete_files):
        assert delete_files is False
        self.torrents.pop(torrent_hashes)
        return True


class SchedulingCase(OptimizerCase):
    def setUp(self):
        super().setUp()
        self.downloader = FakeDownloader(self)
        self.helper.get_services.return_value['qb'].instance = self.downloader
        self.plugin._enable_download_threshold = True
        self.plugin._qb_add_stopped = True
        self.plugin._fetch_qb_server_state = Mock(return_value={'free_space_on_disk': 200 * GIB})
        self.plugin._monitor_disk_and_io = Mock()
        self.plugin._maybe_release_low_disk_limit = Mock()
        self.plugin._check_downloader_low_disk = Mock(return_value=False)

    def new(self, key, **fields):
        params = dict(name=key, state='stoppedDL', tags='MOVIEPILOT', content_path=str(self.root / (key + '.mkv')))
        params.update(fields)
        return self.torrent(key, **params)

    def snapshot(self):
        self.plugin._ownership_torrents = self.downloader.snapshot()
        return self.plugin._ownership_torrents

    def next_round(self, seconds=60):
        self.advance(seconds)
        self.plugin._load_temp_path(self.downloader)
        self.snapshot()

    def schedule(self):
        self.plugin._manage_download_threshold(self.downloader, self.snapshot(), 'qb')
        self.log.error.assert_not_called()

    def run_round(self):
        self.plugin._optimize_torrents_locked()
        self.log.error.assert_not_called()

    def guard(self, key='pack'):
        return self.plugin.data['file_upload_guard']['qb'][key]

    def pending_pack(self):
        self.plugin._enable_spool_guard = True
        self.sample(100)
        self.rows = [self.row('E1.mkv')]
        self.write_receipts()
        self.new('pack', state='downloading', completion_on=self.clock.time() - 30, progress=.5,
                 files=[self.file('E1.mkv', progress=1), self.file('E2.mkv')])
        self.run_round()
        self.assertEqual(self.torrents['pack'].state, 'stoppedDL')
        self.assertEqual(self.guard()['states']['0'], 'UPLOAD_PENDING')
        self.clock.sleep(60)
        self.sample(100)
        self.write_receipts(self.receipt(self.rows[0]))


class UploadRecoveryTests(SchedulingCase):
    def test_pending_to_confirmed_partial_pack_across_full_rounds(self):
        self.pending_pack()
        self.assertEqual(self.guard()['unresolved'], [0])
        self.assertTrue(self.guard()['guard_paused'])
        self.assertEqual(self.guard()['guard_pause_previous_state'], 'downloading')
        self.run_round()
        self.assertEqual(self.torrents['pack'].state, 'downloading')
        self.assertEqual(self.files['pack'][0].priority, 0)
        self.assertEqual(self.guard()['skipped'], [0])
        self.assertEqual(self.guard()['states'], {'0': 'CONFIRMED', '1': 'UNKNOWN'})
        self.assertFalse(self.guard()['unresolved'])
        self.assertNotIn('guard_paused', self.guard())
        self.assertIn('pack', self.plugin._recovering_hashes)
        self.assertNotIn('pack', self.plugin.data['threshold_paused'])
        self.downloader.start_torrents.assert_called_once_with(ids=['pack'])
        self.qbc.torrents_recheck.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_recheck_still_pending_then_all_moved(self):
        self.pending_pack()
        self.write_receipts()
        self.run_round()
        self.assertTrue(self.guard()['guard_paused'])
        self.assertIn('pack', self.plugin._protected_hashes)
        self.rows.append(self.row('E2.mkv'))
        self.write_receipts(*(self.receipt(row) for row in self.rows))
        self.run_round()
        self.assertNotIn('guard_paused', self.guard())
        self.assertFalse(self.guard()['unresolved'])
        self.downloader.start_torrents.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_recovered_local_file_handed_off_only_after_persistence(self):
        self.new('pack', state='downloading', files=[self.file('E.mkv', progress=.1)], downloaded=100)
        self.run_round()
        (self.root / 'E.mkv').touch()
        original = self.plugin.save_data
        self.plugin.save_data = lambda key, data: False if key == 'threshold_paused' else original(key, data)
        self.run_round()
        self.assertTrue(self.guard()['guard_paused'])
        self.assertIn('pack', self.plugin._protected_hashes)
        self.plugin.save_data = original
        self.run_round()
        self.assertNotIn('guard_paused', self.guard())
        self.assertEqual(self.torrents['pack'].state, 'downloading')

    def test_threshold_off_disk_spool_and_priority_gate(self):
        self.pending_pack()
        self.plugin._enable_download_threshold = False
        self.plugin._get_free_space_gb.return_value = 50
        self.run_round()
        self.assertTrue(self.guard()['guard_paused'])
        self.downloader.start_torrents.assert_not_called()
        self.plugin._get_free_space_gb.return_value = 51
        self.run_round()
        self.downloader.start_torrents.assert_called_once_with(ids=['pack'])
        self.assertNotIn('guard_paused', self.guard())

    def test_false_exception_and_unconfirmed_stop_do_not_claim(self):
        for key, effect in [('a', lambda ids: False), ('b', TimeoutError()), ('c', lambda ids: True)]:
            with self.subTest(key=key):
                torrent = self.new(key, state='downloading', files=[self.file(key + '.mkv', progress=.5)])
                self.downloader.stop_torrents.side_effect = effect
                self.assertTrue(self.plugin._upload_blocked(self.downloader, deepcopy(torrent)))
                self.assertTrue(self.guard(key)['alerted'])
                self.assertNotIn('guard_paused', self.guard(key))

    def test_manual_stop_between_scan_and_protective_pause(self):
        torrent = self.new('pack', state='downloading', files=[self.file('E.mkv', progress=.5)])
        stale = self.snapshot()[0]
        torrent.state = 'stoppedDL'
        self.assertTrue(self.plugin._upload_blocked(self.downloader, stale))
        self.downloader.stop_torrents.assert_not_called()
        self.assertNotIn('guard_paused', self.guard())

    def test_manual_pause_alert_and_legacy_reasons(self):
        torrent = self.new('pack', completion_on=1, progress=.3, files=[self.file(f'E{i}.mkv') for i in range(4)])
        self.plugin.data['file_upload_guard'] = {'qb': {'pack': dict(added_on=torrent.added_on, alerted=True,
            unresolved=[0, 1, 2, 3], unresolved_reasons={'1': 'progress'}, states={'2': 'LOCAL_PRESENT'}, skipped=[3])}}
        self.assertTrue(self.plugin._upload_blocked(self.downloader, torrent))
        self.assertEqual(self.guard()['unresolved_reasons'], {'1': 'progress', '2': 'local_vanished', '3': 'skipped'})
        self.assertEqual(self.guard()['unresolved'], [1, 2, 3])
        self.assertNotIn('guard_paused', self.guard())
        self.next_round()
        self.plugin._recheck_upload_guard_paused(self.downloader, self.snapshot())
        self.downloader.start_torrents.assert_not_called()
        self.downloader.stop_torrents.assert_not_called()

    def test_failed_priority_readback_retries_from_owned_pause(self):
        self.pending_pack()
        self.downloader.ignored_writes.add('pack')
        self.run_round()
        self.assertTrue(self.guard()['guard_paused'])
        self.assertFalse(self.guard()['skipped'])
        self.assertIn('pack', self.plugin._protected_hashes)
        self.downloader.start_torrents.assert_not_called()
        self.downloader.ignored_writes.clear()
        self.run_round()
        self.assertEqual(self.files['pack'][0].priority, 0)
        self.downloader.start_torrents.assert_called_once()

    def test_readd_and_duplicate_hash_isolation(self):
        self.pending_pack()
        torrent = self.torrents['pack']
        self.plugin._save_threshold_paused({'pack'}, [torrent])
        self.plugin._current_downloader = 'other'
        self.assertFalse(self.plugin._threshold_paused_hashes())
        self.plugin._current_downloader = 'qb'
        torrent.added_on += 10
        self.plugin._prune_downloader_state('qb', self.snapshot())
        self.assertNotIn('pack', self.plugin.data['file_upload_guard']['qb'])
        self.assertFalse(self.plugin._threshold_paused_hashes())
        self.run_round()
        self.downloader.start_torrents.assert_not_called()

    def test_pending_replacement_defers_guard_handoff(self):
        self.pending_pack()
        self.plugin.data['replacement_pending'] = {'old': dict(downloader='qb', new_hash='pack')}
        self.next_round()
        self.plugin._recheck_upload_guard_paused(self.downloader, self.snapshot())
        self.assertTrue(self.guard()['guard_paused'])
        self.qbc.torrents_file_priority.assert_not_called()


class OwnershipTests(SchedulingCase):
    def test_checking_and_download_states_always_occupy_even_without_local_files(self):
        for state in ('checkingUP', 'checkingResumeData', 'downloading', 'forcedDL', 'stalledDL', 'queuedDL', 'allocating'):
            self.new(state, state=state, progress=1)
        occupied = self.plugin._occupied_paths(self.downloader, self.snapshot())
        self.assertEqual(occupied, {t.content_path for t in self.torrents.values()})

    def test_completed_error_and_paused_owners_require_local_files(self):
        states = ('uploading', 'stalledUP', 'queuedUP', 'forcedUP', 'pausedUP', 'stoppedUP', 'missingFiles',
                  'error', 'pausedDL', 'stoppedDL')
        for state in states:
            self.torrent(state, state=state, files=[self.file(f'{state}/x.nfo', priority=0)], downloaded=20)
        self.assertFalse(self.plugin._occupied_paths(self.downloader, self.snapshot()))
        for state in states:
            (self.root / state).mkdir()
            (self.root / state / 'x.nfo.!qB').touch()
        self.next_round()
        self.assertEqual(self.plugin._occupied_paths(self.downloader, self.snapshot()), {str(self.root / s) for s in states})
        self.assertEqual(self.plugin._occupied_paths(self.downloader, self.snapshot(), 'error'),
                         {str(self.root / s) for s in states if s != 'error'})
        self.assertEqual(self.qbc.torrents_files.call_count, 2 * len(states))

    def test_unknown_gone_no_metadata_and_unreadable_local(self):
        unknown = self.torrent('unknown', state='stalledUP')
        gone = self.torrent('gone', state='pausedUP')
        self.torrents.pop('gone')
        self.qbc.torrents_files.side_effect = [TimeoutError(), NotFound404Error(), [], [self.file('x.mkv')]]
        self.assertEqual(self.plugin._occupied_paths(self.downloader, [unknown]), {str(self.root)})
        self.assertFalse(self.plugin._occupied_paths(self.downloader, [gone]))
        magnet = self.new('magnet', state='error')
        self.assertEqual(self.plugin._occupied_paths(self.downloader, [magnet]), {magnet.content_path})
        self.plugin._local_files = Mock(side_effect=OSError())
        other = self.new('x', state='stoppedUP')
        self.assertEqual(self.plugin._occupied_paths(self.downloader, [other]), {other.content_path})

    def test_shared_paths_without_explicit_disk_argument_and_self_exclusion(self):
        a = self.new('a', state='error', downloaded=1)
        (self.root / 'a.mkv').touch()
        b = self.new('b', files=[self.file('a.mkv.!qB')])
        self.snapshot()
        self.assertTrue(self.plugin._start_guarded(self.downloader, a))
        self.assertFalse(self.plugin._start_guarded(self.downloader, b))
        self.downloader.start_torrents.assert_called_once_with(ids=['a'])

    def test_spool_resume_and_queue_force_obey_paths(self):
        self.plugin._enable_spool_guard = True
        self.plugin._enable_download_threshold = False
        self.sample(100)
        self.new('x', state='checkingUP')
        self.new('paused', files=[self.file('x.mkv')])
        queued = self.new('q', state='queuedDL', files=[self.file('x.mkv')])
        self.plugin.data['spool_paused'] = {'qb': ['paused']}
        self.plugin._apply_spool_guard(self.downloader, self.snapshot())
        self.plugin._process_queued_torrents(self.downloader, [queued], [])
        self.downloader.start_torrents.assert_not_called()
        self.qbc.torrents_set_force_start.assert_not_called()

    def test_sync_identity_change_on_readback_does_not_recheck(self):
        torrent = self.new('p', state='error', files=[self.file('x.mkv'), self.file('y.mkv')])
        self.rows = [self.row('x.mkv')]
        def rename(**kwargs):
            self.downloader.priority(**kwargs)
            self.files['p'][1].name = 'z.mkv'
            return True
        self.qbc.torrents_file_priority.side_effect = rename
        self.plugin._sync_moved_files(self.downloader, [torrent])
        self.assertIn('p', self.plugin._protected_hashes)
        self.assertFalse(self.guard('p')['skipped'])
        self.qbc.torrents_recheck.assert_not_called()


class LibraryTests(SchedulingCase):
    def setUp(self):
        super().setUp()
        self.downloads.get_by_hash.return_value = Obj(username='RSS', download_hash='pack', tmdbid=42)
        self.dest = self.root / 'library.mkv'
        self.dest.write_bytes(bytes(1000))
        self.row1 = self.row('pack/E1.mkv', ts=self.clock.time() - 86400, download_hash='previous', dest=str(self.dest))
        self.rows = [self.row1]

    def pack(self, *extra):
        return self.new('pack', name='Knot.2021.1080p', content_path=str(self.root / 'pack'),
                        files=[self.file('pack/E1.mkv'), *extra])

    def test_prior_partial_persisted_and_revalidated_without_extra_query(self):
        self.plugin._enable_spool_guard = True
        self.sample(100)
        self.write_receipts(self.receipt(self.row1))
        self.pack(self.file('pack/E2.mkv'))
        self.schedule()
        self.assertEqual(self.files['pack'][0].priority, 0)
        self.assertEqual(self.guard()['prior_moved']['0'], dict(src=self.row1.src, dest=self.row1.dest,
                                                               size=1000, uploaded_at=self.clock.time() - 10))
        self.assertEqual(self.query.all.call_count, 1)
        self.assertEqual(self.plugin._spool_reserved, 1000)
        self.next_round(5)
        torrent = self.snapshot()[0]
        self.assertFalse(self.plugin._upload_blocked(self.downloader, torrent))
        self.assertEqual(self.plugin._evidence_cache['pack']['moved'], {0})
        self.write_receipts()
        self.next_round(5)
        self.assertTrue(self.plugin._upload_blocked(self.downloader, torrent))
        self.assertEqual(self.guard()['unresolved'], [0])

    def test_old_wrong_size_wrong_hash_missing_target_and_later_failure(self):
        torrent = self.pack()
        classify = self.plugin._classify_prior_library_evidence
        file = self.files['pack'][0]
        self.assertEqual(classify(torrent, file, self.rows, {}), 'CONFIRMED')
        for field, value in [('ts', self.clock.time() - 15 * 86400), ('size', 0), ('size', 2),
                             ('src', 'E1.mkv'), ('dest', str(self.root / 'missing')), ('download_hash', 'pack')]:
            invalid = deepcopy(self.row1)
            setattr(invalid, field, value)
            self.assertEqual(classify(torrent, file, [invalid], {}), 'UNKNOWN', field)
        failed = deepcopy(self.row1)
        failed.ts += 1
        failed.status = False
        self.assertEqual(classify(torrent, file, [failed, self.row1], {}), 'UNKNOWN')
        self.plugin._ownership_torrents = [Obj(hash='previous')]
        self.assertEqual(classify(torrent, file, self.rows, {}), 'UNKNOWN')
        self.plugin._ownership_torrents = []
        self.downloads.get_by_hash.return_value.username = 'manual'
        self.assertEqual(classify(torrent, file, self.rows, {}), 'UNKNOWN')

    def test_history_query_error_fails_closed(self):
        self.pack()
        self.query.all.side_effect = TimeoutError()
        self.schedule()
        self.downloader.start_torrents.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_all_moved_rejected_then_cleaned_record_only(self):
        torrent = self.pack()
        self.assertFalse(self.plugin._start_guarded(self.downloader, torrent))
        self.assertEqual(self.plugin._last_start_reason, 'all_moved')
        self.downloader.start_torrents.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()
        self.assertEqual(self.plugin._clean_moved_shells(self.downloader), 1)
        self.qbc.torrents_delete.assert_called_once_with(torrent_hashes='pack', delete_files=False)
        self.assertTrue(self.dest.exists())

    def test_current_window_all_moved_full_round(self):
        self.pack()
        self.row1.download_hash = 'pack'
        self.row1.ts = self.clock.time() - 100
        self.run_round()
        self.qbc.torrents_delete.assert_called_once_with(torrent_hashes='pack', delete_files=False)
        self.assertNotIn('pack', self.plugin._backoff_entries())
        self.downloader.start_torrents.assert_not_called()

    def test_unselected_episode_never_deleted(self):
        self.pack(self.file('pack/E2.mkv', priority=0))
        self.schedule()
        self.qbc.torrents_delete.assert_not_called()
        self.downloader.start_torrents.assert_not_called()
        self.assertTrue(self.plugin._deferred(self.torrents['pack']))

    def test_final_snapshot_changed_identity_or_activity(self):
        for attr, value in [('state', 'downloading'), ('added_on', 12), ('name', 'changed'), ('save_path', '/tmp'),
                            ('tags', 'keep'), ('time_active', 1), ('progress', .1), ('completed', 1), ('downloaded', 1)]:
            with self.subTest(attr=attr):
                self.next_round(601)
                self.pack()
                torrent = self.snapshot()[0]
                self.assertFalse(self.plugin._start_guarded(self.downloader, torrent))
                setattr(self.torrents['pack'], attr, value)
                self.assertEqual(self.plugin._clean_moved_shells(self.downloader), 0)
                self.assertTrue(self.plugin._deferred(torrent))
        self.qbc.torrents_delete.assert_not_called()

    def test_final_files_selection_size_and_destination_races(self):
        for attr, value in [('name', 'pack/E3.mkv'), ('priority', 0), ('size', 1001), ('index', 4), ('dest', None)]:
            with self.subTest(attr=attr):
                self.next_round(601)
                self.pack()
                torrent = self.snapshot()[0]
                self.assertFalse(self.plugin._start_guarded(self.downloader, torrent))
                if attr == 'dest':
                    self.dest.write_bytes(b'changed')
                else:
                    setattr(self.files['pack'][0], attr, value)
                self.assertEqual(self.plugin._clean_moved_shells(self.downloader), 0)
        self.qbc.torrents_delete.assert_not_called()

    def test_history_pack_residual_budget(self):
        torrent = self.pack(self.file('pack/E2.mkv', size=10 * GIB))
        self.files['pack'][0].size = self.row1.size = 90 * GIB
        torrent.size = 100 * GIB
        self.plugin.data['file_upload_guard'] = {'qb': {'pack': dict(added_on=torrent.added_on, states={'0': 'CONFIRMED'})}}
        self.plugin._fetch_qb_server_state.return_value = {'free_space_on_disk': 70 * GIB}
        with patch.object(self.module.os.path, 'getsize', return_value=90 * GIB):
            self.schedule()
        self.assertEqual(self.plugin._spool_reserved, 10 * GIB)
        self.downloader.start_torrents.assert_called_once_with(ids=['pack'])

    def test_first_round_oversize_season_discovers_prior_directory(self):
        torrent = self.pack(self.file('pack/E2.mkv', size=10 * GIB))
        torrent.size = 100 * GIB
        self.files['pack'][0].size = self.row1.size = 90 * GIB
        self.plugin._fetch_qb_server_state.return_value = {'free_space_on_disk': 70 * GIB}
        with patch.object(self.module.os.path, 'getsize', return_value=90 * GIB):
            self.schedule()
        self.assertEqual(self.plugin._spool_reserved, 10 * GIB)
        self.assertEqual(self.files['pack'][0].priority, 0)
        self.query.all.assert_called_once()
        self.assertFalse(self.plugin.data['oversize_notified'])


class MagnetTests(SchedulingCase):
    def magnet(self, key, **fields):
        return self.new(key, size=0, files=[], **fields)

    def metadata(self):
        self.plugin._schedule_metadata(self.downloader, self.snapshot())

    def test_old_threshold_magnet_migrates_and_ready_running_releases_ownership(self):
        torrent = self.magnet('old', tags='', time_active=100)
        self.plugin.data['threshold_paused'] = ['old']
        self.metadata()
        self.assertEqual(torrent.state, 'metaDL')
        torrent.size = 1000
        torrent.state = 'downloading'
        self.files['old'] = [self.file('old.mkv')]
        self.next_round()
        self.metadata()
        self.assertFalse(self.plugin.data['metadata_wait']['qb'])
        self.assertFalse(self.plugin.data['threshold_paused'])
        torrent.state = 'stoppedDL'
        self.next_round()
        self.run_round()
        self.downloader.start_torrents.assert_called_once()

    def test_fair_rotation_and_no_poll_before_due(self):
        waiting = {}
        for n in range(6):
            key = str(n)
            self.magnet(key)
            waiting[key] = dict(first=self.clock.time(), paused=True, until=self.clock.time() - n)
        self.plugin.data['metadata_wait'] = {'qb': waiting}
        self.magnet('fresh')
        self.metadata()
        self.assertEqual({t.hash for t in self.torrents.values() if t.state == 'metaDL'}, {'5', 'fresh'})
        self.next_round(900)
        self.metadata()
        self.assertEqual({t.hash for t in self.torrents.values() if t.state == 'metaDL'}, {'4', '3'})
        self.qbc.torrents_files.reset_mock()
        self.next_round(1)
        self.metadata()
        self.assertNotIn(call(torrent_hash='5'), self.qbc.torrents_files.call_args_list)

    def test_six_legacy_threshold_magnets_leave_slot_for_fresh(self):
        self.plugin.data['threshold_paused'] = [str(i) for i in range(6)]
        for key in self.plugin.data['threshold_paused']:
            self.magnet(key, time_active=600)
        self.magnet('fresh')
        self.metadata()
        self.assertEqual(self.downloader.start_torrents.call_args_list, [call(ids=['0']), call(ids=['fresh'])])

    def test_spool_frozen_expiration_does_not_raise_attempts(self):
        self.plugin._enable_spool_guard = True
        self.sample(900)
        self.magnet('active', state='metaDL')
        self.plugin.data['metadata_wait'] = {'qb': {'active': dict(since=1, first=1, attempts=2)}}
        self.metadata()
        self.assertEqual(self.plugin.data['metadata_wait']['qb']['active']['attempts'], 2)
        self.assertEqual(self.torrents['active'].state, 'stoppedDL')

    def test_866_waiting_bounded_and_readded_manual_not_adopted(self):
        waiting = {}
        for n in range(866):
            key = str(n)
            self.magnet(key)
            waiting[key] = dict(first=self.clock.time(), paused=True, until=0)
        waiting['manual'] = dict(first=1, paused=True, added_on=1)
        self.magnet('manual', tags='', time_active=10)
        self.plugin.data['metadata_wait'] = {'qb': waiting}
        self.metadata()
        self.assertLessEqual(self.qbc.torrents_files.call_count, self.plugin.MAX_METADATA_CHECKS)
        self.assertNotIn('manual', self.plugin.data['metadata_wait']['qb'])
        self.assertEqual(self.downloader.start_torrents.call_count, 2)

    def test_emergency_low_disk_seen_before_spool_and_metadata(self):
        self.magnet('new')
        self.magnet('active', state='metaDL')
        self.plugin._check_downloader_low_disk.return_value = True
        self.plugin.data['metadata_wait'] = {'qb': {'active': dict(since=1, first=1, attempts=2)}}
        self.run_round()
        self.assertTrue(self.plugin._emergency_low_disk)
        self.assertEqual(self.torrents['active'].state, 'stoppedDL')
        self.assertEqual(self.plugin.data['metadata_wait']['qb']['active']['attempts'], 2)
        self.downloader.start_torrents.assert_not_called()

    def test_watermark_invalid_and_threshold_off_ready(self):
        self.plugin._enable_download_threshold = False
        self.new('ready')
        self.magnet('pending')
        self.plugin.data['metadata_wait'] = {'qb': {key: dict(first=1, paused=True) for key in self.torrents}}
        for free in (None, float('nan'), float('inf'), 50, 49):
            self.next_round()
            self.plugin._get_free_space_gb.return_value = free
            self.metadata()
            self.downloader.start_torrents.assert_not_called()
        self.next_round()
        self.plugin._get_free_space_gb.return_value = 100
        self.metadata()
        self.assertEqual(self.torrents['ready'].state, 'downloading')
        self.assertEqual(self.torrents['pending'].state, 'metaDL')

    def test_failed_stop_still_consumes_slot_and_conflicting_paths_skip(self):
        self.magnet('a', state='metaDL')
        self.magnet('b', state='forcedMetaDL')
        self.magnet('c')
        self.plugin.data['metadata_wait'] = {'qb': {'a': dict(first=1, since=1)}}
        self.downloader.stop_torrents.side_effect = TimeoutError()
        self.metadata()
        self.downloader.start_torrents.assert_not_called()
        self.torrents.pop('b')
        self.torrents['c'].content_path = self.torrents['a'].content_path
        self.next_round()
        self.metadata()
        self.downloader.start_torrents.assert_not_called()

    def test_same_content_magnets_share_started_paths(self):
        self.magnet('a')
        self.magnet('b', content_path=self.torrents['a'].content_path)
        self.magnet('c')
        self.metadata()
        self.assertEqual(self.downloader.start_torrents.call_args_list, [call(ids=['a']), call(ids=['c'])])


class AdmissionTests(SchedulingCase):
    def test_already_measured_unselected_candidate_can_use_released_budget(self):
        for key in ('a', 'b'):
            self.new(key, size=GIB, files=[self.file(key + '.mkv', size=GIB)])
        self.plugin._fetch_qb_server_state.return_value = {'free_space_on_disk': 51 * GIB}
        self.downloader.refused.add('a')
        self.schedule()
        self.assertEqual(self.plugin._spool_reserved, GIB)
        self.assertEqual(self.downloader.start_torrents.call_args_list, [call(ids=['a']), call(ids=['b'])])

    def test_fifteen_confirmed_failures_refill_and_shared_caps(self):
        for i in range(866):
            self.new(f'{i:03}')
        self.downloader.refused = {f'{i:03}' for i in range(15)}
        self.schedule()
        self.assertEqual(len(self.plugin._checked_new), 30)
        self.assertEqual(self.plugin._new_starts, 15)
        self.assertEqual(self.downloader.start_torrents.call_count, 30)
        self.assertEqual(len(self.plugin._backoff_entries()), 15)
        self.assertEqual(self.torrents['015'].state, 'downloading')
        self.assertLessEqual(self.qbc.torrents_files.call_count, 60)
        self.plugin._probe_new_torrents(self.downloader, self.snapshot(), {}, set(), '')
        self.assertEqual(self.downloader.start_torrents.call_count, 30)

    def test_confirmed_failure_releases_entire_budget_and_path(self):
        a = self.new('a', size=GIB, files=[self.file('shared.mkv', size=GIB)])
        self.new('b', size=GIB, content_path=a.content_path, files=[self.file('shared.mkv', size=GIB)])
        self.plugin._fetch_qb_server_state.return_value = {'free_space_on_disk': 51 * GIB}
        self.downloader.refused.add('a')
        self.schedule()
        self.assertEqual(self.plugin._spool_reserved, GIB)
        self.assertEqual(self.downloader.start_torrents.call_args_list, [call(ids=['a']), call(ids=['b'])])

    def test_timeout_after_real_start_keeps_budget_no_refill_or_probe(self):
        for i in range(50):
            self.new(f'{i:02}')
        self.downloader.timeout_after_start.add('00')
        self.schedule()
        self.assertEqual(self.torrents['00'].state, 'downloading')
        self.assertEqual(self.plugin._last_start_status, 'uncertain')
        self.assertEqual(self.plugin._spool_reserved, 1000)
        self.assertIn(self.torrents['00'].content_path, self.plugin._started_paths)
        self.downloader.start_torrents.assert_called_once_with(ids=['00'])
        self.qbc.torrents_set_force_start.assert_not_called()

    def test_backoff_expiry_readd_and_prune(self):
        a = self.new('a')
        self.new('b')
        self.new('c')
        self.downloader.refused = {'a', 'b', 'c'}
        self.schedule()
        self.downloader.refused.clear()
        self.torrents.pop('c')
        a.added_on += 1
        self.next_round(599)
        self.plugin._prune_downloader_state('qb', self.snapshot())
        self.assertEqual(set(self.plugin._backoff_entries()), {'b'})
        self.schedule()
        self.assertEqual(self.torrents['b'].state, 'stoppedDL')
        self.assertEqual(self.torrents['a'].state, 'downloading')
        self.next_round(1)
        self.schedule()
        self.assertEqual(self.torrents['b'].state, 'downloading')
        self.assertFalse(self.plugin._backoff_entries())

    def test_866_oversize_rotates_without_files_and_zero_budget_silent(self):
        for i in range(866):
            self.new(f'{i:03}', size=200 * GIB)
        self.schedule()
        self.assertEqual(len(self.plugin.data['oversize_notified']), 30)
        self.next_round()
        self.schedule()
        self.assertEqual(len(self.plugin.data['oversize_notified']), 60)
        self.next_round()
        self.plugin._fetch_qb_server_state.return_value = {'free_space_on_disk': 50 * GIB}
        self.schedule()
        self.assertEqual(self.plugin._send.call_count, 2)
        self.qbc.torrents_files.assert_not_called()
        self.downloader.start_torrents.assert_not_called()

    def test_unmeasured_and_conflicting_do_not_clear_alert(self):
        self.new('a', state='checkingUP', progress=1)
        self.new('b', content_path=self.torrents['a'].content_path)
        self.new('c')
        self.plugin._defer_new(self.torrents['c'], 'failed')
        self.plugin.data['oversize_notified'] = ['b', 'c']
        self.plugin.data['oversize_state'] = {'qb': {h: dict(ts=1, normal=1) for h in 'bc'}}
        self.schedule()
        self.assertEqual(self.plugin.data['oversize_notified'], ['b', 'c'])
        self.assertEqual(self.plugin.data['oversize_state']['qb']['b']['normal'], 1)

    def test_confirmed_start_failure_cannot_count_as_normal_measurement(self):
        self.new('a')
        self.downloader.refused.add('a')
        self.plugin.data['oversize_notified'] = ['a']
        self.plugin.data['oversize_state'] = {'qb': {'a': dict(ts=1, normal=1)}}
        self.schedule()
        self.assertEqual(self.plugin.data['oversize_notified'], ['a'])
        self.assertEqual(self.plugin.data['oversize_state']['qb']['a']['normal'], 1)

    def test_guard_rejection_same_round_refill(self):
        for i in range(16):
            self.new(f'{i:02}', files=[self.file(f'{i}.mkv', progress=.1 if i < 15 else 0)])
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['15'])
        self.assertEqual(len(self.plugin._backoff_entries()), 15)


class ResidueBoundaryTests(CleanerCase):
    def test_stopped_and_forced_metadata_uncertain_protect_residue(self):
        self.create()
        torrent = self.torrent('m', files=[])
        for state in ('stoppedDL', 'pausedDL', 'forcedMetaDL', 'checkingUP'):
            torrent.state = state
            self.assertFalse(self.protect()[1], state)
            self.assertEqual(self.plugin.clean()['quarantined'], 0)
        torrent.state = 'metaDL'
        self.assertTrue(self.protect()[1])

    def test_priority_zero_and_partial_still_protected_after_optimizer_skip(self):
        self.create('Pack/video.mkv.!qB')
        self.torrent('m', state='stoppedDL', files=[self.file('Pack/video.mkv', priority=0)])
        protected, complete = self.protect()
        self.assertTrue(complete)
        self.assertIn('Pack', protected)
        self.assertEqual(self.plugin.clean()['quarantined'], 0)


class AsyncGuardPauseAndCrossSeedTests(SchedulingCase):
    def test_async_stop_confirmed_on_retry_records_guard_paused(self):
        self.plugin._enable_spool_guard = True
        self.plugin.UPLOAD_KEEP_RUNNING_SECONDS = 0  # 关掉边传边下，只测整包暂停
        self.sample(20)
        torrent = self.new('pack', state='downloading', files=[self.file('E1.mkv', progress=1), self.file('E2.mkv')],
                           progress=.5, downloaded=100, time_active=60)
        self.rows = [self.row('E1.mkv', download_hash='pack')]
        self.write_receipts()
        self.downloader.stop_torrents.side_effect = lambda ids: True
        calls = {'n': 0}

        def delayed_session(qbc, key):
            calls['n'] += 1
            snap = deepcopy(self.torrents[key])
            # 1st call = before (downloading), 2nd call = immediate after stop (still downloading),
            # 3rd call = retry confirms stoppedDL
            if calls['n'] >= 3:
                self.torrents[key].state = 'stoppedDL'
                snap.state = 'stoppedDL'
            return snap

        self.plugin._session = delayed_session
        self.assertTrue(self.plugin._upload_blocked(self.downloader, deepcopy(torrent)))
        self.assertTrue(self.guard('pack')['guard_paused'])
        self.assertNotIn('guard_pause_pending', self.guard('pack'))
        self.assertEqual(calls['n'], 3)

    def test_slow_async_stop_uses_pending_and_recovers_next_round(self):
        self.plugin._enable_spool_guard = True
        self.plugin.UPLOAD_KEEP_RUNNING_SECONDS = 0  # 关掉边传边下，只测整包暂停
        self.sample(20)
        self.new('pack', state='downloading', files=[self.file('E1.mkv', progress=1), self.file('E2.mkv')],
                 progress=.5, downloaded=100, time_active=60)
        self.rows = [self.row('E1.mkv', download_hash='pack')]
        self.write_receipts()
        # Simulate qB accepting stop_torrents=True but not transitioning within retry window
        self.downloader.stop_torrents.side_effect = lambda ids: True
        self.assertTrue(self.plugin._upload_blocked(self.downloader, deepcopy(self.torrents['pack'])))
        self.assertNotIn('guard_paused', self.guard('pack'))
        self.assertTrue(self.guard('pack')['guard_pause_pending'])
        # qB finishes stopping asynchronously after the round
        self.torrents['pack'].state = 'stoppedDL'
        # Next round while receipt still pending -> promotes guard_pause_pending to guard_paused
        self.advance(300)
        self.sample(20)
        self.run_round()
        self.assertTrue(self.guard('pack')['guard_paused'])
        self.assertNotIn('guard_pause_pending', self.guard('pack'))
        self.assertEqual(self.torrents['pack'].state, 'stoppedDL')
        # Receipt completes -> recovers cleanly
        self.advance(300)
        self.sample(20)
        self.write_receipts(self.receipt(self.rows[0]))
        self.run_round()
        self.assertEqual(self.torrents['pack'].state, 'downloading')
        self.assertNotIn('guard_paused', self.guard('pack'))
        self.assertEqual(self.files['pack'][0].priority, 0)

    def test_cross_seed_ignores_zero_activity_paused_shell_but_blocks_active_owner(self):
        self.plugin._enable_spool_guard = True
        self.sample(20)
        pack = self.new('pack', state='downloading', files=[self.file('E1.mkv', progress=1), self.file('E2.mkv')],
                        progress=.5, downloaded=100, time_active=60)
        shell = self.new('shell', state='stoppedDL', files=[self.file('E1.mkv', progress=0)],
                         progress=0, downloaded=0, completed=0, time_active=0)
        row = self.row('E1.mkv', download_hash='shell')
        self.rows = [row]
        self.write_receipts(self.receipt(row))
        self.plugin._ownership_torrents = [deepcopy(pack), deepcopy(shell)]
        self.assertEqual(self.plugin._classify_transfer_evidence(pack, self.files['pack'][0], [row]), 'CONFIRMED')
        # If other_hash has real activity/progress, still conservatively returns UNKNOWN
        shell.downloaded = 1024
        self.plugin._ownership_torrents = [deepcopy(pack), deepcopy(shell)]
        self.assertEqual(self.plugin._classify_transfer_evidence(pack, self.files['pack'][0], [row]), 'UNKNOWN')
