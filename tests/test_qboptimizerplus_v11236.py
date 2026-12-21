"""v1.12.36 完成占位、逐集仲裁、跨下载器证据和背压离线回归。"""

import json
import math
from copy import deepcopy
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Query, Session, declarative_base

from test_qboptimizerplus_v1121 import ROOT
from test_qboptimizerplus_v11230 import ContentCase, SpoolCase


MOVIE = ('movie', 42, '2160p', 'SDR', '')
SEASON = (42, '2160p', 'SDR', 1)


def episode(number, part=''):
    return 'tv', 42, '2160p', 'SDR', part, 1, number


class GuardCase(ContentCase):
    def pack(self, key='pack', progress=.2, file_progress=(.1, 0), **kwargs):
        files = [self.file(f'Show.S01E{i:02}.mkv', progress=value) for i, value in enumerate(file_progress, 1)]
        task = self.auto(key, name='Show.S01.2160p', kind='tv', progress=progress, files=files, **kwargs)
        self.records[key].seasons = 'S01'
        return task

    def reserve(self, task, versions=(MOVIE,), seasons=(), name='qb', state='started', age=0):
        raw = dict(gen=1, state=state, ts=self.clock.now - age, added_on=task.added_on,
                   sig=self.p._content_reservation_sig(task), keys=list(map(list, versions)),
                   seasons=list(map(list, seasons)))
        self.p.data.setdefault('content_in_flight_reservations', {}).setdefault(name, {})[task.hash] = raw
        return raw

    def probe(self):
        self.p._resolve_qb_downloader_by_name = Mock(return_value=self.downloader)
        return self.p._probe_content_keys('peer', self.clock.now + 10)

    def finish(self, task, stamp=None):
        task.state = 'uploading'
        task.progress = 1
        task.completion_on = self.clock.now if stamp is None else stamp
        return task

    def plan(self, *tasks, chosen=None):
        chosen = set() if chosen is None else chosen
        group = [(task.hash, 1, 3) for task in tasks]
        self.p._plan_group(group, 20, chosen, set(), 20, {k: ['/' + k] for k in self.torrents}, None)
        return chosen


class GuardTests(GuardCase):
    def test_manifest_and_grace(self):
        plugin = json.loads((ROOT / 'package.v2.json').read_text())['QbOptimizerPlus']
        self.assertEqual(plugin['version'], self.p.plugin_version)
        self.assertIn('v1.12.36', plugin['history'])
        self.assertEqual(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS, 86400)
        self.assertIn('持续命中 24 小时', str(self.p.get_form()))

    def test_semantic_keys(self):
        self.assertTrue(self.p._valid_version_key(['tv', 1, '480i', 'DV', '10', 0, 1]))
        self.assertTrue(self.p._valid_season_key(SEASON))
        for index, invalid in enumerate((['movie', 'TV'], [True, 0, '42', -1], ['4k', '1080P', '1080p\n', None],
                                         ['dv', ''], ['00', '01', '0', 1, '一', '１'], [True, -1, '1'], [False, 0, -1])):
            for value in invalid:
                row = list(episode(1))
                row[index] = value
                self.assertFalse(self.p._valid_version_key(row), row)
                if index in (1, 2, 3, 5):
                    self.assertFalse(self.p._valid_season_key([*row[1:4], row[5]]))
        for row in ([], None, {}, MOVIE[:-1], (*MOVIE, 0, 1)):
            self.assertFalse(self.p._valid_version_key(row))

    def test_invalid_keys_rejected_by_both_persistent_tables(self):
        task = self.auto()
        raw = self.reserve(task)
        entry = self.p._completed_entry(task, None, raw, self.clock.now, local=True)
        self.assertTrue(self.p._valid_completed_entry(entry))
        for field, values in [('keys', [['movie', '42', *MOVIE[2:]]]), ('seasons', [[*SEASON[:3], True]])]:
            self.assertFalse(self.p._valid_in_flight_entry(dict(raw, **{field: values})))
            self.assertFalse(self.p._valid_completed_entry(dict(entry, **{'fallback_' + field: values})))
        self.assertFalse(self.p._valid_completed_entry(dict(entry, tmdbs=[False])))

    def test_clean_miss_requeries_and_error_clears_miss(self):
        task = self.auto()
        history = self.records.pop('a')
        self.prepare()
        self.assertNotIn('a', self.p._content_history_sessions)
        self.assertIn('a', self.p._content_dup_checked)
        self.assertIn('a', self.p._content_history_clean_miss)
        lookup = self.downloads.get_by_hashes.side_effect
        self.downloads.get_by_hashes.side_effect = TimeoutError
        self.prepare(incremental=True)
        self.downloads.get_by_hashes.side_effect = lookup
        self.assertNotIn('a', self.p._content_history_clean_miss)
        self.assertIn('a', self.p._content_dup_unknown)
        history.download_hash = 'b'
        self.records['a'] = history
        self.prepare(incremental=True)
        self.assertNotIn('a', self.p._content_history_sessions)
        self.assertNotIn('a', self.p._content_history_clean_miss)
        self.assertEqual(self.p._content_source_state(task, history, True), 'unknown')
        history.download_hash = 'a'
        self.prepare(incremental=True)
        self.assertIn('a', self.p._content_auto)
        self.assertEqual(self.downloads.get_by_hashes.call_count, 4)

    def test_tagged_persisted_reserved_miss_cannot_be_manual(self):
        self.auto('tag', tags='MoviePilot')
        task = self.auto('old')
        self.p.data['library_dup_state'] = {'qb': {'old': dict(added_on=task.added_on)}}
        self.reserve(self.auto('reserved'))
        self.records.clear()
        self.prepare()
        self.assertEqual(self.p._content_dup_unknown, {'tag', 'old', 'reserved'})
        self.assertTrue(self.p._local_content_unknown)

    def test_empty_active_key_blocks_only_matching_tmdb_and_forces_one_refresh(self):
        empty = self.auto('unknown', name='No resolution', state='downloading')
        same = self.auto('same')
        other = self.auto('other', tmdb=43)
        self.prepare()
        self.assertFalse(self.p._cross_downloader_unknown)
        self.assertEqual(self.p._unknown_content_tmdbs, {42})
        self.assertEqual(self.plan(same, other), {'other'})
        self.assertFalse(self.p._content_start_allowed(self.downloader, same, math.inf))
        self.assertEqual(self.p._last_start_reason, 'local_tmdb_unknown')
        self.assertTrue(self.p._content_start_allowed(self.downloader, other, math.inf))
        with patch.object(self.p, '_refresh_single_content_dup', wraps=self.p._refresh_single_content_dup) as refresh:
            self.assertFalse(self.p._content_start_allowed(self.downloader, empty, math.inf))
            refresh.assert_called_once()
        self.assertEqual(self.p._last_start_reason, 'local_tmdb_unknown')

    def test_zero_tmdb_global_and_manual_exemption(self):
        self.auto('active', state='downloading', tmdb=0)
        automatic = self.auto()
        manual = self.auto('human', username='人')
        self.prepare()
        self.assertTrue(self.p._local_content_unknown)
        self.assertEqual(self.plan(automatic, manual), {'human'})
        self.assertTrue(self.p._content_start_allowed(self.downloader, manual, math.inf))

    def test_skipped_tail_auto_and_manual_and_invalid_progress(self):
        self.auto('manual', progress=.1, username='人')
        self.auto('partial', tmdb=44, progress=.1)
        self.auto('first')
        self.p._content_tail_retry_queue['qb'] = ['first']
        self.prepare()
        self.assertEqual(self.p._local_unknown_tmdbs, {44})
        self.assertFalse(self.p._local_content_unknown)
        self.torrents['manual'].progress = float('nan')
        self.prepare()
        self.assertTrue(self.p._local_content_unknown)

    def test_hit_timeout_and_quota_are_local(self):
        self.auto('partial', tmdb=43, progress=.1)
        self.pack(state='downloading')
        self.p._season_pack_fetches = self.p.MAX_SEASON_PACK_FILE_FETCHES
        with patch.object(self.p, '_content_library_hit', return_value=None):
            self.prepare()
        self.assertEqual(self.p._local_unknown_tmdbs, {42, 43})
        self.assertFalse(self.p._local_content_unknown)
        self.assertEqual(self.p.data['content_dup_active_keys']['qb']['unknown_tmdbs'], [42, 43])

    def test_pack_protection_and_both_restore_gates(self):
        task = self.pack(state='downloading')
        self.prepare()
        self.p._protect_content_pack(task.hash)
        self.assertFalse(self.p._cross_downloader_unknown)
        self.assertEqual(self.p._unknown_content_tmdbs, {42})
        self.p._content_dup_unknown.clear()
        record = dict(added_on=task.added_on, name=task.name, paths=list(self.p._session_paths(task)), files={})
        self.p.data['content_pack_skipped_files'] = {'qb': {task.hash: record}}
        for globally in (False, True):
            self.p._cross_downloader_unknown = globally
            with patch.object(self.p, '_fresh_pack_files') as fresh:
                self.assertFalse(self.p._restore_season_pack_skipped_files(self.downloader, task, {}, math.inf))
                with patch.object(self.p, '_restore_season_pack_skipped_files') as restore:
                    self.p._restore_content_packs(self.downloader, self.torrents, {}, math.inf)
                    restore.assert_not_called()
                fresh.assert_not_called()
        self.p._content_history_sessions.clear()
        self.p._content_keys.clear()
        self.p._content_selected_keys.clear()
        self.p._protect_content_pack(task.hash)
        self.assertTrue(self.p._local_content_unknown)

    def test_magnet_gate_and_metadata_exception(self):
        task = self.auto(size=0, files=[])
        self.auto('peer', state='downloading')
        self.prepare()
        with patch.object(self.p, '_try_start', return_value=True) as start:
            self.assertFalse(self.p._start_guarded(self.downloader, task, metadata=True))
            self.assertEqual(self.p._last_start_reason, 'sibling_dup')
            start.assert_not_called()
            self.p._qb_stop_on_metadata = True
            self.assertTrue(self.p._start_guarded(self.downloader, task, metadata=True))
            start.assert_called_once()

    def test_magnet_without_stop_reserves_before_start(self):
        task = self.auto(size=0, files=[])
        self.prepare()
        with patch.object(self.p, '_try_start', return_value=True):
            self.assertTrue(self.p._start_guarded(self.downloader, task, metadata=True))
        self.assertEqual(self.p.data['content_in_flight_reservations']['qb']['a']['state'], 'started')

    def test_snapshot_validation_ttl_and_owner_exception(self):
        task = self.auto()
        self.p._downloaders = ['qb', 'peer']
        self.p._publish_content_keys('peer', {MOVIE}, {SEASON}, unknown_tmdbs={43},
                                     verified_released=[(MOVIE, 'a', self.clock.now - 1800),
                                                        (MOVIE, 'old', self.clock.now - 1801)])
        peer = self.p.data['content_dup_active_keys']['peer']
        self.assertEqual(len(peer['verified_released_keys']), 1)
        self.assertEqual(self.p._other_content_keys(math.inf), ({MOVIE}, {SEASON}))
        self.assertEqual(self.p._other_unknown_tmdbs, {43})
        self.assertEqual(self.p._other_verified_released[MOVIE], {'a'})
        targets = {MOVIE: [('dest', 'a')]}
        with patch.object(self.p, '_content_dest_exists', return_value=True):
            self.assertTrue(self.p._content_library_hit(task, targets, math.inf, keys={MOVIE}))
            self.clock.sleep(1)
            self.p._other_content_keys(math.inf)
            self.assertFalse(self.p._content_library_hit(task, targets, math.inf, keys={MOVIE}))
        for field, malformed in [('keys', [[*MOVIE[:4], '01']]), ('unexpanded_seasons', [[*SEASON[:3], True]]),
                                 ('unknown_tmdbs', ['42']), ('verified_released_keys', [[MOVIE, 'a', True]]),
                                 ('verified_released_keys', [[['movie', False, *MOVIE[2:]], 'a', 1]])]:
            with patch.dict(peer, {field: malformed}):
                self.p._other_content_keys(math.inf)
                self.assertTrue(self.p._cross_downloader_unknown, field)


class CompletionTests(GuardCase):
    def test_hold_until_expiry_never_stops_or_deletes(self):
        task = self.finish(self.auto('done'))
        other = self.auto()
        self.p._enable_library_dup_auto_delete = True
        self.prepare()
        self.assertNotIn(task.hash, self.p._library_dup_hashes)
        self.assertIn('done', self.p._local_active_holders)
        self.assertTrue(self.p._sibling_conflict_for(other))
        self.clock.sleep(1800)
        self.prepare(incremental=True)
        self.assertTrue(self.p._sibling_conflict_for(other))
        self.clock.sleep(1)
        self.prepare(incremental=True)
        self.assertFalse(self.p._sibling_conflict_for(other))
        self.downloader.stop_torrents.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_no_completion_stamp_handoff_even_if_history_missing_and_no_renewal(self):
        task = self.finish(self.auto('done'), 0)
        self.reserve(task, age=9999)
        self.records.clear()
        now = self.clock.now
        self.prepare()
        entry = self.p.data['content_completed_pending']['qb']['done']
        self.assertEqual(entry['hold_since'], now)
        self.assertEqual(entry['fallback_keys'], [list(MOVIE)])
        self.assertEqual(entry['tmdbs'], [42])
        self.assertNotIn('done', self.p.data['content_in_flight_reservations'].get('qb', {}))
        self.advance(1799)
        self.prepare()
        self.assertEqual(self.p._local_content_keys, {MOVIE})
        self.assertEqual(self.p.data['content_completed_pending']['qb']['done']['hold_since'], now)
        self.advance(2)
        self.prepare()
        self.assertFalse(self.p._local_content_keys)
        self.assertFalse(self.p.data['content_completed_pending']['qb'])

    def test_started_only_fallback_and_different_session(self):
        task = self.finish(self.auto(), self.clock.now + 301)
        sig = self.p._content_reservation_sig(task)
        self.p._started_content_keys['a'] = sig, {MOVIE}
        self.records.clear()
        self.prepare()
        self.assertEqual(self.p._local_content_keys, {MOVIE})
        task.added_on += 2
        self.prepare(incremental=True)
        self.assertFalse(self.p._local_content_keys)

    def test_handoff_failed_write_and_failed_readback_retain_reservation(self):
        task = self.finish(self.auto(), 0)
        raw = self.reserve(task)
        save = self.p.save_data
        for response in (False, True):
            with patch.object(self.p, 'save_data', side_effect=lambda table, data:
                              response if table == 'content_completed_pending' else save(table, data)):
                self.prepare()
                self.assertTrue(self.p._local_content_unknown)
                self.assertEqual(self.p.data['content_in_flight_reservations']['qb']['a'], raw)
                self.assertIn('a', self.p._content_dup_unknown)
        self.prepare()
        self.assertFalse(self.p._local_content_unknown)
        self.assertNotIn('a', self.p.data['content_in_flight_reservations'].get('qb', {}))

    def test_success_same_owner_checks_fuse_and_publishes_verified_release(self):
        self.finish(self.auto('AbC'))
        self.auto('candidate')
        row = self.library_file(download_hash='aBc')
        with patch.object(self.p, '_content_library_hit', wraps=self.p._content_library_hit) as hits:
            self.assertEqual(self.prepare(), {'candidate'})
        self.assertTrue(any(call.kwargs.get('include_self') and call.kwargs.get('fresh') for call in hits.call_args_list))
        self.assertTrue(self.p._dest_exists_cache[row.dest])
        self.assertFalse(self.p._local_content_keys)
        evidence = self.p.data['content_dup_active_keys']['qb']['verified_released_keys']
        self.assertEqual(evidence, [[list(MOVIE), 'abc', self.clock.now]])

    def test_failure_releases_only_one_episode_and_success_overrides_failure(self):
        self.finish(self.pack())
        row = self.row('Show.S01E01.mkv', type='tv', tmdbid=42, download_hash='pack', status=0, dest='')
        self.rows.append(row)
        self.prepare()
        self.assertEqual(self.p._local_content_keys, {episode(2)})
        self.rows.append(self.row('Show.S01E01.mkv', type='tv', tmdbid=42, download_hash='pack', status=1))
        self.prepare(incremental=True)
        self.assertEqual(self.p._local_content_keys, {episode(1), episode(2)})
        self.assertFalse(self.p.data['content_dup_active_keys']['qb']['verified_released_keys'])

    def test_unexpanded_season_never_releases_partial(self):
        self.finish(self.pack())
        self.files['pack'][0].name = 'unparseable.mkv'
        self.rows.append(self.row('Show.S01E01.mkv', type='tv', tmdbid=42, download_hash='pack', status=False))
        with patch.object(self.p, '_query_completed_transfers') as query:
            self.prepare()
            query.assert_not_called()
        self.assertEqual(self.p._local_unexpanded_seasons, {SEASON})

    def test_row_status_time_path_and_identity_conflicts(self):
        task = self.finish(self.pack())
        defaults = dict(download_hash='pack', tmdbid=42, type='tv', dest='', status=False,
                        src='Show.S01E01.2160p.SDR.mkv', ts=task.added_on)
        def match(**kwargs):
            row = self.row('unused', **(defaults | kwargs))
            return self.p._completed_row_keys(task, row, {episode(1), episode(2)})
        self.assertEqual(match(), {episode(1)})
        for fields in (dict(status=1.0), dict(status='0'), dict(status=2), dict(ts=0), dict(ts=task.added_on - .1),
                       dict(tmdbid=True), dict(tmdbid=9), dict(type='movie'), dict(src=''), dict(src='Show.S01E01.nfo'),
                       dict(src='Show.S01E01.srt'), dict(dest='Show.S01E02.mkv'), dict(dest='Show.S02E01.mkv'),
                       dict(seasons='S00'), dict(episodes='E02'), dict(episodes='E01', episode=2),
                       dict(dest='Show.1080p.mkv'), dict(resolution='720p'), dict(video_effect='DV'),
                       dict(dest='Show.HDR.mkv'), dict(src='Show.S01E01.HDR.DV.mkv'), dict(part=2),
                       dict(src='Show.mkv'), dict(src='Show.S01.mkv')):
            self.assertFalse(match(**fields), fields)
        self.assertEqual(match(src='', src_fileitem={'path': 'Show.S01E01-E02.mkv'}), {episode(1), episode(2)})
        task.added_on = False
        self.assertFalse(match())

    def test_part_conflicts_and_missing_effect_not_assumed_sdr(self):
        task = self.finish(self.pack())
        keys = {episode(1, '1'), episode(1, '2')}
        row = self.row('Show.S01E01.Part1.mkv', type='tv', tmdbid=42, status=False)
        self.assertEqual(self.p._completed_row_keys(task, row, keys), {episode(1, '1')})
        row.part = '2'
        self.assertFalse(self.p._completed_row_keys(task, row, keys))
        row.src = 'Show.S01E01.Part2.mkv'
        self.assertFalse(self.p._completed_row_keys(task, row, keys))
        row.part = None
        row.src = row.dest = 'Show.S01E01.mkv'
        self.assertFalse(self.p._completed_row_keys(task, row, keys))
        hdr = ('tv', 42, '2160p', 'HDR', '', 1, 1)
        self.assertEqual(self.p._completed_row_keys(task, row, {hdr}), {hdr})
        row.effect = 'SDR'
        self.assertFalse(self.p._completed_row_keys(task, row, {hdr}))

    def test_managed_destination_requires_canonical_media_path(self):
        root = str(self.library)
        path = root + '/a.mkv'
        valid = self.p._validated_managed_dest
        self.assertEqual(valid(dict(dest=path, dest_fileitem=json.dumps(dict(path=path)))), path)
        self.assertEqual(valid(dict(dest_fileitem=dict(path=path))), path)
        self.assertIsNone(valid(dict(dest=path, dest_fileitem=dict(path=root + '/b.mkv'))))
        for dest in (root, root + '2/a.mkv', 'a.mkv', '', None, root + '/a.srt', root + '/a.nfo',
                     root + '/a//b.mkv', root + '/a/../b.mkv', root + '/./b.mkv', root + '/a\\b.mkv',
                     root + '/x\x00.mkv', '/' + path):
            self.assertIsNone(valid(dict(dest=dest)), dest)

    def test_all_successes_require_confirmed_absence(self):
        self.finish(self.auto())
        rows = [self.row('Movie.mkv', tmdbid=42, type='movie', download_hash='a', dest=str(self.library / name))
                for name in ('first.mkv', 'second.mkv')]
        self.rows.extend(rows)
        with patch.object(self.p, '_content_library_hit', return_value=False), \
                patch.object(self.p, '_content_dest_exists', side_effect=lambda dest, *a, **kw: dest == rows[0].dest):
            self.prepare()
            self.assertEqual(self.p._local_content_keys, {MOVIE})
        with patch.object(self.p, '_content_library_hit', return_value=None), \
                patch.object(self.p, '_content_dest_exists') as check:
            self.prepare()
            check.assert_not_called()
            self.assertEqual(self.p._local_content_keys, {MOVIE})
        with patch.object(self.p, '_content_library_hit', return_value=False), \
                patch.object(self.p, '_content_dest_exists', return_value=False) as check:
            self.prepare()
            self.assertEqual(check.call_count, 2)
            self.assertFalse(self.p._local_content_keys)
            rows[0].dest = '/outside/a.mkv'
            self.prepare()
            self.assertEqual(self.p._local_content_keys, {MOVIE})

    def test_query_failure_preserves_completed_and_retries_incrementally(self):
        self.finish(self.auto())
        self.rows.append(self.row('Movie.mkv', tmdbid=42, type='movie', download_hash='a', status=False))
        with patch.object(self.p, '_content_transfer_targets', return_value=None):
            self.prepare()
        self.assertEqual(self.p._local_content_keys, {MOVIE})
        self.assertEqual(self.p._pending_release_refresh_tmdbs, {42})
        self.assertEqual(self.p._local_unknown_tmdbs, {42})
        self.prepare(incremental=True)
        self.assertFalse(self.p._local_content_keys)
        self.assertFalse(self.p._pending_release_refresh_tmdbs)

    def test_release_refresh_peer_delta_and_verified_symmetric_difference(self):
        self.p._downloaders = ['qb', 'peer']
        task = self.auto()
        self.p._publish_content_keys('peer', {MOVIE}, {(43, '1080p', 'HDR', 0)}, unknown_tmdbs={44})
        self.prepare()
        self.library_file(download_hash=task.hash)
        self.p._publish_content_keys('peer', [], verified_released=[(MOVIE, 'a', self.clock.now)])
        with patch.object(self.p, '_content_transfer_targets', wraps=self.p._content_transfer_targets) as query:
            self.assertEqual(self.prepare(incremental=True), {'a'})
            self.assertEqual(query.call_args.args[0], {42, 43, 44})
        self.p._publish_content_keys('peer', [])
        self.assertFalse(self.prepare(incremental=True))

    def test_global_recovery_failed_full_refresh_persists(self):
        self.auto()
        self.auto('other', tmdb=51)
        self.p._downloaders = ['qb', 'peer']
        self.p._publish_content_keys('peer', [], unknown=True)
        self.prepare()
        self.p._publish_content_keys('peer', [])
        with patch.object(self.p, '_content_transfer_targets', return_value=None) as query:
            self.prepare(incremental=True)
            self.assertTrue(self.p._pending_full_library_refresh)
            self.assertTrue(self.p._local_content_unknown)
            self.assertEqual(query.call_args.args[0], {42, 51})
        self.prepare(incremental=True)
        self.assertFalse(self.p._pending_full_library_refresh)
        self.assertFalse(self.p._local_content_unknown)

    def test_released_local_holder_refreshes_stale_negative_dest(self):
        self.auto('holder', state='downloading')
        self.auto()
        row = self.library_file()
        path = self.library / 'Knot.2021.4K.mkv'
        path.unlink()
        self.prepare()
        self.assertIs(self.p._dest_exists_cache[row.dest], False)
        self.torrents.pop('holder')
        path.touch()
        self.assertEqual(self.prepare(incremental=True), {'a'})

    def test_disappeared_completed_unknown_tmdb_requires_full_refresh(self):
        self.auto()
        self.prepare()
        self.p.data['content_completed_pending'] = {'qb': {'gone': dict(
            sig=['gone', self.clock.now, 'name', [''] * 4], hold_since=self.clock.now,
            tmdbs=[], fallback_keys=[], fallback_seasons=[])}}
        with patch.object(self.p, '_content_transfer_targets', return_value=None):
            self.prepare(incremental=True)
            self.assertTrue(self.p._pending_full_library_refresh)
            self.assertTrue(self.p._local_content_unknown)

    def test_reservation_expiry_invalidates_cached_result(self):
        self.reserve(self.auto('holder'), age=299)
        self.auto()
        self.prepare()
        self.library_file()
        self.clock.sleep(1)
        self.assertEqual(self.prepare(incremental=True), {'a', 'holder'})


class PausedPackTests(GuardCase):
    def test_fresh_epoch_refetches_cached_partial_only(self):
        task = self.pack()
        self.p._get_torrent_files(self.downloader, task.hash)
        self.files['pack'][0].progress = 0
        self.files['pack'][1].progress = .5
        self.prepare()
        self.assertEqual(self.p._local_content_keys, {episode(2)})
        self.assertEqual(self.qbc.torrents_files.call_count, 2)
        epoch = self.p._pack_fresh_epoch
        self.p._refresh_single_content_dup(self.downloader, task, math.inf)
        self.assertEqual(epoch, self.p._pack_fresh_epoch)
        self.files['pack'][0].progress = .5
        self.prepare(incremental=True)
        self.assertEqual(epoch + 1, self.p._pack_fresh_epoch)
        self.assertEqual(self.p._local_content_keys, {episode(1), episode(2)})

    def test_quick_or_no_quota_does_not_trust_old_progress(self):
        task = self.pack()
        self.p._get_torrent_files(self.downloader, task.hash)
        self.p._quick_mode = True
        self.prepare()
        self.assertEqual(self.p._local_content_keys, {episode(1), episode(2)})
        self.p._quick_mode = False
        self.p._season_pack_fetches = self.p.MAX_SEASON_PACK_FILE_FETCHES
        self.prepare(incremental=True)
        self.assertEqual(self.p._local_content_keys, {episode(1), episode(2)})
        self.qbc.torrents_files.assert_called_once()

    def test_invalid_progress_identity_or_selection_keeps_all(self):
        task = self.pack()
        version = self.p._season_pack_version(self.records['pack'], task.name)
        files = self.p._get_torrent_files(self.downloader, task.hash)
        selected = {episode(1), episode(2)}
        held = self.p._paused_pack_held_keys
        self.assertEqual(held(task, version, selected, files, fresh_files_ok=True), {episode(1)})
        self.assertEqual(held(task, version, selected, files, fresh_files_ok=False), selected)
        self.assertEqual(held(task, None, selected, files, fresh_files_ok=True), selected)
        for field, value in [('identity_known', False), ('progress', float('nan')), ('priority', 0)]:
            with patch.object(files[1], field, value):
                self.assertEqual(held(task, version, selected, files, fresh_files_ok=True), selected)

    def test_rpc_progress_only_syncs_both_directions_and_failure(self):
        task = self.pack()
        self.p._get_torrent_files(self.downloader, task.hash)
        self.prepare()
        self.files['pack'][0].progress = 0
        self.p._get_torrent_files(self.downloader, task.hash, force_refresh=True)
        self.assertFalse(self.p._local_content_owners)
        self.assertNotIn('pack', self.p._content_holder_ranks)
        self.files['pack'][1].progress = .1
        self.p._fresh_pack_files(self.downloader, task, math.inf)
        self.assertEqual(self.p._active_content_keys, {episode(2)})
        self.qbc.torrents_files.side_effect = TimeoutError
        self.p._get_torrent_files(self.downloader, task.hash, force_refresh=True)
        self.assertNotIn('pack', self.p._pack_files_fresh_epoch)
        self.assertEqual(self.p._active_content_keys, {episode(1), episode(2)})

    def test_active_and_reserved_hold_all_episodes(self):
        for key in ('active', 'reserved'):
            task = self.pack(key, state='downloading' if key == 'active' else 'stoppedDL')
            self.p._get_torrent_files(self.downloader, key)
            if key == 'reserved':
                self.reserve(task, (episode(1), episode(2)), age=4000)
        self.prepare()
        for key in self.torrents:
            self.p._get_torrent_files(self.downloader, key, force_refresh=True)
        self.assertEqual(self.p._local_content_owners[episode(2)], {'active', 'reserved'})

    def test_rollback_new_files_recompute_despite_same_pending_generation(self):
        task = self.pack()
        self.p._get_torrent_files(self.downloader, task.hash)
        self.prepare()
        claim = self.p._content_claim(task)
        self.assertTrue(self.p._save_content_reservation(claim, 'pending'))
        self.p._reserve_content(task, claim)
        self.files['pack'][0].progress = 0
        self.files['pack'][1].progress = .2
        self.p._get_torrent_files(self.downloader, task.hash, force_refresh=True)
        self.assertEqual(self.p._local_content_keys, {episode(1), episode(2)})
        self.p._release_content_reservation(claim)
        self.assertEqual(self.p._local_content_keys, {episode(2)})
        self.assertNotIn('pack', self.p._local_active_holders)

    def test_rollback_other_generation_and_same_files_restore_previous(self):
        task = self.pack()
        self.p._get_torrent_files(self.downloader, task.hash)
        self.prepare()
        for changed in (False, True):
            claim = self.p._content_claim(task)
            self.p._reserve_content(task, claim)
            if changed:
                self.p._content_in_flight_reservations['pack'] = self.reserve(task, (episode(1),))
                self.files['pack'][1].progress = .4
                self.p._get_torrent_files(self.downloader, task.hash, force_refresh=True)
            with patch.object(self.p, '_sync_paused_pack_holder') as sync:
                self.p._release_content_reservation(claim)
                sync.assert_not_called()
            self.assertEqual(self.p._local_content_keys, {episode(1)})

    def test_rollback_changed_files_restores_movie_episode_unexpanded_and_active(self):
        movie = self.auto('movie', progress=.2)
        single = self.auto('single', name='Show.S01E03.2160p', kind='tv', progress=.2)
        active = self.pack('active', state='downloading')
        cold = self.pack('cold')
        self.p._quick_mode = True
        self.prepare()
        self.assertIn('cold', self.p._content_unexpanded_seasons)
        for task in (movie, single, active, cold):
            claim = self.p._content_claim(task)
            self.p._reserve_content(task, claim)
            previous = claim['previous']
            self.p._get_torrent_files(self.downloader, task.hash, force_refresh=True)
            self.p._release_content_reservation(claim)
            self.assertEqual(self.p._content_holder_ranks.get(task.hash), previous[2])
            self.assertEqual(task.hash in self.p._local_active_holders, previous[3])
            self.assertTrue(all(task.hash in self.p._local_content_owners[k] for k in previous[0]))
            self.assertTrue(all(task.hash in self.p._local_season_owners[s] for s in previous[1]))

    def test_tarjan_all_components_and_deep_chain(self):
        graph = {'a': {'b'}, 'b': {'a', 'c'}, 'c': {'d'}, 'd': {'c'}, 'alone': set()}
        self.assertCountEqual(list(self.p._paused_components(graph)), [{'a', 'b'}, {'c', 'd'}, {'alone'}])
        chain = {i: {i + 1} for i in range(1500)}
        chain[1500] = {0}
        self.assertEqual(list(self.p._paused_components(chain)), [set(chain)])

    def test_only_highest_in_full_component_wins_and_external_blocker_vetoes(self):
        tasks = [self.pack(key, progress=progress) for key, progress in [('a', .7), ('b', .4), ('c', .2)]]
        for key, files in [('a', ('01', '03-E04')), ('b', ('03', '05-E06')), ('c', ('05', '01-E02'))]:
            self.files[key] = [self.file('Show.S01E' + number + '.mkv', progress=.2 if i == 0 else 0)
                               for i, number in enumerate(files)]
        self.prepare()
        a, b, c = tasks
        self.assertTrue(self.p._key_blocked_by_sibling(a, episode(3)))
        self.assertTrue(self.p._sibling_conflict_for(b))
        self.assertTrue(self.p._sibling_conflict_for(c))
        self.assertFalse(self.p._sibling_conflict_for(a))
        self.assertEqual(self.plan(*tasks), {'a'})
        self.p._other_active_keys.add(episode(3))
        self.assertTrue(self.p._sibling_conflict_for(a))

    def test_no_cycle_lower_holder_still_blocks_unheld_conflict(self):
        a, b = self.pack('a', progress=.8), self.pack('b', progress=.2)
        self.files['a'][1].name = 'Show.S01E02-E03.mkv'
        self.files['b'] = [self.file('Show.S01E02.mkv', progress=.1)]
        self.prepare()
        self.assertTrue(self.p._sibling_conflict_for(a))
        self.assertEqual(self.plan(a, b), {'b'})

    def test_predict_only_cached_true_and_planning_chosen_uses_trimmed_keys(self):
        task = self.pack()
        other = self.auto('other', name='Show.S01E02.2160p', kind='tv')
        self.prepare()
        self.p._content_targets[episode(2)] = [('cached', 'foreign')]
        with patch.object(self.p, '_content_dest_exists', side_effect=AssertionError), \
                patch.object(self.p, '_bounded_rpc', side_effect=AssertionError):
            self.assertEqual(self.p._predict_post_trim_keys(task)[0], {episode(1), episode(2)})
            self.p._dest_exists_cache['cached'] = True
            self.assertEqual(self.p._predict_post_trim_keys(task)[0], {episode(1)})
            self.assertEqual(self.plan(other, chosen={'pack'}), {'pack', 'other'})
            self.assertEqual(self.plan(task, other), {'pack', 'other'})


class PeerTests(GuardCase):
    def test_remote_partial_only_positive_files_unless_reserved(self):
        task = self.pack()
        self.assertEqual(self.probe(), ({episode(1)}, set()))
        self.reserve(task, (episode(1), episode(2)), name='peer', age=5000)
        self.assertEqual(self.probe(), ({episode(1), episode(2)}, set()))
        self.assertFalse(self.p._files_cache)

    def test_remote_empty_reservation_expiry_and_malformed(self):
        task = self.auto()
        raw = self.reserve(task, name='peer', age=119, state='pending')
        self.assertEqual(self.probe(), ({MOVIE}, set()))
        self.clock.sleep(1)
        self.assertEqual(self.probe(), (set(), set()))
        raw['state'] = 'started'
        self.assertEqual(self.probe(), ({MOVIE}, set()))
        self.clock.sleep(180)
        self.assertEqual(self.probe(), (set(), set()))
        raw['keys'][0][1] = '42'
        self.assertIsNone(self.probe())

    def test_remote_completed_no_timestamp_retains_old_reservation(self):
        task = self.finish(self.auto(), 0)
        self.reserve(task, name='peer', age=3600)
        self.records.clear()
        before = deepcopy(self.p.data)
        self.assertEqual(self.probe(), ({MOVIE}, set()))
        self.assertEqual(self.p.data, before)

    def test_remote_completed_pending_fallback_expires_and_bad_row_fails_closed(self):
        task = self.finish(self.auto(), 0)
        raw = self.reserve(task, name='peer')
        entry = self.p._completed_entry(task, None, raw, self.clock.now, local=False)
        self.p.data['content_completed_pending'] = {'peer': {'a': entry}}
        self.p.data.pop('content_in_flight_reservations')
        self.records.clear()
        self.assertEqual(self.probe(), ({MOVIE}, set()))
        self.clock.sleep(1801)
        self.assertEqual(self.probe(), (set(), set()))
        entry['tmdbs'] = ['42']
        self.assertIsNone(self.probe())

    def test_remote_completion_verification_and_unknown_propagate(self):
        self.finish(self.auto('done'))
        self.library_file(download_hash='Done')
        self.auto('empty', name='Empty', state='downloading', tmdb=49)
        self.p._downloaders = ['qb', 'peer']
        self.p._resolve_qb_downloader_by_name = Mock(return_value=self.downloader)
        self.assertEqual(self.p._other_content_keys(math.inf), (set(), set()))
        self.assertEqual(self.p._other_unknown_tmdbs, {49})
        self.assertEqual(self.p._other_verified_released[MOVIE], {'done'})
        snapshot = self.p.data['content_dup_active_keys']['peer']
        self.assertEqual(snapshot['unknown_tmdbs'], [49])
        self.assertEqual(snapshot['verified_released_keys'], [[list(MOVIE), 'done', self.clock.now]])


class CompletedQueryTests(GuardCase):
    def model(self):
        class CompletedTransfer(declarative_base()):
            __tablename__ = 'completed_transfer'
            id = sa.Column(sa.Integer, primary_key=True)
            download_hash = sa.Column(sa.String)
            status = sa.Column(sa.Integer)
            dest = sa.Column(sa.String)
            src = sa.Column(sa.String)
            tmdbid = sa.Column(sa.Integer)
            type = sa.Column(sa.String)
            ts = sa.Column(sa.Float)

        self.modules['app.db.models.transferhistory'].TransferHistory = CompletedTransfer
        return CompletedTransfer

    def sqlite(self):
        model = self.model()
        engine = sa.create_engine('sqlite://', poolclass=sa.pool.StaticPool,
                                  connect_args={'check_same_thread': False})
        self.addCleanup(engine.dispose)
        model.metadata.create_all(engine)
        with Session(engine) as session:
            session.add_all([model(download_hash='AbC', status=0, dest='', src='Movie.mkv', tmdbid=42,
                                   type='movie', ts=self.clock.now),
                             model(download_hash='ABC', status=1, dest=None),
                             model(download_hash='zzz', status=0, dest=''),
                             model(download_hash='unrelated', status=1, dest='/other.mkv')])
            session.commit()
        self.modules['app.db'].ScopedSession = lambda: Session(engine)
        statements = []

        @sa.event.listens_for(engine, 'before_cursor_execute')
        def record(connection, cursor, statement, params, context, many):
            statements.append(statement)
            if statement.startswith('SELECT'):
                self.clock.sleep(1)

        return engine, statements

    def test_empty_no_rpc_or_session_and_mock_mixed_case(self):
        with patch.object(self.p, '_bounded_rpc') as rpc:
            self.assertEqual(self.p._query_completed_transfers([]), {})
            rpc.assert_not_called()
            self.modules['app.db'].ScopedSession.assert_not_called()
        self.rows.extend([self.row('a', download_hash='AbC'), self.row('b', download_hash='junk')])
        self.assertEqual(self.p._query_completed_transfers(['ABC']), {'abc': self.rows[:1]})

    def test_sqlite_explicit_read_transaction_one_rpc_and_failure_row_matches(self):
        _, statements = self.sqlite()
        hashes = ['abc', 'zzz', *map(str, range(399))]
        with patch.object(self.p, '_bounded_rpc', wraps=self.p._bounded_rpc) as rpc:
            rows = self.p._query_completed_transfers(hashes)
            rpc.assert_called_once()
        self.assertEqual([sql.split()[0] for sql in statements], ['BEGIN', 'SELECT', 'SELECT'])
        self.assertEqual(set(rows), {'abc', 'zzz'})
        self.assertEqual([r.status for r in rows['abc']], [0, 1])
        task = self.finish(self.auto('abc'))
        self.assertEqual(self.p._completed_row_keys(task, rows['abc'][0], {MOVIE}), {MOVIE})
        self.assertIn('lower(completed_transfer.download_hash) IN', statements[-1])

    def test_sqlite_timeout_between_batches_and_after_last_batch(self):
        _, statements = self.sqlite()
        # 让模拟时钟仅在 SQL 执行时推进，避免工作线程尚未结束就复用内存库连接。
        self.p._bounded_rpc = lambda fn, deadline: fn()
        for budget in (1, 2):
            statements.clear()
            self.assertIsNone(self.p._query_completed_transfers(['abc', *map(str, range(400))],
                                                                self.clock.now + budget))
            self.assertEqual(len(statements), budget + 1)

    def test_sqlite_second_batch_failure_discards_first(self):
        engine, statements = self.sqlite()

        @sa.event.listens_for(engine, 'before_cursor_execute')
        def fail(connection, cursor, statement, params, context, many):
            if len(statements) == 3:
                raise RuntimeError('second batch')

        self.assertIsNone(self.p._query_completed_transfers(['abc', *map(str, range(400))]))
        self.assertEqual(len(statements), 3)

    def test_postgres_offline_compile_repeatable_read_readonly_and_batch_size(self):
        self.model()
        engine = MagicMock(url='postgresql://offline/test')
        engine.dialect.name = 'postgresql'
        self.modules['app.db'].ScopedSession = lambda: Session(bind=engine)
        statements = []

        def compile_query(query):
            statements.append(query.statement.compile(dialect=postgresql.dialect()))
            return []

        with patch.object(Query, 'all', autospec=True, side_effect=compile_query):
            self.assertEqual(self.p._query_completed_transfers(set(map(str, range(5001)))), {})
        engine.connect.assert_called_once()
        engine.connect.return_value.execution_options.assert_called_once_with(
            isolation_level='REPEATABLE READ', postgresql_readonly=True)
        self.assertEqual([len(next(iter(stmt.params.values()))) for stmt in statements], [5000, 1])
        for stmt in statements:
            where = str(stmt).split('WHERE')[1]
            self.assertIn('lower(completed_transfer.download_hash) IN', where)
            self.assertNotIn('status', where)
            self.assertNotIn('dest', where)


class StaleSpoolTests(SpoolCase):
    def stale(self, **fields):
        self.sample(20, **(dict(sampled_at=self.clock.now - 61) | fields))
        self.p._refresh_spool()

    def test_new_healthy_observation_interrupts_consecutive_unavailability(self):
        self.p._refresh_spool()
        self.clock.sleep(120)
        self.stale(rejected_total=7)
        self.assertFalse(self.state['frozen'])
        self.assertEqual(self.state['unavailable_samples'], 1)
        self.assertEqual(self.state['unavailable_last_at'], self.clock.now)
        self.assertEqual(self.state['stale_rejects'], 7)
        self.assertNotIn('sampled_at', self.state)
        self.assertEqual(self.p._spool_admit_bytes, 0)
        self.clock.sleep(60)
        self.p._refresh_spool()
        self.assertTrue(self.state['frozen'])
        self.assertEqual(self.state['freeze_reason'], 'sample_unavailable')

    def test_stale_baseline_counter_or_timestamp_change_is_pressure(self):
        for fields in (dict(rejected_total=8), dict(rejected_total=6),
                       dict(last_rejected_at=self.clock.now - 1), dict(last_enospc_at=self.clock.now - 1)):
            self.p.data.clear()
            self.stale(rejected_total=7)
            self.clock.sleep(120)
            self.stale(**(dict(rejected_total=7) | fields))
            self.assertTrue(self.state['frozen'], fields)

    def test_strict_validation_before_stale_reset(self):
        invalid = [dict(sampled_at=True), dict(sampled_at=0), dict(complete=1), dict(current_used=False),
                   dict(used_bytes=-1), dict(max_bytes=0), dict(max_bytes=1.5), dict(max_bytes='300'),
                   dict(rejected_total=True), dict(rejected_total='0'), dict(rejection_count=0.0),
                   dict(admission_rejected=0), dict(frozen=0), dict(guard_frozen=None),
                   dict(last_rejected_at=False), dict(last_enospc_at=True), dict(last_rejected_at='0'),
                   dict(last_enospc_at='invalid'), dict(in_flight_completing=-1), dict(in_flight_completing=True),
                   dict(in_flight_completing='0'), dict(admission_rejected=True), dict(frozen=True),
                   dict(guard_frozen=True), dict(current_used=10**14)]
        for fields in invalid:
            self.p.data.clear()
            self.stale()
            self.clock.sleep(120)
            self.stale(**fields)
            self.assertTrue(self.state['frozen'], fields)

    def test_no_reject_sentinels_and_read_only_never_mutates(self):
        for value in (0, 0.0, None, ''):
            self.p.data.clear()
            self.stale(last_enospc_at=value, last_rejected_at=value)
            self.assertEqual(self.state['stale_reject_ts'], 0)
            self.clock.sleep(120)
            self.sample(20, sampled_at=self.clock.now - 61)
            before = deepcopy(self.p.data)
            with patch.object(self.p, 'save_data') as save:
                self.assertEqual(self.p._refresh_spool(read_only=True), 0)
                save.assert_not_called()
            self.assertEqual(self.p.data, before)

    def test_fresh_success_clears_stale_only_baselines(self):
        self.stale(rejected_total=7)
        self.sample(20, rejected_total=7)
        self.p._refresh_spool()
        self.assertEqual(self.state['sampled_at'], self.clock.now)
        self.assertNotIn('stale_rejects', self.state)
        self.assertNotIn('stale_reject_ts', self.state)
        self.assertNotIn('unavailable_samples', self.state)

    def test_last_sample_and_reject_timestamp_regression_and_missing_counter(self):
        self.sample(20, rejected_total=7)
        self.p._refresh_spool()
        stamp = self.clock.now
        self.clock.sleep(120)
        self.stale(rejected_total=7, sampled_at=stamp - 1)
        self.clock.sleep(120)
        self.stale()
        self.assertTrue(self.state['frozen'])
        self.assertEqual(self.state['sampled_at'], stamp)
        self.p.data.clear()
        self.stale(last_rejected_at=self.clock.now + 301)
        self.assertNotIn('stale_reject_ts', self.state)
        self.clock.sleep(120)
        self.stale(last_enospc_at=self.clock.now - 10)
        self.assertTrue(self.state['frozen'])

    def test_stale_reject_baseline_monotonic_and_strictly_newer_sample_required(self):
        self.p.data['spool_backpressure_state'] = {'qb': dict(stale_reject_ts=self.clock.now - 100,
                                                               unavailable_samples=1,
                                                               unavailable_last_at=self.clock.now - 120)}
        self.stale(last_rejected_at=self.clock.now - 101)
        self.assertTrue(self.state['frozen'])
        self.p.data.clear()
        self.stale()
        first = self.clock.now
        self.clock.sleep(120)
        self.stale(sampled_at=first)
        self.assertTrue(self.state['frozen'])


class BoundaryTests(GuardCase):
    def test_empty_magnet_and_unknown_both_fail_without_backoff(self):
        task = self.auto(size=0, files=[], name='Movie')
        self.prepare()
        with patch.object(self.p, '_try_start') as start:
            self.assertFalse(self.p._start_guarded(self.downloader, task, metadata=True))
            self.assertEqual(self.p._last_start_reason, 'local_tmdb_unknown')
            self.p._defer_new(task, self.p._last_start_reason)
            self.assertNotIn(task.hash, self.p._backoff_entries())
            start.assert_not_called()

    def test_incremental_publish_keeps_unknown_and_verified_metadata(self):
        task = self.auto(tmdb=45)
        self.auto('unknown', name='Empty', state='downloading', tmdb=43)
        self.finish(self.auto('complete'))
        self.library_file(download_hash='complete')
        self.prepare()
        with patch.object(self.p, '_try_start', return_value=True):
            self.assertTrue(self.p._start_guarded(self.downloader, task))
        row = self.p.data['content_dup_active_keys']['qb']
        self.assertEqual(row['unknown_tmdbs'], [43])
        self.assertEqual(row['verified_released_keys'], [[list(MOVIE), 'complete', self.clock.now]])
        self.assertEqual(row['keys'], [['movie', 45, '2160p', 'SDR', '']])

    def test_local_unknown_clears_only_after_refresh(self):
        self.auto('candidate')
        self.auto('missing', name='Empty', progress=.2)
        self.prepare()
        self.library_file()
        self.torrents.pop('missing')
        with patch.object(self.p, '_content_transfer_targets', return_value=None):
            self.prepare(incremental=True)
            self.assertEqual(self.p._local_unknown_tmdbs, {42})
        self.assertEqual(self.prepare(incremental=True), {'candidate'})

    def test_local_exclusion_moved_shell_yield_change_force_refresh(self):
        for name in ('excluded', 'moved', 'yield', 'session'):
            self.auto(name, tmdb=40 + len(self.torrents), progress=.2)
        self.prepare()
        self.torrents['excluded'].tags = 'keep'
        self.p._moved_shells['moved'] = self.torrents['moved']
        self.p.data['slow_hard_cooldown'] = {'qb': {'yield': dict(added_on=self.torrents['yield'].added_on,
                                                                until=self.clock.now + 600)}}
        self.torrents['session'].added_on += 1
        with patch.object(self.p, '_content_transfer_targets', wraps=self.p._content_transfer_targets) as query:
            self.prepare(incremental=True)
            self.assertEqual(query.call_args.args[0], {40, 41, 42, 43})

    def test_progress_shrink_refreshes_library_even_when_file_identity_same(self):
        task = self.pack(file_progress=(.2, .1))
        self.p._get_torrent_files(self.downloader, task.hash)
        self.auto('single', name='Show.S01E02.2160p', kind='tv')
        self.prepare()
        self.library_file('Show.S01E02.2160p.mkv', type='tv')
        self.files['pack'][1].progress = 0
        self.assertEqual(self.prepare(incremental=True), {'single'})
        self.assertEqual(self.p._local_content_keys, {episode(1)})

    def test_completion_query_order_and_high_priority_pack(self):
        self.finish(self.pack('done'))
        self.pack('other')
        self.auto('single', name='Show.S01E01.2160p', kind='tv')
        self.p._season_pack_fetches = self.p.MAX_SEASON_PACK_FILE_FETCHES - 1
        order = []

        def track(method):
            original = getattr(self.p, method)
            def call(*args, **kwargs):
                order.append(method)
                return original(*args, **kwargs)
            return call

        for method in ('_cache_mp_sources', '_other_content_keys', '_query_completed_transfers',
                       '_content_transfer_targets', '_reconcile_in_flight_reservations'):
            setattr(self.p, method, track(method))
        self.prepare()
        self.assertEqual(order, ['_cache_mp_sources', '_other_content_keys', '_query_completed_transfers',
                                 '_content_transfer_targets', '_reconcile_in_flight_reservations'])
        self.qbc.torrents_files.assert_called_once_with(torrent_hash='done')
        self.assertIn('other', self.p._content_dup_unknown)
        self.assertIn('done', self.p._local_active_holders)

    def test_expiry_and_completion_marker_change_refresh_library(self):
        self.finish(self.auto('done'))
        self.auto()
        self.prepare()
        with patch.object(self.p, '_content_transfer_targets', wraps=self.p._content_transfer_targets) as query:
            self.prepare(incremental=True)
            query.assert_not_called()
            self.clock.sleep(1801)
            self.library_file()
            self.assertEqual(self.prepare(incremental=True), {'a'})
            self.assertEqual(query.call_args.args[0], {42})

    def test_completion_fallback_does_not_release_on_unconfirmed_source(self):
        self.reserve(self.finish(self.auto(), 0))
        self.records.clear()
        self.rows.append(self.row('Movie.mkv', tmdbid=42, type='movie', download_hash='a', status=False))
        self.prepare()
        self.assertEqual(self.p._local_content_keys, {MOVIE})

    def test_remote_probe_metadata_is_reset_before_refresh(self):
        self.p._downloaders = ['qb', 'peer']
        self.p._last_probe_unknown_tmdbs['peer'] = {42}
        self.p._last_probe_verified_released['peer'] = [(MOVIE, 'old', self.clock.now)]
        with patch.object(self.p, '_probe_content_keys', return_value=(set(), set())):
            self.p._other_content_keys(math.inf)
        self.assertFalse(self.p._other_verified_released)
        self.assertFalse(self.p._other_unknown_tmdbs)

    def test_non_scc_lower_blocker_vetoes_winner(self):
        a = self.pack('a', progress=.8)
        self.pack('b', progress=.5)
        self.pack('c', progress=.2)
        self.files['a'] = [self.file('Show.S01E01.mkv', progress=.1), self.file('Show.S01E03-E05.mkv')]
        self.files['b'] = [self.file('Show.S01E03.mkv', progress=.1), self.file('Show.S01E01-E02.mkv')]
        self.files['c'] = [self.file('Show.S01E05.mkv', progress=.1)]
        self.prepare()
        self.assertTrue(self.p._sibling_conflict_for(a))
        self.assertNotIn('a', self.plan(a))
        self.torrents.pop('c')
        self.prepare(incremental=True)
        self.assertFalse(self.p._sibling_conflict_for(a))

    def test_progress_changed_during_noop_restore_syncs_owners(self):
        task = self.pack(file_progress=(.2, 0, 0))
        self.files['pack'][2].priority = 0
        self.p._get_torrent_files(self.downloader, task.hash)
        self.prepare()
        self.files['pack'][0].progress = 0
        self.files['pack'][1].progress = .5
        self.p.data['content_pack_skipped_files'] = {'qb': {'pack': dict(
            added_on=task.added_on, name=task.name, paths=list(self.p._session_paths(task)),
            files={'2': dict(name=self.files['pack'][2].name, size=1000, orig_priority=1, keys=[list(episode(3))])})}}
        with patch.object(self.p, '_content_key_in_library', return_value=True):
            self.assertTrue(self.p._restore_season_pack_skipped_files(self.downloader, task, {}, math.inf))
        self.assertEqual(self.p._local_content_keys, {episode(2)})
        self.qbc.torrents_file_priority.assert_not_called()

    def test_manual_deleted_release_does_not_publish_verified_library_evidence(self):
        self.finish(self.auto('done'))
        row = self.library_file(download_hash='done')
        Path(row.dest).unlink()
        self.prepare()
        self.assertFalse(self.p._local_content_keys)
        self.assertFalse(self.p.data['content_dup_active_keys']['qb']['verified_released_keys'])
        self.assertNotIn('done', self.p.data.get('content_completed_pending', {}).get('qb', {}))

    def test_released_completed_pending_prunes_entry_and_shrinks_partial_fallback(self):
        task = self.finish(self.auto('done'), 0)
        self.reserve(task)
        self.library_file(download_hash='done')
        self.prepare()
        self.assertFalse(self.p._local_content_keys)
        self.assertNotIn('done', self.p.data['content_completed_pending'].get('qb', {}))
        pack = self.finish(self.pack('p2'), 0)
        self.reserve(pack)
        self.rows.append(self.row('Show.S01E01.mkv', type='tv', tmdbid=42, download_hash='p2', status=0, dest=''))
        self.prepare()
        self.assertEqual(self.p.data['content_completed_pending']['qb']['p2']['fallback_keys'], [list(episode(2))])

    def test_confirmed_library_dup_and_own_unknown_keep_primary_reasons(self):
        self.auto('unknown', name='Empty', state='downloading')
        dup = self.auto('dup')
        self.library_file()
        self.prepare()
        self.assertFalse(self.p._content_start_allowed(self.downloader, dup, math.inf))
        self.assertEqual(self.p._last_start_reason, 'library_dup')
        other = self.auto('other', tmdb=42)
        self.p._content_dup_unknown.add('other')
        with patch.object(self.p, '_refresh_single_content_dup'):
            self.assertFalse(self.p._content_start_allowed(self.downloader, other, math.inf))
        self.assertEqual(self.p._last_start_reason, 'library_dup_unknown')


class SpoolCompatibilityTests(SpoolCase):
    def test_fractional_or_stale_bytes_never_fund_readonly_reservations(self):
        for used, age in [(123.5, 0), (123.0, 61), (True, 0), ('123', 0), (float(2**53), 0)]:
            self.sample(1, used_bytes=used, sampled_at=self.clock.now - age)
            self.assertEqual(self.p._refresh_spool(read_only=True, own_reservation=1), 0)
        self.sample(1, used_bytes=123.0)
        self.assertEqual(self.p._refresh_spool(read_only=True), 0)
        self.assertGreater(self.p._refresh_spool(read_only=True, own_reservation=1), 0)
        self.p._refresh_spool()
        self.assertEqual(self.p._spool_snapshot['reason'], 'sample_unavailable')
