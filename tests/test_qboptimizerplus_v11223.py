"""v1.12.23 活跃试跑、同会话等待、部分站换种及只读诊断。"""

import json
import math
from copy import copy, deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from test_qboptimizerplus_v1121 import GIB, Meta
from test_qboptimizerplus_v11220 import HOUR, MIB, ZombieCase
from test_qboptimizerplus_v11221 import TrialCase


def log_records(logger, prefix):
    return [json.loads(message[len(prefix):]) for call in logger.info.call_args_list
            if (message := call.args[0]).startswith(prefix)]


class ActiveTrialTests(TrialCase):
    def test_release(self):
        package = json.loads((Path(__file__).resolve().parents[1] / 'package.v2.json').read_text())['QbOptimizerPlus']
        self.assertGreaterEqual(tuple(map(int, self.p.plugin_version.split('.'))), (1, 12, 23))
        self.assertEqual(package['version'], self.p.plugin_version)
        self.assertTrue(package['history']['v1.12.23'])
        for key, expected in dict(SLOW_TRIAL_MIN_SECONDS=300, SLOW_TRIAL_MIN_SPAN_SECONDS=240,
                                  SLOW_TRIAL_STALE_SAMPLE_SECONDS=450, SLOW_TRIAL_EARLY_CREDIT_CAP=.5,
                                  SLOW_TRIAL_FAIL_MBPS=.1, SLOW_TRIAL_FAIL_DELTA_BYTES=5 * MIB,
                                  SLOW_TRIAL_MIN_SAMPLES=2, SLOW_TRIAL_COOLDOWN_SECONDS=21600,
                                  ULTRA_SLOW_WAIT_SECONDS=21600, IDENTITY_DIGEST_CHANGED_SECONDS=3600,
                                  IDENTITY_DIGEST_UNCHANGED_SECONDS=86400).items():
            self.assertEqual(getattr(self.p, key), expected)
        keys = set(self.p.SLOW_TRIAL_OPEN_KEYS)
        self.assertTrue({'first_sample_ts', 'last_speed_mbps'} <= keys)
        self.assertFalse(keys & {'paused_at', 'until', 'failed_at', 'added_on', 'last_resume_seq'})

    def trial(self, *, active=300, elapsed=300, span=240, stale=0, avg=.02, first=.02, last=.02, ema=.02):
        task = self.old()
        self.p._track_slow_trial_resume(task)
        entry = self.trials['old']
        start = self.clock.now
        self.assertEqual((entry['first_sample_ts'], entry['last_speed_mbps']), (0, None))
        task.time_active += active
        task.downloaded += round(avg * max(active, 0) * MIB)
        self.clock.sleep(elapsed)
        self.p._sample_slow_trial(task, True, first, self.clock.now - stale - span)
        self.p._sample_slow_trial(task, True, last, self.clock.now - stale)
        self.mark_slow(task, ema)
        self.credit = {'old': dict(credit=5, ts=start)}
        return task

    def finish(self, task, **flags):
        return self.p._finish_slow_trial_pause(task, self.clock.now, self.credit, **({'confirmed': True} | flags))

    def test_active_average_sample_span_age_and_speed_boundaries(self):
        cases = [
            (dict(avg=.0999), True), (dict(avg=.10), False), (dict(avg=.1001), False),
            (dict(avg=.25), False), (dict(avg=.50), False),
            (dict(active=299), False), (dict(active=300), True), (dict(elapsed=299), False),
            (dict(span=239), False), (dict(span=240), True),
            (dict(elapsed=720, stale=450), True), (dict(elapsed=720, stale=451), False),
            (dict(elapsed=1800, avg=.11), False), (dict(last=.1), False), (dict(ema=.1), False),
        ]
        for args, expected in cases:
            with self.subTest(**args):
                task = self.trial(**args)
                self.assertIs(self.finish(task), expected)
                self.assertEqual('until' in self.trials['old'], expected)
                self.assertEqual(self.credit['old']['credit'], 0 if expected else 5)
                self.assertFalse(set(self.trials['old']) & set(self.p.SLOW_TRIAL_OPEN_KEYS))

    def test_peak_and_36_mib_do_not_veto_slow_average_and_timers_expire_together(self):
        task = self.trial(active=1800, elapsed=1800, first=4)
        entry = self.trials['old']
        self.p._sample_slow_trial(task, True, 5, self.clock.now)
        self.assertEqual(entry['valid_samples'], 2)
        self.assertEqual(entry['first_sample_ts'], self.clock.now - 240)
        self.assertEqual(entry['last_speed_mbps'], .02)
        self.assertTrue(entry['had_progress'])
        self.assertEqual(entry['max_delta'], 36 * MIB)
        self.assertTrue(self.finish(task))
        self.assertEqual(entry['paused_at'], entry['failed_at'])
        self.assertEqual(entry['until'], self.clock.now + 21600)
        self.owned(task)
        self.clock.sleep(21600)
        self.assertFalse(self.p._trial_cooling(task))
        self.assertFalse(self.p._ultra_slow_waiting(task, self.p._threshold_owners(), {}, self.clock.now))
        self.schedule()
        self.assertEqual(task.state, 'downloading')

    def test_bad_samples_or_counter_reversals_discard_evidence(self):
        for change in (dict(first_sample_ts=0), dict(first_sample_ts=self.clock.now - 1),
                       dict(last_sample_ts=math.inf), dict(last_speed_mbps=None), dict(last_speed_mbps=False),
                       dict(resume_active=None), dict(resume_active=9999), dict(max_delta=7 * MIB)):
            with self.subTest(change=change):
                task = self.trial()
                self.trials['old'].update(change)
                self.assertFalse(self.finish(task))
                self.assertEqual(self.credit['old']['credit'], 5)

    def test_early_cap_only_once_and_never_increases_credit(self):
        for credit in (.25, 6):
            task = self.trial(active=299, avg=0)
            self.credit['old']['credit'] = credit
            self.assertFalse(self.finish(task))
            self.assertEqual(self.credit['old'], dict(credit=min(credit, .5), ts=self.clock.now))
            self.assertNotIn('until', self.trials['old'])
            self.assertEqual(self.trials['old']['paused_at'], self.clock.now)
            self.credit['old']['credit'] = 2
            self.assertFalse(self.finish(task))
            self.assertEqual(self.credit['old']['credit'], 2)

    def test_counter_rollback_during_invalid_sample_also_consumes_trial(self):
        for field in ('time_active', 'downloaded'):
            task = self.old()
            self.p._track_slow_trial_resume(task)
            setattr(task, field, getattr(task, field) - 1)
            self.assertTrue(self.p._sample_slow_trial(task, False, None, self.clock.now))
            self.assertFalse(set(self.trials['old']) & set(self.p.SLOW_TRIAL_OPEN_KEYS))

    def test_guards_apply_to_both_failure_and_early_cap(self):
        for active in (299, 300):
            for guard in ('limit', 'emergency', 'pending', 'guarded', 'ema', 'bytes', 'session', 'disabled'):
                with self.subTest(active=active, guard=guard):
                    task = self.trial(active=active, avg=0, ema=.1 if guard == 'ema' else .02)
                    task.dl_limit = 1 if guard == 'limit' else 0
                    if guard == 'bytes':
                        task.downloaded -= 1
                    if guard == 'session':
                        task.added_on += 1
                    with patch.multiple(self.p, _emergency_low_disk=guard == 'emergency',
                                        _fresh_fast_track=guard != 'disabled'):
                        self.assertFalse(self.finish(task, confirmed=guard != 'pending', guarded=guard == 'guarded'))
                    self.assertEqual(self.credit['old']['credit'], 5)
                    self.assertNotIn('until', self.trials['old'])
        for guard in ('peak', 'downloaded', 'unconfirmed', 'young'):
            task = self.trial(active=299, first=.1 if guard == 'peak' else 0, avg=.02 if guard == 'downloaded' else 0)
            if guard == 'unconfirmed':
                self.p._schedule_entries('slow_backlog_state')['old']['confirmed_slow'] = False
            if guard == 'young':
                task.time_active = 1799
                self.trials['old']['resume_active'] = 1500
            self.assertFalse(self.finish(task))
            self.assertEqual(self.credit['old']['credit'], 5)
        task = self.trial()
        task.dl_limit = True
        self.assertTrue(self.finish(task))

    def test_real_pause_increments_cap_metric_and_preserves_compact_switch(self):
        task = self.old(state='downloading')
        self.p._track_slow_trial_resume(task)
        self.p.data['wait_credit'] = {'old': dict(credit=5, ts=self.clock.now)}
        self.clock.sleep(299)
        task.time_active += 299
        self.budget(1)
        self.schedule()
        self.assertEqual(task.state, 'stoppedDL')
        self.assertEqual(self.admission['fresh']['trial_early_capped'], 1)
        self.assertEqual(self.admission['fresh']['slow_trial_failed'], 0)
        self.assertEqual(self.p.data['threshold_switch']['old'], dict(action='pause', ts=self.clock.now))
        self.assertEqual(self.p.data['wait_credit']['old']['credit'], .5)


class UltraSlowWaitingTests(TrialCase):
    def test_old_large_waits_then_recovers_at_exact_boundary(self):
        task = self.old()
        self.owned(task)
        self.p._finish_slow_trial_pause(task, self.clock.now - 21599, {}, confirmed=True)
        self.schedule()
        self.assertEqual(self.admission['fresh']['ultra_slow_waiting'], 1)
        self.assertEqual(self.admission['fresh']['slow_probe_old'], 0)
        self.assertEqual(task.state, 'stoppedDL')
        self.next_round(1)
        self.metrics()
        self.schedule()
        self.assertEqual(self.admission['fresh']['ultra_slow_waiting'], 0)
        self.assertEqual(self.admission['fresh']['slow_probe_old'], 1)
        self.assertEqual(task.state, 'downloading')

    def test_wait_removes_fair_rotation_and_only_ranking_credit(self):
        self.p.BACKLOG_DRAIN_ENTER = 1
        self.p.data['slow_fair_counter'] = {'qb': self.p.SLOW_FAIR_INTERVAL - 1}
        a, b, c = self.old('a', left=6), self.old('b', left=6), self.old('c', left=6, ema=.1)
        self.owned(a, b, c)
        self.budget(1)
        self.p.data['wait_credit'] = {key: dict(credit=.75, ts=self.clock.now) for key in 'abc'}
        self.p.data['wait_credit']['a']['credit'] = 6
        self.p.data['threshold_switch'] = {key: dict(action='pause', ts=self.clock.now - age)
                                           for key, age in zip('abc', (21599, 21600, 21599))}
        with patch.object(self.p, '_drain_select', wraps=self.p._drain_select) as select:
            self.schedule()
        args = select.call_args.args
        self.assertEqual(args[9], {'b', 'c'})
        values = {key: value for key, weight, value in args[0]}
        self.assertAlmostEqual(values['b'] - values['a'], .75, places=3)
        self.assertEqual(self.p.data['wait_credit']['a']['credit'], 6)
        self.assertEqual(self.admission['fresh']['ultra_slow_waiting'], 1)

    def test_spool_pause_timestamp_requires_confirmation_and_does_not_slide(self):
        task = self.old(state='downloading')
        self.p._enable_spool_guard = True
        self.p._spool_frozen = True
        with patch.object(self.p, '_spool_blocked', return_value=True):
            self.p._apply_spool_guard(self.downloader, self.snapshot())
            self.assertNotIn('old', self.trials)
            self.assertEqual(task.state, 'stoppedDL')
            self.p._apply_spool_guard(self.downloader, self.snapshot())
            paused = self.clock.now
            self.clock.sleep(300)
            self.p._apply_spool_guard(self.downloader, self.snapshot())
        self.assertEqual(self.trials['old'], dict(added_on=task.added_on, paused_at=paused))

    def test_owner_and_fallback_are_session_scoped(self):
        task = self.old()
        now = self.clock.now
        owners = {'old': task.added_on}
        switch = dict(action='pause', ts=now - 1200)
        waiting = self.p._ultra_slow_waiting
        self.assertTrue(waiting(task, owners, switch, now))
        for changes in (dict(action='resume'), dict(ts=False), dict(ts=now + 1), dict(ts=task.added_on - 1),
                        dict(added_on=task.added_on - 1), dict(downloader='other')):
            self.assertFalse(waiting(task, owners, switch | changes, now))
        self.assertFalse(waiting(task, {}, switch, now))
        self.assertFalse(waiting(task, owners, {}, now))
        self.trials['old'] = dict(added_on=task.added_on, paused_at=now - 21600)
        self.assertFalse(waiting(task, owners, switch, now))
        self.trials['old']['paused_at'] = now - 50
        task.added_on = now - 10
        self.assertFalse(waiting(task, {'old': task.added_on}, switch, now))

    def test_disabled_preserves_legacy_selection(self):
        task = self.old()
        self.owned(task)
        self.trials['old'] = self.entry(task, paused_at=self.clock.now - 50)
        self.p._fresh_fast_track = False
        self.schedule()
        self.assertEqual(task.state, 'downloading')
        self.assertNotIn('fresh', self.admission)


class PartialSearchTests(ZombieCase):
    def setUp(self):
        super().setUp()
        self.p._redownload_min_seeders = 1
        self.p._search_sites.append(2)
        self.sites.get_indexers.return_value.append(dict(self.site, id=2, domain='two.example', name='第二站'))

    @staticmethod
    def page(*rows):
        return dict(status='OK', rows=list(rows), raw_count=len(rows))

    def pages_result(self, *outcomes):
        self.p._zombie_query_site_page = Mock(side_effect=outcomes)
        audit = {}
        result = self.p._zombie_search_candidates(Meta('Knot'), self.media, 'Knot', math.inf, audit)
        return result, audit

    def test_partial_site_submission_and_verified_binding(self):
        self.mature()
        row = self.candidate(hash='new', size=8 * GIB, seeders=3).torrent_info
        self.p._zombie_query_site_page = Mock(side_effect=[
            dict(status='TIMEOUT'), self.page(row), self.page()])

        def submit(**kwargs):
            self.torrent('new', row.title, files=[self.file('new/Knot.2021.mkv', 8 * GIB)],
                         size=8 * GIB, added_on=self.clock.now, amount_left=8 * GIB)
            return 'new'

        self.submit.side_effect = submit
        with patch.object(self.p, '_re_download_torrent', wraps=self.p._re_download_torrent) as replace:
            self.assertEqual(self.search_old(), (True, None))
        self.assertIs(replace.call_args.args[0]['search_verified_for_zombie'], False)
        self.assertEqual(self.submit.call_count, 1)
        self.assertEqual(self.p.data['replacement_pending'], {})
        self.assertIn('new', self.torrents)
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='old')
        diag, = log_records(self.log, '【换种预算诊断】')
        self.assertEqual(diag['reason'], 'submitted')
        self.assertEqual((diag['finished_sites'], diag['failed_sites']), (1, 1))

    def test_partial_low_resolution_or_low_seeders_cannot_replace_or_authorize(self):
        self.mature()
        for status, reason, row in (
                ('ERROR', 'SEARCH_ERROR', self.candidate('Knot.2021.720p', size=self.old.size)),
                ('TIMEOUT', 'SEARCH_TIMEOUT', self.candidate(seeders=2, size=self.old.size)),
                ('ERROR', 'SEARCH_ERROR', self.candidate('Knot.2021.WEB', size=self.old.size))):
            with self.subTest(title=row.torrent_info.title):
                self.p._replacement_searches = 0
                self.p._clear_replacement_miss('old')
                self.p._zombie_query_site_page = Mock(side_effect=[
                    dict(status=status), self.page(row.torrent_info), self.page()])
                with patch.object(self.p, '_re_download_torrent', wraps=self.p._re_download_torrent) as replace:
                    ok, result = self.search_old()
                self.assertFalse(ok)
                self.assertEqual(result['reason'], reason)
                self.assertIs(replace.call_args.args[0]['search_verified_for_zombie'], False)
                miss = self.p._get_replacement_miss('old')
                self.assertFalse(miss['search_succeeded'])
                self.assertNotIn('evidence_version', miss)
        self.submit.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_partial_result_without_live_replacement_cannot_delete(self):
        self.mature()
        row = self.candidate(hash='new', size=8 * GIB).torrent_info
        self.p._zombie_query_site_page = Mock(side_effect=[
            dict(status='ERROR'), self.page(row), self.page()])
        self.submit.return_value = 'new'
        self.assertFalse(self.search_old()[0])
        self.submit.assert_called_once()
        self.assertEqual(self.p.data['replacement_pending']['old']['new_hash'], 'new')
        self.assertIn('old', self.torrents)
        self.qbc.torrents_delete.assert_not_called()

    def test_partial_site_budget_recheck_stops_submission(self):
        self.mature()
        row = self.candidate(hash='new', size=8 * GIB).torrent_info
        self.p._zombie_query_site_page = Mock(side_effect=[
            dict(status='ERROR'), self.page(row), self.page()])
        with patch.object(self.p, '_replacement_available_bytes', side_effect=[10 * GIB, GIB]) as available:
            self.assertEqual(self.search_old()[1]['reason'], '下载预算不足')
        self.assertTrue(available.call_args.kwargs['force_refresh'])
        self.submit.assert_not_called()
        self.assertNotIn('old', self.p.data.get('replacement_pending', {}))
        self.qbc.torrents_delete.assert_not_called()

    def test_discard_rows_from_mid_page_failure(self):
        bad = self.candidate(hash='from_failed_site').torrent_info
        good = self.candidate(hash='valid').torrent_info
        rows, audit = self.pages_result(self.page(bad), dict(status='ERROR'), self.page(good), self.page())
        self.assertEqual([row.torrent_info for row in rows], [good])
        self.assertEqual((audit['site_count'], audit['finished_sites'], audit['failed_sites']), (2, 1, 1))
        self.assertTrue(audit['incomplete'])
        self.assertEqual(audit['search_elapsed_ms'], 2000)
        self.assertEqual(self.p._zombie_search_verdict({}, self.media, audit, 'NO_CANDIDATE'), 'SEARCH_ERROR')

    def test_timeout_busy_and_system_stop(self):
        for status, expected in (('TIMEOUT', 'SEARCH_TIMEOUT'), ('ERROR', 'SEARCH_ERROR')):
            result, audit = self.pages_result(dict(status=status), self.page())
            self.assertEqual(result, expected)
            self.assertEqual(audit['failed_sites'], 1)
        result, audit = self.pages_result(dict(status='ERROR', busy=True))
        self.assertEqual(result, 'SEARCH_BUSY')
        self.assertTrue(audit['had_busy'])
        self.assertEqual(self.p._zombie_query_site_page.call_count, 1)

        def stop(*args, **kwargs):
            self.system.is_system_stopped = True
            return dict(status='ERROR')

        self.p._zombie_query_site_page = Mock(side_effect=stop)
        audit = {}
        self.assertEqual(self.p._zombie_search_candidates(Meta('Knot'), self.media, 'Knot', math.inf, audit),
                         'SEARCH_ERROR')
        self.assertTrue(audit['system_stopped'])
        self.assertEqual(self.p._zombie_query_site_page.call_count, 1)

    def test_successful_site_before_timeout_can_submit_but_cannot_overwrite_pending(self):
        self.mature()
        row = self.candidate(hash='new', size=8 * GIB).torrent_info
        self.p._zombie_query_site_page = Mock(side_effect=[self.page(row), self.page(), dict(status='TIMEOUT')])
        pending = {'old': dict(downloader='qb', old_added_on=self.old.added_on, new_hash='previous')}
        self.p.save_data('replacement_pending', pending)
        info = dict(name=self.old.name, hash='old', added_on=self.old.added_on, original_media=self.media,
                    available_bytes=10 * GIB, source='zombie')
        self.assertEqual(self.p._re_download_torrent(info), (False, '等待换种确认'))
        self.assertIs(info['search_verified_for_zombie'], False)
        self.assertEqual(self.p.data['replacement_pending'], pending)
        self.submit.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_budget_log_counts_smallest_blocked_and_sites(self):
        self.mature()
        self.p._spool_admit_bytes = 6 * GIB
        self.pages([self.candidate(hash=h, size=gib * GIB).torrent_info for h, gib in [('a', 10), ('b', 8)]], [], [])
        ok, result = self.search_old()
        self.assertFalse(ok)
        self.assertEqual(result['reason'], '下载预算不足')
        diag, = log_records(self.log, '【换种预算诊断】')
        for field, value in dict(hash='old', source='zombie', reason='下载预算不足', available_bytes=6 * GIB,
                                 spool_admit_bytes=6 * GIB, budget_filtered=2, min_candidate_bytes=8 * GIB,
                                 site_count=2, finished_sites=2, failed_sites=0, dup_pages_stopped=0,
                                 retries=0, search_elapsed_ms=1000).items():
            self.assertEqual(diag[field], value, field)
        self.assertEqual(diag['breakdown'], self.p._last_available_breakdown)
        self.assertTrue(any('预算不足 2个' in item.args[0] for item in self.log.info.call_args_list))
        self.qbc.torrents_delete.assert_not_called()

    def test_breakdown_reset_on_early_exit_and_reservation_accounting(self):
        self.p._spool_admit_bytes = 15 * GIB
        with patch.object(self.p, '_reconcile_round_reservations', return_value=(3 * GIB, 2 * GIB, GIB, 0)):
            self.assertEqual(self.p._available_for_start(self.downloader, []), 14 * GIB)
        self.assertEqual(self.p._last_available_breakdown, dict(
            free_gb=200, capacity_bytes=150 * GIB, headroom_bytes=0, running_weight_bytes=0,
            disk_extra_bytes=3 * GIB, spool_admit_bytes=15 * GIB, spool_extra_bytes=2 * GIB,
            overlap_bytes=GIB, available_bytes=14 * GIB, blocked_reason=None))
        self.assertEqual(self.p._available_for_start(self.downloader, [], deadline=self.clock.now), 0)
        self.assertEqual(self.p._last_available_breakdown['blocked_reason'], 'deadline')
        self.assertEqual(self.p._last_available_breakdown['available_bytes'], 0)
        self.assertEqual(self.p._last_available_breakdown['disk_extra_bytes'], 0)
        self.p._spool_admit_bytes = 0
        self.assertEqual(self.p._available_for_start(self.downloader, []), 0)
        self.assertEqual(self.p._last_available_breakdown['blocked_reason'], 'spool_blocked')


class DigestAndOldZeroTests(TrialCase):
    def setUp(self):
        super().setUp()
        del self.p._send  # 使用插件实际的通知开关，post_message 仍是离线桩。
        self.p._notify = True
        self.p._notify_types = ['identity']

    def missed(self, key, **fields):
        task = self.new(key, **(dict(name=f'{key}.2021.S01E02.1080p', added_on=self.clock.now - 73 * HOUR,
                                     num_seeds=0, num_complete=0) | fields))
        self.p._record_miss(task.hash, self.p.IDENTITY_UNCONFIRMED, added_on=task.added_on, source='zombie')
        return task

    def digest(self, *tasks):
        self.p._emit_identity_unconfirmed_digest({'qb': list(tasks)})

    def test_exact_session_crosscheck_legacy_fallback_and_pending(self):
        keep = self.missed('Keep')
        self.p._record_miss(keep.hash, self.p.IDENTITY_UNCONFIRMED, added_on=keep.added_on, source='zombie')
        legacy = self.missed('Legacy')
        self.p.data['replacement_miss_scoped']['qb'].pop(legacy.hash)
        self.missed('Gone')
        self.missed('Done', progress=1)
        self.missed('Readded').added_on += 1
        self.missed('Mismatch')
        self.p.data['replacement_miss_scoped']['qb']['Mismatch']['downloader'] = 'other'
        newer = self.missed('Newer')
        self.p._record_miss(newer.hash, 'SEARCH_TIMEOUT', added_on=newer.added_on)
        pending = self.missed('Pending')
        self.p.data['replacement_pending'] = {pending.hash: dict(downloader='qb', old_added_on=pending.added_on)}
        before = deepcopy(self.p.data)
        tasks = [task for key, task in self.torrents.items() if key != 'Gone']
        self.p._emit_identity_unconfirmed_digest({'qb': tasks, 'other': [copy(keep), copy(legacy)]})
        self.p.post_message.assert_called_once()
        sent = self.p.post_message.call_args.kwargs
        self.assertIn('身份未核实汇总（2 项）', sent['title'])
        for part in ('qb', 'Keep', '2021', 'S01E02', '失败 2 次', 'zombie', '最近', 'Legacy'):
            self.assertIn(part, sent['text'])
        for part in ('Gone', 'Done', 'Readded', 'Mismatch', 'Newer', 'Pending', 'other'):
            self.assertNotIn(part, sent['text'])
        self.assertEqual(len(self.p.data['identity_unconfirmed_digest']['fingerprint']), 64)
        for key in ('replacement_miss', 'replacement_miss_scoped', 'replacement_pending'):
            self.assertEqual(self.p.data[key], before[key])

    def test_digest_throttling_order_count_change_and_empty_reset(self):
        first = self.missed('A')
        self.digest(first)
        second = self.missed('B')
        self.clock.sleep(3599)
        self.digest(first, second)
        self.assertEqual(self.p.post_message.call_count, 1)
        self.clock.sleep(1)
        self.digest(first, second)
        self.assertEqual(self.p.post_message.call_count, 2)
        self.clock.sleep(86399)
        self.p._record_miss('A', self.p.IDENTITY_UNCONFIRMED, added_on=first.added_on)
        self.digest(second, first)
        self.assertEqual(self.p.post_message.call_count, 2)
        self.clock.sleep(1)
        self.digest(second, first)
        self.assertEqual(self.p.post_message.call_count, 3)
        self.digest()
        self.assertEqual(self.p.post_message.call_count, 3)
        self.digest(first)
        self.assertEqual(self.p.post_message.call_count, 4)

    def test_notify_and_category_switches_only_affect_push(self):
        task = self.missed('Silent')
        for notify, kinds in ((False, ['identity']), (True, ['summary'])):
            self.p._notify = notify
            self.p._notify_types = kinds
            self.digest(task)
            self.clock.sleep(86400)
        self.p.post_message.assert_not_called()
        logs = [call.args[0] for call in self.log.info.call_args_list if '【身份异常汇总】' in call.args[0]]
        self.assertEqual(len(logs), 2)
        self.assertTrue(all('Silent' in line for line in logs))

    def test_old_zero_counts_exact_tiny_owner_age_and_identity_without_mutation(self):
        managed = self.missed('managed')
        unmanaged = self.missed('unmanaged')
        self.missed('tiny', downloaded=1)
        self.missed('last', downloaded=256 * MIB - 1, progress=.1)
        self.missed('limit', downloaded=256 * MIB)
        self.missed('completed_bytes', completed=1)
        self.missed('already_done', progress=1)
        self.missed('nonzero_progress', progress=.01)
        self.missed('young', added_on=self.clock.now - 72 * HOUR)
        self.missed('running', state='downloading')
        self.missed('seed', num_seeds=1)
        self.missed('available', num_complete=1)
        self.p._record_miss('unmanaged', 'SEARCH_ERROR', added_on=unmanaged.added_on)
        self.owned(managed)
        self.p.data['threshold_paused_owners']['qb']['unmanaged'] = unmanaged.added_on - 1
        before = deepcopy(self.p.data)
        self.p._old_zero_diagnostics({'qb': self.snapshot()})
        expected = dict(exact_zero_managed=1, exact_zero_unmanaged=1, tiny_partial_lt_256m=2, identity_blocked=3)
        self.assertEqual(self.admission['old_zero_diag'], expected)
        self.assertEqual(log_records(self.log, '【老零进度诊断】'), [expected])
        self.assertEqual(self.p.data, before)
        self.qbc.torrents_delete.assert_not_called()
        self.downloader.stop_torrents.assert_not_called()
        self.downloader.start_torrents.assert_not_called()

    def test_only_main_round_emits_and_excludes_removed_tasks(self):
        task = self.missed('Main')
        with patch.object(self.p, '_emit_identity_unconfirmed_digest', wraps=self.p._emit_identity_unconfirmed_digest) as emit:
            self.quick(100)
            emit.assert_not_called()
            self.next_round()
            self.run_round()
            emit.assert_called_once()
            self.assertIn(task.hash, {t.hash for t in emit.call_args.args[0]['qb']})
        self.assertTrue(any('【身份异常汇总】' in call.args[0] for call in self.log.info.call_args_list))
        self.qbc.torrents_delete.assert_not_called()
