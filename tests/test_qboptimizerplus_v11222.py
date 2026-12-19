"""v1.12.22 Spec v4 回归测试。"""

import json
import math
from pathlib import Path
from unittest.mock import Mock, patch

from test_qboptimizerplus_v1121 import Meta, Obj, OptimizerCase
from test_qboptimizerplus_v11220 import HOUR, ZombieCase
from test_qboptimizerplus_v1123 import SchedulingCase


ROOT = Path(__file__).resolve().parents[1]


class ReleaseAndBudgetTests(OptimizerCase):
    def test_r1_version_constants_and_package_metadata(self):
        self.assertGreaterEqual(tuple(map(int, self.plugin.plugin_version.split('.'))), (1, 12, 22))
        self.assertEqual(self.plugin.SEARCH_CALL_TIMEOUT, 30.0)
        self.assertEqual(self.plugin.ZOMBIE_SEARCH_ROUND_BUDGET_SECONDS, 90)
        self.assertEqual(self.plugin.ZOMBIE_PAGE_DELAY_SECONDS, 1.0)
        self.assertEqual(self.plugin.ZOMBIE_PAGE_MAX_RETRIES, 1)
        self.assertEqual(self.plugin.ZOMBIE_SEARCH_MAX_RETRIES, 2)
        package = json.loads((ROOT / 'package.v2.json').read_text())
        self.assertEqual(package['QbOptimizerPlus']['version'], self.plugin.plugin_version)
        self.assertIn('v1.12.22', package['QbOptimizerPlus']['history'])

    def test_r12_cleanup_budget_is_45_when_inactive_and_90_when_active(self):
        self.assertEqual(self.plugin.REPLACEMENT_SEARCH_ROUND_BUDGET_SECONDS, 45)
        self.assertEqual(self.plugin.ZOMBIE_SEARCH_ROUND_BUDGET_SECONDS, 90)
        self.plugin._enable_zombie_partial_clean = False
        self.plugin._enable_auto_redownload = True
        self.assertFalse(self.plugin._zombie_clean_active())
        self.plugin._enable_zombie_partial_clean = True
        self.assertTrue(self.plugin._zombie_clean_active())


class CleanupBudgetTests(SchedulingCase):
    def test_r12_multi_downloader_cleanup_slices_are_45_or_90_seconds(self):
        self.new('active', state='downloading')
        self.plugin._downloaders = ['qb', 'other']
        self.helper.get_services.return_value['other'] = Obj(
            name='other', type='qbittorrent', instance=self.downloader)
        for active, expected in ((False, [22.5, 45.0]), (True, [45.0, 90.0])):
            with self.subTest(active=active):
                self.plugin._enable_zombie_partial_clean = active
                self.plugin._enable_auto_redownload = True
                calls = []

                def scan_replacements(_, __, downloader_name):
                    calls.append((downloader_name, self.plugin._cleanup_deadline - self.clock.time()))
                    return {'zero': (0, []), 'timeout': (0, [])}

                with patch.object(self.plugin, '_scan_replacements', side_effect=scan_replacements):
                    self.plugin._optimize_torrents_locked()
                self.assertEqual([round(value, 1) for _, value in calls], expected)
                self.plugin._reset_run_state()


class RowSignatureTests(ZombieCase):
    def row(self, **updates):
        fields = dict(title='Knot.2021.2160p', seeders=4, size=11134702715,
                      enclosure='magnet:?xt=urn:btih:KNOT', page_url=None,
                      description='WEB-DL', file_list=['Knot.mkv'])
        fields.update(updates)
        return Obj(**fields)

    def test_r2_file_list_is_part_of_signature(self):
        first = self.row(file_list=['Knot.01.mkv'])
        second = self.row(file_list=['Knot.02.mkv'])
        first_sig, first_bad = self.p._zombie_row_sig(first)
        second_sig, second_bad = self.p._zombie_row_sig(second)
        self.assertFalse(first_bad or second_bad)
        self.assertIsNotNone(first_sig)
        self.assertNotEqual(first_sig, second_sig)

    def test_r7_real_integer_float_size_is_accepted_and_invalid_float_is_rejected(self):
        self.assertEqual(self.p._strict_nonneg_size(11134702715.0), 11134702715)
        for value in (1.5, math.nan, math.inf, -1.0, 2 ** 53 + 1024.0):
            with self.subTest(value=value):
                self.assertIsNone(self.p._strict_nonneg_size(value))
                _, malformed = self.p._zombie_row_sig(self.row(size=value))
                self.assertTrue(malformed)

    def test_r8_missing_enclosure_and_page_url_is_valid_but_has_no_dedup_signature(self):
        signature, malformed = self.p._zombie_row_sig(self.row(enclosure=None, page_url=None))
        self.assertIsNone(signature)
        self.assertFalse(malformed)


class SelectionGuardTests(ZombieCase):
    def select(self, *rows):
        audit = dict.fromkeys(self.p.ZOMBIE_SEARCH_BLOCKERS, False)
        audit.update(raw_candidates=len(rows), system_stopped=False, incomplete=False, truncated=False,
                     site_count=1, finished_sites=1)
        original = dict(hash='old', known=True, name='Knot.2021.1080p', size=1000,
                        original_media=self.media)
        return self.p._select_best_torrent([Obj(torrent_info=row) for row in rows], original, Meta(original['name']),
                                           zombie_audit=audit), audit

    def test_r3_malformed_high_seeder_candidate_cannot_beat_legal_low_seeder_candidate(self):
        malformed = self.candidate(title='Knot.2021.2160p.bad', seeders=999,
                                   size=object()).torrent_info
        legal = self.candidate(title='Knot.2021.2160p.good', seeders=3,
                               enclosure='magnet:?xt=urn:btih:GOOD').torrent_info
        (selected, reason), audit = self.select(malformed, legal)
        self.assertIsNotNone(selected)
        self.assertEqual(selected.torrent_info, legal)
        self.assertEqual(reason, '')
        self.assertTrue(audit['had_malformed'])

    def test_r3_only_malformed_high_seeder_candidate_returns_search_error(self):
        malformed = self.candidate(title='Knot.2021.2160p.bad', seeders=999,
                                   enclosure=object()).torrent_info
        (selected, reason), audit = self.select(malformed)
        self.assertIsNone(selected)
        self.assertEqual(reason, 'SEARCH_ERROR')
        self.assertTrue(audit['had_malformed'])

    def test_r7_float_size_candidate_can_be_selected_directly(self):
        candidate = self.candidate(title='Knot.2021.2160p.float', seeders=3,
                                   size=11134702715.0,
                                   enclosure='magnet:?xt=urn:btih:FLOAT').torrent_info
        (selected, reason), audit = self.select(candidate)
        self.assertIsNotNone(selected)
        self.assertEqual(selected.torrent_info, candidate)
        self.assertEqual(reason, '')
        self.assertFalse(audit['had_malformed'])


class PagingAndMalformedTests(ZombieCase):
    def search_pages(self, audit):
        return self.p._zombie_search_candidates(Meta('Knot'), self.media, 'Knot', math.inf, audit)

    def row(self, marker, **updates):
        fields = dict(title=f'Knot.2021.2160p.{marker}', seeders=4, size=1000,
                      enclosure=f'magnet:?xt=urn:btih:{marker}', description='', file_list=[marker])
        fields.update(updates)
        return Obj(**fields)

    def test_r4_adjacent_identical_page_stops_without_finishing_site(self):
        row = self.row('same')
        self.pages([row], [row], [self.row('never')])
        audit = {}
        result = self.search_pages(audit)
        self.assertEqual([item.torrent_info for item in result], [row])
        self.assertEqual(audit['raw_candidates'], 2)
        self.assertEqual(audit['dup_pages_stopped'], 1)
        self.assertTrue(audit['truncated'])
        self.assertEqual(audit['finished_sites'], 0)
        self.assertEqual([call.kwargs['page'] for call in self.search.search_torrents.call_args_list], [0, 1])

    def test_r5_non_adjacent_repeat_does_not_use_historical_union(self):
        first, second = self.row('first'), self.row('second')
        self.pages([first], [second], [first])
        audit = {}
        result = self.search_pages(audit)
        self.assertEqual([item.torrent_info for item in result], [first, second, first])
        self.assertEqual(audit['dup_pages_stopped'], 0)
        self.assertTrue(audit['truncated'])
        self.assertEqual(audit['raw_candidates'], 3)

    def test_r6_malformed_rows_are_counted_raw_but_never_returned(self):
        good = self.row('good')
        bad = self.row('bad', seeders='9')
        self.pages([bad, good], [])
        audit = {}
        result = self.search_pages(audit)
        self.assertEqual([item.torrent_info for item in result], [good])
        self.assertEqual(audit['raw_candidates'], 2)
        self.assertTrue(audit['had_malformed'])
        self.assertEqual(audit['finished_sites'], 1)

    def test_r3_verified_direct_drop_cache_expires_after_six_hours(self):
        self.mature()
        miss = self.evidence() | {'source': 'zero'}
        self.p._record_miss('old', 'NO_CANDIDATE', True, True, self.old.added_on,
                            evidence=miss, source='zero')
        miss = self.p._get_replacement_miss(self.old.hash)
        self.assertTrue(self.p._verified_empty_search(
            self.old, miss, max_age=self.p.REPLACEMENT_RETRY_SECONDS))
        self.clock.sleep(6 * HOUR - 1)
        self.assertTrue(self.p._verified_empty_search(
            self.old, miss, max_age=self.p.REPLACEMENT_RETRY_SECONDS))
        self.clock.sleep(1)
        self.assertFalse(self.p._verified_empty_search(
            self.old, miss, max_age=self.p.REPLACEMENT_RETRY_SECONDS))


class RetryAndDeadlineTests(ZombieCase):
    def row(self):
        return Obj(title='Knot.2021.2160p', seeders=4, size=1000,
                   enclosure='magnet:?xt=urn:btih:DEADLINE', description='')

    def search_pages(self, audit, deadline):
        return self.p._zombie_search_candidates(Meta('Knot'), self.media, 'Knot', deadline, audit)

    def test_r10_page_delay_boundaries_0_5_1_0_1_1(self):
        for remaining, expected_calls in ((0.5, 1), (1.0, 1), (1.1, 2)):
            with self.subTest(remaining=remaining):
                self.clock.now = 1800000000
                audit = {}
                empty = dict(status='OK', rows=[], raw_count=0, retryable=False)
                self.p._zombie_query_site_page = Mock(side_effect=[
                    dict(status='OK', rows=[self.row()], raw_count=1, retryable=False), empty])
                result = self.search_pages(audit, self.clock.now + remaining)
                self.assertEqual(self.p._zombie_query_site_page.call_count, expected_calls)
                if remaining <= 1.0:
                    self.assertEqual(result, 'SEARCH_TIMEOUT')
                    self.assertTrue(audit['incomplete'])
                else:
                    self.assertEqual([item.torrent_info for item in result], [self.row()])
                    self.assertEqual(audit['finished_sites'], 1)

    def test_r10_retry_backoff_boundaries_14_9_15_0_16_9_17_0(self):
        for remaining, should_retry in ((14.9, False), (15.0, False), (16.9, False), (17.0, True)):
            with self.subTest(remaining=remaining):
                self.clock.now = 1800000000
                audit = {}
                self.p._zombie_query_site_page = Mock(side_effect=[
                    dict(status='UNVERIFIED', retryable=True),
                    dict(status='OK', rows=[], raw_count=0, retryable=False)])
                result = self.search_pages(audit, self.clock.now + remaining)
                self.assertEqual(self.p._zombie_query_site_page.call_count, 2 if should_retry else 1)
                self.assertEqual(audit['retries'], 1 if should_retry else 0)
                self.assertEqual(result, [] if should_retry else 'SEARCH_ERROR')

    def test_r10_snapshot_cost_at_deadline_is_intercepted_inside_worker_before_search(self):
        self.p._snapshot_site_stats.side_effect = lambda domains: (
            self.clock.sleep(0.2) or {domains[0]: (0, 0, 0)})
        self.search.search_torrents.reset_mock()
        result = self.p._zombie_query_site_page(
            self.search, self.site, 'Knot', self.media.type, 0, self.clock.now + 0.2)
        self.assertEqual(result['status'], 'TIMEOUT')
        self.search.search_torrents.assert_not_called()
        self.assertFalse(self.log_channel.filters)

    def test_r11_transient_empty_page_retries_and_strict_retry_success_is_accepted(self):
        self.p._snapshot_site_stats.side_effect = [
            {'one.example': (0, 0, 0)}, {'one.example': (0, 1, 1)},
            {'one.example': (0, 1, 1)}, {'one.example': (1, 1, 0)}]
        self.search.search_torrents.side_effect = lambda **kw: self.receipt_page([])
        audit = {}
        result = self.search_pages(audit, math.inf)
        self.assertEqual(result, [])
        self.assertEqual(audit['retries'], 1)
        self.assertEqual(audit['finished_sites'], 1)
        self.assertEqual(self.search.search_torrents.call_count, 2)

    def test_r11_timeout_busy_and_error_from_search_call_are_never_retryable(self):
        for outcome in ('SEARCH_TIMEOUT', 'SEARCH_BUSY', 'SEARCH_ERROR'):
            with self.subTest(outcome=outcome), patch.object(self.p, '_search_call', return_value=outcome):
                result = self.p._zombie_query_site_page(
                    self.search, self.site, 'Knot', self.media.type, 0, math.inf)
                self.assertFalse(result['retryable'])
                self.assertEqual(result['status'], 'TIMEOUT' if outcome == 'SEARCH_TIMEOUT' else 'ERROR')


class CompatibilityTests(ZombieCase):
    def test_r13_legacy_strict_integer_parser_is_unchanged(self):
        self.assertEqual(self.p._strict_nonneg_int('42'), 42)
        self.assertEqual(self.p._strict_nonneg_int(0), 0)
        for value in (False, True, 1.2, -1, ' 42', None):
            self.assertIsNone(self.p._strict_nonneg_int(value))

    def test_r13_default_candidate_without_identifiers_remains_search_eligible(self):
        row = self.candidate(title='Knot.2021.2160p.compat', seeders=2).torrent_info
        sig, malformed = self.p._zombie_row_sig(row)
        self.assertIsNone(sig)
        self.assertFalse(malformed)
        audit = {}
        self.pages([row], [])
        result = self.p._zombie_search_candidates(Meta('Knot'), self.media, 'Knot', math.inf, audit)
        self.assertEqual([item.torrent_info for item in result], [row])
        self.assertFalse(audit['had_malformed'])
