"""v1.12.24 暂停换种的文件核验与删除阻断原因。"""

import json
import math
from copy import copy
from pathlib import Path
from unittest.mock import patch

from test_qboptimizerplus_v11220 import ZombieCase


class StoppedReplacementTests(ZombieCase):
    def setUp(self):
        super().setUp()
        self.mature()
        self.p._qb_add_stopped = True
        self.new_task(state='stoppedDL', tags='MoviePilot')
        self.files['new'][0].name = 'new/Knot.2021.2160p.mkv'

    def reconcile(self):
        return self.p._reconcile_replacement_pending(self.downloader, 'qb', only_zombie=True)['old']

    def test_release(self):
        manifest = Path(__file__).resolve().parents[1] / 'package.v2.json'
        package = json.loads(manifest.read_text(encoding='utf-8'))['QbOptimizerPlus']
        self.assertGreaterEqual(tuple(map(int, self.p.plugin_version.split('.'))), (1, 12, 24))
        self.assertEqual(package['version'], self.p.plugin_version)
        self.assertTrue(package['history']['v1.12.24'])

    def test_stopped_replacement_verified_and_old_removed(self):
        with patch.object(self.p, '_can_delete_files', wraps=self.p._can_delete_files) as check:
            self.assertEqual(self.reconcile()['status'], 'replaced')
        strict = [call.kwargs for call in check.call_args_list if call.kwargs.get('force_refresh_neighbors')]
        self.assertEqual(len(strict), 1)
        self.assertEqual(strict[0]['required_neighbors'], {'new'})
        self.assertIn('new', strict[0]['verified_neighbor_meta'])
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='old')
        self.assertEqual(set(self.torrents), {'new'})
        self.assertFalse(self.p.data['replacement_pending'])

    def test_disjoint_save_root_only_verified_when_required(self):
        # 同一保存根目录本身也算路径重叠，另用独立根目录覆盖跳过邻居的分支。
        self.new.save_path = str(self.root / 'other')
        neighbors = {}
        for required in (None, {'NEW'}):
            self.assertTrue(self.p._can_delete_files(
                self.downloader, self.old, [self.old, self.new], self.ready_files,
                force_refresh_neighbors=True, verified_neighbor_meta=neighbors, required_neighbors=required))
            self.assertEqual('new' in neighbors, bool(required))

    def test_overlapping_files_remain_blocked_until_expiry(self):
        self.files['new'][0].name = self.files['old'][0].name
        result = self.reconcile()
        self.assertEqual((result['status'], result['reason']), ('pending', 'zombie_files_blocked'))
        self.assertEqual(self.p.data['replacement_pending']['old']['last_block_reason'], result['reason'])
        self.advance(899)
        with patch.object(self.p, 'save_data', wraps=self.p.save_data) as save:
            self.assertEqual(self.reconcile()['reason'], 'zombie_files_blocked')
        self.assertFalse(any(call.args[0] == 'replacement_pending' for call in save.call_args_list))
        self.advance(1)
        result = self.reconcile()
        self.assertEqual((result['status'], result['reason']), ('failed', 'zombie_files_blocked'))
        self.assertFalse(self.p.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()

    def test_renamed_file_after_neighbor_refresh_blocks_delete(self):
        check = self.p._can_delete_files

        def rename(*args, **kwargs):
            safe = check(*args, **kwargs)
            if kwargs.get('force_refresh_neighbors'):
                self.files['new'][0].name = 'new/Knot.2021.1080p.mkv'
            return safe

        with patch.object(self.p, '_can_delete_files', side_effect=rename):
            self.assertEqual(self.reconcile()['reason'], 'zombie_new_blocked')
        self.assertIn('neighbor_mismatch in_neighbors=True', self.log.warning.call_args.args[0])
        self.qbc.torrents_delete.assert_not_called()

    def test_preflight_without_takeover_proof_is_distinguished(self):
        self.new.tags = ''
        self.assertEqual(self.reconcile()['reason'], 'zombie_new_blocked')
        self.assertIn('preflight in_neighbors=True', self.log.warning.call_args.args[0])
        self.qbc.torrents_delete.assert_not_called()

    def test_verified_stopped_neighbor_counter_change_aborts(self):
        current, checked, neighbors, _, preflight = self.p._zombie_prepare(
            self.downloader, self.old, [self.old, self.new], self.baseline, None, self.entry, math.inf)
        self.assertIn('new', neighbors)
        final = [copy(task) for task in checked]
        self.assertEqual(self.p._zombie_final_invariant_check(current, checked, final, neighbors, preflight), set())
        next(task for task in final if task.hash == 'new').amount_left -= 1
        self.assertIsNone(self.p._zombie_final_invariant_check(current, checked, final, neighbors, preflight))

    def test_missing_metadata_timeout(self):
        self.files['new'] = []
        self.advance(899)
        self.assertEqual(self.reconcile()['status'], 'pending')
        self.advance(1)
        result = self.reconcile()
        self.assertEqual((result['status'], result['reason']), ('failed', '新种元数据等待超时'))
        self.qbc.torrents_delete.assert_not_called()

    def test_stall_change_preserves_pending_contract_and_final_reason(self):
        self.advance(120)
        self.old.downloaded += 1
        self.observe()
        result = self.reconcile()
        self.assertEqual((result['reason'], result['detail']), ('delete_deferred', 'zombie_stall_changed'))
        self.advance(780)
        self.assertEqual(self.reconcile()['reason'], 'zombie_stall_changed')
        self.qbc.torrents_delete.assert_not_called()

    def reconcile_across_expiry(self):
        self.p.data['replacement_pending']['old']['last_block_reason'] = 'zombie_new_blocked'
        self.advance(899)
        read = self.p._get_torrent_files_state

        def delayed(downloader, key, **kwargs):
            if key == 'new':
                self.clock.sleep(1)
            return read(downloader, key, **kwargs)

        with patch.object(self.p, '_get_torrent_files_state', side_effect=delayed):
            result = self.reconcile()
        self.qbc.torrents_delete.assert_not_called()
        self.assertEqual(result['status'], 'failed')
        return result['reason']

    def test_ready_at_expiry_keeps_block_reason(self):
        self.assertEqual(self.reconcile_across_expiry(), 'zombie_new_blocked')

    def test_metadata_lost_during_expiry_overrides_earlier_block(self):
        self.files['new'] = []
        self.assertEqual(self.reconcile_across_expiry(), '新种元数据等待超时')
