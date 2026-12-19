"""v1.12.25 僵尸换种严格路径扫描放行无载荷 NO_METADATA 磁链及 preflight 子原因日志回归测试。"""

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from test_qboptimizerplus_v1121 import Obj
from test_qboptimizerplus_v11220 import ZombieCase


class StrictOccupiedMagnetTests(ZombieCase):
    def setUp(self):
        super().setUp()
        self.mature()
        self.p._qb_add_stopped = True
        self.new_task(state='stoppedDL', tags='MoviePilot')
        self.files['new'][0].name = 'new/Knot.2021.2160p.mkv'
        self.mod_logger = self.p._zombie_prepare.__globals__['logger']
        self.other_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.other_dir.cleanup)
        self.other_root = str(Path(self.other_dir.name).resolve())

    def add_magnet(self, key='mag1', *, state='stoppedDL', size=0, downloaded=0, completed=0, progress=0,
                   save_path=None, content_path='', paused_wait=True):
        added = self.clock.time() - 7200
        magnet = Obj(
            hash=key, name=f'magnet-{key}', state=state, size=size, downloaded=downloaded,
            completed=completed, progress=progress, amount_left=0, dlspeed=0, upspeed=0,
            num_seeds=0, num_complete=0, added_on=added, time_active=0,
            save_path=save_path or str(self.root), content_path=content_path, tags='', category='', completion_on=0,
        )
        self.torrents[key] = magnet
        self.files[key] = []
        if paused_wait:
            self.p.data.setdefault('metadata_wait', {}).setdefault('qb', {})[key] = dict(
                added_on=added, paused=True, exhausted=True, since=added)
        return magnet

    def reconcile(self):
        return self.p._reconcile_replacement_pending(self.downloader, 'qb', only_zombie=True)['old']

    def test_release_metadata(self):
        manifest = Path(__file__).resolve().parents[1] / 'package.v2.json'
        package = json.loads(manifest.read_text(encoding='utf-8'))['QbOptimizerPlus']
        self.assertGreaterEqual(tuple(map(int, self.p.plugin_version.split('.'))), (1, 12, 25))
        self.assertEqual(package['version'], self.p.plugin_version)
        self.assertTrue(package['history']['v1.12.25'])

    def test_exhausted_paused_no_payload_magnet_does_not_block_zombie_replacement(self):
        self.add_magnet('mag_exhausted', state='stoppedDL', paused_wait=True)
        self.add_magnet('mag_paused', state='pausedDL', paused_wait=True)
        res = self.reconcile()
        self.assertEqual(res['status'], 'replaced')
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='old')
        self.assertNotIn('old', self.torrents)
        self.assertIn('new', self.torrents)

    def test_active_metadl_magnet_still_fails_closed(self):
        self.add_magnet('mag_metadl', state='metaDL', save_path=self.other_root, paused_wait=False)
        warnings = []
        with patch.object(self.mod_logger, 'warning', side_effect=lambda msg, *a: warnings.append(str(msg))):
            res = self.reconcile()
        self.assertEqual(res['status'], 'pending')
        self.assertEqual(res['reason'], 'zombie_new_blocked')
        self.assertTrue(any('detail=occupied' in msg for msg in warnings), warnings)
        self.qbc.torrents_delete.assert_not_called()

    def test_non_no_payload_magnet_still_blocks_strict_occupied_with_subreason(self):
        cases = [
            ('no_wait_record', dict(state='stoppedDL', paused_wait=False)),
            ('has_downloaded', dict(state='stoppedDL', downloaded=1024, paused_wait=True)),
            ('has_content_path', dict(state='stoppedDL', content_path=f'{self.other_root}/partial', paused_wait=True)),
            ('has_size', dict(state='stoppedDL', size=100, paused_wait=True)),
        ]
        for label, kwargs in cases:
            with self.subTest(label=label):
                self.setUp()
                self.add_magnet('mag_bad', save_path=self.other_root, **kwargs)
                warnings = []
                with patch.object(self.mod_logger, 'warning', side_effect=lambda msg, *a: warnings.append(str(msg))):
                    res = self.reconcile()
                self.assertEqual(res['status'], 'pending')
                self.assertEqual(res['reason'], 'zombie_new_blocked')
                self.assertTrue(any('detail=occupied' in msg for msg in warnings), warnings)
                self.qbc.torrents_delete.assert_not_called()

    def test_pending_magnet_cannot_be_skipped_as_no_payload(self):
        mag = self.add_magnet('mag_pend', state='stoppedDL', save_path=self.other_root, paused_wait=True)
        self.p.data['replacement_pending']['other_old'] = dict(
            downloader='qb', new_hash=mag.hash, old_added_on=mag.added_on, submitted_at=self.clock.time(),
            source='zero',
        )
        warnings = []
        with patch.object(self.mod_logger, 'warning', side_effect=lambda msg, *a: warnings.append(str(msg))):
            res = self.reconcile()
        self.assertEqual(res['status'], 'pending')
        self.assertEqual(res['reason'], 'zombie_new_blocked')
        self.assertTrue(any('detail=occupied' in msg for msg in warnings), warnings)
        self.qbc.torrents_delete.assert_not_called()

    def test_unknown_file_status_still_blocks_strict_occupied(self):
        self.add_magnet('mag_unknown', state='stoppedDL', save_path=self.other_root, paused_wait=True)
        orig = self.p._get_torrent_files_state

        def fake_state(dl, h, **kw):
            if h == 'mag_unknown':
                return 'UNKNOWN', []
            return orig(dl, h, **kw)

        warnings = []
        with patch.object(self.p, '_get_torrent_files_state', side_effect=fake_state), \
                patch.object(self.mod_logger, 'warning', side_effect=lambda msg, *a: warnings.append(str(msg))):
            res = self.reconcile()
        self.assertEqual(res['status'], 'pending')
        self.assertEqual(res['reason'], 'zombie_new_blocked')
        self.assertTrue(any('detail=occupied' in msg for msg in warnings), warnings)
        self.qbc.torrents_delete.assert_not_called()

    def test_budget_failure_logs_preflight_budget_subreason(self):
        warnings = []
        with patch.object(self.p, '_zombie_new_budget', return_value=False), \
                patch.object(self.mod_logger, 'warning', side_effect=lambda msg, *a: warnings.append(str(msg))):
            res = self.reconcile()
        self.assertEqual(res['status'], 'pending')
        self.assertEqual(res['reason'], 'zombie_new_blocked')
        self.assertTrue(any('detail=budget' in msg for msg in warnings), warnings)
        self.qbc.torrents_delete.assert_not_called()
