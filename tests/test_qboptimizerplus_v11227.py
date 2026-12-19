"""v1.12.27 持续活跃非重叠邻居放行僵尸删除与已跳过邻集跨 piece 边界保护回归测试。"""

import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from test_qboptimizerplus_v1121 import Obj, OptimizerCase
from test_qboptimizerplus_v11220 import ZombieCase


GIB = 1024 ** 3


class VerifiedMovingNeighborTests(ZombieCase):
    def setUp(self):
        super().setUp()
        self.mature(count=2)
        self.p._qb_add_stopped = True

    def after_prepared(self, callback):
        save = self.p.save_data

        def wrapped(table, data):
            save(table, data)
            if table == 'zombie_delete_intent' and (self.persisted_intent() or {}).get('state') == 'prepared':
                callback()

        self.p.save_data = Mock(side_effect=wrapped)

    def test_release_metadata(self):
        manifest = Path(__file__).resolve().parents[1] / 'package.v2.json'
        package = json.loads(manifest.read_text(encoding='utf-8'))['QbOptimizerPlus']
        self.assertGreaterEqual(tuple(map(int, self.p.plugin_version.split('.'))), (1, 12, 27))
        self.assertEqual(package['version'], self.p.plugin_version)
        self.assertTrue(package['history']['v1.12.27'])

    def test_continuously_downloading_non_overlapping_neighbor_allows_delete_after_double_verify(self):
        self.new_task(state='stoppedDL', tags='MoviePilot')
        self.files['new'][0].name = 'new/Knot.2021.2160p.mkv'
        third = self.torrent('other', files=[self.file('third/movie.mkv')])
        self.after_prepared(lambda: setattr(third, 'downloaded', third.downloaded + 1024))
        self.assertEqual(self.replace_old(), 'REMOVED')
        self.assertEqual(third.downloaded, 2048)
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='old')

    def test_moving_neighbor_that_changes_file_identity_on_retry_still_aborts(self):
        self.new_task(state='stoppedDL', tags='MoviePilot')
        self.files['new'][0].name = 'new/Knot.2021.2160p.mkv'
        third = self.torrent('other', files=[self.file('third/movie.mkv')])
        calls = [0]

        def mutate():
            third.downloaded += 1024
            if calls[0] == 0:
                self.files['other'][0].name = 'third/renamed.mkv'
            calls[0] += 1

        self.after_prepared(mutate)
        self.assertEqual(self.replace_old(), 'ABORTED')
        self.assertEqual(self.p._last_zombie_abort_reason, 'zombie_neighbor_files_changed')
        self.qbc.torrents_delete.assert_not_called()

    def test_moving_neighbor_completing_to_progress_one_still_aborts(self):
        self.new_task(state='stoppedDL', tags='MoviePilot')
        self.files['new'][0].name = 'new/Knot.2021.2160p.mkv'
        third = self.torrent('other', files=[self.file('third/movie.mkv')])
        calls = [0]

        def finish_on_second():
            third.downloaded += 1024
            if calls[0] == 1:
                third.progress = 1.0
            calls[0] += 1

        self.after_prepared(finish_on_second)
        self.assertEqual(self.replace_old(), 'ABORTED')
        self.assertEqual(self.p._last_zombie_abort_reason, 'zombie_final_neighbors')
        self.qbc.torrents_delete.assert_not_called()


class SkippedNeighborBoundaryTests(OptimizerCase):
    def test_boundary_overlap_stays_cleared_after_adjacent_episode_finished_and_skipped(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = str(Path(tmp.name).resolve())
        p = self.plugin
        p._current_downloader = 'qb'
        p._paths_known = True
        p._enable_spool_guard = False
        t = Obj(
            hash='pack1', name='Show.S01.2160p', state='downloading', progress=0.25,
            size=24 * GIB, downloaded=6 * GIB, completed=0, amount_left=18 * GIB,
            dlspeed=0, upspeed=0, num_seeds=5, num_complete=5, added_on=1797650000,
            completion_on=0, time_active=600, save_path=root, content_path=f'{root}/Show.S01',
            tags='MoviePilot', category='',
        )
        # index 2 (E29) already finished, confirmed, and set to priority=0 in skipped; only index 3 (E30) is in wanted
        files = [
            Obj(index=0, name='Show.S01/E27.mkv', size=6 * GIB, progress=0.0, priority=0),
            Obj(index=1, name='Show.S01/E28.mkv', size=6 * GIB, progress=0.0008, priority=0),
            Obj(index=2, name='Show.S01/E29.mkv', size=6 * GIB, progress=1.0, priority=0),
            Obj(index=3, name='Show.S01/E30.mkv', size=6 * GIB, progress=0.25, priority=1),
        ]
        p._schedule_entries('file_upload_guard')[t.hash] = dict(
            added_on=t.added_on, initial_selected=[0, 1, 2, 3], skipped=[2],
            unresolved=[1], unresolved_reasons={'1': 'progress'},
            states={'1': 'UNKNOWN', '2': 'CONFIRMED', '3': 'LOCAL_PRESENT'},
            confirmed_files={'2': {'src': f'{root}/Show.S01/E29.mkv', 'dest': '/media/E29.mkv',
                                   'target_path': '/media/E29.mkv', 'size': 6 * GIB, 'uploaded_at': t.added_on + 100}},
        )
        with patch.object(p, '_local_files', return_value=({3}, set())), \
                patch.object(p, '_get_transfer_records', return_value=[]):
            blocked = p._upload_blocked(MagicMock(), t, files=files, refresh=True)
        entry = p._schedule_entries('file_upload_guard')[t.hash]
        self.assertFalse(blocked)
        self.assertNotIn(1, entry.get('unresolved', []))
        self.assertNotIn('1', entry.get('unresolved_reasons', {}))
