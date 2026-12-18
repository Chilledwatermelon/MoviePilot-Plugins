import hashlib
import math
import threading
import time
from copy import copy, deepcopy
from unittest.mock import Mock, patch

from test_qboptimizerplus_v1121 import GIB, MediaType, Meta, Obj, OptimizerCase
from test_qboptimizerplus_v1127 import SchedulingReplay


class EvidenceTests(OptimizerCase):
    def setUp(self):
        super().setUp()
        self.old = self.torrent(time_active=86400, availability=0, num_complete=0, num_seeds=0)
        self.plugin._ownership_torrents = [self.old]

    def evidence(self):
        self.assertFalse(self.replace(self.old, False)[0])
        return self.plugin._get_replacement_miss('old')

    def test_epoch_validation_and_fixed_authorization_window(self):
        p = self.plugin
        evidence = self.evidence()
        for value in (None, True, False, '1', 0, -1, math.inf, math.nan, 10 ** 400, self.clock.time() + 1):
            with self.subTest(value=value):
                self.assertFalse(p._verified_empty_search(self.old, dict(evidence, ts=value)))
                with patch.object(self.old, 'added_on', value):
                    self.assertFalse(p._verified_empty_search(self.old, dict(evidence, added_on=value)))
                    self.assertFalse(p._droppable_dead(self.old))
        self.assertFalse(p._verified_empty_search(self.old, dict(evidence, cleared=True)))
        self.assertFalse(p._verified_empty_search(self.old, dict(evidence, ts=self.old.added_on - 1)))
        self.clock.sleep(21600)
        self.assertTrue(p._verified_empty_search(self.old, evidence))
        self.assertFalse(p._verified_empty_search(self.old, dict(evidence, retry_after=self.clock.time() + 999),
                                                  max_age=p.REPLACEMENT_RETRY_SECONDS))
        self.assertFalse(p._delete_torrent(self.downloader, self.old, [], '', verified_drop=True))
        self.qbc.torrents_delete.assert_not_called()

    def test_raw_identity_checked_before_integer_conversion(self):
        p = self.plugin
        raw = self.files['old'][0]
        for field, values in [('priority', (None, True, -1, '1', 1.5, 1.0)),
                              ('size', (None, False, -1, '1000', 0.3, math.inf, math.nan))]:
            for value in values:
                with self.subTest(field=field, value=value), patch.object(raw, field, value):
                    known, files = p._files_ready_known(self.downloader, 'old', force_refresh=True)
                    self.assertFalse(known)
                    self.assertFalse(files[0].identity_known)
        raw.size = 1000.0
        self.assertTrue(p._files_ready_known(self.downloader, 'old', force_refresh=True)[0])

    def test_connected_counts_and_active_must_be_valid_and_monotonic(self):
        before = copy(self.old)
        p = self.plugin
        for field in ('connected_seeds', 'num_seeds', 'time_active'):
            for value in (None, True, -1, math.inf, math.nan, 10 ** 400, '0', 1):
                with patch.object(self.old, field, value, create=True):
                    self.assertFalse(p._drop_still_safe(before, self.old, strict_live=True))
        del self.old.num_seeds
        self.assertFalse(p._droppable_dead(self.old, strict_live=True))
        self.old.connected_seeds = 0
        self.assertTrue(p._droppable_dead(self.old, strict_live=True))
        self.assertTrue(p._drop_still_safe(before, self.old, strict_live=True))

    def test_production_queue_requires_explicit_connected_count_and_minimum(self):
        p = self.plugin
        p._enable_zero_seed_clean = True
        self.qbc.torrents_trackers.return_value = [dict(status=2, num_seeds=0)]
        del self.old.num_seeds
        p._clean_zero_seed_torrents(self.downloader, [self.old], 'qb')
        self.assertTrue(p._verified_empty_search(self.old))
        self.old.connected_seeds = 0
        self.old.time_active = 2100
        p._clean_zero_seed_torrents(self.downloader, [self.old], 'qb')
        self.qbc.torrents_delete.assert_not_called()
        self.old.time_active = 21600
        p._clean_zero_seed_torrents(self.downloader, [self.old], 'qb')
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='old')

    def test_tv_v2_fingerprint_legacy_throttle_and_selection_change(self):
        self.old.name = 'Knot.2021.S01.1080p'
        self.media.type = MediaType.TV
        self.files['old'] = [self.file('S01E01.mkv'), self.file('S01E02.mkv')]
        p = self.plugin
        evidence = self.evidence()
        self.assertEqual(evidence['evidence_version'], 2)
        self.assertEqual(evidence['media_id'], [MediaType.TV.value, '42', ''])
        self.assertEqual(evidence['episode_pairs'], [[1, 1], [1, 2]])
        self.assertEqual(evidence, p.data['replacement_miss']['old'])
        self.assertEqual(evidence, p.data['replacement_miss_scoped']['qb']['old'])
        self.assertEqual(evidence['file_identity'], p._shell_identity(p._files_cache['old'][1]))
        legacy = {k: v for k, v in evidence.items() if k not in
                  ('episode_pairs', 'file_identity', 'media_id', 'evidence_version')}
        p.data['replacement_miss_scoped']['qb']['old'] = legacy
        self.assertFalse(self.replace(self.old)[0])
        self.assertFalse(p._drop_prechecked(self.old, legacy))
        for updates in ({'episode_pairs': []}, {'episode_pairs': [[1, 2]]}, {'file_identity': 'changed'},
                        {'episode_pairs': [[True, 1], [1, 2]]},
                        {'media_id': [MediaType.TV.value, '9', '']}):
            p.data['replacement_miss_scoped']['qb']['old'] = dict(evidence, **updates)
            self.assertFalse(self.replace(self.old)[0])
        p.data['replacement_miss_scoped']['qb']['old'] = evidence
        self.files['old'][0].priority = 0
        self.assertFalse(self.replace(self.old)[0])
        self.qbc.torrents_delete.assert_not_called()
        self.search.process.assert_called_once()
        self.files['old'][0].priority = 1
        self.assertTrue(self.replace(self.old)[0])

    def test_movie_live_evidence_cannot_degrade_to_legacy(self):
        p = self.plugin
        evidence = self.evidence()
        for field in ('media_id', 'file_identity'):
            incomplete = dict(evidence)
            incomplete.pop(field)
            self.assertFalse(p._delete_torrent(self.downloader, self.old, [], '', verified_drop=True,
                                               drop_evidence=incomplete))
        self.media.tmdb_id += 1
        self.assertFalse(self.replace(self.old)[0])
        self.qbc.torrents_delete.assert_not_called()

    def test_history_changes_before_recognition_and_after_file_refresh(self):
        p = self.plugin
        self.downloads.get_by_hash.return_value = Obj(id=1, tmdbid=42)
        self.assertIs(p._original_identity(self.old), self.media)
        self.downloads.get_by_hash.assert_called_once_with('old')
        self.downloads.get_by_hash.return_value = Obj(id=2, tmdbid=43)
        self.assertIsNone(p._original_identity(self.old, refresh_history=True, strict_history=True))
        self.downloads.get_by_hash.side_effect = OSError
        self.assertIsNone(p._original_identity(self.old, refresh_history=True, strict_history=True))
        self.downloads.get_by_hash.side_effect = None
        self.downloads.get_by_hash.return_value = Obj(id=3, tmdbid=42)
        self.evidence()
        for final in (Obj(id=4, tmdbid=42), OSError()):
            self.downloads.get_by_hash.side_effect = [Obj(id=3, tmdbid=42), final]
            self.assertFalse(self.replace(self.old)[0])
        self.qbc.torrents_delete.assert_not_called()

    def test_meta_cache_and_timeout_on_final_file(self):
        self.media.type = MediaType.TV
        self.old.name = 'Knot.S01'
        self.files['old'] = [self.file('E01.mkv'), self.file('E02.mkv')]
        p = self.plugin
        p._cleanup_deadline = self.clock.time() + 1

        def parse(stem, *args):
            if stem == 'E02':
                self.clock.sleep(1)
            return Meta(stem, *args)

        with patch.object(self.module, 'MetaInfo', side_effect=parse):
            self.assertEqual(self.replace(self.old), (False, None))
        self.assertEqual(p._meta_cache, {'E01': (frozenset(), frozenset([1]))})
        self.assertNotIn('replacement_miss', p.data)
        self.search.process.assert_not_called()
        self.assertEqual(p._remaining_episodes(self.downloader, self.old)[1], {(1, 1), (1, 2)})
        self.assertTrue(all(isinstance(v, frozenset) for pair in p._meta_cache.values() for v in pair))
        p._reset_run_state()
        self.assertFalse(p._meta_cache)

    def test_final_snapshot_rejects_new_neighbor_changed_neighbor_and_duplicate(self):
        self.evidence()
        other = self.torrent('other', 'Another')
        for mode in ('added', 'changed', 'duplicate', 'bad_path', 'old_progress', 'old_tags'):
            full = []
            other.downloaded = 0
            self.old.progress = 0
            self.old.tags = ''

            def snapshots(torrent_hashes=None):
                rows = self.info(torrent_hashes)
                if torrent_hashes is None:
                    full.append(True)
                    if len(full) == 3:
                        if mode == 'added':
                            rows.append(Obj(hash='late', save_path=str(self.root)))
                        elif mode == 'changed':
                            other.downloaded += 1
                        elif mode == 'duplicate':
                            rows.append(copy(self.old))
                        elif mode == 'bad_path':
                            rows.append(Obj(hash='late', save_path=''))
                        elif mode == 'old_progress':
                            self.old.progress = .001
                        else:
                            self.old.tags = 'keep'
                return rows

            self.qbc.torrents_info.side_effect = snapshots
            with self.subTest(mode=mode):
                self.assertFalse(self.replace(self.old)[0])
                self.assertEqual(len(full), 3)
        self.qbc.torrents_delete.assert_not_called()

    def test_final_snapshot_rejects_symlink_neighbor_and_novel_symlink(self):
        real_dir = self.root / 'real_downloads'
        real_dir.mkdir()
        link_dir = self.root / 'link_downloads'
        link_dir.symlink_to(real_dir)
        novel_dir = self.root / 'novel_downloads'
        novel_dir.symlink_to(real_dir)
        self.old.save_path = str(link_dir)
        self.evidence()
        for late_path in (str(link_dir), str(novel_dir)):
            full = []

            def snapshots(torrent_hashes=None):
                rows = self.info(torrent_hashes)
                if torrent_hashes is None:
                    full.append(True)
                    if len(full) == 3:
                        rows.append(Obj(hash='late', save_path=late_path))
                return rows

            self.qbc.torrents_info.side_effect = snapshots
            with self.subTest(late_path=late_path):
                self.assertFalse(self.replace(self.old)[0])
                self.assertEqual(len(full), 3)
        self.qbc.torrents_delete.assert_not_called()

    def test_metadl_no_payload_neighbor_allows_delete_until_state_changes(self):
        self.evidence()
        magnet = self.torrent('mag', 'Magnet', state='metaDL', files=[], downloaded=0, completed=0)
        full = []

        def transition(torrent_hashes=None):
            rows = self.info(torrent_hashes)
            if torrent_hashes is None:
                full.append(True)
                if len(full) == 3:
                    magnet.state = 'downloading'
            return rows

        self.qbc.torrents_info.side_effect = transition
        self.assertFalse(self.replace(self.old)[0])
        self.qbc.torrents_delete.assert_not_called()
        magnet.state = 'metaDL'
        self.qbc.torrents_info.side_effect = self.info
        self.assertTrue(self.replace(self.old)[0])
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='old')

    def test_gone_neighbor_reappears_and_owns_payload(self):
        self.evidence()
        self.torrent('peer', files=self.files['old'])
        self.plugin._external_gone_hashes.add('peer')
        self.plugin._files_cache['peer'] = 'GONE', []
        self.assertTrue(self.replace(self.old)[0])
        self.assertNotIn('peer', self.plugin._external_gone_hashes)
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='old')

    def test_final_file_reread_and_expiry_prevent_removal(self):
        self.evidence()
        self.qbc.torrents_files.reset_mock()

        def files(torrent_hash):
            if self.qbc.torrents_files.call_count == 2:
                self.files['old'][0].size += 1
            return self.files[torrent_hash]

        self.qbc.torrents_files.side_effect = files
        self.assertFalse(self.replace(self.old)[0])
        self.files['old'][0].size -= 1
        self.qbc.torrents_files.side_effect = lambda torrent_hash: self.files[torrent_hash]
        full = []

        def snapshots(torrent_hashes=None):
            full.append(True)
            if len(full) == 3:
                self.clock.sleep(21600)
            return self.info(torrent_hashes)

        self.qbc.torrents_info.side_effect = snapshots
        self.assertFalse(self.replace(self.old)[0])
        self.qbc.torrents_delete.assert_not_called()

    def test_replacement_final_snapshot_checks_both_sessions_together(self):
        self.search.process.return_value = [self.candidate()]
        self.submit.return_value = 'new'
        self.replace(self.old)
        new = self.torrent('new', 'Knot.2021.2160p', added_on=self.clock.time())
        reads = []

        def sessions(torrent_hashes=None):
            reads.append(torrent_hashes)
            if reads.count(None) == 3:
                new.state = 'error'
            return self.info(torrent_hashes)

        self.qbc.torrents_info.side_effect = sessions
        self.reconcile()
        self.assertEqual(reads[-3:], [None, None, None])
        self.assertIn('old', self.plugin.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()


class SearchAndSubmissionTests(OptimizerCase):
    def setUp(self):
        super().setUp()
        self.old = self.torrent()
        self.plugin._ownership_torrents = [self.old]

    def test_five_timeouts_back_off_per_session_without_early_yield(self):
        self.search.process.side_effect = TimeoutError
        for count, delay in enumerate((900, 1800, 3600, 10800, 10800), 1):
            self.assertEqual(self.replace(self.old)[1]['reason'], 'SEARCH_TIMEOUT')
            miss = self.plugin._get_replacement_miss('old')
            self.assertEqual(miss['retry_after'] - miss['ts'], delay)
            self.assertEqual(miss['count'], count)
            self.assertFalse(miss['search_succeeded'])
            self.assertFalse(self.plugin._replacement_cooling_hashes([self.old], include_timeout=False))
            self.advance(delay - 1)
            self.assertEqual(self.replace(self.old), (False, None))
            self.assertEqual(self.search.process.call_count, count)
            self.advance(1)
        self.old.added_on += 1
        self.replace(self.old)
        self.assertEqual(self.plugin._get_replacement_miss('old')['count'], 1)
        self.qbc.torrents_delete.assert_not_called()

    def test_same_hash_two_downloaders_and_readded_session(self):
        p = self.plugin
        p._record_miss('old', 'SEARCH_TIMEOUT', added_on=self.old.added_on)
        p._current_downloader = 'second'
        self.assertFalse(p._get_replacement_miss('old'))
        self.assertFalse(p._replacement_cooling_hashes([self.old]))
        p._record_miss('old', 'SEARCH_ERROR', added_on=self.old.added_on)
        p._current_downloader = 'qb'
        self.assertEqual(p._get_replacement_miss('old')['reason'], 'SEARCH_TIMEOUT')
        self.assertTrue(p._clear_replacement_miss('old'))
        self.assertFalse(p._get_replacement_miss('old'))
        p._current_downloader = 'second'
        self.assertEqual(p._get_replacement_miss('old')['reason'], 'SEARCH_ERROR')
        self.old.added_on += 1
        self.assertFalse(p._replacement_cooling_hashes([self.old]))
        p._prune_downloader_state('second', [self.old])
        self.assertFalse(p._get_replacement_miss('old'))

    def test_failed_legacy_clear_keeps_tombstone(self):
        p = self.plugin
        self.replace(self.old, False)
        save = p.save_data
        with patch.object(p, 'save_data', side_effect=lambda key, value:
                          False if key == 'replacement_miss' else save(key, value)):
            self.assertFalse(p._clear_replacement_miss('old'))
        self.assertTrue(p.data['replacement_miss_scoped']['qb']['old']['cleared'])
        self.assertTrue(p.data['replacement_miss']['old'])
        self.assertFalse(p._get_replacement_miss('old'))
        self.assertFalse(p._verified_empty_search(self.old))
        self.assertTrue(p._clear_replacement_miss('old'))

    def test_timeout_legacy_malformed_and_clamped_retry(self):
        p = self.plugin
        now = self.clock.time()
        entry = dict(reason='SEARCH_TIMEOUT', ts=now, added_on=self.old.added_on,
                     downloader='qb', retry_after=now + 999999)
        p.data['replacement_miss'] = {'old': entry}
        for updates in (dict(ts=now + 1), dict(ts=10 ** 400), dict(ts=False), dict(added_on=None),
                        dict(added_on=1), dict(downloader=None), dict(downloader='two'), dict(ts=math.nan)):
            with patch.dict(entry, updates):
                self.assertFalse(p._replacement_cooling_hashes([self.old]))
        self.assertTrue(p._replacement_cooling_hashes([self.old]))
        self.clock.sleep(10800)
        self.assertFalse(p._replacement_cooling_hashes([self.old]))

    def test_main_page_error_after_zero_seed_cannot_authorize_deletion(self):
        self.search.search_by_title.side_effect = [[self.candidate(seeders=0)], OSError()]
        self.assertEqual(self.replace(self.old)[1]['reason'], 'SEARCH_ERROR')
        self.assertTrue(self.plugin._search_incomplete)
        self.assertFalse(self.plugin._get_replacement_miss('old')['search_succeeded'])
        self.qbc.torrents_delete.assert_not_called()

    def test_paginate_all_distinct_keywords_and_select_late_alias(self):
        self.plugin._ai_guess = Mock(return_value={'title': 'Alias', 'original_title': 'Foreign'})
        calls = []

        def page(title, page, sites):
            calls.append((title, page))
            self.assertIsNone(sites)
            if title == 'Foreign' and page == 1:
                return [self.candidate()]
            return [] if page else [self.candidate(seeders=0)]

        self.search.search_by_title.side_effect = page
        self.submit.return_value = 'new'
        self.assertEqual(self.replace(self.old), (False, None))
        self.assertEqual([p for _, p in calls], [0, 1, 0, 1, 0, 1, 2])
        self.assertEqual(calls[-1], ('Foreign', 2))
        self.submit.assert_called_once()

    def test_partial_alias_error_overrides_nonempty_rejection(self):
        self.plugin._ai_guess = Mock(return_value={'title': 'Alias', 'original_title': ' alias '})
        self.search.search_by_title.side_effect = [[], [self.candidate(size=900 * GIB)], RuntimeError()]
        self.assertEqual(self.replace(self.old)[1]['reason'], 'SEARCH_ERROR')
        self.assertEqual(self.search.search_by_title.call_count, 3)
        self.qbc.torrents_delete.assert_not_called()

    def test_busy_early_exit_still_processes_ready_drop(self):
        p = self.plugin
        self.old.time_active, self.old.num_seeds = 86400, 0
        self.replace(self.old, False)
        other = self.torrent('next')
        p._replacement_searches = 0
        with self.module._SEARCH_LOCK, patch.object(p, '_upload_blocked', wraps=p._upload_blocked) as guard:
            self.assertEqual(self.replace(other)[1]['reason'], 'SEARCH_BUSY')
            guard.assert_not_called()
            queue = [(other, '', '', False), (self.old, '', '', True)]
            totals = p._run_replacement_queues(self.downloader, list(self.torrents.values()), queue, [])
        self.assertEqual(totals['zero'][0], 1)
        self.assertEqual(p._replacement_searches, 0)
        self.assertFalse(p._get_replacement_miss('next'))

    def test_ready_drop_precedes_truncation_and_failed_verification_rotates(self):
        p = self.plugin
        p._enable_zero_seed_clean = True
        p._max_zero_seed_process = 1
        self.old.time_active, self.old.num_seeds, self.old.num_complete = 86400, 0, 0
        self.replace(self.old, False)
        miss = p._get_replacement_miss('old')
        self.assertTrue(p._drop_prechecked(self.old, miss))
        tv = self.torrent('show', 'Knot.2021.S01E02', time_active=86400, num_seeds=0, num_complete=0)
        legacy = {k: v for k, v in miss.items() if k not in ('media_id', 'file_identity', 'evidence_version')}
        p.data['replacement_miss_scoped']['qb'][tv.hash] = legacy
        fresh = self.torrent('fresh', time_active=86400, num_seeds=0, num_complete=0)
        rows = [tv, fresh, self.old]
        with patch.object(p, '_verify_no_seeders', return_value=('dead', 'test')):
            queue = p._clean_zero_seed_torrents(self.downloader, rows, 'qb', collect=True)
        self.assertEqual([item[0].hash for item in queue], ['old', 'fresh'])
        p._replacement_searches = p._search_limit
        with patch.object(p, '_delete_torrent', return_value=False) as remove:
            p._run_replacement_queues(self.downloader, rows, queue, [])
        remove.assert_called_once()
        self.assertEqual(set(p.data['replacement_dispatch_ts']['qb']), {'old'})
        self.assertEqual(p._get_replacement_miss('old'), miss)
        self.search.process.assert_called_once()

    def test_existing_candidate_appears_after_search(self):
        self.search.process.return_value = [self.candidate(infohash='new')]
        self.torrent('new', 'Other')
        self.assertEqual(self.replace(self.old)[1]['reason'], 'CONFLICT_EXISTING')
        self.submit.assert_not_called()
        self.assertFalse(self.plugin.data.get('replacement_pending'))

    def test_deadline_between_registration_and_download(self):
        p = self.plugin
        p._cleanup_deadline = self.clock.time() + 1
        self.search.process.return_value = [self.candidate()]
        with patch.object(p, '_renew_replacement_lease', side_effect=lambda *args: self.clock.sleep(1)):
            self.assertEqual(self.replace(self.old)[1]['reason'], 'PRE_SUBMIT_TIMEOUT')
        self.submit.assert_not_called()
        self.assertFalse(p.data['replacement_pending'])
        self.assertFalse(p._get_replacement_miss('old'))

    def uncertain(self, **extra):
        self.search.process.return_value = [self.candidate(infohash='NEW', **extra)]
        self.submit.side_effect = TimeoutError
        ok, result = self.replace(self.old)
        self.assertFalse(ok)
        self.assertEqual((result['status'], result['reason']), ('pending', 'SUBMIT_UNCERTAIN'))
        entry = self.plugin.data['replacement_pending']['old']
        self.assertIsNone(entry['new_hash'])
        self.assertTrue(entry['uncertain_submit'])
        self.assertTrue(entry['pre_existing_verified'])
        self.assertFalse(self.plugin._get_replacement_miss('old'))
        self.assertIn('old', self.plugin._protected_hashes)
        self.assertEqual(self.plugin._spool_reserved, 1000)
        return entry

    def test_uncertain_binds_only_fresh_unique_absent_session_and_tightens_start(self):
        entry = self.uncertain(hash='other')
        self.assertEqual(entry['pre_existing_absent_hashes'], ['new', 'other'])
        self.reconcile()
        new = self.torrent('new', 'Knot.2021.2160p', added_on=entry['submitted_at'] - 6, files=[])
        self.reconcile()
        self.assertIsNone(self.plugin.data['replacement_pending']['old']['new_hash'])
        new.added_on += 1
        self.torrent('other', added_on=entry['submitted_at'])
        self.reconcile()
        self.assertIsNone(self.plugin.data['replacement_pending']['old']['new_hash'])
        self.torrents.pop('other')
        self.reconcile()
        saved = self.plugin.data['replacement_pending']['old']
        self.assertEqual((saved['new_hash'], saved['new_added_on']), ('new', new.added_on))
        self.assertEqual(self.plugin._start_reservations, {'new': (new.added_on, 1000)})
        self.assertTrue(saved['attempt_recorded'])
        self.qbc.torrents_delete.assert_not_called()
        self.submit.assert_called_once()

    def test_uncertain_absence_proof_and_atomic_save_required(self):
        self.uncertain()
        self.torrent('new', 'Knot.2021.2160p', added_on=self.clock.time())
        entry = self.plugin.data['replacement_pending']['old']
        for updates in ({'pre_existing_verified': False}, {'pre_existing_absent_hashes': []}):
            with patch.dict(entry, updates):
                self.reconcile()
        with patch.object(self.plugin, 'save_data', return_value=False):
            self.reconcile()
        self.assertIsNone(self.plugin.data['replacement_pending']['old']['new_hash'])
        self.assertFalse(self.plugin.data.get('redownload_history'))
        self.qbc.torrents_delete.assert_not_called()

    def test_lost_uncertain_write_recovers_from_same_registration_next_round(self):
        p = self.plugin
        save = p.save_data

        def fail_result(key, value):
            if key == 'replacement_pending' and value['old'].get('uncertain_submit'):
                raise OSError('lost submit result')
            return save(key, value)

        self.search.process.return_value = [self.candidate(infohash='new')]
        self.submit.side_effect = TimeoutError
        with patch.object(p, 'save_data', side_effect=fail_result):
            self.assertEqual(self.replace(self.old)[1]['reason'], 'SUBMIT_UNCERTAIN')
        self.assertTrue(p.data['replacement_submitted']['qb']['old']['uncertain_submit'])
        self.advance(30)
        self.torrent('new', 'Knot.2021.2160p', added_on=self.clock.time(), files=[])
        self.reconcile()
        self.reconcile()
        entry = p.data['replacement_pending']['old']
        self.assertEqual((entry['new_hash'], entry['new_added_on']), ('new', self.clock.time()))
        self.assertTrue(entry['attempt_recorded'])
        self.assertEqual(p.data['redownload_history'][entry['attempt_key']]['count'], 1)
        self.assertFalse(p._get_replacement_miss('old'))
        self.submit.assert_called_once()
        self.qbc.torrents_delete.assert_not_called()

    def test_uncertain_stays_pending_within_grace_expires_after_grace_and_counts_delayed_bind(self):
        entry = self.uncertain()
        self.advance(899)
        self.reconcile()
        self.assertIn('old', self.plugin.data['replacement_pending'])
        self.assertIsNone(self.plugin.data['replacement_pending']['old']['new_hash'])
        self.advance(2)
        self.reconcile()
        self.assertNotIn('old', self.plugin.data['replacement_pending'])
        self.assertIn('old', self.plugin._protected_hashes)
        self.assertEqual(self.plugin._get_replacement_miss('old')['reason'], '换种提交结果未能确认')
        self.assertFalse(self.plugin._verified_empty_search(self.old))
        self.qbc.torrents_delete.assert_not_called()
        # 若提交后直到超过 900s 才首次对账且新种已出现，仍应唯一绑定、幂等记账一次并保留原种。
        self.plugin._protected_hashes.clear()
        self.plugin._clear_replacement_miss('old')
        self.plugin._replacement_searches = 0
        self.submit.reset_mock()
        entry2 = self.uncertain()
        self.advance(901)
        self.torrent('new', 'Knot.2021.2160p', added_on=self.clock.time())
        self.reconcile()
        self.assertNotIn('old', self.plugin.data['replacement_pending'])
        self.assertEqual(self.plugin.data['redownload_history'][entry2['attempt_key']]['count'], 1)
        self.qbc.torrents_delete.assert_not_called()
        self.submit.assert_called_once()

    def test_attempt_ids_keep_last_32_and_replaying_last_does_not_increment(self):
        p = self.plugin
        entry = self.pending()
        entry = dict(entry, new_added_on=self.clock.time())
        for index in range(33):
            entry['new_hash'] = f'new{index}'
            self.assertTrue(p._record_replacement_attempt(entry, 'old'))
        self.assertTrue(p._record_replacement_attempt(entry, 'old'))
        history = p.data['redownload_history'][entry['attempt_key']]
        self.assertEqual(history['count'], 33)
        self.assertEqual([attempt.split('|')[-2] for attempt in history['attempt_ids']],
                         [f'new{index}' for index in range(1, 33)])

    def pending(self):
        self.search.process.return_value = [self.candidate(infohash='new')]
        self.submit.return_value = 'new'
        self.replace(self.old)
        self.torrent('new', 'Knot.2021.2160p', added_on=self.clock.time(), files=[])
        return self.plugin.data['replacement_pending']['old']

    def test_idempotent_attempt_after_history_read_write_binding_or_flag_failure(self):
        p = self.plugin
        entry = self.pending()
        initial = deepcopy(p.data)
        read, save = p.get_data, p.save_data
        for mode in ('read', 'write', 'bind', 'flag', 'lost_ack'):
            p.data = deepcopy(initial)

            def get(key):
                if key == 'redownload_history' and mode == 'read':
                    raise OSError()
                return read(key)

            def persist(key, value):
                if key == 'redownload_history':
                    if mode == 'write':
                        return False
                    if mode == 'lost_ack':
                        save(key, value)
                        raise TimeoutError()
                if key == 'replacement_pending':
                    if mode == 'bind' and value['old'].get('new_added_on'):
                        return False
                    if mode == 'flag' and value['old'].get('attempt_recorded'):
                        raise OSError()
                return save(key, value)

            with self.subTest(mode=mode):
                with patch.object(p, 'get_data', side_effect=get), patch.object(p, 'save_data', side_effect=persist):
                    self.reconcile()
                self.assertFalse(p.data['replacement_pending']['old']['attempt_recorded'])
                self.reconcile()
                self.reconcile()
                record = p.data['redownload_history'][entry['attempt_key']]
                self.assertEqual(record['count'], 1)
                self.assertEqual(len(record['attempt_ids']), 1)
                self.assertTrue(p.data['replacement_pending']['old']['attempt_recorded'])
        self.qbc.torrents_delete.assert_not_called()

    def test_already_bound_legacy_is_not_recounted_and_unbound_is_upgraded(self):
        entry = self.pending()
        entry.pop('attempt_v2')
        entry.pop('attempt_recorded')
        entry['new_added_on'] = self.torrents['new'].added_on
        self.reconcile()
        self.assertFalse(self.plugin.data.get('redownload_history'))
        entry['new_added_on'] = None
        self.reconcile()
        self.assertEqual(self.plugin.data['redownload_history'][entry['attempt_key']]['count'], 1)
        self.assertTrue(self.plugin.data['replacement_pending']['old']['attempt_recorded'])

    def test_deadline_during_new_media_recognition_keeps_pending(self):
        self.pending()
        self.files['new'] = [self.file('Knot.2021.mkv')]
        self.recognize.side_effect = lambda **kwargs: self.clock.sleep(2) or self.media
        result = self.plugin._reconcile_replacement_pending(self.downloader, 'qb', deadline=self.clock.time() + 1)
        self.assertEqual(result['old']['detail'], 'deadline')
        self.assertIn('old', self.plugin.data['replacement_pending'])
        self.assertFalse(self.plugin.data.get('replacement_blocked'))
        self.qbc.torrents_delete.assert_not_called()


class BudgetTests(SchedulingReplay):
    def test_minimum_floor_and_invalid_numbers(self):
        p_default = self.module.QbOptimizerPlus()
        p_default.init_plugin({'downloaders': ['qb']})
        self.assertEqual(p_default._min_disk_space_threshold, 50)
        cases = (
            (False, 50), (True, 50), (None, 50), ('', 50),
            (1, 20), ('15', 20), ('20', 20), ('30', 30), ('60', 60),
            (math.inf, 50), (math.nan, 50), (10 ** 400, 50), ('invalid', 50),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                p = self.module.QbOptimizerPlus()
                p.init_plugin({'downloaders': ['qb'], 'min_disk_space_threshold': raw})
                self.assertEqual(p._min_disk_space_threshold, expected)
        self.sized('wait', 1)
        for value in (None, True, math.inf, math.nan, 10 ** 400):
            self.assertEqual(self.plugin._disk_capacity(value), 0)
            with patch.object(self.plugin, '_min_disk_space_threshold', value):
                self.assertEqual(self.plugin._disk_capacity(200), 0)
                self.schedule()
        self.downloader.start_torrents.assert_not_called()

    def pending(self, name='running', stamp=None, gib=8):
        self.plugin.data['replacement_pending'] = {'old': dict(downloader='qb', new_hash=name,
            new_added_on=stamp, candidate_size=gib * GIB)}

    def test_reservation_overlap_all_35937_combinations(self):
        p = self.plugin
        entry = dict(downloader='qb', new_hash='NEW', new_added_on=7)
        with patch.object(p, '_replacement_pending', return_value={'old': entry}):
            for accounted in range(33):
                for pending in range(33):
                    entry['candidate_size'] = pending
                    for started in range(33):
                        p._start_reservations['new'] = (None, started)
                        actual = p._reconcile_round_reservations({'new': accounted}, {'new': 7})
                        self.assertEqual(accounted + actual[0], max(accounted, pending, started))
                        self.assertEqual(started + accounted - actual[2] + actual[1], max(accounted, pending, started))
                        self.assertEqual(actual[3], 0 if accounted else started)

    def test_distinct_sessions_and_unbound_reservations(self):
        p = self.plugin
        self.pending(stamp=1)
        p._start_reservations['running'] = (2, 5 * GIB)
        self.assertEqual(p._reconcile_round_reservations({'running': 3 * GIB}, {'running': 2}),
                         (10 * GIB, 8 * GIB, 3 * GIB, 0))
        p._start_reservations['running'] = (None, 5 * GIB)
        self.assertEqual(p._reconcile_round_reservations({'running': 3 * GIB}, {'running': 2}),
                         (8 * GIB, 3 * GIB, 0, 5 * GIB))
        self.pending(None)
        p._start_reservations = {('pending', 'old'): (None, 8 * GIB)}
        self.assertEqual(p._reconcile_round_reservations({}, {}), (8 * GIB, 0, 0, 8 * GIB))
        p._current_downloader = 'second'
        p._start_reservations = {}
        self.assertEqual(p._reconcile_round_reservations({}, {}), (0, 0, 0, 0))

    def test_sequential_pack_discount_and_partial_pending_across_four_budgets(self):
        p = self.plugin
        p._enable_moved_clean = True
        active = self.new('running', state='downloading', size=7 * GIB, seq_dl=True,
                          files=[self.file(f'pack/E{i}.mkv', GIB) for i in range(7)])
        old = self.sized('old', 4)
        self.pending(stamp=active.added_on)
        p._get_free_space_gb.return_value = 60
        self.budget(10)
        rows = self.snapshot()
        self.assertEqual(p._calculate_admission_budget(self.downloader, 60, rows, math.inf), (2 * GIB, None))
        self.assertEqual(p._standalone_available_bytes(self.downloader), 2 * GIB)
        self.assertEqual(p._replacement_available_bytes(self.downloader, old, rows, force_refresh=True), 2 * GIB)
        actual = []
        reconcile = p._reconcile_round_reservations

        def observe(accounted, sessions):
            actual.append(accounted)
            return reconcile(accounted, sessions)

        with patch.object(p, '_reconcile_round_reservations', side_effect=observe):
            self.schedule()
        self.assertEqual(actual[0], {'running': 3 * GIB})
        p._spool_admit_bytes = 9 * GIB
        self.assertEqual(p._calculate_admission_budget(self.downloader, 70, rows, math.inf), (GIB, None))

    def test_available_for_start_does_not_double_count_spool_overlap_and_handles_invalid_pending(self):
        p = self.plugin
        p._enable_spool_guard = True
        p._spool_max_write_mbps = 0
        self.sample(int(round(1000 * p._spool_stop_ratio)) - 20)
        running = self.sized('running', 10, state='downloading')
        p._get_free_space_gb.return_value = 100
        p._spool_reserved = 10 * GIB
        p._start_reservations['running'] = (running.added_on, 10 * GIB)
        self.assertEqual(p._available_for_start(self.downloader, self.snapshot()), 10 * GIB)
        p.data['replacement_pending'] = {'old': dict(downloader='qb', new_hash='bad', candidate_size='corrupt')}
        self.assertEqual(p._available_for_start(self.downloader, self.snapshot()), 0)
        p._enable_spool_guard = False
        p._spool_admit_bytes = math.inf
        self.assertEqual(p._available_for_start(self.downloader, self.snapshot()), 0)
        self.assertEqual(p._calculate_admission_budget(self.downloader, 100, self.snapshot(), math.inf),
                         (0, 'weight_unknown'))

    def test_unconfirmed_pause_continues_pausing_remaining_over_budget_tasks(self):
        t1 = self.sized('first', 6, state='downloading')
        t2 = self.sized('second', 6, state='downloading')
        self.sized('healthy', 4)
        self.plugin.data['speed_ema'] = {'first': 1, 'second': 2, 'healthy': 10}
        self.budget(1)
        stopped = []

        def stop(ids):
            stopped.extend(ids)
            if ids == ['second']:
                t2.state = 'stoppedDL'
            return True

        self.downloader.stop_torrents.side_effect = stop
        self.schedule()
        self.assertEqual(set(stopped), {'first', 'second'})
        self.assertEqual(t1.state, 'downloading')
        self.assertEqual(t2.state, 'stoppedDL')
        self.assertIn('first', self.plugin.data['threshold_pause_pending']['qb'])
        self.assertIn('second', self.plugin.data['threshold_paused'])
        self.downloader.start_torrents.assert_not_called()

    def test_unconfirmed_pause_for_dead_without_backlog_blocks_refill_and_probe(self):
        task = self.sized('dead', 9, state='stalledDL', time_active=21600, num_seeds=0, num_complete=0)
        self.sized('healthy', 4)
        self.plugin._confirmed_dead.add('dead')
        self.plugin.data['speed_ema'] = {'dead': 0, 'healthy': 12}
        self.budget(5)
        self.downloader.stop_torrents.side_effect = None
        self.downloader.stop_torrents.return_value = True
        request = self.clock.time()
        stats = self.metrics()
        self.schedule()
        self.assertEqual(stats['probe']['skip_reason'], 'pause_failed')
        self.downloader.stop_torrents.assert_called_once_with(ids=['dead'])
        self.downloader.start_torrents.assert_not_called()
        data = self.plugin.data
        self.assertNotIn('dead', data['threshold_paused'])
        self.assertEqual(data['threshold_pause_pending']['qb']['dead']['ts'], request)
        task.state = 'pausedDL'
        self.next_round(300)
        self.assertEqual(self.plugin._recheck_threshold_pause_pending(self.snapshot()), {'dead'})
        self.assertEqual(data['threshold_switch']['dead']['ts'], request)
        self.assertEqual(data['threshold_paused_owners']['qb']['dead'], task.added_on)
        self.assertFalse(data['threshold_pause_pending']['qb'])

    def test_expired_pause_and_readded_session_never_promoted(self):
        expired = self.sized('expired', 8)
        readded = self.sized('readded', 8)
        p = self.plugin
        p.data['threshold_pause_pending'] = {'qb': {
            'expired': dict(ts=self.clock.time() - 1800, added_on=expired.added_on),
            'readded': dict(ts=self.clock.time(), added_on=readded.added_on - 1)}}
        p._prune_downloader_state('qb', self.snapshot())
        self.assertFalse(p._recheck_threshold_pause_pending(self.snapshot()))
        self.assertFalse(p.data['threshold_pause_pending']['qb'])
        self.assertFalse(p.data.get('threshold_paused_owners', {}).get('qb'))

    def test_unknown_evidence_one_rpc_per_epoch_and_no_admission(self):
        p = self.plugin
        p._enable_spool_guard = True
        self.sample(100)
        running = self.sized('active', 7, state='downloading')
        self.sized('wait', 1)
        self.files['active'][0].priority = '1'
        self.assertEqual(p._calculate_admission_budget(self.downloader, 200, self.snapshot(), math.inf),
                         (None, 'weight_unknown'))
        for state in ('downloading', 'checkingDL', 'allocating'):
            running.state = state
            rows = self.snapshot()
            self.qbc.torrents_files.reset_mock()
            p._begin_refresh(rows)
            p._apply_spool_guard(self.downloader, rows)
            stats = self.metrics()
            self.schedule()
            self.assertEqual(stats['probe']['skip_reason'], 'weight_unknown')
            self.assertEqual([c.kwargs['torrent_hash'] for c in self.qbc.torrents_files.call_args_list].count('active'), 1)
            self.assertTrue(p._refresh_weight_unknown)
            self.assertFalse(p._ensure_fresh_files(self.downloader, running))
            self.downloader.start_torrents.assert_not_called()

    def test_gone_and_removed_reappear_new_epoch_invalidates_evidence(self):
        p = self.plugin
        task = self.sized('active', 4, state='downloading')
        p._external_gone_hashes.add('active')
        p._removed_hashes.add('active')
        for cache in (p._files_cache, p._files_cache_meta, p._evidence_cache, p._occupied_cache):
            cache['active'] = 'obsolete'
        p._begin_refresh([task])
        self.assertNotIn('active', p._removed_hashes | p._external_gone_hashes)
        for cache in (p._files_cache, p._files_cache_meta, p._evidence_cache, p._occupied_cache):
            self.assertNotIn('active', cache)
        self.assertEqual(p._ensure_fresh_files(self.downloader, task)[0].size, 4 * GIB)
        self.files['active'][0].size = 9 * GIB
        self.assertEqual(p._ensure_fresh_files(self.downloader, task)[0].size, 4 * GIB)
        p._begin_refresh([task])
        self.assertEqual(p._ensure_fresh_files(self.downloader, task)[0].size, 9 * GIB)
        self.assertEqual(self.qbc.torrents_files.call_count, 2)

    def test_quick_final_free_space_includes_running_and_previous_start(self):
        p = self.plugin
        self.sized('running', 6, state='downloading')
        waiting = self.sized('waiting', 3)
        p._quick_mode = True
        self.sample(100)
        available, _ = p._calculate_admission_budget(self.downloader, 100, self.snapshot(), math.inf)
        self.assertEqual(available, 44 * GIB)
        p._get_free_space_gb.return_value = 60
        p._spool_reserved = 2 * GIB
        self.assertFalse(p._start_guarded(self.downloader, waiting, disk_available=available))
        self.assertEqual(p._last_start_reason, 'budget')
        self.downloader.start_torrents.assert_not_called()

    def test_zero_standalone_headroom_blocks_guard_recovery_spool_and_metadata(self):
        p = self.plugin
        p._enable_download_threshold = False
        p._get_free_space_gb.return_value = 58
        self.sized('running', 8, state='allocating')
        stalled = self.sized('stalled', 3)
        error = self.sized('error', 1, state='error')
        guard = self.sized('guard', 1)
        self.new('metadata', size=0, files=[])
        rows = self.snapshot()
        p.data['file_upload_guard'] = {'qb': {'guard': self.entry(guard, guard_paused=True,
            guard_pause_added_on=guard.added_on, guard_pause_previous_state='downloading')}}
        p.data['spool_paused'] = {'qb': [stalled.hash]}
        p._recheck_upload_guard_paused(self.downloader, rows)
        self.assertIn('guard', p._protected_hashes)
        p._recover_torrent(self.downloader, error, self.files['error'], {}, set(), '')
        self.qbc.torrents_recheck.assert_called_once()
        p._enable_spool_guard = True
        self.sample(100)
        p._apply_spool_guard(self.downloader, rows)
        p._enable_download_threshold = True
        p._schedule_metadata(self.downloader, rows)
        self.assertTrue({'guard', 'error', 'stalled', 'metadata'} <= p._attempted_starts)
        self.downloader.start_torrents.assert_not_called()

    def test_replacement_counts_running_old_and_refreshes_at_submit(self):
        p = self.plugin
        p._get_free_space_gb.return_value = 60
        old = self.sized('old', 4, name='Knot.2021.1080p', state='downloading')
        running = self.sized('peer', 3, state='checkingDL')
        self.assertEqual(p._replacement_available_bytes(self.downloader, old, self.snapshot()), 3 * GIB)
        old.state = 'stoppedDL'
        self.assertEqual(p._replacement_available_bytes(self.downloader, old, self.snapshot()), 7 * GIB)

        def search(**kwargs):
            self.files[running.hash][0].priority = True
            return [self.candidate(size=2 * GIB)]

        self.search.process.side_effect = search
        self.replace(old)
        self.search.process.assert_called_once()
        self.submit.assert_not_called()
        self.assertFalse(p.data.get('replacement_pending'))


class ScanTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.plugin._enable_zero_seed_clean = True
        self.plugin._enable_timeout_clean = True
        self.plugin._timeout_hours = 1

    def test_bounded_worker_drops_late_real_and_virtual_results(self):
        p = self.plugin
        started = threading.Event()
        release = threading.Event()

        def slow():
            started.set()
            release.wait(2)
            return ['late']

        with patch.object(self.module, 'time', time):
            start = time.monotonic()
            try:
                self.assertIsNone(p._bounded_rpc(slow, start + .08))
                self.assertTrue(started.is_set())
                self.assertLess(time.monotonic() - start, .8)
                self.assertTrue(self.module._TRACKER_RPC_SEM.acquire(blocking=False))
                self.assertFalse(self.module._TRACKER_RPC_SEM.acquire(blocking=False))
                self.module._TRACKER_RPC_SEM.release()
            finally:
                release.set()
        self.assertIsNone(p._bounded_rpc(lambda: self.clock.sleep(1) or 'late', self.clock.time() + 1))
        self.assertEqual(p._bounded_rpc(threading.current_thread, math.inf), threading.current_thread())

    def test_thread_start_failure_releases_slot_and_recomputes_wait(self):
        p = self.plugin
        with patch.object(threading.Thread, 'start', side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                p._bounded_rpc(lambda: None, self.clock.time() + 1)
        sem = self.module._TRACKER_RPC_SEM
        self.assertTrue(sem.acquire(blocking=False))
        self.assertTrue(sem.acquire(blocking=False))
        sem.release()
        sem.release()
        with patch.object(threading, 'Thread') as thread:
            thread.return_value.start.side_effect = lambda: self.clock.sleep(3)
            p._bounded_rpc(lambda: 1, self.clock.time() + 4)
            thread.return_value.join.assert_called_once_with(1)
        sem.release()

    def test_snapshot_only_and_deferred_scan_writes(self):
        p = self.plugin
        p._cleanup_deadline = self.clock.time() + 45
        self.new('dead', state='stalledDL', num_seeds=0, num_complete=0, availability=.1, time_active=12000)
        self.new('dead2', state='stalledDL', num_seeds=0, num_complete=0, availability=.1, time_active=13000)
        self.qbc.torrents_trackers.return_value = [dict(status=2, num_seeds=0)]
        rows = self.snapshot()
        writes = []
        save = p.save_data

        def write(table, value):
            writes.append(table)
            return save(table, value)

        def replace(*args, **kwargs):
            self.assertFalse({'recent_dead', 'replacement_queue_turn', 'replacement_scan_cursor'} & set(writes))
            return False, None

        with patch.object(p, 'save_data', side_effect=write), patch.object(p, '_replace_torrent', side_effect=replace):
            p._scan_replacements(self.downloader, rows, 'qb')
        self.assertEqual(len(set(p.SCAN_TABLES)), 20)
        self.assertEqual(set(p.data['recent_dead']['qb']), {'dead', 'dead2'})
        self.assertEqual(p.data['replacement_queue_turn']['qb'], 'timeout')
        self.assertEqual(p.data['replacement_scan_cursor']['qb'], {'zero': 1, 'timeout': 1})
        self.assertFalse(p.data.get('replacement_miss'))
        self.assertEqual(set(p.data['replacement_dispatch_ts']['qb']), {'dead', 'dead2'})

    def test_zero_and_paused_slow_consume_no_unsnapshotted_state(self):
        p = self.plugin
        deadline = self.clock.time() + 8
        task = self.sized('slow', 20, time_active=8000)
        dead = self.new('dead', state='stalledDL', num_complete=0, availability=0, time_active=8000)
        p._save_threshold_paused({'slow'}, [task])
        p.data['speed_ema_meta'] = {'qb': {'slow': self.entry(task, active_ema=.1)}}
        self.downloads.get_by_hash.return_value = Obj(username='RSS')
        self.qbc.torrents_trackers.return_value = [dict(status=2, num_seeds=0)]
        p._upload_blocked(self.downloader, task)
        snapshot = p._build_scan_snapshot(deadline)
        self.qbc.torrents_files.reset_mock()
        with patch.object(p, 'get_data', side_effect=AssertionError('unexpected database read')), \
                patch.object(p, 'save_data', side_effect=AssertionError('early save')):
            self.assertTrue(p._clean_zero_seed_torrents(self.downloader, [dead], 'qb', collect=True,
                                                        scan_snapshot=snapshot, deadline=deadline))
            self.assertTrue(p._clean_timeout_torrents(self.downloader, [task], 'qb', collect=True,
                                                      scan_snapshot=snapshot, deadline=deadline))
            p._evidence_cache.clear()
            self.assertIsNone(p._paused_slow_eta(self.downloader, task, scan_snapshot=snapshot, deadline=deadline))
        self.qbc.torrents_files.assert_not_called()

    def test_scan_deadline_split_rotation_and_forward_progress(self):
        p = self.plugin
        start = self.clock.time()
        calls = []

        def scan(source):
            def collect(*args, deadline, **kwargs):
                calls.append((source, deadline - start))
                return []
            return collect

        with patch.object(p, '_clean_zero_seed_torrents', side_effect=scan('zero')), \
                patch.object(p, '_clean_timeout_torrents', side_effect=scan('timeout')):
            p._cleanup_deadline = start + 45
            for _ in range(2):
                p._scan_replacements(self.downloader, [], 'qb')
            p._enable_timeout_clean = False
            p._scan_replacements(self.downloader, [], 'qb')
        self.assertEqual(calls, [('zero', 11.5), ('timeout', 23), ('timeout', 11.5), ('zero', 23), ('zero', 23)])

    def test_two_downloaders_rotate_and_share_cleanup_allowance(self):
        p = self.plugin
        self.sized('active', 2, state='downloading')
        p._downloaders = ['qb', 'other']
        self.helper.get_services.return_value['other'] = Obj(name='other', type='qbittorrent', instance=self.downloader)
        calls = []
        scan = p._scan_replacements

        def observe(obj, tasks, name):
            calls.append((name, p._cleanup_deadline - self.clock.time(), p._search_limit - p._replacement_searches))
            result = scan(obj, tasks, name)
            self.clock.sleep(22.5)
            p._replacement_searches += 1
            return result

        with patch.object(p, '_scan_replacements', side_effect=observe):
            self.run_round()
            self.run_round()
        self.assertEqual(calls, [(h, 22.5, 1) for h in ('qb', 'other', 'other', 'qb')])

    def test_resident_zero_uses_confirmed_move_and_ignores_downloaded(self):
        p = self.plugin
        a = self.new('a', completed=500, downloaded=10 * GIB,
                     files=[self.file('A.mkv', progress=1), self.file('B.mkv')])
        b = self.new('b', completed=1)
        self.assertEqual(p._resident_bytes(a), 500)
        files = p._get_torrent_files(self.downloader, 'a')
        synced = dict(added_on=a.added_on, paths=list(p._session_paths(a)), files=p._shell_identity(files), moved=[0])
        p._schedule_entries('moved_synced_state')['a'] = synced
        self.assertEqual(p._resident_bytes(a), 0)
        self.assertIs(p._prioritize_replacement([(a,), (b,)], 1)[0][0], b)
        files[1].progress = .1
        self.assertEqual(p._resident_bytes(a), 100)
        files[1].progress_known = False
        self.assertEqual(p._resident_bytes(a), 500)
        files[1].progress_known = True
        a.added_on += 1
        self.assertEqual(p._resident_bytes(a), 500)
        p._schedule_entries('replacement_dispatch_ts')['a'] = self.entry(a)
        self.assertIs(p._prioritize_replacement([(a,), (b,)], 1)[0][0], b)

    def test_zero_summary_unknown_reannounce_and_debug_details(self):
        p = self.plugin
        tasks = [self.new(h, state='downloading', num_complete=0) for h in ('alive', 'young', 'unknown', 'dead')]
        with patch.object(p, '_verify_no_seeders', side_effect=lambda _, task, **kw: (task.hash, 'test')):
            p._clean_zero_seed_torrents(self.downloader, tasks, 'qb', collect=True)
        infos = [c.args[0] for c in self.log.info.call_args_list]
        self.assertFalse(any('暂不清理' in line for line in infos))
        lines = [line for line in infos if '总候选' in line]
        self.assertEqual(len(lines), 1)
        for text in ('总候选4', '已核验4', '截止未核验0', '暂停归属失效0', '确认死种1', 'alive=1', 'young=1', 'unknown=1'):
            self.assertIn(text, lines[0])
        self.assertEqual(sum('暂不清理' in c.args[0] for c in self.log.debug.call_args_list), 3)
        self.qbc.torrents_reannounce.assert_called_once_with(torrent_hashes=['unknown'])
        p._clean_timeout_torrents(self.downloader, tasks, 'qb', collect=True)
        self.assertTrue(any('已扫描4' in c.args[0] for c in self.log.info.call_args_list))


class DeadlineTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.plugin._enabled = True
        self.plugin.data['backlog_drain_state'] = {'qb': True}
        self.sample(100)

    def partfile(self):
        info = b'd4:name1:ae'
        task = self.new(hashlib.sha1(info).hexdigest(), state='error')
        self.qbc.torrents_export.return_value = b'd4:info' + info + b'e'
        return task, self.plugin._get_torrent_files(self.downloader, task.hash)

    def test_initial_pending_failure_prohibits_delete(self):
        task, files = self.partfile()
        save = self.plugin.save_data
        with patch.object(self.plugin, 'save_data', side_effect=lambda key, value:
                          False if key == 'partfile_pending' else save(key, value)):
            self.assertFalse(self.plugin._rebuild_corrupt_partfile_torrent(self.downloader, task, files, [], ''))
        self.qbc.torrents_delete.assert_not_called()
        self.assertIn(task.hash, self.torrents)

    def test_partfile_phase_save_failure_retries_and_deadline_is_not_failure(self):
        p = self.plugin
        task, files = self.partfile()
        save = p.save_data

        def fail_transition(key, value):
            if key == 'partfile_pending' and value.get(task.hash, {}).get('phase') == 'add_new':
                return False
            return save(key, value)

        with patch.object(p, 'save_data', side_effect=fail_transition):
            self.assertFalse(p._rebuild_corrupt_partfile_torrent(self.downloader, task, files, [], ''))
        self.assertEqual(p.data['partfile_pending'][task.hash]['phase'], 'remove_old')
        self.qbc.torrents_add.assert_not_called()
        self.advance(10)
        self.qbc.torrents_add.side_effect = lambda **kwargs: self.clock.sleep(2) or True
        p._recover_partfile_pending(self.downloader, 'qb', deadline=self.clock.time() + 1)
        metadata = p.data['partfile_pending'][task.hash]
        self.assertEqual(metadata['phase'], 'add_new')
        self.assertNotIn('fail_count', metadata)
        self.qbc.torrents_recheck.assert_not_called()
        self.qbc.torrents_delete.assert_called_once()
        self.assertFalse(p._wait_for_session(self.qbc, task.hash, False, deadline=self.clock.time()))

    def test_quick_deadline_after_slot_reservation_cancels_without_backoff(self):
        self.sized('fresh', 2)
        p = self.plugin
        record = p._record_admission
        actions = []

        def timed(*, cancel=False):
            actions.append(cancel)
            result = record(cancel=cancel)
            if not cancel:
                self.clock.sleep(8)
            return result

        with patch.object(p, '_record_admission', side_effect=timed):
            self.assertEqual(p.quick_refill(), 0)
        self.assertEqual(actions, [False, True])
        self.assertEqual(p._last_start_reason, 'deadline')
        self.assertFalse(p.data['admission_times']['qb'])
        self.assertFalse(p.data.get('add_stopped_backoff', {}).get('qb'))
        self.downloader.start_torrents.assert_not_called()

    def test_quick_slot_write_timeout_before_submission_refunds_slot(self):
        self.sized('fresh', 2)
        p = self.plugin
        save = p.save_data

        def lost_ack(table, data):
            result = save(table, data)
            if table == 'admission_times' and data['qb']:
                self.clock.sleep(8)
                raise TimeoutError()
            return result

        with patch.object(p, 'save_data', side_effect=lost_ack):
            self.assertEqual(p.quick_refill(), 0)
        self.assertEqual(p._last_start_reason, 'deadline')
        self.assertFalse(p.data['admission_times']['qb'])
        self.assertFalse(p.data.get('add_stopped_backoff', {}).get('qb'))
        self.downloader.start_torrents.assert_not_called()

    def test_quick_rpc_timeout_does_not_defer_or_claim_protection(self):
        self.sized('fresh', 2)
        p = self.plugin

        def timeout(*args, **kwargs):
            self.clock.sleep(8)
            raise TimeoutError()

        with patch.object(p, '_session', side_effect=timeout):
            self.assertEqual(p.quick_refill(), 0)
        self.assertEqual(p._last_start_reason, 'deadline')
        self.assertFalse(p.data.get('add_stopped_backoff', {}).get('qb'))
        self.assertNotIn('fresh', p._protected_hashes)
        self.downloader.start_torrents.assert_not_called()

    def test_priority_timeout_prefetch_and_occupied_paths_discard_late_evidence(self):
        p = self.plugin
        task = self.new('pack', state='downloading', files=[self.file('A.mkv'), self.file('B.mkv')])
        rows = self.snapshot()
        self.query.all.side_effect = lambda: self.clock.sleep(2) or []
        p._prefetch_transfer_records(self.downloader, rows, deadline=self.clock.time() + 2)
        self.assertFalse(p._transfer_index)
        self.assertIsNone(p._occupied_paths(self.downloader, rows, deadline=self.clock.time()))
        self.qbc.torrents_file_priority.side_effect = lambda **kw: self.clock.sleep(2) or True
        self.assertFalse(p._skip_moved_files_verified(self.downloader, task, {0}, fresh=True,
                                                     deadline=self.clock.time() + 2))
        self.assertEqual(p._last_skip_reason, 'deadline')
        self.assertNotIn('pack', p._protected_hashes)
        self.assertNotIn('moved_synced_state', p.data)


class CreditAndCooldownTests(SchedulingReplay):
    def test_zero_speed_decay_starts_at_quick_resume_and_stops_when_queued(self):
        p = self.plugin
        task = self.sized('wait', 8, added_on=self.clock.time() - 10000)
        p.data['wait_credit'] = {'wait': dict(ts=self.clock.time() - 3600, credit=6)}
        p._save_threshold_paused({'wait'}, self.snapshot())
        p.data['backlog_drain_state'] = {'qb': True}
        p.data['speed_ema_meta'] = {'qb': {'wait': self.entry(task, ema=2)}}
        self.sample(100)
        p._enabled = True
        self.assertEqual(p.quick_refill(), 1)
        self.next_round(900)
        self.schedule()
        self.assertEqual(p.data['wait_credit_meta']['qb']['wait']['credit'], 5.5)
        task.state = 'queuedDL'
        self.next_round(900)
        self.schedule()
        self.assertEqual(p.data['wait_credit']['wait']['credit'], 5.5)

    def test_readd_and_other_downloader_cannot_inherit_credit(self):
        p = self.plugin
        task = self.sized('wait', 1)
        p.data['wait_credit'] = {'wait': dict(ts=self.clock.time(), credit=10)}
        p.data['wait_credit_meta'] = {'qb': {'wait': self.entry(task, credit=10)}}
        self.assertEqual(p._session_wait_credit([task])['wait']['credit'], 10)
        p._current_downloader = 'other'
        self.assertFalse(p._session_wait_credit([task]))
        p._current_downloader = 'qb'
        task.added_on += 1
        self.assertFalse(p._session_wait_credit([task]))
        p._prune_downloader_state('qb', [task])
        self.assertNotIn('wait', p.data['wait_credit'])
        self.assertFalse(p._session_wait_credit([task]))

    def test_strict_zero_limit_and_invalid_sample_resets(self):
        p = self.plugin
        self.assertTrue(p._is_explicit_zero_speed_limit(0))
        self.assertTrue(p._is_explicit_zero_speed_limit(0.0))
        task = self.sized('slow', 4, state='downloading')
        for value in (False, True, None, (), '0', -1, math.inf, math.nan, 10 ** 400, 1025):
            with self.subTest(value=value):
                self.assertFalse(p._is_explicit_zero_speed_limit(value))
                p._track_threshold_resume(task)
                self.clock.sleep(300)
                p._sample_hard_cooldown(task, True, 0, self.clock.time())
                self.downloader.get_speed_limit.return_value = (value, 0)
                self.clock.sleep(300)
                self.schedule()
                self.assertNotIn('low_valid_samples', p._schedule_entries('slow_hard_cooldown')['slow'])

    def test_single_long_slow_pause_and_expired_streak(self):
        p = self.plugin
        task = self.sized('slow', 8, state='downloading', time_active=1000)
        p._track_threshold_resume(task)
        for step in (300, 375, 375, 375, 375):
            task.time_active += step
            task.downloaded += 100
            self.next_round(step)
            if task.time_active == 2800:
                self.budget(1)
            self.schedule()
        self.assertEqual(task.state, 'stoppedDL')
        self.assertTrue(p._hard_cooling(task))
        entry = p.data['slow_hard_cooldown']['qb']['slow']
        self.assertEqual(entry['streak'], 1)
        self.assertEqual(entry['until'], self.clock.time() + 3600)
        self.assertFalse(any(k.startswith(('low_', 'resume')) for k in entry))
        self.next_round(3600)
        p._track_threshold_resume(task)
        self.assertEqual(p.data['slow_hard_cooldown']['qb']['slow']['streak'], 0)

    def test_externally_paused_task_resets_hard_cooldown_samples(self):
        p = self.plugin
        task = self.sized('slow', 4, state='downloading', time_active=1000)
        p._save_threshold_paused({'slow'}, [task])
        p._track_threshold_resume(task)
        self.clock.sleep(300)
        p._sample_hard_cooldown(task, True, .01, self.clock.time())
        self.assertEqual(p._schedule_entries('slow_hard_cooldown')['slow']['low_valid_samples'], 1)
        task.state = 'stoppedDL'
        self.next_round(300)
        self.budget(1)
        self.schedule()
        self.assertNotIn('low_valid_samples', p._schedule_entries('slow_hard_cooldown')['slow'])

    def test_pending_pause_promotion_consumes_samples_without_single_pause_upgrade(self):
        p = self.plugin
        task = self.sized('slow', 4, state='downloading', time_active=1000)
        p._track_threshold_resume(task)
        for seconds in (300, 375, 375, 375, 375):
            self.clock.sleep(seconds)
            task.time_active += seconds
            p._sample_hard_cooldown(task, True, .01, self.clock.time())
        p._schedule_entries('threshold_pause_pending')['slow'] = self.entry(task, yield_pause=False)
        p._schedule_entries('speed_ema_meta')['slow'] = self.entry(task, ema=.01)
        self.clock.sleep(300)
        task.state = 'pausedDL'
        self.assertEqual(p._recheck_threshold_pause_pending(self.snapshot()), {'slow'})
        self.assertFalse(p._hard_cooling(task))
        entry = p._schedule_entries('slow_hard_cooldown')['slow']
        self.assertEqual(entry['streak'], 1)
        self.assertFalse(any(k.startswith(('low_', 'resume')) for k in entry))

    def test_short_span_missing_confirmation_counter_regression_and_invalid_gap_use_two_pause_rule(self):
        p = self.plugin
        for mode in ('span', 'count', 'confirmation', 'active', 'rollback', 'gap', 'wall'):
            task = self.sized(mode, 4, time_active=500)
            p._track_threshold_resume(task)
            for step in (300, 375, 375, 375, 375):
                self.clock.sleep(step)
                task.downloaded += 100
                p._sample_hard_cooldown(task, True, .01, self.clock.time())
            task.time_active += 1800
            now = self.clock.time()
            entry = p._schedule_entries('slow_hard_cooldown')[mode]
            if mode == 'span':
                entry['low_first_ts'] += 1
            elif mode == 'count':
                entry['low_valid_samples'] = 4
            elif mode == 'active':
                task.time_active -= 1
            elif mode == 'rollback':
                task.downloaded -= 1
            elif mode == 'gap':
                self.clock.sleep(451)
                now = self.clock.time()
                p._sample_hard_cooldown(task, True, 0, now)
            elif mode == 'wall':
                entry['resumed_at'] += 1
            p._schedule_entries('speed_ema_meta')[mode] = self.entry(task, ema=.01)
            p._track_threshold_pause(task, now, confirmed=mode != 'confirmation')
            with self.subTest(mode=mode):
                self.assertFalse(p._hard_cooling(task))
                self.assertEqual(entry['streak'], 1)
                self.assertFalse(any(k.startswith(('low_', 'resume')) for k in entry))


class DisklessAuditTests(SchedulingReplay):
    def test_missing_history_is_movie_only_and_conflict_has_priority(self):
        p = self.plugin
        self.new('film', progress=1, state='pausedUP', files=[self.file('Film.2021.mkv', progress=1)])
        history = Obj(download_hash='film', tmdbid=42, type=MediaType.MOVIE)
        self.downloads.get_by_hash.return_value = history
        for kind, result in ((MediaType.MOVIE, 'missing_history'), (None, 'missing_episode'),
                             (MediaType.TV, 'missing_episode')):
            history.type = kind
            p._audit_diskless_completed(self.downloader, self.snapshot())
            self.assertEqual(p.data['diskless_audit']['qb'][result], 1)
        history.type = MediaType.MOVIE
        self.rows.append(self.row('Film.2021.mkv', tmdbid=1))
        p._audit_diskless_completed(self.downloader, self.snapshot())
        stats = p.data['diskless_audit']['qb']
        self.assertEqual((stats['identity_conflict'], stats['missing_history']), (1, 0))
        self.qbc.torrents_delete.assert_not_called()

    def test_schema_two_discards_old_partial_counts_and_resumes_new_progress(self):
        p = self.plugin
        self.new('pack', progress=1, state='pausedUP',
                 files=[self.file(f'Film{i}.mkv', progress=1) for i in range(3)])
        self.downloads.get_by_hash.return_value = Obj(download_hash='pack', tmdbid=42, type=MediaType.MOVIE)
        original = p._diskless_file_status

        def slow(*args):
            result = original(*args)
            self.clock.sleep(6)
            return result

        with patch.object(p, '_diskless_file_status', side_effect=slow):
            p._audit_diskless_completed(self.downloader, self.snapshot())
            previous = p.data['diskless_audit_progress']['qb']['pack']
            self.assertEqual(previous['identity'].pop(0), 2)
            previous['counts'] = {'missing_episode': 99}
            p._audit_diskless_completed(self.downloader, self.snapshot())
            self.assertEqual(p.data['diskless_audit']['qb']['resumed_files'], 0)
        p._audit_diskless_completed(self.downloader, self.snapshot())
        stats = p.data['diskless_audit']['qb']
        self.assertEqual((stats['resumed_files'], stats['missing_history'], stats['missing_episode']), (1, 1, 0))
        self.assertEqual(stats['files'], {'missing_history': 3})
