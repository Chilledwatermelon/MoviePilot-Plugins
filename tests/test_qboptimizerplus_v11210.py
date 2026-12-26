from copy import deepcopy
from unittest.mock import Mock, call, patch

from test_qboptimizerplus_v1121 import GIB, Obj
from test_qboptimizerplus_v1127 import SchedulingReplay


class DuplicateCase(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.downloads.get_by_hash.side_effect = lambda key: Obj(username='RSS', download_hash=key)

    def pair(self, name='Series', *, skipped=False):
        path = self.root / name
        path.mkdir(exist_ok=True)
        self.main = self.new('keeper', name=name, state='downloading', progress=.6, downloaded=1200,
                             completed=1200, time_active=800, content_path=str(path),
                             files=[self.file(name + '/E01.mkv', progress=1, priority=0 if skipped else 1),
                                    self.file(name + '/E02.mkv', progress=.2)])
        self.dup = self.new('dup', name=name, content_path=str(path), added_on=self.clock.time() - 600,
                            files=[self.file(name + '/E01.mkv'), self.file(name + '/E02.mkv')])
        self.guards = self.plugin.data['file_upload_guard'] = {
            'qb': {'keeper': self.entry(self.main, skipped=[0] if skipped else []),
                   'dup': self.entry(self.dup, states={'0': 'UNKNOWN', '1': 'UNKNOWN'})},
            'other': {'dup': self.entry(self.dup, guard_paused=True)}}
        self.dirty = self.guards['qb']['dup']
        self.snapshot()

    def shared(self, **fields):
        self.pair(**fields)
        self.partial = self.root / (self.main.name + '/E02.mkv.!qB')
        self.partial.write_bytes(bytes(200))
        self.move = self.row(self.main.name + '/E01.mkv', download_hash='keeper')
        self.rows = [self.move]
        self.proof = self.receipt(self.move)
        self.write_receipts(self.proof)
        self.saved = dict(src=self.move.src, dest=self.move.dest, target_path=self.move.dest, size=self.move.size,
                          account_id=self.move.account_id, uploaded_at=self.proof['uploaded_at'])
        self.dirty.update(states={'0': 'CONFIRMED', '1': 'LOCAL_PRESENT'}, confirmed_files={'0': self.saved})

    def add_peer(self, key='peer'):
        peer = self.new(key, name=self.dup.name, content_path=self.dup.content_path,
                        files=deepcopy(self.files['dup']))
        self.snapshot()
        return peer

    def check(self):
        files = self.plugin._get_torrent_files(self.downloader, 'dup', force_refresh=True)
        keeper_files = self.plugin._get_torrent_files(self.downloader, 'keeper', force_refresh=True)
        return self.plugin._unstarted_duplicate_evidence(self.downloader, self.dup, self.main, files, keeper_files)[0]

    def dedupe(self, snapshot=None):
        self.plugin._dedupe_torrents(self.downloader, self.snapshot() if snapshot is None else snapshot)

    def assert_removed(self):
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='dup')
        self.assertIn('dup', self.plugin._removed_hashes)
        self.assertNotIn('dup', self.torrents)
        self.assertNotIn('dup', self.plugin.data['file_upload_guard']['qb'])
        self.assertTrue(self.plugin.data['file_upload_guard']['other']['dup']['guard_paused'])
        self.assertIn('keeper', self.torrents)
        self.qbc.torrents_file_priority.assert_not_called()
        self.downloader.stop_torrents.assert_not_called()


class DuplicateEvidenceTests(DuplicateCase):
    def test_unknown_is_clean_and_has_no_guard_side_effect(self):
        self.pair()
        self.plugin.save_data = Mock(wraps=self.plugin.save_data)
        before = deepcopy(self.guards)
        self.assertEqual(self.check(), 'CLEAN')
        self.assertEqual(self.guards, before)
        self.plugin.save_data.assert_not_called()
        self.plugin._upload_blocked = Mock(side_effect=AssertionError('unexpected guard mutation'))
        self.dedupe()
        self.assert_removed()
        self.plugin._upload_blocked.assert_not_called()
        self.assertEqual(self.query.all.call_count, 3)

    def test_seveso_confirmed_local_and_verified_keeper_skip(self):
        self.shared(name='塞维索', skipped=True)
        self.plugin._defer_new(self.dup, 'path_conflict')
        self.plugin._flush_backoff()
        before = deepcopy(self.guards)
        self.assertFalse(self.plugin._dedupe_allowed(self.dup))
        self.assertTrue(self.plugin._dedupe_allowed(self.dup, self.main))
        self.assertEqual(self.check(), 'SHARED')
        self.assertEqual(self.guards, before)
        self.dedupe()
        self.assert_removed()
        self.assertEqual(self.guard('keeper')['skipped'], [0])
        self.assertNotIn('dup', self.plugin.data['add_stopped_backoff']['qb'])
        self.assertEqual(self.partial.stat().st_size, 200)
        self.assertEqual(self.qbc.torrents_info.call_args_list, [call(), call(torrent_hashes='dup')])

    def test_monitor_bound_to_duplicate_removes_only_record_and_resumes_keeper(self):
        self.shared(name='Gurazeni.2018', skipped=True)
        self.move.download_hash = 'DUP'
        self.main.state = 'stoppedDL'
        self.plugin._save_threshold_paused({'keeper'}, [self.main])
        self.assertEqual(self.check(), 'SHARED')
        self.dedupe()
        self.assert_removed()
        self.assertEqual(self.guard('keeper')['skipped'], [0])
        self.assertEqual(self.partial.stat().st_size, 200)
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['keeper'])

    def test_monitor_bound_to_one_of_three_unstarted_peers_keeps_owner_until_last(self):
        self.shared(name='塞维索', skipped=True)
        self.move.download_hash = 'peer'
        self.add_peer()
        self.add_peer('another')
        self.assertEqual(self.check(), 'SHARED')
        self.dedupe()
        self.assertEqual(set(self.torrents), {'keeper'})
        self.assertEqual(self.plugin._removed_hashes, {'dup', 'another', 'peer'})
        self.assertEqual(self.qbc.torrents_delete.call_args_list[-1], call(delete_files=False, torrent_hashes='peer'))
        self.assertEqual(self.partial.stat().st_size, 200)
        self.assertEqual(self.guard('keeper')['skipped'], [0])
        self.qbc.torrents_file_priority.assert_not_called()
        self.downloader.stop_torrents.assert_not_called()

    def test_monitor_bound_to_duplicate_requires_each_skipped_episode(self):
        self.pair(name='999.Critical.Condition', skipped=True)
        names = [f'{self.main.name}/E{i:02}.mkv' for i in range(1, 9)]
        self.files['keeper'] = [self.file(name, priority=0, progress=1) for name in names[:-1]]
        self.files['keeper'].append(self.file(names[-1], progress=.58))
        self.files['dup'] = [self.file(name) for name in names]
        self.guards['qb']['keeper']['skipped'] = list(range(7))
        self.rows = [self.row(name, id=i, download_hash='dup') for i, name in enumerate(names[:-1], 1)]
        receipts = [self.receipt(row) for row in self.rows]
        self.write_receipts(*receipts[:-1])
        self.assertEqual(self.check(), 'BLOCKED')
        self.write_receipts(*receipts)
        self.assertEqual(self.check(), 'SHARED')
        self.dedupe()
        self.assert_removed()

    def test_misbound_move_requires_active_keeper_and_current_selection_change(self):
        self.shared(skipped=True)
        self.move.download_hash = 'dup'
        for fields in (dict(skipped=[]), dict(skipped=[1]), dict(added_on=self.main.added_on + 1)):
            with self.subTest(fields=fields), patch.dict(self.guards['qb']['keeper'], fields):
                self.assertEqual(self.check(), 'BLOCKED')
        with patch.object(self.files['keeper'][0], 'priority', 1):
            self.assertEqual(self.check(), 'BLOCKED')
        with patch.multiple(self.main, progress=0, downloaded=0, completed=0):
            self.assertEqual(self.check(), 'BLOCKED')
        for field in ('progress', 'downloaded', 'completed'):
            activity = dict(progress=0, downloaded=0, completed=0)
            activity[field] = 1
            with self.subTest(field=field), patch.multiple(self.main, **activity):
                self.assertEqual(self.check(), 'SHARED')
        self.qbc.torrents_delete.assert_not_called()

    def test_misbound_move_rejects_missing_receipt_bad_source_and_conflicting_history(self):
        self.shared(skipped=True)
        self.move.download_hash = 'dup'
        for field, value in [('download_hash', ''), ('download_hash', None), ('download_hash', 'third'),
                             ('status', False), ('mode', 'copy'), ('ts', self.main.added_on - 1),
                             ('size', 1001), ('account_id', 'other'), ('dest', '/other')]:
            with self.subTest(field=field), patch.object(self.move, field, value):
                self.assertEqual(self.check(), 'BLOCKED')
        for field, value in [('download_hash', 'other'), ('account_id', 'other'), ('target_path', '/other'),
                             ('uploaded_at', self.clock.time() - 1)]:
            with self.subTest(saved=field), patch.dict(self.saved, {field: value}):
                self.assertEqual(self.check(), 'BLOCKED')
        for extra in (self.row('Series/unknown.mkv', download_hash='dup'),
                      self.row('Series/E02.mkv', download_hash='dup'),
                      self.row('Series/E01.mkv', ts=self.move.ts - 1, status=False, download_hash='dup'),
                      self.row('Series/E01.mkv', ts=self.move.ts - 1, mode='copy', download_hash='dup'),
                      self.row('Series/E01.mkv', id=2, status=False, download_hash='keeper'),
                      self.row('Series/E01.mkv', download_hash='keeper')):
            with self.subTest(extra=extra):
                self.rows = [self.move, extra]
                self.assertEqual(self.check(), 'BLOCKED')
        self.rows = [self.move]
        self.write_receipts()
        self.assertEqual(self.check(), 'BLOCKED')
        self.dedupe()
        self.qbc.torrents_delete.assert_not_called()

    def test_misbound_peer_requires_live_unstarted_same_files_and_roots(self):
        self.shared(skipped=True)
        self.move.download_hash = 'peer'
        peer = self.add_peer()
        for field, value in [('progress', .01), ('downloaded', 1), ('completed', 1), ('time_active', 1),
                             ('completion_on', 1), ('state', 'downloading'), ('dlspeed', 1),
                             ('name', 'other'), ('save_path', str(self.root.parent)),
                             ('temp_path', str(self.root / 'private'))]:
            with self.subTest(field=field), patch.object(peer, field, value, create=True):
                self.snapshot()
                self.assertEqual(self.check(), 'BLOCKED')
        self.snapshot()
        for field, value in [('progress', .01), ('progress', None), ('progress', '0'), ('index', 5),
                             ('name', 'Series/other.mkv'), ('size', 999)]:
            with self.subTest(field=field), patch.object(self.files['peer'][1], field, value, create=True):
                self.assertEqual(self.check(), 'BLOCKED')
        self.torrents.pop('peer')
        self.snapshot()
        self.assertEqual(self.check(), 'BLOCKED')
        self.dedupe()
        self.qbc.torrents_delete.assert_not_called()

    def test_transfer_evidence_rechecks_latest_exact_source(self):
        self.shared()
        self.dirty.pop('confirmed_files')
        self.dirty.update(unresolved=[0], unresolved_reasons={'0': 'transfer_evidence'})
        self.dirty['states']['0'] = 'UNKNOWN'
        self.rows.insert(0, self.row('Series/unrelated.mkv', download_hash='other', status=False))
        self.assertEqual(self.check(), 'SHARED')
        self.dedupe()
        self.assert_removed()

    def test_full_round_heals_mixed_guard_only_after_departure(self):
        self.shared(name='塞维索', skipped=True)
        self.plugin._enable_spool_guard = True
        self.sample(100)
        self.plugin.data['recovery_state_v2'] = {'qb': {'keeper': self.entry(self.main, moved=[0])}}
        self.qbc.torrents_delete.side_effect = lambda **kwargs: True
        before = deepcopy(self.dirty)
        self.run_round()
        self.qbc.torrents_delete.assert_called_once_with(torrent_hashes='dup', delete_files=False)
        self.assertEqual(self.guard('dup'), before)
        self.assertNotIn('dup', self.plugin._removed_hashes)
        self.next_round(1)
        self.qbc.torrents_delete.reset_mock()
        self.qbc.torrents_delete.side_effect = self.downloader.delete
        self.run_round()
        self.assert_removed()
        self.assertEqual(self.guard('keeper')['skipped'], [0])
        self.assertEqual(self.partial.stat().st_size, 200)

    def test_current_keeper_move_before_duplicate_added(self):
        self.shared(skipped=True)
        self.move.ts = self.dup.added_on - 100
        self.dirty['prior_moved'] = self.dirty.pop('confirmed_files')
        self.assertEqual(self.check(), 'SHARED')
        self.move.ts = self.dup.added_on
        self.assertEqual(self.check(), 'BLOCKED')
        self.move.ts = self.main.added_on - 1
        self.assertEqual(self.check(), 'BLOCKED')
        self.move.ts = self.dup.added_on - 100
        self.dedupe()
        self.assert_removed()

    def test_older_library_requires_both_sessions_and_live_destination(self):
        self.shared(name='Knot.2021.1080p')
        self.plugin._enable_spool_guard = True
        target = self.root / 'cloud.mkv'
        target.write_bytes(bytes(1000))
        self.move.download_hash = 'previous'
        self.move.ts = self.clock.time() - 86400
        self.move.dest = str(target)
        self.write_receipts(self.receipt(self.move))
        self.saved.update(dest=str(target), target_path=str(target))
        self.dirty['prior_moved'] = self.dirty.pop('confirmed_files')
        self.assertEqual(self.check(), 'SHARED')
        with patch.object(self.plugin, '_automatic_media', side_effect=lambda t: t.hash == 'dup'):
            self.assertEqual(self.check(), 'BLOCKED')
        self.move.ts -= 14 * 86400
        self.assertEqual(self.check(), 'BLOCKED')
        self.move.ts += 14 * 86400
        target.write_bytes(b'partial')
        self.assertEqual(self.check(), 'BLOCKED')
        target.write_bytes(bytes(1000))
        self.dedupe()
        self.assert_removed()

    def test_selection_exception_only_for_verified_keeper_skip(self):
        self.shared(skipped=True)
        main_guard = self.guards['qb']['keeper']
        with patch.dict(main_guard, skipped=[]):
            self.assertEqual(self.check(), 'BLOCKED')
        with patch.dict(main_guard, added_on=self.main.added_on + 1):
            self.assertEqual(self.check(), 'BLOCKED')
        self.write_receipts()
        self.assertEqual(self.check(), 'BLOCKED')
        self.write_receipts(self.proof)
        for field, value in [('name', 'Series/other.mkv'), ('size', 1010), ('index', 4), ('priority', 0)]:
            with self.subTest(field=field), patch.object(self.files['dup'][1], field, value, create=True):
                self.assertEqual(self.check(), 'BLOCKED')
        self.qbc.torrents_delete.assert_not_called()

    def test_implicit_selection_or_size_never_authorizes_deletion(self):
        self.shared(skipped=True)
        del self.files['dup'][0].priority
        self.assertEqual(self.check(), 'BLOCKED')
        self.files['dup'][0].priority = 1
        for key in ('dup', 'keeper'):
            self.files[key].append(self.file('Series/Extras.txt'))
            del self.files[key][-1].size
        self.dedupe()
        self.qbc.torrents_delete.assert_not_called()

    def test_receipt_cannot_prove_origin_or_override_latest_failure(self):
        self.shared()
        for field, value in [('download_hash', ''), ('download_hash', None), ('download_hash', 'dup'),
                             ('download_hash', 'third'), ('src', 'E01.mkv'), ('dest', '/other'),
                             ('account_id', 'other'), ('mode', 'copy'), ('size', 0), ('size', 1001),
                             ('ts', 0), ('ts', self.clock.time() + 20), ('status', False)]:
            with self.subTest(field=field, value=value), patch.object(self.move, field, value):
                self.assertEqual(self.check(), 'BLOCKED')
        for field, value in [('src', 'old'), ('dest', 'old'), ('target_path', 'old'), ('account_id', 'other'),
                             ('size', 0), ('uploaded_at', self.clock.time() - 1)]:
            with self.subTest(saved=field), patch.dict(self.saved, {field: value}):
                self.assertEqual(self.check(), 'BLOCKED')
        for update in [dict(bytes_uploaded=900), dict(phase='COPYING'), dict(status='FAILED'),
                       dict(account_id='other'), dict(uploaded_at=self.move.ts - 61)]:
            with self.subTest(receipt=update):
                self.write_receipts(dict(self.proof, **update))
                self.assertEqual(self.check(), 'BLOCKED')
        self.write_receipts(self.proof, age=91)
        self.assertEqual(self.check(), 'BLOCKED')
        self.write_receipts(self.proof)
        self.rows.clear()
        self.assertEqual(self.check(), 'BLOCKED')
        self.rows.extend([self.move, self.row('Series/E01.mkv', id=2, download_hash='keeper', status=False)])
        self.dedupe()
        self.qbc.torrents_delete.assert_not_called()
        self.assertEqual(self.guard('dup'), self.dirty)

    def test_inconsistent_target_account_and_tied_records_block(self):
        self.shared()
        for item in [dict(path='/other'), dict(path=self.move.dest, account_id='other')]:
            with self.subTest(item=item), patch.object(self.move, 'dest_fileitem', item, create=True):
                self.assertEqual(self.check(), 'BLOCKED')
        self.dirty.pop('confirmed_files')
        other = self.row('Series/E01.mkv', download_hash='keeper', dest='/cloud/Other/E01.mkv')
        self.write_receipts(self.proof, self.receipt(other))
        self.rows.append(other)
        self.assertEqual(self.check(), 'BLOCKED')
        self.dedupe()
        self.qbc.torrents_delete.assert_not_called()

    def test_unreadable_missing_or_nonzero_raw_progress_and_activity(self):
        self.pair()
        for field in ('progress', 'completed', 'downloaded', 'time_active', 'completion_on'):
            with self.subTest(field=field), patch.object(self.dup, field, 1):
                self.assertEqual(self.check(), 'BLOCKED')
            with self.subTest(missing=field), patch.object(self.dup, field, None):
                self.assertEqual(self.check(), 'BLOCKED')
        file = self.files['dup'][0]
        for progress in (False, '0', None, .00001, float('nan'), float('inf'), -1):
            with self.subTest(progress=progress), patch.object(file, 'progress', progress):
                self.assertEqual(self.check(), 'BLOCKED')
        del file.progress
        self.assertEqual(self.check(), 'BLOCKED')
        self.dedupe()
        self.qbc.torrents_delete.assert_not_called()

    def test_protection_recovery_and_real_guard_history_are_never_removed(self):
        self.pair()
        for field, value in [('guard_paused', True), ('guard_pause_pending', True), ('skipped', [0]),
                             ('side_blocked', True), ('receipt_errors', [0]), ('unresolved', [0]),
                             ('states', {'0': 'UPLOAD_PENDING'}), ('states', {'0': 'TRANSFER_FAILED'}),
                             ('states', {'0': 'LOCAL_PRESENT'}), ('states', {'9': 'UNKNOWN'})]:
            with self.subTest(field=field), patch.dict(self.dirty, {field: value}):
                self.assertEqual(self.check(), 'BLOCKED')
        for reason in ('progress', 'local_vanished', 'missingfiles', 'skipped', 'legacy'):
            with self.subTest(reason=reason), patch.dict(self.dirty, unresolved_reasons={'0': reason}):
                self.assertEqual(self.check(), 'BLOCKED')
        for field in ('_protected_hashes', '_recovering_hashes', '_rebuild_slots', '_rechecked_this_run'):
            with self.subTest(field=field), patch.object(self.plugin, field, {'dup'}):
                self.assertEqual(self.check(), 'BLOCKED')
        for table, data in [('replacement_pending', {'old': dict(downloader='qb', new_hash='dup')}),
                            ('partfile_pending', {'dup': dict(downloader='qb')}),
                            ('partfile_rebuilt', {'dup': dict(added_on=self.dup.added_on)}),
                            ('recovery_state_v2', {'qb': {'dup': dict(attempts=1)}}),
                            ('moved_files_handled', {'dup': [0]})]:
            with self.subTest(table=table), patch.dict(self.plugin.data, {table: data}):
                self.assertEqual(self.check(), 'BLOCKED')
        self.plugin._schedule_entries('probe_paused')['dup'] = self.entry(self.dup)
        self.dedupe()
        self.qbc.torrents_delete.assert_not_called()

    def test_tag_only_manual_excluded_active_and_private_temp_never_qualify(self):
        self.pair()
        for history in (None, Obj(username='RSS'), Obj(username='RSS', download_hash='other'),
                        Obj(username='manual', download_hash='dup')):
            with self.subTest(history=history), patch.object(self.plugin, '_get_download_history', return_value=history):
                self.assertEqual(self.check(), 'BLOCKED')
        for field, value in [('temp_path', str(self.root / 'temp')), ('download_path', '../unknown'),
                             ('content_path', '/outside'), ('added_on', 0), ('tags', 'keep'),
                             ('state', 'uploading'), ('state', 'forcedUP'), ('state', 'queuedUP'),
                             ('state', 'stalledUP'), ('dlspeed', 1), ('upspeed', 1)]:
            with self.subTest(field=field, value=value), patch.object(self.dup, field, value, create=True):
                self.assertEqual(self.check(), 'BLOCKED')
        with patch.object(self.plugin, '_local_files', side_effect=PermissionError):
            self.assertEqual(self.check(), 'BLOCKED')
        self.dup.tags = 'keep'
        self.dedupe()
        self.qbc.torrents_delete.assert_not_called()

    def test_extra_local_payload_blocks_shared_owner(self):
        self.shared()
        (self.root / 'Series/E02.mkv').touch()
        self.dedupe()
        self.qbc.torrents_delete.assert_not_called()
        self.assertIn('dup', self.torrents)


class DuplicateRaceTests(DuplicateCase):
    def test_refused_delete_preserves_misbound_owner_for_full_round_retry(self):
        self.shared(name='塞维索', skipped=True)
        self.move.download_hash = 'peer'
        self.add_peer()
        self.main.state = 'stoppedDL'
        self.plugin._save_threshold_paused({'keeper'}, [self.main])
        self.plugin._enable_spool_guard = True
        self.sample(100)
        self.qbc.torrents_delete.side_effect = lambda **kwargs: False
        self.run_round()
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='dup')
        self.assertEqual(set(self.torrents), {'keeper', 'dup', 'peer'})
        self.next_round(1)
        self.qbc.torrents_delete.side_effect = self.downloader.delete
        self.run_round()
        self.assertEqual(set(self.torrents), {'keeper'})
        self.assertEqual(self.guard('keeper')['skipped'], [0])
        self.assertEqual(self.partial.stat().st_size, 200)
        self.downloader.start_torrents.assert_called_once_with(ids=['keeper'])

    def test_misbound_peer_is_rechecked_at_delete_even_with_cached_files(self):
        self.shared(skipped=True)
        self.move.download_hash = 'peer'
        peer = self.add_peer()
        self.plugin._get_torrent_files(self.downloader, 'peer')
        self.assertEqual(self.check(), 'SHARED')
        for task, field in [(self.files['peer'][1], 'progress'), (peer, 'time_active')]:
            with self.subTest(field=field), patch.object(task, field, 1):
                self.assertFalse(self.plugin._delete_torrent(
                    self.downloader, self.dup, self.snapshot(), '', record_only=True, duplicate_of=self.main))
        before = self.snapshot()
        self.torrents.pop('peer')
        self.assertFalse(self.plugin._delete_torrent(
            self.downloader, self.dup, before, '', record_only=True, duplicate_of=self.main))
        self.qbc.torrents_delete.assert_not_called()

    def test_final_snapshot_changes_abort_deletion(self):
        self.pair()
        before = self.snapshot()
        for task, field, value in [(self.main, 'added_on', self.main.added_on + 1),
                                   (self.main, 'content_path', str(self.root / 'new')),
                                   (self.dup, 'state', 'downloading'), (self.dup, 'downloaded', 1),
                                   (self.dup, 'added_on', self.dup.added_on + 1),
                                   (self.dup, 'temp_path', str(self.root)), (self.dup, 'tags', 'keep')]:
            with self.subTest(task=task.hash, field=field), patch.object(task, field, value, create=True):
                self.next_round()
                self.dedupe(before)
                self.qbc.torrents_delete.assert_not_called()
        self.torrents.pop('keeper')
        self.next_round()
        self.dedupe(before)
        self.qbc.torrents_delete.assert_not_called()
        self.assertEqual(self.guard('dup'), self.dirty)

    def test_latest_history_receipt_and_file_changes_are_checked_twice(self):
        self.shared(skipped=True)
        for mode in ('db', 'receipt', 'files', 'owner', 'failed', 'unreadable', 'progress'):
            with self.subTest(mode=mode):
                self.next_round(1)
                self.rows = [deepcopy(self.move)]
                self.write_receipts(self.proof)
                self.query.all.side_effect = lambda: list(self.rows)
                self.qbc.torrents_files.side_effect = lambda torrent_hash: deepcopy(self.files[torrent_hash])
                self.files['keeper'][0].size = 1000
                self.files['dup'][0].progress = 0

                def change(torrent_hashes=None):
                    if mode == 'db':
                        self.query.all.side_effect = TimeoutError()
                    elif mode == 'receipt':
                        self.write_receipts(dict(self.proof, status='FAILED'))
                    elif mode == 'files':
                        self.files['keeper'][0].size = 1001
                    elif mode == 'owner':
                        self.rows[0].download_hash = 'third'
                    elif mode == 'failed':
                        self.rows.append(self.row('Series/E01.mkv', id=2, status=False, download_hash='keeper'))
                    elif mode == 'unreadable':
                        self.qbc.torrents_files.side_effect = TimeoutError()
                    else:
                        del self.files['dup'][0].progress
                    return self.downloader.snapshot(torrent_hashes)

                self.qbc.torrents_info.side_effect = change
                self.qbc.torrents_info.reset_mock()
                self.dedupe()
                self.qbc.torrents_info.assert_called_once_with()
                self.qbc.torrents_delete.assert_not_called()
                self.assertEqual(self.guard('dup'), self.dirty)

    def test_guard_takeover_or_keeper_skip_withdrawal_during_delete(self):
        self.shared(skipped=True)
        for key, changes in [('dup', dict(guard_paused=True)), ('keeper', dict(skipped=[]))]:
            with self.subTest(key=key), patch.dict(self.guards['qb'][key]):
                self.next_round(1)

                def change(torrent_hashes=None):
                    self.guards['qb'][key].update(changes)
                    return self.downloader.snapshot(torrent_hashes)

                self.qbc.torrents_info.side_effect = change
                self.dedupe()
                self.qbc.torrents_delete.assert_not_called()
                self.assertIn('dup', self.torrents)

    def test_normal_return_without_departure_query_failure_and_readd_keep_state(self):
        self.shared()
        for mode in ('ignored', 'timeout', 'readded', 'bad_result'):
            with self.subTest(mode=mode):
                self.next_round(1)
                self.plugin._defer_new(self.dup, 'path_conflict')
                self.plugin._flush_backoff()
                self.plugin._get_torrent_files(self.downloader, 'dup')
                self.plugin._occupied_paths(self.downloader, self.snapshot())
                cached = self.plugin._occupied_cache['dup']
                self.qbc.torrents_delete.side_effect = lambda **kwargs: True

                def verify(torrent_hashes=None):
                    if torrent_hashes is not None:
                        if mode == 'timeout':
                            raise TimeoutError()
                        if mode == 'bad_result':
                            return None
                        if mode == 'readded':
                            new = deepcopy(self.dup)
                            new.added_on += 1
                            return [new]
                    return self.downloader.snapshot(torrent_hashes)

                self.qbc.torrents_info.side_effect = verify
                self.qbc.torrents_delete.reset_mock()
                self.dedupe()
                self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='dup')
                self.assertEqual(self.plugin._occupied_cache['dup'], cached)
                self.assertNotIn('dup', self.plugin._removed_hashes)
                self.assertEqual(self.guard('dup'), self.dirty)
                self.assertIn('dup', self.plugin._backoff_entries())

    def test_timeout_after_successful_delete_reconciles_once(self):
        self.shared()

        def timeout(**kwargs):
            self.downloader.delete(**kwargs)
            raise TimeoutError()

        self.qbc.torrents_delete.side_effect = timeout
        self.dedupe()
        self.assert_removed()
        self.assertEqual(self.qbc.torrents_info.call_count, 2)

    def test_false_delete_response_also_requires_departure_check(self):
        self.pair()
        self.qbc.torrents_delete.side_effect = lambda **kwargs: False
        self.dedupe()
        self.assertEqual(self.qbc.torrents_info.call_args_list, [call(), call(torrent_hashes='dup')])
        self.assertNotIn('dup', self.plugin._removed_hashes)
        self.assertEqual(self.guard('dup'), self.dirty)


class DedupeBudgetTests(DuplicateCase):
    def test_group_key_normalizes_mixed_path_separators(self):
        self.pair()
        self.main.save_path = str(self.root / 'shows' / 'tv')
        self.dup.save_path = str(self.root / 'shows') + '\\tv'
        with patch.object(self.plugin, '_dedupe_file_groups') as groups:
            self.dedupe()
            groups.assert_called_once()
            self.assertEqual({task.hash for task in groups.call_args.args[1]}, {'keeper', 'dup'})

    def group(self, group, mixed):
        for i in range(2):
            self.new(f'{group}-{i}', name=group, state='downloading' if not i and mixed else 'stoppedDL',
                     progress=.5 if not i and mixed else 0)

    def test_eight_mixed_two_pure_rotate_separately_and_borrow(self):
        self.downloads.get_by_hash.side_effect = None
        for i in range(6):
            self.group(f'p{i:02}', False)
        for i in range(16):
            self.group(f'm{i:02}', True)
        for step in range(2):
            self.next_round()
            self.qbc.torrents_files.reset_mock()
            self.dedupe()
            names = {c.kwargs['torrent_hash'].split('-')[0] for c in self.qbc.torrents_files.call_args_list}
            expected = {f'm{i:02}' for i in range(8 * step, 8 * (step + 1))}
            expected.update(f'p{i:02}' for i in range(2 * step, 2 * (step + 1)))
            self.assertEqual(names, expected)
            self.assertEqual(self.qbc.torrents_files.call_count, 20)
        for key in list(self.torrents):
            if key.startswith('p') and not key.startswith('p00'):
                del self.torrents[key]
        self.next_round()
        self.qbc.torrents_files.reset_mock()
        self.dedupe()
        self.assertEqual(self.qbc.torrents_files.call_count, 20)
        self.assertEqual(sum(c.kwargs['torrent_hash'].startswith('m') for c in
                             self.qbc.torrents_files.call_args_list), 18)
        self.qbc.torrents_delete.assert_not_called()

    def test_large_group_charges_keepers_and_visits_tail_across_batches(self):
        self.downloads.get_by_hash.side_effect = None
        for i in range(95):
            self.new(f'{i:03}', name='pack', state='downloading' if i == 0 else 'stoppedDL')
        visited = set()
        for _ in range(3):
            self.next_round()
            self.qbc.torrents_files.reset_mock()
            self.dedupe()
            keys = [c.kwargs['torrent_hash'] for c in self.qbc.torrents_files.call_args_list]
            self.assertEqual(len(keys), self.plugin._dedupe_members)
            self.assertLessEqual(len(keys), 40)
            self.assertIn('000', keys)
            visited.update(keys)
        self.assertEqual(visited, self.torrents.keys())
        self.qbc.torrents_delete.assert_not_called()

    def test_large_group_keeps_each_episode_and_converges(self):
        for episode in ('E1', 'E2', 'E3'):
            self.new(episode, name='pack', progress=.2, state='downloading', files=[self.file(episode + '.mkv')])
        for i in range(91):
            self.new(f'd{i:03}', name='pack', files=[self.file(f'E{i % 3 + 1}.mkv')])
        self.new('separate', name='pack', files=[self.file('E4.mkv')])
        for _ in range(3):
            self.next_round()
            self.dedupe()
            self.assertLessEqual(self.plugin._dedupe_members, 40)
        self.assertEqual(set(self.torrents), {'E1', 'E2', 'E3', 'separate'})
        self.assertEqual(self.qbc.torrents_delete.call_count, 91)

    def test_changed_keeper_signature_still_costs_one_member(self):
        self.downloads.get_by_hash.side_effect = None
        self.new('main', name='pack', state='downloading', progress=.5)
        for i in range(90):
            self.new(f'd{i:02}', name='pack')
        self.dedupe()
        self.files['main'] = [self.file('different.mkv')]
        self.next_round()
        self.qbc.torrents_files.reset_mock()
        self.dedupe()
        self.assertIn(call(torrent_hash='main'), self.qbc.torrents_files.call_args_list)
        self.assertEqual(self.qbc.torrents_files.call_count, self.plugin._dedupe_members)
        self.assertLessEqual(self.plugin._dedupe_members, 40)
        self.qbc.torrents_delete.assert_not_called()

    def test_138_polluted_entries_heal_over_rounds_with_one_guard_write_per_batch(self):
        entries = {}
        for i in range(138):
            key = f'Series{i:03}'
            self.group(key, True)
            self.files[key + '-0'][0].progress = .5
            (self.root / (key + '.mkv.!qB')).touch()
            dup = self.torrents[key + '-1']
            entries[dup.hash] = self.entry(dup, states={'0': 'LOCAL_PRESENT'})
        self.plugin.data['file_upload_guard'] = {'qb': entries}
        self.plugin.save_data = Mock(wraps=self.plugin.save_data)
        for round_no in range(14):
            self.next_round()
            self.plugin.save_data.reset_mock()
            self.dedupe()
            self.assertEqual(len(self.plugin.data['file_upload_guard']['qb']), max(0, 138 - 10 * (round_no + 1)))
            self.assertEqual(sum(c.args[0] == 'file_upload_guard' for c in self.plugin.save_data.call_args_list), 1)
        self.assertEqual(len(self.torrents), 138)
        self.assertEqual(self.qbc.torrents_delete.call_count, 138)
        self.assertTrue(all(key.endswith('-0') for key in self.torrents))


class ResumePathTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.folder = self.root / 'Show'
        self.folder.mkdir()
        self.local = self.folder / 'E01.mkv.!qB'
        self.local.write_bytes(bytes(400))
        self.main = self.new('main', name='Show', content_path=str(self.folder),
                             progress=.4, downloaded=400, completed=400, time_active=900,
                             files=[self.file('Show/E01.mkv', progress=.4)])
        self.other = self.new('other', name='Show', content_path=str(self.folder),
                              files=[self.file('Show/E02.mkv')])
        self.plugin._save_threshold_paused({'main'}, [self.main])
        self.budget(1)

    def owners(self):
        return self.plugin._occupied_paths(self.downloader, self.snapshot())

    def test_shared_directory_different_episode_unblocks_only_main(self):
        index = self.owners()
        self.assertEqual(index.conflict_owners([str(self.folder)], 'main'), {'other'})
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['main'])
        self.assertTrue(index.conflicts([str(self.folder)], 'main'))
        self.assertEqual(self.torrents['other'].state, 'stoppedDL')
        self.assertNotIn('main', self.plugin.data['threshold_paused'])
        self.qbc.torrents_delete.assert_not_called()

    def test_manual_mp_identical_file_can_yield_but_qb_only_without_proof_cannot(self):
        self.files['other'] = [self.file('Show/E01.mkv')]
        self.other.tags = ''
        self.schedule()
        self.downloader.start_torrents.assert_not_called()
        self.next_round()
        self.downloads.get_by_hash.return_value = Obj(username='manual', download_hash='other')
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['main'])
        self.assertIn('other', self.torrents)
        self.qbc.torrents_delete.assert_not_called()

    def test_recorded_local_must_match_real_file_and_keeper_progress(self):
        self.other.tags = ''
        self.plugin.data['file_upload_guard'] = {'qb': {'other': self.entry(self.other, states={'0': 'LOCAL_PRESENT'})}}
        self.files['other'] = [self.file('Show/E01.mkv', size=2000)]
        self.schedule()
        self.downloader.start_torrents.assert_not_called()
        self.next_round()
        self.files['other'][0].size = 1000
        self.files['main'][0].progress = 0
        self.schedule()
        self.downloader.start_torrents.assert_not_called()
        self.next_round()
        self.files['main'][0].progress = .4
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['main'])

    def test_siblings_with_private_fragments_and_symbolic_paths_are_blocked(self):
        for name in ('E02.mkv', 'E03.mkv.!qB', 'E04.mkv'):
            with self.subTest(name=name):
                self.next_round()
                self.files['other'] = [self.file('Show/' + name.split('.!')[0])]
                if name == 'E04.mkv':
                    (self.folder / name).symlink_to(self.root / 'missing')
                else:
                    (self.folder / name).touch()
                self.schedule()
                self.downloader.start_torrents.assert_not_called()
        self.next_round()
        self.other.temp_path = str(self.root / 'private')
        self.files['other'] = [self.file('Show/E05.mkv')]
        self.schedule()
        self.downloader.start_torrents.assert_not_called()

    def test_anonymous_claims_third_party_ancestor_and_probe_use_full_index(self):
        index = self.owners()
        third = self.new('third', content_path=str(self.root / 'Show' / 'Season' / 'EP'),
                         files=[self.file('Show/Season/EP')])
        # 不是 MP 加的任务，插件不替它核实同目录的占用。
        third.tags = ''
        for path in (self.root, self.folder, self.folder / 'Season' / 'EP'):
            self.assertEqual(index.conflict_owners([str(path)], 'third'), {'main', 'other'})
        self.assertFalse(self.plugin._start_guarded(self.downloader, third, occupied=index, disk_available=GIB))
        self.assertFalse(self.plugin._start_guarded(self.downloader, self.main, occupied=index,
                                                    paused_by_plugin={'main'}, probing=True, disk_available=GIB))
        self.next_round()
        self.plugin._started_paths.update([str(self.folder / 'E03.mkv')])
        self.assertIn(None, self.owners().conflict_owners([str(self.folder)], 'main'))
        self.schedule()
        self.downloader.start_torrents.assert_not_called()

    def test_probe_pending_protected_and_unresolved_owners_never_yield(self):
        for field, value in [('guard_paused', True), ('guard_pause_pending', True), ('skipped', [0]),
                             ('unresolved_reasons', {'0': 'progress'}), ('states', {'0': 'CONFIRMED'}),
                             ('states', {'0': 'TRANSFER_FAILED'}), ('side_blocked', True)]:
            with self.subTest(field=field):
                self.next_round()
                self.plugin.data['file_upload_guard'] = {'qb': {'other': self.entry(self.other, **{field: value})}}
                self.schedule()
                self.downloader.start_torrents.assert_not_called()
        self.plugin.data.pop('file_upload_guard')
        for table, value in [('probe_paused', {'qb': {'other': self.entry(self.other)}}),
                             ('replacement_pending', {'a': dict(downloader='qb', new_hash='other')}),
                             ('partfile_pending', {'other': dict(downloader='qb')}),
                             ('moved_files_handled', {'other': [0]})]:
            with self.subTest(table=table), patch.dict(self.plugin.data, {table: value}):
                self.next_round()
                self.schedule()
                self.downloader.start_torrents.assert_not_called()
        for field in ('_recovering_hashes', '_protected_hashes', '_rebuild_slots'):
            with self.subTest(field=field):
                self.next_round()
                getattr(self.plugin, field).add('other')
                self.schedule()
                self.downloader.start_torrents.assert_not_called()

    def test_window_to_start_rechecks_owner_session_activity_and_files(self):
        for field, value in [('added_on', self.other.added_on + 1), ('state', 'downloading'),
                             ('progress', .1), ('completed', 1), ('time_active', 1),
                             ('temp_path', str(self.root)), ('content_path', str(self.root / 'renamed'))]:
            with self.subTest(field=field):
                self.next_round()
                index = self.owners()
                with patch.object(self.other, field, value, create=True):
                    self.assertFalse(self.plugin._start_guarded(self.downloader, self.main, occupied=index,
                                                                paused_by_plugin={'main'}, disk_available=GIB))
                self.assertEqual(self.plugin._last_start_reason, 'path_conflict')
        self.next_round()
        self.plugin._get_torrent_files(self.downloader, 'other')
        index = self.owners()
        self.files['other'][0].progress = .01
        self.assertFalse(self.plugin._start_guarded(self.downloader, self.main, occupied=index,
                                                    paused_by_plugin={'main'}, disk_available=GIB))
        self.downloader.start_torrents.assert_not_called()

    def test_window_to_start_new_writer_or_unavailable_snapshot_blocks(self):
        index = self.owners()
        self.new('new', state='downloading', content_path=str(self.folder), files=[self.file('Show/E04.mkv')])
        self.assertFalse(self.plugin._start_guarded(self.downloader, self.main, occupied=index,
                                                    paused_by_plugin={'main'}, disk_available=GIB))
        self.torrents.pop('new')
        self.next_round()
        self.qbc.torrents_info.side_effect = TimeoutError()
        self.schedule()
        self.downloader.start_torrents.assert_not_called()

    def test_quick_mode_never_relaxes_and_cache_changes_with_owner_state(self):
        self.sample(100)
        self.plugin._quick_mode = True
        self.plugin._quick_guard_checks['main'] = set()
        owners = self.owners()
        self.assertTrue(owners.conflicts([str(self.folder)], 'main'))
        self.assertFalse(self.plugin._start_guarded(self.downloader, self.main, occupied=owners,
                                                    paused_by_plugin={'main'}, disk_available=GIB))
        self.assertEqual(self.plugin._last_start_reason, 'path_conflict')
        self.plugin._quick_mode = False
        self.owners()
        for field, value in [('temp_path', str(self.root / 'other')), ('download_path', str(self.root)),
                             ('completed', 1), ('time_active', 10)]:
            old = self.plugin._occupied_cache['other'][0]
            setattr(self.other, field, value)
            self.owners()
            self.assertNotEqual(old, self.plugin._occupied_cache['other'][0])
        for table in ('partfile_pending', 'replacement_pending'):
            old = self.plugin._occupied_cache['other'][0]
            with patch.dict(self.plugin.data, {table: {'other': dict(downloader='qb')}}):
                self.owners()
                self.assertNotEqual(old, self.plugin._occupied_cache['other'][0])
            self.owners()
        old = self.plugin._occupied_cache['other'][0]
        self.plugin._schedule_entries('probe_paused')['other'] = self.entry(self.other)
        self.owners()
        self.assertNotEqual(old, self.plugin._occupied_cache['other'][0])
        self.downloader.start_torrents.assert_not_called()

    def test_owner_reads_are_bounded_and_seventy_orphans_remain_indexed(self):
        for i in range(69):
            self.new(f'o{i}', content_path=str(self.folder), files=[self.file(f'Show/{i}.mkv')])
        self.schedule()
        self.assertLessEqual(self.qbc.torrents_files.call_count, self.plugin.MAX_RESUME_OWNER_READS + 1)
        self.downloader.start_torrents.assert_not_called()
        self.torrents.pop('main')
        self.next_round()
        self.qbc.torrents_files.reset_mock()
        self.assertEqual(len(self.owners().conflict_owners([str(self.folder)])), 70)
        self.schedule()
        self.qbc.torrents_files.assert_not_called()

    def test_manual_task_with_empty_content_path_still_owns_local_file(self):
        self.other.content_path = ''
        self.other.tags = ''
        self.files['other'] = [self.file('Show/E01.mkv')]
        self.assertEqual(self.owners().conflict_owners([str(self.folder)], 'main'), {'other'})
        self.schedule()
        self.downloader.start_torrents.assert_not_called()

    def test_multiple_resumes_reserve_their_final_file_reads(self):
        self.plugin.MAX_RESUME_OWNER_READS = 4
        managed = {'main'}
        for name in ('Show2', 'Show3'):
            folder = self.root / name
            folder.mkdir()
            (folder / 'E01.mkv.!qB').write_bytes(bytes(400))
            self.new(name, content_path=str(folder), progress=.4, downloaded=400, completed=400, time_active=900,
                     files=[self.file(name + '/E01.mkv', progress=.4)])
            self.new(name + '-dup', content_path=str(folder), files=[self.file(name + '/E02.mkv')])
            managed.add(name)
        self.plugin._save_threshold_paused(managed, self.snapshot())
        # 首次接管窗口会先读同目录新种的清单，这里不让它读，恢复才要自己读。
        with patch.object(self.plugin, '_new_path_blocked', return_value=True):
            self.schedule()
        self.assertEqual(self.plugin._resume_owner_reads, 4)
        self.assertEqual(self.downloader.start_torrents.call_args_list, [call(ids=['main']), call(ids=['Show2'])])
        self.assertEqual(self.plugin.data['threshold_paused'], ['Show3'])


class PathBackoffTests(SchedulingReplay):
    def test_fresh_occupation_thaws_only_matching_session_and_path_reason(self):
        for key, reason in [('open', 'path_conflict'), ('busy', 'path_conflict'), ('guard', 'guard'),
                            ('library', 'all_moved'), ('stale', 'path_conflict'), ('empty', 'path_conflict')]:
            task = self.new(key)
            if key == 'empty':
                task.content_path = ''
            self.plugin._defer_new(task, reason)
        self.plugin._flush_backoff()
        self.torrents['stale'].added_on += 1
        self.next_round()
        index = self.module._PathIndex([self.torrents['busy'].content_path])
        candidates = self.plugin._build_refill_candidates(self.snapshot(), GIB, index)
        self.assertEqual({t.hash for t in candidates}, {'open', 'stale'})
        self.assertEqual(set(self.plugin._backoff_entries()), {'busy', 'guard', 'library', 'stale', 'empty'})
        self.plugin._current_downloader = 'other'
        self.assertFalse(self.plugin._deferred(self.torrents['busy']))

    def test_deep_conflict_persists_without_file_cache_until_owner_is_gone(self):
        task = self.new('hidden', files=[self.file('Other/E01.mkv')])
        path = str(self.root / 'Other' / 'E02.mkv')

        def window(occupied):
            return self.plugin._new_window(self.downloader, [task], {}, occupied, GIB, 15)

        self.assertFalse(window({path})[0])
        self.next_round()
        self.qbc.torrents_files.reset_mock()
        self.assertFalse(window({path})[0])
        self.qbc.torrents_files.assert_not_called()
        self.assertEqual(window(set())[0], [task])
        self.assertNotIn(task.hash, self.plugin._backoff_entries())


class ResumeHoldTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.task = self.new('held', state='stoppedDL', time_active=3600, progress=.935, num_seeds=0,
                             num_complete=0, downloaded=935, completed=935, amount_left=65,
                             files=[self.file('held.mkv', progress=.935)])
        (self.root / 'held.mkv.!qB').touch()
        self.plugin._save_threshold_paused({'held'}, [self.task])
        self.miss = self.entry(self.task, downloader='qb', reason='NO_CANDIDATE',
                               identity_verified=True, search_succeeded=True)
        self.plugin.data['replacement_miss'] = {'held': self.miss}
        self.plugin._confirmed_dead.add('held')
        self.budget(5)

    def held(self):
        return self.plugin._replacement_resume_hold(self.task)

    def state(self):
        return self.plugin.data['replacement_resume_hold']['qb']['held']

    def test_hold_survives_restart_rebalance_and_expires_at_six_hours(self):
        self.schedule()
        self.assertEqual(self.state(), dict(added_on=self.task.added_on, miss_ts=self.miss['ts'],
                                            hold_until=self.miss['ts'] + 21600, released_miss_ts=None,
                                            progress=.935, downloaded=935, completed=935, amount_left=65))
        self.next_round(1801)
        self.schedule()
        self.next_round(21600 - 1802)
        self.schedule()
        self.downloader.start_torrents.assert_not_called()
        self.next_round(1)
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['held'])
        self.assertEqual(self.state()['released_miss_ts'], self.miss['ts'])
        self.qbc.torrents_delete.assert_not_called()

    def test_positive_signals_and_byte_changes_release_once_per_miss(self):
        for field, value in [('num_seeds', 1), ('num_complete', 1), ('dlspeed', 1), ('availability', 1.1),
                             ('progress', .936), ('downloaded', 936), ('completed', 936), ('amount_left', 64)]:
            with self.subTest(field=field):
                self.clock.sleep(1)
                self.miss['ts'] = self.clock.time()
                self.assertTrue(self.held())
                with patch.object(self.task, field, value, create=True):
                    self.assertFalse(self.held())
                self.assertEqual(self.state()['released_miss_ts'], self.miss['ts'])
                self.assertFalse(self.held())

    def test_recent_probe_and_working_tracker_release_despite_zero_qb_counts(self):
        for table, fields in [('probed_seeders', dict(seeders=1, source='tracker')),
                              ('probe_speed_meta', dict(speed=.2)),
                              ('slow_backlog_state', dict(positive_until=self.clock.time() + 100))]:
            with self.subTest(table=table):
                self.clock.sleep(1)
                self.miss['ts'] = self.clock.time()
                self.assertTrue(self.held())
                self.plugin._schedule_entries(table)['held'] = self.entry(self.task, **fields)
                self.assertFalse(self.held())
                self.plugin._schedule_entries(table).clear()
                self.assertFalse(self.held())
        self.clock.sleep(1)
        self.miss['ts'] = self.clock.time()
        self.assertTrue(self.held())
        self.qbc.torrents_trackers.return_value = [dict(url='https://tracker.test', status=2, num_seeds=3)]
        self.assertEqual(self.plugin._verify_no_seeders(self.downloader, self.task)[0], 'alive')
        self.assertFalse(self.held())
        self.next_round()
        self.plugin._confirmed_dead.add('held')
        self.assertFalse(self.held())

    def test_unverified_misses_readd_missing_fields_and_other_downloader_do_not_hold(self):
        for field, bad in [('reason', 'SEARCH_ERROR'), ('reason', 'SEARCH_TIMEOUT'), ('reason', 'IDENTITY_UNCONFIRMED'),
                           ('identity_verified', False), ('search_succeeded', False), ('identity_verified', 1),
                           ('downloader', 'other'), ('added_on', self.task.added_on + 1), ('ts', self.clock.time() + 1),
                           ('ts', float('nan')), ('ts', 'invalid')]:
            with self.subTest(field=field, value=bad), patch.dict(self.miss, {field: bad}):
                self.assertFalse(self.held())
        for field in self.miss.copy():
            with self.subTest(missing=field), patch.dict(self.miss):
                del self.miss[field]
                self.assertFalse(self.held())
        for field in ('dlspeed', 'num_seeds', 'progress', 'completed', 'downloaded', 'amount_left'):
            with self.subTest(missing_counter=field), patch.object(self.task, field, float('nan')):
                self.assertFalse(self.held())
        self.assertTrue(self.held())
        self.task.added_on += 1
        self.assertFalse(self.held())
        self.assertEqual(self.state()['released_miss_ts'], self.miss['ts'])
        self.plugin._current_downloader = 'other'
        self.assertFalse(self.held())
        self.assertFalse(self.plugin._schedule_entries('replacement_resume_hold'))

    def test_managed_pause_and_verified_yield_are_required(self):
        self.plugin._confirmed_dead.clear()
        self.assertFalse(self.held())
        switch = self.entry(self.task, action='pause', yield_pause=True, downloader='qb')
        self.plugin.data['threshold_switch'] = {'held': switch}
        for key, value in [('added_on', 1), ('downloader', 'other'), ('action', 'resume'), ('yield_pause', False)]:
            with self.subTest(switch=key), patch.dict(switch, {key: value}):
                self.assertFalse(self.held())
        with patch.object(self.task, 'state', 'stalledDL'):
            self.assertFalse(self.held())
        with patch.object(self.task, 'tags', 'keep'):
            self.assertFalse(self.held())
        for key in ('_recovering_hashes', '_protected_hashes', '_rebuild_slots'):
            with self.subTest(protection=key), patch.object(self.plugin, key, {'held'}):
                self.assertFalse(self.held())
        self.assertFalse(self.plugin._replacement_resume_hold(self.task, set()))
        self.assertTrue(self.held())

    def test_hold_does_not_claim_path_or_consume_thaw_slot(self):
        self.plugin._spool_thaw_slots = 1
        self.new('ready')
        stats = self.metrics()
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['ready'])
        self.assertEqual(self.plugin._spool_thaw_slots, 0)
        self.assertEqual(stats['rejected']['replacement_resume_hold'], 1)
        self.assertEqual(self.plugin.data['threshold_paused'], ['held'])

    def test_final_start_interlock_in_main_and_quick_modes(self):
        self.sample(100)
        for quick in (False, True):
            with self.subTest(quick=quick):
                self.plugin._quick_mode = quick
                self.plugin._attempted_starts.clear()
                if quick:
                    self.plugin._quick_guard_checks['held'] = set()
                self.assertFalse(self.plugin._start_guarded(self.downloader, self.task, disk_available=GIB))
                self.assertEqual(self.plugin._last_start_reason, 'replacement_resume_hold')
                self.assertFalse(self.plugin._started_paths)
        self.downloader.start_torrents.assert_not_called()

    def prepare_sprint_yield(self):
        self.task.state = 'stalledDL'
        self.plugin._save_threshold_paused(set(), [self.task])
        self.plugin.data['threshold_switch'] = {'held': dict(action='resume', ts=self.clock.time())}
        self.task.size = 15 * GIB
        self.task.completed = self.task.downloaded = int(5 * GIB * .935)
        self.task.progress = self.task.completed / self.task.size
        self.task.amount_left = self.task.size - self.task.completed
        self.files['held'] = [self.file('held.mkv', size=5 * GIB, progress=.935),
                              self.file('next.mkv', size=10 * GIB)]
        for i in range(50):
            self.sized(f'oversize{i}', 50)
        self.budget(20)
        for seconds in (0, 300, 300):
            self.next_round(seconds)
            self.schedule()
        self.downloader.stop_torrents.assert_not_called()
        self.assertNotIn('replacement_resume_hold', self.plugin.data)
        self.sized('ready', 12)
        self.next_round(300)

    def test_pause_success_with_read_timeout_preserves_competitor_and_yield_evidence(self):
        self.prepare_sprint_yield()
        session = self.plugin._session

        def fail_after_pause(qbc, key):
            if key == 'held' and self.task.state == 'stoppedDL':
                raise TimeoutError()
            return session(qbc, key)

        with patch.object(self.plugin, '_session', side_effect=fail_after_pause):
            self.schedule()
        self.assertEqual(self.task.state, 'stoppedDL')
        self.downloader.start_torrents.assert_not_called()
        self.assertNotIn('replacement_resume_hold', self.plugin.data)
        self.next_round(300)
        self.schedule()
        self.assertIn('held', self.plugin.data['threshold_paused'])
        self.assertEqual(self.plugin.data['threshold_paused_owners']['qb']['held'], self.task.added_on)
        self.next_round(1501)
        self.assertTrue(self.held())
        self.assertEqual(self.state()['hold_until'], self.miss['ts'] + 21600)

    def test_bytes_arriving_during_pause_release_the_original_miss(self):
        self.prepare_sprint_yield()

        def pause(ids):
            self.task.completed += 1
            return self.downloader.stop(ids)

        self.downloader.stop_torrents.side_effect = pause
        self.schedule()
        self.assertFalse(self.held())
        self.assertEqual(self.state()['released_miss_ts'], self.miss['ts'])

    def test_sprint_yields_only_to_competitor_then_stays_out_of_sixth_round_and_refill(self):
        self.prepare_sprint_yield()
        self.schedule()
        self.assertEqual(self.task.state, 'stoppedDL')
        self.assertEqual(self.state()['hold_until'], self.miss['ts'] + 21600)
        self.budget(30)
        self.plugin.data['slow_fair_counter']['qb'] = 5
        self.plugin._drain_select = Mock(wraps=self.plugin._drain_select)
        self.next_round(1801)
        self.schedule()
        self.assertEqual(self.plugin._fair_round, 6)
        args = self.plugin._drain_select.call_args.args
        self.assertNotIn('held', {item[0] for item in args[0]})
        self.assertNotIn('held', args[9])
        self.assertNotIn('stalled_snapshot', self.plugin.data['slow_backlog_state']['qb']['held'])
        self.assertTrue(self.held())
        for key in list(self.torrents):
            if key.startswith('oversize'):
                self.torrents.pop(key)
        self.next_round(300)
        self.schedule()
        self.assertFalse(self.plugin.data['backlog_drain_state']['qb'])
        self.downloader.start_torrents.assert_called_once_with(ids=['ready'])
        self.assertEqual(self.task.state, 'stoppedDL')
        self.task.downloaded += 1
        self.next_round(300)
        self.schedule()
        self.assertEqual(self.task.state, 'downloading')
        self.assertEqual(self.state()['released_miss_ts'], self.miss['ts'])


class CompletedOwnerTests(SchedulingReplay):
    def test_real_completed_conflicts_and_absent_owners_count_once(self):
        full = self.new('full', state='stoppedUP', progress=1, files=[self.file('full.mkv', progress=1)])
        (self.root / 'full.mkv').touch()
        self.new('absent', state='stoppedUP', progress=1, files=[self.file('absent.mkv', progress=1)])
        self.new('waiting', content_path=full.content_path)
        self.new('waiting2', content_path=full.content_path)
        metrics = self.report()
        self.assertEqual(metrics['admission']['completed_owner_conflict'], 1)
        self.assertEqual(metrics['admission']['completed_shell_released'], 1)
        self.assertEqual(metrics['admission']['missing_history_backoff'], 0)
        self.assertEqual(metrics['rejected']['path_conflict'], 2)
        self.downloader.start_torrents.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_237_diskless_completed_and_six_unresolved_packs_keep_protection(self):
        for i in range(237):
            self.new(f'done{i}', progress=1, state='stoppedUP', completion_on=self.clock.time() - 86400,
                     files=[self.file(f'done{i}.mkv', progress=1)])
        packs = {f'pack{i}' for i in range(6)}
        for key in packs:
            self.new(key, state='stoppedDL', progress=.5, downloaded=1000, completed=1000, time_active=1800,
                     files=[self.file(key + '/E1.mkv', progress=1), self.file(key + '/E2.mkv')])
        self.plugin.data['threshold_paused'] = sorted(packs)
        self.new('ready')
        first = self.report()
        self.assertEqual(first['admission']['completed_shell_released'], 237)
        self.assertEqual(first['admission']['missing_history_backoff'], 0)
        self.clock.sleep(300)
        second = self.report()
        self.assertEqual(second['admission']['completed_shell_released'], 237)
        self.assertEqual(second['admission']['missing_history_backoff'], 237)
        self.assertEqual(second['admission']['completed_owner_conflict'], 0)
        for key in packs:
            self.assertEqual(self.guard(key)['unresolved_reasons'], {'0': 'progress'})
            self.assertEqual(self.torrents[key].state, 'stoppedDL')
        self.qbc.torrents_file_priority.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()
        self.downloader.start_torrents.assert_called_once_with(ids=['ready'])
