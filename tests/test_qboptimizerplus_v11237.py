"""v1.12.37 快轮隔离与限量预检、主轮二遍零I/O快路径与分批隔离、纯解析缓存、完成占位凭证撤销、上传缓存停滞豁免、低积压最小让位回滚与切换表规范化离线回归。"""

import json
import math
from copy import copy, deepcopy
from datetime import datetime
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from test_qboptimizerplus_v1121 import ROOT
from test_qboptimizerplus_v1127 import SchedulingReplay
from test_qboptimizerplus_v11230 import ContentCase, Obj
from test_qboptimizerplus_v11236 import GuardCase, MOVIE, SEASON, episode


class _CustomStr:
    def __init__(self, text):
        self.text = text

    def __str__(self):
        return self.text


class ManifestAndPureParseTests(GuardCase):
    def test_manifest_and_history_v11237(self):
        manifest = json.loads((ROOT / 'package.v2.json').read_text())
        plugin = manifest['QbOptimizerPlus']
        self.assertEqual(self.p.plugin_version, '1.12.37')
        self.assertEqual(plugin['version'], '1.12.37')
        self.assertIn('v1.12.37', plugin['history'])
        self.assertEqual(next(iter(plugin['history'])), 'v1.12.37')

    def test_pure_parse_cache_handles_file_sig_change_for_9s_task_across_rounds(self):
        task = self.auto('a')
        self.library_file()
        original = self.p._content_version_keys
        parse_calls = []

        def slow_parse(row, name, *args, **kwargs):
            if row is self.records['a']:
                parse_calls.append(name)
                self.clock.sleep(9)
            return original(row, name, *args, **kwargs)

        with patch.object(self.p, '_content_version_keys', side_effect=slow_parse):
            # Pass 1 (20s -> tail_deadline 17s): parses in 9s and warms pure parse cache
            self.prepare(deadline=self.clock.now + 20)
            self.assertIn('a', self.p._content_dup_checked)
            self.assertEqual(len(parse_calls), 1)
            # Simulate L3249 file warmup changing file_sig None -> READY
            self.p._get_torrent_files(self.downloader, 'a')
            # Pass 2 (10s -> tail_deadline 7.5s): hits pure parse cache in 0ms while still reloading history
            for _ in range(3):
                self.prepare(incremental=True, deadline=self.clock.now + 10)
                self.assertIn('a', self.p._content_dup_checked)
                self.assertNotIn('a', self.p._content_dup_unknown)
                self.assertEqual(len(parse_calls), 1)

    def test_pure_parse_freeze_distinguishes_int_float_bool_containers_and_supports_enum(self):
        from app.schemas.types import MediaType
        self.assertNotEqual(self.p._freeze_parse_val(42), self.p._freeze_parse_val(42.0))
        self.assertNotEqual(self.p._freeze_parse_val([1]), self.p._freeze_parse_val([True]))
        self.assertNotEqual(self.p._freeze_parse_val((1, 2)), self.p._freeze_parse_val([1, 2]))
        frozen_enum = self.p._freeze_parse_val(MediaType.MOVIE)
        self.assertIsNot(frozen_enum, self.p._UNCACHEABLE)
        self.assertEqual(frozen_enum[0], 'Enum')

        # MediaType.MOVIE task parses once and hits cache on incremental after file_sig warmup
        task = self.auto('enum_task')
        self.records['enum_task'].type = MediaType.MOVIE
        original = self.p._content_version_keys
        calls = 0

        def slow_enum(*args, **kwargs):
            nonlocal calls
            calls += 1
            self.clock.sleep(9)
            return original(*args, **kwargs)

        with patch.object(self.p, '_content_version_keys', side_effect=slow_enum):
            self.prepare(deadline=self.clock.now + 20)
            self.assertIn('enum_task', self.p._content_dup_checked)
            self.p._get_torrent_files(self.downloader, 'enum_task')
            self.prepare(incremental=True, deadline=self.clock.now + 10)
            self.assertIn('enum_task', self.p._content_dup_checked)
            self.assertEqual(calls, 1)

        # Changing tmdbid int 42 -> float 42.0 invalidates cache and yields empty version keys
        self.records['enum_task'].tmdbid = 42.0
        self.p._files_cache['enum_task'][1][0].name = 'changed.mkv'
        self.prepare(incremental=True, deadline=self.clock.now + 10)
        self.assertEqual(self.p._content_keys['enum_task'], set())

    def test_live_source_change_in_note_date_ts_never_cached(self):
        task = self.auto('src')
        self.records['src'].username = 'manual_user'
        self.records['src'].note = json.dumps({'source': 'Subscribe|1'})
        self.prepare()
        self.assertIn('src', self.p._content_auto)
        # Change note to non-subscribe and warm files -> must re-evaluate source live as manual
        self.records['src'].note = json.dumps({'source': 'Manual|1'})
        self.p._get_torrent_files(self.downloader, 'src')
        self.prepare(incremental=True)
        self.assertNotIn('src', self.p._content_auto)
        self.assertIn('src', self.p._content_dup_checked)

    def test_multi_uncacheable_slow_tasks_and_fast_item_all_commit_in_pass2(self):
        # Codex Round 6 P0-1: two 4.5s uncacheable tasks + 1 cached fast item all commit cleanly
        fast = self.auto('fast', tmdb=42)
        s1 = self.auto('slow1', tmdb=43)
        s2 = self.auto('slow2', tmdb=44)
        self.records['slow1'].resolution = _CustomStr('2160p')
        self.records['slow2'].resolution = _CustomStr('2160p')
        original = self.p._content_version_keys

        def timed_parse(row, name, *args, **kwargs):
            if isinstance(getattr(row, 'resolution', None), _CustomStr):
                self.clock.sleep(4.5)
            return original(row, name, *args, **kwargs)

        with patch.object(self.p, '_content_version_keys', side_effect=timed_parse):
            self.prepare(deadline=self.clock.now + 20)
            self.assertEqual(set(self.p._content_dup_checked), {'fast', 'slow1', 'slow2'})
            for key in ('fast', 'slow1', 'slow2'):
                self.p._get_torrent_files(self.downloader, key)
            # Compute expanded Pass 2 budget just like L3444
            total_uncache = sum(
                rec[1] for k, rec in self.p._content_last_parse_elapsed.items()
                if rec[2] and k in self.torrents
                and self.p._content_session_sig(self.torrents[k])[:4] == rec[0]
                and self.p._content_dup_checked.get(k) != self.p._content_session_sig(self.torrents[k])
            )
            self.assertGreaterEqual(total_uncache, 9.0)
            inc_budget = max(10.0, min(30.0, total_uncache + 4.0))
            self.prepare(incremental=True, deadline=self.clock.now + inc_budget)
            self.assertEqual(set(self.p._content_dup_checked), {'fast', 'slow1', 'slow2'})
            self.assertFalse(self.p._content_dup_unknown)


class IncrementalIsolationAndCompletedTests(GuardCase):
    def test_stage_a_commits_before_four_slow_paused_partial_packs_force_refresh(self):
        # Codex Round 4 P0-1: healthy 'a' + 4 READY paused partial packs each taking 1.9s on forced refresh
        self.auto('a', tmdb=42)
        for i in range(4):
            pk = self.pack(f'pack{i}', progress=0.2, file_progress=(0.1, 0), tmdb=50 + i)
            self.p._get_torrent_files(self.downloader, pk.hash)
        self.prepare(deadline=self.clock.now + 20)
        self.assertIn('a', self.p._content_dup_checked)

        orig_files = self.qbc.torrents_files.side_effect

        def slow_pack_files(*args, **kwargs):
            self.clock.sleep(1.9)
            return orig_files(*args, **kwargs)

        with patch.object(self.qbc, 'torrents_files', side_effect=slow_pack_files):
            self.prepare(incremental=True, deadline=self.clock.now + 10)
        # Healthy 'a' stays checked in Stage A despite 4x1.9s = 7.6s forced pack refreshes
        self.assertIn('a', self.p._content_dup_checked)
        self.assertNotIn('a', self.p._content_dup_unknown)

    def test_b1a_commits_before_completed_release_query_hangs_10s(self):
        # Codex Round 5 P0-1: 'a=42' sig-changed commits BEFORE 'done=43' sleeps 10s in _query_completed_transfers
        self.auto('a', tmdb=42)
        done = self.finish(self.auto('done', tmdb=43))
        self.prepare(deadline=self.clock.now + 20)
        self.assertIn('a', self.p._content_dup_checked)
        self.p._get_torrent_files(self.downloader, 'a')

        def slow_completed_query(*args, **kwargs):
            self.clock.sleep(10)
            return None

        with patch.object(self.p, '_query_completed_transfers', side_effect=slow_completed_query):
            self.prepare(incremental=True, deadline=self.clock.now + 10)
        self.assertIn('a', self.p._content_dup_checked)
        self.assertNotIn('a', self.p._content_dup_unknown)
        self.assertIn(done.hash, self.p._local_active_holders)

    def test_b1a_isolated_from_b2b_unknown_and_b1b_new_tail_failures(self):
        # Codex Round 4/5 P0-2: B1a a=42 commits independently even if B2b=43 or B1b=44 fails DB query
        self.auto('a', tmdb=42)
        self.auto('u', name='No resolution', progress=0.2, tmdb=43)
        self.prepare(deadline=self.clock.now + 20)
        self.assertEqual(self.p._prev_local_unknown_tmdbs, {43})
        self.p._get_torrent_files(self.downloader, 'a')
        self.auto('newb', tmdb=44)

        orig_targets = self.p._content_transfer_targets

        def selective_fail(ids, deadline):
            if 43 in ids or 44 in ids:
                return None
            return orig_targets(ids, deadline)

        with patch.object(self.p, '_content_transfer_targets', side_effect=selective_fail):
            self.prepare(incremental=True, deadline=self.clock.now + 10)
        self.assertIn('a', self.p._content_dup_checked)
        self.assertNotIn('a', self.p._content_dup_unknown)
        self.assertIn('u', self.p._content_dup_unknown)
        self.assertIn('newb', self.p._content_dup_unknown)

    def test_step0_mem_only_avoids_slow_persisted_spool_read_before_b1a(self):
        # Codex Round 6 Step 0 boundary: paused reservation must not call slow persisted spool get_data before B1a
        self.auto('a', tmdb=42)
        res_task = self.auto('res', tmdb=43, progress=0.2)
        self.reserve(res_task, versions=(('movie', 43, '2160p', 'SDR', ''),))
        self.prepare(deadline=self.clock.now + 20)
        self.p._get_torrent_files(self.downloader, 'a')
        self.p._enable_zombie_partial_clean = True
        self.p._enable_auto_redownload = True
        orig_get = self.p.get_data

        def slow_spool_data(key):
            if key == 'spool_speed_limit':
                self.clock.sleep(10)
            return orig_get(key)

        with patch.object(self.p, 'get_data', side_effect=slow_spool_data):
            self.prepare(incremental=True, deadline=self.clock.now + 10)
        self.assertIn('a', self.p._content_dup_checked)
        self.assertNotIn('a', self.p._content_dup_unknown)

    def test_deferred_completed_commit_and_stale_credential_revocation_on_conflict_and_redownload(self):
        # Pass 1: done=42 verified released -> credential published
        done = self.finish(self.auto('AbC', tmdb=42))
        row42 = self.library_file('Knot.2021.2160p.mkv', tmdbid=42, download_hash='AbC')
        self.prepare()
        self.assertIn((MOVIE, 'abc'), self.p._verified_released)
        self.assertNotIn('AbC', self.p.data.get('content_completed_pending', {}).get('qb', {}))

        # Codex Round 6 P0-2: same hash AbC restarts downloading (50% active) while target still exists
        done.state = 'downloading'
        done.progress = 0.5
        self.prepare(incremental=True)
        self.assertIn('AbC', self.p._local_active_holders)
        self.assertNotIn((MOVIE, 'abc'), self.p._verified_released)
        snap = self.p.data['content_dup_active_keys']['qb']
        self.assertEqual(snap['verified_released_keys'], [])

        # Codex Round 4/5 New P0: completed task 42 has same-path conflict 43 in Stage B -> hold restored & credential revoked
        done.state = 'uploading'
        done.progress = 1.0
        done.completion_on = self.clock.now
        self.p._verified_released[(MOVIE, 'abc')] = self.clock.now
        self.auto('conf', tmdb=43)
        self.rows.append(self.row('Knot.2021.2160p.mkv', tmdbid=43, type='movie', download_hash='conf',
                                  dest=row42.dest, date=self.clock.now + 1))
        self.prepare(incremental=True)
        self.assertIn('AbC', self.p._local_active_holders)
        self.assertNotIn((MOVIE, 'abc'), self.p._verified_released)

    def test_save_completed_pending_verify_even_unchanged_blocks_stale_table_publish(self):
        # Codex Round 6 P1-4: _save_completed_pending(name, {}, {}, verify_even_unchanged=True) must read back
        self.p.data['content_completed_pending'] = {'qb': {'done': dict(
            sig=['done', self.clock.now, 'Movie', [''] * 4], hold_since=self.clock.now,
            tmdbs=[42], fallback_keys=[list(MOVIE)], fallback_seasons=[])}}
        self.assertTrue(self.p._save_completed_pending('qb', {}, {}, verify_even_unchanged=False))
        self.assertFalse(self.p._save_completed_pending('qb', {}, {}, verify_even_unchanged=True))


class QuickRefillQualificationAndIsolationTests(GuardCase):
    def test_quick_refill_never_pollutes_main_retry_queue_and_bounds_tail_to_24(self):
        self.p._qb_add_stopped = True
        self.p._enable_download_threshold = True
        for i in range(40):
            self.auto(f'm{i:03}', tags='MoviePilot', tmdb=100 + i)
        self.p._quick_mode = True
        self.p._quick_budget_hint = 100 * 1024 ** 3
        self.p._content_eval_cursor['qb'] = 'm005'
        self.prepare(deadline=self.clock.now + 8)
        self.assertFalse(self.p._content_tail_retry_queue)
        self.assertEqual(self.p._content_eval_cursor['qb'], 'm005')
        self.assertEqual(len(self.p._content_dup_checked), self.p.QUICK_CONTENT_TAIL_MAX)
        self.assertEqual(len(self.p._content_dup_unknown), 40 - self.p.QUICK_CONTENT_TAIL_MAX)
        # Ordinary unselected items do not trigger global unknown
        self.assertFalse(self.p._local_content_unknown)

    def test_quick_refill_bucket0_rejects_clean_miss_untagged_and_rotates_bucket0b_with_zero_implicit_db(self):
        # Codex Round 4/5 P1-B: 24 untagged clean-miss hot + 1 valid cold tagged 'z' -> 'z' always wins
        self.p._qb_add_stopped = True
        self.p._enable_download_threshold = True
        self.p._quick_mode = True
        self.p._quick_budget_hint = 100 * 1024 ** 3
        for i in range(24):
            t = self.auto(f'u{i:02}', tags='', size=1024 ** 3, num_seeds=50, tmdb=200 + i)
            self.p._mp_sources[t.hash] = False
        z = self.auto('z_valid', tags='MoviePilot', size=2 * 1024 ** 3, num_seeds=1, tmdb=999)
        tasks = dict(self.torrents)
        selected, skipped = self.p._select_quick_content_tail(tasks, sorted(tasks), {}, set(), {})
        self.assertIn('z_valid', selected)
        self.assertEqual(len(selected), 24)
        self.assertEqual(len(skipped), 1)

        # Bucket 0b rotation: 25 unqueried untagged items -> 25th selected on second round; zero implicit get_by_hash in _owner_paths
        self.torrents.clear()
        self.p._mp_sources.clear()
        self.p._quick_untagged_cursor.clear()
        for i in range(25):
            self.auto(f'b{i:02}', tags='', size=1024 ** 3, tmdb=300 + i)
        sel1, skip1 = self.p._select_quick_content_tail(dict(self.torrents), sorted(self.torrents), {}, set(), {})
        self.assertEqual(len(sel1), 24)
        self.assertEqual(skip1, {'b24'})
        sel2, _ = self.p._select_quick_content_tail(dict(self.torrents), sorted(self.torrents), {}, set(), {})
        self.assertIn('b24', sel2)

        # Verify _owner_paths in quick_mode never calls _get_download_history for unqueried untagged 25th task
        with patch.object(self.p, '_get_download_history', side_effect=AssertionError('implicit DB call!')):
            paths = self.p._owner_paths(self.downloader, self.torrents['b24'])
        self.assertTrue(paths)


class ReadOnlyEvidenceAndSpoolStallTests(GuardCase):
    def test_readonly_upload_blocked_preserves_formal_caches_and_404_diskless_owner(self):
        # Codex Round 4/6 P1-D: read_only=True must not pollute _evidence_cache, _files_cache, _transfer_index, or _external_gone_hashes
        old = self.auto('old', state='stoppedUP', progress=1.0, files=[self.file('Movie.mkv', progress=1.0)])
        cur = self.auto('cur', state='stalledDL', progress=0.95, files=[self.file('Movie.mkv', progress=0.95)])
        self.p._ownership_torrents = [old, cur]
        self.p._files_cache['old'] = ('READY', self.files['old'])
        self.p._transfer_index['cur'] = ('sig', [])
        self.p._window_records['old'] = ['keep']
        # Cross-seed transfer record pointing to 'old' whose files call raises NotFound404Error
        self.rows.append(self.row('Movie.mkv', download_hash='old', src=str(self.root / 'Movie.mkv'),
                                  dest=str(self.library / 'Movie.mkv')))

        class NotFound404Error(Exception):
            pass

        orig_files = self.qbc.torrents_files.side_effect

        def files_with_404(torrent_hash=None, **kwargs):
            if torrent_hash == 'old':
                raise NotFound404Error('gone')
            return orig_files(torrent_hash=torrent_hash, **kwargs)

        self.qbc.torrents_info.return_value = []
        with patch.object(self.qbc, 'torrents_files', side_effect=files_with_404):
            self.p._upload_blocked(self.downloader, cur, refresh=True, read_only=True)
        # Formal caches completely untouched!
        self.assertNotIn('cur', self.p._evidence_cache)
        self.assertIn('cur', self.p._readonly_evidence_cache)
        self.assertIn('old', self.p._files_cache)
        self.assertIn('cur', self.p._transfer_index)
        self.assertIn('old', self.p._window_records)
        self.assertNotIn('old', self.p._external_gone_hashes)

    def test_spool_completing_stall_exempts_after_30min_and_fail_closes_on_freeze_or_limit(self):
        self.p._enable_spool_guard = True
        self.p._spool_snapshot = dict(available=True, capacity=100 * 1024 ** 3, free=60 * 1024 ** 3, pending_count=0)
        self.p._spool_admit_bytes = 50 * 1024 ** 3
        self.downloader.get_speed_limit = Mock(return_value=(0, 0))
        t = self.auto('st', state='stalledDL', progress=0.95, dlspeed=0, num_seeds=0,
                      time_active=3600, added_on=self.clock.now - 3600, amount_left=int(0.5 * 1024 ** 3),
                      files=[self.file('Big.mkv', size=10 * 1024 ** 3, progress=0.95)])
        (self.root / 'Big.mkv').write_bytes(b'x')
        self.p._files_cache['st'] = ('READY', self.files['st'])
        self.p._ownership_torrents = [t]

        with patch.object(self.p, '_refresh_spool'):
            # 3 samples spanning 1800s -> exempt on 3rd
            self.p._apply_spool_guard(self.downloader, [t])
            self.assertEqual(self.p._completing_bytes, 10 * 1024 ** 3)
            self.advance(900)
            self.p._apply_spool_guard(self.downloader, [t])
            self.assertEqual(self.p._completing_bytes, 10 * 1024 ** 3)
            self.advance(900)
            self.p._apply_spool_guard(self.downloader, [t])
            self.assertEqual(self.p._completing_bytes, 0)

            # Speed limit active -> zero exemption (fail-closed)
            self.downloader.get_speed_limit.return_value = (1024, 0)
            self.p._apply_spool_guard(self.downloader, [t])
            self.assertEqual(self.p._completing_bytes, 10 * 1024 ** 3)

            # Freeze overlap -> zero exemption (fail-closed)
            self.downloader.get_speed_limit.return_value = (0, 0)
            self.p.data['spool_backpressure_state'] = {'qb': {'freeze_windows': [[self.clock.now - 100, self.clock.now - 50]]}}
            self.p._apply_spool_guard(self.downloader, [t])
            self.assertEqual(self.p._completing_bytes, 10 * 1024 ** 3)


class LowBacklogYieldRollbackAndSwitchSafetyTests(SchedulingReplay):
    def test_corrupted_threshold_switch_safe_across_all_entry_points(self):
        # Codex Round 5 P1-H: corrupted non-dict list & non-mapping/string/future ts never crash
        self.plugin.data['threshold_switch'] = [{'ts': 1}]
        self.plugin._prune_downloader_state('qb', [])
        self.plugin.data['threshold_pause_pending'] = {'qb': {'x': dict(ts=self.clock.time(), added_on=100)}}
        t = self.sized('x', 2, state='stoppedDL', added_on=100)
        self.plugin._recheck_threshold_pause_pending([t])
        self.assertIsInstance(self.plugin.data['threshold_switch'], dict)

        # Promote probe with corrupted list threshold_switch
        self.plugin.data['threshold_switch'] = [{'ts': 1}]
        self.downloader.get_free_space = Mock(return_value=100)
        self.plugin._get_free_space_gb = Mock(return_value=100.0)
        self.plugin._files_cache['x'] = ('READY', self.files['x'])
        self.plugin._promote_probe(self.downloader, t, 10 * 1024 ** 3, set())
        self.assertIsInstance(self.plugin.data['threshold_switch'], dict)

        # _sample_low_throughput, _sample_stalled, _drain_select, _quick_paused_candidates with malformed entries
        bad_switch = 'not-a-dict'
        self.plugin.data['slow_backlog_state'] = {'qb': {'x': dict(added_on=100, slow_streak=0, fast_streak=0, confirmed_slow=False)}}
        self.assertFalse(self.plugin._sample_low_throughput(t, True, bad_switch, self.clock.time()))
        self.assertFalse(self.plugin._sample_stalled(t, True, {'action': 'resume', 'ts': 'bad'}, {}, self.clock.time()))
        self.plugin._fair_round = 1
        res = self.plugin._drain_select(
            [('x', 1, 1)], 10, set(), set(), {'x'}, {'x': {'credit': 1.0}},
            {'x': {'action': 'pause', 'ts': 'bad'}}, [], set(), set())
        self.assertIn('chosen', res)

    def test_low_backlog_minimal_yield_per_item_stop_and_rollback_with_real_occupancy_and_hold_suppression(self):
        # Two 8 GiB 90% stalled sprint tasks + one 8 GiB healthy waiting task in 16 GiB budget
        # Minimal pruning pauses ONLY 1 sprint task (not 2!), and if sub fails to start, rolls back cleanly
        # even when old is confirmed_dead with empty search miss (4-hop suppress_new_miss)!
        now = self.clock.time()
        s1 = self.sized('s1', 8, state='stalledDL', dlspeed=0, num_seeds=0, num_complete=0,
                        progress=0.90, time_active=3600, added_on=now - 3600)
        s2 = self.sized('s2', 8, state='stalledDL', dlspeed=0, num_seeds=0, num_complete=0,
                        progress=0.90, time_active=3600, added_on=now - 3600)
        sub = self.sized('sub', 8, state='stoppedDL', progress=0.1, added_on=now - 100)
        for h in ('s1', 's2'):
            self.torrents[h].amount_left = 8 * 1024 ** 3
            self.files[h][0].progress = 0.90
            self.files[h][0].size = int(80 * 1024 ** 3)
            (self.root / f'{h}.mkv').write_bytes(b'x')
        (self.root / 'sub.mkv').write_bytes(b'x')
        self.plugin.data['threshold_paused'] = ['sub']
        self.plugin.data['threshold_paused_owners'] = {'qb': {'sub': sub.added_on}}
        self.plugin.data['speed_ema'] = {'sub': 25.0}
        self.plugin.data['low_backlog_stall_state'] = {
            'qb': {
                h: dict(added_on=self.torrents[h].added_on, since=now - 1800, last_ts=now - 300, samples=3,
                        snapshot=[0.90, self.torrents[h].downloaded, self.torrents[h].completed,
                                  self.torrents[h].amount_left])
                for h in ('s1', 's2')
            }
        }
        self.budget(16)
        self.plugin.MAX_MOVE_HEADROOM_BYTES = 0
        self.plugin._enable_spool_guard = False
        # Mark s2 (selected by minimal pruning: s1 drops first lexicographically) as confirmed_dead with empty search miss
        self.plugin._confirmed_dead.update({'s1', 's2'})
        self.plugin.data['replacement_miss_scoped'] = {
            'qb': {
                h: dict(ts=now - 60, added_on=self.torrents[h].added_on, downloader='qb',
                        identity_verified=True, search_succeeded=True, reason='NO_CANDIDATE')
                for h in ('s1', 's2')
            }
        }

        # Make sub fail explicitly during _try_start -> triggers real-occupancy rollback of s1!
        orig_try = self.plugin._try_start

        def fail_sub_only(downloader_obj, torrent, *args, **kwargs):
            if torrent.hash == 'sub':
                self.plugin._last_start_status = 'rejected'
                self.plugin._last_start_reason = 'test_sub_failed'
                return False
            return orig_try(downloader_obj, torrent, *args, **kwargs)

        with patch.object(self.plugin, '_try_start', side_effect=fail_sub_only):
            self.schedule()

        # Only 1 sprint task (s2) was paused (minimal pruning!), and after sub failed, s2 rolled back cleanly!
        stopped_ids = [call.kwargs.get('ids') or call.args[0] for call in self.downloader.stop_torrents.call_args_list]
        self.assertEqual(stopped_ids, [['s2']])
        self.assertEqual(s1.state, 'stalledDL')
        self.assertEqual(s2.state, 'downloading')
        # Rollback did NOT create a spurious 21600s replacement_resume_hold!
        self.assertNotIn('s2', self.plugin.data.get('replacement_resume_hold', {}).get('qb', {}))

    def test_resume_path_clear_min_reserved_floor_protects_incumbent_quota(self):
        # Codex Round 4/5 P1-G: base=0, MAX=4, incumbent uses reads=2 + reserved=2 -> trial C needing 1 uncached read blocked!
        self.plugin.MAX_RESUME_OWNER_READS = 4
        self.plugin._resume_owner_reads = 2
        self.plugin._resume_reserved_reads = 0
        t = self.sized('c', 2, state='stoppedDL', progress=0.2)
        occupied = Mock()
        occupied.conflict_owners.return_value = {'uncached_owner'}
        ok = self.plugin._resume_path_clear(
            self.downloader, t, {'/dl/c'}, occupied, {'c'}, final=False, min_reserved_floor=2)
        self.assertFalse(ok)
        self.assertTrue(self.plugin._last_resume_clear_quota_limited)
        # No RPC was made to fetch uncached_owner's files!
        self.assertEqual(self.plugin._resume_owner_reads, 2)

    def test_low_backlog_yield_early_break_on_partial_sub_invalidation_keeps_second_sprint_running(self):
        # Codex Round 4/5 P1-E: old1=8G, old2=8G; sub x=8G stays valid, sub y becomes 9G live after stopping old1 ->
        # loop breaks BEFORE pausing old2! old2 keeps running, x starts, y is rejected without over-stopping.
        now = self.clock.time()
        s1 = self.sized('s1', 8, state='stalledDL', dlspeed=0, num_seeds=0, num_complete=0,
                        progress=0.90, time_active=3600, added_on=now - 3600)
        s2 = self.sized('s2', 8, state='stalledDL', dlspeed=0, num_seeds=0, num_complete=0,
                        progress=0.90, time_active=3600, added_on=now - 3600)
        sub_x = self.sized('sub_x', 8, state='stoppedDL', progress=0.1, added_on=now - 100)
        sub_y = self.sized('sub_y', 8, state='stoppedDL', progress=0.1, added_on=now - 99)
        for h in ('s1', 's2'):
            self.torrents[h].amount_left = 8 * 1024 ** 3
            self.files[h][0].progress = 0.90
            self.files[h][0].size = int(80 * 1024 ** 3)
            (self.root / f'{h}.mkv').write_bytes(b'x')
        (self.root / 'sub.mkv').write_bytes(b'x')
        for h in ('s1', 's2', 'sub_x', 'sub_y'):
            (self.root / f'{h}.mkv').write_bytes(b'x')
        self.plugin.data['threshold_paused'] = ['sub_x', 'sub_y']
        self.plugin.data['threshold_paused_owners'] = {'qb': {'sub_x': sub_x.added_on, 'sub_y': sub_y.added_on}}
        self.plugin.data['speed_ema'] = {'sub_x': 30.0, 'sub_y': 25.0}
        self.plugin.data['low_backlog_stall_state'] = {
            'qb': {
                h: dict(added_on=self.torrents[h].added_on, since=now - 1800, last_ts=now - 300, samples=3,
                        snapshot=[0.90, self.torrents[h].downloaded, self.torrents[h].completed,
                                  self.torrents[h].amount_left])
                for h in ('s1', 's2')
            }
        }
        self.budget(16)
        self.plugin.MAX_MOVE_HEADROOM_BYTES = 0
        self.plugin._enable_spool_guard = False

        orig_stop = self.downloader.stop_torrents.side_effect
        def stop_and_grow_y(ids=None, **kwargs):
            res = orig_stop(ids=ids, **kwargs) if orig_stop else True
            # After stopping first sprint task, sub_y grows to 9 GiB live so remaining sub_y no longer fits!
            self.files['sub_y'][0].size = int(10 * 1024 ** 3)
            self.torrents['sub_y'].size = int(10 * 1024 ** 3)
            return res

        with patch.object(self.downloader, 'stop_torrents', side_effect=stop_and_grow_y) as stop_mock:
            self.schedule()

        # Only 1 stop_torrents call (for s1); s2 was NEVER stopped! sub_x started, sub_y stayed stopped!
        self.assertEqual(stop_mock.call_count, 1)
        self.assertEqual(s2.state, 'stalledDL')
        self.assertEqual(sub_x.state, 'downloading')
        self.assertEqual(sub_y.state, 'stoppedDL')

    def test_low_backlog_two_task_rollback_uses_real_occupancy_and_handles_zero_remaining_running_task(self):
        # Codex Round 5/6 P1-F: 16 GiB budget; s1=8G, s2=8G both yielded for sub_x=8G, sub_y=8G;
        # both subs fail to start -> rollback restarts s1 (which actually takes 9G on disk/spool!) ->
        # s2 needing 8G exceeds remaining 7G budget and is NOT restarted! Also a running task with
        # remaining==0 (absent from info) must never trigger KeyError during rollback/occupancy calc.
        now = self.clock.time()
        z0 = self.sized('z0', 1, state='downloading', progress=0.9999, dlspeed=0, added_on=now - 500)
        self.files['z0'][0].progress = 1.0
        (self.root / 'z0.mkv').write_bytes(b'x')
        s1 = self.sized('s1', 8, state='stalledDL', dlspeed=0, num_seeds=0, num_complete=0,
                        progress=0.90, time_active=3600, added_on=now - 3600)
        s2 = self.sized('s2', 8, state='stalledDL', dlspeed=0, num_seeds=0, num_complete=0,
                        progress=0.90, time_active=3600, added_on=now - 3600)
        sub_x = self.sized('sub_x', 8, state='stoppedDL', progress=0.1, added_on=now - 100)
        sub_y = self.sized('sub_y', 8, state='stoppedDL', progress=0.1, added_on=now - 99)
        for h in ('s1', 's2'):
            self.torrents[h].amount_left = 8 * 1024 ** 3
            self.files[h][0].progress = 0.90
            self.files[h][0].size = int(80 * 1024 ** 3)
            (self.root / f'{h}.mkv').write_bytes(b'x')
        (self.root / 'sub.mkv').write_bytes(b'x')
        for h in ('s1', 's2', 'sub_x', 'sub_y'):
            (self.root / f'{h}.mkv').write_bytes(b'x')
        self.plugin.data['threshold_paused'] = ['sub_x', 'sub_y']
        self.plugin.data['threshold_paused_owners'] = {'qb': {'sub_x': sub_x.added_on, 'sub_y': sub_y.added_on}}
        self.plugin.data['speed_ema'] = {'sub_x': 30.0, 'sub_y': 25.0}
        self.plugin.data['low_backlog_stall_state'] = {
            'qb': {
                h: dict(added_on=self.torrents[h].added_on, since=now - 1800, last_ts=now - 300, samples=3,
                        snapshot=[0.90, self.torrents[h].downloaded, self.torrents[h].completed,
                                  self.torrents[h].amount_left])
                for h in ('s1', 's2')
            }
        }
        self.budget(16)
        self.plugin.MAX_MOVE_HEADROOM_BYTES = 0
        self.plugin._enable_spool_guard = False

        orig_try = self.plugin._try_start
        def fail_subs_and_inflate_s1(downloader_obj, torrent, *args, **kwargs):
            if torrent.hash in ('sub_x', 'sub_y'):
                self.plugin._last_start_status = 'rejected'
                self.plugin._last_start_reason = 'test_fail'
                return False
            if torrent.hash == 's1':
                # Simulate s1 live remaining growing to 9 GiB right as it rolls back!
                self.files['s1'][0].size = int(90 * 1024 ** 3)
                self.torrents['s1'].size = int(90 * 1024 ** 3)
            return orig_try(downloader_obj, torrent, *args, **kwargs)

        with patch.object(self.plugin, '_try_start', side_effect=fail_subs_and_inflate_s1):
            self.schedule()

        # s1 rolled back (taking 9 GiB real occupancy); s2 (needing 8 GiB > 7 GiB left) stays stopped (no overcommit!)
        self.assertEqual(s1.state, 'downloading')
        self.assertEqual(s2.state, 'stoppedDL')

    def test_p0_1_early_break_and_inflated_rollback_never_overcommit_via_refill(self):
        # Repro A: early break on s2 gaining a seed must trim sub_y & keep real spare=0 so extra(8G) cannot start!
        now = self.clock.time()
        s1 = self.sized('s1', 8, state='stalledDL', dlspeed=0, num_seeds=0, num_complete=0,
                        progress=0.90, time_active=3600, added_on=now - 3600)
        s2 = self.sized('s2', 8, state='stalledDL', dlspeed=0, num_seeds=0, num_complete=0,
                        progress=0.90, time_active=3600, added_on=now - 3600)
        sub_x = self.sized('sub_x', 8, state='stoppedDL', progress=0.1, added_on=now - 100)
        sub_y = self.sized('sub_y', 8, state='stoppedDL', progress=0.1, added_on=now - 99)
        extra = self.new('extra', size=8 * 1024 ** 3, state='stoppedDL', added_on=now - 50,
                         files=[self.file('extra.mkv', size=8 * 1024 ** 3)])
        for h in ('s1', 's2'):
            self.torrents[h].amount_left = 8 * 1024 ** 3
            self.files[h][0].progress = 0.90
            self.files[h][0].size = int(80 * 1024 ** 3)
        for h in ('s1', 's2', 'sub_x', 'sub_y'):
            (self.root / f'{h}.mkv').write_bytes(b'x')
        self.plugin.data['threshold_paused'] = ['sub_x', 'sub_y']
        self.plugin.data['threshold_paused_owners'] = {'qb': {'sub_x': sub_x.added_on, 'sub_y': sub_y.added_on}}
        self.plugin.data['speed_ema'] = {'sub_x': 30.0, 'sub_y': 25.0}
        self.plugin.data['low_backlog_stall_state'] = {
            'qb': {
                h: dict(added_on=self.torrents[h].added_on, since=now - 1800, last_ts=now - 300, samples=3,
                        snapshot=[0.90, self.torrents[h].downloaded, self.torrents[h].completed,
                                  self.torrents[h].amount_left])
                for h in ('s1', 's2')
            }
        }
        self.budget(16)
        self.plugin.MAX_MOVE_HEADROOM_BYTES = 0
        self.plugin._enable_spool_guard = False

        orig_stop = self.downloader.stop_torrents.side_effect
        def stop_and_wake_s2(ids=None, **kwargs):
            res = orig_stop(ids=ids, **kwargs) if orig_stop else True
            s2.num_seeds = 1
            return res

        with patch.object(self.downloader, 'stop_torrents', side_effect=stop_and_wake_s2):
            self.schedule()
        # Only s2 + sub_x running (16 GiB <= 16 GiB); extra MUST stay stopped!
        self.assertEqual(s2.state, 'stalledDL')
        self.assertEqual(sub_x.state, 'downloading')
        self.assertEqual(sub_y.state, 'stoppedDL')
        self.assertEqual(extra.state, 'stoppedDL')

    def test_p0_1_inflated_rollback_blocks_refill_overcommit(self):
        # Repro B: s1 rolls back at 9 GiB real occupancy in 16 GiB budget -> real spare=7 GiB -> 8 GiB extra MUST NOT start!
        now = self.clock.time()
        s1 = self.sized('s1', 8, state='stalledDL', dlspeed=0, num_seeds=0, num_complete=0,
                        progress=0.90, time_active=3600, added_on=now - 3600)
        s2 = self.sized('s2', 8, state='stalledDL', dlspeed=0, num_seeds=0, num_complete=0,
                        progress=0.90, time_active=3600, added_on=now - 3600)
        sub_x = self.sized('sub_x', 8, state='stoppedDL', progress=0.1, added_on=now - 100)
        sub_y = self.sized('sub_y', 8, state='stoppedDL', progress=0.1, added_on=now - 99)
        extra = self.new('extra', size=8 * 1024 ** 3, state='stoppedDL', added_on=now - 50,
                         files=[self.file('extra.mkv', size=8 * 1024 ** 3)])
        for h in ('s1', 's2'):
            self.torrents[h].amount_left = 8 * 1024 ** 3
            self.files[h][0].progress = 0.90
            self.files[h][0].size = int(80 * 1024 ** 3)
        for h in ('s1', 's2', 'sub_x', 'sub_y'):
            (self.root / f'{h}.mkv').write_bytes(b'x')
        self.plugin.data['threshold_paused'] = ['sub_x', 'sub_y']
        self.plugin.data['threshold_paused_owners'] = {'qb': {'sub_x': sub_x.added_on, 'sub_y': sub_y.added_on}}
        self.plugin.data['speed_ema'] = {'sub_x': 30.0, 'sub_y': 25.0}
        self.plugin.data['low_backlog_stall_state'] = {
            'qb': {
                h: dict(added_on=self.torrents[h].added_on, since=now - 1800, last_ts=now - 300, samples=3,
                        snapshot=[0.90, self.torrents[h].downloaded, self.torrents[h].completed,
                                  self.torrents[h].amount_left])
                for h in ('s1', 's2')
            }
        }
        self.budget(16)
        self.plugin.MAX_MOVE_HEADROOM_BYTES = 0
        self.plugin._enable_spool_guard = False

        orig_try = self.plugin._try_start
        def fail_subs_and_inflate_s1(downloader_obj, torrent, *args, **kwargs):
            if torrent.hash in ('sub_x', 'sub_y'):
                self.plugin._last_start_status = 'rejected'
                self.plugin._last_start_reason = 'test_fail'
                return False
            if torrent.hash == 's1':
                self.files['s1'][0].size = int(90 * 1024 ** 3)
                self.torrents['s1'].size = int(90 * 1024 ** 3)
            return orig_try(downloader_obj, torrent, *args, **kwargs)

        with patch.object(self.plugin, '_try_start', side_effect=fail_subs_and_inflate_s1):
            self.schedule()
        self.assertEqual(s1.state, 'downloading')
        self.assertEqual(s2.state, 'stoppedDL')
        self.assertEqual(extra.state, 'stoppedDL')

    def test_p1_2_quick_refill_corrupted_threshold_switch_no_typeerror(self):
        # Corrupted list threshold_switch must not raise TypeError inside _quick_refill_locked after starting a task
        now = self.clock.time()
        t = self.new('qx', size=2 * 1024 ** 3, state='stoppedDL', added_on=now - 10,
                     files=[self.file('qx.mkv', size=2 * 1024 ** 3)])
        self.plugin.data['threshold_switch'] = [{'ts': 1}]
        self.plugin.data['backlog_drain_state'] = {'qb': True}
        self.plugin.data['optimization_finished'] = 0
        self.budget(50)
        self.plugin._enabled = True
        self.plugin._downloaders = ['qb']
        self.plugin.MAX_MOVE_HEADROOM_BYTES = 0
        self.plugin._enable_spool_guard = False
        with patch.object(self.plugin, '_QbOptimizerPlus__get_downloader', return_value=self.downloader), \
             patch.object(self.plugin, '_refresh_spool', side_effect=lambda: setattr(self.plugin, '_spool_admit_bytes', math.inf)):
            started = self.plugin.quick_refill()
        self.assertEqual(started, 1)
        self.assertEqual(t.state, 'downloading')
        self.assertIsInstance(self.plugin.data['threshold_switch'], dict)
        self.assertIn('qx', self.plugin.data['threshold_switch'])

    def test_p1_3_low_backlog_stall_state_persists_last_entry_deletion(self):
        # Clearing the last entry in low_backlog_stall_state must persist empty dict so next round doesn't resurrect it
        now = self.clock.time()
        s1 = self.sized('s1', 4, state='stalledDL', dlspeed=0, num_seeds=2, num_complete=2,
                        progress=0.90, time_active=3600, added_on=now - 3600)
        s1.amount_left = 4 * 1024 ** 3
        self.files['s1'][0].progress = 0.90
        self.files['s1'][0].size = int(40 * 1024 ** 3)
        (self.root / 's1.mkv').write_bytes(b'x')
        self.plugin.data['low_backlog_stall_state'] = {
            'qb': {
                's1': dict(added_on=s1.added_on, since=now - 1500, last_ts=now - 300, samples=2,
                           snapshot=[0.90, s1.downloaded, s1.completed, s1.amount_left])
            }
        }
        self.budget(50)
        self.plugin._enable_spool_guard = False
        self.schedule()
        self.assertEqual(self.plugin.data.get('low_backlog_stall_state', {}).get('qb', {}), {})


class ReviewAuditClosureTests(GuardCase):
    def test_p0_2_cross_subbatch_uses_all_affected_ids_for_both_add_and_conflict_removal(self):
        # Repro A: b in b1a_fast updates tmdb=42 -> a in b0_same_sig must re-verify and confirm library hit!
        self.auto('a', tmdb=42)
        self.auto('b', tmdb=42)
        res = self.auto('res', tmdb=42, progress=0.2)
        self.reserve(res, versions=(MOVIE,))
        self.prepare()
        self.assertNotIn('a', self.p._library_dup_confirmed)
        self.library_file('Knot.2021.2160p.mkv', tmdbid=42)
        self.p._get_torrent_files(self.downloader, 'b')
        self.prepare(incremental=True)
        self.assertIn('b', self.p._library_dup_confirmed)
        self.assertIn('a', self.p._library_dup_confirmed)

        # Repro B: a (tmdb=42, uncacheable) confirmed in Pass 1; b (tmdb=43) conflicts same dest in Pass 2 -> a MUST drop confirmed!
        self.torrents.clear()
        self.records.clear()
        self.rows.clear()
        self.p._reset_run_state()
        self.p._content_dup_checked.clear()
        self.p._library_dup_confirmed.clear()
        self.p._content_targets.clear()
        self.p._content_targets_ids.clear()
        self.p._content_targets_by_dest.clear()
        self.p._content_targets_by_tmdb.clear()
        a2 = self.auto('a2', tmdb=42)
        self.records['a2'].resolution = _CustomStr('2160p')
        b2 = self.auto('b2', tmdb=43)
        row42 = self.library_file('Knot.2021.2160p.mkv', tmdbid=42)
        self.prepare()
        self.assertIn('a2', self.p._library_dup_confirmed)
        self.rows.append(self.row('Knot.2021.2160p.mkv', tmdbid=43, type='movie',
                                  dest=row42.dest, date=self.clock.now + 1))
        self.p._get_torrent_files(self.downloader, 'b2')
        self.prepare(incremental=True)
        self.assertNotIn('a2', self.p._library_dup_confirmed)
        self.assertIn('a2', self.p._content_dup_checked)

    def test_p1_1_empty_completed_save_verify_failure_revokes_and_marks_global_unknown(self):
        # Both Pass 1 and Pass 2: completed==prev_completed=={} with concurrent stale storage row on read-back ->
        # _verified_released cleared & global unknown=True (use tmdb=99 so Pass 1 affected_ids={42} doesn't pre-revoke it)
        self.auto('a', tmdb=42)
        self.prepare()
        ver99 = ('movie', 99, '2160p', 'SDR', '')
        stale_row = {'qb': {'done': dict(
            sig=['done', self.clock.now, 'Movie99', [''] * 4], hold_since=self.clock.now,
            tmdbs=[99], fallback_keys=[list(ver99)], fallback_seasons=[])}}

        for inc in (True, False):
            self.p._verified_released[(ver99, 'done')] = self.clock.now
            self.p.data['content_completed_pending'] = {'qb': {}}
            orig_get = self.p.get_data
            reads = [0]

            def get_with_concurrent_stale(key):
                if key == 'content_completed_pending':
                    reads[0] += 1
                    if reads[0] >= 2:
                        return deepcopy(stale_row)
                return orig_get(key)

            with patch.object(self.p, 'get_data', side_effect=get_with_concurrent_stale):
                self.prepare(incremental=inc)
            self.assertEqual(self.p._verified_released, {}, f'incremental={inc}')
            self.assertTrue(self.p._local_content_unknown, f'incremental={inc}')
            self.assertEqual(self.p.data['content_dup_active_keys']['qb']['verified_released_keys'], [], f'incremental={inc}')

    def test_p1_4_spool_guard_clears_completing_stall_during_speed_limit(self):
        # Samples at t=0, t=900; speed limit active at t=1200 must clear stall table so t=1800 starts fresh (no exempt!)
        self.p._enable_spool_guard = True
        self.p._spool_snapshot = dict(available=True, capacity=100 * 1024 ** 3, free=60 * 1024 ** 3, pending_count=0)
        self.p._spool_admit_bytes = 50 * 1024 ** 3
        self.downloader.get_speed_limit = Mock(return_value=(0, 0))
        t = self.auto('st', state='stalledDL', progress=0.95, dlspeed=0, num_seeds=0,
                      time_active=3600, added_on=self.clock.now - 3600, amount_left=int(0.5 * 1024 ** 3),
                      files=[self.file('Big.mkv', size=10 * 1024 ** 3, progress=0.95)])
        (self.root / 'Big.mkv').write_bytes(b'x')
        self.p._files_cache['st'] = ('READY', self.files['st'])
        self.p._ownership_torrents = [t]
        with patch.object(self.p, '_refresh_spool'):
            self.p._apply_spool_guard(self.downloader, [t])
            self.advance(900)
            self.p._apply_spool_guard(self.downloader, [t])
            self.advance(300)
            self.downloader.get_speed_limit.return_value = (100 * 1024, 0)
            self.p._apply_spool_guard(self.downloader, [t])
            self.assertEqual(self.p.data.get('spool_completing_stall', {}).get('qb', {}), {})
            self.advance(600)
            self.downloader.get_speed_limit.return_value = (0, 0)
            self.p._apply_spool_guard(self.downloader, [t])
            self.assertEqual(self.p._completing_bytes, 10 * 1024 ** 3)

    def test_p1_5_remaining_deferred_holder_exit_refreshes_and_rechecks_stage_a(self):
        # Pass 1: h is protected_holder holding tmdb=42; a (tmdb=42) checked not in library.
        # Pass 2: 42 enters library; h drops protection, enters b1b as manual -> Stage A 'a' MUST recheck and confirm dup!
        h = self.auto('h', tmdb=42, state='downloading', progress=0.5)
        self.p._protected_hashes.add('h')
        self.auto('a', tmdb=42)
        self.prepare()
        self.assertIn('a', self.p._content_dup_checked)
        self.assertNotIn('a', self.p._library_dup_confirmed)

        self.library_file('Knot.2021.2160p.mkv', tmdbid=42)
        self.p._protected_hashes.discard('h')
        h.state = 'stoppedDL'
        h.progress = 0.0
        self.records['h'].username = 'manual_user'
        self.records['h'].note = json.dumps({'source': 'Manual|1'})
        self.prepare(incremental=True)
        self.assertIn('a', self.p._library_dup_confirmed)

    def test_p2_1_quick_tail_bucket0a_mixed_recovery_and_new_tie_no_typeerror(self):
        # Mixing paused recovery and new candidate in bucket_0a under non-normal recovery mode must never raise TypeError
        self.p._qb_add_stopped = True
        self.p._enable_download_threshold = True
        self.p._quick_mode = True
        self.p._quick_budget_hint = 100 * 1024 ** 3
        self.p._quick_recovery_mode = 'soft'
        p1 = self.auto('p1', tags='MoviePilot', size=2 * 1024 ** 3, progress=0.5, num_seeds=5, tmdb=501)
        n1 = self.auto('n1', tags='MoviePilot', size=2 * 1024 ** 3, progress=0.0, num_seeds=5, tmdb=502)
        n1.added_on = p1.added_on
        self.p.data['threshold_paused'] = ['p1']
        self.p.data['threshold_paused_owners'] = {'qb': {'p1': p1.added_on}}
        sel, _ = self.p._select_quick_content_tail(dict(self.torrents), ['p1', 'n1'], {}, set(), {})
        self.assertEqual(set(sel), {'p1', 'n1'})
