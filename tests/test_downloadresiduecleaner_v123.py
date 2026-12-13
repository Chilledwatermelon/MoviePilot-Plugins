import json
import os
import sys
from collections import UserList
from copy import copy
from types import ModuleType, SimpleNamespace as Obj
from unittest.mock import MagicMock, Mock, call, patch

from test_downloadresiduecleaner_v122 import CleanerCase
from test_qboptimizerplus_v1121 import NotFound404Error, TorrentFilesList


class SnapshotCase(CleanerCase):
    def setUp(self):
        super().setUp()
        self.tables = {}
        self.database = Mock()
        self.database.get_data.side_effect = self.read_data
        module = ModuleType('app.db.plugindata_oper')
        module.PluginDataOper = Mock(return_value=self.database)
        modules = patch.dict(sys.modules, {module.__name__: module})
        modules.start()
        self.addCleanup(modules.stop)

    def read_data(self, plugin, key):
        value = self.tables.get(key)
        if isinstance(value, Exception):
            raise value
        return value

    def paused(self, key='mag', state='stoppedDL'):
        torrent = self.torrent(key, 'Magnet', state=state, files=[], size=0, has_metadata=False, total_size=-1)
        entries = self.tables.setdefault('metadata_wait', {}).setdefault('qb', {})
        entries[key] = dict(added_on=torrent.added_on, paused=True)
        return torrent

    def lease(self, key, top='Reserved', **values):
        folder = self.root / '.qbp-inflight'
        folder.mkdir(exist_ok=True)
        data = dict(hash=key, tops=[top], ts=self.clock.time())
        data.update(values)
        (folder / f'{key}.json').write_text(json.dumps(data))

    def snapshots(self, *lists):
        self.downloader.get_torrents.side_effect = [(items, None) for items in lists]

    def vanish(self, key='gone'):
        torrent = self.torrent(key, 'OldName')
        self.torrents.pop(key)
        self.qbc.torrents_files.side_effect = self.get_files
        return torrent

    def get_files(self, torrent_hash):
        if torrent_hash not in self.torrents:
            raise NotFound404Error
        return TorrentFilesList(self.files[torrent_hash])


class MetadataTests(SnapshotCase):
    def test_lazy_metadata_wait_and_multiple_paused_magnets(self):
        self.torrent('active', state='metaDL', files=[])
        self.torrent('forced', state='forcedMetaDL', files=[], has_metadata=False)
        self.torrent('full', state='pausedDL')
        self.assertTrue(self.protect()[1])
        calls = [call('QbOptimizerPlus', key) for key in ('replacement_pending', 'partfile_pending')]
        self.assertEqual(self.database.get_data.call_args_list, calls)
        self.database.get_data.reset_mock()
        self.paused()
        other = self.paused('second', 'pausedDL')
        other.size = other.total_size = other.completed = other.downloaded = 0.0
        other.added_on = float(other.added_on)
        result = self.plugin.clean(dry_run=True)
        self.assertTrue(result['complete'])
        self.assertEqual(result['scan_stats']['metadata_backoff'], 2)
        self.assertEqual(result['scan_stats']['torrents_scanned'], 5)
        self.assertEqual(self.database.get_data.call_args_list, calls + [call('QbOptimizerPlus', 'metadata_wait')])

    def test_paused_optional_fields_and_directory_name_protection(self):
        torrent = self.paused()
        del torrent.total_size, torrent.has_metadata
        torrent.content_path = str(self.root)
        protected, complete = self.protect()
        self.assertTrue(complete)
        self.assertTrue({'Magnet', 'Magnet.!qB'} <= protected)
        self.create('Magnet/left.nfo')
        self.assertEqual(self.plugin.clean()['quarantined'], 0)

    def test_active_metadata_strict_zero_and_has_metadata_identity(self):
        for state in ('metaDL', 'forcedMetaDL'):
            torrent = self.torrent(state=state, files=[], size=1000)
            self.assertTrue(self.protect()[1])
            for attr, value in (('downloaded', False), ('completed', '0'), ('completed', 1),
                                ('has_metadata', 0), ('has_metadata', True), ('has_metadata', None)):
                with self.subTest(state=state, attr=attr, value=value):
                    with patch.object(torrent, attr, value, create=True):
                        self.assertFalse(self.protect()[1])

    def test_forced_metadata_without_pending_access_and_known_size(self):
        torrent = self.torrent(state='forcedMetaDL', files=[], size=1000)
        self.assertTrue(self.protect()[1])
        with patch.dict(sys.modules, {'app.db.plugindata_oper': None}):
            self.assertFalse(self.protect()[1])
            torrent.has_metadata = False
            self.assertTrue(self.protect()[1])
            del torrent.has_metadata
            torrent.size = 0
            self.assertTrue(self.protect()[1])

    def test_paused_numeric_and_payload_rejections(self):
        torrent = self.paused()
        invalid = (False, True, '0', float('nan'), float('inf'), -float('inf'))
        cases = {
            'size': (*invalid, None, -1, 1), 'total_size': (*invalid, -2, 1),
            'downloaded': (*invalid, None, -1, 1), 'completed': (*invalid, None, -1, 1),
            'added_on': (*invalid, None, 0, -1), 'has_metadata': (True, 0, 0.0, 'False'),
            'content_path': (str(self.root / 'Pack'),), 'partfile_pending': (True,),
            'replacement_pending': (True,), 'state': ('checkingDL', 'downloading', None),
        }
        for attr, values in cases.items():
            for value in values:
                with self.subTest(attr=attr, value=value), patch.object(torrent, attr, value, create=True):
                    self.assertFalse(self.protect()[1])

    def test_metadata_wait_rejects_bad_shape_wrong_scope_and_db_error(self):
        torrent = self.paused()
        entry = self.tables['metadata_wait']['qb']['mag']
        for value in (None, [], 'bad', {}, {'QB': {'mag': entry}}, {'qb': []}, {'qb': {'MAG': entry}},
                      {'qb': {'mag': 1}}, RuntimeError('db')):
            with self.subTest(value=value):
                self.tables['metadata_wait'] = value
                self.assertFalse(self.protect()[1])
        with patch.dict(sys.modules, {'app.db.plugindata_oper': None}):
            self.assertFalse(self.protect()[1])
            torrent.state = 'metaDL'
            self.assertTrue(self.protect()[1])

    def test_metadata_wait_exact_paused_and_finite_identity(self):
        torrent = self.paused()
        torrent.added_on = 1
        table = self.tables['metadata_wait']['qb']
        for value in (True, '1', None, float('nan'), float('inf'), 1.1, 2):
            with self.subTest(added_on=value):
                table['mag'] = dict(paused=True, added_on=value)
                self.assertFalse(self.protect()[1])
        for value in (False, 1, 'true', None):
            with self.subTest(paused=value):
                table['mag'] = dict(paused=value, added_on=1)
                self.assertFalse(self.protect()[1])
        table['mag'] = dict(paused=True, added_on=1.0)
        self.assertTrue(self.protect()[1])
        torrent.added_on = True
        self.assertFalse(self.protect()[1])

    def test_transmission_never_uses_empty_exception(self):
        self.helper.get_services.return_value['qb'].type = 'transmission'
        self.paused()
        self.downloader.get_files.return_value = []
        self.assertFalse(self.protect()[1])

    def test_pending_old_new_hash_exact_downloader_and_path_union(self):
        self.paused()
        entry = dict(new_hash='mag', old_tops=['Old'], tops=['New.!qB'], save_path=str(self.root / 'TV' / 'Season'))
        self.tables['replacement_pending'] = {'QB': {'old': entry}}
        protected, complete = self.protect()
        self.assertTrue(complete)
        self.assertNotIn('New', protected)
        self.tables['replacement_pending'] = {'qb': {'old': entry}}
        protected, complete = self.protect()
        self.assertFalse(complete)
        self.assertTrue({'New', 'Old', 'TV', 'New.!qB'} <= protected)
        self.torrents.clear()
        self.torrent('old', files=[], state='forcedMetaDL')
        self.assertFalse(self.protect()[1])
        self.tables = {'partfile_pending': {'qb': {'old': {'tops': ['Reserved']}}}}
        self.assertFalse(self.protect()[1])
        self.assertIn('Reserved', self.protect()[0])

    def test_optimizer_flat_records_and_old_save_path(self):
        self.tables['replacement_pending'] = {'a': dict(downloader='qb', new_hash=None, old_tops=['First'],
                                                        old_save_path=str(self.root / 'OldSave'))}
        self.tables['partfile_pending'] = {'b': dict(downloader='qb', tops=['Second'], save_path=str(self.root)),
                                           'c': dict(downloader='other', tops=['Elsewhere'])}
        protected, complete = self.protect()
        self.assertTrue(complete)
        self.assertTrue({'First', 'Second', 'OldSave'} <= protected)
        self.assertNotIn('Elsewhere', protected)
        self.torrent('b', state='metaDL', files=[])
        self.assertFalse(self.protect()[1])

    def test_pending_db_and_malformed_tables_block_isolation(self):
        path = self.create()
        for key in ('replacement_pending', 'partfile_pending'):
            for table in (RuntimeError('database failed'), [], False, {'qb': None}, {'qb': []},
                          {'qb': {'hash': 1}}, {'qb': {'': {}}}, {'qb': {'hash': {'new_hash': []}}}):
                with self.subTest(key=key, table=table):
                    self.tables = {key: table}
                    result = self.plugin.clean()
                    self.assertFalse(result['complete'])
                    self.assertTrue(path.exists())
                    self.assertEqual(result['quarantined'], 0)

    def test_pending_path_validation_including_symlink_escape(self):
        (self.root / 'link').symlink_to(self.root.parent, target_is_directory=True)
        for key in ('tops', 'old_tops'):
            for tops in (None, 'Name', [], [None], [''], ['..'], ['.'], ['a/b'], ['a\\b'], ['link']):
                with self.subTest(key=key, tops=tops):
                    self.tables['partfile_pending'] = {'qb': {'x': {key: tops}}}
                    self.assertFalse(self.protect()[1])
        for path in (None, [], '', '..', 'relative', str(self.root.parent), str(self.root / 'link' / 'outside'),
                     str(self.root / 'a/../b')):
            with self.subTest(path=path):
                self.tables['replacement_pending'] = {'qb': {'x': {'save_path': path}}}
                self.assertFalse(self.protect()[1])

    def test_pending_cached_across_downloaders_and_scoped(self):
        self.paused()
        second = Mock()
        second.is_inactive.return_value = False
        second.get_torrents.return_value = ([], False)
        second.qbc.app_preferences.return_value = {}
        self.helper.get_services.return_value['second'] = Obj(type='qbittorrent', instance=second)
        self.tables['partfile_pending'] = {'second': {'mag': {'tops': ['Other']}}}
        protected, complete = self.protect()
        self.assertTrue(complete)
        self.assertIn('Other', protected)
        self.assertEqual(self.database.get_data.call_count, 3)


class SnapshotRaceTests(SnapshotCase):
    def test_404_exact_exception_or_numeric_status_only(self):
        for attr in ('status_code', 'http_status_code'):
            exc = RuntimeError()
            setattr(exc, attr, 404)
            self.assertTrue(self.plugin._is_not_found_error(exc))
            setattr(exc, attr, '404')
            self.assertFalse(self.plugin._is_not_found_error(exc))
        self.torrent()
        self.qbc.torrents_files.side_effect = RuntimeError('404 not found')
        self.assertFalse(self.protect()[1])
        self.qbc.torrents_info.assert_not_called()

    def test_userlist_confirmed_gone_keeps_old_paths_and_scans_new(self):
        gone = self.vanish()
        gone.content_path = str(self.root / 'Prior/video.mkv')
        stable = self.torrent('unchanged')
        new = self.torrent('new', files=[self.file('Pack/video.mkv')])
        self.qbc.torrents_info.side_effect = [UserList()]
        self.snapshots(UserList([stable, gone]), UserList([stable, new]))
        self.create()
        result = self.plugin.clean(dry_run=True)
        self.assertTrue(result['complete'])
        self.assertEqual(result['would_remove'], 0)
        self.assertEqual(result['scan_stats'], dict(torrents_scanned=3, metadata_backoff=0, vanished=1,
                                                    added_scanned=1, changed_rescanned=0))
        self.qbc.torrents_info.assert_called_once_with(torrent_hashes='gone')
        self.assertEqual(self.qbc.torrents_files.call_count, 3)
        self.qbc.torrents_info.side_effect = [[]]
        self.snapshots([gone], [])
        protected, complete = self.protect()
        self.assertTrue(complete)
        self.assertTrue({'OldName', 'Prior'} <= protected)

    def test_404_still_present_invalid_results_or_exception(self):
        gone = self.vanish()
        for response in ([gone], UserList([gone]), {}, None, (), '', b'', Mock(), MagicMock(spec=list), TimeoutError()):
            with self.subTest(response=response):
                self.snapshots([gone])
                self.qbc.torrents_info.side_effect = [response]
                self.assertFalse(self.protect()[1])

    def test_vanished_check_limit_is_five_per_downloader(self):
        gone = [self.vanish(str(i)) for i in range(6)]
        self.snapshots(gone[:5], [])
        self.assertTrue(self.protect()[1])
        self.qbc.torrents_info.reset_mock()
        self.snapshots(gone, [])
        self.assertFalse(self.protect()[1])
        self.assertEqual(self.qbc.torrents_info.call_count, 5)

    def test_404_hash_reappearing_is_not_a_new_torrent(self):
        gone = self.vanish()
        self.snapshots([gone], [gone])
        self.assertFalse(self.protect()[1])
        self.assertEqual(self.qbc.torrents_files.call_count, 1)

    def test_invalid_initial_and_tail_lists_or_errors(self):
        gone = self.vanish()
        for response in ((None, False), ([], True), ('', False), ({}, False), (Mock(), False),
                         ((), False), TimeoutError()):
            with self.subTest(response=response):
                self.downloader.get_torrents.side_effect = [response]
                self.assertFalse(self.protect()[1])
                self.downloader.get_torrents.side_effect = [([gone], False), response]
                self.assertFalse(self.protect()[1])

    def test_large_initial_list_cannot_disappear_silently(self):
        initial = [self.vanish()] + [self.torrent(str(i)) for i in range(9)]
        self.snapshots(initial, [])
        self.assertFalse(self.protect()[1])

    def test_tail_404_or_file_error_never_retries(self):
        gone = self.vanish()
        new = self.torrent('new')
        for error in (NotFound404Error(), TimeoutError()):
            with self.subTest(error=error):
                self.qbc.torrents_info.reset_mock()
                self.qbc.torrents_files.side_effect = [NotFound404Error(), error]
                self.snapshots([gone], [new])
                self.assertFalse(self.protect()[1])
                self.qbc.torrents_info.assert_called_once_with(torrent_hashes='gone')
        self.assertEqual(self.downloader.get_torrents.call_count, 4)

    def test_changed_paths_name_metadata_and_state_rescan_union(self):
        gone = self.vanish()
        original = self.torrent('same', 'Before')
        for field, value in (('save_path', str(self.root / 'Saved')), ('content_path', str(self.root / 'Content')),
                             ('download_path', str(self.root / 'Downloading')), ('temp_path', str(self.root / 'Temp')),
                             ('name', 'After'), ('has_metadata', True), ('state', 'pausedDL')):
            with self.subTest(field=field):
                latest = copy(original)
                setattr(latest, field, value)
                self.snapshots([gone, original], [latest])
                self.qbc.torrents_files.side_effect = [NotFound404Error(), [self.file('First/a')], [self.file('Last/b')]]
                protected, complete = self.protect()
                self.assertTrue(complete)
                self.assertTrue({'Before', 'First'} <= protected)
                self.assertIn('Last' if field != 'save_path' else 'Saved', protected)
                if field.endswith('_path') or field == 'name':
                    self.assertIn(value.split('/')[-1], protected)

    def test_same_hash_readded_is_incomplete(self):
        gone = self.vanish()
        original = self.torrent('same')
        latest = copy(original)
        latest.added_on += 1
        self.snapshots([gone, original], [latest])
        self.assertFalse(self.protect()[1])

    def test_new_empty_torrent_requires_metadata_evidence_during_tail(self):
        gone = self.vanish()
        new = self.paused()
        self.snapshots([gone], [new])
        protected, complete = self.protect()
        self.assertTrue(complete)
        self.assertIn('Magnet', protected)
        self.tables.clear()
        self.snapshots([gone], [new])
        self.assertFalse(self.protect()[1])

    def test_quarantine_without_404_still_finds_new_ownership(self):
        path = self.create()
        new = self.torrent('new', files=[self.file('Pack/movie')])
        self.snapshots([], [], [new])
        result = self.plugin.clean()
        self.assertTrue(result['complete'])
        self.assertEqual(result['scan_stats']['added_scanned'], 1)
        self.assertEqual(result['quarantined'], 0)
        self.assertTrue(path.exists())
        self.assertEqual(self.downloader.get_torrents.call_count, 3)

    def test_purge_without_404_rechecks_changed_ownership(self):
        self.create()
        target = self.isolate()
        self.clock.sleep(86400)
        original = self.torrent('same', 'Unrelated')
        latest = copy(original)
        latest.temp_path = str(self.root / 'Pack')
        self.snapshots([original], [original], [latest], [latest])
        result = self.plugin.clean()
        self.assertTrue(result['complete'])
        self.assertEqual(result['scan_stats']['changed_rescanned'], 1)
        self.assertEqual(result['purged'], 0)
        self.assertTrue(target.exists())

    def test_final_check_failure_propagates_to_clean_and_context_resets(self):
        path = self.create()
        self.snapshots([], [], None)
        result = self.plugin.clean()
        self.assertFalse(result['complete'])
        self.assertTrue(path.exists())
        self.assertIn('stage=quarantine', self.log.warning.call_args.args[0])
        self.snapshots([])
        self.assertTrue(self.protect()[1])

    def test_new_lease_uses_current_time_and_preserves_original_lease(self):
        self.lease('past', 'Earlier')
        gone = self.vanish()
        self.snapshots([gone], [])

        def confirm(**kwargs):
            self.clock.sleep(901)
            self.lease('fresh', 'Latest')
            return []

        self.qbc.torrents_info.side_effect = confirm
        protected, complete = self.protect()
        self.assertTrue(complete)
        self.assertTrue({'Earlier', 'Latest'} <= protected)

    def test_broken_lease_during_scan_forces_incomplete(self):
        gone = self.vanish()
        self.snapshots([gone], [])

        def confirm(**kwargs):
            self.lease('fresh', '../bad')
            return []

        self.qbc.torrents_info.side_effect = confirm
        self.assertFalse(self.protect()[1])

    def test_lease_protects_empty_directory_when_downloader_config_fails(self):
        self.plugin._clean_empty = True
        self.lease('pending', 'Reserved')
        directory = self.root / 'Reserved'
        directory.mkdir()
        os.utime(directory, (self.clock.time() - 7200,) * 2)
        self.helper.get_services.side_effect = RuntimeError('offline')
        result = self.plugin.clean()
        self.assertFalse(result['complete'])
        self.assertTrue(directory.is_dir())
        self.assertEqual(result['empty_removed'], 0)

    def test_already_exempt_hash_enters_pending_even_if_missing_at_tail(self):
        gone = self.vanish()
        paused = self.paused()
        for source in ('replacement_pending', 'partfile_pending', 'lease'):
            with self.subTest(source=source):
                self.tables.pop('replacement_pending', None)
                self.tables.pop('partfile_pending', None)
                self.snapshots([paused, gone], [])

                def confirm(**kwargs):
                    if source == 'lease':
                        self.lease('old', new_hash='mag')
                    elif source == 'replacement_pending':
                        self.tables[source] = {'qb': {'old': {'new_hash': 'mag'}}}
                    else:
                        self.tables[source] = {'qb': {'mag': {'tops': ['Folder']}}}
                    return []

                self.qbc.torrents_info.side_effect = confirm
                self.assertFalse(self.protect()[1])
        self.assertEqual(self.database.get_data.call_args_list.count(call('QbOptimizerPlus', 'metadata_wait')), 3)

    def test_unchanged_metadata_exception_still_checks_new_pending_flag(self):
        gone = self.vanish()
        original = self.torrent('active', files=[], state='metaDL')
        latest = copy(original)
        latest.partfile_pending = True
        self.snapshots([original, gone], [latest])
        self.assertFalse(self.protect()[1])

    def test_refresh_failure_and_pending_read_count(self):
        gone = self.vanish()
        self.snapshots([gone], [])
        self.database.get_data.side_effect = [None, None, RuntimeError('db'), None]
        self.assertFalse(self.protect()[1])
        self.assertEqual(self.database.get_data.call_args_list, [call('QbOptimizerPlus', 'replacement_pending'),
                                                               call('QbOptimizerPlus', 'partfile_pending')] * 2)


class FinalSafetyTests(SnapshotCase):
    def subtitle(self):
        path = 'Pack/sub.srt'
        self.create(path)
        row = self.row(path, size=4)
        self.rows = [row]
        self.plugin._spool_receipts_file = str(self.receipts)
        self.write_receipts(self.receipt(row))
        return row

    def test_receipt_requires_explicit_boolean_complete(self):
        row = self.subtitle()
        data = json.loads(self.receipts.read_text())
        del data['complete']
        self.receipts.write_text(json.dumps(data))
        self.assertFalse(self.plugin._subtitle_confirmed(row.src, 4))
        self.write_receipts(self.receipt(row), complete=1)
        self.assertFalse(self.plugin._subtitle_confirmed(row.src, 4))
        self.write_receipts(self.receipt(row))
        self.assertTrue(self.plugin._subtitle_confirmed(row.src, 4))

    def test_receipt_expires_during_final_snapshot(self):
        row = self.subtitle()
        target = self.isolate()
        self.clock.sleep(86400)
        self.write_receipts(self.receipt(row))
        self.downloader.get_torrents.reset_mock()

        def get_torrents():
            if self.downloader.get_torrents.call_count == 3:
                self.clock.sleep(91)
            return [], False

        self.downloader.get_torrents.side_effect = get_torrents
        self.assertEqual(self.plugin.clean()['purged'], 0)
        self.assertTrue((target / 'sub.srt').exists())

    def test_receipt_becomes_running_or_waiting_during_final_snapshot(self):
        row = self.subtitle()
        target = self.isolate()
        self.clock.sleep(86400)
        for status in ('RUNNING', 'WAITING'):
            with self.subTest(status=status):
                self.write_receipts(self.receipt(row))
                self.downloader.get_torrents.reset_mock()

                def get_torrents():
                    if self.downloader.get_torrents.call_count == 3:
                        self.write_receipts(self.receipt(row), self.receipt(row, task_status=status))
                    return [], False

                self.downloader.get_torrents.side_effect = get_torrents
                self.assertEqual(self.plugin.clean()['purged'], 0)
                self.assertTrue(target.exists())

    def test_quarantine_rejects_open_handle_before_manifest(self):
        path = self.create()
        self.plugin._open_handles.return_value = True
        self.assertEqual(self.plugin.clean()['quarantined'], 0)
        self.assertTrue(path.exists())
        self.plugin._open_handles.assert_called_once()
        self.assertEqual(self.plugin._open_handles.call_args.args[0], path.parent)
        self.assertFalse(list(self.quarantine.glob('*.manifest.json')))

    def test_preview_purge_details_use_original_path_bytes_and_kind(self):
        path = self.create()
        self.create('Pack/second.txt', content=b'hello')
        target = self.isolate()
        self.clock.sleep(86400)
        result = self.plugin.clean(dry_run=True)
        self.assertTrue(result['complete'])
        self.assertEqual(result['would_purge'], 1)
        self.assertEqual(result['would_purge_items'], [dict(path=str(path.parent), bytes=9, kind='residue', files=2)])
        self.assertTrue(target.exists())
        result = self.plugin.clean()
        self.assertEqual(result['would_purge_items'], [])
        self.assertEqual(result['purged'], 1)

    def test_degraded_log_is_bounded_and_redacted(self):
        for index in range(9):
            self.torrent(f'sensitive-hash-{index}', 'secret-title')
        self.qbc.torrents_files.side_effect = RuntimeError('https://example.test/?secret-token=value')
        self.tables['partfile_pending'] = RuntimeError('raw-password')
        result = self.plugin.clean(dry_run=True)
        self.assertFalse(result['complete'])
        self.log.warning.assert_called_once()
        message = self.log.warning.call_args.args[0]
        self.assertIn('stage=scan', message)
        self.assertIn('partfile_pending', message)
        self.assertLessEqual(len(message.split('原因=')[1].split('，')), 5)
        for text in ('secret-title', 'sensitive-hash', 'secret-token', 'raw-password', str(self.root)):
            self.assertNotIn(text, message)
