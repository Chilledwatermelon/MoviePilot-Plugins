"""QbOptimizerPlus v1.12.34 定稿规范的离线回归。"""

import json
from copy import copy, deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from test_qboptimizerplus_v1121 import ROOT
from test_qboptimizerplus_v11230 import ContentCase, SpoolCase


class VersionAndHistoryTests(ContentCase):
    def test_version_and_history_are_forward_compatible(self):
        package = json.loads((ROOT / 'package.v2.json').read_text())
        plugin = package['QbOptimizerPlus']
        self.assertTrue(tuple(map(int, self.p.plugin_version.split('.'))) >= (1, 12, 34))
        self.assertEqual(plugin['version'], self.p.plugin_version)
        self.assertTrue(plugin['history']['v1.12.34'])

    def test_history_note_source_handles_subscribe_and_malformed_json(self):
        torrent = self.auto()
        history = copy(self.records['a'])
        history.username = '人工'
        history.note = '{"source":"Subscribe|weekly"}'
        self.assertEqual(self.p._history_note_source(history), 'Subscribe|weekly')
        self.assertTrue(self.p._auto_content_source(torrent, history))
        history.note = {'source': 'Subscribe|x'}
        self.assertTrue(self.p._auto_content_source(torrent, history))
        history.date -= 86401
        self.assertFalse(self.p._auto_content_source(torrent, history))
        history.date = torrent.added_on
        history.download_hash = 'different'
        self.assertFalse(self.p._auto_content_source(torrent, history))
        for note in ('[]', '123', 'null', '{bad', '', None, {}, {'source': 1}, '{"source": []}'):
            history.note = note
            with self.subTest(note=note):
                self.assertEqual(self.p._history_note_source(history), '')

    def test_failure_row_does_not_hide_latest_success_but_identity_conflict_does(self):
        self.auto()
        success = self.library_file(id=1, download_hash='ORIGINAL')
        latest = copy(success)
        latest.id = 2
        latest.download_hash = 'NEW'
        failure = copy(latest)
        failure.id = 3
        failure.status = False
        failure.download_hash = 'a'
        self.rows.extend([latest, failure])
        self.assertEqual(self.prepare(), {'a'})
        self.assertEqual(next(iter(self.p._content_targets.values())), [(success.dest, 'new')])
        success.tmdbid = 99
        self.assertFalse(self.prepare())

    def test_order_tie_in_older_rows_conflicts_even_with_newer_success(self):
        self.auto()
        row = self.library_file(id=2)
        older = copy(row)
        older.id = 1
        other = copy(older)
        other.download_hash = 'different'
        self.rows.extend([older, other])
        self.assertFalse(self.prepare())

    def test_mapping_source_reaches_evaluation(self):
        self.auto(username='manual')
        self.records['a'].note = {'source': 'Subscribe|x'}
        self.auto('broken', username='manual')
        self.records['broken'].note = '{"source":'
        self.library_file()
        self.assertEqual(self.prepare(), {'a'})


class ReservationTests(ContentCase):
    def _selected_task(self):
        task = self.auto(state='stoppedDL')
        self.p._content_selected_keys[task.hash] = {('movie', 42, '2160p', 'SDR', '')}
        self.p._content_unexpanded_seasons[task.hash] = set()
        self.p._content_start_allowed = Mock(return_value=True)
        return task

    def test_reservation_signature_is_json_native_and_round_trip_stable(self):
        task = self.auto()
        file = self.file('Knot.mkv', index=0, identity_known=True)
        self.p._files_cache[task.hash] = ('READY', [file])
        signature = self.p._content_reservation_sig(task)
        self.assertIsInstance(signature, list)
        self.assertTrue(all(not isinstance(item, tuple) for item in signature))
        self.assertEqual(signature, json.loads(json.dumps(signature)))
        self.assertEqual(signature[4], [[0, 'Knot.mkv', 1000, True]])

    def test_pending_save_failure_rejects_before_qb_start(self):
        task = self._selected_task()
        with patch.object(self.p, 'save_data', return_value=False), \
                patch.object(self.p, '_try_start', return_value=True) as start:
            self.assertFalse(self.p._start_guarded(self.downloader, task, deadline=self.clock.now + 5))
        self.assertEqual(self.p._last_start_reason, 'reservation_save_failed')
        start.assert_not_called()
        self.downloader.start_torrents.assert_not_called()

    def test_successful_start_promotes_pending_reservation_to_started(self):
        task = self._selected_task()
        with patch.object(self.p, '_try_start', return_value=True):
            self.assertTrue(self.p._start_guarded(self.downloader, task, deadline=self.clock.now + 5))
        row = self.p.data['content_in_flight_reservations']['qb'][task.hash]
        self.assertEqual(row['state'], 'started')
        self.assertIsInstance(row['sig'], list)
        self.assertEqual(row['keys'], [['movie', 42, '2160p', 'SDR', '']])

    def test_failed_start_deletes_only_its_generation_and_releases_owner(self):
        task = self._selected_task()
        with patch.object(self.p, '_try_start', return_value=False):
            self.assertFalse(self.p._start_guarded(self.downloader, task, deadline=self.clock.now + 5))
        self.assertNotIn(task.hash, self.p.data.get('content_in_flight_reservations', {}).get('qb', {}))
        self.assertFalse(self.p._active_content_keys)
        self.assertFalse(self.p._local_content_owners)

    def test_real_start_rechecks_pending_generation_before_qb(self):
        task = self.auto()
        self.prepare()
        writes = []
        save = self.p.save_data

        def record(table, data):
            if table == 'content_in_flight_reservations':
                writes.append(deepcopy(data['qb']['a']))
            return save(table, data)

        def start(ids):
            self.assertEqual(ids, ['a'])
            self.assertEqual([r['state'] for r in writes], ['pending', 'pending'])
            self.assertIsNone(writes[0]['sig'][4])
            self.assertTrue(writes[1]['sig'][4])
            return True

        self.downloader.start_torrents.side_effect = start
        with patch.object(self.p, 'save_data', side_effect=record):
            self.assertTrue(self.p._start_guarded(self.downloader, task, disk_available=10**12))
        self.assertEqual([r['gen'] for r in writes], [1, 1, 1])
        self.assertEqual(writes[-1]['state'], 'started')
        self.assertEqual(writes[-1]['sig'], writes[1]['sig'])

    def test_new_keys_appearing_during_recheck_are_persisted_before_start(self):
        task = self.auto(tmdb=None)
        self.prepare()
        self.assertFalse(self.p._content_selected_keys['a'])
        self.records['a'].tmdbid = 42
        seen = []

        def start(ids):
            seen.append(deepcopy(self.p.data['content_in_flight_reservations']['qb']['a']))
            return True

        self.downloader.start_torrents.side_effect = start
        self.assertTrue(self.p._start_guarded(self.downloader, task, disk_available=10**12))
        self.assertEqual(seen[0]['state'], 'pending')
        self.assertTrue(seen[0]['keys'])
        self.assertEqual(self.p.data['content_in_flight_reservations']['qb']['a']['state'], 'started')

    def test_uncertain_start_leaves_pending_and_prevents_next_attempt(self):
        task = self.auto()
        other = self.auto('b', tmdb=55)
        self.prepare()

        def uncertain(*args, **kwargs):
            self.p._uncertain_start = True
            return False

        with patch.object(self.p, '_try_start', side_effect=uncertain) as start:
            self.assertFalse(self.p._start_guarded(self.downloader, task))
            self.assertFalse(self.p._start_guarded(self.downloader, other))
            start.assert_called_once()
        self.assertEqual(self.p.data['content_in_flight_reservations']['qb']['a']['state'], 'pending')
        self.assertIn('a', self.p._local_active_holders)

    def test_pending_readback_must_match(self):
        task = self.auto()
        self.prepare()
        read = self.p.get_data

        def corrupt(table):
            result = read(table)
            if table == 'content_in_flight_reservations' and result:
                result['qb']['a']['keys'] = []
            return result

        with patch.object(self.p, 'get_data', side_effect=corrupt):
            self.assertFalse(self.p._start_guarded(self.downloader, task, disk_available=10**12))
        self.assertEqual(self.p._last_start_reason, 'reservation_save_failed')
        self.downloader.start_torrents.assert_not_called()

    def test_pending_disappears_or_changes_before_file_recheck(self):
        task = self.auto()
        self.prepare()
        original = self.p._upload_blocked

        def missing(*args, **kwargs):
            del self.p.data['content_in_flight_reservations']['qb']['a']
            return original(*args, **kwargs)

        with patch.object(self.p, '_upload_blocked', side_effect=missing):
            self.assertFalse(self.p._start_guarded(self.downloader, task, disk_available=10**12))
        self.assertEqual(self.p._last_start_reason, 'reservation_save_failed')
        self.downloader.start_torrents.assert_not_called()

    def test_pending_update_save_failure_has_no_start(self):
        task = self.auto()
        self.prepare()
        save = self.p.save_data

        def fail_update(table, data):
            if table == 'content_in_flight_reservations' and data.get('qb', {}).get('a', {}).get('sig', [None])[-1]:
                return False
            return save(table, data)

        with patch.object(self.p, 'save_data', side_effect=fail_update):
            self.assertFalse(self.p._start_guarded(self.downloader, task, disk_available=10**12))
        self.assertEqual(self.p._last_start_reason, 'reservation_save_failed')
        self.downloader.start_torrents.assert_not_called()

    def test_failed_delete_or_started_write_retains_pending_and_stops_round(self):
        for accepted in (False, True):
            with self.subTest(accepted=accepted):
                self.advance(121)
                task = self.auto()
                self.prepare()
                save = self.p.save_data

                def fail_final(table, data):
                    if table == 'content_in_flight_reservations' and 'content_in_flight_reservations' in self.p.data:
                        return False
                    return save(table, data)

                self.p.data.pop('content_in_flight_reservations', None)
                with patch.object(self.p, 'save_data', side_effect=fail_final), patch.object(
                        self.p, '_try_start', return_value=accepted):
                    self.assertEqual(self.p._start_guarded(self.downloader, task), accepted)
                self.assertTrue(self.p._uncertain_start)
                self.assertTrue(self.p._local_content_owners)
                self.assertEqual(self.p.data['content_in_flight_reservations']['qb']['a']['state'], 'pending')

    def test_generation_mismatch_prevents_late_delete(self):
        task = self.auto()
        self.prepare()

        def replace(*args, **kwargs):
            entry = self.p.data['content_in_flight_reservations']['qb']['a']
            entry['gen'] += 1
            return False

        with patch.object(self.p, '_try_start', side_effect=replace):
            self.assertFalse(self.p._start_guarded(self.downloader, task))
        self.assertEqual(self.p.data['content_in_flight_reservations']['qb']['a']['gen'], 2)
        self.assertTrue(self.p._uncertain_start)

    def test_paused_owner_rank_self_exclusion_and_exact_rollback(self):
        high = self.auto('high', progress=.8)
        low = self.auto('low', progress=.2)
        self.prepare()
        self.assertFalse(self.p._sibling_conflict_for(high))
        self.assertTrue(self.p._sibling_conflict_for(low))
        before = deepcopy(self.p._local_content_owners)
        ranks = self.p._content_holder_ranks.copy()
        with patch.object(self.p, '_try_start', return_value=False) as start:
            self.assertFalse(self.p._start_guarded(self.downloader, high))
            start.assert_called_once()
        self.assertEqual(self.p._local_content_owners, before)
        self.assertEqual(self.p._content_holder_ranks, ranks)
        low.state = 'downloading'
        self.prepare()
        self.assertTrue(self.p._sibling_conflict_for(high))
        self.assertFalse(self.p._sibling_conflict_for(low))

    def test_strict_rank_tie_break_and_planning(self):
        a, b = self.auto('a', progress=.4), self.auto('b', progress=.4000001)
        self.prepare()
        self.assertTrue(self.p._sibling_conflict_for(a))
        self.assertFalse(self.p._sibling_conflict_for(b))
        chosen = set()
        self.p._plan_group([('a', 5, 10), ('b', 5, 9)], 10, chosen, {'a', 'b'}, 2,
                           {'a': ['/a'], 'b': ['/b']}, None)
        self.assertEqual(chosen, {'b'})
        a.downloaded = 100
        self.prepare()
        self.assertFalse(self.p._sibling_conflict_for(a))

    def test_cooldown_yields_even_when_threshold_paused_but_upload_guard_holds(self):
        a = self.auto(progress=.4)
        b = self.auto('b')
        # 正常阈值暂停（无冷却/僵尸）继续占位，阻塞兄弟版本。
        self.p.data['threshold_paused_owners'] = {'qb': {'a': a.added_on}}
        self.prepare()
        self.assertTrue(self.p._sibling_conflict_for(b))
        # 进入低速冷却后，即使属于阈值暂停归属也必须让位给兄弟版本。
        self.p.data['slow_hard_cooldown'] = {'qb': {'a': dict(added_on=a.added_on, until=self.clock.now + 5)}}
        self.prepare()
        self.assertFalse(self.p._sibling_conflict_for(b))
        # 上传确认中（file_upload_guard）的半成品不得让位。
        self.p.data['file_upload_guard'] = {'qb': {'a': dict(added_on=a.added_on, guard_paused=True)}}
        self.prepare()
        self.assertTrue(self.p._sibling_conflict_for(b))

    def test_protected_upload_guard_partial_retains_reservation_in_incremental_pass2(self):
        # 还原《婚戒物语》S02 现场：x264 半成品因上传确认中进入 _protected_hashes，Pass 2 仍须阻塞 x265。
        a = self.auto('x264', name='Show.S02.1080p.x264', kind='tv', progress=.35,
                      files=[self.file('Show.S02E01.1080p.mkv', progress=.35),
                             self.file('Show.S02E02.1080p.mkv', progress=0)])
        self.records['x264'].seasons = 'S02'
        self.records['x264'].episodes = ''
        b = self.auto('x265', name='Show.S02.1080p.x265', kind='tv', progress=0,
                      files=[self.file('Show.S02E01.1080p.mkv', progress=0),
                             self.file('Show.S02E02.1080p.mkv', progress=0)])
        self.records['x265'].seasons = 'S02'
        self.records['x265'].episodes = ''
        self.p.data['file_upload_guard'] = {'qb': {'x264': dict(added_on=a.added_on, guard_paused=True)}}
        self.prepare()
        self.assertTrue(self.p._sibling_conflict_for(b))
        # 模拟主轮 evidence 将 x264 加入 _protected_hashes 后进入 Pass 2 增量刷新
        self.p._protected_hashes.add('x264')
        self.prepare(incremental=True)
        self.assertTrue(self.p._sibling_conflict_for(b))
        self.assertNotIn('x264', self.p._library_dup_confirmed)
        # 无前置 Pass 1 的冷缓存场景（如单集电影已预占位、冷启动后被保护）也绝不清空 reservation
        movie_a = self.auto('m1', name='Knot.2021.2160p', progress=.2)
        movie_b = self.auto('m2', name='Knot.2021.2160p.Repack', progress=0)
        self.prepare()
        claim = self.p._content_claim(movie_a)
        self.assertTrue(self.p._save_content_reservation(claim, 'pending'))
        self.assertTrue(self.p._save_content_reservation(claim, 'started'))
        self.p._protected_hashes.add('m1')
        self.p._get_torrent_files(self.downloader, 'm1')
        self.prepare(incremental=True)
        self.assertIn('m1', self.p.data['content_in_flight_reservations']['qb'])
        self.assertTrue(self.p._sibling_conflict_for(movie_b))

    def test_trial_and_zombie_yield_are_scoped_to_downloader(self):
        task = self.auto(progress=.2)
        self.p.data['slow_trial_state'] = {'peer': {'a': dict(added_on=task.added_on, until=self.clock.now + 2)}}
        self.p._fresh_fast_track = False
        self.assertFalse(self.p._content_holder_yielded_for('peer', task))
        self.p._fresh_fast_track = True
        self.assertTrue(self.p._content_holder_yielded_for('peer', task))
        self.assertFalse(self.p._content_holder_yielded_for('qb', task))
        with patch.object(self.p, '_zombie_clean_active', return_value=True), patch.object(
                self.p, '_zombie_drop_still_safe_memory', return_value=True):
            self.assertTrue(self.p._content_holder_yielded_for('qb', task))
            # 每个任务都有一行保护记录；没有生效标志的普通记录不得阻止让位，真正保护中才保持占位。
            self.p.data['file_upload_guard'] = {'qb': {'a': dict(added_on=task.added_on)}}
            self.assertTrue(self.p._content_holder_yielded_for('qb', task))
            self.p.data['file_upload_guard'] = {'qb': {'a': dict(added_on=task.added_on, guard_paused=True)}}
            self.assertFalse(self.p._content_holder_yielded_for('qb', task))


class ReconcileTests(ContentCase):
    def reserve(self, *, started=True, known=False):
        task = self.auto()
        if known:
            self.p._get_torrent_files(self.downloader, 'a')
        self.prepare()
        claim = self.p._content_claim(task)
        self.assertTrue(self.p._save_content_reservation(claim, 'pending'))
        if started:
            self.assertTrue(self.p._save_content_reservation(claim, 'started'))
        return task

    def entry(self):
        return self.p.data['content_in_flight_reservations'].get('qb', {}).get('a')

    def test_pending_timeout_and_active_promotion(self):
        task = self.reserve(started=False)
        other = self.auto('b')
        self.advance(119)
        self.prepare()
        self.assertTrue(self.p._sibling_conflict_for(other))
        self.assertIn('a', self.p._local_active_holders)
        task.state = 'downloading'
        self.advance(1)
        self.prepare()
        self.assertEqual(self.entry()['state'], 'started')

    def test_pending_expires_at_120(self):
        self.reserve(started=False)
        self.advance(120)
        self.prepare()
        self.assertIsNone(self.entry())
        self.assertFalse(self.p._local_content_owners)

    def test_started_grace_and_plugin_pause(self):
        task = self.reserve()
        self.advance(299)
        self.prepare()
        self.assertTrue(self.entry())
        self.assertNotIn('a', self.p._local_active_holders)
        self.p.data['threshold_paused_owners'] = {'qb': {'a': task.added_on}}
        self.advance(1)
        self.prepare()
        self.assertTrue(self.entry())
        self.p.data['threshold_paused_owners']['qb']['a'] -= 1
        self.advance(1)
        self.prepare()
        self.assertIsNone(self.entry())

    def test_file_fetch_timeout_retains_and_publishes_unknown(self):
        self.reserve(known=True)
        self.advance(301)
        self.qbc.torrents_files.side_effect = TimeoutError()
        self.prepare()
        self.assertTrue(self.entry())
        self.assertIn('a', self.p._content_dup_unknown)
        self.assertTrue(self.p._cross_downloader_unknown)
        self.assertTrue(self.p.data['content_dup_active_keys']['qb']['unknown'])

    def test_unknown_identity_retained_then_new_file_signature_pruned(self):
        self.reserve(known=True)
        self.advance(10)
        self.files['a'][0].size = None
        self.prepare()
        self.assertTrue(self.entry())
        self.assertTrue(self.p._cross_downloader_unknown)
        self.files['a'][0].size = 123
        self.advance(10)
        self.prepare()
        self.assertIsNone(self.entry())

    def test_session_and_malformed_records_pruned(self):
        task = self.reserve()
        bucket = self.p.data['content_in_flight_reservations']['qb']
        bucket.update(empty=None, invalid={}, damaged=dict(self.entry(), ts='invalid'), missing=self.entry())
        task.save_path += '/new'
        self.advance(2)
        self.prepare()
        self.assertFalse(self.p.data['content_in_flight_reservations'].get('qb'))

    def test_confirmed_and_moved_shell_pruned(self):
        self.reserve()
        self.library_file()
        self.prepare()
        self.assertIsNone(self.entry())
        self.rows.clear()
        task = self.reserve()
        self.p._moved_shells['a'] = task
        self.prepare()
        self.assertIsNone(self.entry())


class CrossDownloaderAndTagTests(ContentCase):
    def test_invalid_progress_unknown_blocks_auto_and_is_published(self):
        task = self.auto()
        self.auto('broken', progress=float('nan'))
        self.prepare()
        self.assertTrue(self.p.data['content_dup_active_keys']['qb']['unknown'])
        self.assertFalse(self.p._content_start_allowed(self.downloader, task, self.clock.now + 5))
        self.assertEqual(self.p._last_start_reason, 'cross_downloader_unknown')

    def test_failed_history_only_active_or_partial_causes_global_unknown(self):
        task = self.auto()
        self.downloads.get_by_hashes.side_effect = TimeoutError
        self.prepare()
        self.assertFalse(self.p.data['content_dup_active_keys']['qb']['unknown'])
        task.progress = .5
        self.prepare()
        self.assertTrue(self.p.data['content_dup_active_keys']['qb']['unknown'])
        task.state = 'downloading'
        self.prepare()
        self.assertTrue(self.p.data['content_dup_active_keys']['qb']['unknown'])

    def test_probe_partial_cooldown_invalid_progress_and_bad_file(self):
        task = self.auto(progress=.25)
        self.p._resolve_qb_downloader_by_name = Mock(return_value=self.downloader)
        def probe():
            return self.p._probe_content_keys('peer', self.clock.now + 5)
        self.assertEqual(len(probe()[0]), 1)
        self.p.data['slow_hard_cooldown'] = {'peer': {'a': dict(added_on=task.added_on, until=self.clock.now + 5)}}
        self.assertEqual(probe(), (set(), set()))
        task.progress = -1
        self.assertIsNone(probe())
        task.progress = 0
        self.auto('pack', name='Show.S01.2160p', kind='tv', state='downloading',
                  files=[self.file('Show.S01E01.mkv', progress=float('nan'))])
        self.records['pack'].seasons = 'S01'
        self.assertIsNone(probe())
        self.files['pack'][0].progress = 0
        self.files['pack'][0].priority = None
        self.assertIsNone(probe())

    def test_tag_idempotent_and_single_label_release(self):
        task = self.auto(state='downloading', tags='private,user')
        row = self.library_file()
        self.prepare()
        task.state = 'pausedDL'
        self.prepare()
        self.qbc.torrents_add_tags.assert_called_once_with(tags=self.p.LIBRARY_DUP_TAG, torrent_hashes='a')
        Path(row.dest).unlink()
        self.advance(self.p.DEST_EXISTS_POSITIVE_TTL + 1)
        self.prepare()
        self.downloader.remove_torrents_tag.assert_called_once_with(ids=['a'], tag=self.p.LIBRARY_DUP_TAG)
        self.assertEqual(task.tags, 'private,user')
        self.qbc.torrents_delete.assert_not_called()

    def test_quick_mode_and_rpc_error_preserve_isolation(self):
        self.auto()
        self.library_file()
        self.p._quick_mode = True
        self.assertEqual(self.prepare(), {'a'})
        self.qbc.torrents_add_tags.assert_not_called()
        self.p._quick_mode = False
        self.qbc.torrents_add_tags.side_effect = TimeoutError
        self.assertEqual(self.prepare(), {'a'})
        self.log.warning.assert_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_cross_season_mutex_covers_both_directions(self):
        task = self.auto('episode', name='Show.S01E01.2160p', kind='tv')
        self.prepare()
        self.p._other_unexpanded_seasons = {(42, '2160p', 'SDR', 1)}
        self.assertTrue(self.p._sibling_conflict_for(task))
        self.p._other_unexpanded_seasons.clear()
        self.p._other_active_keys = self.p._content_selected_keys.pop('episode')
        self.p._content_unexpanded_seasons['episode'] = {(42, '2160p', 'SDR', 1)}
        self.assertTrue(self.p._sibling_conflict_for(task))

    def test_unknown_snapshot_is_published_and_consumed(self):
        self.p._publish_content_keys('qb', set(), set(), unknown=True)
        self.p._downloaders = ['qb', 'other']
        self.p._current_downloader = 'qb'
        self.p.data['content_dup_active_keys']['other'] = {
            'v': 2, 'ts': self.clock.now, 'keys': [], 'unexpanded_seasons': [], 'unknown': True,
        }
        self.p._other_content_keys(self.clock.now + 5)
        self.assertTrue(self.p._cross_downloader_unknown)

    def test_tag_add_and_remove_use_non_destructive_fallbacks(self):
        task = self.auto(tags='keep')
        qbc = self.downloader.qbc
        del qbc.torrents_add_tags
        self.downloader.set_torrents_tag.return_value = True
        self.assertTrue(self.p._add_torrent_tag(self.downloader, task))
        self.downloader.set_torrents_tag.assert_called_once_with(ids=['a'], tags=[self.p.LIBRARY_DUP_TAG])
        del self.downloader.remove_torrents_tag
        qbc.torrents_remove_tags.return_value = True
        task.tags = 'keep,' + self.p.LIBRARY_DUP_TAG
        self.assertTrue(self.p._remove_torrent_tag(self.downloader, task))
        qbc.torrents_remove_tags.assert_called_once_with(tags=self.p.LIBRARY_DUP_TAG, torrent_hashes='a')
        self.assertEqual(task.tags, 'keep')


class SpoolV11234Tests(SpoolCase):
    def test_sample_unavailable_needs_two_samples_sixty_seconds_apart(self):
        self.status.unlink(missing_ok=True)
        self.p._refresh_spool()
        self.assertFalse(self.p._spool_frozen)
        self.assertEqual(self.state['unavailable_samples'], 1)
        self.clock.sleep(59)
        self.p._refresh_spool()
        self.assertFalse(self.p._spool_frozen)
        self.clock.sleep(1)
        self.p._refresh_spool()
        self.assertTrue(self.p._spool_frozen)
        self.assertEqual(self.state['unavailable_samples'], 2)

    def test_read_only_sample_unavailable_does_not_write_or_mutate(self):
        self.status.unlink(missing_ok=True)
        before = dict(self.p.data)
        with patch.object(self.p, 'save_data') as save:
            self.p._refresh_spool(read_only=True)
        save.assert_not_called()
        self.assertEqual(self.p.data, before)

    def test_valid_sample_clears_unavailable_streak_and_status_ignores_old_reason(self):
        self.status.unlink(missing_ok=True)
        self.p._refresh_spool()
        self.clock.sleep(60)
        self.p._refresh_spool()
        self.sample(100)
        self.p._refresh_spool()
        self.assertNotIn('unavailable_samples', self.state)
        self.assertNotIn('unavailable_last_at', self.state)
        self.assertTrue(self.p._spool_frozen)
        self.clock.sleep(10)
        self.sample(100)
        self.p._refresh_spool()
        self.assertFalse(self.p._spool_frozen)
        self.assertNotIn('freeze_reason', self.state)
        self.assertIn('冻结触发 sample_unavailable', self.p._send.call_args.args[2])
        self.p._spool_snapshot['freeze_reason'] = 'stale'
        for reason in ('budget_exhausted', 'ok'):
            self.p._spool_snapshot['reason'] = reason
            self.assertNotIn('冻结触发', self.p._spool_status_text())
            self.assertNotIn('低水位样本', self.p._spool_status_text())

    def test_failure_clock_rollback_and_readonly_does_not_advance_streak(self):
        self.p._refresh_spool()
        self.assertIn('连续失败 1/2', self.p._spool_status_text())
        self.assertEqual(self.p._spool_admit_bytes, 0)
        self.assertFalse(self.state.get('freeze_windows'))
        self.p._send.assert_not_called()
        self.clock.now -= 100
        self.p._refresh_spool()
        self.assertEqual(self.state['unavailable_last_at'], self.clock.now)
        self.clock.sleep(60)
        before = deepcopy(self.p._spool_snapshot)
        self.assertEqual(self.p._refresh_spool(read_only=True), 0)
        self.assertEqual(self.state['unavailable_samples'], 1)
        self.assertEqual(self.p._spool_snapshot, before)

    def test_first_missed_sample_does_not_pause_or_brake(self):
        self.p._enable_spool_freeze_limit = True
        task = self.torrent(state='downloading')
        with patch.object(self.p, '_apply_spool_speed_limit') as brake:
            self.p._apply_spool_guard(self.downloader, [task])
            self.downloader.stop_torrents.assert_not_called()
            brake.assert_not_called()
            self.p._send.assert_not_called()
            self.clock.sleep(60)
            self.p._apply_spool_guard(self.downloader, [task])
            self.downloader.stop_torrents.assert_called_once()
            brake.assert_called_once()
            self.p._send.assert_called_once()

    def test_notifications_outside_lock_and_frozen_sample_loss(self):
        owned = self.module._SPOOL_STATE_LOCK._is_owned
        save = self.p.save_data
        def check_save(table, data):
            if table == 'spool_backpressure_state':
                self.assertTrue(owned())
            return save(table, data)
        self.p._send.side_effect = lambda *args: self.assertFalse(owned())
        with patch.object(self.p, 'save_data', side_effect=check_save):
            self.guard()
            self.clock.sleep(61)
            self.p._refresh_spool()
        self.assertTrue(self.p._spool_frozen)
        self.assertEqual(len(self.state['freeze_windows']), 1)
        self.p._send.assert_called_once()


class SeasonPackTests(ContentCase):
    def pack(self, episodes=('01', '02', '03'), **kwargs):
        files = [self.file(f'Show.S01E{ep}.2160p.mkv', priority=6 if i == 0 else 1)
                 for i, ep in enumerate(episodes)]
        task = self.auto('pack', name='Show.S01.2160p', kind='tv', files=files, **kwargs)
        self.records['pack'].seasons = 'S01'
        self.records['pack'].episodes = ''
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        self.p._get_torrent_files(self.downloader, 'pack')
        return task

    def cover(self, ep=1):
        return self.library_file(f'Show.S01E{ep:02d}.2160p.mkv', type='tv')

    def allow(self, task):
        return self.p._content_start_allowed(self.downloader, task, self.clock.now + 5)

    def skipped(self):
        return self.p.data.get('content_pack_skipped_files', {}).get('qb', {}).get('pack', {}).get('files', {})

    def test_pending_season_replaced_with_episodes_before_start(self):
        task = self.pack(size=0)
        self.p._files_cache.clear()
        self.prepare()
        seen = []
        save = self.p.save_data

        def record(table, data):
            if table == 'content_in_flight_reservations':
                seen.append(deepcopy(data['qb']['pack']))
            return save(table, data)

        def start(ids):
            self.assertTrue(seen[0]['seasons'])
            self.assertFalse(seen[-1]['seasons'])
            self.assertEqual(len(seen[-1]['keys']), 3)
            self.assertEqual(seen[-1]['state'], 'pending')
            return True

        self.downloader.start_torrents.side_effect = start
        with patch.object(self.p, 'save_data', side_effect=record):
            self.assertTrue(self.p._start_guarded(self.downloader, task, disk_available=10**12))
        self.assertEqual([row['gen'] for row in seen], [1, 1, 1])
        self.assertEqual(seen[-1]['state'], 'started')
        self.assertFalse(self.p._local_unexpanded_seasons)
        self.assertEqual(len(self.p._local_content_keys), 3)

    def test_restart_rebuilds_unexpanded_reservation_without_season_lock(self):
        task = self.pack(size=0)
        self.p._files_cache.clear()
        self.prepare()
        self.assertTrue(self.p._save_content_reservation(self.p._content_claim(task), 'pending'))
        self.advance(10)
        self.p._get_torrent_files(self.downloader, 'pack')
        self.prepare()
        saved = self.p.data['content_in_flight_reservations']['qb']['pack']
        self.assertFalse(saved['seasons'])
        self.assertEqual(saved['sig'], self.p._content_reservation_sig(task))
        self.assertEqual(len(saved['keys']), 3)
        self.assertEqual(len(self.p._local_content_owners), 3)
        self.assertFalse(self.p._local_season_owners)

    def test_partial_library_and_active_overlap_then_restore(self):
        task = self.pack()
        row = self.cover()
        self.auto('sibling', name='Show.S01E02.2160p', kind='tv', state='downloading')
        self.prepare()
        for cache in (self.p._evidence_cache, self.p._occupied_cache, self.p._window_records):
            cache['pack'] = object()
        self.assertTrue(self.allow(task))
        self.qbc.torrents_file_priority.assert_called_once_with(torrent_hash='pack', file_ids=[0, 1], priority=0)
        self.assertEqual(self.skipped()['0']['orig_priority'], 6)
        self.assertEqual(self.skipped()['1']['reason'], 'sibling_dup')
        self.assertEqual(self.p._content_selected_indexes['pack'], {2})
        self.assertEqual({k[-1] for k in self.p._content_selected_keys['pack']}, {3})
        for cache in (self.p._evidence_cache, self.p._occupied_cache, self.p._window_records):
            self.assertNotIn('pack', cache)
        with patch.object(self.p, '_try_start', return_value=True):
            self.assertTrue(self.p._start_guarded(self.downloader, task))
        Path(row.dest).unlink()
        del self.torrents['sibling']
        self.prepare()
        self.assertFalse(self.skipped())
        self.assertEqual([f.priority for f in self.files['pack']], [6, 1, 1])
        self.assertEqual(self.p._content_selected_indexes['pack'], {0, 1, 2})
        self.assertEqual(self.p._content_dup_checked['pack'], self.p._content_session_sig(task))
        self.assertEqual(self.p._content_history_sessions['pack'], self.p._content_session_sig(task))
        saved = self.p.data['content_in_flight_reservations']['qb']['pack']
        self.assertEqual(saved['sig'], self.p._content_reservation_sig(task))
        self.assertEqual(len(saved['keys']), 3)
        self.assertEqual(len(self.p._local_content_owners), 3)

    def test_range_with_a_missing_episode_stays_selected_while_covered_started_media_is_skipped(self):
        task = self.pack(('01-E02', '03', '04'))
        self.cover()
        self.cover(3)
        self.files['pack'][1].progress = .2
        self.p._get_torrent_files(self.downloader, 'pack', force_refresh=True)
        self.prepare()
        self.assertTrue(self.allow(task))
        # E02 还缺，合集文件留着；E03 库里已有，下过一点也取消勾选。
        self.assertEqual([f.priority for f in self.files['pack']], [6, 0, 1])
        self.assertEqual(self.skipped()['1']['progress'], .2)

    def test_fully_covered_siblings_reject_without_changing_priorities(self):
        task = self.pack()
        self.cover()
        self.auto('peer', name='Show.S01E02-E03.2160p', kind='tv', state='downloading')
        self.prepare()
        self.assertFalse(self.allow(task))
        self.assertEqual(self.p._last_start_reason, 'sibling_dup')
        self.qbc.torrents_file_priority.assert_not_called()

    def test_save_failure_or_session_change_prevents_write(self):
        task = self.pack()
        self.cover()
        self.prepare()
        with patch.object(self.p, 'save_data', return_value=False):
            self.assertFalse(self.allow(task))
        other = copy(task)
        other.added_on += 1
        self.torrents['pack'] = other
        self.assertFalse(self.allow(task))
        self.qbc.torrents_file_priority.assert_not_called()

    def test_progress_race_prevents_skip(self):
        task = self.pack()
        self.cover()
        self.prepare()
        self.files['pack'][0].progress = .01
        self.assertFalse(self.allow(task))
        self.qbc.torrents_file_priority.assert_not_called()

    def test_unverified_readback_after_success_rolls_back_only_confirmed_files(self):
        task = self.pack()
        self.cover()
        self.cover(2)
        self.prepare()

        def partial(torrent_hash, file_ids, priority):
            if priority == 0:
                self.files['pack'][0].priority = 0
                self.files['pack'][1].size += 1
                return True
            return self.apply_priority(torrent_hash, file_ids, priority)

        self.qbc.torrents_file_priority.side_effect = partial
        self.assertFalse(self.allow(task))
        self.assertEqual(set(self.skipped()), {'1'})
        self.assertEqual(self.files['pack'][0].priority, 6)
        self.assertIn('pack', self.p._protected_hashes)
        self.assertIn('pack', self.p._content_dup_unknown)

    def test_restore_rechecks_session_before_rpc(self):
        task = self.pack()
        row = self.cover()
        self.prepare()
        self.assertTrue(self.allow(task))
        Path(row.dest).unlink()
        self.qbc.torrents_file_priority.reset_mock()
        new_task = copy(task)
        new_task.added_on += 1
        self.qbc.torrents_info.side_effect = lambda **kwargs: [new_task]
        self.prepare()
        self.assertTrue(self.skipped())
        self.qbc.torrents_file_priority.assert_not_called()

    def test_partial_rpc_failure_only_rolls_back_changed_indexes(self):
        task = self.pack()
        self.cover()
        self.cover(2)
        self.prepare()
        def partial(torrent_hash, file_ids, priority):
            if priority == 0:
                self.assertEqual(set(self.skipped()), {'0', '1'})
                self.files['pack'][0].priority = 0
                raise TimeoutError
            return self.apply_priority(torrent_hash, file_ids, priority)
        self.qbc.torrents_file_priority.side_effect = partial
        self.assertFalse(self.allow(task))
        self.assertFalse(self.skipped())
        self.qbc.torrents_file_priority.assert_called_with(torrent_hash='pack', file_ids=[0], priority=6)
        self.assertEqual(self.files['pack'][0].priority, 6)

    def test_unconfirmed_rollback_retains_only_unresolved_index(self):
        task = self.pack()
        self.cover()
        self.cover(2)
        self.prepare()
        def partial(**kwargs):
            self.files['pack'][0].priority = 0
            return False
        self.qbc.torrents_file_priority.side_effect = partial
        self.assertFalse(self.allow(task))
        self.assertEqual(set(self.skipped()), {'0'})
        self.assertIn('pack', self.p._protected_hashes)
        self.assertIn('pack', self.p._content_dup_unknown)

    def test_failed_skip_and_missing_evidence_retain_record(self):
        task = self.pack()
        self.cover()
        self.prepare()
        def lose_files(**kwargs):
            self.qbc.torrents_files.side_effect = TimeoutError()
            return False
        self.qbc.torrents_file_priority.side_effect = lose_files
        self.assertFalse(self.allow(task))
        self.assertEqual(set(self.skipped()), {'0'})
        self.assertIn('pack', self.p._protected_hashes)

    def test_uncertain_library_and_user_priority_changes(self):
        task = self.pack()
        self.cover()
        self.prepare()
        self.assertTrue(self.allow(task))
        self.qbc.torrents_file_priority.reset_mock()
        with patch.object(self.p, '_content_key_in_library', return_value=None):
            self.prepare()
        self.assertTrue(self.skipped())
        self.files['pack'][0].priority = 7
        self.prepare()
        self.assertFalse(self.skipped())
        self.qbc.torrents_file_priority.assert_not_called()

    def test_skip_record_pruned_after_task_deleted(self):
        task = self.pack()
        self.cover()
        self.prepare()
        self.assertTrue(self.allow(task))
        self.torrents.clear()
        self.prepare()
        self.assertFalse(self.skipped())
