"""v1.12.43 Codex 6.3 第 15 轮对抗终审全部 3 P0 + 5 P1 闭环回归测试。"""

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from test_qboptimizerplus_v1121 import ROOT
from test_qboptimizerplus_v11236 import GuardCase
import test_qboptimizerplus_v11242 as _v11242


class V11243CodexClosureTests(_v11242._TvMockMixin, GuardCase):
    """Codex 6.3 第 15 轮终审全部 8 项（3 P0 + 5 P1）离线闭环回归测试。"""

    _run_knot_replacement_r10 = _v11242.V11242CodexRound10ClosureTests._run_knot_replacement_r10
    _setup_r10_wal_timeout_task = _v11242.V11242CodexRound10ClosureTests._setup_r10_wal_timeout_task

    def test_v11243_version_and_package_manifest(self):
        self.assertTrue(tuple(map(int, self.p.plugin_version.split('.'))) >= (1, 12, 43))
        pkg = json.loads((ROOT / 'package.v2.json').read_text(encoding='utf-8'))
        plugin = pkg['QbOptimizerPlus']
        self.assertEqual(plugin['version'], self.p.plugin_version)
        self.assertIn('v1.12.43', plugin['history'])
        self.assertIn('v1.12.42', plugin['history'])

    def test_p0_1_p0_2_p0_3_season_range_size_upper_roman_and_platform_glued_never_delete_old(self):
        # Positive controls: single-season sizes/bitrates, decimal size after dot, hyphen fps, random tempdirs
        self.assertTrue(self.p._text_seasons_consistent('Knot.S01-10GB/Knot.S01-10Mbps/Knot.S01.10.5GB', {1}))
        self.assertTrue(self.p._text_seasons_consistent('Knot.S01-23.976fps/Knot.S01-10GiB', {1}))
        self.assertTrue(self.p._text_seasons_consistent('/tmp/tmpks04xyz/tmp1s02hdq/Show.S01E01.mkv', {1}))
        self.assertFalse(self.p._dir_has_residual_episode('MOVIE.E.L.F/THE.V.I.P/Season 1'))
        self.assertFalse(self.p._dir_has_residual_episode('Knot.S01.10.5GB/Season 1'))

        bad_paths = (
            # P0-1: season range swallowed by decimal bitrate / size
            'Knot.S01-02.10GB/Knot.E01.2160p.mkv',
            'Knot.S01至02.10Mbps/Knot.E01.2160p.mkv',
            'Knot.S01-02.500MB/Knot.E01.2160p.mkv',
            'Knot.S01-02.128kbps/Knot.E01.2160p.mkv',
            'Knot.S01-2.10GB/Knot.E01.2160p.mkv',
            'Knot.Season01-02.10GB/Knot.E01.2160p.mkv',
            # P0-2: uppercase title glued to Chinese Roman season/episode
            'KNOTXXI季/Knot.E01.2160p.mkv',
            'KNOTXXI集/Knot.E01.2160p.mkv',
            'KNOTII季/Knot.E01.2160p.mkv',
            'KNOTIV集/Knot.E01.2160p.mkv',
            'KnotV季/Knot.E01.2160p.mkv',
            'KnotX集/Knot.E01.2160p.mkv',
            # P0-3: platform + tech tags glued to NxM / NNofNN / Sxx
            'Knot.2x02NFWEB-DL/Knot.E01.2160p.mkv',
            'Knot.1x02AMZNWEB-DL/Knot.E01.2160p.mkv',
            'Knot.02of12NFWEB-DL/Knot.E01.2160p.mkv',
            'Knot.02of12AMZNWEB-DL/Knot.E01.2160p.mkv',
            'KnotS02NFWEB-DL/Knot.E01.2160p.mkv',
            'Knot.2x02XXWEB-DL/Knot.E01.2160p.mkv',
        )
        idx = 900
        for bp in bad_paths:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'cand {bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {bp}')
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r10(
                bp, 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {bp}')


    def test_p1_4_p1_5_platform_dv_hdr_and_unconsumed_res_pixel_dims_protected(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')

        # Positive controls: real words & 4Kids remain clean SDR with exact resolution
        for title, exp_res in (
            ('Adventure.2024.2160p.WEB-DL', '2160p'),
            ('ADVENTURE.2024.2160p.WEB-DL', '2160p'),
            ('Alpha.2024.4Kids.1080p.WEB-DL', '1080p'),
            ('Edric.2024.2160p.WEB-DL', '2160p'),
            ('BEDROCK.2024.2160p.WEB-DL', '2160p'),
            ('CATHEDRAL.2024.2160p.WEB-DL', '2160p'),
            ('Show.2024.2160p.HDRIP.WEB-DL', '2160p'),
        ):
            keys = self.p._content_version_keys({'tmdbid': 440, 'type': '电影'}, title, allow_metainfo=False)
            self.assertEqual(keys, {('movie', 440, exp_res, 'SDR', '')}, title)

        # P1-4 movie auto-delete: platform/custom prefix glued to DV/HDR/HLG + WEBDL NEVER downgraded to SDR or auto-deleted
        for j, mname in enumerate((
            'Alpha.2024.2160p.NFDVWEB-DL',
            'Alpha.2024.2160p.AMZNHDRWEB-DL',
            'Alpha.2024.2160p.nfdvweb-dl',
            'Alpha.2024.2160p.amznhdrweb-dl',
            'Alpha.2024.2160p.CustomDVWEB-DL',
            'Alpha.2024.2160p.CustomHDRWEB-DL',
            'Alpha.2024.2160p.FooHLGWEB-DL',
        )):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = True
            self.p._dedupe_movie_by_resolution = True
            tmdb_m = 441 + j
            self.library_file(f'Alpha43.{j}.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=tmdb_m,
                              download_hash=f'alpha_v43_sdr_{j}', date=cur_date)
            (self.library / f'Alpha43.{j}.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tm = self.auto(f'alpha_v43_{j}', name=mname, kind='movie', tmdb=tmdb_m,
                           state='stoppedDL', progress=0.0)
            tm.added_on = int(now - 3600)
            self.files[tm.hash] = [self.file(f'{mname}.mkv', index=0, priority=1, progress=0.0, size=2000)]
            self.qbc.torrents_delete.reset_mock()
            self.prepare()
            self.assertFalse(self.p._content_keys.get(tm.hash), mname)
            self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
            self.prepare()
            self.qbc.torrents_delete.assert_not_called()


        # P1-4 + P1-5 season pack E02 protection in 1080p SDR pack (NEVER skip E02)
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.v43.1080p.mkv', type='tv', tmdbid=498,
                          seasons='S01', episodes='E02', download_hash='other_v43_pk', date=cur_date)
        (self.library / 'PxShow.S01E02.v43.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShow.S01/PxShow.S01E02.1080p.NFDVWEB-DL.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.AMZNHDRWEB-DL.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.CustomDVWEB-DL.mkv',
            'PxShow.S01/PxShow.2160pNF.S01E02.mkv',
            'PxShow.S01.2160pNF/PxShow.S01E02.mkv',
            'PxShow.S01/PxShow.3840x2160NF.S01E02.mkv',
            'PxShow.S01/PxShow.2160pCustom.S01E02.mkv',
            'PxShow.S01/PxShow.3840x2160Custom.S01E02.mkv',
            'PxShow.S01/PxShow.2560x1440Custom.S01E02.mkv',
            'PxShow.S01/PxShow.4KCustom.S01E02.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'v43_pk_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=498,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

        # Positive control: clean separated NF.DV.WEB-DL parses cleanly inside matching 2160p DV pack
        self.assertEqual(
            self.p._parse_season_pack_media_file(
                'PxShow.S01/PxShow.S01E01.2160p.NF.DV.WEB-DL.mkv',
                ('tv', 498, '2160p', 'DV', '', 1),
            ),
            {('tv', 498, '2160p', 'DV', '', 1, 1)},
        )

    def test_p1_6_own_session_running_or_failed_receipt_blocks_wal_clear_and_24h_stale_skip(self):
        for mode in ('own_running', 'own_failed_receipt', 'own_transfer_failed'):
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(f'v43_p16_{mode}')

            # Round 1 (t+31s): empty rows, priority=1 -> clear_reads=1
            self.rows.clear()
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, mode,
            )

            # Round 2 (t+62s): add current-session own-hash transfer row + RUNNING/FAILED receipt or transfer_failed
            self.clock.sleep(31)
            cur_date = datetime.fromtimestamp(self.clock.now - 120).strftime('%Y-%m-%d %H:%M:%S')
            own_dest = self.library / f'Envious.S03E01.v43_{mode}.1080p.mkv'
            own_dest.write_bytes(b'x' * 2000)
            row_status = False if mode == 'own_transfer_failed' else True
            self.library_file(
                own_dest.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                download_hash=t.hash, date=cur_date, status=row_status,
                src='/media/downloads/Envious.S03/Envious.S03E01.1080p.mkv',
            )
            if mode == 'own_running':
                rcpts = [{
                    'account_id': '1', 'target_path': str(own_dest),
                    'status': 'RUNNING', 'task_status': 'RUNNING', 'phase': 'UPLOADING',
                    'size': 2000, 'bytes_uploaded': 500, 'updated_at': self.clock.now - 5,
                }]
            elif mode == 'own_failed_receipt':
                rcpts = [{
                    'account_id': '1', 'target_path': str(own_dest),
                    'status': 'FAILED', 'task_status': 'FAILED', 'phase': 'FAILED',
                    'size': 2000, 'bytes_uploaded': 0, 'updated_at': self.clock.now - 5,
                }]
            else:
                rcpts = []
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': rcpts,
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, mode)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, mode)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), mode)

            # Delayed priority=0, clear rows, +90,000s -> MUST NOT stale_skipped or threshold_paused!
            self.files[t.hash][0].priority = 0
            self.rows.clear()
            self.clock.sleep(90000)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_final.get('library_skipped_pending') or {}, mode)
            self.assertNotIn(0, entry_final.get('stale_skipped') or [], mode)
            self.assertTrue(entry_final.get('guard_paused'), mode)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), mode)

    def test_p1_7_cross_hash_missing_or_zero_byte_target_checks_failed_and_running_receipts(self):
        for target_state in ('missing', 'zero_byte'):
            for rcpt_kind in ('FAILED', 'RUNNING'):
                tag = f'v43_p17_{target_state}_{rcpt_kind.lower()}'
                self.p._reset_run_state()
                self.p.data.clear()
                self.p._content_targets_ids = set()
                self.p._content_targets = {}
                self.p._content_histories = {}
                self.p._content_history_sessions = {}
                self.rows.clear()
                self.torrents.clear()
                t, rf = self._setup_r10_wal_timeout_task(tag)
                saved_rows = list(self.rows)
                dest_p = self.library / f'Envious.S03E01.{tag}.1080p.mkv'

                # Round 1 (t+31s): empty rows, priority=1 -> clear_reads=1
                self.rows.clear()
                self.clock.sleep(31)
                rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
                self.p._receipts_cache = None
                self.p._reset_run_state()
                self.p._enable_spool_guard = True
                self.p._enable_library_dup_guard = True
                self.p._enable_download_threshold = True
                self.p._spool_receipts_file = str(rf)
                self.p._spool_account_id = '1'
                self.p._round_deadline = self.clock.now + 30.0
                with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                        patch.object(self.p, '_get_transfer_records', return_value=[]):
                    self.p._recheck_upload_guard_paused(self.downloader, [t])
                self.assertEqual(
                    (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                    1, tag,
                )

                # Round 2 (t+62s): delete or truncate target file, keep FAILED/RUNNING receipt!
                self.rows.extend(saved_rows)
                if target_state == 'missing':
                    dest_p.unlink()
                else:
                    dest_p.write_bytes(b'')
                self.clock.sleep(31)
                rf.write_text(json.dumps({
                    'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                    'receipts': [{
                        'account_id': '1', 'target_path': str(dest_p),
                        'status': rcpt_kind, 'task_status': rcpt_kind,
                        'phase': 'FAILED' if rcpt_kind == 'FAILED' else 'UPLOADING',
                        'size': 2000, 'bytes_uploaded': 0 if rcpt_kind == 'FAILED' else 500,
                        'updated_at': self.clock.now - 5,
                    }],
                }), encoding='utf-8')
                self.p._receipts_cache = None
                self.p._reset_run_state()
                self.p._content_targets_ids = set()
                self.p._enable_spool_guard = True
                self.p._enable_library_dup_guard = True
                self.p._enable_download_threshold = True
                self.p._spool_receipts_file = str(rf)
                self.p._spool_account_id = '1'
                self.p._round_deadline = self.clock.now + 30.0
                with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                        patch.object(self.p, '_get_transfer_records', return_value=[]):
                    self.p._recheck_upload_guard_paused(self.downloader, [t])
                entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
                self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, tag)
                self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, tag)
                self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), tag)

                # Delayed priority=0, clear rows, +90,000s -> MUST NOT stale_skipped or threshold_paused!
                self.files[t.hash][0].priority = 0
                self.rows.clear()
                self.clock.sleep(90000)
                rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
                self.p._receipts_cache = None
                self.p._reset_run_state()
                self.p._content_targets_ids = set()
                self.p._enable_spool_guard = True
                self.p._enable_library_dup_guard = True
                self.p._enable_download_threshold = True
                self.p._spool_receipts_file = str(rf)
                self.p._spool_account_id = '1'
                self.p._round_deadline = self.clock.now + 30.0
                with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                        patch.object(self.p, '_get_transfer_records', return_value=[]):
                    self.p._recheck_upload_guard_paused(self.downloader, [t])
                entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
                self.assertIn('0', entry_final.get('library_skipped_pending') or {}, tag)
                self.assertNotIn(0, entry_final.get('stale_skipped') or [], tag)
                self.assertTrue(entry_final.get('guard_paused'), tag)
                self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), tag)

        # Positive control: missing cross-hash file with clean DONE receipt of different size (1800 != 2000) -> no false probe_error
        now = self.clock.now
        rf_ok = self.root / 'v43_p17_diffsize_ok.json'
        other_dest = self.library / 'Envious.S03E01.v43_diffsize_ok.1080p.mkv'
        rf_ok.write_text(json.dumps({
            'sampled_at': now, 'complete': True, 'account_id': '1',
            'receipts': [{
                'account_id': '1', 'target_path': str(other_dest),
                'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                'size': 1800, 'bytes_uploaded': 1800, 'uploaded_at': now - 10, 'updated_at': now - 10,
            }],
        }), encoding='utf-8')
        self.p._spool_receipts_file = str(rf_ok)
        self.p._spool_account_id = '1'
        self.p._receipts_cache = None
        det = {}
        st = self.p._receipt_state(
            dict(target_path=str(other_dest), dest=str(other_dest), account_id='1', date=now - 20),
            1, det, deadline=self.clock.now + 5.0, check_size=False,
        )
        self.assertEqual(st, 'CONFIRMED')
        self.assertFalse(det.get('receipt_error'))

    def test_p1_8_malformed_receipts_container_or_elements_return_unknown_and_keep_wal(self):
        cases = (
            ('null_elem', lambda dest_p, now: [None]),
            ('json_string', lambda dest_p, now: json.dumps([{
                'account_id': '1', 'target_path': str(dest_p),
                'status': 'FAILED', 'task_status': 'FAILED', 'phase': 'FAILED',
                'size': 2000, 'bytes_uploaded': 0, 'updated_at': now - 5,
            }])),
            ('missing_target', lambda dest_p, now: [{'account_id': '1'}]),
            ('null_account', lambda dest_p, now: [{'account_id': None, 'target_path': str(dest_p)}]),
            ('int_container', lambda dest_p, now: 123),
        )
        for mode, make_receipts in cases:
            tag = f'v43_p18_{mode}'
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(tag)
            saved_rows = list(self.rows)
            dest_p = self.library / f'Envious.S03E01.{tag}.1080p.mkv'

            # Round 1 (t+31s): empty rows, priority=1 -> clear_reads=1
            self.rows.clear()
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, mode,
            )

            # Round 2 (t+62s): fresh complete=True JSON with malformed receipts container/element
            self.rows.extend(saved_rows)
            self.clock.sleep(31)
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                'receipts': make_receipts(dest_p, self.clock.now),
            }), encoding='utf-8')
            self.p._receipts_cache = None
            det_direct = {}
            st_direct = self.p._receipt_state(
                dict(target_path=str(dest_p), dest=str(dest_p), account_id='1', date=self.clock.now - 60),
                2000, det_direct, deadline=self.clock.now + 5.0,
            )
            self.assertEqual(st_direct, 'UNKNOWN', mode)
            self.assertFalse(det_direct.get('receipt_missing'), mode)

            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, mode)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, mode)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), mode)

            # Delayed priority=0, clear rows, +90,000s -> MUST NOT stale_skipped or threshold_paused!
            self.files[t.hash][0].priority = 0
            self.rows.clear()
            self.clock.sleep(90000)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_final.get('library_skipped_pending') or {}, mode)
            self.assertNotIn(0, entry_final.get('stale_skipped') or [], mode)
            self.assertTrue(entry_final.get('guard_paused'), mode)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), mode)


class V11243CodexRound2ClosureTests(_v11242._TvMockMixin, GuardCase):
    """Codex 6.3 v1.12.43 二轮对抗终审全部 3 P0 + 5 P1 完整调用链闭环回归测试。"""

    _run_knot_replacement_r10 = _v11242.V11242CodexRound10ClosureTests._run_knot_replacement_r10
    _setup_r10_wal_timeout_task = _v11242.V11242CodexRound10ClosureTests._setup_r10_wal_timeout_task

    def test_p0_1_p0_2_p0_3_r2_gb_big5_upper_single_roman_and_tvb_xx_tech_never_delete_old(self):
        # Positive controls: TV集/MV集 excluded, glued sizes preserved, random tempdirs safe
        self.assertFalse(self.p._dir_has_residual_episode('TV集/MV集/Season 1'))
        self.assertTrue(self.p._text_seasons_consistent('Knot.S01-10GB/Knot.S01-10Mbps/Knot.S01.10.5GB', {1}))
        self.assertTrue(self.p._text_seasons_consistent('/tmp/tmpks04xyz/tmp1s02hdq/Show.S01E01.mkv', {1}))

        bad_paths = (
            # P0-1: GB.BIG5 / Audio after season or range
            'Knot.Season 02.GB.BIG5/Knot.E01.2160p.mkv',
            'Knot.S01-02.GB.BIG5/Knot.E01.2160p.mkv',
            'Knot.Season 02 GB BIG5/Knot.E01.2160p.mkv',
            'Knot.Season 2.Audio/Knot.E01.2160p.mkv',
            # P0-2: uppercase title glued to single-letter Roman + 季/集
            'KNOTX季/Knot.E01.2160p.mkv',
            'KNOTX集/Knot.E01.2160p.mkv',
            'KNOTV季/Knot.E01.2160p.mkv',
            'KNOTV集/Knot.E01.2160p.mkv',
            # P0-3: TVB/XX uppercase platform + HEVC / HDR10 / H.265 / 4K
            'Knot.2x02TVBHEVC/Knot.E01.2160p.mkv',
            'Knot.2x02XXHDR10/Knot.E01.2160p.mkv',
            'KnotS02XXH.265/Knot.E01.2160p.mkv',
            'Knot.02of12XXHDR10/Knot.E01.2160p.mkv',
            'Knot.2x02XX4K/Knot.E01.2160p.mkv',
        )
        idx = 1100
        for bp in bad_paths:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'cand {bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {bp}')
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r10(
                bp, 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {bp}')


    def test_p1_4_p1_5_r2_netflix_nfwebdldv_dvddp_and_2160p10bit_x2652160p_4kcustom_protected(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')

        # Positive controls: 4Kids, DVDRip, MaxDVDRip, DVD5, Adventure remain clean SDR
        for title, exp_res in (
            ('Alpha.2024.4Kids.1080p.WEB-DL', '1080p'),
            ('Alpha.2024.2160p.DVDRip.WEB-DL', '2160p'),
            ('Alpha.2024.2160p.MaxDVDRip.WEB-DL', '2160p'),
            ('Alpha.2024.2160p.DVD5.WEB-DL', '2160p'),
            ('Adventure.2024.2160p.WEB-DL', '2160p'),
            ('ADVENTURE.2024.2160p.WEB-DL', '2160p'),
        ):
            keys = self.p._content_version_keys({'tmdbid': 430, 'type': '电影'}, title, allow_metainfo=False)
            self.assertEqual(keys, {('movie', 430, exp_res, 'SDR', '')}, title)

        # P1-4 movie auto-delete: netflixdvweb-dl / nfweb-dldv / NFDVDDP5.1 / NFDVDTS / CustomDVDDP5.1 NEVER SDR or auto-deleted
        for j, mname in enumerate((
            'Alpha.2024.2160p.netflixdvweb-dl',
            'Alpha.2024.2160p.nfweb-dldv',
            'Alpha.2024.2160p.NFDVDDP5.1.WEB-DL',
            'Alpha.2024.2160p.NFDVDTS.WEB-DL',
            'Alpha.2024.2160p.CustomDVDDP5.1.WEB-DL',
        )):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = True
            self.p._dedupe_movie_by_resolution = True
            tmdb_m = 431 + j
            self.library_file(f'Alpha43r2.{j}.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=tmdb_m,
                              download_hash=f'alpha_v43r2_sdr_{j}', date=cur_date)
            (self.library / f'Alpha43r2.{j}.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tm = self.auto(f'alpha_v43r2_{j}', name=mname, kind='movie', tmdb=tmdb_m,
                           state='stoppedDL', progress=0.0)
            tm.added_on = int(now - 3600)
            self.files[tm.hash] = [self.file(f'{mname}.mkv', index=0, priority=1, progress=0.0, size=2000)]
            self.qbc.torrents_delete.reset_mock()
            self.prepare()
            self.assertFalse(self.p._content_keys.get(tm.hash), mname)
            self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
            self.prepare()
            self.qbc.torrents_delete.assert_not_called()


        # P1-4 + P1-5 season pack E02 protection in 1080p SDR pack (NEVER skip E02)
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.v43r2.1080p.mkv', type='tv', tmdbid=499,
                          seasons='S01', episodes='E02', download_hash='other_v43r2_pk', date=cur_date)
        (self.library / 'PxShow.S01E02.v43r2.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShow.S01/PxShow.S01E02.1080p.netflixdvweb-dl.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.nfweb-dldv.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.NFDVDDP5.1.WEB-DL.mkv',
            'PxShow.S01/PxShow.2160p10bitNF.S01E02.mkv',
            'PxShow.S01.2160p10bitNF/PxShow.S01E02.mkv',
            'PxShow.S01/PxShow.x2652160pNF.S01E02.mkv',
            'PxShow.S01/PxShow.4kCustom.S01E02.mkv',
            'PxShow.S01/PxShow.4kcustom.S01E02.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'v43r2_pk_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=499,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

    def test_p1_6_r2_local_partial_qb_payload_still_runs_own_session_negative_check_and_keeps_wal(self):
        for rcpt_kind in ('RUNNING', 'FAILED'):
            tag = f'v43r2_p16_{rcpt_kind.lower()}'
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(tag)

            # Round 1 (t+31s): empty rows, priority=1 -> clear_reads=1
            self.rows.clear()
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, tag,
            )

            # Round 2 (t+62s): place real 1000B .mkv.!qB in save_path + own-session transfer row + RUNNING/FAILED receipt
            self.clock.sleep(31)
            qb_part = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv.!qB'
            e02_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E02.1080p.mkv'
            qb_part.parent.mkdir(parents=True, exist_ok=True)
            qb_part.write_bytes(b'x' * 1000)
            e02_file.write_bytes(b'y' * 2000)
            cur_date = datetime.fromtimestamp(self.clock.now - 120).strftime('%Y-%m-%d %H:%M:%S')
            own_dest = self.library / f'Envious.S03E01.{tag}.1080p.mkv'
            own_dest.write_bytes(b'z' * 2000)
            self.library_file(
                own_dest.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                download_hash=t.hash, date=cur_date,
                src='/media/downloads/Envious.S03/Envious.S03E01.1080p.mkv',
            )
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                'receipts': [{
                    'account_id': '1', 'target_path': str(own_dest),
                    'status': rcpt_kind, 'task_status': rcpt_kind,
                    'phase': 'UPLOADING' if rcpt_kind == 'RUNNING' else 'FAILED',
                    'size': 2000, 'bytes_uploaded': 500 if rcpt_kind == 'RUNNING' else 0,
                    'updated_at': self.clock.now - 5,
                }],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._paths_known = True
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            # Real _local_files and real _get_transfer_records!
            self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, tag)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, tag)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), tag)
            self.assertTrue(entry_mid.get('guard_paused'), tag)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), tag)

    def test_p1_7_r2_cross_hash_missing_timestamp_sets_probe_error_and_blocks_24h_stale_skip(self):
        for target_state in ('zero_byte', 'missing'):
            tag = f'v43r2_p17_{target_state}'
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(tag)
            saved_rows = list(self.rows)
            for r in saved_rows:
                r.date = None
                r.ts = None
            dest_p = self.library / f'Envious.S03E01.{tag}.1080p.mkv'

            # Round 1 (t+31s): clear_reads=1
            self.rows.clear()
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, tag,
            )

            # Round 2 (t+62s): cross-hash row with date=None, ts=None, zero-byte/missing target, FAILED receipt
            self.rows.extend(saved_rows)
            if target_state == 'zero_byte':
                dest_p.write_bytes(b'')
            else:
                dest_p.unlink()
            self.clock.sleep(31)
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                'receipts': [{
                    'account_id': '1', 'target_path': str(dest_p),
                    'status': 'FAILED', 'task_status': 'FAILED', 'phase': 'FAILED',
                    'size': 2000, 'bytes_uploaded': 0, 'updated_at': self.clock.now - 5,
                }],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, tag)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, tag)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), tag)

            # Delayed priority=0 + 90,000s (keeping the row & refreshed FAILED receipt!) -> MUST NOT stale_skipped or threshold_paused!
            self.files[t.hash][0].priority = 0
            self.clock.sleep(90000)
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                'receipts': [{
                    'account_id': '1', 'target_path': str(dest_p),
                    'status': 'FAILED', 'task_status': 'FAILED', 'phase': 'FAILED',
                    'size': 2000, 'bytes_uploaded': 0, 'updated_at': self.clock.now - 5,
                }],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_final.get('library_skipped_pending') or {}, tag)
            self.assertNotIn(0, entry_final.get('stale_skipped') or [], tag)
            self.assertTrue(entry_final.get('guard_paused'), tag)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), tag)

    def test_p1_8_r2_same_source_cross_hash_matching_unknown_keeps_wal(self):
        from types import SimpleNamespace
        cases = (
            ('null_receipts', 'move', 2000, lambda dest_p, now: {'sampled_at': now, 'complete': True, 'account_id': '1', 'receipts': [None]}),
            ('stale_receipts', 'move', 2000, lambda dest_p, now: {'sampled_at': now - 95, 'complete': True, 'account_id': '1', 'receipts': []}),
            ('size_mismatch_failed', 'move', 1800, lambda dest_p, now: {
                'sampled_at': now, 'complete': True, 'account_id': '1',
                'receipts': [{'account_id': '1', 'target_path': str(dest_p), 'status': 'FAILED', 'task_status': 'FAILED', 'phase': 'FAILED', 'size': 1800, 'bytes_uploaded': 0, 'updated_at': now - 5}],
            }),
            ('copy_mode_running', 'copy', 2000, lambda dest_p, now: {
                'sampled_at': now, 'complete': True, 'account_id': '1',
                'receipts': [{'account_id': '1', 'target_path': str(dest_p), 'status': 'RUNNING', 'task_status': 'RUNNING', 'phase': 'UPLOADING', 'size': 2000, 'bytes_uploaded': 500, 'updated_at': now - 5}],
            }),
        )
        for mode, tr_mode, tr_size, make_rcpt in cases:
            tag = f'v43r2_p18_{mode}'
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(tag)
            dest_p = self.library / f'Envious.S03E01.{tag}.1080p.mkv'

            # Round 1 (t+31s): empty rows, priority=1 -> clear_reads=1
            self.rows.clear()
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, mode,
            )

            # Round 2 (t+62s): same-source cross-hash matching record returning UNKNOWN
            self.clock.sleep(31)
            cur_date = datetime.fromtimestamp(self.clock.now - 120).strftime('%Y-%m-%d %H:%M:%S')
            actual_src = str(Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv')
            matching_row = SimpleNamespace(
                id=9901, src=actual_src, dest=str(dest_p), status=True, mode=tr_mode,
                download_hash=f'other_same_src_{mode}', date=cur_date, account_id='1',
                src_fileitem={'path': actual_src, 'size': tr_size},
                dest_fileitem={'path': str(dest_p), 'size': tr_size, 'account_id': '1'},
            )
            rf.write_text(json.dumps(make_rcpt(dest_p, self.clock.now)), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[matching_row]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, mode)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, mode)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), mode)

            # Delayed priority=0, clear rows, +90,000s -> MUST NOT stale_skipped or threshold_paused!
            self.files[t.hash][0].priority = 0
            self.rows.clear()
            self.clock.sleep(90000)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_final.get('library_skipped_pending') or {}, mode)
            self.assertNotIn(0, entry_final.get('stale_skipped') or [], mode)
            self.assertTrue(entry_final.get('guard_paused'), mode)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), mode)


class V11243CodexRound3ClosureTests(_v11242._TvMockMixin, GuardCase):
    """Codex 6.3 v1.12.43 三轮对抗终审全部 3 P0 + 5 P1 完整调用链闭环回归测试。"""

    _run_knot_replacement_r10 = _v11242.V11242CodexRound10ClosureTests._run_knot_replacement_r10
    _setup_r10_wal_timeout_task = _v11242.V11242CodexRound10ClosureTests._setup_r10_wal_timeout_task

    def test_p0_1_p0_2_p0_3_r3_glued_gb_audio_digit_roman_and_nfdd51_netflixhd_never_delete_old(self):
        # Positive controls
        self.assertTrue(self.p._text_seasons_consistent('Knot.S01-10GB/Knot.S01-10Mbps/Knot.S01.2Audio/Knot.S01-2K/Knot.S01-3D', {1}))
        self.assertTrue(self.p._text_seasons_consistent('/tmp/tmpks04xyz/tmp1s02hdq/Show.S01E01.mkv', {1}))
        self.assertFalse(self.p._dir_has_residual_episode('TV集/MV集/Season 1'))

        bad_paths = (
            # P0-1: glued 02GB.BIG5 / 2Audio after Season or range
            'Knot.Season 02GB.BIG5/Knot.E01.2160p.mkv',
            'Knot.S01-02GB.BIG5/Knot.E01.2160p.mkv',
            'Knot.S01-2GB.BIG5/Knot.E01.2160p.mkv',
            'Knot.Season 2Audio/Knot.E01.2160p.mkv',
            # P0-2: digit followed by single/multi Roman + 季/集
            'Knot.2024V季/Knot.E01.2160p.mkv',
            'Knot.2024X集/Knot.E01.2160p.mkv',
            'Knot.2024XXI季/Knot.E01.2160p.mkv',
            'Knot.2024XXI集/Knot.E01.2160p.mkv',
            # P0-3: platform + DD5.1 / HD / MULTI
            'Knot.2x02NFDD5.1.WEB-DL/Knot.E01.2160p.mkv',
            'KnotS02NetflixHD.WEB-DL/Knot.E01.2160p.mkv',
            'Knot.02of12NFDD5.1.WEB-DL/Knot.E01.2160p.mkv',
            'Knot.2x02NFMULTI.WEB-DL/Knot.E01.2160p.mkv',
        )
        idx = 1300
        for bp in bad_paths:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'cand {bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {bp}')
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r10(
                bp, 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {bp}')


    def test_p1_4_p1_5_r3_chained_tech_platform_dv_hdr_and_resolution_protected(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')

        # Positive controls
        for title, exp_res in (
            ('RealSteel.2024.2160p.WEB-DL', '2160p'),
            ('FullMetal.2024.2160p.WEB-DL', '2160p'),
            ('MaxPayne.2024.2160p.WEB-DL', '2160p'),
            ('MaxDVDRip.2024.2160p.WEB-DL', '2160p'),
            ('Edric.2024.2160p.WEB-DL', '2160p'),
            ('Alpha.2024.4Kids.1080p.WEB-DL', '1080p'),
        ):
            keys = self.p._content_version_keys({'tmdbid': 420, 'type': '电影'}, title, allow_metainfo=False)
            self.assertEqual(keys, {('movie', 420, exp_res, 'SDR', '')}, title)

        # P1-4 movie auto-delete: tech+platform+dv/hdr/repack NEVER SDR or auto-deleted
        for j, mname in enumerate((
            'Alpha.2024.2160pnfdv.WEB-DL',
            'Alpha.2024.2160pnfhdr.WEB-DL',
            'Alpha.2024.2160p.web-dlnfdv',
            'Alpha.2024.2160p.nfdvrepack.WEB-DL',
            'Alpha.2024.2160p.nfdvcustom.WEB-DL',
        )):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = True
            self.p._dedupe_movie_by_resolution = True
            tmdb_m = 421 + j
            self.library_file(f'Alpha43r3.{j}.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=tmdb_m,
                              download_hash=f'alpha_v43r3_sdr_{j}', date=cur_date)
            (self.library / f'Alpha43r3.{j}.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tm = self.auto(f'alpha_v43r3_{j}', name=mname, kind='movie', tmdb=tmdb_m,
                           state='stoppedDL', progress=0.0)
            tm.added_on = int(now - 3600)
            self.files[tm.hash] = [self.file(f'{mname}.mkv', index=0, priority=1, progress=0.0, size=2000)]
            self.qbc.torrents_delete.reset_mock()
            self.prepare()
            self.assertFalse(self.p._content_keys.get(tm.hash), mname)
            self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
            self.prepare()
            self.qbc.torrents_delete.assert_not_called()


        # P1-4 + P1-5 season pack E02 protection in 1080p SDR pack
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.v43r3.1080p.mkv', type='tv', tmdbid=500,
                          seasons='S01', episodes='E02', download_hash='other_v43r3_pk', date=cur_date)
        (self.library / 'PxShow.S01E02.v43r3.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShow.S01/PxShow.S01E02.web-dlnfdv.1080p.mkv',
            'PxShow.S01/PxShow.S01E02.1080pnfdv.WEB-DL.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.nfdvrepack.mkv',
            'PxShow.S01/PxShow.web-dlnfx2652160p.S01E02.mkv',
            'PxShow.S01/PxShow.FooX2652160pBar.S01E02.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'v43r3_pk_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=500,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

    def test_p1_6_r3_local_partial_qb_with_own_hash_missing_timestamp_keeps_wal(self):
        for rcpt_kind in ('RUNNING', 'FAILED'):
            tag = f'v43r3_p16_{rcpt_kind.lower()}'
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(tag)

            # Round 1 (t+31s): clear_reads=1
            self.rows.clear()
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, tag,
            )

            # Round 2 (t+62s): real 1000B .mkv.!qB + own-hash row with date=None, ts=None + FAILED/RUNNING receipt
            self.clock.sleep(31)
            qb_part = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv.!qB'
            e02_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E02.1080p.mkv'
            qb_part.parent.mkdir(parents=True, exist_ok=True)
            qb_part.write_bytes(b'x' * 1000)
            e02_file.write_bytes(b'y' * 2000)
            own_dest = self.library / f'Envious.S03E01.{tag}.1080p.mkv'
            own_dest.write_bytes(b'z' * 2000)
            self.library_file(
                own_dest.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                download_hash=t.hash, date=None,
                src='/media/downloads/Envious.S03/Envious.S03E01.1080p.mkv',
            )
            self.rows[-1].date = None
            self.rows[-1].ts = None
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                'receipts': [{
                    'account_id': '1', 'target_path': str(own_dest),
                    'status': rcpt_kind, 'task_status': rcpt_kind,
                    'phase': 'UPLOADING' if rcpt_kind == 'RUNNING' else 'FAILED',
                    'size': 2000, 'bytes_uploaded': 500 if rcpt_kind == 'RUNNING' else 0,
                    'updated_at': self.clock.now - 5,
                }],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._paths_known = True
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, tag)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, tag)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), tag)
            self.assertTrue(entry_mid.get('guard_paused'), tag)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), tag)

    def test_p1_7_r3_local_partial_qb_still_runs_cross_hash_negative_check_and_keeps_wal(self):
        for case_mode in ('missing_ts_zero_byte', 'valid_ts_failed', 'valid_ts_running'):
            tag = f'v43r3_p17_{case_mode}'
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(tag)

            # Round 1 (t+31s): clear_reads=1
            self.rows.clear()
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, case_mode,
            )

            # Round 2 (t+62s): real 1000B .mkv.!qB + cross-hash target with missing ts / FAILED / RUNNING
            self.clock.sleep(31)
            qb_part = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv.!qB'
            e02_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E02.1080p.mkv'
            qb_part.parent.mkdir(parents=True, exist_ok=True)
            qb_part.write_bytes(b'x' * 1000)
            e02_file.write_bytes(b'y' * 2000)
            cur_date = datetime.fromtimestamp(self.clock.now - 120).strftime('%Y-%m-%d %H:%M:%S')
            cross_dest = self.library / f'Envious.S03E01.{tag}.1080p.mkv'
            cross_dest.write_bytes(b'' if case_mode == 'missing_ts_zero_byte' else b'z' * 2000)
            self.library_file(
                cross_dest.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                download_hash=f'other_cross_{case_mode}',
                date=None if case_mode == 'missing_ts_zero_byte' else cur_date,
            )
            if case_mode == 'missing_ts_zero_byte':
                self.rows[-1].date = None
                self.rows[-1].ts = None
            rcpt_st = 'RUNNING' if case_mode == 'valid_ts_running' else 'FAILED'
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                'receipts': [{
                    'account_id': '1', 'target_path': str(cross_dest),
                    'status': rcpt_st, 'task_status': rcpt_st,
                    'phase': 'UPLOADING' if rcpt_st == 'RUNNING' else 'FAILED',
                    'size': 2000, 'bytes_uploaded': 500 if rcpt_st == 'RUNNING' else 0,
                    'updated_at': self.clock.now - 5,
                }],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._paths_known = True
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, case_mode)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, case_mode)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), case_mode)
            self.assertTrue(entry_mid.get('guard_paused'), case_mode)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), case_mode)
            self.assertNotIn('0', entry_mid.get('library_skipped') or {}, case_mode)

    def test_p1_8_r3_same_source_confirmed_then_same_size_target_timeout_keeps_wal(self):
        from types import SimpleNamespace
        tag = 'v43r3_p18_size_timeout'
        self.p._reset_run_state()
        self.p.data.clear()
        self.p._content_targets_ids = set()
        self.p._content_targets = {}
        self.p._content_histories = {}
        self.p._content_history_sessions = {}
        self.rows.clear()
        self.torrents.clear()
        t, rf = self._setup_r10_wal_timeout_task(tag)
        dest_p = self.library / f'Envious.S03E01.{tag}.1080p.mkv'

        # Round 1 (t+31s): clear_reads=1
        self.rows.clear()
        self.clock.sleep(31)
        rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        self.assertEqual(
            (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
            1,
        )

        # Round 2 (t+62s): same-source cross-hash move + DONE receipt, _same_size_target consumes 2.1s (> 2.0s budget)
        self.clock.sleep(31)
        cur_date = datetime.fromtimestamp(self.clock.now - 120).strftime('%Y-%m-%d %H:%M:%S')
        actual_src = str(Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv')
        matching_row = SimpleNamespace(
            id=9902, src=actual_src, dest=str(dest_p), status=True, mode='move',
            download_hash='other_same_src_size_to', date=cur_date, account_id='1',
            src_fileitem={'path': actual_src, 'size': 2000},
            dest_fileitem={'path': str(dest_p), 'size': 2000, 'account_id': '1'},
        )
        rf.write_text(json.dumps({
            'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
            'receipts': [{
                'account_id': '1', 'target_path': str(dest_p),
                'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                'size': 2000, 'bytes_uploaded': 2000,
                'uploaded_at': self.clock.now - 60, 'updated_at': self.clock.now - 60,
            }],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._content_targets_ids = set()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0

        def slow_same_size(dest, expected, *, deadline=None):
            self.clock.sleep(2.1)
            return False

        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[matching_row]), \
                patch.object(self.p, '_same_size_target', side_effect=slow_same_size):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertIn('0', entry_mid.get('library_skipped_pending') or {})
        self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0)
        self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set())

        # Delayed priority=0, clear rows, +90,000s -> MUST NOT stale_skipped or threshold_paused!
        self.files[t.hash][0].priority = 0
        self.rows.clear()
        self.clock.sleep(90000)
        rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._content_targets_ids = set()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertIn('0', entry_final.get('library_skipped_pending') or {})
        self.assertNotIn(0, entry_final.get('stale_skipped') or [])
        self.assertTrue(entry_final.get('guard_paused'))
        self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or ())



class V11243CodexRound4ClosureTests(_v11242._TvMockMixin, GuardCase):
    """Codex 6.3 v1.12.43 四轮对抗终审全部 3 P0 + 5 P1 完整调用链闭环回归测试。"""

    _run_knot_replacement_r10 = _v11242.V11242CodexRound10ClosureTests._run_knot_replacement_r10
    _setup_r10_wal_timeout_task = _v11242.V11242CodexRound10ClosureTests._setup_r10_wal_timeout_task

    def test_p0_1_p0_2_p0_3_r4_gb_sep_digit_roman_ep_and_nf51_nfhdwebdl_dualaudio_never_delete_old(self):
        # Positive controls
        self.assertTrue(self.p._text_seasons_consistent('Knot.S01-10GB/Knot.S01-10Mbps/Knot.S01.2Audio/Knot.S01-2K/Knot.S01-3D', {1}))
        self.assertTrue(self.p._text_seasons_consistent('/tmp/tmpks04xyz/tmp1s02hdq/Show.S01E01.mkv', {1}))
        self.assertFalse(self.p._dir_has_residual_episode('TV集/MV集/Season 1'))

        bad_paths = (
            # P0-1: GB subtitle tag after +/&/[ or Chinese suffix
            'Knot.S01-2GB+BIG5/Knot.E01.2160p.mkv',
            'Knot.S01-2GB&BIG5/Knot.E01.2160p.mkv',
            'Knot.S01-2GB[BIG5]/Knot.E01.2160p.mkv',
            'Knot.S01-2GB+简体/Knot.E01.2160p.mkv',
            # P0-2: digit glued before Roman season S or E/EP episode
            'Knot.2024SII/Knot.E01.2160p.mkv',
            'Knot.2024S.II/Knot.E01.2160p.mkv',
            'Knot.2024s.II/Knot.E01.2160p.mkv',
            'Knot.2024E02/Knot.E01.2160p.mkv',
            'Knot.2024EP02/Knot.E01.2160p.mkv',
            'Knot.2024EII/Knot.E01.2160p.mkv',
            # P0-3: standalone 5.1 after platform, lowercase nfhdwebdl, DualAudio
            'KnotS02NF5.1.WEB-DL/Knot.E01.2160p.mkv',
            'Knot.2x02NF5.1.WEB-DL/Knot.E01.2160p.mkv',
            'Knot.02of12NF5.1.WEB-DL/Knot.E01.2160p.mkv',
            'Knot.2x02nfhdwebdl/Knot.E01.2160p.mkv',
            'KnotS02DualAudio/Knot.E01.2160p.mkv',
            'Knot.2x02nfdvdual.WEB-DL/Knot.E01.2160p.mkv',
        )
        idx = 1400
        for bp in bad_paths:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'cand {bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {bp}')
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r10(
                bp, 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {bp}')


    def test_p1_4_p1_5_r4_dvdual_dvdub_hdtvhdr_and_codec_glued_resolutions_protected(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')

        # Positive controls: DVD/DVDRip/DVD5/4Kids/Edric stay cleanly SDR
        for title, exp_res in (
            ('MaxDVDRip.2024.2160p.WEB-DL', '2160p'),
            ('DVDRip.2024.2160p.WEB-DL', '2160p'),
            ('DVD5.2024.2160p.WEB-DL', '2160p'),
            ('Alpha.2024.4Kids.1080p.WEB-DL', '1080p'),
            ('Edric.2024.2160p.WEB-DL', '2160p'),
        ):
            keys = self.p._content_version_keys({'tmdbid': 440, 'type': '电影'}, title, allow_metainfo=False)
            self.assertEqual(keys, {('movie', 440, exp_res, 'SDR', '')}, title)

        # P1-4 movie auto-delete: nfdvdual / nfdvdub / nfdvdualaudio / nfhdtvhdr NEVER SDR or auto-deleted
        for j, mname in enumerate((
            'Alpha.2024.2160p.nfdvdual.WEB-DL',
            'Alpha.2024.2160p.nfdvdub.WEB-DL',
            'Alpha.2024.2160p.nfdvdualaudio.WEB-DL',
            'Alpha.2024.2160p.nfhdtvhdr.WEB-DL',
        )):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = True
            self.p._dedupe_movie_by_resolution = True
            tmdb_m = 441 + j
            self.library_file(f'Alpha43r4.{j}.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=tmdb_m,
                              download_hash=f'alpha_v43r4_sdr_{j}', date=cur_date)
            (self.library / f'Alpha43r4.{j}.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tm = self.auto(f'alpha_v43r4_{j}', name=mname, kind='movie', tmdb=tmdb_m,
                           state='stoppedDL', progress=0.0)
            tm.added_on = int(now - 3600)
            self.files[tm.hash] = [self.file(f'{mname}.mkv', index=0, priority=1, progress=0.0, size=2000)]
            self.qbc.torrents_delete.reset_mock()
            self.prepare()
            self.assertFalse(self.p._content_keys.get(tm.hash), mname)
            self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
            self.prepare()
            self.qbc.torrents_delete.assert_not_called()


        # P1-4 + P1-5 season pack E02 protection
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.v43r4.1080p.mkv', type='tv', tmdbid=510,
                          seasons='S01', episodes='E02', download_hash='other_v43r4_pk', date=cur_date)
        (self.library / 'PxShow.S01E02.v43r4.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShow.S01/PxShow.S01E02.nfdvdual.1080p.mkv',
            'PxShow.S01/PxShow.S01E02.nfdvdub.1080p.mkv',
            'PxShow.S01/PxShow.S01E02.nfhdtvhdr.1080p.mkv',
            'PxShow.S01/PxShow.FooX2654K.S01E02.mkv',
            'PxShow.S01/PxShow.FooX2653840x2160.S01E02.mkv',
            'PxShow.S01/PxShow.FooAV14K.S01E02.mkv',
            'PxShow.S01/PxShow.FooVC12160p.S01E02.mkv',
            'PxShow.S01/PxShow.FooMPEG42160p.S01E02.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'v43r4_pk_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=510,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

    def test_p1_6_r4_own_hash_missing_ts_without_resolution_still_keeps_wal(self):
        for rcpt_kind in ('RUNNING', 'FAILED'):
            tag = f'v43r4_p16_{rcpt_kind.lower()}'
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(tag)

            # Round 1 (t+31s): clear_reads=1
            self.rows.clear()
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, tag,
            )

            # Round 2 (t+62s): real 1000B .mkv.!qB + own-hash TV row WITHOUT resolution, date=None, ts=None
            self.clock.sleep(31)
            qb_part = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv.!qB'
            e02_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E02.1080p.mkv'
            qb_part.parent.mkdir(parents=True, exist_ok=True)
            qb_part.write_bytes(b'x' * 1000)
            e02_file.write_bytes(b'y' * 2000)
            own_dest = self.library / f'Envious.S03E01.{tag}.mkv'
            own_dest.write_bytes(b'z' * 2000)
            self.library_file(
                own_dest.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                download_hash=t.hash, date=None,
                src='/media/downloads/Envious.S03/01.mkv',
            )
            self.rows[-1].date = None
            self.rows[-1].ts = None
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                'receipts': [{
                    'account_id': '1', 'target_path': str(own_dest),
                    'status': rcpt_kind, 'task_status': rcpt_kind,
                    'phase': 'UPLOADING' if rcpt_kind == 'RUNNING' else 'FAILED',
                    'size': 2000, 'bytes_uploaded': 500 if rcpt_kind == 'RUNNING' else 0,
                    'updated_at': self.clock.now - 5,
                }],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._paths_known = True
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, tag)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, tag)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), tag)
            self.assertTrue(entry_mid.get('guard_paused'), tag)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), tag)

    def test_p1_7_r4_local_partial_qb_with_healthy_and_abnormal_cross_hash_keeps_wal(self):
        for case_mode in ('missing_ts_zero_byte', 'valid_ts_failed', 'valid_ts_running'):
            tag = f'v43r4_p17_{case_mode}'
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(tag)

            # Round 1 (t+31s): clear_reads=1
            self.rows.clear()
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, case_mode,
            )

            # Round 2 (t+62s): real 1000B .mkv.!qB + abnormal cross-hash row + SECOND healthy cross-hash DONE row
            self.clock.sleep(31)
            qb_part = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv.!qB'
            e02_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E02.1080p.mkv'
            qb_part.parent.mkdir(parents=True, exist_ok=True)
            qb_part.write_bytes(b'x' * 1000)
            e02_file.write_bytes(b'y' * 2000)
            cur_date = datetime.fromtimestamp(self.clock.now - 120).strftime('%Y-%m-%d %H:%M:%S')
            bad_dest = self.library / f'Envious.S03E01.{tag}.bad.1080p.mkv'
            bad_dest.write_bytes(b'' if case_mode == 'missing_ts_zero_byte' else b'z' * 2000)
            ok_dest = self.library / f'Envious.S03E01.{tag}.ok.1080p.mkv'
            ok_dest.write_bytes(b'k' * 2000)
            self.library_file(
                bad_dest.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                download_hash=f'other_bad_{case_mode}',
                date=None if case_mode == 'missing_ts_zero_byte' else cur_date,
            )
            if case_mode == 'missing_ts_zero_byte':
                self.rows[-1].date = None
                self.rows[-1].ts = None
            self.library_file(
                ok_dest.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                download_hash=f'other_ok_{case_mode}', date=cur_date,
            )
            rcpt_st = 'RUNNING' if case_mode == 'valid_ts_running' else 'FAILED'
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                'receipts': [
                    {
                        'account_id': '1', 'target_path': str(bad_dest),
                        'status': rcpt_st, 'task_status': rcpt_st,
                        'phase': 'UPLOADING' if rcpt_st == 'RUNNING' else 'FAILED',
                        'size': 2000, 'bytes_uploaded': 500 if rcpt_st == 'RUNNING' else 0,
                        'updated_at': self.clock.now - 5,
                    },
                    {
                        'account_id': '1', 'target_path': str(ok_dest),
                        'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                        'size': 2000, 'bytes_uploaded': 2000,
                        'uploaded_at': self.clock.now - 5, 'updated_at': self.clock.now - 5,
                    },
                ],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._paths_known = True
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, case_mode)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, case_mode)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), case_mode)
            self.assertTrue(entry_mid.get('guard_paused'), case_mode)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), case_mode)

    def test_p1_8_r4_same_source_confirmed_but_same_size_target_false_keeps_wal(self):
        from types import SimpleNamespace
        for target_mode in ('short_1000b', 'zero_0b', 'missing'):
            tag = f'v43r4_p18_{target_mode}'
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(tag)
            dest_p = self.library / f'Envious.S03E01.{tag}.1080p.mkv'

            # Round 1 (t+31s): clear_reads=1
            self.rows.clear()
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, target_mode,
            )

            # Round 2 (t+62s): same-source cross-hash move (2000B + DONE receipt) but actual disk target is 1000B / 0B / missing!
            self.clock.sleep(31)
            if target_mode == 'short_1000b':
                dest_p.write_bytes(b'x' * 1000)
            elif target_mode == 'zero_0b':
                dest_p.write_bytes(b'')
            elif dest_p.exists():
                dest_p.unlink()
            cur_date = datetime.fromtimestamp(self.clock.now - 120).strftime('%Y-%m-%d %H:%M:%S')
            actual_src = str(Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv')
            matching_row = SimpleNamespace(
                id=9960, src=actual_src, dest=str(dest_p), status=True, mode='move',
                download_hash=f'other_same_src_{target_mode}', date=cur_date, account_id='1',
                src_fileitem={'path': actual_src, 'size': 2000},
                dest_fileitem={'path': str(dest_p), 'size': 2000, 'account_id': '1'},
            )
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                'receipts': [{
                    'account_id': '1', 'target_path': str(dest_p),
                    'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                    'size': 2000, 'bytes_uploaded': 2000,
                    'uploaded_at': self.clock.now - 5, 'updated_at': self.clock.now - 5,
                }],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[matching_row]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertNotEqual((entry_mid.get('states') or {}).get('0'), 'CONFIRMED', target_mode)
            self.assertNotIn('0', entry_mid.get('confirmed_files') or {}, target_mode)
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, target_mode)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, target_mode)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), target_mode)

            # Delayed priority=0, clear rows, +90,000s -> MUST NOT stale_skipped or threshold_paused!
            self.files[t.hash][0].priority = 0
            self.rows.clear()
            self.clock.sleep(90000)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_final = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_final.get('library_skipped_pending') or {}, target_mode)
            self.assertNotIn(0, entry_final.get('stale_skipped') or [], target_mode)
            self.assertTrue(entry_final.get('guard_paused'), target_mode)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), target_mode)



class V11243CodexRound5ClosureTests(_v11242._TvMockMixin, GuardCase):
    """Codex 6.3 v1.12.43 五轮对抗终审全部 3 P0 + 5 P1 完整调用链闭环回归测试。"""

    _run_knot_replacement_r10 = _v11242.V11242CodexRound10ClosureTests._run_knot_replacement_r10
    _setup_r10_wal_timeout_task = _v11242.V11242CodexRound10ClosureTests._setup_r10_wal_timeout_task

    def test_p0_1_p0_2_p0_3_r5_gb_variants_digit_lowercase_ep_and_unified_tech_tail_never_delete_old(self):
        # Positive controls
        self.assertTrue(self.p._text_seasons_consistent('Knot.S01-10GB/Knot.S01-10Mbps/Knot.S01.2Audio/Knot.S01-2K/Knot.S01-3D', {1}))
        self.assertTrue(self.p._text_seasons_consistent('/tmp/tmpks04xyz/tmp1s02hdq/Show.S01E01.mkv', {1}))
        self.assertFalse(self.p._dir_has_residual_episode('TV集/MV集/Season 1'))

        bad_paths = (
            # P0-1: GB subtitle tags with BIG-5 / Big 5 / 简中 / 繁中 / 中文字幕
            'Knot.S01-2GB+BIG-5/Knot.E01.2160p.mkv',
            'Knot.S01-2GB+Big 5/Knot.E01.2160p.mkv',
            'Knot.S01-2GB+简中/Knot.E01.2160p.mkv',
            'Knot.S01-2GB+繁中/Knot.E01.2160p.mkv',
            'Knot.S01-2GB+中文字幕/Knot.E01.2160p.mkv',
            # P0-2: digit + lowercase s/e/ep/Episode Roman or single-letter Roman
            'Knot.2024e02/Knot.E01.2160p.mkv',
            'Knot.2024ep.02/Knot.E01.2160p.mkv',
            'Knot.2024Episode.II/Knot.E01.2160p.mkv',
            'Knot.2024s.ii/Knot.E01.2160p.mkv',
            'Knot.2024SV/Knot.E01.2160p.mkv',
            'Knot.2024sv/Knot.E01.2160p.mkv',
            'Knot.2024EV/Knot.E01.2160p.mkv',
            # P0-3: chained tech tags with DualAudio / MultiAudio / HDRip / LPCM
            'KnotS02WEBRipDualAudio/Knot.E01.2160p.mkv',
            'KnotS021080pDualAudio/Knot.E01.2160p.mkv',
            'Knot.2x02WEBRipDualAudio/Knot.E01.2160p.mkv',
            'Knot.02of12WEBRipDualAudio/Knot.E01.2160p.mkv',
            'KnotS02HDRip/Knot.E01.2160p.mkv',
            'KnotS02LPCM/Knot.E01.2160p.mkv',
            'KnotS022160pMultiAudio/Knot.E01.2160p.mkv',
        )
        idx = 1500
        for bp in bad_paths:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'cand {bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {bp}')
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r10(
                bp, 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {bp}')


    def test_p1_4_p1_5_r5_repack_proper_res_dtshdr_4k_platform_px_bitdepth_and_vc1_mpeg4_protected(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')

        # Positive controls
        for title, exp_res in (
            ('MaxDVDRip.2024.2160p.WEB-DL', '2160p'),
            ('DVDRip.2024.2160p.WEB-DL', '2160p'),
            ('DVD5.2024.2160p.WEB-DL', '2160p'),
            ('Alpha.2024.4Kids.1080p.WEB-DL', '1080p'),
            ('Alpha.2024.2160p.REPACK2.WEB-DL', '2160p'),
        ):
            keys = self.p._content_version_keys({'tmdbid': 450, 'type': '电影'}, title, allow_metainfo=False)
            self.assertEqual(keys, {('movie', 450, exp_res, 'SDR', '')}, title)

        # P1-4 movie auto-delete: repack/proper + 2160p + dv/hdr & nfdtshdr NEVER SDR or auto-deleted
        for j, mname in enumerate((
            'Alpha.2024.repack2160pdv.WEB-DL',
            'Alpha.2024.proper2160phdr.WEB-DL',
            'Alpha.2024.nfrepack2160pdv.WEB-DL',
            'Alpha.2024.nfproper2160phdr.WEB-DL',
            'Alpha.2024.2160p.nfdtshdr.WEB-DL',
            'Alpha.2024.2160p.dts.hdr.WEB-DL',
        )):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = True
            self.p._dedupe_movie_by_resolution = True
            tmdb_m = 451 + j
            self.library_file(f'Alpha43r5.{j}.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=tmdb_m,
                              download_hash=f'alpha_v43r5_sdr_{j}', date=cur_date)
            (self.library / f'Alpha43r5.{j}.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tm = self.auto(f'alpha_v43r5_{j}', name=mname, kind='movie', tmdb=tmdb_m,
                           state='stoppedDL', progress=0.0)
            tm.added_on = int(now - 3600)
            self.files[tm.hash] = [self.file(f'{mname}.mkv', index=0, priority=1, progress=0.0, size=2000)]
            self.qbc.torrents_delete.reset_mock()
            self.prepare()
            if mname == 'Alpha.2024.2160p.dts.hdr.WEB-DL':
                self.assertEqual(self.p._content_keys.get(tm.hash), {('movie', tmdb_m, '2160p', 'HDR', '')}, mname)
            else:
                self.assertFalse(self.p._content_keys.get(tm.hash), mname)
            self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
            self.prepare()
            self.qbc.torrents_delete.assert_not_called()


        # P1-4 + P1-5 season pack E02 protection
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.v43r5.1080p.mkv', type='tv', tmdbid=520,
                          seasons='S01', episodes='E02', download_hash='other_v43r5_pk', date=cur_date)
        (self.library / 'PxShow.S01E02.v43r5.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShow.S01/PxShow.FooX2654knetflix.S01E02.mkv',
            'PxShow.S01/PxShow.FooX2654kdisney.S01E02.mkv',
            'PxShow.S01/PxShow.FooX2653840x216010bit.S01E02.mkv',
            'PxShow.S01/PxShow.FooVC-12160p.S01E02.mkv',
            'PxShow.S01/PxShow.FooMPEG-42160p.S01E02.mkv',
            'PxShow.S01/PxShow.S01E02.nfdtshdr.1080p.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'v43r5_pk_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=520,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

    def test_p1_6_r5_local_partial_qb_same_source_healthy_cross_hash_cannot_mask_abnormal_cross_hash(self):
        for case_mode in ('missing_ts_zero_byte', 'valid_ts_failed', 'valid_ts_running'):
            tag = f'v43r5_p16_{case_mode}'
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(tag)

            # Round 1 (t+31s): clear_reads=1
            self.rows.clear()
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, case_mode,
            )

            # Round 2 (t+62s): real 1000B .mkv.!qB + SAME-SOURCE healthy cross-hash DONE row + abnormal cross-hash row
            self.clock.sleep(31)
            qb_part = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv.!qB'
            e02_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E02.1080p.mkv'
            qb_part.parent.mkdir(parents=True, exist_ok=True)
            qb_part.write_bytes(b'x' * 1000)
            e02_file.write_bytes(b'y' * 2000)
            cur_date = datetime.fromtimestamp(self.clock.now - 120).strftime('%Y-%m-%d %H:%M:%S')
            actual_src = str(Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv')
            bad_dest = self.library / f'Envious.S03E01.{tag}.bad.1080p.mkv'
            bad_dest.write_bytes(b'' if case_mode == 'missing_ts_zero_byte' else b'z' * 2000)
            ok_dest = self.library / f'Envious.S03E01.{tag}.ok.1080p.mkv'
            ok_dest.write_bytes(b'k' * 2000)
            self.library_file(
                bad_dest.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                download_hash=f'other_bad_{case_mode}', account_id='1', size=2000,
                date=None if case_mode == 'missing_ts_zero_byte' else cur_date,
                dest_fileitem={'path': str(bad_dest), 'size': 2000, 'account_id': '1'},
            )
            if case_mode == 'missing_ts_zero_byte':
                self.rows[-1].date = None
                self.rows[-1].ts = None
            self.library_file(
                ok_dest.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                download_hash=f'other_same_src_ok_{case_mode}', date=cur_date,
                src=actual_src, account_id='1', size=2000,
                src_fileitem={'path': actual_src, 'size': 2000},
                dest_fileitem={'path': str(ok_dest), 'size': 2000, 'account_id': '1'},
            )
            rcpt_st = 'RUNNING' if case_mode == 'valid_ts_running' else 'FAILED'
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                'receipts': [
                    {
                        'account_id': '1', 'target_path': str(bad_dest),
                        'status': rcpt_st, 'task_status': rcpt_st,
                        'phase': 'UPLOADING' if rcpt_st == 'RUNNING' else 'FAILED',
                        'size': 2000, 'bytes_uploaded': 500 if rcpt_st == 'RUNNING' else 0,
                        'updated_at': self.clock.now - 5,
                    },
                    {
                        'account_id': '1', 'target_path': str(ok_dest),
                        'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                        'size': 2000, 'bytes_uploaded': 2000,
                        'uploaded_at': self.clock.now - 5, 'updated_at': self.clock.now - 5,
                    },
                ],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._paths_known = True
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertNotEqual((entry_mid.get('states') or {}).get('0'), 'LOCAL_PRESENT', case_mode)
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, case_mode)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, case_mode)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), case_mode)
            self.assertTrue(entry_mid.get('guard_paused'), case_mode)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), case_mode)

    def test_p1_7_r5_local_partial_qb_with_same_source_confirmed_short_target_keeps_wal(self):
        for target_mode in ('short_1000b', 'zero_0b', 'missing'):
            tag = f'v43r5_p17_{target_mode}'
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(tag)
            dest_p = self.library / f'Envious.S03E01.{tag}.1080p.mkv'

            # Round 1 (t+31s): clear_reads=1
            self.rows.clear()
            self.clock.sleep(31)
            rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                    patch.object(self.p, '_get_transfer_records', return_value=[]):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            self.assertEqual(
                (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                1, target_mode,
            )

            # Round 2 (t+62s): real 1000B .mkv.!qB + healthy E02 + same-source move (2000B + SUCCEEDED receipt) but target is 1000B/0B/missing
            self.clock.sleep(31)
            qb_part = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv.!qB'
            e02_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E02.1080p.mkv'
            qb_part.parent.mkdir(parents=True, exist_ok=True)
            qb_part.write_bytes(b'x' * 1000)
            e02_file.write_bytes(b'y' * 2000)
            if target_mode == 'short_1000b':
                dest_p.write_bytes(b'z' * 1000)
            elif target_mode == 'zero_0b':
                dest_p.write_bytes(b'')
            elif dest_p.exists():
                dest_p.unlink()
            cur_date = datetime.fromtimestamp(self.clock.now - 120).strftime('%Y-%m-%d %H:%M:%S')
            actual_src = str(Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv')
            self.library_file(
                dest_p.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                download_hash=f'other_short_{target_mode}', date=cur_date, src=actual_src,
                account_id='1', size=2000,
                src_fileitem={'path': actual_src, 'size': 2000},
                dest_fileitem={'path': str(dest_p), 'size': 2000, 'account_id': '1'},
            )
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                'receipts': [{
                    'account_id': '1', 'target_path': str(dest_p),
                    'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                    'size': 2000, 'bytes_uploaded': 2000,
                    'uploaded_at': self.clock.now - 5, 'updated_at': self.clock.now - 5,
                }],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._paths_known = True
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertNotIn((entry_mid.get('states') or {}).get('0'), ('CONFIRMED', 'LOCAL_PRESENT'), target_mode)
            self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, target_mode)
            self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, target_mode)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), target_mode)
            self.assertTrue(entry_mid.get('guard_paused'), target_mode)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), target_mode)

    def test_p1_8_r5_cached_confirmed_files_shortened_target_revokes_cache_and_keeps_wal(self):
        for target_mode in ('short_1000b', 'zero_0b', 'missing'):
            tag = f'v43r5_p18_{target_mode}'
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(tag)
            dest_p = self.library / f'Envious.S03E01.{tag}.1080p.mkv'

            # Round 1 (t+31s): same-source move, 2000B target on disk, valid SUCCEEDED receipt -> populates confirmed_files['0'], keeps WAL (priority=1)
            self.rows.clear()
            self.clock.sleep(31)
            dest_p.write_bytes(b'k' * 2000)
            cur_date = datetime.fromtimestamp(self.clock.now - 120).strftime('%Y-%m-%d %H:%M:%S')
            actual_src = str(Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv')
            self.library_file(
                dest_p.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                download_hash=f'other_cache_ok_{target_mode}', date=cur_date, src=actual_src,
                account_id='1', size=2000,
                src_fileitem={'path': actual_src, 'size': 2000},
                dest_fileitem={'path': str(dest_p), 'size': 2000, 'account_id': '1'},
            )
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                'receipts': [{
                    'account_id': '1', 'target_path': str(dest_p),
                    'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                    'size': 2000, 'bytes_uploaded': 2000,
                    'uploaded_at': self.clock.now - 5, 'updated_at': self.clock.now - 5,
                }],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_r1 = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_r1.get('confirmed_files') or {}, target_mode)
            self.assertIn('0', entry_r1.get('library_skipped_pending') or {}, target_mode)

            # Round 2 (t+62s): transfer row disappears, target becomes 1000B / 0B / missing, valid receipt still present
            self.rows.clear()
            self.clock.sleep(31)
            if target_mode == 'short_1000b':
                dest_p.write_bytes(b'x' * 1000)
            elif target_mode == 'zero_0b':
                dest_p.write_bytes(b'')
            elif dest_p.exists():
                dest_p.unlink()
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                'receipts': [{
                    'account_id': '1', 'target_path': str(dest_p),
                    'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                    'size': 2000, 'bytes_uploaded': 2000,
                    'uploaded_at': self.clock.now - 36, 'updated_at': self.clock.now - 5,
                }],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_r2 = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertNotEqual((entry_r2.get('states') or {}).get('0'), 'CONFIRMED', target_mode)
            self.assertNotIn('0', entry_r2.get('confirmed_files') or {}, target_mode)
            self.assertIn('0', entry_r2.get('library_skipped_pending') or {}, target_mode)
            self.assertEqual((entry_r2.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, target_mode)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), target_mode)
            self.assertTrue(entry_r2.get('guard_paused'), target_mode)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), target_mode)



class V11243CodexRound6ClosureTests(_v11242._TvMockMixin, GuardCase):
    """Codex 6.3 v1.12.43 六轮对抗终审全部 3 P0 + 4 P1 完整调用链闭环回归测试。"""

    _run_knot_replacement_r10 = _v11242.V11242CodexRound10ClosureTests._run_knot_replacement_r10
    _setup_r10_wal_timeout_task = _v11242.V11242CodexRound10ClosureTests._setup_r10_wal_timeout_task

    def test_p0_1_p0_2_p0_3_r6_gb_punct_eno_cardinal_and_compact_dd51_h265_2audio_never_delete_old(self):
        # Positive controls
        self.assertTrue(self.p._text_seasons_consistent('Knot.S01-10GB/Knot.S01-10Mbps/Knot.S01.2Audio/Knot.S01-2K/Knot.S01-3D', {1}))
        self.assertTrue(self.p._text_seasons_consistent('/tmp/tmpks04xyz/tmp1s02hdq/Show.S01E01.mkv', {1}))
        self.assertFalse(self.p._dir_has_residual_episode('TV集/MV集/Season 1'))

        bad_paths = (
            # P0-1: middle dot / closing bracket / B5 / 中英双语
            'Knot.S01-2GB·BIG5/Knot.E01.2160p.mkv',
            'Knot.[S01-2GB][BIG5]/Knot.E01.2160p.mkv',
            'Knot.S01-2GB+B5字幕/Knot.E01.2160p.mkv',
            'Knot.S01-2GB+中英双语/Knot.E01.2160p.mkv',
            # P0-2: glued ENo.02 / eNo.02 and cardinal E.Two / S.Two
            'Knot.2024ENo.02/Knot.E01.2160p.mkv',
            'Knot.2024eNo.02/Knot.E01.2160p.mkv',
            'Knot.2024E.Two/Knot.E01.2160p.mkv',
            'Knot.2024S.Two/Knot.E01.2160p.mkv',
            # P0-3: compact DD51 / H-265 / 2Audio chained tags
            'KnotS02WEBRipDD51/Knot.E01.2160p.mkv',
            'Knot.2x02NFDD51.WEB-DL/Knot.E01.2160p.mkv',
            'Knot.02of12NFDD51.WEB-DL/Knot.E01.2160p.mkv',
            'KnotS02WEBRipH-265/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2Audio/Knot.E01.2160p.mkv',
        )
        idx = 1600
        for bp in bad_paths:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'cand {bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {bp}')
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r10(
                bp, 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {bp}')


    def test_p1_4_p1_5_r6_v_res_ddp51_px_hyphen_bitdepth_and_4kchs_protected(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')

        # Positive controls
        for title, exp_res in (
            ('MaxDVDRip.2024.2160p.WEB-DL', '2160p'),
            ('DVDRip.2024.2160p.WEB-DL', '2160p'),
            ('DVD5.2024.2160p.WEB-DL', '2160p'),
            ('Alpha.2024.4Kids.1080p.WEB-DL', '1080p'),
            ('Alpha.2024.2160p.REPACK2.WEB-DL', '2160p'),
            ('Alpha.2024.2160p.Foo2160pEdric.WEB-DL', '2160p'),
        ):
            keys = self.p._content_version_keys({'tmdbid': 460, 'type': '电影'}, title, allow_metainfo=False)
            self.assertEqual(keys, {('movie', 460, exp_res, 'SDR', '')}, title)

        # P1-4 movie auto-delete: v+res+dv/hdr, nfddp51webdldv, unknown prefix + res + dv
        for j, mname in enumerate((
            'Alpha.2024.v2160pdv.WEB-DL',
            'Alpha.2024.nfv2160phdr.WEB-DL',
            'Alpha.2024.nfv4kdv.WEB-DL',
            'Alpha.2024.nfddp51webdldv.2160p',
            'Alpha.2024.FooBar2160pdv.WEB-DL',
        )):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = True
            self.p._dedupe_movie_by_resolution = True
            tmdb_m = 461 + j
            self.library_file(f'Alpha43r6.{j}.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=tmdb_m,
                              download_hash=f'alpha_v43r6_sdr_{j}', date=cur_date)
            (self.library / f'Alpha43r6.{j}.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tm = self.auto(f'alpha_v43r6_{j}', name=mname, kind='movie', tmdb=tmdb_m,
                           state='stoppedDL', progress=0.0)
            tm.added_on = int(now - 3600)
            self.files[tm.hash] = [self.file(f'{mname}.mkv', index=0, priority=1, progress=0.0, size=2000)]
            self.qbc.torrents_delete.reset_mock()
            self.prepare()
            self.assertFalse(self.p._content_keys.get(tm.hash), mname)
            self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
            self.prepare()
            self.qbc.torrents_delete.assert_not_called()


        # P1-5 season pack E02 protection
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.v43r6.1080p.mkv', type='tv', tmdbid=530,
                          seasons='S01', episodes='E02', download_hash='other_v43r6_pk', date=cur_date)
        (self.library / 'PxShow.S01E02.v43r6.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShow.S01/PxShow.3840x216010-bit.S01E02.mkv',
            'PxShow.S01/PxShow.FooX2653840x216010-bit.S01E02.mkv',
            'PxShow.S01/PxShow.FooX2654kchs.S01E02.mkv',
            'PxShow.S01/PxShow.S01E02.nfddp51webdldv.1080p.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'v43r6_pk_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=530,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

    def test_p1_6_r6_missing_local_same_source_healthy_cross_hash_cannot_mask_abnormal_cross_hash(self):
        for prio in (0, 1):
            for case_mode in ('missing_ts_zero_byte', 'valid_ts_failed', 'valid_ts_running'):
                tag = f'v43r6_p16_p{prio}_{case_mode}'
                self.p._reset_run_state()
                self.p.data.clear()
                self.p._content_targets_ids = set()
                self.p._content_targets = {}
                self.p._content_histories = {}
                self.p._content_history_sessions = {}
                self.rows.clear()
                self.torrents.clear()
                t, rf = self._setup_r10_wal_timeout_task(tag)

                # Round 1 (t+31s): clear_reads=1
                self.rows.clear()
                self.clock.sleep(31)
                rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
                self.p._receipts_cache = None
                self.p._reset_run_state()
                self.p._enable_spool_guard = True
                self.p._enable_library_dup_guard = True
                self.p._enable_download_threshold = True
                self.p._spool_receipts_file = str(rf)
                self.p._spool_account_id = '1'
                self.p._round_deadline = self.clock.now + 30.0
                with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                        patch.object(self.p, '_get_transfer_records', return_value=[]):
                    self.p._recheck_upload_guard_paused(self.downloader, [t])
                self.assertEqual(
                    (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                    1, tag,
                )

                # Round 2 (t+62s): E01 local MISSING (only E02 on disk), same-source healthy cross-hash + abnormal cross-hash
                self.clock.sleep(31)
                self.files[t.hash][0].priority = prio
                e02_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E02.1080p.mkv'
                e02_file.parent.mkdir(parents=True, exist_ok=True)
                e02_file.write_bytes(b'y' * 2000)
                cur_date = datetime.fromtimestamp(self.clock.now - 120).strftime('%Y-%m-%d %H:%M:%S')
                actual_src = str(Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv')
                bad_dest = self.library / f'Envious.S03E01.{tag}.bad.1080p.mkv'
                bad_dest.write_bytes(b'' if case_mode == 'missing_ts_zero_byte' else b'z' * 2000)
                ok_dest = self.library / f'Envious.S03E01.{tag}.ok.1080p.mkv'
                ok_dest.write_bytes(b'k' * 2000)
                self.library_file(
                    bad_dest.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                    download_hash=f'other_bad_{tag}', account_id='1', size=2000,
                    date=None if case_mode == 'missing_ts_zero_byte' else cur_date,
                    dest_fileitem={'path': str(bad_dest), 'size': 2000, 'account_id': '1'},
                )
                if case_mode == 'missing_ts_zero_byte':
                    self.rows[-1].date = None
                    self.rows[-1].ts = None
                self.library_file(
                    ok_dest.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                    download_hash=f'other_same_src_ok_{tag}', date=cur_date,
                    src=actual_src, account_id='1', size=2000,
                    src_fileitem={'path': actual_src, 'size': 2000},
                    dest_fileitem={'path': str(ok_dest), 'size': 2000, 'account_id': '1'},
                )
                rcpt_st = 'RUNNING' if case_mode == 'valid_ts_running' else 'FAILED'
                rf.write_text(json.dumps({
                    'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                    'receipts': [
                        {
                            'account_id': '1', 'target_path': str(bad_dest),
                            'status': rcpt_st, 'task_status': rcpt_st,
                            'phase': 'UPLOADING' if rcpt_st == 'RUNNING' else 'FAILED',
                            'size': 2000, 'bytes_uploaded': 500 if rcpt_st == 'RUNNING' else 0,
                            'updated_at': self.clock.now - 5,
                        },
                        {
                            'account_id': '1', 'target_path': str(ok_dest),
                            'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                            'size': 2000, 'bytes_uploaded': 2000,
                            'uploaded_at': self.clock.now - 5, 'updated_at': self.clock.now - 5,
                        },
                    ],
                }), encoding='utf-8')
                self.p._receipts_cache = None
                self.p._reset_run_state()
                self.p._paths_known = True
                self.p._content_targets_ids = set()
                self.p._enable_spool_guard = True
                self.p._enable_library_dup_guard = True
                self.p._enable_download_threshold = True
                self.p._spool_receipts_file = str(rf)
                self.p._spool_account_id = '1'
                self.p._round_deadline = self.clock.now + 30.0
                self.p._recheck_upload_guard_paused(self.downloader, [t])
                entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
                self.assertNotEqual((entry_mid.get('states') or {}).get('0'), 'CONFIRMED', tag)
                self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, tag)
                self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, tag)
                self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), tag)
                self.assertTrue(entry_mid.get('guard_paused'), tag)
                self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), tag)

    def test_p1_8_r6_local_partial_reappears_still_rechecks_confirmed_cache_and_keeps_wal(self):
        for case_mode in ('short_1000b', 'zero_0b', 'missing', 'full_failed_receipt'):
            tag = f'v43r6_p18_{case_mode}'
            self.p._reset_run_state()
            self.p.data.clear()
            self.p._content_targets_ids = set()
            self.p._content_targets = {}
            self.p._content_histories = {}
            self.p._content_history_sessions = {}
            self.rows.clear()
            self.torrents.clear()
            t, rf = self._setup_r10_wal_timeout_task(tag)
            dest_p = self.library / f'Envious.S03E01.{tag}.1080p.mkv'

            # Round 1 (t+31s): populate confirmed_files['0'] while WAL remains active
            self.rows.clear()
            self.clock.sleep(31)
            dest_p.write_bytes(b'k' * 2000)
            cur_date = datetime.fromtimestamp(self.clock.now - 120).strftime('%Y-%m-%d %H:%M:%S')
            actual_src = str(Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv')
            self.library_file(
                dest_p.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                download_hash=f'other_cache_ok_{tag}', date=cur_date, src=actual_src,
                account_id='1', size=2000,
                src_fileitem={'path': actual_src, 'size': 2000},
                dest_fileitem={'path': str(dest_p), 'size': 2000, 'account_id': '1'},
            )
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                'receipts': [{
                    'account_id': '1', 'target_path': str(dest_p),
                    'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                    'size': 2000, 'bytes_uploaded': 2000,
                    'uploaded_at': self.clock.now - 5, 'updated_at': self.clock.now - 5,
                }],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            with patch.object(self.p, '_local_files', return_value=({1}, set())):
                self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_r1 = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertIn('0', entry_r1.get('confirmed_files') or {}, case_mode)
            self.assertIn('0', entry_r1.get('library_skipped_pending') or {}, case_mode)

            # Round 2 (t+62s): clear transfer rows, local 1000B .!qB REAPPEARS + 2000B E02, target shortened/0B/missing OR receipt FAILED
            self.rows.clear()
            self.clock.sleep(31)
            qb_part = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv.!qB'
            e02_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E02.1080p.mkv'
            qb_part.parent.mkdir(parents=True, exist_ok=True)
            qb_part.write_bytes(b'x' * 1000)
            e02_file.write_bytes(b'y' * 2000)
            if case_mode == 'short_1000b':
                dest_p.write_bytes(b'z' * 1000)
            elif case_mode == 'zero_0b':
                dest_p.write_bytes(b'')
            elif case_mode == 'missing' and dest_p.exists():
                dest_p.unlink()
            elif case_mode == 'full_failed_receipt':
                dest_p.write_bytes(b'k' * 2000)
            if case_mode == 'full_failed_receipt':
                rcpt = {
                    'account_id': '1', 'target_path': str(dest_p),
                    'status': 'FAILED', 'task_status': 'FAILED', 'phase': 'FAILED',
                    'size': 2000, 'bytes_uploaded': 0, 'updated_at': self.clock.now - 5,
                }
            else:
                rcpt = {
                    'account_id': '1', 'target_path': str(dest_p),
                    'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                    'size': 2000, 'bytes_uploaded': 2000,
                    'uploaded_at': self.clock.now - 36, 'updated_at': self.clock.now - 5,
                }
            rf.write_text(json.dumps({
                'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                'receipts': [rcpt],
            }), encoding='utf-8')
            self.p._receipts_cache = None
            self.p._reset_run_state()
            self.p._paths_known = True
            self.p._content_targets_ids = set()
            self.p._enable_spool_guard = True
            self.p._enable_library_dup_guard = True
            self.p._enable_download_threshold = True
            self.p._spool_receipts_file = str(rf)
            self.p._spool_account_id = '1'
            self.p._round_deadline = self.clock.now + 30.0
            self.p._recheck_upload_guard_paused(self.downloader, [t])
            entry_r2 = self.p.data['file_upload_guard']['qb'][t.hash]
            self.assertNotIn((entry_r2.get('states') or {}).get('0'), ('CONFIRMED', 'LOCAL_PRESENT'), case_mode)
            self.assertNotIn('0', entry_r2.get('confirmed_files') or {}, case_mode)
            self.assertIn('0', entry_r2.get('library_skipped_pending') or {}, case_mode)
            self.assertEqual((entry_r2.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, case_mode)
            self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), case_mode)
            self.assertTrue(entry_r2.get('guard_paused'), case_mode)
            self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), case_mode)



class V11243CodexRound7ClosureTests(_v11242._TvMockMixin, GuardCase):
    """Codex 6.3 v1.12.43 七轮对抗终审全部 3 P0 + 4 P1 完整调用链闭环回归测试。"""

    _run_knot_replacement_r10 = _v11242.V11242CodexRound10ClosureTests._run_knot_replacement_r10
    _setup_r10_wal_timeout_task = _v11242.V11242CodexRound10ClosureTests._setup_r10_wal_timeout_task

    def test_p0_1_p0_2_p0_3_r7_gb_en_jp_ext_eno_nodot_and_2ch_6ch_never_delete_old(self):
        # Positive controls
        self.assertTrue(self.p._text_seasons_consistent('Knot.S01-10GB/Knot.S01-10Mbps/Knot.S01.2Audio/Knot.S01-2K/Knot.S01-3D', {1}))
        self.assertTrue(self.p._text_seasons_consistent('/tmp/tmpks04xyz/tmp1s02hdq/Show.S01E01.mkv', {1}))
        self.assertFalse(self.p._dir_has_residual_episode('TV集/MV集/Season 1'))

        bad_paths = (
            # P0-1: GB + 英字 / 外挂字幕 / 日文字幕 / 内封字幕
            'Knot.S01-2GB+英字/Knot.E01.2160p.mkv',
            'Knot.S01-2GB+外挂字幕/Knot.E01.2160p.mkv',
            'Knot.S01-2GB+日文字幕/Knot.E01.2160p.mkv',
            'Knot.S01-2GB+内封字幕/Knot.E01.2160p.mkv',
            # P0-2: ENo02 / eNo02 / SNo02 without dot
            'Knot.2024ENo02/Knot.E01.2160p.mkv',
            'Knot.2024eNo02/Knot.E01.2160p.mkv',
            'Knot.2024SNo02/Knot.E01.2160p.mkv',
            # P0-3: 2CH / 6CH after tech or platform
            'KnotS02WEBRip2CH/Knot.E01.2160p.mkv',
            'KnotS02WEBRip6CH/Knot.E01.2160p.mkv',
            'Knot.2x02NF2CH.WEB-DL/Knot.E01.2160p.mkv',
            'Knot.02of12NF2CH.WEB-DL/Knot.E01.2160p.mkv',
        )
        idx = 1700
        for bp in bad_paths:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'cand {bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {bp}')
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r10(
                bp, 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {bp}')


    def test_p1_4_p1_5_r7_2audio_51ch_dv_hdr_and_audio_channel_glued_resolutions_protected(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')

        # Positive controls
        for title, exp_res in (
            ('MaxDVDRip.2024.2160p.WEB-DL', '2160p'),
            ('DVDRip.2024.2160p.WEB-DL', '2160p'),
            ('DVD5.2024.2160p.WEB-DL', '2160p'),
            ('Alpha.2024.4Kids.1080p.WEB-DL', '1080p'),
            ('Alpha.2024.2160p.REPACK2.WEB-DL', '2160p'),
            ('Alpha.2024.DDP2160p.WEB-DL', '2160p'),
        ):
            keys = self.p._content_version_keys({'tmdbid': 470, 'type': '电影'}, title, allow_metainfo=False)
            self.assertEqual(keys, {('movie', 470, exp_res, 'SDR', '')}, title)

        # P1-4 movie auto-delete: 2audio + dv/hdr and ddp51ch + dv
        for j, mname in enumerate((
            'Alpha.2024.nfwebdl2audiodv.2160p',
            'Alpha.2024.webdl2audiohdr.2160p',
            'Alpha.2024.nfddp51chdv.2160p',
        )):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = True
            self.p._dedupe_movie_by_resolution = True
            tmdb_m = 471 + j
            self.library_file(f'Alpha43r7.{j}.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=tmdb_m,
                              download_hash=f'alpha_v43r7_sdr_{j}', date=cur_date)
            (self.library / f'Alpha43r7.{j}.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tm = self.auto(f'alpha_v43r7_{j}', name=mname, kind='movie', tmdb=tmdb_m,
                           state='stoppedDL', progress=0.0)
            tm.added_on = int(now - 3600)
            self.files[tm.hash] = [self.file(f'{mname}.mkv', index=0, priority=1, progress=0.0, size=2000)]
            self.qbc.torrents_delete.reset_mock()
            self.prepare()
            self.assertFalse(self.p._content_keys.get(tm.hash), mname)
            self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
            self.prepare()
            self.qbc.torrents_delete.assert_not_called()


        # P1-5 season pack E02 protection: audio channel glued before resolution / 4k / pixel dim
        self.p._reset_run_state()
        self.rows.clear()
        self.torrents.clear()
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        self.library_file('PxShow.S01E02.v43r7.1080p.mkv', type='tv', tmdbid=540,
                          seasons='S01', episodes='E02', download_hash='other_v43r7_pk', date=cur_date)
        (self.library / 'PxShow.S01E02.v43r7.1080p.mkv').write_bytes(b'x' * 2000)
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        for i, e02_path in enumerate((
            'PxShow.S01/PxShow.DDP5.12160p.S01E02.mkv',
            'PxShow.S01/PxShow.NFDDP512160p.S01E02.mkv',
            'PxShow.S01/PxShow.NFDD514k.S01E02.mkv',
            'PxShow.S01/PxShow.NFDDP513840x2160.S01E02.mkv',
            'PxShow.S01/PxShow.AAC2.02160p.S01E02.mkv',
        )):
            self.p._reset_run_state()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            t = self.auto(f'v43r7_pk_{i}', name='PxShow.S01.2024.1080p.WEB-DL', kind='tv', tmdb=540,
                          state='stoppedDL', progress=0.0)
            self.records[t.hash].seasons = 'S01'
            self.records[t.hash].episodes = ''
            self.files[t.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(e02_path, index=1, priority=1, progress=0.0, size=2000),
                self.file('PxShow.S01/PxShow.S01E03.1080p.mkv', index=2, priority=1, progress=0.0, size=2000),
            ]
            self.prepare()
            self.p._content_start_allowed(self.downloader, t, self.clock.now + 5)
            self.assertEqual([f.priority for f in self.files[t.hash]], [1, 1, 1], e02_path)

    def test_p1_6_r7_cross_hash_status_false_or_empty_dest_with_fileitem_blocks_wal_clear(self):
        for mut_kind in ('status_false', 'empty_dest_fileitem'):
            for case_mode in ('missing_ts_zero_byte', 'valid_ts_failed', 'valid_ts_running'):
                tag = f'v43r7_p16_{mut_kind}_{case_mode}'
                self.p._reset_run_state()
                self.p.data.clear()
                self.p._content_targets_ids = set()
                self.p._content_targets = {}
                self.p._content_histories = {}
                self.p._content_history_sessions = {}
                self.rows.clear()
                self.torrents.clear()
                t, rf = self._setup_r10_wal_timeout_task(tag)

                # Round 1 (t+31s): clear_reads=1
                self.rows.clear()
                self.clock.sleep(31)
                rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
                self.p._receipts_cache = None
                self.p._reset_run_state()
                self.p._enable_spool_guard = True
                self.p._enable_library_dup_guard = True
                self.p._enable_download_threshold = True
                self.p._spool_receipts_file = str(rf)
                self.p._spool_account_id = '1'
                self.p._round_deadline = self.clock.now + 30.0
                with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                        patch.object(self.p, '_get_transfer_records', return_value=[]):
                    self.p._recheck_upload_guard_paused(self.downloader, [t])
                self.assertEqual(
                    (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
                    1, tag,
                )

                # Round 2 (t+62s): priority=0, missing local E01, healthy same-source cross-hash + abnormal cross-hash with status=False OR dest=''
                self.clock.sleep(31)
                self.files[t.hash][0].priority = 0
                e02_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E02.1080p.mkv'
                e02_file.parent.mkdir(parents=True, exist_ok=True)
                e02_file.write_bytes(b'y' * 2000)
                cur_date = datetime.fromtimestamp(self.clock.now - 120).strftime('%Y-%m-%d %H:%M:%S')
                actual_src = str(Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv')
                bad_dest = self.library / f'Envious.S03E01.{tag}.bad.1080p.mkv'
                bad_dest.write_bytes(b'' if case_mode == 'missing_ts_zero_byte' else b'z' * 2000)
                ok_dest = self.library / f'Envious.S03E01.{tag}.ok.1080p.mkv'
                ok_dest.write_bytes(b'k' * 2000)
                self.library_file(
                    bad_dest.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                    download_hash=f'other_bad_{tag}', account_id='1', size=2000,
                    date=None if case_mode == 'missing_ts_zero_byte' else cur_date,
                    dest_fileitem={'path': str(bad_dest), 'size': 2000, 'account_id': '1'},
                )
                if case_mode == 'missing_ts_zero_byte':
                    self.rows[-1].date = None
                    self.rows[-1].ts = None
                if mut_kind == 'status_false':
                    self.rows[-1].status = False
                else:
                    self.rows[-1].dest = ''
                self.library_file(
                    ok_dest.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                    download_hash=f'other_same_src_ok_{tag}', date=cur_date,
                    src=actual_src, account_id='1', size=2000,
                    src_fileitem={'path': actual_src, 'size': 2000},
                    dest_fileitem={'path': str(ok_dest), 'size': 2000, 'account_id': '1'},
                )
                rcpt_st = 'RUNNING' if case_mode == 'valid_ts_running' else 'FAILED'
                rf.write_text(json.dumps({
                    'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                    'receipts': [
                        {
                            'account_id': '1', 'target_path': str(bad_dest),
                            'status': rcpt_st, 'task_status': rcpt_st,
                            'phase': 'UPLOADING' if rcpt_st == 'RUNNING' else 'FAILED',
                            'size': 2000, 'bytes_uploaded': 500 if rcpt_st == 'RUNNING' else 0,
                            'updated_at': self.clock.now - 5,
                        },
                        {
                            'account_id': '1', 'target_path': str(ok_dest),
                            'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                            'size': 2000, 'bytes_uploaded': 2000,
                            'uploaded_at': self.clock.now - 5, 'updated_at': self.clock.now - 5,
                        },
                    ],
                }), encoding='utf-8')
                self.p._receipts_cache = None
                self.p._reset_run_state()
                self.p._paths_known = True
                self.p._content_targets_ids = set()
                self.p._enable_spool_guard = True
                self.p._enable_library_dup_guard = True
                self.p._enable_download_threshold = True
                self.p._spool_receipts_file = str(rf)
                self.p._spool_account_id = '1'
                self.p._round_deadline = self.clock.now + 30.0
                self.p._recheck_upload_guard_paused(self.downloader, [t])
                entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
                self.assertNotEqual((entry_mid.get('states') or {}).get('0'), 'CONFIRMED', tag)
                self.assertIn('0', entry_mid.get('library_skipped_pending') or {}, tag)
                self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, tag)
                self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), tag)
                self.assertTrue(entry_mid.get('guard_paused'), tag)
                self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), tag)

    def test_p1_8_r7_cached_target_a_rechecked_even_when_new_matching_target_b_is_healthy(self):
        for b_owner_kind in ('other_hash', 'own_hash'):
            for case_mode in ('short_1000b', 'zero_0b', 'missing', 'full_failed_receipt'):
                tag = f'v43r7_p18_{b_owner_kind}_{case_mode}'
                self.p._reset_run_state()
                self.p.data.clear()
                self.p._content_targets_ids = set()
                self.p._content_targets = {}
                self.p._content_histories = {}
                self.p._content_history_sessions = {}
                self.rows.clear()
                self.torrents.clear()
                t, rf = self._setup_r10_wal_timeout_task(tag)
                dest_a = self.library / f'Envious.S03E01.{tag}.A.1080p.mkv'
                dest_b = self.library / f'Envious.S03E01.{tag}.B.1080p.mkv'

                # Round 1 (t+31s): populate confirmed_files['0'] -> target A
                self.rows.clear()
                self.clock.sleep(31)
                dest_a.write_bytes(b'k' * 2000)
                cur_date = datetime.fromtimestamp(self.clock.now - 120).strftime('%Y-%m-%d %H:%M:%S')
                actual_src = str(Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv')
                self.library_file(
                    dest_a.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                    download_hash=f'other_cache_a_{tag}', date=cur_date, src=actual_src,
                    account_id='1', size=2000,
                    src_fileitem={'path': actual_src, 'size': 2000},
                    dest_fileitem={'path': str(dest_a), 'size': 2000, 'account_id': '1'},
                )
                rf.write_text(json.dumps({
                    'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                    'receipts': [{
                        'account_id': '1', 'target_path': str(dest_a),
                        'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                        'size': 2000, 'bytes_uploaded': 2000,
                        'uploaded_at': self.clock.now - 5, 'updated_at': self.clock.now - 5,
                    }],
                }), encoding='utf-8')
                self.p._receipts_cache = None
                self.p._reset_run_state()
                self.p._content_targets_ids = set()
                self.p._enable_spool_guard = True
                self.p._enable_library_dup_guard = True
                self.p._enable_download_threshold = True
                self.p._spool_receipts_file = str(rf)
                self.p._spool_account_id = '1'
                self.p._round_deadline = self.clock.now + 30.0
                with patch.object(self.p, '_local_files', return_value=({1}, set())):
                    self.p._recheck_upload_guard_paused(self.downloader, [t])
                entry_r1 = self.p.data['file_upload_guard']['qb'][t.hash]
                self.assertIn('0', entry_r1.get('confirmed_files') or {}, tag)
                self.assertIn('0', entry_r1.get('library_skipped_pending') or {}, tag)

                # Round 2 (t+62s): local 1000B .!qB + healthy same-source matching target B, while cached target A is degraded/FAILED
                self.rows.clear()
                self.clock.sleep(31)
                qb_part = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv.!qB'
                e02_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E02.1080p.mkv'
                qb_part.parent.mkdir(parents=True, exist_ok=True)
                qb_part.write_bytes(b'x' * 1000)
                e02_file.write_bytes(b'y' * 2000)
                dest_b.write_bytes(b'b' * 2000)
                if case_mode == 'short_1000b':
                    dest_a.write_bytes(b'z' * 1000)
                elif case_mode == 'zero_0b':
                    dest_a.write_bytes(b'')
                elif case_mode == 'missing' and dest_a.exists():
                    dest_a.unlink()
                elif case_mode == 'full_failed_receipt':
                    dest_a.write_bytes(b'k' * 2000)
                b_date = datetime.fromtimestamp(self.clock.now - 10).strftime('%Y-%m-%d %H:%M:%S')
                self.library_file(
                    dest_b.name, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
                    download_hash=(t.hash if b_owner_kind == 'own_hash' else f'other_b_{tag}'),
                    date=b_date, src=actual_src, account_id='1', size=2000,
                    src_fileitem={'path': actual_src, 'size': 2000},
                    dest_fileitem={'path': str(dest_b), 'size': 2000, 'account_id': '1'},
                )
                rcpt_a = (
                    {
                        'account_id': '1', 'target_path': str(dest_a),
                        'status': 'FAILED', 'task_status': 'FAILED', 'phase': 'FAILED',
                        'size': 2000, 'bytes_uploaded': 0, 'updated_at': self.clock.now - 5,
                    }
                    if case_mode == 'full_failed_receipt'
                    else {
                        'account_id': '1', 'target_path': str(dest_a),
                        'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                        'size': 2000, 'bytes_uploaded': 2000,
                        'uploaded_at': self.clock.now - 36, 'updated_at': self.clock.now - 5,
                    }
                )
                rcpt_b = {
                    'account_id': '1', 'target_path': str(dest_b),
                    'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                    'size': 2000, 'bytes_uploaded': 2000,
                    'uploaded_at': self.clock.now - 5, 'updated_at': self.clock.now - 5,
                }
                rf.write_text(json.dumps({
                    'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
                    'receipts': [rcpt_a, rcpt_b],
                }), encoding='utf-8')
                self.p._receipts_cache = None
                self.p._reset_run_state()
                self.p._paths_known = True
                self.p._content_targets_ids = set()
                self.p._enable_spool_guard = True
                self.p._enable_library_dup_guard = True
                self.p._enable_download_threshold = True
                self.p._spool_receipts_file = str(rf)
                self.p._spool_account_id = '1'
                self.p._round_deadline = self.clock.now + 30.0
                self.p._recheck_upload_guard_paused(self.downloader, [t])
                entry_r2 = self.p.data['file_upload_guard']['qb'][t.hash]
                self.assertNotIn((entry_r2.get('states') or {}).get('0'), ('CONFIRMED', 'LOCAL_PRESENT'), tag)
                self.assertNotIn('0', entry_r2.get('confirmed_files') or {}, tag)
                self.assertIn('0', entry_r2.get('library_skipped_pending') or {}, tag)
                self.assertEqual((entry_r2.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0, tag)
                self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set(), tag)
                self.assertTrue(entry_r2.get('guard_paused'), tag)
                self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or (), tag)



class V11243CodexRound8ClosureTests(_v11242._TvMockMixin, GuardCase):
    """Codex 6.3 v1.12.43 八轮放行终审 1 P0 + 2 P1 完整调用链闭环回归测试。"""

    _run_knot_replacement_r10 = _v11242.V11242CodexRound10ClosureTests._run_knot_replacement_r10
    _setup_r10_wal_timeout_task = _v11242.V11242CodexRound10ClosureTests._setup_r10_wal_timeout_task

    def test_p0_1_r8_channel_glued_before_resolution_or_aac_never_deletes_old(self):
        # Positive controls
        self.assertTrue(self.p._text_seasons_consistent('Knot.S01-10GB/Knot.S01-10Mbps/Knot.S01.2Audio/Knot.S01-2K/Knot.S01-3D', {1}))
        self.assertTrue(self.p._text_seasons_consistent('/tmp/tmpks04xyz/tmp1s02hdq/3Days/3Ddriver/Show.S01E01.mkv', {1}))

        bad_paths = (
            'KnotS02WEBRip2CH2160p/Knot.E01.2160p.mkv',
            'KnotS02NF2CH2160p/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2CHAAC/Knot.E01.2160p.mkv',
            'KnotS02WEBRip6CHAtmos/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2CHTRUEHD/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2CHTVB/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2CHIMAX/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2CHSDR/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2CHuncut/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2CH60fps/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2CH60p/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2CH320kbps/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2CH5Mbps/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2CHsdNF/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2CH2Audio/Knot.E01.2160p.mkv',
            'KnotS02NF2K/Knot.E01.2160p.mkv',
            'KnotS02NF3D/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2K/Knot.E01.2160p.mkv',
            'KnotS02WEBRip3D/Knot.E01.2160p.mkv',
            'KnotS02DD512K/Knot.E01.2160p.mkv',
            'KnotS022CH3D/Knot.E01.2160p.mkv',
            'KnotS02WEBRip3Dnf/Knot.E01.2160p.mkv',
            'KnotS02WEBRip3Dv2/Knot.E01.2160p.mkv',
            'KnotS02NF3Dv2/Knot.E01.2160p.mkv',
            'KnotS02True-HD/Knot.E01.2160p.mkv',
            'KnotS02E-AC-3/Knot.E01.2160p.mkv',
            'KnotS02XX-E-AC-3/Knot.E01.2160p.mkv',
            'KnotS02WEBRip3Dsc2160p/Knot.E01.2160p.mkv',
            'KnotS02WEBRip3Dgbbig5/Knot.E01.2160p.mkv',
            'KnotS02NF3Dtchdr/Knot.E01.2160p.mkv',
            'KnotS02NFsc2160p/Knot.E01.2160p.mkv',
            'KnotS02NFv2/Knot.E01.2160p.mkv',
            'KnotS02NFE01/Knot.E01.2160p.mkv',
            'KnotS02XX-2160p/Knot.E01.2160p.mkv',
            'KnotS02XX-HEVC/Knot.E01.2160p.mkv',
            'Knot.1x02XX-2160p/Knot.E01.2160p.mkv',
            'Knot.1x02XX-E-AC-3/Knot.E01.2160p.mkv',
            'Knot.1x02XX-WEB-DL/Knot.E01.2160p.mkv',
            'ShowE02XX-2160p/Knot.E01.2160p.mkv',
            'ShowE02XX-2024/Knot.E01.2160p.mkv',
            'Season 1/Knot.S01E01.1x02XX-2160p.mkv',
            'KnotS02WEBRip2CHsc2160p/Knot.E01.2160p.mkv',
            'KnotS02NF2CHsc2160p/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2CHgb2160p/Knot.E01.2160p.mkv',
            'KnotS02NFsctc2160p/Knot.E01.2160p.mkv',
            'KnotS02WEBRip3Dsctc2160p/Knot.E01.2160p.mkv',
            'KnotS02NFsce01/Knot.E01.2160p.mkv',
            'KnotS02TVRip/Knot.E01.2160p.mkv',
            'KnotS02TV-Rip/Knot.E01.2160p.mkv',
            'KnotS02XX-TVRip/Knot.E01.2160p.mkv',
            'KnotS02XX-TV-Rip/Knot.E01.2160p.mkv',
            'KnotS02UHDRip/Knot.E01.2160p.mkv',
            'KnotS02UHDTV/Knot.E01.2160p.mkv',
            'KnotS02FHDRip/Knot.E01.2160p.mkv',
            'KnotS02QHDTV/Knot.E01.2160p.mkv',
        )
        idx = 1800
        for bp in bad_paths:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                old_h, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'cand {bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {bp}')
            idx += 1
            old_h, new_h, res_map = self._run_knot_replacement_r10(
                bp, 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {bp}')

        # NxM 主集号 stem 含 XX-<tech> 残余集号与尾随裸集号均必须判 False
        self.assertFalse(self.p._stem_episodes_consistent('Season 1/Knot.1x01.1x02XX-2160p.mkv', 1, {1}))
        self.assertFalse(self.p._stem_episodes_consistent('Season 1/Knot.1x01.1x02XX-E-AC-3.mkv', 1, {1}))
        self.assertFalse(self.p._stem_episodes_consistent('Season 1/Knot.1x01.ShowE02XX-2160p.mkv', 1, {1}))
        self.assertFalse(self.p._stem_episodes_consistent('Season 1/Knot.1x01.2160p.02.mkv', 1, {1}))
        self.assertTrue(self.p._stem_episodes_consistent('Season 1/Knot.1x01.2160p.mkv', 1, {1}))

    def test_p1_2_r8_ch_glued_before_atmos_or_aac_preserves_dv_hdr_and_blocks_movie_delete(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')

        # Positive controls
        for title, exp_res, exp_part in (
            ('MaxDVDRip.2024.2160p.WEB-DL', '2160p', ''),
            ('Alpha.2024.4Kids.1080p.WEB-DL', '1080p', ''),
            ('Alpha.2024.DDP2160p.WEB-DL', '2160p', ''),
            ('Alpha.2024.60-part1.2160p.WEB-DL', '2160p', '1'),
            ('Alpha.2024.60-pcm.2160p.WEB-DL', '2160p', ''),
            ('Alpha.2024.3Ddriver.2160p.WEB-DL', '2160p', ''),
            ('Alpha.2024.3Days.2160p.WEB-DL', '2160p', ''),
            ('Alpha.2025.1.2160p.WEB-DL', '2160p', ''),
        ):
            keys = self.p._content_version_keys({'tmdbid': 480, 'type': '电影'}, title, allow_metainfo=False)
            self.assertEqual(keys, {('movie', 480, exp_res, 'SDR', exp_part)}, title)

        cases = (
            ('Alpha.2024.nfddp51chatmosdv.2160p', set()),
            ('Alpha.2024.ddp5.1chatmosdv.2160p', {('movie', 482, '2160p', 'DV', '')}),
            ('Alpha.2024.webdl6chaacdv.2160p', {('movie', 483, '2160p', 'DV', '')}),
            ('Alpha.2024.webdl6chaachdr.2160p', {('movie', 484, '2160p', 'HDR', '')}),
            ('Alpha.2024.webdl6CHTRUEHDdv.2160p', {('movie', 485, '2160p', 'DV', '')}),
            ('Alpha.2024.webdl6CHTRUEHDhdr.2160p', {('movie', 486, '2160p', 'HDR', '')}),
            ('Alpha.2024.webdl6CHSDdv.2160p', {('movie', 487, '2160p', 'DV', '')}),
            ('Alpha.2024.webdl6CH60fpsdv.2160p', {('movie', 488, '2160p', 'DV', '')}),
            ('Alpha.2024.webdl6CHuncutdv.2160p', set()),
            ('Alpha.2024.webdl6CH60-fpsdv.2160p', {('movie', 490, '2160p', 'DV', '')}),
            ('Alpha.2024.webdl6CH60.fpshdr.2160p', {('movie', 491, '2160p', 'HDR', '')}),
            ('Alpha.2024.webdl6CH60-Hzhdr.2160p', {('movie', 492, '2160p', 'HDR', '')}),
            ('Alpha.2024.webdl6CHsdNFdv.2160p', set()),
            ('Alpha.2024.webdl6CHsdIMAXhdr.2160p', set()),
            ('Alpha.2024.webdl6CH320-kbpsdv.2160p', {('movie', 495, '2160p', 'DV', '')}),
            ('Alpha.2024.webdl6CH5.1-CHdv.2160p', {('movie', 496, '2160p', 'DV', '')}),
            ('Alpha.2024.23.976pdv.2160p', {('movie', 497, '2160p', 'DV', '')}),
            ('Alpha.2024.60-pdv.2160p', {('movie', 498, '2160p', 'DV', '')}),
            ('Alpha.2024.webdldd-plusdv.2160p', {('movie', 499, '2160p', 'DV', '')}),
            ('Alpha.2024.2CHdd-plusdv.2160p', {('movie', 500, '2160p', 'DV', '')}),
            ('Alpha.2024.3Dhdr.2160p', {('movie', 501, '2160p', 'HDR', '')}),
            ('Alpha.2024.2CH3Ddv.2160p', {('movie', 502, '2160p', 'DV', '')}),
            ('Alpha.2024.DD51h-265dv.2160p', {('movie', 503, '2160p', 'DV', '')}),
            ('Alpha.2024.REPACK3Ddv.2160p', set()),
            ('Alpha.2024.REPACK2Kdv.2160p', set()),
            ('Alpha.2024.PROPER60-pdv.2160p', set()),
            ('Alpha.2024.REPACK23.976pdv.2160p', set()),
            ('Alpha.2024.v3Ddv.2160p', set()),
            ('Alpha.2024.3840x21603Ddv.2160p', {('movie', 509, '2160p', 'DV', '')}),
            ('Alpha.2024.3840x21602CHhdr.2160p', {('movie', 510, '2160p', 'HDR', '')}),
            ('Alpha.2024.webdl5.1dd-plusdv.2160p', {('movie', 511, '2160p', 'DV', '')}),
            ('Alpha.2024.5.1atmosdv.2160p', {('movie', 512, '2160p', 'DV', '')}),
            ('Alpha.2024.5.1Mbpsdv.2160p', {('movie', 513, '2160p', 'DV', '')}),
            ('Alpha.2024.AV15.1atmosdv.2160p', {('movie', 514, '2160p', 'DV', '')}),
            ('Alpha.2024.E-AC-35.1atmosdv.2160p', {('movie', 515, '2160p', 'DV', '')}),
            ('Alpha.2024.E-AC-32CHdv.2160p', {('movie', 516, '2160p', 'DV', '')}),
            ('Alpha.2024.HD-Camdv.2160p', {('movie', 517, '2160p', 'DV', '')}),
            ('Alpha.2024.HD-TShdr.2160p', {('movie', 518, '2160p', 'HDR', '')}),
            ('Alpha.2024.3Dscdv.2160p', set()),
            ('Alpha.2024.3Dtchdr.2160p', set()),
            ('Alpha.2024.3Dgbdv.2160p', set()),
            ('Alpha.2024.AAC.5.1Mbpsdv.2160p', {('movie', 522, '2160p', 'DV', '')}),
            ('Alpha.2024.AAC.5.1-Mbpsdv.2160p', {('movie', 523, '2160p', 'DV', '')}),
            ('Alpha.2024.DD51Mbpsdv.2160p', {('movie', 524, '2160p', 'DV', '')}),
            ('Alpha.2024.2160p.webdl6CHscdv', set()),
            ('Alpha.2024.2160p.webdl6CHtchdr', set()),
            ('Alpha.2024.2160p.3Dsctcdv', set()),
            ('Alpha.2024.2160p.AAC.200kbpsdv', {('movie', 528, '2160p', 'DV', '')}),
            ('Alpha.2024.2160p.DD510kbpsdv', {('movie', 529, '2160p', 'DV', '')}),
            ('Alpha.2024.2160p.DDP.510kbpsdv', {('movie', 530, '2160p', 'DV', '')}),
            ('Alpha.2024.2160p.AAC.20.0Mbpsdv', {('movie', 531, '2160p', 'DV', '')}),
            ('Alpha.2024.2160p.UHD-Ripdv', {('movie', 532, '2160p', 'DV', '')}),
            ('Alpha.2024.2160p.UHD-TVdv', {('movie', 533, '2160p', 'DV', '')}),
            ('Alpha.2024.2160p.TrueHD-TVdv', set()),
            ('Alpha.2024.2160p.MP32.0atmosdv', {('movie', 535, '2160p', 'DV', '')}),
            ('Alpha.2024.2160p.webdl6CHtvripdv', {('movie', 536, '2160p', 'DV', '')}),
            ('Alpha.2024.2160p.2CHtv-ripdv', {('movie', 537, '2160p', 'DV', '')}),
            ('Alpha.2024.2160p.x265.10Mbpsdv', {('movie', 538, '2160p', 'DV', '')}),
            ('Alpha.2024.2160p.H.265.10Mbpsdv', {('movie', 539, '2160p', 'DV', '')}),
            ('Alpha.2024.2160p.AC3.640kbpsdv', {('movie', 540, '2160p', 'DV', '')}),
            ('Alpha.2024.2160p.AV1.12Mbpsdv', {('movie', 541, '2160p', 'DV', '')}),
            ('Alpha.2024.2160p.MP3.320kbpsdv', {('movie', 542, '2160p', 'DV', '')}),
            ('Alpha.Part1.10Mbpsdv.2024.2160p', {('movie', 543, '2160p', 'DV', '1')}),
        )
        for j, (mname, expected_keys) in enumerate(cases):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = True
            self.p._dedupe_movie_by_resolution = True
            tmdb_m = 481 + j
            self.library_file(f'Alpha43r8.{j}.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=tmdb_m,
                              download_hash=f'alpha_v43r8_sdr_{j}', date=cur_date)
            (self.library / f'Alpha43r8.{j}.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tm = self.auto(f'alpha_v43r8_{j}', name=mname, kind='movie', tmdb=tmdb_m,
                           state='stoppedDL', progress=0.0)
            tm.added_on = int(now - 3600)
            self.files[tm.hash] = [self.file(f'{mname}.mkv', index=0, priority=1, progress=0.0, size=2000)]
            self.qbc.torrents_delete.reset_mock()
            self.prepare()
            got_keys = self.p._content_keys.get(tm.hash) or set()
            self.assertNotIn(('movie', tmdb_m, '2160p', 'SDR', ''), got_keys, mname)
            self.assertEqual(got_keys, expected_keys, mname)
            self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
            self.prepare()
            self.qbc.torrents_delete.assert_not_called()

        # 整季包 1080p SDR 不得因 XX-HEVC 残余集号、200kbpsdv、UHD-Ripdv 或 CustomMP3+2160p/4K/3840x2160 误跳集
        pack_cases = (
            'PxShow.1x03XX-HEVC/PxShow.S01E02.1080p.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.AAC.200kbpsdv.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.UHD-Ripdv.mkv',
            'PxShow.S01/PxShow.CustomMP32160p.S01E02.mkv',
            'PxShow.S01/PxShow.CustomMP34K.S01E02.mkv',
            'PxShow.S01/PxShow.CustomMP33840x2160.S01E02.mkv',
            'PxShow.S01/PxShow.S01E02.10Mbpsdv.1080p.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.x265.10Mbpsdv.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.AC3.640kbpsdv.mkv',
        )
        for k, rel_path in enumerate(pack_cases):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = False
            tmdb_p = 540 + k
            self.library_file(f'PxShow43.{k}.S01E02.1080p.WEB-DL.mkv', type='tv', tmdbid=tmdb_p,
                              seasons='S01', episodes='E02', download_hash=f'px_lib_{k}', date=cur_date)
            (self.library / f'PxShow43.{k}.S01E02.1080p.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tp = self.auto(f'px_pack_{k}', name='PxShow.S01.1080p.WEB-DL', kind='tv', tmdb=tmdb_p,
                           state='stoppedDL', progress=0.0)
            self.records[tp.hash].seasons = 'S01'
            self.files[tp.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(rel_path, index=1, priority=1, progress=0.0, size=2000),
            ]
            self.qbc.torrents_file_priority.reset_mock()
            self.prepare()
            self.p._content_start_allowed(self.downloader, tp, self.clock.now + 30.0)
            self.qbc.torrents_file_priority.assert_not_called()

    def test_p1_3_r8_cross_hash_missing_ts_failed_row_not_masked_by_older_success_same_target(self):
        tag = 'v43r8_p13_missing_ts_fail'
        self.p._reset_run_state()
        self.p.data.clear()
        self.p._content_targets_ids = set()
        self.p._content_targets = {}
        self.p._content_histories = {}
        self.p._content_history_sessions = {}
        self.rows.clear()
        self.torrents.clear()
        t, rf = self._setup_r10_wal_timeout_task(tag)

        # Round 1 (t+31s): clear_reads=1
        self.rows.clear()
        self.clock.sleep(31)
        rf.write_text(json.dumps({'sampled_at': self.clock.now, 'complete': True, 'account_id': '1', 'receipts': []}), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        with patch.object(self.p, '_local_files', return_value=({1}, set())), \
                patch.object(self.p, '_get_transfer_records', return_value=[]):
            self.p._recheck_upload_guard_paused(self.downloader, [t])
        self.assertEqual(
            (self.p.data['file_upload_guard']['qb'][t.hash].get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'),
            1,
        )

        # Round 2 (t+62s): priority=0, missing local E01, healthy same-source target B,
        # and same-owner target A (0B, no receipt) with older id=101 status=True AND newer id=102 status=False date=None ts=None!
        self.clock.sleep(31)
        self.files[t.hash][0].priority = 0
        e02_file = Path(t.save_path) / 'Envious.S03' / 'Envious.S03E02.1080p.mkv'
        e02_file.parent.mkdir(parents=True, exist_ok=True)
        e02_file.write_bytes(b'y' * 2000)
        actual_src = str(Path(t.save_path) / 'Envious.S03' / 'Envious.S03E01.1080p.mkv')
        dest_a = self.library / f'Envious.S03E01.{tag}.A.1080p.mkv'
        dest_a.write_bytes(b'')
        dest_b = self.library / f'Envious.S03E01.{tag}.B.1080p.mkv'
        dest_b.write_bytes(b'k' * 2000)
        old_date = datetime.fromtimestamp(self.clock.now - 180).strftime('%Y-%m-%d %H:%M:%S')
        ok_date = datetime.fromtimestamp(self.clock.now - 60).strftime('%Y-%m-%d %H:%M:%S')
        self.library_file(
            dest_a.name, id=101, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
            download_hash='other_owner_a', status=True, date=old_date, account_id='1', size=2000,
            dest_fileitem={'path': str(dest_a), 'size': 2000, 'account_id': '1'},
        )
        self.library_file(
            dest_a.name, id=102, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
            download_hash='other_owner_a', status=False, date=None, account_id='1', size=2000,
            dest_fileitem={'path': str(dest_a), 'size': 2000, 'account_id': '1'},
        )
        self.rows[-1].date = None
        self.rows[-1].ts = None
        self.library_file(
            dest_b.name, id=103, type='tv', tmdbid=261615, seasons='S03', episodes='E01',
            download_hash='other_same_src_b', status=True, date=ok_date, src=actual_src,
            account_id='1', size=2000,
            src_fileitem={'path': actual_src, 'size': 2000},
            dest_fileitem={'path': str(dest_b), 'size': 2000, 'account_id': '1'},
        )
        rf.write_text(json.dumps({
            'sampled_at': self.clock.now, 'complete': True, 'account_id': '1',
            'receipts': [{
                'account_id': '1', 'target_path': str(dest_b),
                'status': 'DONE', 'task_status': 'SUCCEEDED', 'phase': 'COMPLETED',
                'size': 2000, 'bytes_uploaded': 2000,
                'uploaded_at': self.clock.now - 5, 'updated_at': self.clock.now - 5,
            }],
        }), encoding='utf-8')
        self.p._receipts_cache = None
        self.p._reset_run_state()
        self.p._paths_known = True
        self.p._content_targets_ids = set()
        self.p._enable_spool_guard = True
        self.p._enable_library_dup_guard = True
        self.p._enable_download_threshold = True
        self.p._spool_receipts_file = str(rf)
        self.p._spool_account_id = '1'
        self.p._round_deadline = self.clock.now + 30.0
        self.p._recheck_upload_guard_paused(self.downloader, [t])
        entry_mid = self.p.data['file_upload_guard']['qb'][t.hash]
        self.assertNotEqual((entry_mid.get('states') or {}).get('0'), 'CONFIRMED')
        self.assertIn('0', entry_mid.get('library_skipped_pending') or {})
        self.assertEqual((entry_mid.get('library_skipped_pending') or {}).get('0', {}).get('clear_reads'), 0)
        self.assertIn(0, self.p._evidence_cache[t.hash].get('d1_incomplete') or set())
        self.assertTrue(entry_mid.get('guard_paused'))
        self.assertNotIn(t.hash, self.p._threshold_paused_hashes() or ())
