"""QbOptimizerPlus v1.12.35 离线回放，使用虚拟时钟、模拟下载器和临时文件。"""

import json
import math
import os
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from test_qboptimizerplus_v1121 import GIB, ROOT
from test_qboptimizerplus_v11217 import V11217Case
from test_qboptimizerplus_v11220 import HOUR, ZombieCase
from test_qboptimizerplus_v11230 import ContentCase, SpoolCase
import test_qboptimizerplus_v11234 as previous


class TotalSunkTests(V11217Case):
    def setUp(self):
        super().setUp()
        self.p._min_disk_space_threshold = 20

    def test_manifest_and_history(self):
        plugin = json.loads((ROOT / 'package.v2.json').read_text())['QbOptimizerPlus']
        self.assertEqual(plugin['version'], self.p.plugin_version)
        self.assertGreaterEqual(tuple(map(int, plugin['version'].split('.'))), (1, 12, 35))
        self.assertTrue(plugin['history']['v1.12.35'])
        self.assertTrue(plugin['history']['v1.12.34'])

    def test_threshold_and_invalid_totals_keep_owned_semantics(self):
        state = self.p._disk_recovery_state
        for invalid in (None, -1, math.nan, math.inf, True, '200'):
            with self.subTest(invalid=invalid):
                self.assertEqual(state(50, 200 * GIB, all_sunk_bytes=invalid), state(50, 200 * GIB))
                self.assertFalse(state(50, 200 * GIB, all_sunk_bytes=invalid)['all_sunk_overload'])
        self.assertEqual(state(50, 0, all_sunk_bytes=150 * GIB - 1)['mode'], 'normal')
        self.assertEqual(state(50, 200 * GIB, all_sunk_bytes=1)['all_sunk_bytes'], 1)
        for free, mode in ((49, 'tight'), (119, 'tight'), (120, 'soft'), (999, 'soft')):
            row = state(free, 0, all_sunk_bytes=150 * GIB)
            self.assertEqual(row['mode'], mode)
            self.assertTrue(row['all_sunk_overload'] and row['high_sunk'])
            self.assertFalse(row['block_new'])

    def test_gate_keeps_starvation_escape_only_above_tight_floor(self):
        for free, resumable, active, allowed in ((49, 0, 0, False), (50, 0, 0, True),
                                                 (70, 0, 1, False), (70, 1, 0, False), (120, 1, 1, True)):
            state = self.p._disk_recovery_state(free, 0, all_sunk_bytes=150 * GIB,
                                                active_sunk=active, resumable_sunk=resumable)
            self.assertEqual(self.p._fresh_gate(free, state), allowed)
        legacy = self.p._disk_recovery_state(45, 110 * GIB, active_sunk=1)
        self.assertTrue(self.p._fresh_gate(45, legacy))

    def test_unowned_inventory_drives_main_shared_cap_and_disables_fresh_probe(self):
        self.partial('manual', 150 * GIB, 400 * GIB)
        tasks = [self.fresh_new(f'f{i}', 2, age_hours=.5 + i / 10) for i in range(6)]
        tasks.extend(self.fresh_new(f'stale{i}', 2, age_hours=30 + i) for i in range(36))
        self.set_free_gb(150)
        self.mock_tracker(3)
        self.schedule()
        admission = self.p._metrics['admission']
        self.assertTrue(admission['disk_recovery']['all_sunk_overload'])
        self.assertEqual(admission['disk_recovery']['owned_paused_sunk_gb'], 0)
        self.assertEqual(admission['fresh']['lane'], 2)
        self.assertEqual(admission['fresh_lane_started'], 2)
        self.assertEqual(sum(t.state == 'downloading' for t in tasks), 2)
        self.assertFalse(self.p._metrics['probe'].get('started'))

    def test_tight_with_resumable_blocks_main_fresh(self):
        self.partial('manual', 150 * GIB, 400 * GIB)
        fit = self.partial('fit', 20 * GIB, 4 * GIB, time_active=3600)
        self.owned(fit)
        self.p._schedule_entries('speed_ema_meta')['fit'] = self.entry(fit, ema=3.0)
        fresh = self.fresh_new('fresh', 2)
        self.set_free_gb(77)
        self.schedule()
        self.assertTrue(self.p._metrics['admission']['disk_recovery']['block_new'])
        self.assertEqual(fresh.state, 'stoppedDL')

    def test_main_newly_resumed_sunk_blocks_pending_fresh_lane(self):
        big = self.partial('big', 150 * GIB, 300 * GIB)
        fit = self.partial('fit', 10 * GIB, 4 * GIB)
        self.owned(big, fit)
        fresh = self.fresh_new('fresh', 2)
        self.set_free_gb(90)
        state = self.p._disk_recovery_state

        def late_resume(*args, **kwargs):
            # 初筛未计入可恢复任务，随后背包仍选中该半成品。
            kwargs['resumable_sunk'] = 0
            return state(*args, **kwargs)

        with patch.object(self.p, '_disk_recovery_state', side_effect=late_resume):
            self.schedule()
        admission = self.p._metrics['admission']
        self.assertEqual(admission['fresh']['lane'], 1)
        self.assertTrue(admission['disk_recovery']['block_new'])
        self.assertEqual(fit.state, 'downloading')
        self.assertEqual(fresh.state, 'stoppedDL')

    def test_quick_fresh_and_new_share_one_slot(self):
        self.partial('manual', 150 * GIB, 400 * GIB)
        tasks = [self.fresh_new('f1', 2), self.fresh_new('f2', 2), self.fresh_new('stale', 2, age_hours=30)]
        stats = self.quick(150)
        self.assertTrue(stats['disk_recovery']['all_sunk_overload'])
        self.assertEqual(stats['quick_fresh_started'], 1)
        self.assertEqual(stats['quick_new_started'], 1)
        self.assertEqual(sum(t.state == 'downloading' for t in tasks), 1)

    def test_quick_active_partial_closes_fresh_lane(self):
        self.partial('manual', 150 * GIB, 400 * GIB)
        self.partial('running', 10 * GIB, 4 * GIB, state='downloading', dlspeed=2 * 1024 ** 2)
        fresh = self.fresh_new('fresh', 2)
        stats = self.quick(77)
        self.assertTrue(stats['disk_recovery']['block_new'])
        self.assertEqual(fresh.state, 'stoppedDL')

    def test_metadata_uses_real_total_and_separate_upper_bound(self):
        task = self.partial('big', 20 * GIB, 190 * GIB)
        self.owned(task)
        self.new('magnet', state='stoppedDL', size=0, files=[])
        with patch.object(self.p, '_disk_recovery_state', wraps=self.p._disk_recovery_state) as state:
            self.p._schedule_metadata(self.downloader, self.snapshot(), defer_if_sunk=True)
        self.assertEqual(state.call_args.args[1], 210 * GIB)
        self.assertEqual(state.call_args.kwargs['all_sunk_bytes'], 20 * GIB)
        self.assertTrue(self.p._deferred_metadata_start)


class ContentBudgetTests(ContentCase):
    def reserve(self, task, *, known=True):
        if known:
            self.p._get_torrent_files(self.downloader, task.hash)
        sig = self.p._content_reservation_sig(task)
        payload = self.p._reservation_payload(sig, {('movie', 42, '2160p', 'SDR', '')}, ())
        raw = dict(payload, added_on=task.added_on, gen=1, ts=self.clock.now, state='started')
        self.assertTrue(self.p._valid_in_flight_entry(raw))
        self.p.data.setdefault('content_in_flight_reservations', {}).setdefault('qb', {})[task.hash] = raw
        return raw

    def pack(self, key, **fields):
        task = self.auto(key, name='Show.S01.2160p', kind='tv',
                         files=[self.file('Show.S01E01.2160p.mkv')], **fields)
        self.records[key].seasons = 'S01'
        self.records[key].episodes = ''
        return task

    def run_hits(self, seconds=8, *, timeout=(), costs=None, incremental=False):
        seen = []

        def hit(task, targets, deadline, *, keys):
            seen.append((task.hash, deadline))
            self.clock.sleep((costs or {}).get(task.hash, 0))
            return None if task.hash in timeout else False

        with patch.object(self.p, '_content_library_hit', side_effect=hit):
            self.prepare(deadline=self.clock.now + seconds, incremental=incremental)
        return seen

    def test_tiers_use_full_deadline_and_preserve_source_batch_order(self):
        self.auto('b')
        self.reserve(self.auto('r'), known=False)
        self.auto('z', state='downloading')
        self.auto('a')
        persisted = self.auto('p')
        self.p.data['library_dup_state'] = {'qb': {'p': dict(added_on=persisted.added_on)}}
        now = self.clock.now
        with patch.object(self.p, '_cache_mp_sources', wraps=self.p._cache_mp_sources) as cache:
            seen = self.run_hits(20)
        self.assertEqual([t.hash for t in cache.call_args.args[0]], ['b', 'r', 'z', 'a', 'p'])
        self.assertEqual(seen, [('z', now + 20), ('p', now + 20), ('r', now + 20),
                                ('a', now + 17), ('b', now + 17)])

    def test_fifo_retries_each_timeout_once_without_moving_cursor(self):
        for key in 'cba':
            self.auto(key)
        self.run_hits(timeout={'a', 'b'})
        self.assertEqual(self.p._content_tail_retry_queue['qb'], ['a', 'b'])
        self.assertEqual(self.p._content_eval_cursor['qb'], 'c')
        self.advance(10)
        before = self.clock.now
        self.assertEqual(self.run_hits(costs={'a': 7}), [('a', before + 6)])
        self.assertEqual(self.p._content_dup_unknown, set('abc'))
        self.assertEqual(self.p._content_tail_retry_queue['qb'], ['b'])
        self.assertEqual(self.run_hits(), [('b', self.clock.now + 6)])
        self.assertEqual(self.p._content_dup_unknown, {'a', 'c'})
        self.assertNotIn('qb', self.p._content_tail_retry_queue)
        self.assertEqual(self.p._content_eval_cursor['qb'], 'c')
        self.assertEqual([k for k, _ in self.run_hits()], list('abc'))
        self.assertEqual(self.p._content_eval_cursor['qb'], '')

    def test_parse_cutoff_and_solo_gets_full_tail_parse_budget(self):
        for key in 'abc':
            self.auto(key)
        original = self.p._content_version_keys

        def slow(*args, **kwargs):
            self.clock.sleep(3)
            return original(*args, **kwargs)

        with patch.object(self.p, '_content_version_keys', side_effect=slow):
            self.assertEqual([k for k, _ in self.run_hits()], ['a'])
            self.assertEqual(self.p._content_eval_cursor['qb'], 'a')
            self.assertEqual(self.p._content_dup_unknown, {'b', 'c'})
            self.assertEqual([k for k, _ in self.run_hits(timeout={'b'})], ['b'])
            self.assertEqual([k for k, _ in self.run_hits()], ['b'])
        self.assertEqual([k for k, _ in self.run_hits()], ['c', 'a', 'b'])

    def test_parse_overrun_queues_all_parsed_then_rotates(self):
        for key in 'abc':
            self.auto(key)
        original = self.p._content_version_keys
        costs = iter([0, 7])

        def parse(*args, **kwargs):
            self.clock.sleep(next(costs))
            return original(*args, **kwargs)

        with patch.object(self.p, '_content_version_keys', side_effect=parse):
            self.assertFalse(self.run_hits())
        self.assertEqual(self.p._content_tail_retry_queue['qb'], ['a', 'b'])
        self.assertEqual(self.p._content_eval_cursor['qb'], 'b')
        for expected in 'ab':
            self.assertEqual([k for k, _ in self.run_hits()], [expected])
        self.assertEqual([k for k, _ in self.run_hits()], list('cab'))

    def test_last_attempted_verification_moves_cursor_not_last_parsed(self):
        for key in 'abc':
            self.auto(key)
        self.run_hits(costs={'a': 6})
        self.assertEqual(self.p._content_eval_cursor['qb'], 'a')
        self.assertEqual(self.p._content_tail_retry_queue['qb'], ['a'])
        self.run_hits(timeout={'a'})
        self.assertEqual([k for k, _ in self.run_hits()], list('bca'))

    def test_upstream_timeout_prunes_stale_fifo_without_popping_head(self):
        self.auto('a')
        self.auto('b')
        self.p._content_eval_cursor.update(qb='b', peer='c')
        self.p._content_tail_retry_queue.update(qb=['gone', 'a', 'a', 'b'], peer=['x'])
        self.assertFalse(self.run_hits(0))
        self.assertEqual(self.p._content_tail_retry_queue, {'qb': ['a', 'b'], 'peer': ['x']})
        self.assertEqual(self.p._content_eval_cursor['qb'], 'b')
        self.assertEqual(self.p._content_dup_unknown, {'a', 'b'})
        self.torrents.clear()
        self.prepare()
        self.assertEqual(self.p._content_eval_cursor, {'peer': 'c'})
        self.assertEqual(self.p._content_tail_retry_queue, {'peer': ['x']})

    def test_normal_upstream_timeout_preserves_cursor_without_retry(self):
        self.auto('a')
        self.p._content_eval_cursor['qb'] = 'z'
        self.assertFalse(self.run_hits(0))
        self.assertEqual(self.p._content_eval_cursor['qb'], 'z')
        self.assertFalse(self.p._content_tail_retry_queue)

    def test_failed_target_query_advances_without_false_timeout(self):
        for key in 'abc':
            self.auto(key)
        with patch.object(self.p, '_content_transfer_targets', return_value=None):
            self.assertFalse(self.run_hits())
        self.assertEqual(self.p._content_eval_cursor['qb'], 'c')
        self.assertFalse(self.p._content_tail_retry_queue)
        self.assertEqual(self.p._content_dup_unknown, set('abc'))

    def test_incremental_reuses_hits_and_single_does_not_touch_fifo(self):
        task = self.auto('a')
        self.run_hits()
        self.assertFalse(self.run_hits(incremental=True))
        self.p._content_tail_retry_queue['qb'] = ['a']
        with patch.object(self.p, '_content_library_hit', return_value=False) as hit:
            self.p._evaluate_content(self.downloader, [task], self.clock.now + 8, incremental=False, single=True)
            self.assertEqual(hit.call_args.args[2], self.clock.now + 8)
        self.assertEqual(self.p._content_tail_retry_queue['qb'], ['a'])

    def test_stop_active_duplicate_before_restore_then_publish(self):
        self.auto('paused')
        self.auto('active', state='downloading')
        self.library_file()
        order = []
        self.downloader.stop_torrents.side_effect = lambda ids: order.append(ids[0]) or True
        now = self.clock.now
        with patch.object(self.p, '_restore_content_packs', side_effect=lambda *a: order.append(a[-1])), \
                patch.object(self.p, '_publish_content_keys', side_effect=lambda *a, **kw: order.append('publish')):
            self.prepare(deadline=now + 8)
        self.assertEqual(order, ['active', now + 6, 'publish'])

    def test_active_keeps_stop_budget_when_tail_consumes_its_deadline(self):
        self.auto('paused')
        self.auto('active', state='downloading')

        def hit(task, targets, deadline, *, keys):
            if task.hash == 'paused':
                self.clock.sleep(6)
            return True

        with patch.object(self.p, '_content_library_hit', side_effect=hit):
            self.prepare(deadline=self.clock.now + 8)
        self.downloader.stop_torrents.assert_called_once_with(ids=['active'])
        self.assertEqual(self.p._content_dup_unknown, {'paused'})

    def test_active_protected_and_reserved_overlap_uses_one_of_sixty_slots(self):
        protected = self.pack('z', state='downloading')
        self.p._protected_hashes.add('z')
        self.reserve(protected)
        self.p._files_cache.clear()
        paused = self.pack('a')
        self.p.data['library_dup_state'] = {'qb': {'a': dict(added_on=paused.added_on)}}
        self.p._season_pack_fetches = 58
        now = self.clock.now
        with patch.object(self.p, '_pack_files', wraps=self.p._pack_files) as fetch:
            self.prepare(deadline=now + 8)
        self.assertEqual([(c.args[1].hash, c.args[2]) for c in fetch.call_args_list],
                         [('a', now + 6), ('z', now + 8)])
        self.assertEqual(self.p._season_pack_fetches, 60)
        self.assertTrue(self.p._content_selected_keys['z'])

    def test_protected_nonpack_reservation_beats_all_paused_pack_classes(self):
        task = self.auto('z', state='downloading')
        self.p._protected_hashes.add('z')
        self.reserve(task)
        self.reserve(self.pack('signed'))
        persisted = self.pack('persisted')
        self.p.data['library_dup_state'] = {'qb': {'persisted': dict(added_on=persisted.added_on)}}
        self.pack('ordinary')
        self.pack('protected', progress=.2, downloaded=200, completed=200)
        self.p._protected_hashes.add('protected')
        self.p._files_cache.clear()
        self.p._season_pack_fetches = 59
        with patch.object(self.p, '_pack_files', wraps=self.p._pack_files) as fetch:
            self.prepare(deadline=self.clock.now + 8)
        self.assertEqual([c.args[1].hash for c in fetch.call_args_list], ['z'])
        self.assertEqual(self.p._season_pack_fetches, 60)
        self.assertTrue({'signed', 'persisted', 'ordinary', 'protected'} <= self.p._content_dup_unknown)
        self.assertNotIn('z', self.p._content_dup_unknown)

    def test_active_then_paused_priority_then_independent_sorted_queue_cursor(self):
        for key in ('d', 'c', 'b', 'a', 'z'):
            self.pack(key, state='downloading' if key == 'z' else 'stoppedDL')
        self.p._content_eval_cursor['qb'] = 'b'
        self.p.data['season_pack_fetch_cursor'] = {'qb': 1}
        self.p.data['library_dup_state'] = {'qb': {'a': dict(added_on=self.torrents['a'].added_on)}}
        self.p._season_pack_fetches = 57
        with patch.object(self.p, '_pack_files', wraps=self.p._pack_files) as fetch:
            self.prepare(deadline=self.clock.now + 8)
        self.assertEqual([c.args[1].hash for c in fetch.call_args_list], ['z', 'a', 'c'])
        self.assertEqual(self.p.data['season_pack_fetch_cursor']['qb'], 2)

    def test_queue_deadline_applies_to_paused_priority_but_not_single_or_active(self):
        paused = self.pack('a')
        self.pack('z', state='downloading')
        packs = {k: self.p._season_pack_version(self.records[k], t.name) for k, t in self.torrents.items()}
        now = self.clock.now
        expanded, _, failed = self.p._expand_content_packs(
            self.downloader, self.torrents, packs, set(), {'a'}, now + 2, single=False, queue_deadline=now)
        self.assertEqual(set(expanded), {'z'})
        self.assertEqual(failed, {'a'})
        self.assertEqual(self.p._season_pack_fetches, 1)
        expanded, _, failed = self.p._expand_content_packs(
            self.downloader, {'a': paused}, {'a': packs['a']}, set(), set(), now + 2,
            single=True, queue_deadline=now, reserved_fetches=60)
        self.assertEqual(set(expanded), {'a'})
        self.assertFalse(failed)

    def test_reconcile_ready_at_expiry_keeps_match_and_prunes_changed_files(self):
        for key in ('a', 'b'):
            self.reserve(self.auto(key))
        self.files['b'][0].size += 1
        self.p._get_torrent_files(self.downloader, 'b', force_refresh=True)
        with patch.object(self.p, '_pack_files', side_effect=AssertionError('unexpected fetch')):
            unknown = self.p._reconcile_in_flight_reservations(
                self.downloader, self.torrents, {}, {}, self.clock.now, queue_deadline=self.clock.now - 1)
        self.assertFalse(unknown)
        self.assertEqual(set(self.p._content_in_flight_reservations), {'a'})
        self.assertNotIn('b', self.p.data['content_in_flight_reservations']['qb'])

    def test_reconcile_active_first_then_paused_expired_keeps_raw(self):
        raw = self.reserve(self.auto('a'))
        self.reserve(self.auto('z', state='downloading'))
        self.p._files_cache.clear()
        with patch.object(self.p, '_pack_files', wraps=self.p._pack_files) as fetch:
            unknown = self.p._reconcile_in_flight_reservations(
                self.downloader, self.torrents, {}, {}, self.clock.now + 2, queue_deadline=self.clock.now)
        self.assertEqual(unknown, {'a'})
        self.assertEqual(self.p._content_in_flight_reservations['a'], raw)
        self.assertEqual([c.args[1].hash for c in fetch.call_args_list], ['z'])

    def test_reconcile_late_ready_reply_is_unknown(self):
        raw = self.reserve(self.auto('a'))
        files = self.p._files_cache.pop('a')

        def fetch(*args):
            self.clock.sleep(2)
            return files

        with patch.object(self.p, '_pack_files', side_effect=fetch):
            unknown = self.p._reconcile_in_flight_reservations(
                self.downloader, self.torrents, {}, {}, self.clock.now + 8, queue_deadline=self.clock.now + 2)
        self.assertEqual(unknown, {'a'})
        self.assertEqual(self.p._content_in_flight_reservations['a'], raw)

    def test_session_cleanup_preserves_sequence_and_peer(self):
        task = self.auto('a')
        raw = self.reserve(task)
        reservations = self.p.data['content_in_flight_reservations']
        reservations.update(_seq=77, peer={'a': deepcopy(raw)})
        self.p.data['content_pack_skipped_files'] = {'qb': {'a': dict(added_on=task.added_on)}}
        self.p._content_dup_checked['a'] = self.p._content_session_sig(task)
        self.p._content_pack_checked['a'] = {}
        for cache in (self.p._started_content_keys, self.p._started_unexpanded_seasons):
            cache['a'] = (raw['sig'], set())
        self.assertTrue(self.p._cleanup_removed_session_state(task))
        self.assertEqual(self.p.data['content_in_flight_reservations'], {'_seq': 77, 'peer': {'a': raw}})
        self.assertFalse(self.p.data['content_pack_skipped_files']['qb'])
        for cache in (self.p._content_dup_checked, self.p._content_pack_checked,
                      self.p._started_content_keys, self.p._started_unexpanded_seasons):
            self.assertNotIn('a', cache)

    def test_session_cleanup_preserves_readd_and_reports_write_failures(self):
        task = self.auto('a')
        raw = self.reserve(task)
        self.p.data['content_pack_skipped_files'] = {'qb': {'a': dict(added_on=task.added_on)}}
        self.p._started_content_keys['a'] = (raw['sig'], set())
        task.added_on -= 1
        self.assertTrue(self.p._cleanup_removed_session_state(task))
        self.assertIn('a', self.p._started_content_keys)
        self.assertIn('a', self.p.data['content_pack_skipped_files']['qb'])
        self.assertIn('a', self.p.data['content_in_flight_reservations']['qb'])
        task.added_on += 1
        for method in ('_save_skipped_pack', '_delete_in_flight_entry'):
            with self.subTest(method=method), patch.object(self.p, method, return_value=False):
                self.assertFalse(self.p._cleanup_removed_session_state(task))
            self.reserve(task)
            self.p.data['content_pack_skipped_files'] = {'qb': {'a': dict(added_on=task.added_on)}}


class SkippedPackTests(ContentCase):
    pack = previous.SeasonPackTests.pack
    cover = previous.SeasonPackTests.cover
    allow = previous.SeasonPackTests.allow
    skipped = previous.SeasonPackTests.skipped

    def setUp(self):
        super().setUp()
        self.task = self.pack()
        self.row = self.cover()
        self.prepare()
        self.assertTrue(self.allow(self.task))
        self.assertEqual(self.skipped()['0']['reason'], 'library_dup')
        self.qbc.torrents_file_priority.reset_mock()

    def clear(self, verify=False):
        return self.p._zombie_pack_skip_clear(self.task, self.p._files_cache['pack'][1],
                                              verify_library=verify, deadline=self.clock.now + 5)

    def restore(self, targets=None):
        return self.p._restore_season_pack_skipped_files(
            self.downloader, self.task, targets or {}, self.clock.now + 5)

    def test_library_revalidated_and_cache_invalidated_only_in_verification_phase(self):
        with patch.object(self.p, '_content_transfer_targets', side_effect=AssertionError):
            self.assertTrue(self.clear())
        self.assertTrue(self.clear(True))
        self.assertTrue(self.p._dest_exists_cache[self.row.dest])
        Path(self.row.dest).unlink()
        self.assertFalse(self.clear(True))
        self.assertFalse(self.p._dest_exists_cache[self.row.dest])

    def test_skip_sibling_malformed_or_wrong_episode_fails_closed(self):
        item = self.skipped()['0']
        key = item['keys'][0]
        for change in (dict(reason='sibling_dup'), dict(name='other.mkv'), dict(size=7),
                       dict(keys=[]), dict(keys=[key[:-1]]), dict(keys=[key[:-1] + [2]]),
                       dict(keys=[key[:-1] + [True]]), dict(keys=[key, key])):
            with self.subTest(change=change), patch.dict(item, change):
                self.assertFalse(self.clear())
        with patch.dict(self.p._content_histories, {}, clear=True):
            self.assertFalse(self.clear())
        self.records['pack'].tmdbid = 99
        self.assertFalse(self.clear())

    def test_verify_requires_guard_fresh_transfer_and_positive_hit(self):
        self.p._enable_library_dup_guard = False
        self.assertFalse(self.clear(True))
        self.p._enable_library_dup_guard = True
        with patch.object(self.p, '_content_transfer_targets', return_value=None):
            self.assertFalse(self.clear(True))
        with patch.object(self.p, '_content_library_hit', return_value=None):
            self.assertFalse(self.clear(True))
        self.task.added_on += 1
        self.assertTrue(self.clear(True))

    def test_verify_phase_fetches_fresh_history_when_cache_cold_and_passes_fresh_to_hit(self):
        with patch.dict(self.p._content_histories, {}, clear=True):
            self.assertFalse(self.clear(False))
            self.assertTrue(self.clear(True))
        Path(self.row.dest).unlink()
        self.p._dest_exists_cache[self.row.dest] = True
        orig = self.p._content_transfer_targets
        with patch.object(self.p, '_content_transfer_targets',
                          side_effect=lambda ids, deadline: (orig(ids, deadline)[0], set())):
            self.assertFalse(self.clear(True))
        self.assertFalse(self.p._dest_exists_cache[self.row.dest])

    def test_boundary_micro_progress_stays_tracked_and_restores_after_library_loss(self):
        self.files['pack'][0].progress = .001
        self.assertTrue(self.restore(self.p._content_targets))
        self.assertIn('0', self.skipped())
        self.assertTrue(self.restore())
        self.assertFalse(self.skipped())
        self.assertEqual(self.files['pack'][0].priority, 6)

    def test_unmatched_or_missing_file_retains_skip_record(self):
        original = deepcopy(self.skipped())
        cached = self.p._files_cache['pack'][1]
        with patch.object(self.p, '_fresh_pack_files', return_value=cached[1:]):
            self.assertFalse(self.restore())
        self.files['pack'][0].size += 1
        self.assertFalse(self.restore())
        self.assertEqual(self.skipped(), original)
        self.assertIn('pack', self.p._protected_hashes)
        self.qbc.torrents_file_priority.assert_not_called()

    def test_missing_neighbor_at_initial_or_second_check_blocks_restore(self):
        self.files['pack'][0].progress = .001
        files = self.p._get_torrent_files(self.downloader, 'pack', force_refresh=True)
        missing = [files[0], files[2]]
        for responses in ([missing], [files, missing]):
            with patch.object(self.p, '_fresh_pack_files', side_effect=responses):
                self.assertFalse(self.restore())
                self.assertIn('0', self.skipped())
        self.qbc.torrents_file_priority.assert_not_called()

    def test_substantive_progress_drops_record_without_priority_rpc(self):
        self.files['pack'][0].progress = .01
        self.assertTrue(self.restore())
        self.assertFalse(self.skipped())
        self.qbc.torrents_file_priority.assert_not_called()

    def test_restore_deadline_expires_during_session_read(self):
        def late(*args):
            self.clock.sleep(5)
            return self.task

        with patch.object(self.p, '_session', side_effect=late):
            self.assertFalse(self.restore())
        self.assertIn('0', self.skipped())
        self.qbc.torrents_file_priority.assert_not_called()


class ZombieFileTests(ZombieCase):
    def test_selected_media_required_and_all_unselected_types_use_same_limits(self):
        selected = self.file('a.mkv', GIB, .84, index=1)
        for name in ('b.mkv', 'b.srt', 'b.txt'):
            file = self.file(name, 8 * GIB, 0, priority=0, index=2)
            self.assertFalse(self.p._zombie_files_eligible([file]))
            files = [selected, file]
            self.assertTrue(self.p._zombie_files_eligible(files))
            self.assertFalse(self.p._zombie_files_eligible(files, {'unselected_present': [2]}))
            file.progress = 32 * 1024 ** 2 / file.size
            self.assertTrue(self.p._zombie_files_eligible(files))
            file.progress += 1 / file.size
            self.assertFalse(self.p._zombie_files_eligible(files))
            file.progress = .001
            file.index = 3
            self.assertFalse(self.p._zombie_files_eligible(files))
            file.index = 0
            self.assertTrue(self.p._zombie_files_eligible(files))
            file.size = GIB
            for progress in (.01, 1, math.nan, True):
                file.progress = progress
                self.assertFalse(self.p._zombie_files_eligible(files))
        selected.progress = .85
        self.assertFalse(self.p._zombie_files_eligible([selected]))
        selected.name = 'a.srt'
        self.assertFalse(self.p._zombie_files_eligible([selected]))

    def test_unselected_empty_file_and_qb_suffix_both_count_as_present(self):
        self.partial()
        self.files['old'].append(self.file('old/extra.srt', priority=0))
        files = self.p._get_torrent_files(self.downloader, 'old', force_refresh=True)
        self.assertFalse(self.p._zombie_local_files_check(self.old, files)['unselected_present'])
        for suffix in ('', '.!qB'):
            path = self.root / ('old/extra.srt' + suffix)
            path.touch()
            os.utime(path, (self.old.last_activity, self.old.last_activity))
            local = self.p._zombie_local_files_check(self.old, files)
            self.assertEqual(local['unselected_present'], [1])
            self.assertFalse(self.p._zombie_files_eligible(files, local))
            path.unlink()

    def test_all_selected_skip_check_is_memory_only(self):
        self.mature()
        with patch.object(self.p, 'get_data', side_effect=AssertionError):
            self.assertTrue(self.p._zombie_pack_skip_clear(self.old, self.ready_files, verify_library=True))

    def test_movie_proof_rejects_second_unselected_video_before_history_query(self):
        self.mature()
        files = list(self.ready_files) + [self.file('extra.mkv', priority=0, index=1)]
        with patch.object(self.p, '_diskless_history', side_effect=AssertionError):
            proof = self.p._zombie_library_proof(
                self.old, files, math.inf, (self.media, self.p._zombie_history_stamp(self.record)))
        self.assertIsNone(proof)

    def test_zero_payload_unselected_sidecar_allows_real_drop_and_fresh_checks(self):
        self.partial()
        self.files['old'].append(self.file('old/extra.srt', priority=0, progress=.001))
        self.observe()
        self.observe(3 * HOUR)
        self.observe(3 * HOUR)
        self.assertTrue(self.p._zombie_ready(self.old, self.baseline, self.ready_files))
        with patch.object(self.p, '_zombie_pack_skip_clear', wraps=self.p._zombie_pack_skip_clear) as check:
            self.drop()
        self.qbc.torrents_delete.assert_called_once()
        self.assertGreaterEqual(len([c for c in check.call_args_list if c.kwargs['verify_library']]), 3)

    def test_replace_torrent_allows_boundary_side_only_for_zombie_not_zero(self):
        self.partial()
        self.files['old'].append(self.file('old/extra.srt', priority=0, progress=.001))
        self.observe()
        self.observe(3 * HOUR)
        self.observe(3 * HOUR)
        with patch.object(self.p, '_re_download_torrent', return_value=(False, 'NO_CANDIDATE')) as redl:
            self.p._replace_torrent(self.downloader, self.old, [self.old], '【僵尸清理】', '测试', source='zombie')
        redl.assert_called_once()
        with patch.object(self.p, '_re_download_torrent', return_value=(False, 'NO_CANDIDATE')) as redl_zero:
            ok, detail = self.p._replace_torrent(
                self.downloader, self.old, [self.old], '【零速换种】', '测试', source='zero')
        self.assertEqual((ok, detail), (False, None))
        redl_zero.assert_not_called()

    def test_zero_payload_media_only_allows_verified_zombie_path_and_preserves_neighbors(self):
        self.partial()
        self.files['old'].append(self.file('old/extra.mkv', priority=0, progress=.001))
        self.observe()
        self.observe(3 * HOUR)
        self.observe(3 * HOUR)
        local = self.p._zombie_ready(self.old, self.baseline, self.ready_files)
        self.assertTrue(local)
        self.assertFalse(self.p._can_delete_files(self.downloader, self.old, [self.old], self.ready_files))
        self.assertTrue(self.p._can_delete_files(
            self.downloader, self.old, [self.old], self.ready_files, zombie_local=local))
        self.torrent('peer', files=[self.file('old/extra.mkv')])
        self.assertEqual(self.drop(), 'ABORTED')
        self.qbc.torrents_delete.assert_not_called()
        self.torrents.pop('peer')
        self.drop()
        self.qbc.torrents_delete.assert_called_once()

    def test_scan_pass_checks_skip_without_library_io(self):
        self.mature()
        with patch.object(self.p, '_zombie_pack_skip_clear', return_value=False) as check:
            self.assertFalse(self.partial_queue())
        self.assertFalse(check.call_args.kwargs['verify_library'])

    def test_prepared_rechecks_local_and_library_across_all_three_paths(self):
        self.mature()
        verified = self.p._zombie_verify_old(self.downloader, self.old, self.baseline, self.evidence(), None, math.inf)
        for library, preflight in ((False, None), (True, None), (False, {'hash': 'new'})):
            verified['zombie_library'] = library
            with self.subTest(library=library, replacement=bool(preflight)), patch.object(
                    self.p, '_zombie_files_eligible', return_value=False) as gate:
                self.assertFalse(self.p._zombie_recheck_prepared(
                    self.downloader, self.old, verified, preflight, self.clock.now + 3))
                self.assertIn('unselected_present', gate.call_args.kwargs['local'])
            with patch.object(self.p, '_zombie_pack_skip_clear', return_value=False) as check:
                self.assertFalse(self.p._zombie_recheck_prepared(
                    self.downloader, self.old, verified, preflight, self.clock.now + 3))
                self.assertTrue(check.call_args.kwargs['verify_library'])
                self.assertEqual(check.call_args.kwargs['deadline'], self.clock.now + 3)


class StallTests(ZombieCase):
    def test_invalid_stall_metrics_rebuild_and_fail_memory_check(self):
        self.mature()
        good = deepcopy(self.baseline)
        bad = [dict(stall_since=0), dict(last_observed_ts=self.clock.now + 1), dict(observations=True),
               dict(observations=0), dict(effective_stall_seconds=math.nan), dict(effective_stall_seconds=-1),
               dict(effective_stall_seconds=6 * HOUR + .1), dict(freeze_interrupted_gap=1),
               dict(plugin_rotation='bad'), dict(stall_since=self.clock.now + 1)]
        for changes in bad:
            with self.subTest(changes=changes):
                self.p.data['zombie_stall_state']['qb']['old'] = dict(good, **changes)
                self.assertFalse(self.p._valid_zombie_stall_metrics(self.baseline, self.clock.now))
                self.assertFalse(self.p._zombie_drop_still_safe_memory(self.old, self.baseline))
                self.observe()
                self.assertEqual(self.baseline['observations'], 1)
                self.assertEqual(self.baseline['effective_stall_seconds'], 0)
                self.assertIs(self.baseline['freeze_interrupted_gap'], False)

    def test_legacy_and_non_mapping_rows_start_new_observation(self):
        self.mature()
        legacy = deepcopy(self.baseline)
        legacy.pop('effective_stall_seconds')
        legacy.pop('freeze_interrupted_gap')
        for invalid in (legacy, None, ['bad']):
            self.p.data['zombie_stall_state']['qb']['old'] = invalid
            self.observe(1)
            self.assertEqual(self.baseline['stall_since'], self.clock.now)
            self.assertEqual(self.baseline['observations'], 1)
            self.assertEqual(self.baseline['effective_stall_seconds'], 0)

    def test_freeze_retains_baseline_and_excludes_whole_interrupted_gap(self):
        self.partial()
        self.observe(3 * HOUR)
        before = deepcopy(self.baseline)
        self.p.data['zombie_zero_sources'] = {'qb': {'old': {}}, 'peer': {'old': {}}}
        self.p._schedule_tables.pop('zombie_zero_sources', None)
        self.p._spool_frozen = True
        self.clock.sleep(4 * HOUR)
        self.p._update_zombie_stall_state(self.downloader, [self.old])
        self.assertEqual(self.baseline, dict(before, freeze_interrupted_gap=True))
        self.assertEqual(self.p.data['zombie_zero_sources'], {'qb': {}, 'peer': {'old': {}}})
        self.p._spool_frozen = False
        self.observe(4 * HOUR)
        self.assertEqual(self.baseline['effective_stall_seconds'], 3 * HOUR)
        self.assertEqual(self.baseline['stall_since'], before['stall_since'])
        self.assertFalse(self.baseline['freeze_interrupted_gap'])
        self.assertFalse(self.p._zombie_drop_still_safe_memory(self.old, self.baseline))
        self.observe(3 * HOUR)
        self.assertTrue(self.p._zombie_drop_still_safe_memory(self.old, self.baseline))
        self.assertEqual(self.p._zombie_stall_sig(before), self.p._zombie_stall_sig(self.baseline))

    def test_freeze_partial_snapshot_only_touches_visible_tasks(self):
        self.partial()
        self.p.data['zombie_stall_state']['qb']['hidden'] = deepcopy(self.baseline)
        self.p._spool_frozen = True
        self.p._observe_zombie_sources([self.old])
        self.assertTrue(self.baseline['freeze_interrupted_gap'])
        self.assertFalse(self.p.data['zombie_stall_state']['qb']['hidden']['freeze_interrupted_gap'])
        self.p._update_zombie_stall_state(self.downloader, [self.old])
        self.assertNotIn('hidden', self.p.data['zombie_stall_state']['qb'])
        self.p._clear_zombie_observations()
        self.assertFalse(self.p.data['zombie_stall_state']['qb'])

    def test_freeze_rejects_interruptions_bad_metrics_lost_ownership_and_rotation(self):
        self.partial()
        original = deepcopy(self.baseline)
        tables = self.p._zombie_interruptions()
        for table in ('probe_paused', 'probe_pause_pending', 'probe_speed_meta', 'file_upload_guard',
                      'spool_paused', 'partfile_pending', 'threshold_paused_owners'):
            changed = deepcopy(tables)
            changed[table]['old'] = dict(added_on=self.old.added_on, ts=self.clock.now,
                                         downloader='qb', guard_paused=True)
            self.p._schedule_tables.pop('zombie_stall_state', None)
            self.p.data['zombie_stall_state']['qb']['old'] = deepcopy(original)
            self.p._clear_zombie_observations([self.old], tables=changed)
            self.assertFalse(self.p.data['zombie_stall_state']['qb'], table)
        for change in (dict(plugin_rotation={'active': True}), dict(managed_paused=False),
                       dict(paths=[]), dict(observations=False), dict(time_active=0), dict(downloaded=1)):
            self.p._schedule_tables.pop('zombie_stall_state', None)
            self.p.data['zombie_stall_state']['qb']['old'] = dict(original, **change)
            self.p._clear_zombie_observations([self.old])
            self.assertFalse(self.p.data['zombie_stall_state']['qb'], change)

    def test_twenty_four_hour_freeze_limit_and_unseen_brake(self):
        self.partial()
        self.observe(HOUR)
        self.p._record_spool_brake_ts('qb', self.clock.now + 10)
        self.observe(24 * HOUR)
        self.assertEqual(self.baseline['effective_stall_seconds'], HOUR)
        self.p._record_spool_brake_ts('qb', self.clock.now + 10)
        self.observe(24 * HOUR + 1)
        self.assertEqual(self.baseline['observations'], 1)
        self.assertEqual(self.baseline['effective_stall_seconds'], 0)
        self.p._spool_frozen = True
        self.clock.sleep(24 * HOUR + 1)
        self.p._update_zombie_stall_state(self.downloader, [self.old])
        self.assertFalse(self.p.data['zombie_stall_state']['qb'])

    def test_unobserved_freeze_requires_unchanged_activity(self):
        self.partial()
        self.observe(60)
        now = self.clock.now
        self.p.data['spool_backpressure_state'] = {'qb': {'freeze_windows': [[now + 1, now + 3]]}}
        self.old.time_active += 1
        self.observe(10)
        self.assertEqual(self.baseline['observations'], 1)
        self.assertEqual(self.baseline['effective_stall_seconds'], 0)

    def test_overlap_windows_boundaries_and_invalid_data_fail_closed(self):
        state = self.p.data.setdefault('spool_backpressure_state', {}).setdefault('qb', {})
        for windows in (None, {}, [1], [[1]], [[1, 2, 3]], [[0, 1]], [[1, math.inf]], [[3, 2]],
                        [[5, 6], [4, 5]], [[1, 11]], [[20, None]], [[12, 18]], [[1, None]]):
            state['freeze_windows'] = windows
            self.assertTrue(self.p._has_freeze_or_brake_overlap(10, 20), windows)
        state['freeze_windows'] = [(1, 10), (21, None)]
        for stamp, expected in ((10, False), (11, True), (20, True), (21, False), (None, True), (False, True)):
            state['last_brake_ts'] = stamp
            self.assertEqual(self.p._has_freeze_or_brake_overlap(10, 20), expected)

    def test_phase_c_pure_memory_and_cross_downloader_override(self):
        self.mature()
        with patch.object(self.p, 'get_data', side_effect=AssertionError):
            self.assertTrue(self.p._zombie_drop_still_safe_memory(self.old, self.baseline))
            self.assertFalse(self.p._zombie_drop_still_safe_memory(
                self.old, dict(self.baseline, freeze_interrupted_gap=True)))
            self.assertFalse(self.p._zombie_drop_still_safe_memory(
                self.old, dict(self.baseline, effective_stall_seconds=20)))
            self.p._spool_frozen = True
            self.assertFalse(self.p._zombie_drop_still_safe_memory(self.old, self.baseline))
        self.p.data['zombie_stall_state']['peer'] = {'old': deepcopy(self.baseline)}
        self.assertTrue(self.p._content_holder_yielded_for('peer', self.old))
        self.assertFalse(self.p._content_holder_yielded_for('qb', self.old))
        self.p.data['spool_speed_limit'] = {'peer': dict(active=False, uncertain=True)}
        self.assertFalse(self.p._content_holder_yielded_for('peer', self.old))
        with patch.object(self.p, '_spool_freeze_or_brake_active', side_effect=RuntimeError):
            self.assertFalse(self.p._content_holder_yielded_for('peer', self.old))


class BrakeTimestampTests(SpoolCase):
    def setUp(self):
        super().setUp()
        self.limits = [512, 77]
        self.downloader.get_speed_limit.side_effect = lambda: tuple(self.limits)
        self.downloader.set_speed_limit.side_effect = self.set_limit

    def set_limit(self, download_limit, upload_limit):
        self.limits[:] = [download_limit, upload_limit]
        return True

    def apply(self):
        self.p._apply_spool_speed_limit(self.downloader, {'freeze_epoch': 1})

    def test_activation_confirmation_release_and_monotonic_timestamp(self):
        self.apply()
        self.assertEqual(self.state['last_brake_ts'], self.clock.now)
        self.clock.sleep(10)
        self.p.data['spool_speed_limit']['qb']['uncertain'] = True
        self.apply()
        self.assertEqual(self.state['last_brake_ts'], self.clock.now)
        self.clock.sleep(10)
        self.assertTrue(self.p._release_spool_speed_limit_for('qb', self.downloader))
        self.assertNotIn('qb', self.p.data['spool_speed_limit'])
        self.assertEqual(self.state['last_brake_ts'], self.clock.now)
        self.p._record_spool_brake_ts('qb', self.clock.now - 10)
        self.assertEqual(self.state['last_brake_ts'], self.clock.now)

    def test_manual_override_and_failed_apply_record_brake_without_inactive_release(self):
        self.downloader.set_speed_limit.side_effect = lambda **kwargs: False
        self.apply()
        self.assertEqual(self.state['last_brake_ts'], self.clock.now)
        self.assertNotIn('qb', self.p.data['spool_speed_limit'])
        self.downloader.set_speed_limit.side_effect = self.set_limit
        self.apply()
        self.limits[0] = 100
        self.clock.sleep(5)
        self.apply()
        self.assertEqual(self.state['last_brake_ts'], self.clock.now)
        self.assertTrue(self.p.data['spool_speed_limit']['qb']['manual_override'])

    def test_no_brake_no_state_and_timestamp_failure_does_not_block_release(self):
        self.limits[0] = 1
        self.apply()
        self.assertNotIn('spool_backpressure_state', self.p.data)
        self.limits[0] = 512
        self.apply()
        save = self.p.save_data

        def fail(table, data):
            return False if table == 'spool_backpressure_state' else save(table, data)

        with patch.object(self.p, 'save_data', side_effect=fail):
            self.assertTrue(self.p._release_spool_speed_limit_for('qb', self.downloader))
        self.assertNotIn('qb', self.p.data['spool_speed_limit'])
        self.assertEqual(self.limits, [512, 77])
