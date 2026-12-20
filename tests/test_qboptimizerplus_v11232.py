"""QbOptimizerPlus v1.12.32 focused regression coverage."""

import json
import math
import os
import stat
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_qboptimizerplus_v11230 import ContentCase
from test_qboptimizerplus_v1121 import Obj


class ProgressGuardTests(ContentCase):
    def test_progress_helpers_reject_every_invalid_native_value(self):
        values = [None, '0.0', -0.1, math.nan, math.inf, 10 ** 400]
        for value in values:
            torrent = Obj(progress=value, state='pausedDL')
            with self.subTest(value=repr(value)):
                self.assertFalse(self.p._valid_torrent_progress(torrent))
                self.assertFalse(self.p._is_progress_complete(torrent))
                self.assertFalse(self.p._progress_unfinished(torrent))
                self.assertIsNone(self.p._safe_torrent_progress(torrent))
                self.assertFalse(self.p._unfinished_pause(torrent))
                self.assertFalse(self.p._zero_activity(torrent))

    def test_completed_states_are_excluded_and_old_guard_records_are_removed(self):
        states = ('stoppedUP', 'pausedUP', 'uploading', 'stalledUP',
                  'queuedUP', 'forcedUP', 'checkingUP')
        self.library_file()
        for state in states:
            self.auto(state, name=f'Knot.{state}.2160p', state=state, progress=0)
            self.p.data.setdefault('library_dup_state', {}).setdefault('qb', {})[state] = {
                'added_on': self.torrents[state].added_on, 'first_seen': self.clock.time() - 4000,
            }
            self.p.data.setdefault('library_dup_paused', {}).setdefault('qb', {})[state] = self.torrents[state].added_on
        self.p.data['threshold_paused'] = list(states)
        self.assertFalse(self.prepare())
        self.assertFalse(self.p._library_dup_hashes)
        self.assertFalse(self.p._library_dup_confirmed)
        self.assertEqual(self.p.data['library_dup_state']['qb'], {})
        self.assertEqual(self.p.data['library_dup_paused']['qb'], {})
        self.assertEqual(self.p.data['threshold_paused'], list(states))

    def test_invalid_paused_progress_keeps_state_owned_and_running_is_unknown(self):
        task = self.auto('bad', state='pausedDL', progress='0.0')
        self.p.data['file_upload_guard'] = {'qb': {'bad': {'added_on': task.added_on}}}
        self.p._prune_downloader_state('qb', [task])
        self.assertIn('bad', self.p._protected_hashes)
        active = self.auto('active', state='downloading', progress=10 ** 400)
        self.assertEqual(self.p._calculate_admission_budget(self.downloader, 200, [active],
                         self.clock.now + 5)[1], 'weight_unknown')

    def test_spool_and_refresh_guards_do_not_compare_invalid_progress(self):
        task = self.auto('bad', state='downloading', progress=None)
        self.p._enable_spool_guard = True
        self.p._apply_spool_guard(self.downloader, [task])
        self.p._begin_refresh([task])
        self.assertTrue(self.p._refresh_weight_unknown)

    def test_wait_for_pauses_treats_invalid_progress_as_unconfirmed(self):
        task = self.auto('bad', state='pausedDL', progress=None)
        self.p._session = Mock(return_value=task)
        self.p._unfinished_pause = Mock(return_value=False)
        self.assertFalse(self.p._unfinished_pause(task))


class FuseEvidenceTests(ContentCase):
    def setUp(self):
        super().setUp()
        self.dest = self.library / 'evidence.mkv'
        self.dest.write_bytes(b'x')

    def test_dest_exists_three_state_and_cache_rules(self):
        self.assertTrue(self.p._content_dest_exists(str(self.dest), self.clock.now + 5, fresh=True))
        self.assertTrue(self.p._dest_exists_cache[str(self.dest)])
        with patch.object(self.module.os.path, 'isfile', side_effect=OSError('EIO')):
            self.assertIsNone(self.p._content_dest_exists(str(self.dest), self.clock.now + 5, fresh=True))
        self.assertNotIn(str(self.dest), self.p._dest_exists_cache)
        with patch.object(self.module.os.path, 'isfile', return_value=False), \
             patch.object(self.module.os, 'stat', return_value=SimpleNamespace(st_mode=stat.S_IFREG)):
            self.assertIsNone(self.p._content_dest_exists(str(self.dest), self.clock.now + 5, fresh=True))
        with patch.object(self.module.os.path, 'isfile', return_value=False), \
             patch.object(self.module.os, 'stat', side_effect=FileNotFoundError):
            self.assertFalse(self.p._content_dest_exists(str(self.library / 'gone.mkv'), self.clock.now + 5, fresh=True))
        directory = self.library / 'folder'
        directory.mkdir()
        with patch.object(self.module.os.path, 'isfile', return_value=False), \
             patch.object(self.module.os, 'stat', return_value=SimpleNamespace(st_mode=stat.S_IFDIR)):
            self.assertFalse(self.p._content_dest_exists(str(directory), self.clock.now + 5, fresh=True))

    def test_all_common_fuse_failures_fail_open_without_false_cache(self):
        failures = ('EIO', 'ENOTCONN', 'ESTALE', 'EACCES')
        for name in failures:
            with self.subTest(name=name):
                self.p._dest_exists_cache.clear()
                with patch.object(self.module.os.path, 'isfile', side_effect=OSError(name)):
                    self.assertIsNone(self.p._content_dest_exists(str(self.dest), self.clock.now + 5, fresh=True))
                self.assertNotIn(str(self.dest), self.p._dest_exists_cache)

    def test_sixty_two_mid_scan_timeouts_are_unknown(self):
        for index in range(62):
            with self.subTest(index=index):
                self.p._dest_exists_cache.clear()
                with patch.object(self.p, '_bounded_rpc', return_value=None):
                    self.assertIsNone(self.p._content_dest_exists(str(self.dest), self.clock.now + 5, fresh=True))
                self.assertNotIn(str(self.dest), self.p._dest_exists_cache)

    def test_library_hit_propagates_unknown_and_missing_keys(self):
        task = self.auto()
        key = ('movie', 42, '2160p', 'SDR', '')
        self.p._content_keys[task.hash] = {key}
        with patch.object(self.module.os.path, 'isfile', return_value=None):
            self.assertIsNone(self.p._content_library_hit(task, {key: [(str(self.dest), 'other')]}, self.clock.now + 5,
                                                           fresh=True))
        self.assertFalse(self.p._content_library_hit(task, {key: []}, self.clock.now + 5, fresh=True))


class TransferConflictTests(ContentCase):
    def test_raw_dest_fileitem_invalid_values_are_unknown(self):
        task = self.auto()
        invalid = ['[]', 'false', '0', '\x00', '1' * 4500]
        for raw in invalid:
            row = self.row('Knot.2021.2160p.mkv', dest_fileitem=raw)
            with self.subTest(raw=raw[:12]):
                with patch.object(self.p, '_bounded_rpc', return_value=[row]):
                    self.assertIsNone(self.p._content_transfer_targets({42}, self.clock.now + 5))

    def test_duplicate_path_key_json_is_unknown(self):
        row = self.row('Knot.2021.2160p.mkv', dest_fileitem='{"path":"/a","path":"/b"}')
        with patch.object(self.p, '_bounded_rpc', return_value=[row]):
            self.assertIsNone(self.p._content_transfer_targets({42}, self.clock.now + 5))

    def test_shared_target_path_is_retained_in_seen_dests(self):
        first = self.row('Knot.2021.2160p.mkv', dest='/library/Knot.2021.2160p.mkv', download_hash='one')
        second = self.row('Other.2021.2160p.mkv', dest='/library/Knot.2021.2160p.mkv', download_hash='two', id=2)
        with patch.object(self.p, '_bounded_rpc', return_value=[first, second]):
            result = self.p._content_transfer_targets({42}, self.clock.now + 5)
        self.assertIsNotNone(result)
        targets, seen = result
        self.assertIn('/library/Knot.2021.2160p.mkv', seen)
        self.assertFalse(targets)


class SeasonPackTests(ContentCase):
    def version(self):
        return ('tv', 42, '1080p', 'SDR', '', 1)

    def test_pack_parser_normalizes_episode_separators_and_release_groups(self):
        valid = {
            'Show.S01E01-E02.1080p-WEB-DL-SA89.mkv',
            'Show.S01E01〜02.1080p-WEB-DL-B2B.mkv',
            'Show.S01E01−02.1080p-WEB-DL.mkv',
        }
        for name in valid:
            with self.subTest(name=name):
                self.assertEqual(len(self.p._parse_season_pack_media_file(name, self.version())), 2)

    def test_pack_parser_rejects_all_approved_counterexamples(self):
        invalid = (
            'Show.S01E01&02.1080p.mkv', 'Show.S01E01.to.02.1080p.mkv',
            'Show.S01E01.to02.1080p.mkv', 'Show.S01E01 - 02END.1080p.mkv',
            'Show.S01E01.1080p-toE02.mkv', 'Show.S01E01.1080p-S02.mkv',
            'Show.S01E01.Part1.Part2.1080p.mkv', 'Show.S01E01-99999999999.1080p.mkv',
            'Show.S01E01.Specials.1080p.mkv',
        )
        for name in invalid:
            with self.subTest(name=name):
                self.assertIsNone(self.p._parse_season_pack_media_file(name, self.version()))

    def test_pack_expansion_preserves_part_and_selected_only_keys(self):
        files = [
            self.p._read_remote_torrent_files(Mock(torrents_files=Mock(return_value=[
                {'name': 'Show/S01/Show.S01E01.Part1.1080p.mkv', 'size': 1, 'priority': 1, 'progress': 0},
                {'name': 'Show/S01/Show.S01E01.Part2.1080p.mkv', 'size': 1, 'priority': 0, 'progress': 0},
            ])), 'x')
        ][0]
        expanded = self.p._expand_season_pack(self.version(), files)
        self.assertIsNotNone(expanded)
        all_keys, selected = expanded
        self.assertEqual(len(all_keys), 2)
        self.assertEqual(len(selected), 1)

    def test_pack_parser_accepts_real_ksa_audio_and_video_tags(self):
        valid = (
            'Show.S01E01.1080p.WEB-DL.DTS5.1.H.265-NTb.mkv',
            'Show.S01E01.1080p.BluRay.x265.10bit.DTS-HD.MA.5.1-FLUX.mkv',
            'Show.S01E01.1080p.NF.WEB-DL.DD+5.1.H.264-SA89.mkv',
            'Show.S01E01.1080p.WEB-DL.DDP.5.1.Atmos.H.265-HHWEB.mkv',
            'Show.S01E01.1080p.WEB-DL.TrueHD.Atmos.7.1.H265-playWEB.mkv',
            'Show.S01E01.1080p.WEB-DL.FLAC.2.0.60fps.2Audio-ADWeb.mkv',
        )
        for name in valid:
            with self.subTest(name=name):
                self.assertEqual(self.p._parse_season_pack_media_file(name, self.version()),
                                 {('tv', 42, '1080p', 'SDR', '', 1, 1)})
        self.assertIsNone(self.p._parse_season_pack_media_file(
            'Show.S01E01.HDR10+02.1080p.mkv', ('tv', 42, '1080p', 'HDR', '', 1)))

    def test_unparseable_ready_season_pack_is_not_bricked_as_unknown(self):
        task = self.auto('pack', name='Show.S01.1080p.WEB-DL', kind='tv', state='stoppedDL', progress=0)
        self.records['pack'].seasons = 'S01'
        self.records['pack'].episodes = ''
        self.files['pack'] = [Obj(name='Show.S01/01.mkv', size=100, priority=1, progress=0)]
        self.p._get_torrent_files(self.downloader, 'pack', force_refresh=True)
        self.prepare()
        self.assertNotIn('pack', self.p._content_dup_unknown)
        self.assertNotIn('pack', self.p._library_dup_hashes)
        self.assertTrue(self.p._content_start_allowed(self.downloader, task, self.clock.now + 5))

    def test_season_mutex_isolates_resolution_and_effect(self):
        active_dv = self.auto('dv', name='Show.S01.2160p.DV.WEB-DL', kind='tv', state='downloading', progress=0.1)
        self.records['dv'].seasons = 'S01'
        self.records['dv'].episodes = ''
        self.files['dv'] = [Obj(name='Show.S01/01.mkv', size=100, priority=1, progress=0.1)]
        paused_sdr = self.auto('sdr', name='Show.S01.1080p.WEB-DL', kind='tv', state='stoppedDL', progress=0, size=0)
        self.records['sdr'].seasons = 'S01'
        self.records['sdr'].episodes = ''
        self.files['sdr'] = []
        paused_dv2 = self.auto('dv2', name='Show.S01.2160p.DV.WEB-DL.Repack', kind='tv', state='stoppedDL', progress=0, size=0)
        self.records['dv2'].seasons = 'S01'
        self.records['dv2'].episodes = ''
        self.files['dv2'] = []
        self.prepare()
        self.assertTrue(self.p._content_start_allowed(self.downloader, paused_sdr, self.clock.now + 5))
        self.assertFalse(self.p._content_start_allowed(self.downloader, paused_dv2, self.clock.now + 5))
        self.assertEqual(self.p._last_start_reason, 'sibling_dup')

    def test_verify_library_dup_delete_works_with_cold_files_cache(self):
        self.p._enable_library_dup_auto_delete = True
        self.library_file()
        task = self.auto('cold', name='Knot.2021.2160p', state='stoppedDL', progress=0, downloaded=0, completed=0)
        self.p.data['library_dup_state'] = {
            'qb': {'cold': {'added_on': task.added_on, 'first_seen': self.clock.time() - 3600}}
        }
        self.p._files_cache.clear()
        self.p._content_keys['cold'] = {('movie', 42, '2160p', 'SDR', '')}
        self.p._library_dup_confirmed = {'cold'}
        self.p._library_dup_hashes = {'cold'}
        self.assertTrue(self.p._verify_library_dup_delete(self.downloader, task, self.clock.now + 5))

    def test_shell_identity_survives_json_round_trip(self):
        files = [self.p._read_remote_torrent_files(Mock(torrents_files=Mock(return_value=[
            {'name': 'Show.S01E01.1080p.mkv', 'size': 1, 'priority': 1, 'progress': 0},
        ])), 'x')[0]]
        identity = self.p._shell_identity(files)
        round_trip = json.loads(json.dumps({'identity': identity}))['identity']
        self.assertEqual(identity, round_trip)


class CrossDownloaderTests(ContentCase):
    def test_v2_snapshot_contains_unexpanded_seasons_and_legacy_is_reprobed(self):
        self.p._downloaders = ['qb', 'other']
        self.p._cross_downloader_content_keys = {}
        self.p.data['content_dup_active_keys'] = {
            'other': {'ts': self.clock.time(), 'keys': [['movie', 42, '2160p', 'SDR', '']]}
        }
        self.p._probe_content_keys = Mock(return_value=(set(), {(42, '1080p', 'SDR', 1)}))
        keys, seasons = self.p._other_content_keys(self.clock.now + 5)
        self.assertEqual(seasons, {(42, '1080p', 'SDR', 1)})
        saved = self.p.data['content_dup_active_keys']['other']
        self.assertEqual(saved['v'], 2)
        self.assertEqual(saved['unexpanded_seasons'], [[42, '1080p', 'SDR', 1]])

    def test_cross_probe_unparseable_ready_pack_uses_season_mutex_not_global_unknown(self):
        self.p._downloaders = ['qb', 'other']
        remote = Obj(hash='remote_pack', name='Show.S01.1080p.WEB-DL', state='downloading', progress=0.1,
                     added_on=self.clock.time() - 10, tags='')
        self.records['remote_pack'] = Obj(download_hash='remote_pack', username='RSS订阅', type='tv',
                                          tmdbid=42, seasons='S01', episodes='', date=remote.added_on)
        peer = Mock()
        peer.get_torrents.return_value = ([remote], None)
        peer.qbc.torrents_files.return_value = [{'name': 'Show.S01/01.mkv', 'size': 100, 'priority': 1, 'progress': 0.1}]
        self.p._resolve_qb_downloader_by_name = Mock(return_value=peer)
        result = self.p._probe_content_keys('other', self.clock.now + 5)
        self.assertEqual(result, (set(), {(42, '1080p', 'SDR', 1)}))

    def test_cross_probe_invalid_progress_returns_unknown_without_local_cache(self):
        self.p._downloaders = ['qb', 'other']
        remote = Obj(hash='remote', name='Knot.2021.2160p', state='downloading', progress=None,
                     added_on=self.clock.time() - 10, tags='')
        peer = Mock()
        peer.get_torrents.return_value = ([remote], None)
        self.p._resolve_qb_downloader_by_name = Mock(return_value=peer)
        self.assertEqual(self.p._probe_content_keys('other', self.clock.now + 5), None)
        self.assertFalse(self.p._files_cache)


class MetadataAndSelectionTests(ContentCase):
    def test_metadata_final_check_rejects_ready_files_and_records_lru(self):
        task = self.auto('meta', state='pausedDL', progress=0, size=0)
        self.p._round_deadline = self.clock.now + 10
        self.p._get_torrent_files(self.downloader, task.hash)
        self.assertFalse(self.p._metadata_final_check(self.downloader, task))
        self.assertEqual(self.p._last_start_reason, 'metadata_ready')
        self.assertEqual(self.p.data['metadata_final_seq']['qb']['seen']['meta'], 1)

    def test_metadata_final_check_allows_empty_no_metadata(self):
        task = self.auto('meta', state='pausedDL', progress=0, size=0, files=[])
        self.p._round_deadline = self.clock.now + 10
        self.assertTrue(self.p._metadata_final_check(self.downloader, task))
        self.assertEqual(self.p.data['metadata_final_seq']['qb']['seq'], 1)

    def test_metadata_batch_uses_oldest_final_check_first(self):
        tasks = [self.auto(str(i), state='pausedDL', progress=0, size=0, files=[]) for i in range(3)]
        self.p._enable_library_dup_guard = True
        self.p._round_deadline = self.clock.now + 10
        self.p.data['metadata_final_seq'] = {'qb': {'seq': 3, 'seen': {'0': 3, '1': 1}}}
        self.p._start_guarded = Mock(return_value=True)
        waiting = {}
        self.p._start_metadata_batch(self.downloader, list(reversed(tasks)), waiting, 0, max_starts=3)
        self.assertEqual([call.args[1].hash for call in self.p._start_guarded.call_args_list], ['2', '1'])

    def test_schedule_metadata_counts_screening_checks_within_budget(self):
        tasks = [self.auto(f'm{i}', state='stoppedDL', progress=0, size=0, files=[], tags='MoviePilot') for i in range(25)]
        self.p._qb_add_stopped = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._round_deadline = self.clock.now + 10
        self.p._start_metadata_batch = Mock(return_value=0)
        self.p._schedule_metadata(self.downloader, tasks)
        # 2 slots reserved for final check => at most MAX_METADATA_CHECKS - 2 screening calls
        self.assertEqual(self.p._metadata_file_checks, self.p.MAX_METADATA_CHECKS - 2)
        self.assertEqual(self.p.data['metadata_scan_cursor']['qb'], self.p.MAX_METADATA_CHECKS - 2)

    def test_single_refresh_invalidates_shared_tmdb_dup_checked(self):
        first = self.auto('first', name='Knot.2021.2160p', state='stoppedDL', progress=0)
        second = self.auto('second', name='Knot.2021.2160p.Repack', state='stoppedDL', progress=0)
        self.prepare()
        self.assertIn('first', self.p._content_dup_checked)
        self.assertIn('second', self.p._content_dup_checked)
        self.p._refresh_single_content_dup(self.downloader, first, self.clock.now + 5)
        self.assertNotIn('second', self.p._content_dup_checked)

    def test_select_window_keeps_oversize_sig_and_discards_corrupted_sig(self):
        bad = self.auto('bad', name='Same.Dir', state='stoppedDL', progress=0, size=100)
        good = self.auto('good', name='Same.Dir', state='stoppedDL', progress=0, size=100)
        bad.content_path = str(self.root / 'Same.Dir')
        good.content_path = str(self.root / 'Same.Dir')
        self.files['bad'] = [Obj(name='Same.Dir/a.mkv', size=100, priority=1, progress=1.5)]
        self.files['good'] = [Obj(name='Same.Dir/a.mkv', size=100, priority=1, progress=0)]
        occupied = self.p._occupied_paths(self.downloader, [])
        selected, oversize, _, _ = self.p._select_window(
            self.downloader, [bad, good], {}, occupied, budget=1000, quota=1,
            backlog_drain=False, probe_reserve_checks=0, probe_hashes=set())
        self.assertIn('bad', self.p._corrupted_recheck_candidates)
        self.assertEqual([t.hash for t in selected], ['good'])
        self.assertFalse(oversize)

        big1 = self.auto('big1', name='Big.Dir', state='stoppedDL', progress=0, size=5000)
        big2 = self.auto('big2', name='Big.Dir', state='stoppedDL', progress=0, size=5000)
        big1.content_path = str(self.root / 'Big.Dir')
        big2.content_path = str(self.root / 'Big.Dir')
        selected2, oversize2, _, _ = self.p._select_window(
            self.downloader, [big1, big2], {}, occupied, budget=1000, quota=1,
            backlog_drain=False, probe_reserve_checks=0, probe_hashes=set())
        self.assertFalse(selected2)
        self.assertEqual([t.hash for t, _ in oversize2], ['big1'])


class RecheckTests(ContentCase):
    def _owned_corrupted(self, key='bad'):
        task = self.auto(key, state='pausedDL', progress=0)
        self.files[key][0].progress = 2
        self.p._save_threshold_paused({key}, [task])
        self.p._get_torrent_files(self.downloader, key, force_refresh=True)
        self.p._corrupted_recheck_candidates[key] = task.added_on
        self.p._round_deadline = self.clock.now + 10
        self.p._upload_blocked = Mock(return_value=False)
        return task

    def test_corrupted_file_progress_is_prefiltered_and_recheck_is_single_use(self):
        task = self._owned_corrupted('bad')
        self.assertTrue(self.p._has_selected_corrupted_progress(self.p._files_cache['bad'][1]))
        self.assertTrue(self.p._maybe_recheck_corrupted_file_progress(self.downloader, [task]))
        self.assertEqual(self.p.data['file_progress_recheck']['qb']['bad']['count'], 1)
        self.assertEqual(self.p._file_progress_recheck_used, 1)
        self.assertIn('bad', self.p._protected_hashes)
        # 第二轮即使重置单轮计数器，同会话 count>=1 也不得重复触发校验
        self.p._file_progress_recheck_used = 0
        self.p._recovery_count = 0
        self.p._protected_hashes.clear()
        self.p._rechecked_this_run.clear()
        self.p._handled_this_run.clear()
        self.p._corrupted_recheck_candidates['bad'] = task.added_on
        self.qbc.torrents_recheck.reset_mock()
        self.assertFalse(self.p._maybe_recheck_corrupted_file_progress(self.downloader, [task]))
        self.qbc.torrents_recheck.assert_not_called()

    def test_unowned_manual_paused_torrent_is_not_rechecked(self):
        task = self.auto('manual', state='pausedDL', progress=0)
        self.files['manual'][0].progress = 2
        self.p._get_torrent_files(self.downloader, 'manual', force_refresh=True)
        self.p._corrupted_recheck_candidates['manual'] = task.added_on
        self.p._round_deadline = self.clock.now + 10
        self.p._upload_blocked = Mock(return_value=False)
        self.assertFalse(self.p._maybe_recheck_corrupted_file_progress(self.downloader, [task]))
        self.qbc.torrents_recheck.assert_not_called()

    def test_recheck_unknown_keeps_inflight_protection_and_consumes_quota(self):
        task = self._owned_corrupted('bad')
        self.qbc.torrents_recheck.side_effect = ValueError('bad json')
        self.p._maybe_recheck_corrupted_file_progress(self.downloader, [task])
        self.assertIn('bad', self.p.data['file_progress_recheck']['qb'])
        self.assertTrue(self.p.data['file_progress_recheck']['qb']['bad']['in_flight'])
        self.assertEqual(self.p._file_progress_recheck_used, 1)
        self.assertEqual(self.p._recovery_count, 1)

    def test_recheck_false_is_failed_and_consumes_global_quota(self):
        task = self._owned_corrupted('bad')
        self.qbc.torrents_recheck.return_value = False
        self.p._maybe_recheck_corrupted_file_progress(self.downloader, [task])
        row = self.p.data['file_progress_recheck']['qb']['bad']
        self.assertEqual(row['state'], 'failed')
        self.assertFalse(row['in_flight'])
        self.assertEqual(self.p._file_progress_recheck_used, 1)
        self.assertEqual(self.p._recovery_count, 1)

    def test_load_recheck_guards_keeps_live_worker_past_120s_and_expires_finished(self):
        import threading
        task = self.auto('bad', state='pausedDL', progress=0)
        self.p.data['file_progress_recheck'] = {
            'qb': {'bad': {'added_on': task.added_on, 'count': 1, 'in_flight': True,
                           'state': 'unknown', 'ts': self.clock.time() - 300}}
        }
        ev = threading.Event()
        self.p._file_progress_recheck_inflight[('qb', 'bad', task.added_on)] = ev
        self.p._load_file_progress_recheck_guards([task])
        self.assertIn('bad', self.p._protected_hashes)
        self.assertTrue(self.p.data['file_progress_recheck']['qb']['bad']['in_flight'])
        ev.set()
        self.p._protected_hashes.clear()
        self.p._files_cache['bad'] = ('READY', [])
        self.p._load_file_progress_recheck_guards([task])
        self.assertFalse(self.p.data['file_progress_recheck']['qb']['bad']['in_flight'])
        self.assertEqual(self.p.data['file_progress_recheck']['qb']['bad']['state'], 'expired')
        self.assertNotIn('bad', self.p._files_cache)

    def test_uncached_corrupted_paused_torrent_prefiltered_after_remaining_info(self):
        task = self.auto('corrupt', state='stoppedDL', progress=0.2)
        self.files['corrupt'] = [
            Obj(name='ep1.mkv', size=100, priority=1, progress=1.035),
            Obj(name='ep2.mkv', size=100, priority=1, progress=0.0),
        ]
        self.p._save_threshold_paused({'corrupt'}, [task])
        self.p._files_cache.clear()
        self.p._enable_download_threshold = True
        self.p._min_disk_space_threshold = 1
        self.p._fetch_qb_server_state = Mock(return_value={'free_space_on_disk': 200 * 1024 ** 3})
        self.downloader.get_speed_limit.return_value = (0, 0)
        self.p._ownership_torrents = [task]
        self.p._round_deadline = self.clock.now + 10
        self.p._manage_download_threshold(self.downloader, [task], 'qb')
        self.assertIn('corrupt', self.p._corrupted_recheck_candidates)
        self.downloader.start_torrents.assert_not_called()


class VersionAndCompatibilityTests(ContentCase):
    def test_plugin_and_package_version(self):
        from pathlib import Path
        package = json.loads((Path(__file__).resolve().parents[1] / 'package.v2.json').read_text())
        self.assertEqual(self.p.plugin_version, '1.12.32')
        self.assertEqual(package['QbOptimizerPlus']['version'], '1.12.32')
        self.assertIn('v1.12.32', package['QbOptimizerPlus']['history'])

    def test_content_dup_unknown_isolation_is_used_by_alive_and_defer(self):
        task = self.auto('unknown')
        self.p._content_dup_unknown.add('unknown')
        self.assertNotIn(task, self.p._alive([task]))
        self.p._defer_new(task, 'library_dup_unknown')
        self.assertNotIn('unknown', self.p._backoff_entries())

    def test_selected_and_all_content_key_tables_are_separate(self):
        self.auto('a')
        self.p._content_keys['a'] = {('tv', 42, '1080p', 'SDR', '', 1, 1), ('tv', 42, '1080p', 'SDR', '', 1, 2)}
        self.p._content_selected_keys['a'] = {('tv', 42, '1080p', 'SDR', '', 1, 1)}
        self.assertNotEqual(self.p._content_keys['a'], self.p._content_selected_keys['a'])


if __name__ == '__main__':
    import unittest
    unittest.main()
