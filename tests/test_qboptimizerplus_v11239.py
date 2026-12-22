"""v1.12.39 在途占位独立拉取配额、收尾窗口与诊断原因细化离线回归。"""

import json
from unittest.mock import patch

from test_qboptimizerplus_v1121 import ROOT
from test_qboptimizerplus_v11236 import GuardCase


class ReservationReconcileQuotaAndWindowTests(GuardCase):
    def test_manifest_v11239_and_base_pack_cap_preserved(self):
        manifest = json.loads((ROOT / 'package.v2.json').read_text())
        plugin = manifest['QbOptimizerPlus']
        self.assertTrue(tuple(map(int, self.p.plugin_version.split('.'))) >= (1, 12, 39))
        self.assertEqual(plugin['version'], self.p.plugin_version)
        self.assertIn('v1.12.39', plugin['history'])
        self.assertEqual(self.p.MAX_SEASON_PACK_FILE_FETCHES, 60)
        self.assertEqual(self.p.MAX_RECONCILE_FILE_FETCHES, 200)

    def test_reconcile_uses_finalization_window_after_tail_deadline_expires(self):
        r = self.auto('res1', tmdb=501, progress=0.2)
        self.p._get_torrent_files(self.downloader, 'res1')
        self.reserve(r, versions=(('movie', 501, '2160p', 'SDR', ''),))
        self.auto('other', tmdb=502)
        self.p._files_cache.clear()
        orig_hit = self.p._content_library_hit

        def slow_tail(task, *args, **kwargs):
            if task.hash == 'other':
                self.clock.sleep(17.5)
            return orig_hit(task, *args, **kwargs)

        with patch.object(self.p, '_content_library_hit', side_effect=slow_tail):
            self.prepare(deadline=self.clock.now + 20)
        self.assertFalse(self.p._local_content_unknown)
        self.assertFalse(self.p._cross_downloader_unknown)
        self.assertIn('res1', self.p._content_in_flight_reservations)

    def test_reconcile_not_starved_when_cold_packs_exhausted_60_fetches(self):
        r = self.auto('res1', tmdb=501, progress=0.2)
        self.p._get_torrent_files(self.downloader, 'res1')
        self.reserve(r, versions=(('movie', 501, '2160p', 'SDR', ''),))
        self.p._files_cache.clear()
        # Simulate cold season/segmented packs having already spent all 60 fetches
        self.p._season_pack_fetches = self.p.MAX_SEASON_PACK_FILE_FETCHES
        self.prepare()
        self.assertFalse(self.p._local_content_unknown)
        self.assertFalse(self.p._cross_downloader_unknown)
        self.assertIn('res1', self.p._content_in_flight_reservations)

    def test_real_reconcile_failure_still_fails_closed_with_explicit_cause(self):
        r = self.auto('res_expired', tmdb=501, progress=0.0)
        self.reserve(r, versions=(('movie', 501, '2160p', 'SDR', ''),), age=600)
        self.p._files_cache.clear()
        with patch.object(self.p, '_delete_in_flight_entry', return_value=False):
            self.prepare()
        self.assertTrue(self.p._local_content_unknown)
        self.assertTrue(any(c.startswith('res_unk(1):res_expi') for c in self.p._last_global_unknown_causes))

    def test_reconcile_syncs_history_session_after_fetch_preventing_global_escalation(self):
        r = self.auto('res_sync', tmdb=503, progress=0.2)
        self.p._get_torrent_files(self.downloader, 'res_sync')
        self.reserve(r, versions=(('movie', 503, '2160p', 'SDR', ''),))
        self.p._files_cache.clear()
        self.p._season_pack_fetches = self.p.MAX_SEASON_PACK_FILE_FETCHES
        with patch.object(self.p, '_content_library_hit', return_value=None):
            self.prepare()
        self.assertFalse(self.p._local_content_unknown)
        self.assertFalse(self.p._cross_downloader_unknown)
        self.assertIn('res_sync', self.p._content_in_flight_reservations)
        self.assertEqual(self.p._content_history_sessions.get('res_sync'), self.p._content_session_sig(r))
        self.assertEqual(self.p._local_unknown_tmdbs, {503})

    def test_reconcile_cap_exhaustion_still_fails_closed_with_explicit_cause(self):
        r = self.auto('res_cap', tmdb=504, progress=0.2)
        self.p._get_torrent_files(self.downloader, 'res_cap')
        self.reserve(r, versions=(('movie', 504, '2160p', 'SDR', ''),))
        self.p._files_cache.clear()
        with patch.object(self.p, 'MAX_RECONCILE_FILE_FETCHES', 0):
            self.prepare()
        self.assertTrue(self.p._local_content_unknown)
        self.assertTrue(any(c.startswith('res_unk(1):res_cap') for c in self.p._last_global_unknown_causes))

    def test_incremental_pass2_reconcile_survives_exhausted_pack_quota(self):
        r = self.auto('res_inc', tmdb=505, progress=0.2)
        self.p._get_torrent_files(self.downloader, 'res_inc')
        self.reserve(r, versions=(('movie', 505, '2160p', 'SDR', ''),))
        self.prepare()
        self.p._files_cache.clear()
        self.p._season_pack_fetches = self.p.MAX_SEASON_PACK_FILE_FETCHES
        self.prepare(incremental=True, deadline=self.clock.now + 10)
        self.assertFalse(self.p._local_content_unknown)
        self.assertFalse(self.p._cross_downloader_unknown)
        self.assertIn('res_inc', self.p._content_in_flight_reservations)
