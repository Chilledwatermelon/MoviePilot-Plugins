"""v1.12.26 分批选集跨 piece 边界微进度误触发上传护栏加固回归测试。"""

import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_qboptimizerplus_v1121 import Obj, OptimizerCase


GIB = 1024 ** 3


class PieceBoundaryOverlapGuardTests(OptimizerCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = str(Path(self.tmp.name).resolve())
        self.p = self.plugin
        self.p._current_downloader = 'qb'
        self.p._paths_known = True
        self.p._enable_spool_guard = False
        self.dl = MagicMock()

    def make_torrent(self, *, state='downloading', progress=0.08):
        return Obj(
            hash='pack1', name='Show.S01.2160p', state=state, progress=progress,
            size=20 * GIB, downloaded=int(20 * GIB * progress), completed=0,
            amount_left=int(20 * GIB * (1 - progress)), dlspeed=0, upspeed=0,
            num_seeds=5, num_complete=5, added_on=1797650000, completion_on=0,
            time_active=600, save_path=self.root, content_path=f'{self.root}/Show.S01',
            tags='MoviePilot', category='',
        )

    def make_files(self, *, e28_progress=0.0008, e28_size=6 * GIB, e28_priority=0, e29_priority=1, e27_priority=0):
        return [
            Obj(index=0, name='Show.S01/E27.mkv', size=6 * GIB, progress=0.0, priority=e27_priority),
            Obj(index=1, name='Show.S01/E28.mkv', size=e28_size, progress=e28_progress, priority=e28_priority),
            Obj(index=2, name='Show.S01/E29.mkv', size=6 * GIB, progress=0.15, priority=e29_priority),
        ]

    def run_guard(self, torrent, files, *, prior_entry=None, records=None, raise_history=False, partial_idx=None):
        if prior_entry is not None:
            self.p._schedule_entries('file_upload_guard')[torrent.hash] = dict(prior_entry)
        e29_path = Path(self.root) / 'Show.S01' / 'E29.mkv'
        e29_path.parent.mkdir(parents=True, exist_ok=True)
        e29_path.write_bytes(b'x')
        present = {2}
        partial = set(partial_idx or ())

        def fake_records(*a, **kw):
            if raise_history:
                raise RuntimeError('db down')
            return list(records or [])

        with patch.object(self.p, '_local_files', return_value=(present, partial)), \
                patch.object(self.p, '_get_transfer_records', side_effect=fake_records):
            blocked = self.p._upload_blocked(self.dl, torrent, files=files, refresh=True)
        entry = self.p._schedule_entries('file_upload_guard').get(torrent.hash, {})
        return blocked, entry

    def test_release_metadata(self):
        manifest = Path(__file__).resolve().parents[1] / 'package.v2.json'
        package = json.loads(manifest.read_text(encoding='utf-8'))['QbOptimizerPlus']
        self.assertGreaterEqual(tuple(map(int, self.p.plugin_version.split('.'))), (1, 12, 26))
        self.assertEqual(package['version'], self.p.plugin_version)
        self.assertTrue(package['history']['v1.12.26'])

    def test_adjacent_unselected_tiny_piece_bleed_is_cleared(self):
        t = self.make_torrent()
        files = self.make_files(e28_progress=0.0008, e28_size=6 * GIB)  # ~4.9 MiB <= 32 MiB
        prior = dict(added_on=t.added_on, initial_selected=[0, 1, 2], unresolved=[1],
                     unresolved_reasons={'1': 'progress'}, states={'1': 'UNKNOWN'})
        blocked, entry = self.run_guard(t, files, prior_entry=prior)
        self.assertFalse(blocked)
        self.assertNotIn(1, entry.get('unresolved', []))
        self.assertNotIn('1', entry.get('unresolved_reasons', {}))

    def test_large_absolute_bytes_above_32mib_still_blocked(self):
        t = self.make_torrent()
        # 50 GiB * 0.8% = 409.6 MiB >> 32 MiB -> NOT a single-piece boundary bleed
        files = self.make_files(e28_progress=0.008, e28_size=50 * GIB)
        prior = dict(added_on=t.added_on, initial_selected=[0, 1, 2], states={})
        blocked, entry = self.run_guard(t, files, prior_entry=prior)
        self.assertTrue(blocked)
        self.assertIn(1, entry.get('unresolved', []))
        self.assertEqual(entry['unresolved_reasons']['1'], 'progress')

    def test_non_adjacent_unselected_file_still_blocked(self):
        t = self.make_torrent()
        files = self.make_files(e28_progress=0.0, e27_priority=0, e28_priority=0, e29_priority=1)
        files[0].progress = 0.0008  # index 0 is NOT adjacent to wanted {2}
        prior = dict(added_on=t.added_on, initial_selected=[0, 1, 2], states={})
        blocked, entry = self.run_guard(t, files, prior_entry=prior)
        self.assertTrue(blocked)
        self.assertIn(0, entry.get('unresolved', []))

    def test_missingfiles_state_is_not_swallowed_by_boundary_overlap(self):
        t = self.make_torrent(state='missingFiles')
        files = self.make_files(e28_progress=0.0008, e28_size=6 * GIB)
        prior = dict(added_on=t.added_on, initial_selected=[0, 1, 2], states={})
        blocked, entry = self.run_guard(t, files, prior_entry=prior)
        self.assertTrue(blocked)
        self.assertIn(1, entry.get('unresolved', []))

    def test_local_partial_or_previous_local_present_or_non_progress_reason_still_blocked(self):
        t = self.make_torrent()
        files = self.make_files(e28_progress=0.0008, e28_size=6 * GIB)
        for label, prior_patch, partial_idx, raise_hist in (
            ('prev_local', {'states': {'1': 'LOCAL_PRESENT'}}, None, False),
            ('existing_transfer_reason', {'unresolved': [1], 'unresolved_reasons': {'1': 'transfer_evidence'}}, None, False),
            ('local_partial_qb', {}, [1], False),
            ('history_unavailable', {'unresolved': [1], 'unresolved_reasons': {'1': 'progress'}}, None, True),
        ):
            with self.subTest(label=label):
                self.setUp()
                t = self.make_torrent()
                files = self.make_files(e28_progress=0.0008, e28_size=6 * GIB)
                prior = dict(added_on=t.added_on, initial_selected=[0, 1, 2], states={}) | prior_patch
                blocked, entry = self.run_guard(t, files, prior_entry=prior, partial_idx=partial_idx,
                                                raise_history=raise_hist)
                self.assertTrue(blocked)
                if not raise_hist:
                    self.assertIn(1, entry.get('unresolved', []))
